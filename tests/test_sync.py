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
    purge_429s = 0  # answer this many purge requests with 429 first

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

    def do_GET(self):
        self._record()
        host = f"http://127.0.0.1:{self.server.server_port}"
        if self.path.startswith("/storagezone"):
            return self._send(200, [{"Name": ZONE, "Password": "fake-password", "StorageHostname": host}])
        if self.path.startswith("/pullzone"):
            return self._send(200, [{"Id": 7, "Hostnames": [{"Value": "cdn.example.test"}]}])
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
        self._send(200)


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
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeBunny)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.api = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeBunny.calls = []
        FakeBunny.purge_429s = 0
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

    def run_sync(self, event, exclude="", folder=".", before=""):
        env = {
            **os.environ,
            "BUNNY_API_BASE": self.api,
            "INPUT_API_KEY": "fake-api-key",
            "INPUT_ZONE": ZONE,
            "INPUT_PUBLIC_URL": "https://cdn.example.test",
            "INPUT_DIR": folder,
            "INPUT_FULL": "auto",
            "INPUT_EXCLUDE": exclude,
            "EVENT_NAME": event,
            "BEFORE_SHA": before,
            "BUNNY_RETRY_SCALE": "0.001",
        }
        out = subprocess.run([sys.executable, SYNC], cwd=self.repo, env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        return out.stdout

    def storage(self, method):
        prefix = f"/{ZONE}/"
        return sorted(p[len(prefix):] for m, p in FakeBunny.calls if m == method and p.startswith(prefix))

    def purged(self):
        return sorted(
            urllib.parse.parse_qs(urllib.parse.urlparse(p).query)["url"][0]
            for m, p in FakeBunny.calls
            if m == "POST" and p.startswith("/purge")
        )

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


if __name__ == "__main__":
    unittest.main()
