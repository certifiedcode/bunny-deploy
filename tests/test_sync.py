"""
Runs sync.py against a local stand-in for the Bunny API and storage (no
network, no key): python3 -m unittest discover -s tests
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SYNC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sync.py")
ZONE = "test-zone"


class FakeBunny(BaseHTTPRequestHandler):
    calls = []
    raw = []  # undecoded request paths
    purge_429s = 0  # answer this many purge requests with 429 first
    refuse_prefix = False  # answer prefix (URL*) purges with 400, like a Perma-Cache zone

    def log_message(self, *args):
        pass

    def _send(self, status, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        FakeBunny.calls.append((self.command, urllib.parse.unquote(self.path)))
        FakeBunny.raw.append((self.command, self.path))

    def do_GET(self):
        self._record()
        host = f"http://127.0.0.1:{self.server.server_port}"
        if self.path.startswith("/storagezone"):
            return self._send(200, [{"Name": ZONE, "Password": "fake-password", "StorageHostname": host}])
        if self.path.startswith("/pullzone"):
            # Like Bunny, search matches the zone's name, not its hostnames.
            zone = {"Id": 7, "Name": "certifiedcode", "Hostnames": [{"Value": "cdn.example.test"}]}
            search = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("search", [""])[0]
            return self._send(200, [zone] if search.lower() in zone["Name"] else [])
        self._send(404)

    def do_PUT(self):
        self._record()
        self._send(201)

    def do_DELETE(self):
        self._record()
        self._send(404 if "missing" in self.path else 200)

    def do_POST(self):
        self._record()
        if self.path.startswith("/purge") and FakeBunny.purge_429s > 0:
            FakeBunny.purge_429s -= 1
            return self._send(429)
        if self.path.startswith("/purge") and FakeBunny.refuse_prefix and urllib.parse.unquote(self.path).endswith("*&async=false"):
            return self._send(400, {"Message": "Wildcard purge is not supported"})
        self._send(204 if "/purgeCache" in self.path else 200)


class FakeServer(ThreadingHTTPServer):
    request_queue_size = 128  # sync.py uploads 16 files at a time


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write(root, rel, text="x"):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path) or root, exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class SyncTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = FakeServer(("127.0.0.1", 0), FakeBunny)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.api = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeBunny.calls = []
        FakeBunny.raw = []
        FakeBunny.purge_429s = 0
        FakeBunny.refuse_prefix = False
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "test")
        for rel in ["app.js", "README.md", "lib/util.js", "tests/a.test.js", "tests/fixtures/store.json", ".github/workflows/deploy.yml"]:
            write(self.repo, rel)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "one")
        self.first = git(self.repo, "rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def run_sync(self, event, exclude="", folder=".", before="", purge="", ok=True, public="https://cdn.example.test"):
        env = {
            **os.environ,
            "BUNNY_API_BASE": self.api,
            "INPUT_API_KEY": "fake-api-key",
            "INPUT_ZONE": ZONE,
            "INPUT_PUBLIC_URL": public,
            "INPUT_DIR": folder,
            "INPUT_FULL": "auto",
            "INPUT_EXCLUDE": exclude,
            "INPUT_PURGE": purge,
            "EVENT_NAME": event,
            "BEFORE_SHA": before,
            "BUNNY_RETRY_SCALE": "0.001",
        }
        out = subprocess.run([sys.executable, SYNC], cwd=self.repo, env=env, capture_output=True, text=True)
        if ok:
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        else:
            self.assertNotEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout + out.stderr

    def storage(self, method):
        prefix = f"/{ZONE}/"
        return sorted(p[len(prefix):] for m, p in FakeBunny.calls if m == method and p.startswith(prefix))

    def purged(self):
        return sorted(
            urllib.parse.parse_qs(urllib.parse.urlparse(p).query)["url"][0]
            for m, p in FakeBunny.calls
            if m == "POST" and p.startswith("/purge")
        )

    def zone_purges(self):
        return [p for m, p in FakeBunny.calls if m == "POST" and p.startswith("/pullzone/")]

    def test_full_sync_without_exclude_uploads_every_tracked_file(self):
        self.run_sync("workflow_dispatch")
        self.assertEqual(
            self.storage("PUT"),
            ["README.md", "app.js", "lib/util.js", "tests/a.test.js", "tests/fixtures/store.json"],
        )
        self.assertEqual(self.purged(), [])

    def test_full_sync_skips_excluded_folders_and_globs(self):
        out = self.run_sync("workflow_dispatch", exclude="tests/\n*.md")
        self.assertEqual(self.storage("PUT"), ["app.js", "lib/util.js"])
        self.assertEqual(self.storage("DELETE"), [])
        self.assertIn("3 excluded", out)

    def test_folder_pattern_matches_from_the_root_only(self):
        write(self.repo, "lib/tests/keep.js")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "nested")
        self.run_sync("workflow_dispatch", exclude="./tests/")
        self.assertIn("lib/tests/keep.js", self.storage("PUT"))
        self.assertNotIn("tests/a.test.js", self.storage("PUT"))

    def test_push_moving_tests_into_github_deletes_and_purges_the_old_copies(self):
        # The embedded-site-api case: tests/ moves to .github/tests/ in the same
        # push that adds exclude: tests/. The old copies must still be deleted.
        os.makedirs(os.path.join(self.repo, ".github"), exist_ok=True)
        git(self.repo, "mv", "tests", ".github/tests")
        write(self.repo, "app.js", "changed")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        self.run_sync("push", exclude="tests/", before=self.first)
        self.assertEqual(self.storage("PUT"), ["app.js"])
        self.assertEqual(self.storage("DELETE"), ["tests/a.test.js", "tests/fixtures/store.json"])
        self.assertEqual(
            self.purged(),
            [
                "https://cdn.example.test/app.js",
                "https://cdn.example.test/tests/a.test.js",
                "https://cdn.example.test/tests/fixtures/store.json",
            ],
        )

    def test_purges_that_get_429_are_retried(self):
        # 23 URL purges in a row got "429 Too Many Requests" on 23 Dec 2026 and the
        # run stopped with one URL unpurged.
        git(self.repo, "rm", "-q", "-r", "tests")
        git(self.repo, "commit", "-q", "-m", "two")
        FakeBunny.purge_429s = 3
        self.run_sync("push", before=self.first)
        self.assertEqual(self.storage("DELETE"), ["tests/a.test.js", "tests/fixtures/store.json"])
        self.assertEqual(
            self.purged(),
            [
                "https://cdn.example.test/tests/a.test.js",
                "https://cdn.example.test/tests/a.test.js",
                "https://cdn.example.test/tests/a.test.js",
                "https://cdn.example.test/tests/a.test.js",
                "https://cdn.example.test/tests/fixtures/store.json",
            ],
        )

    def test_push_adding_an_excluded_file_uploads_nothing(self):
        write(self.repo, "tests/new.test.js")
        write(self.repo, "tests/a.test.js", "changed")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        out = self.run_sync("push", exclude="tests/", before=self.first)
        self.assertEqual(self.storage("PUT"), [])
        self.assertEqual(self.purged(), [])
        self.assertIn("Nothing to deploy", out)

    def test_push_without_exclude_is_unchanged(self):
        write(self.repo, "tests/new.test.js")
        git(self.repo, "rm", "-q", "lib/util.js")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        self.run_sync("push", before=self.first)
        self.assertEqual(self.storage("PUT"), ["tests/new.test.js"])
        self.assertEqual(self.storage("DELETE"), ["lib/util.js"])

    def test_build_mode_applies_exclude_to_paths_inside_the_folder(self):
        write(self.repo, "dist/app.js")
        write(self.repo, "dist/app.js.map")
        write(self.repo, "dist/tests/t.js")
        self.run_sync("push", exclude="tests/ *.map", folder="dist", before=self.first)
        self.assertEqual(self.storage("PUT"), ["app.js"])

    # --- manual purge input and pull zone lookup (23 Dec 2026) --------------
    # A bare-URL purge clears every query-string variant on Bunny (checked live
    # on js.certifiedcode.io), so pushes keep purging exact URLs.

    def test_push_purges_exact_urls_encoded_once(self):
        write(self.repo, "app.js", "changed")
        write(self.repo, "lib/new file.js")
        git(self.repo, "rm", "-q", "lib/util.js")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        out = self.run_sync("push", before=self.first)
        self.assertEqual(
            self.purged(),
            [
                "https://cdn.example.test/app.js",
                "https://cdn.example.test/lib/new file.js",
                "https://cdn.example.test/lib/util.js",
            ],
        )
        # What Bunny gets: the url parameter decodes to .../lib/new%20file.js
        sent = [urllib.parse.parse_qs(urllib.parse.urlparse(p).query)["url"][0] for m, p in FakeBunny.raw if p.startswith("/purge")]
        self.assertIn("https://cdn.example.test/lib/new%20file.js", sent)
        self.assertEqual(self.zone_purges(), [])
        self.assertIn("Purged 3 URL(s)", out)

    def test_push_with_more_than_300_changes_purges_the_pull_zone(self):
        for i in range(301):
            write(self.repo, f"many/f{i}.js")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        out = self.run_sync("push", before=self.first)
        self.assertEqual(len(self.storage("PUT")), 301)
        self.assertEqual(self.purged(), [])
        self.assertEqual(self.zone_purges(), ["/pullzone/7/purgeCache"])
        self.assertIn("301 URLs is more than 300", out)

    def test_manual_purge_of_paths_purges_only(self):
        out = self.run_sync(
            "workflow_dispatch",
            purge="cursors/app.js, /guard.js\nhttps://cdn.example.test/ecwid-gdpr/ tests/* cursors/app.js",
        )
        self.assertEqual(self.storage("PUT"), [])
        self.assertEqual(self.storage("DELETE"), [])
        self.assertEqual(
            self.purged(),
            [
                "https://cdn.example.test/cursors/app.js",
                "https://cdn.example.test/ecwid-gdpr/*",
                "https://cdn.example.test/guard.js",
                "https://cdn.example.test/tests/*",
            ],
        )
        self.assertEqual(self.zone_purges(), [])
        self.assertIn("Purge only", out)

    def test_refused_prefix_purge_falls_back_to_the_pull_zone(self):
        FakeBunny.refuse_prefix = True
        out = self.run_sync("workflow_dispatch", purge="app.js tests/")
        self.assertEqual(self.purged(), ["https://cdn.example.test/app.js", "https://cdn.example.test/tests/*"])
        self.assertEqual(self.zone_purges(), ["/pullzone/7/purgeCache"])
        self.assertIn("refused (400)", out)

    def test_manual_purge_all_purges_the_pull_zone_found_by_hostname(self):
        out = self.run_sync("workflow_dispatch", purge="all")
        self.assertEqual(self.storage("PUT"), [])
        self.assertEqual(self.purged(), [])
        self.assertEqual(self.zone_purges(), ["/pullzone/7/purgeCache"])
        # "cdn" and the hostname don't match the zone's name; the full list does.
        lookups = [p for m, p in FakeBunny.calls if m == "GET" and p.startswith("/pullzone")]
        self.assertEqual(len(lookups), 3, lookups)
        self.assertIn("Purged pull zone 7 (cdn.example.test)", out)

    def test_manual_purge_refuses_other_hosts_query_strings_and_dotdot(self):
        for bad in ["https://other.example.test/app.js", "app.js?instanceId=x", "../app.js"]:
            FakeBunny.calls = []
            self.run_sync("workflow_dispatch", purge=bad, ok=False)
            self.assertEqual(self.purged(), [], bad)
            self.assertEqual(self.zone_purges(), [], bad)

    def test_manual_run_without_purge_still_syncs_and_never_purges(self):
        out = self.run_sync("workflow_dispatch")
        self.assertEqual(len(self.storage("PUT")), 5)
        self.assertEqual(self.purged(), [])
        self.assertEqual(self.zone_purges(), [])
        self.assertIn("Not purging on a manual run", out)

    def test_push_ignores_the_purge_input(self):
        write(self.repo, "app.js", "changed")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "two")
        out = self.run_sync("push", before=self.first, purge="all")
        self.assertEqual(self.storage("PUT"), ["app.js"])
        self.assertEqual(self.purged(), ["https://cdn.example.test/app.js"])
        self.assertEqual(self.zone_purges(), [])
        self.assertIn("ignored on pushes", out)

    def test_build_mode_push_purges_the_zone_found_by_hostname(self):
        write(self.repo, "dist/app.js")
        out = self.run_sync("push", folder="dist", before=self.first)
        self.assertEqual(self.zone_purges(), ["/pullzone/7/purgeCache"])
        self.assertEqual(self.purged(), [])
        self.assertIn("Purged pull zone 7 (cdn.example.test): build output", out)

    # --- build mode: a missing pull zone fails the job (v1.3.1) -------------
    # Build-mode pushes used to print a warning and pass when no pull zone had
    # public-url's hostname, so a typo in public-url left the old build cached
    # with a green run. Every other purge path already failed.

    def test_build_mode_push_fails_when_no_pull_zone_has_the_hostname(self):
        write(self.repo, "dist/app.js")
        out = self.run_sync("push", folder="dist", before=self.first, public="https://typo.example.test", ok=False)
        self.assertEqual(self.storage("PUT"), ["app.js"])  # uploaded first, as before
        self.assertEqual(self.zone_purges(), [])
        self.assertEqual(self.purged(), [])
        self.assertIn("::error::No pull zone has the hostname typo.example.test; nothing purged (build output)", out)
        self.assertNotIn("Done", out)

    def test_build_mode_push_without_public_url_uploads_and_skips_the_purge(self):
        write(self.repo, "dist/app.js")
        out = self.run_sync("push", folder="dist", before=self.first, public="")
        self.assertEqual(self.storage("PUT"), ["app.js"])
        self.assertEqual(self.zone_purges(), [])
        self.assertEqual([p for m, p in FakeBunny.calls if m == "GET" and p.startswith("/pullzone")], [])
        self.assertIn("Done", out)


if __name__ == "__main__":
    unittest.main()
