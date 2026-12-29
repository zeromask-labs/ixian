# Development & testing

## Architecture

The server lives in [blood/](../blood/). [main.blood](../blood/main.blood)
loads configuration and starts the [event loop](../blood/server.blood).
Requests share a [job queue](../blood/jobs.blood) and a [disk cache](../blood/storage.blood).
[process.blood](../blood/process.blood) drives yt-dlp and ffmpeg via a small
[POSIX adapter](../blood/posix.c). See [implementation details and benchmarks](blood.md).

## Build and test

Install the [native dependencies](deployment.md#requirements). From the repository root run

```sh
(cd blood && blood pkg fetch && blood test && blood check && blood lint \
  && blood build --release --opt s --lto full -o ixian)
./blood/ixian
```

The server uses the repository's `yt-dlp-plugins` directory by default. Stop it with Ctrl+C.
For the edit loop, `cd blood` and run `blood test`. Rebuild before running integration tests.

### Loopback and plugin tests

The Python suite starts `blood/ixian` on temporary loopback ports. Set `IXIAN_BINARY`
to an absolute executable path to test a specific build. Use [uv](https://docs.astral.sh/uv/)
to install the pinned yt-dlp release in an isolated environment.

```sh
version=$(sed -n 's/^ARG YTDLP_VERSION=//p' Dockerfile)
uv run --python 3.12 --no-project --isolated --with "yt-dlp==$version" \
  python -m unittest discover -s tests -v
```

To run the same tests inside the default image, as CI does on both native architectures, use

```sh
docker build -t ixian:test .
docker run --rm --init --network none \
  -v "$PWD/tests:/app/tests:ro" -e IXIAN_BINARY=/usr/local/bin/ixian \
  ixian:test /opt/yt-dlp/bin/python -m unittest discover -s tests -v
```

The [API tests](../tests/test_api.py) exercise the public HTTP contract, including
an object written by the previous Rust release, queue order, cancellation of shared
downloads, job expiry, child cleanup, cookie isolation and cache eviction.

The integration tests substitute a loopback URL after validation, run yt-dlp with the
server's real arguments, pause a transfer to verify progress, and compare the returned
bytes for jobs and synchronous requests. They also use ffmpeg to generate a short video
and ffprobe to verify each audio download contains only the requested audio track.
The plugin tests use local URL and certificate fixtures. No platform access or
credentials are required.

### Release and Shortcut checks

The [Apple Shortcut generator](../tools/shortcut/) is a separate Rust tool.
Only building or testing this tool requires Cargo. Run the release safeguards
and generator tests from the repository root.

```sh
uv run --python 3.12 --no-project --isolated python scripts/test_release.py -v
(cd tools/shortcut && cargo fmt --all -- --check \
  && cargo clippy --locked --all-targets -- -D warnings && cargo test --locked)
```

### Cache benchmark

```sh
python3 tests/bench_cache.py --samples 9 --entries 0 250 1000 3000
```

The script seeds a temporary cache before each startup and reports median loopback times
in milliseconds for health, stats, misses, hits and hits started 5 ms after a health
request. The one-byte downloader stub isolates server overhead. Startup time, real network
transfers and transcoding are excluded. Compare release builds on the same machine using
the same arguments.

### Earlier live smoke tests

These public media results were recorded on 2026-10-27.

| platform | URL | result |
| --- | --- | --- |
| YouTube | `https://youtu.be/aqz-KE-bpKQ` | 28,864,389-byte MP4, H.264/AAC 640×360, 634.6 s |
| x.com | `https://x.com/i/web/status/910031516746514432` | 7,761,912-byte MP4 |
| Instagram | `https://www.instagram.com/reel/Chunk8-jurw/` | 1,949,801-byte MP4 |

Public URLs can disappear or become login-gated; use cookies when a platform asks for authentication.
