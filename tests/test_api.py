"""Black-box tests for the Ixian server. No network media."""

import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from bench_cache import populate
from server import request, serve, server_process

STUB = r"""#!/bin/sh
set -eu
if [ "$1" = --version ]; then echo fixture; exit 0; fi
if [ "$1" = -J ]; then
  echo '{"entries":[{"title":"Test","formats":[{"height":720,"url":"secret"}]}]}'
  exit 0
fi
saved=
while [ "$1" != -- ]; do
  case "$1" in
    --print-to-file) saved="$3"; shift 2 ;;
    -o) dir=${2%/*}; shift ;;
    --cookies) test -s "$2"; shift ;;
  esac
  shift
done
echo "$2" >> "$HOME/calls"
case "$2" in
  */blocked) echo 'HTTP Error 429' >&2; exit 1 ;;
  */slow) sleep 5 ;;
  */gated) while [ ! -f "$HOME/release" ]; do sleep 0.02; done ;;
  */orphan) sleep 20 >/dev/null & echo $! > "$HOME/child" ;;
  */timeout) sleep 20 & echo $! > "$HOME/child"; wait ;;
  */shared) sleep 0.3 ;;
esac
file="$dir/clip test.mp4"
printf 'contents' > "$file"
if [ -n "$saved" ]; then echo "$file" > "$saved"; else echo "$file"; fi
"""
URL = "https://youtu.be/fixture"
BODY = {"url": URL}
GET = "/download?" + urlencode(BODY)


def call(base, path, method="GET", body=None, **headers):
    if isinstance(body, dict):
        body = json.dumps(body)
        headers["Content-Type"] = "application/json"
    conn = HTTPConnection(urlsplit(base).netloc, timeout=8)
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        if data and response.headers.get_content_type() == "application/json":
            data = json.loads(data)
        return response.status, response.headers, data
    finally:
        conn.close()


def wait_until(predicate):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for server state")


class Api(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / "cache"

    def server(self, **settings):
        return serve(self.root, STUB, cache=self.cache, settings=settings)

    def test_health_identifies_blood(self):
        with self.server() as base:
            health = request(base, "/healthz")
            self.assertEqual(health["implementation"], "blood")
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["ytdlp_version"], "fixture")
            self.assertRegex(health["version"], r"^\d+\.\d+\.\d+$")

    def test_validation_metadata_and_soft_errors(self):
        with self.server() as base:
            for body in [
                {"url": "https://x.com.evil.example/a", "platform": "x"},
                {"url": "https://x.com@evil.example/a"},
                {"url": "file://youtube.com/a"},
                {**BODY, "mode": "video", "audio_format": "mp3"},
                {**BODY, "item": 0}, {**BODY, "embed": ["bad"]},
                {**BODY, "timeoutMs": 600001},
            ]:
                with self.subTest(body=body):
                    self.assertEqual(call(base, "/download", "POST", body)[0], 400)
            self.assertEqual(call(base, GET + "&x_cookies=hidden")[0], 400)
            self.assertEqual(call(base, GET + "&quality=bad&soft=1")[2]["code"], 400)
            self.assertFalse((self.root / "calls").exists())
            status, headers, error = call(
                base, "/download?url=https://youtu.be/blocked",
                **{"User-Agent": "Shortcuts/1", "X-Request-ID": "abc"},
            )
            self.assertEqual((status, headers["X-Request-ID"], error["code"]), (200, "abc", 429))
            info = request(base, "/info", BODY)
            self.assertEqual(info["title"], "Test")
            self.assertEqual(info["formats"][0]["height"], 720)
            self.assertNotIn("secret", json.dumps(info))
            self.assertEqual(request(base, "/cache/stats")["entries"], 0)

    def test_share_links_and_distinct_path_segments(self):
        with self.server() as base:
            for url in [
                "https://youtube.com/watch?v=clip",
                "https://youtu.be/clip?si=share",
                "https://youtube.com/a/%2e%2E/watch?v=clip#t=1",
                "https://www.youtube.com/%73horts/clip/?utm_source=link",
                "https://www.youtube.com/live//clip/",
                "https://x.com/a%2Fb",
                "https://x.com/a%252Fb",
                "https://x.com/a/b",
            ]:
                self.assertEqual(request(base, "/download", {"url": url}), b"contents")
            stats = request(base, "/cache/stats")
            self.assertEqual((stats["entries"], stats["hits"]), (4, 4))

    def test_reads_pre_migration_cache_without_downloading(self):
        # Object and key written by the Rust server for https://youtu.be/fixture?si=share.
        key = "b1a06eaaa3021e1df90135ed8bcc796a590ff92feb880fc83c28fd93552a3945"
        obj = self.cache / "objects" / key
        obj.mkdir(parents=True)
        now = int(time.time())
        (obj / "meta.json").write_text(json.dumps({
            "key": key, "file": "data.mp4", "name": "example.mp4", "size": 1,
            "content_type": "video/mp4", "platform": "youtube",
            "created": now, "last_used": now * 1_000_000,
        }))
        (obj / "data.mp4").write_bytes(b"a")
        with self.server() as base:
            self.assertEqual(request(base, GET), b"a")
            self.assertEqual(request(base, "/cache/stats")["hits"], 1)
            self.assertFalse((self.root / "calls").exists())

    def test_range_conditional_restart_and_lru(self):
        with self.server(CACHE_MAX_BYTES="16") as base:
            status, headers, data = call(base, GET)
            self.assertEqual((status, data), (200, b"contents"))
            self.assertEqual(headers["X-Ixian-Platform"], "youtube")
            self.assertIn("clip%20test.mp4", headers["Content-Disposition"])
            self.assertEqual(call(base, GET, "HEAD")[1]["Content-Length"], "8")
            self.assertEqual(call(base, GET, Range="bytes=2-4")[2], b"nte")
            self.assertEqual(call(base, GET, Range="bytes=100-")[0], 416)
            self.assertEqual(call(base, GET, **{"If-None-Match": headers["ETag"]})[0], 304)
            request(base, GET + "&item=2")
            request(base, "/download", {"url": "https://www.youtube.com/shorts/fixture?si=abc"})
            self.assertEqual(request(base, "/cache/stats")["misses"], 2)
        with self.server(CACHE_MAX_BYTES="16") as base:
            request(base, GET + "&item=3")
            request(base, GET)
            stats = request(base, "/cache/stats")
            self.assertEqual((stats["entries"], stats["hits"], stats["evictions"]), (2, 1, 1))

    def test_multi_batch_clears_and_restart(self):
        with self.server(BLOOD_THREADS="1") as base:
            for i in range(50):
                request(base, "/download", {"url": f"https://youtu.be/clip{i}"})
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: call(base, "/cache", "DELETE"), range(2)))
            self.assertTrue(all(status == 200 for status, _, _ in results))
            self.assertEqual(sum(body["cleared"] for _, _, body in results), 50)
            self.assertEqual(sum(body["bytes"] for _, _, body in results), 400)
            self.assertEqual(request(base, "/cache/stats")["entries"], 0)
            self.assertFalse(list((self.cache / "staging").iterdir()))
            self.assertEqual(request(base, GET), b"contents")
        with self.server() as base:
            self.assertEqual(request(base, "/cache/stats")["entries"], 1)

    def test_shutdown_during_cache_clear(self):
        populate(self.cache, 1000)
        with server_process(self.root, STUB, cache=self.cache) as (base, process):
            clients = [HTTPConnection(urlsplit(base).netloc, timeout=5) for _ in range(2)]
            for conn in clients:
                self.addCleanup(conn.close)
                conn.request("DELETE", "/cache")
            # The snapshot is out of the live index while batches are being removed.
            wait_until(lambda: request(base, "/cache/stats")["entries"] == 0)
            process.terminate()
            for conn in clients:
                response = conn.getresponse()
                self.assertEqual(response.status, 503)
                self.assertEqual(json.loads(response.read())["code"], 503)
        self.assertFalse(list((self.cache / "staging").iterdir()))
        remaining = len(list((self.cache / "objects").iterdir()))
        with self.server() as base:
            self.assertEqual(request(base, "/cache/stats")["entries"], remaining)

    def test_admin_auth_and_cookie_partition(self):
        with self.server(IXIAN_TOKEN="testing") as base:
            auth = {"Authorization": "Bearer testing"}
            path = "/cookies/youtube"
            self.assertEqual(call(base, "/cache/stats")[0], 401)
            self.assertEqual(call(base, path, "PUT", "sid=a")[0], 401)
            self.assertEqual(call(base, "/cookies/instagram", "PUT", "csrftoken=x", **auth)[0], 400)
            request(base, GET)
            self.assertEqual(call(base, path, "PUT", "sid=a", **auth)[0], 200)
            self.assertEqual((self.root / "ixian-cookies/youtube.txt").stat().st_mode & 0o777, 0o600)
            self.assertNotIn("sid", json.dumps(request(base, "/cookies")))
            request(base, GET)
            request(base, "/download", {**BODY, "cookies": {"youtube": "sid=a"}})
            self.assertTrue(call(base, path, "DELETE", **auth)[2]["deleted"])
            request(base, GET)
            stats = call(base, "/cache/stats", **{"X-Ixian-Token": "testing"})[2]
            self.assertEqual((stats["entries"], stats["hits"]), (2, 2))

    def test_single_flight_and_independent_job_file(self):
        with self.server(MAX_CONCURRENT="1") as base, ThreadPoolExecutor(1) as pool:
            body = {"url": "https://youtu.be/shared"}
            path = "/jobs/" + request(base, "/jobs", body)["id"]
            wait_until(lambda: request(base, path)["status"] == "running")
            future = pool.submit(request, base, "/download", body)
            short = call(base, "/download", "POST", {**body, "timeout_ms": 30})
            self.assertEqual(short[0], 504)
            self.assertEqual(future.result(), b"contents")
            wait_until(lambda: request(base, path)["status"] == "done")
            self.assertEqual(call(base, "/cache", "DELETE")[2]["cleared"], 1)
            self.assertEqual(call(base, path + "/file", Range="bytes=-3")[2], b"nts")
            self.assertEqual(len((self.root / "calls").read_text().splitlines()), 1)
            self.assertEqual(call(base, path, "DELETE")[0], 409)

    def test_cancelling_a_shared_job_releases_only_its_own_work(self):
        with self.server(MAX_CONCURRENT="1") as base:
            def submit(position):
                job = request(base, "/jobs", {"url": "https://youtu.be/gated"})
                self.assertEqual(job["position"], position)
                return "/jobs/" + job["id"]

            calls = self.root / "calls"
            producer = submit(1)
            wait_until(calls.exists)
            cancelled, next_job, follower = submit(1), submit(2), submit(3)
            self.assertEqual(call(base, cancelled, "DELETE")[2]["status"], "cancelled")
            self.assertEqual(request(base, producer)["status"], "running")
            self.assertEqual(request(base, next_job)["position"], 1)
            self.assertEqual(request(base, follower)["position"], 2)
            self.assertEqual(call(base, producer, "DELETE")[2]["status"], "cancelled")
            wait_until(lambda: len(calls.read_text().splitlines()) == 2)
            self.assertEqual(request(base, next_job)["status"], "running")
            self.assertEqual(request(base, follower)["position"], 1)
            (self.root / "release").touch()
            for path in (next_job, follower):
                wait_until(lambda: request(base, path)["status"] == "done")
                self.assertEqual(request(base, path + "/file"), b"contents")
            self.assertEqual(len(calls.read_text().splitlines()), 2)
            self.assertEqual(request(base, "/healthz")["active_jobs"], 0)
            self.assertEqual(request(base, "/cache/stats")["hits"], 1)

    def test_expired_job_leaves_cache_and_removes_private_files(self):
        with self.server(JOB_TTL_MS="500") as base:
            body = {**BODY, "youtube_cookies": "sid=fixture"}
            path = "/jobs/" + request(base, "/jobs", body)["id"]
            wait_until(lambda: request(base, path)["status"] == "done")
            self.assertEqual(request(base, path + "/file"), b"contents")
            scratch = self.root / "ixian-work"
            self.assertFalse(list(scratch.rglob("cookies.txt")))
            wait_until(lambda: call(base, path)[0] == 404)
            self.assertEqual(call(base, path + "/file")[0], 404)
            self.assertFalse(list(scratch.iterdir()))
            self.assertEqual(request(base, "/download", body), b"contents")
            self.assertEqual(request(base, "/cache/stats")["hits"], 1)

    def test_cookie_limits_and_failed_replacement_preserve_existing_session(self):
        with self.server() as base:
            path = "/cookies/instagram"
            self.assertEqual(call(base, path, "PUT", "sessionid=fixture")[0], 200)
            jar = self.root / "ixian-cookies/instagram.txt"
            original = jar.read_bytes()
            for invalid in ("csrftoken=x", ".instagram.com\tTRUE\t/\tTRUE\t1\tsessionid\tx"):
                self.assertEqual(call(base, path, "PUT", invalid)[0], 400)
                self.assertEqual(jar.read_bytes(), original)
            large = {**BODY, "youtube_cookies": "sid=" + "a" * 262144}
            for route in ("/download", "/jobs", "/info"):
                self.assertEqual(call(base, route, "POST", large)[0], 413)
            jar.write_bytes(b"a" * 1048577)
            self.assertEqual(call(base, "/jobs", "POST", {"url": "https://instagram.com/p/1"})[0], 413)
            self.assertFalse((self.root / "calls").exists())

    def test_queue_limit_and_cancellation(self):
        with self.server(MAX_CONCURRENT="1", MAX_QUEUE="1") as base:
            path = "/jobs/" + request(base, "/jobs", {"url": "https://youtu.be/slow"})["id"]
            wait_until(lambda: request(base, path)["status"] == "running")
            queued = "/jobs/" + request(base, "/jobs", BODY)["id"]
            self.assertEqual(request(base, queued)["position"], 1)
            self.assertEqual(call(base, "/jobs", "POST", BODY)[0], 429)
            self.assertEqual(call(base, queued, "DELETE")[2]["status"], "cancelled")
            self.assertEqual(call(base, GET)[0], 429)
            self.assertEqual(call(base, path, "DELETE")[2]["status"], "cancelled")
            self.assertEqual(request(base, GET), b"contents")
            self.assertEqual(request(base, "/healthz")["active_jobs"], 0)
            wait_until(lambda: not list((self.root / "ixian-work").iterdir()))

    def test_deadline_and_post_exit_process_cleanup(self):
        def child_gone():
            try:
                os.kill(int(pidfile.read_text()), 0)
            except ProcessLookupError:
                return True
            return False

        with self.server() as base:
            pidfile = self.root / "child"
            for name, timeout, expected in [("timeout", 500, 504), ("orphan", 4000, 200)]:
                status, _, _ = call(base, "/download", "POST", {
                    "url": f"https://youtu.be/{name}", "timeout_ms": timeout,
                })
                self.assertEqual(status, expected)
                wait_until(child_gone)
                pidfile.unlink()

    def test_chunked_request_and_connection_reuse(self):
        with self.server() as base:
            conn = HTTPConnection(urlsplit(base).netloc, timeout=5)
            self.addCleanup(conn.close)
            conn.request("POST", "/download", iter([b'{"url":', b'"https://youtu.be/fixture"}']),
                         {"Content-Type": "application/json"}, encode_chunked=True)
            sock = conn.sock
            self.assertEqual(conn.getresponse().read(), b"contents")
            for offset in range(3):
                conn.request("GET", GET, headers={"Range": f"bytes={offset}-{offset}"})
                self.assertIs(conn.sock, sock)
                response = conn.getresponse()
                self.assertEqual(response.status, 206)
                self.assertEqual(response.read(), b"contents"[offset:offset + 1])
            conn.request("GET", "/healthz")
            self.assertIs(conn.sock, sock)
            self.assertEqual(json.loads(conn.getresponse().read())["active_jobs"], 0)
