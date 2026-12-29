"""Alternate release binaries on the same fixtures, checking cross-cache reuse first."""

import argparse
import json
import tempfile
from pathlib import Path
from statistics import median

from bench_cache import STUB, benchmark, measure
from server import ROOT, TARGET, request, serve


def check_cache(writer, reader):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bodies = [
            {"url": "https://youtu.be/abc?si=share", "quality": "720"},
            {"url": "https://www.youtube.com/old/%2E%2e/%73horts//clip?v=x&q=%C3%A9&q=x&q=+"},
            {"url": "HTTP://YOUTU.BE:80/../unused/.%2E//movie%2Fclip?feature=share#part"},
            {"url": "http://m.youtu.be:443/clip?si=share"},
            {"url": "https://x.com/clip/a%2Fb?b=q&a=1", "item": 2},
            {"url": "https://x.com/test%5Bfoo%5D%5E%7C%2F%255B"},
            {"url": "https://x.com:80/a//%2E./b//%252e%252e/./c?q=..#part"},
            {"url": "https://www.instagram.com/reel/12345/", "instagram_cookies": "sid=demo"},
            {"url": "https://www.tiktok.com/@a/video/1?is_from_webapp=1", "embed": ["metadata"]},
        ]
        for binary, expected in [(writer, 0), (reader, len(bodies))]:
            with serve(root, STUB, cache=root / "cache", binary=binary) as base:
                for body in bodies:
                    if request(base, "/download", body) != b"a":
                        raise RuntimeError(f"incorrect data from {binary}")
                stats = request(base, "/cache/stats")
                if stats["hits"] != expected or stats["entries"] != len(bodies):
                    raise RuntimeError(f"cache mismatch with {binary}: {stats}")


def transfer(binary, samples):
    size = 8 * 1024 * 1024
    stub = STUB.replace("printf 'a'", "dd if=/dev/zero bs=1048576 count=8 2>/dev/null")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with serve(root, stub, cache=root / "cache", binary=binary) as base:
            def download():
                if len(request(base, "/download?url=https://youtu.be/large")) != size:
                    raise RuntimeError("incorrect media size")

            elapsed = measure(download, samples)
            if request(base, "/cache/stats")["hits"] != samples:
                raise RuntimeError("expected cached transfers")
            return elapsed


def real_download(binary, samples):
    # Keep the optional yt-dlp dependency out of the stub-only benchmark.
    from test_ytdlp import PAYLOAD, URL, fixture_server, wrapper

    with tempfile.TemporaryDirectory() as tmp, fixture_server(PAYLOAD) as fixture:
        fixture.finish_transfer.set()
        with serve(Path(tmp), wrapper(fixture.server_port), binary=binary) as base:
            def download():
                if request(base, "/download", {"url": URL, "format": "b"}) != PAYLOAD:
                    raise RuntimeError("incorrect yt-dlp payload")

            return measure(download, samples)


def compare(args):
    targets = [("rust", args.rust), ("blood", args.blood)]
    check_cache(args.rust, args.blood)
    check_cache(args.blood, args.rust)
    rows = []
    for i in range(args.rounds):
        for name, binary in targets:
            for n in args.entries:
                row = benchmark(n, args.samples, binary)
                row.update(implementation=name, round=i + 1, binary_bytes=binary.stat().st_size)
                if n == args.entries[0]:
                    row["transfer_8mib_ms"] = transfer(binary, args.samples)
                    if args.real_samples:
                        row["yt_dlp_ms"] = real_download(binary, args.real_samples)
                rows.append(row)
        targets.reverse()

    summary = []
    for n in args.entries:
        for name in ("rust", "blood"):
            subset = [r for r in rows if r["initial_entries"] == n and r["implementation"] == name]
            record = {"implementation": name, "initial_entries": n}
            for k in subset[0]:
                if k not in record and k != "round":
                    record[k] = median(r[k] for r in subset)
            summary.append(record)
            print(json.dumps(record), flush=True)
    if args.output:
        args.output.write_text(json.dumps({
            "samples": args.samples, "real_samples": args.real_samples, "rounds": args.rounds,
            "runs": rows, "medians": summary,
        }, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust", type=Path, default=TARGET / "release" / "ixian")
    parser.add_argument("--blood", type=Path, default=ROOT / "blood" / "ixian")
    parser.add_argument("--samples", type=int, default=31)
    parser.add_argument("--entries", type=int, nargs="+", default=[0, 1000, 3000])
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--real-samples", type=int, default=0,
                        help="also time uncached loopback yt-dlp downloads per round")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if min(options.samples, options.rounds) < 1 or min(options.entries + [options.real_samples]) < 0:
        parser.error("samples and rounds must be positive, entry counts nonnegative")
    compare(options)
