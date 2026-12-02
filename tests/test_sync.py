"""Tests for sync.py. Run with: python3 -m unittest discover -s tests"""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import sync  # noqa: E402
from sync import CHANGED, ERROR, FRESH, STALE, UNSURE, Edge, Seen, Target  # noqa: E402


def sha(data):
    return hashlib.sha256(data).hexdigest()


OLD, NEW = b"old widget", b"new widget"
UP = Target("w.js", "https://cdn.example/w.js", sha(NEW))
GONE = Target("gone.js", "https://cdn.example/gone.js", None)


def seen(body, status=200, cache="MISS", storage="SG-1"):
    return Seen(status, sha(body), cache, storage)


class ClassifyTest(unittest.TestCase):
    def test_upload(self):
        before = seen(OLD)
        self.assertEqual(sync.classify(seen(NEW), UP, before), FRESH)
        self.assertEqual(sync.classify(seen(OLD), UP, before), STALE)
        self.assertEqual(sync.classify(seen(OLD), UP, None), STALE)
        self.assertEqual(sync.classify(seen(b"", 404), UP, seen(b"", 404)), STALE)  # new file not there yet
        # Optimised by the CDN: neither the upload nor what was served before.
        self.assertEqual(sync.classify(seen(b"minified new"), UP, seen(b"minified old")), CHANGED)
        self.assertEqual(sync.classify(seen(b"minified old"), UP, seen(b"minified old")), STALE)
        self.assertEqual(sync.classify(seen(b"minified new"), UP, seen(b"", 404)), CHANGED)

    def test_delete(self):
        self.assertEqual(sync.classify(seen(b"", 404), GONE), FRESH)
        self.assertEqual(sync.classify(seen(b"", 410), GONE), FRESH)
        self.assertEqual(sync.classify(seen(OLD), GONE), STALE)

    def test_cannot_tell(self):
        # A hit on a never-used query string means the pull zone ignores query strings.
        self.assertEqual(sync.classify(seen(OLD, cache="HIT"), UP, seen(OLD)), UNSURE)
        self.assertEqual(sync.classify(seen(OLD, cache="HIT"), GONE), UNSURE)
        self.assertEqual(sync.classify(seen(b"", 403), UP), UNSURE)
        # Without the cache-busting query (after the purge), a hit is what visitors get.
        self.assertEqual(sync.classify(seen(OLD, cache="HIT"), UP, seen(OLD), busted=False), STALE)
        self.assertEqual(sync.classify(seen(NEW, cache="HIT"), UP, seen(OLD), busted=False), FRESH)

    def test_errors(self):
        self.assertEqual(sync.classify(None, UP), ERROR)
        self.assertEqual(sync.classify(seen(b"", 503), UP), ERROR)
        self.assertEqual(sync.classify(seen(b"", 429), UP), ERROR)


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


EU, SG = Edge("Frankfurt", "192.0.2.1"), Edge("Singapore", "192.0.2.2")


class WaitUntilLiveTest(unittest.TestCase):
    def run_wait(self, answer, timeout=600, reupload=None, targets=(UP,)):
        t = FakeTime()
        with contextlib.redirect_stdout(io.StringIO()):
            last = sync.wait_until_live(list(targets), [EU, SG], timeout, {(UP, EU): seen(OLD), (UP, SG): seen(OLD)},
                                        reupload, probe=lambda e, tg, busted: answer(e, t), clock=t.clock, sleep=t.sleep)
        return last, t

    def test_waits_for_a_slow_region(self):
        last, t = self.run_wait(lambda e, t: seen(NEW if e is EU or t.now > 30 else OLD))
        self.assertEqual({s for s, _ in last.values()}, {FRESH})
        self.assertGreater(t.now, 30)
        self.assertLess(t.now, 60)

    def test_uploads_again_when_a_region_misses_the_upload(self):
        # 2 Dec 2026: Singapore kept the old file for 8+ minutes until the same file was uploaded again.
        uploads = []
        last, t = self.run_wait(lambda e, t: seen(NEW if e is EU or uploads else OLD), reupload=uploads.append)
        self.assertEqual(len(uploads), 1)
        self.assertEqual([tg.rel for tg in uploads[0]], ["w.js"])
        self.assertGreaterEqual(t.now, sync.REUPLOAD_AFTER)
        self.assertEqual(last[(UP, SG)][0], FRESH)

    def test_gives_up_after_the_timeout(self):
        uploads = []
        last, t = self.run_wait(lambda e, t: seen(NEW if e is EU else OLD), timeout=300, reupload=uploads.append)
        self.assertEqual(last[(UP, SG)][0], STALE)
        self.assertEqual(last[(UP, EU)][0], FRESH)
        self.assertEqual(t.now, 300)
        self.assertEqual(len(uploads), 2)  # at about 120s and 240s

    def test_stops_asking_an_edge_that_never_answers(self):
        last, t = self.run_wait(lambda e, t: seen(NEW) if e is EU else None)
        self.assertEqual(last[(UP, SG)][0], ERROR)
        self.assertLess(t.now, 120)


# --- End to end against a fake Bunny (API, storage, one replica region and a CDN edge) ------------


class FakeBunny:
    """Storage zone with a main region and a replica the CDN reads from, plus a caching edge.

    `replicate(fake, path, nth_put)` decides when a PUT reaches the replica: return True to copy
    it now, an int n to copy it after n more CDN reads, or False to never copy it.
    """

    def __init__(self, replicate):
        self.replicate = replicate
        self.main, self.replica, self.cache = {}, {}, {}
        self.puts, self.purges, self.cdn_reads = [], [], 0
        self.consistent_at_purge = []
        self.lag = {}  # path -> [reads left, body]
        self.purge_works = True
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, status, body=b"", headers=None):
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                u = urllib.parse.urlsplit(self.path)
                if u.path == "/api/storagezone":
                    zone = {"Name": "zone", "Password": "pw", "StorageHostname": f"http://127.0.0.1:{fake.port}/storage",
                            "Region": "DE", "ReplicationRegions": ["SG"]}
                    return self.send(200, json.dumps([zone]).encode(), {"Content-Type": "application/json"})
                if u.path == "/api/pullzone":
                    return self.send(200, json.dumps([{"Id": 7, "Hostnames": [{"Value": "127.0.0.1"}]}]).encode(),
                                     {"Content-Type": "application/json"})
                if u.path == "/doh":
                    return self.send(200, json.dumps({"Answer": [{"type": 1, "data": "127.0.0.1"}]}).encode(),
                                     {"Content-Type": "application/json"})
                if u.path.startswith("/cdn/"):
                    return self.send(*fake.edge(u.path[5:], self.path))
                self.send(404)

            def do_PUT(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fake.store(self.path, body)
                self.send(201)

            def do_DELETE(self):
                fake.store(self.path, None)
                self.send(200)

            def do_POST(self):
                u = urllib.parse.urlsplit(self.path)
                with fake.lock:
                    fake.consistent_at_purge.append(fake.replica == fake.main)
                    fake.purges.append(self.path)
                    if fake.purge_works:
                        if u.path == "/api/purge":
                            url = urllib.parse.parse_qs(u.query)["url"][0]
                            fake.cache.pop(urllib.parse.urlsplit(url).path, None)
                        else:
                            fake.cache.clear()
                self.send(200)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def seed(self, path, body):
        self.main[path] = self.replica[path] = self.cache[f"/cdn/{path}"] = body

    def store(self, raw_path, body):
        assert raw_path.startswith("/storage/zone/")
        path = urllib.parse.unquote(raw_path[len("/storage/zone/"):])
        with self.lock:
            self.puts.append(path)
            self.main[path] = body
            when = self.replicate(self, path, self.puts.count(path))
            if when is True:
                self.replica[path] = body
            elif when:
                self.lag[path] = [when, body]

    def edge(self, path, full):
        with self.lock:
            self.cdn_reads += 1
            key = full  # the edge caches each URL (query included) separately
            if key in self.cache:
                body, hit = self.cache[key], "HIT"
            else:
                if path in self.lag:
                    self.lag[path][0] -= 1
                    if self.lag[path][0] <= 0:
                        self.replica[path] = self.lag.pop(path)[1]
                body, hit = self.replica.get(path), "MISS"
                self.cache[key] = body
        headers = {"CDN-Cache": hit, "CDN-StorageServer": "SG-1"}
        return (404, b"", headers) if body is None else (200, body, headers)


class EndToEndTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.git("init", "-q")
        self.commit({"w.js": OLD, "gone.js": OLD})
        self.first = self.git("rev-parse", "HEAD").strip()
        self.cwd = os.getcwd()
        os.chdir(self.repo)
        for name, value in {"POLL_FIRST": 0.01, "POLL_MAX": 0.02, "REUPLOAD_AFTER": 0.2, "POST_PURGE_TIMEOUT": 0.5,
                            "EDGE_SUBNETS": {"Test": "192.0.2.0/24"}}.items():
            p = mock.patch.object(sync, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        os.chdir(self.cwd)
        subprocess.run(["rm", "-rf", self.repo], check=True)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def commit(self, files):
        for name, body in files.items():
            if body is None:
                os.remove(os.path.join(self.repo, name))
            else:
                with open(os.path.join(self.repo, name), "wb") as f:
                    f.write(body)
        self.git("add", "-A")
        self.git("commit", "-qm", "change")

    def deploy(self, fake, event="push", timeout="2"):
        environ = {"INPUT_API_KEY": "key", "INPUT_ZONE": "zone", "INPUT_PUBLIC_URL": f"http://127.0.0.1:{fake.port}/cdn",
                   "INPUT_DIR": ".", "INPUT_FULL": "auto", "INPUT_VERIFY_TIMEOUT": timeout, "EVENT_NAME": event,
                   "BEFORE_SHA": self.first}
        out = io.StringIO()
        code = 0
        with mock.patch.dict(os.environ, environ), mock.patch.object(sync, "API", f"http://127.0.0.1:{fake.port}/api"), \
                mock.patch.object(sync, "DOH", f"http://127.0.0.1:{fake.port}/doh"), contextlib.redirect_stdout(out):
            try:
                sync.main()
            except SystemExit as e:
                code = e.code
        fake.server.shutdown()
        return code, out.getvalue()

    def live_fake(self, replicate):
        fake = FakeBunny(replicate)
        fake.seed("w.js", OLD)
        fake.seed("gone.js", OLD)
        return fake

    def test_purges_only_once_the_replica_has_the_new_file(self):
        self.commit({"w.js": NEW})
        fake = self.live_fake(lambda f, path, n: 4)  # replica gets the upload after 4 CDN reads
        code, out = self.deploy(fake)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.puts, ["w.js"])
        self.assertEqual(len(fake.purges), 1)
        self.assertEqual(fake.consistent_at_purge, [True])
        self.assertEqual(fake.cache["/cdn/w.js"], NEW)  # visitors now get the new file
        self.assertIn("Purge confirmed", out)

    def test_replays_2_dec_2026(self):
        # The first upload never reached the replica; uploading the same file again fixed it.
        self.commit({"w.js": NEW})
        fake = self.live_fake(lambda f, path, n: n > 1)
        code, out = self.deploy(fake)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.puts, ["w.js", "w.js"])
        self.assertEqual(fake.consistent_at_purge, [True])
        self.assertEqual(fake.cache["/cdn/w.js"], NEW)

    def test_fails_without_purging_when_the_replica_stays_old(self):
        self.commit({"w.js": NEW})
        fake = self.live_fake(lambda f, path, n: False)
        code, out = self.deploy(fake, timeout="1")
        self.assertEqual(code, 1)
        self.assertEqual(fake.purges, [])
        self.assertGreater(len(fake.puts), 1)  # it tried uploading again
        self.assertIn("::error::Still the previous version after 1s: w.js at", out)
        self.assertEqual(fake.cache["/cdn/w.js"], OLD)  # every edge still serves the same (old) version

    def test_waits_for_a_deleted_file_to_disappear(self):
        self.commit({"gone.js": None})
        fake = self.live_fake(lambda f, path, n: 3)
        code, out = self.deploy(fake)
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.consistent_at_purge, [True])
        self.assertIsNone(fake.cache["/cdn/gone.js"])

    def test_fails_when_the_purge_does_not_take(self):
        self.commit({"w.js": NEW})
        fake = self.live_fake(lambda f, path, n: True)
        fake.purge_works = False
        code, out = self.deploy(fake)
        self.assertEqual(code, 1)
        self.assertIn("::error::Still the previous version after purging", out)

    def test_manual_runs_neither_check_nor_purge(self):
        fake = self.live_fake(lambda f, path, n: True)
        code, out = self.deploy(fake, event="workflow_dispatch")
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.purges, [])
        self.assertEqual(fake.cdn_reads, 0)
        self.assertIn("Not purging on a manual run", out)

    def test_verify_timeout_0_purges_straight_away(self):
        self.commit({"w.js": NEW})
        fake = self.live_fake(lambda f, path, n: False)
        code, out = self.deploy(fake, timeout="0")
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.cdn_reads, 0)
        self.assertEqual(len(fake.purges), 1)


if __name__ == "__main__":
    unittest.main()
