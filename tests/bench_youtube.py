"""Opt-in live Blood benchmark. Use a short public spoken clip you may download."""

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from statistics import median
from urllib.request import Request, urlopen

from server import ROOT, serve


def measure(root, url, mode):
    settings = {
        "IXIAN_YOUTUBE_FAST": mode,
        "IXIAN_YOUTUBE_PROXY": os.environ.get("IXIAN_YOUTUBE_PROXY", ""),
        "YTDLP_PATH": os.environ.get("YTDLP_PATH", "yt-dlp"),
        "YTDLP_PLUGIN_DIR": str(ROOT / "yt-dlp-plugins"),
    }
    config = root / ".config/yt-dlp"
    config.mkdir(parents=True, exist_ok=True)
    (config / "config").write_text("--js-runtimes node\n")
    with serve(root, "", settings=settings) as base:
        body = json.dumps({"url": url, "quality": "720", "timeout_ms": 60000}).encode()
        req = Request(base + "/download", body, {"Content-Type": "application/json"})
        start = time.monotonic()
        with urlopen(req, timeout=65) as response:
            payload = response.read()
        elapsed = time.monotonic() - start
        path = root / "sample.mp4"
        path.write_bytes(payload)
        streams = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,height",
            "-of", "json", str(path),
        ])
        return dict(mode=mode, seconds=round(elapsed, 3), size=len(payload),
                    streams=json.loads(streams)["streams"],
                    sha256=hashlib.sha256(payload).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(args.rounds):
            for mode in (["on", "off"] if i % 2 else ["off", "on"]):
                root = Path(tmp) / mode
                root.mkdir(exist_ok=True)
                result = measure(root, args.url, mode)
                print(json.dumps(result), flush=True)
                rows.append(result)
    print(json.dumps({
        "same_bytes": len({r["sha256"] for r in rows}) == 1,
        "median_seconds": {m: median(r["seconds"] for r in rows if r["mode"] == m)
                           for m in ["off", "on"]},
    }))


if __name__ == "__main__":
    main()
