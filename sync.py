#!/usr/bin/env python3
"""
Sync files to a Bunny Storage zone. Used by action.yml; see README.md.

Only one secret is needed: the Bunny account API key. The storage zone's
password and storage host are looked up through the Bunny API at run time
and masked in the logs.

Modes
  source mode (dir "."): uploads git-tracked files. On pushes only the files
    changed since the previous commit are uploaded/deleted and their URLs
    purged; manual runs (or full: "true") upload everything.
  build mode (any other dir): uploads every file in the folder. Files that
    disappear from the build are not deleted (use versioned file names).

Purging happens only on pushes: changed URLs in source mode, the whole pull
zone in build mode. Manual runs never purge.

Check before purging
  Uploads land in the storage zone's main region and are copied to its
  replication regions afterwards. Until a region has the new copy, it keeps
  returning the old file, so a purge sent straight after the upload lets edges
  near that region fetch and cache the old file again (with a year-long
  cache lifetime). Before purging, every changed URL is therefore fetched with
  a cache-busting query through CDN edges in several regions (picked via
  GeoDNS, see EDGE_SUBNETS) until each edge reads the uploaded bytes. Files
  still old after REUPLOAD_AFTER seconds are uploaded again. If a file is still
  old somewhere after verify-timeout seconds, nothing is purged and the job
  fails. After the purge, the plain URLs are checked once more.
"""
from __future__ import annotations

import hashlib
from http import client as http_client  # (the module defines its own http() helper)
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Optional

API = os.environ.get("BUNNY_API_BASE", "https://api.bunny.net").rstrip("/")  # overridable for tests
DOH = os.environ.get("BUNNY_DOH_URL", "https://dns.google/resolve")  # DNS-over-HTTPS JSON API with ECS support
SKIP_PREFIXES = (".github/", ".git/")
SKIP_FILES = {".gitignore", ".gitattributes"}
MAX_URL_PURGES = 300
MAX_VERIFY_FILES = 300
VERIFY_PARAM = "bunny-deploy-verify"
REUPLOAD_AFTER = 120  # seconds a file may stay old at some edge before it is uploaded again
POLL_FIRST, POLL_MAX = 5.0, 20.0
POST_PURGE_TIMEOUT = 60

# One client subnet per area. Resolving the public host as if asked from that
# subnet (EDNS Client Subnet) returns a CDN edge in that area, and each edge
# reads from its nearest storage region, so together they reach every Bunny
# storage region. The runner's own edge is always checked as well.
EDGE_SUBNETS = {
    "Frankfurt": "52.57.0.0/24",
    "London": "18.130.0.0/24",
    "Stockholm": "13.48.0.0/24",
    "US East": "3.80.0.0/24",
    "US West": "54.177.0.0/24",
    "Sao Paulo": "18.228.0.0/24",
    "Cape Town": "13.244.0.0/24",
    "Singapore": "13.228.0.0/24",
    "Tokyo": "13.112.0.0/24",
    "Sydney": "13.54.0.0/24",
}

# Outcome of fetching one file through one edge.
FRESH = "fresh"      # the uploaded bytes (or 404 for a deleted file)
CHANGED = "changed"  # not the uploaded bytes, but no longer the old ones either (e.g. Bunny Optimizer)
UNSURE = "unsure"    # can't tell: a cache hit despite the cache-busting query, or a refusal (401/403)
STALE = "stale"      # still the old file (or not there yet)
ERROR = "error"      # no answer or a server error; asked again up to MAX_ERRORS times in a row
DONE = {FRESH, CHANGED, UNSURE}
MAX_ERRORS = 5


@dataclass(frozen=True)
class Target:
    rel: str
    url: str
    sha: Optional[str]  # sha256 of the uploaded bytes; None for a deleted file


@dataclass(frozen=True)
class Edge:
    name: str
    ip: Optional[str]  # None = whatever the runner's own DNS returns


@dataclass(frozen=True)
class Seen:
    status: int
    sha: str
    cache: str    # CDN-Cache header (HIT / MISS)
    storage: str  # CDN-StorageServer header, e.g. "SG-561"


def env(name, default=""):
    return os.environ.get(name, default).strip()


def fail(msg):
    print(f"::error::{msg}", flush=True)
    sys.exit(1)


def http(method, url, headers, data=None):
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = resp.read()
        return json.loads(body) if body and resp.headers.get_content_type() == "application/json" else None


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def wanted(path):
    return bool(path) and path not in SKIP_FILES and not path.startswith(SKIP_PREFIXES)


def quote(path):
    return "/".join(urllib.parse.quote(part, safe="") for part in path.split("/"))


def items(result):
    return result.get("Items", []) if isinstance(result, dict) else (result or [])


def find_storage_zone(api_key, name):
    q = urllib.parse.urlencode({"page": 0, "perPage": 1000, "search": name})
    for z in items(http("GET", f"{API}/storagezone?{q}", {"AccessKey": api_key, "Accept": "application/json"})):
        if z.get("Name") == name and not z.get("Deleted"):
            return z
    fail(f"Storage zone '{name}' not found for this API key")


def find_pull_zone_id(api_key, host):
    q = urllib.parse.urlencode({"page": 0, "perPage": 1000, "search": host.split(".")[0]})
    for z in items(http("GET", f"{API}/pullzone?{q}", {"AccessKey": api_key, "Accept": "application/json"})):
        if any(h.get("Value") == host for h in z.get("Hostnames") or []):
            return z["Id"]
    return None


# --- Checking what the CDN will fetch -------------------------------------------------------


class _HTTPConnection(http_client.HTTPConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self.ip = ip

    def connect(self):
        if not self.ip:
            return super().connect()
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class _HTTPSConnection(http_client.HTTPSConnection):
    """HTTPS to a chosen edge IP, with the public host name for SNI, Host and the certificate."""

    def __init__(self, host, port, ip, timeout):
        self._tls = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self._tls)
        self.ip = ip

    def connect(self):
        if not self.ip:
            return super().connect()
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)


def fetch(edge, url):
    u = urllib.parse.urlsplit(url)
    cls = _HTTPSConnection if u.scheme == "https" else _HTTPConnection
    conn = cls(u.hostname, u.port, edge.ip, 30)
    try:
        conn.request("GET", (u.path or "/") + (f"?{u.query}" if u.query else ""), headers={"User-Agent": "bunny-deploy"})
        resp = conn.getresponse()
        body = resp.read()
        return Seen(resp.status, hashlib.sha256(body).hexdigest(),
                    (resp.getheader("CDN-Cache") or "").upper(), resp.getheader("CDN-StorageServer") or "")
    finally:
        conn.close()


def probe(edge, target, busted=True):
    """Fetch a target through one edge; with busted, under a fresh query so the edge asks storage."""
    url = f"{target.url}?{VERIFY_PARAM}={uuid.uuid4().hex}" if busted else target.url
    try:
        return fetch(edge, url)
    except (OSError, http_client.HTTPException):
        return None


def resolve_edges(host, subnets=None):
    """The runner's own edge plus one edge per area in EDGE_SUBNETS (duplicates dropped)."""
    subnets = EDGE_SUBNETS if subnets is None else subnets

    def lookup(subnet):
        q = urllib.parse.urlencode({"name": host, "type": "A", "edns_client_subnet": subnet})
        try:
            with urllib.request.urlopen(f"{DOH}?{q}", timeout=10) as resp:
                answers = json.load(resp).get("Answer") or []
        except (OSError, ValueError, AttributeError):
            return None
        return next((a.get("data") for a in answers if a.get("type") == 1), None)

    edges, ips = [Edge("runner", None)], set()
    if subnets:
        with ThreadPoolExecutor(max_workers=len(subnets)) as pool:
            for name, ip in zip(subnets, pool.map(lookup, subnets.values())):
                if ip and ip not in ips:
                    ips.add(ip)
                    edges.append(Edge(name, ip))
    if len(edges) == 1 and subnets:
        print("::warning::Could not look up CDN edges in other regions; checking only the runner's own edge", flush=True)
    return edges


def classify(seen, target, before=None, busted=True):
    """Compare one edge's answer with the upload. `before` is the same edge's answer from before the upload."""
    if seen is None or seen.status >= 500 or seen.status == 429:
        return ERROR
    if seen.status not in (200, 404, 410):
        return UNSURE  # e.g. token authentication or a country block
    if seen.status == 200 and seen.sha == target.sha:
        return FRESH
    if target.sha is None and seen.status != 200:
        return FRESH
    if busted and seen.cache == "HIT":
        return UNSURE
    if seen.status == 200 and target.sha is not None and before is not None and before.status in (200, 404, 410) \
            and (before.status != 200 or before.sha != seen.sha):
        return CHANGED
    return STALE


def snapshot(targets, edges):
    """Each edge's current answer for each uploaded file, taken before uploading."""
    pairs = [(t, e) for t in targets if t.sha is not None for e in edges]
    seen = {}
    for _ in range(2):  # one retry for pairs that gave no answer
        todo = [p for p in pairs if seen.get(p) is None]
        if not todo:
            break
        with ThreadPoolExecutor(max_workers=16) as pool:
            seen.update(zip(todo, pool.map(lambda p: probe(p[1], p[0]), todo)))
    return seen


def where(pairs, limit=6):
    """'file at Singapore (SG-561), Tokyo (SG-687)' lines for (target, edge, seen) triples."""
    by_file = {}
    for t, e, s in pairs:
        by_file.setdefault(t.rel, []).append(f"{e.name} ({s.storage})" if s and s.storage else e.name)
    lines = [f"{rel} at {', '.join(sorted(names))}" for rel, names in sorted(by_file.items())]
    return lines[:limit] + ([f"... and {len(lines) - limit} more file(s)"] if len(lines) > limit else [])


def wait_until_live(targets, edges, timeout, before=None, reupload=None, busted=True,
                    probe=probe, clock=time.monotonic, sleep=time.sleep):
    """Fetch every (file, edge) pair until it serves the upload, or until `timeout` seconds pass.

    Files still old somewhere after REUPLOAD_AFTER seconds are passed to `reupload`.
    Returns {(target, edge): (state, seen)} with each pair's latest result.
    """
    before = before or {}
    pending = [(t, e) for t in targets for e in edges]
    last, errors = {}, {}
    start = uploaded = clock()
    delay = POLL_FIRST
    while True:
        with ThreadPoolExecutor(max_workers=16) as pool:
            answers = list(pool.map(lambda p: probe(p[1], p[0], busted), pending))
        for pair, seen in zip(pending, answers):
            last[pair] = (classify(seen, pair[0], before.get(pair), busted), seen)
            errors[pair] = errors.get(pair, 0) + 1 if last[pair][0] == ERROR else 0
        pending = [p for p in pending if last[p][0] not in DONE and errors[p] < MAX_ERRORS]
        elapsed = clock() - start
        if not pending or elapsed >= timeout:
            return last
        stale = [(t, e, last[(t, e)][1]) for t, e in pending if last[(t, e)][0] == STALE]
        if stale:
            print(f"  {elapsed:.0f}s: still the old version: {'; '.join(where(stale, 3))}", flush=True)
        if reupload and stale and clock() - uploaded >= REUPLOAD_AFTER:
            files = sorted({t for t, _, _ in stale}, key=lambda t: t.rel)
            print(f"  uploading {len(files)} file(s) again", flush=True)
            reupload(files)
            uploaded = clock()
        sleep(min(delay, max(timeout - elapsed, 0)))
        delay = min(delay * 1.5, POLL_MAX)


def by_state(last, state):
    return [(t, e, seen) for (t, e), (s, seen) in last.items() if s == state]


def check_before_purge(targets, edges, before, timeout, reupload, zone):
    print(f"Checking {len(targets)} file(s) through {len(edges)} CDN edge(s) before purging: "
          f"{', '.join(e.name for e in edges)}", flush=True)
    start = time.monotonic()
    last = wait_until_live(targets, edges, timeout, before, reupload)
    stale = by_state(last, STALE)
    if stale:
        for line in where(stale, 50):
            print(f"::error::Still the previous version after {timeout:g}s: {line}", flush=True)
        fail("Some CDN edges still read the previous version from Bunny Storage (listed above), so nothing was "
             "purged and every edge keeps serving the previous version. Re-run this job to upload and check again.")
    errors = by_state(last, ERROR)
    if errors:
        print(f"::warning::No usable answer from some edges, so these were not checked: {'; '.join(where(errors))}", flush=True)
    unsure = by_state(last, UNSURE)
    if unsure:
        print("::warning::The pull zone answered a cache-busting URL from its cache (query strings are not part of "
              f"its cache key), so these were not checked against storage: {'; '.join(where(unsure))}", flush=True)
    changed = by_state(last, CHANGED)
    if changed:
        print(f"Served bytes differ from the upload but have changed (CDN optimisation?): {'; '.join(where(changed))}", flush=True)
    regions = {r.upper() for r in [zone.get("Region")] + list(zone.get("ReplicationRegions") or []) if isinstance(r, str) and r}
    reached = {seen.storage.split("-")[0].upper() for seen in (s for _, s in last.values()) if seen and seen.storage}
    if regions and reached and regions - reached:
        print(f"No checked edge reads from storage region(s) {', '.join(sorted(regions - reached))}, "
              "so copies there were not checked", flush=True)
    ok = len(by_state(last, FRESH)) + len(changed)
    print(f"New version confirmed in {ok} of {len(last)} file/edge checks after {time.monotonic() - start:.0f}s"
          + (f" (storage regions reached: {', '.join(sorted(reached))})" if reached else ""), flush=True)


def check_after_purge(targets, edges, before):
    last = wait_until_live(targets, edges, POST_PURGE_TIMEOUT, before, busted=False)
    stale = by_state(last, STALE)
    if stale:
        for line in where(stale, 50):
            print(f"::error::Still the previous version after purging: {line}", flush=True)
        fail("The purge ran, but some CDN edges still serve the previous version (listed above). "
             "Re-run this job to upload and purge again.")
    ok = len(by_state(last, FRESH)) + len(by_state(last, CHANGED))
    print(f"Purge confirmed: {ok} of {len(last)} file/edge checks serve the new version", flush=True)


# --- Main -----------------------------------------------------------------------------------


def main():
    api_key = env("INPUT_API_KEY") or env("BUNNY_API_KEY")
    zone_name = env("INPUT_ZONE")
    public = env("INPUT_PUBLIC_URL").rstrip("/")
    folder = env("INPUT_DIR", ".") or "."
    full_input = env("INPUT_FULL", "auto").lower()
    event = env("EVENT_NAME")
    before = env("BEFORE_SHA")
    try:
        verify_timeout = float(env("INPUT_VERIFY_TIMEOUT", "600") or "600")
    except ValueError:
        fail("verify-timeout must be a number of seconds")

    build_mode = os.path.normpath(folder) != "."
    no_parent = not before or set(before) == {"0"}
    full = build_mode or full_input == "true" or (full_input == "auto" and (event != "push" or no_parent))

    uploads, deletes = [], []
    if build_mode:
        if not os.path.isdir(folder):
            fail(f"Folder '{folder}' does not exist (did the build run?)")
        for root, _, files in os.walk(folder):
            for f in files:
                uploads.append(os.path.relpath(os.path.join(root, f), folder).replace(os.sep, "/"))
    elif full:
        uploads = [p for p in git("ls-files", "-z").split("\0") if wanted(p)]
    else:
        out = git("diff", "--name-status", "-z", "--no-renames", before, "HEAD")
        parts = [p for p in out.split("\0") if p]
        for status, path in zip(parts[0::2], parts[1::2]):
            if wanted(path):
                (deletes if status.startswith("D") else uploads).append(path)

    print(f"{'Full' if full else 'Incremental'} sync to '{zone_name}': {len(uploads)} upload(s), {len(deletes)} delete(s)", flush=True)
    if not uploads and not deletes:
        print("Nothing to deploy", flush=True)
        return
    if not api_key:
        fail("BUNNY_API_KEY is not set (add it as an organisation or repository secret)")
    if not zone_name:
        fail("storage-zone input is required")

    zone = find_storage_zone(api_key, zone_name)
    password = zone.get("Password") or fail("Storage zone has no password")
    print(f"::add-mask::{password}", flush=True)
    host = zone.get("StorageHostname") or "storage.bunnycdn.com"
    base = f"{host if '://' in host else 'https://' + host}/{urllib.parse.quote(zone_name)}/"
    auth = {"AccessKey": password}

    def upload(rel):
        with open(os.path.join(folder, rel), "rb") as f:
            http("PUT", base + quote(rel), {**auth, "Content-Type": "application/octet-stream"}, f.read())

    def delete(rel):
        try:
            http("DELETE", base + quote(rel), auth)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise

    # Purge: changed URLs after a push (source mode) or the whole pull zone
    # (build mode). A full source sync purges nothing, so a first upload doesn't
    # empty the live cache. Manual runs (first sync, repairs) never purge: the
    # pull zone may still serve another origin, and a purge then just reloads
    # everything from it.
    purge = None
    if event == "push" and public:
        if build_mode:
            purge = "zone"  # build output has no reliable change list
        elif not full:
            purge = "urls" if len(uploads) + len(deletes) <= MAX_URL_PURGES else "zone"

    # Files to check through the CDN before purging, and what each edge serves now.
    targets, edges, seen_before = [], [], {}
    if purge and verify_timeout > 0:
        uploading = set(uploads)
        for rel in sorted(uploads + deletes)[:MAX_VERIFY_FILES]:
            sha = None
            if rel in uploading:
                with open(os.path.join(folder, rel), "rb") as f:
                    sha = hashlib.sha256(f.read()).hexdigest()
            targets.append(Target(rel, f"{public}/{quote(rel)}", sha))
        if len(uploads) + len(deletes) > MAX_VERIFY_FILES:
            print(f"Checking {MAX_VERIFY_FILES} of the {len(uploads) + len(deletes)} files", flush=True)
        edges = resolve_edges(urllib.parse.urlparse(public).hostname or "")
        seen_before = snapshot(targets, edges)
        silent = {e for e in edges if seen_before and all(s is None for (_, pe), s in seen_before.items() if pe == e)}
        if silent:
            print(f"::warning::No answer from the CDN edge(s) for {', '.join(e.name for e in edges if e in silent)}; not checking there", flush=True)
            edges = [e for e in edges if e not in silent]

    failures = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        jobs = {pool.submit(upload, p): p for p in uploads}
        jobs.update({pool.submit(delete, p): p for p in deletes})
        for i, job in enumerate(as_completed(jobs), 1):
            try:
                job.result()
            except Exception as e:  # noqa: BLE001
                failures.append(f"{jobs[job]}: {e}")
            if i % 250 == 0:
                print(f"  {i}/{len(jobs)}", flush=True)
    if failures:
        print("\n".join(failures[:50]), file=sys.stderr)
        fail(f"{len(failures)} file(s) failed")

    def reupload(files):
        for t in files:
            try:
                (upload if t.sha else delete)(t.rel)
            except Exception as e:  # noqa: BLE001
                print(f"::warning::Could not upload {t.rel} again: {e}", flush=True)

    headers = {"AccessKey": api_key}
    if event != "push":
        print("Not purging on a manual run", flush=True)
    elif purge:
        if targets:
            check_before_purge(targets, edges, seen_before, verify_timeout, reupload, zone)
        else:
            print("Not checking the CDN before purging (verify-timeout is 0)", flush=True)
        purged = False
        if purge == "urls":
            changed = uploads + deletes
            for rel in changed:
                url = urllib.parse.quote(f"{public}/{quote(rel)}", safe="")
                http("POST", f"{API}/purge?url={url}&async=false", headers)
            print(f"Purged {len(changed)} URL(s)", flush=True)
            purged = True
        else:
            pz = find_pull_zone_id(api_key, urllib.parse.urlparse(public).hostname or "")
            if pz:
                http("POST", f"{API}/pullzone/{pz}/purgeCache", headers)
                print(f"Purged pull zone {pz}", flush=True)
                purged = True
            elif build_mode:
                print("::warning::No pull zone has the public-url hostname; nothing purged", flush=True)
            else:
                print("::warning::Too many changes to purge by URL and no pull zone matched public-url", flush=True)
        if purged and targets:
            check_after_purge(targets, edges, seen_before)
    print("Done", flush=True)


if __name__ == "__main__":
    main()
