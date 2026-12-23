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

exclude: paths that match are never uploaded, in any mode. A file deleted
  from git is still deleted from storage (and purged) even when it matches,
  so moving files out of the published tree also removes the old copies.

Purging happens on pushes: changed URLs in source mode, the whole pull zone
in build mode. A pull zone caches app.js?a=1 and app.js?a=2 apart, but
purging the bare URL clears every query-string variant too (checked on
js.certifiedcode.io on 23 Dec 2026: 26 variants cached on 13 edge servers
were all refetched after one bare-URL purge). Manual runs never purge, unless the
purge input is set:

purge: "all" purges the whole pull zone behind public-url; anything else is
  a list of paths (or URLs under public-url). A path is purged with all its
  query strings; a path ending in "/" or "*" is a prefix purge (a folder).
  Only on runs that aren't pushes (e.g. workflow_dispatch), and then it only
  purges: nothing is built, uploaded or deleted. Pushes ignore it.
"""
import fnmatch
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

API = os.environ.get("BUNNY_API_BASE", "https://api.bunny.net").rstrip("/")  # overridable for tests
SKIP_PREFIXES = (".github/", ".git/")
SKIP_FILES = {".gitignore", ".gitattributes"}
MAX_URL_PURGES = 300  # above this, purge the whole pull zone
RETRIES = 6  # on 429 Too Many Requests (Bunny rate-limits URL purges)


def env(name, default=""):
    return os.environ.get(name, default).strip()


def fail(msg):
    print(f"::error::{msg}", flush=True)
    sys.exit(1)


def http(method, url, headers, data=None):
    for attempt in range(RETRIES + 1):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                body = resp.read()
                return json.loads(body) if body and resp.headers.get_content_type() == "application/json" else None
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == RETRIES:
                raise
            retry_after = e.headers.get("Retry-After", "") if e.headers else ""
            delay = float(retry_after) if retry_after.replace(".", "", 1).isdigit() else 2 ** attempt
            time.sleep(min(delay, 30) * float(os.environ.get("BUNNY_RETRY_SCALE", "1")))  # scale: tests


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def wanted(path):
    return bool(path) and path not in SKIP_FILES and not path.startswith(SKIP_PREFIXES)


def parse_excludes(text):
    """Whitespace- or comma-separated patterns. "dir/" matches everything under
    that folder (from the root); anything else is a glob on the whole path."""
    return [p[2:] if p.startswith("./") else p for p in text.replace(",", " ").split()]


def excluded(path, patterns):
    for pattern in patterns:
        if pattern.endswith("/"):
            if path.startswith(pattern):
                return True
        elif fnmatch.fnmatchcase(path, pattern):
            return True
    return False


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
    """Id of the pull zone serving host. Bunny's search may match only zone
    names, so try the first label, then the host, then every zone."""
    headers = {"AccessKey": api_key, "Accept": "application/json"}
    for search in dict.fromkeys([host.split(".")[0], host, ""]):
        params = {"page": 0, "perPage": 1000}
        if search:
            params["search"] = search
        for z in items(http("GET", f"{API}/pullzone?{urllib.parse.urlencode(params)}", headers)):
            if any((h.get("Value") or "").lower() == host.lower() for h in z.get("Hostnames") or []):
                return z["Id"]
    return None


def purge_targets(text, public):
    """purge input -> "all" or a list of URLs under public. "dir/" and "path*"
    become prefix purges ("*"); other paths are exact (all query strings)."""
    entries = text.replace(",", " ").split()
    if any(e.lower() in ("all", "*", "/") for e in entries):
        return "all"
    urls = []
    for e in entries:
        if "?" in e or "#" in e:
            fail(f"purge: {e}: give paths without a query string (each is purged with all of them)")
        if "://" in e:
            if not (e == public or e.startswith(public + "/")):
                fail(f"purge: {e} is not under {public}")
            e = e[len(public):]
        e = e.lstrip("/")
        if not e or e in ("*", "/"):
            return "all"
        if ".." in e.split("/"):
            fail(f"purge: {e} must not contain '..'")
        prefix = e.endswith(("*", "/"))
        e = e.rstrip("*")
        if not e:
            return "all"
        urls.append(f"{public}/{quote(e)}" + ("*" if prefix else ""))
    return list(dict.fromkeys(urls))


class Purger:
    """Purges through the Bunny API. A plain URL clears that file with all its
    query strings; a URL ending in "*" is a prefix purge (Bunny allows a burst
    of 20, then one every 2 s). If Bunny refuses a prefix purge (Perma-Cache
    zones don't support wildcards), the whole pull zone is purged instead."""

    def __init__(self, api_key, public):
        self.api_key, self.public = api_key, public
        self.headers = {"AccessKey": api_key}

    def zone(self, why=""):
        host = urllib.parse.urlparse(self.public).hostname or ""
        pz = find_pull_zone_id(self.api_key, host)
        if not pz:
            fail(f"No pull zone has the hostname {host}; nothing purged" + (f" ({why})" if why else ""))
        http("POST", f"{API}/pullzone/{pz}/purgeCache", self.headers)
        print(f"Purged pull zone {pz} ({host})" + (f": {why}" if why else ""), flush=True)

    def urls(self, urls):
        if len(urls) > MAX_URL_PURGES:
            return self.zone(f"{len(urls)} URLs is more than {MAX_URL_PURGES}")
        for url in urls:
            try:
                http("POST", f"{API}/purge?url={urllib.parse.quote(url, safe='')}&async=false", self.headers)
            except urllib.error.HTTPError as e:
                if e.code in (400, 403, 405, 422) and url.endswith("*"):
                    print(f"::warning::Prefix purge of {url} refused ({e.code}); purging the whole pull zone", flush=True)
                    return self.zone("prefix purge refused")
                raise
        print(f"Purged {len(urls)} URL(s)", flush=True)


def main():
    api_key = env("INPUT_API_KEY") or env("BUNNY_API_KEY")
    zone_name = env("INPUT_ZONE")
    public = env("INPUT_PUBLIC_URL").rstrip("/")
    folder = env("INPUT_DIR", ".") or "."
    full_input = env("INPUT_FULL", "auto").lower()
    excludes = parse_excludes(env("INPUT_EXCLUDE"))
    event = env("EVENT_NAME")
    before = env("BEFORE_SHA")
    purge_input = env("INPUT_PURGE")

    if purge_input and event != "push":
        # Manual purge (workflow_dispatch): nothing is built, uploaded or deleted.
        if not public:
            fail("purge needs public-url")
        if not api_key:
            fail("BUNNY_API_KEY is not set (add it as an organisation or repository secret)")
        targets = purge_targets(purge_input, public)
        print(f"Purge only ({event or 'manual'} run): "
              + ("the whole pull zone" if targets == "all" else f"{len(targets)} URL(s): " + " ".join(targets)), flush=True)
        purger = Purger(api_key, public)
        purger.zone("purge: all") if targets == "all" else purger.urls(targets)
        print("Done", flush=True)
        return
    if purge_input:
        print("::notice::The purge input is ignored on pushes (a push purges the files it changes)", flush=True)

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

    skipped = [p for p in uploads if excluded(p, excludes)]
    uploads = [p for p in uploads if not excluded(p, excludes)]

    print(f"{'Full' if full else 'Incremental'} sync to '{zone_name}': {len(uploads)} upload(s), {len(deletes)} delete(s)"
          + (f", {len(skipped)} excluded" if skipped else ""), flush=True)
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

    # Purge: changed URLs after a push (source mode) or the whole pull zone
    # (build mode). A full source sync purges nothing, so a first upload doesn't
    # empty the live cache.
    if event != "push":
        # Manual runs (first sync, repairs) never purge: the pull zone may still
        # serve another origin, and a purge then just reloads everything from it.
        print("Not purging on a manual run (set the purge input to purge)", flush=True)
    elif public and build_mode:
        # Build output has no reliable change list: purge the whole pull zone.
        host = urllib.parse.urlparse(public).hostname or ""
        pz = find_pull_zone_id(api_key, host)
        if pz:
            http("POST", f"{API}/pullzone/{pz}/purgeCache", {"AccessKey": api_key})
            print(f"Purged pull zone {pz}", flush=True)
        else:
            print("::warning::No pull zone has the public-url hostname; nothing purged", flush=True)
    elif public and not full:
        # Embeds load these with query strings (app.js?instanceId=...); purging
        # the bare URL clears those variants too (see the docstring).
        Purger(api_key, public).urls([f"{public}/{quote(rel)}" for rel in uploads + deletes])
    print("Done", flush=True)


if __name__ == "__main__":
    main()
