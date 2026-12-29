"""Offline YouTube extractor and Blood download policy regression tests."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from yt_dlp import YoutubeDL

from server import request, serve
from test_api import call, wait_until
from test_plugins import load_plugin


class PlayerCache(unittest.TestCase):
    def test_only_opted_in_versioned_player_is_reused_across_extractors(self):
        module = load_plugin("ixian_yt", "ixian_yt")
        url = "https://www.youtube.com/s/player/1234abcd/tv-player-ias.vflset/tv-player-ias.js"
        with tempfile.TemporaryDirectory() as tmp:
            def load(player, enabled=True):
                opts = {"cachedir": tmp, "quiet": True}
                if enabled:
                    opts["extractor_args"] = {"youtube": {"ixian_player_cache": ["1"]}}
                with YoutubeDL(opts, auto_init=False) as ydl:
                    return module.YoutubeIE(ydl)._load_player("fixture", player)

            with patch.object(module._YoutubeIE, "_load_player", side_effect=[
                "first", "disabled", "changed", "foreign", "query", "expired",
            ]) as upstream:
                self.assertEqual(load(url), "first")
                self.assertEqual(load(url), "first")
                self.assertEqual(load(url, False), "disabled")
                changed = url.replace("1234abcd", "abcdef12")
                self.assertEqual(load(changed), "changed")
                self.assertEqual(load(changed.replace("www.youtube.com", "example.org")), "foreign")
                self.assertEqual(load(changed + "?token=private"), "query")
                self.assertEqual(load(changed), "changed")
                with patch.object(module, "time", return_value=10**11):
                    self.assertEqual(load(changed), "expired")
                self.assertEqual(upstream.call_count, 6)


FAKE = r"""#!/bin/sh
set -eu
if [ "$1" = --version ]; then echo fixture; exit 0; fi
printf '%s\n' "$*" >> "$HOME/args"
case "$*" in
  *skip=hls*budget) sleep 0.3; echo 'No video formats found' >&2; exit 1 ;;
  *budget) sleep 0.3 ;;
  *skip=hls*limited) echo 'HTTP Error 429' >&2; exit 1 ;;
  *skip=hls*fallback|*skip=hls*job|*missing)
    echo 'ERROR: Requested format is not available.' >&2; exit 1 ;;
esac
if [ "$1" = -J ]; then echo '{"title":"fixture"}'; exit 0; fi
saved=
ext=mp4
while [ "$1" != -- ]; do
  case "$1" in
    --print-to-file) saved="$3"; shift 2 ;;
    -o) dir=${2%/*}; shift ;;
    --audio-format|--merge-output-format) ext="$2"; shift ;;
  esac
  shift
done
file="$dir/clip.$ext"
printf 'contents' > "$file"
if [ -n "$saved" ]; then echo "$file" > "$saved"; else echo "$file"; fi
"""


@unittest.skipUnless(os.environ.get("IXIAN_TEST_BLOOD"), "Blood-specific extraction policy")
class YoutubePolicy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def args(self):
        return (self.root / "args").read_text().splitlines()

    def test_fallback_once_for_download_and_job(self):
        with serve(self.root, FAKE, cache=self.root / "cache") as base:
            body = {"url": "https://youtu.be/fallback", "quality": "720"}
            self.assertEqual(request(base, "/download", body), b"contents")
            self.assertEqual(request(base, "/download", body), b"contents")
            job = request(base, "/jobs", {"url": "https://youtu.be/job"})
            path = "/jobs/" + job["id"]
            wait_until(lambda: request(base, path)["status"] == "done")
            self.assertEqual(request(base, path + "/file"), b"contents")
            self.assertEqual(["skip=hls" in a for a in self.args()], [True, False] * 2)
            self.assertEqual(request(base, "/healthz")["active_jobs"], 0)

    def test_errors_and_full_extraction(self):
        with serve(self.root, FAKE) as base:
            for name, code in [("limited", 429), ("missing", 400)]:
                self.assertEqual(call(base, "/download?url=https://youtu.be/" + name)[0], code)
            self.assertEqual(len(self.args()), 3)
            body = {"url": "https://youtu.be/full"}
            for extra in [{"format": "best"}, {"mode": "audio"}, {"container": "webm"},
                          {"embed": "subs"}, {"url": "https://x.com/x/status/321"},
                          {"youtube_cookies": "x=y"}]:
                request(base, "/download", {**body, **extra})
                self.assertNotIn("--extractor-args", self.args()[-1])
            request(base, "/info", body)
            self.assertNotIn("skip=hls", self.args()[-1])
            self.assertIn("ixian_player_cache=1", self.args()[-1])
        for settings in [{"IXIAN_YOUTUBE_FAST": "off"}, {"YTDLP_FORMAT": "best"}]:
            with serve(self.root, FAKE, settings=settings) as base:
                request(base, "/download", body)
                self.assertNotIn("--extractor-args", self.args()[-1])

    def test_job_retry_shares_the_original_timeout(self):
        with serve(self.root, FAKE, settings={"MAX_CONCURRENT": "1"}) as base:
            job = request(base, "/jobs", {"url": "https://youtu.be/budget", "timeout_ms": 500})
            path = "/jobs/" + job["id"]
            wait_until(lambda: request(base, path)["status"] == "failed")
            self.assertEqual(request(base, path)["error"]["code"], "timeout")
            self.assertEqual(len(self.args()), 2)
            self.assertEqual(request(base, "/healthz")["active_jobs"], 0)

    def test_operator_proxy_only_for_youtube_including_fallback(self):
        proxy = "http://127.0.0.1:8081"
        with serve(self.root, FAKE, settings={"IXIAN_YOUTUBE_PROXY": proxy}) as base:
            body = {"url": "https://youtu.be/fallback", "proxy": "http://example.org"}
            request(base, "/info", body)
            request(base, "/download", body)
            request(base, "/download", {"url": "https://x.com/x/status/321"})
            self.assertEqual(len(self.args()), 4)
            for args in self.args()[:3]:
                self.assertIn("--proxy " + proxy, args)
                self.assertNotIn("example.org", args)
            self.assertNotIn("--proxy", self.args()[-1])
