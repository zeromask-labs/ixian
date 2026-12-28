# Ixian in Blood

The [Blood server](../blood/main.blood) is a standalone implementation of the
[HTTP API](api.md). It starts yt-dlp, ffmpeg and ffprobe directly. It shares the
Python extractor plugins, clients and on-disk cache format with the Rust build.
The published image, Compose and Apple Shortcut tooling still use Rust.

## Run locally

Use the Docker target to build the compiler-pinned version and run its unit tests.

```sh
docker build --target blood -t ixian-blood .
docker run --rm --init -p 127.0.0.1:3000:3000 ixian-blood
```

For a native build, install [Blood 0.0.26](https://github.com/anomalyco/blood/releases/tag/v0.0.26),
Clang 16 or newer and the [media tools](deployment.md#requirements). Run from the
repository root so the default relative plugin directory resolves.

```sh
(cd blood && blood pkg fetch && blood test && blood check && blood lint && blood build -o ixian)
./blood/ixian
```

Use the [same environment variables](deployment.md#config-env) as the Rust server.
Keep this experimental build on loopback. Blood and its HTTP and cryptography
libraries are pre-alpha. The Docker target uses the same media runtime as Rust.
Both programs take an exclusive lock on the cache. Use separate cache directories
when running them simultaneously. Restarting either server loses the job registry.

## Implementation and limits

- [Request parsing](../blood/request.blood) validates URLs and presets.
  [Cookie handling](../blood/cookies.blood) snapshots the jar before generating
  the [cache key](../blood/key.blood). The comparison checks cache reuse in
  both directions with one example from each platform.
- A [single event loop](../blood/server.blood) owns HTTP connections, the job
  queue and cache indexes. The [scheduler](../blood/jobs.blood) shares a
  producer between matching requests. A waiting client can time out independently.
  The [process driver](../blood/process.blood) drains both pipes and tracks
  progress, probing and conversion under a shared deadline.
- The [POSIX adapter](../blood/posix.c) handles sockets, polling, file transfers,
  permissions, locks, signals and process groups on macOS and Linux. The
  [HTTP implementation](../blood/http.blood) supports sequential HTTP/1.1 reuse
  and closes after a response if it detects pipelining. The loop limits admission
  to 256 connections and pending work items combined. Reads and stalled writes
  have 30-second deadlines.
- [Storage](../blood/storage.blood) uses hard links where possible. Filesystem
  work runs on the event loop, so cross-volume copies, a large cache clear or
  slow storage can delay other requests. Keep scratch and cache on the same
  volume when possible. Request logging checks for `info` in `RUST_LOG` and
  omits query strings. It does not interpret Rust tracing filters.
- The shared tests cover public behavior. Rust's internal unit and tear models
  still exercise Rust only. Uncommon URL encodings, error wording and MIME
  types outside the main formats can differ.

## YouTube download latency

Blood enables `IXIAN_YOUTUBE_FAST=on` by default. Anonymous MP4 video
presets in `/download` and `/jobs` first skip HLS playlist discovery. If
yt-dlp reports a missing format, Blood retries once with normal extraction
in a fresh directory, keeping the same deadline and worker slot. The cap and
format selector stay the same. Skipping HLS can change which rendition wins
when both HLS and direct formats are available. Set `IXIAN_YOUTUBE_FAST=off`
to restore the usual extraction behavior. Existing media cache hits still
return the previously selected file.

Anonymous `/info` requests keep full format discovery. They and the optimized
downloads use the [YouTube plugin](../yt-dlp-plugins/ixian_yt/yt_dlp_plugins/extractor/ixian_yt.py)
to reuse one public player script for up to 24 hours. An exact versioned URL
match is required. The plugin uses yt-dlp's cache and stores no video URLs,
cookies or metadata. Keep the cache private since the player contains executable
JavaScript. [Compose](../compose.yaml) preserves this directory across container
replacements. The plugin uses internal yt-dlp methods, so test it when updating
the pin. Cookies, explicit download selectors, custom `YTDLP_FORMAT` values,
audio, WebM and embeds keep the usual download behavior.

For slow media transfers, `quality=data` asks for a single stream up to 480p.
It can save a second download and a merge at the cost of resolution. To compare
network routes, set `IXIAN_YOUTUBE_PROXY` on the **server** to a trusted HTTP,
HTTPS or SOCKS5 endpoint such as `http://proxy:8080`. It applies to all YouTube
yt-dlp invocations, including authenticated ones and retries. The setting is
empty by default. Credentials and paths are rejected because the endpoint
appears in process arguments. No client parameter selects the proxy.

### Live measurements on December 25, 2026

Three pairs of uncached `POST /download` requests ran in Linux ARM64 Docker
with yt-dlp 2026.12.12, alternating the order and keeping a separate yt-dlp
cache per setting. The timer covered the local HTTP request through the final
byte. The 19-second spoken clip (`jNQXAC9IVRw`) returned 240p H.264 and AAC
in all six runs with a 720p cap. The median fell by 0.862 seconds (26%).
Five files were byte-identical at 629,172 bytes. The second baseline was
744,413 bytes. The sample is small and the network varied.

| Blood setting | Pair 1 | Pair 2 | Pair 3 | Median |
|---|---:|---:|---:|---:|
| Off | 4.275 s | 2.074 s | 3.278 s | 3.278 s |
| On | 3.379 s | 2.336 s | 2.416 s | 2.416 s |

In a separate yt-dlp simulation of `aqz-KE-bpKQ`, all four extractions selected
720p formats `298+258`. Normal extraction took 2.441 and 2.703 seconds.
With HLS skipped it took 2.151 seconds on an empty player cache and 1.917
seconds on a hit. Forcing the VisionOS client and skipping webpage and client
setup prompted sign-in on both test videos, so Blood keeps normal client
selection. These results measure extractor settings within Blood. The test
did not measure a large media transfer, proxy throughput or the phone tunnel.

To rerun the [live benchmark](../tests/bench_youtube.py) in a disposable
container, set `VIDEO_URL` to a short public spoken clip you may download.
The command makes six real downloads. To test a configured route, add
`-e IXIAN_YOUTUBE_PROXY` to pass the host variable to Docker.

```sh
docker run --rm --init -v "$PWD/tests:/app/tests:ro" \
  -e IXIAN_BINARY=/usr/local/bin/ixian ixian-blood \
  /opt/yt-dlp/bin/python tests/bench_youtube.py "$VIDEO_URL"
```

## Original server comparison on Apple M4

The largest gains were executable size and server memory. The native Blood
executable was 967,842 bytes, down 70% from 3,221,824 bytes for Rust. The
runtime image still includes yt-dlp, Node and ffmpeg, so the percentage applies
only to the executable. Server RSS fell by 29–50% across the three cache sizes.

The table gives medians of five round medians on macOS 27.3 arm64, using Rust
1.99.1 at `81d1fee`, Blood 0.0.22, Apple Clang 21, Python 3.12.13 and yt-dlp
2026.12.12. [Per-round results](blood-benchmark.json) include health, stats and
hits paired with a health request.

| Initial entries | Implementation | RSS (MiB) | Hit (ms) | Stub miss (ms) | Health (ms) | Stats (ms) |
|---:|:---|---:|---:|---:|---:|---:|
| 0 | Rust | 5.11 | 0.233 | 5.411 | 0.261 | 0.206 |
| 0 | Blood | 2.58 | 0.200 | 5.218 | 0.228 | 0.220 |
| 1,000 | Rust | 6.23 | 0.227 | 5.416 | 0.270 | 0.211 |
| 1,000 | Blood | 3.58 | 0.195 | 5.269 | 0.248 | 0.214 |
| 3,000 | Rust | 7.69 | 0.229 | 5.465 | 0.260 | 0.215 |
| 3,000 | Blood | 5.44 | 0.194 | 5.206 | 0.254 | 0.216 |

Blood saved 32–35 microseconds on the one-byte hit. Stats requests took
1–14 microseconds longer. The 8 MiB cached transfer took 2.906 ms in Blood
and 3.103 ms in Rust, with substantial overlap across rounds. An uncached
download through real yt-dlp took 282.014 ms in Blood and 281.245 ms in Rust.
That 0.3% difference is within run-to-run variation. There is no evidence here
of a meaningful improvement to uncached downloads on the local fixture. These measurements cover
the two implementations on one machine. They do not isolate the effect of
the language from the event loop, file transfer and runtime choices.

## Reproduce the comparison

Build the native binary above, then run these commands from the repository root.

```sh
cargo build --release --locked --bin ixian
version=$(sed -n 's/^ARG YTDLP_VERSION=//p' Dockerfile)
for binary in "$PWD/target/release/ixian" "$PWD/blood/ixian"; do
  blood_tests=""
  if [ "$binary" = "$PWD/blood/ixian" ]; then blood_tests=1; fi
  IXIAN_TEST_BLOOD="$blood_tests" IXIAN_BINARY="$binary" uv run --no-project --isolated --with "yt-dlp==$version" \
    python -m unittest discover -s tests -v
done
uv run --no-project --isolated --with "yt-dlp==$version" \
  python tests/compare.py --rounds 5 --samples 31 --real-samples 3 \
  --output target/ixian-comparison.json
```

[The comparison](../tests/compare.py) reverses the order each round. Each cache
size starts with a fresh process and a separate temporary directory. The
[cache benchmark](../tests/bench_cache.py) checks loaded entry counts and hits,
and uses a one-byte downloader stub. A separate cache serves an 8 MiB file.
Each request opens a fresh TCP connection. The Python harness reuses its
opener on each thread to avoid timing client setup. The benchmark takes 31
samples per round for the stub and transfer, and three for real yt-dlp, after
one warmup for each. Each measurement includes client and server overhead on loopback. Startup and
cache seeding are excluded. RSS comes from `ps` after the hit series, with no
child running. It excludes downloader memory and does not measure peak usage.
The optional real download runs yt-dlp on a 64 KiB local fixture with caching
disabled. No external platform or credentials are needed.
