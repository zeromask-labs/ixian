"""Compare Ixian releases on local metadata, download and cache workloads."""

import argparse
import json
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from bench_cache import STUB, benchmark, measure, populate, rss_kib
from compare import real_download, transfer
from server import request, serve, server_process
from test_api import call


def metadata(root, binary, samples):
    # Model a DASH manifest with large per-fragment data outside the API projection.
    fragment = {"duration": 4.0, "url": "https://cdn.invalid/video?" + "x" * 256}
    formats = [{"height": 720, "ext": "mp4", "fragments": [fragment] * 500}] * 32
    fixture = root / "probe.json"
    fixture.write_text(json.dumps({"title": "clip", "formats": formats}))
    stub = STUB.replace('while [', 'if [ "$1" = -J ]; then exec cat "$HOME/probe.json"; fi\nwhile [')
    with server_process(root, stub, cache=root / "cache", binary=binary) as (base, process):
        def probe():
            info = request(base, "/info", {"url": "https://youtu.be/clip"})
            assert info["title"] == "clip" and len(info["formats"]) == len(formats)
            assert all(f["height"] == 720 and "fragments" not in f for f in info["formats"])

        elapsed = measure(probe, samples)
        rss = rss_kib(process)
        for url in [
            "https://youtube.com/watch?v=clip",
            "https://youtu.be/clip?si=share",
            "https://youtube.com/a/../watch?v=clip#t=1",
            "https://www.youtube.com/%73horts/clip/?utm_source=link",
            "https://www.youtube.com/live//clip/",
        ]:
            if request(base, "/download", {"url": url}) != b"a":
                raise RuntimeError("incorrect media response")
        return dict(probe_bytes=fixture.stat().st_size, info_ms=elapsed, rss_kib=rss,
                    downloads=request(base, "/cache/stats")["misses"])


def clear(root, binary, entries):
    cache = root / "cache"
    populate(cache, entries)
    with server_process(root, STUB, cache=cache, binary=binary) as (base, _):
        assert request(base, "/cache/stats")["entries"] == entries
        with ThreadPoolExecutor(max_workers=1) as pool:
            def delete():
                start = time.perf_counter_ns()
                status, _, result = call(base, "/cache", "DELETE")
                assert status == 200 and result["cleared"] == entries
                return (time.perf_counter_ns() - start) / 1e6

            pending = pool.submit(delete)
            timings = []
            while True:
                time.sleep(0.001)
                start = time.perf_counter_ns()
                assert request(base, "/healthz")["status"] == "ok"
                timings.append((time.perf_counter_ns() - start) / 1e6)
                if pending.done():
                    break
            elapsed = pending.result()
        assert request(base, "/cache/stats")["entries"] == 0
    assert not list((cache / "staging").iterdir())
    return dict(clear_ms=round(elapsed, 3), slowest_health_ms=round(max(timings), 3))


def range_latency(binary, samples):
    """Measure separate header and file writes on one persistent HTTP connection."""
    stub = STUB.replace("printf 'a'", "dd if=/dev/zero bs=65536 count=1 2>/dev/null")
    path = "/download?url=https://youtu.be/ranges"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with serve(root, stub, cache=root / "cache", binary=binary) as base:
            conn = HTTPConnection(urlsplit(base).netloc, timeout=10)
            try:
                conn.request("GET", path)
                sock = conn.sock
                if len(conn.getresponse().read()) != 65536:
                    raise RuntimeError("incorrect media size")

                def read_range():
                    conn.request("GET", path, headers={"Range": "bytes=1024-2047"})
                    response = conn.getresponse()
                    if conn.sock is not sock or response.status != 206 or response.read() != bytes(1024):
                        raise RuntimeError("expected a 1 KiB range on the same connection")

                return measure(read_range, samples)
            finally:
                conn.close()


def throughput(binary, requests):
    """Keep eight connections busy, checking every download was a cache hit."""
    hit = "/download?url=https%3A%2F%2Fwww.youtube.com%2Fshorts%2Fclip%3Fsi%3Dqwert"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with serve(root, STUB, cache=root / "cache", binary=binary) as base:
            if request(base, hit) != b"a":
                raise RuntimeError("incorrect media response")
            rates = {}
            for name, path in [("hit_rps", hit), ("health_rps", "/healthz")]:
                report = subprocess.check_output(
                    ["ab", "-q", "-k", "-n", str(requests), "-c", "8", base + path],
                    text=True, timeout=120,
                )
                rate = re.search(r"Requests per second:\s+([0-9.]+)", report)
                if not rate or "Non-2xx" in report or not re.search(r"Failed requests:\s+0\b", report):
                    raise RuntimeError(report)
                rates[name] = float(rate[1])
            if request(base, "/cache/stats")["hits"] != requests:
                raise RuntimeError("expected cached transfers")
            return rates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binaries", type=Path, nargs="+")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--entries", type=int, default=1000)
    parser.add_argument("--samples", type=int, default=9)
    parser.add_argument("--load-requests", type=int, default=0,
                        help="also measure throughput with ApacheBench and eight clients")
    parser.add_argument("--real-samples", type=int, default=0,
                        help="also time uncached yt-dlp downloads from a loopback fixture")
    args = parser.parse_args()
    if min(args.rounds, args.entries, args.samples) < 1:
        parser.error("use positive rounds, entries and samples")
    if args.real_samples < 0 or (args.load_requests and args.load_requests < 8):
        parser.error("use nonnegative real samples and at least eight load requests when enabled")
    rows = {b: [] for b in args.binaries}
    for _ in range(args.rounds):
        for binary in args.binaries:
            with tempfile.TemporaryDirectory() as tmp:
                row = metadata(Path(tmp), binary, args.samples)
            with tempfile.TemporaryDirectory() as tmp:
                row.update(clear(Path(tmp), binary, args.entries))
            row["binary_bytes"] = binary.stat().st_size
            row["transfer_8mib_ms"] = transfer(binary, args.samples)
            row["range_1kib_ms"] = range_latency(binary, args.samples)
            cache = benchmark(0, args.samples, binary)
            for key in ("hit_ms", "miss_ms", "health_ms"):
                row[key] = cache[key]
            if args.load_requests:
                row.update(throughput(binary, args.load_requests))
            if args.real_samples:
                row["yt_dlp_ms"] = real_download(binary, args.real_samples)
            rows[binary].append(row)
            print(binary, json.dumps(row), flush=True)
        args.binaries.append(args.binaries.pop(0))
    for binary, results in rows.items():
        print(binary, "medians", json.dumps({
            k: median(r[k] for r in results) for k in results[0]
        }))


if __name__ == "__main__":
    main()
