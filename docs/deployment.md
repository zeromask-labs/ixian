# Deployment & configuration

## Requirements

Docker and Compose include all build and media dependencies. For a native build on macOS or Linux, install

- [Blood 0.0.30](https://github.com/anomalyco/blood/releases/tag/v0.0.30)
- Clang 16+ on Linux x86-64, Clang 18+ on Linux ARM64, or Apple Clang 17+ on macOS ARM64.
  The Linux x86-64 compiler requires an x86-64-v3 CPU, including under emulation.
  On Debian 12 ARM64, install `clang-19` and `lld-19` and set `BLOOD_CC=clang-19`.
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) with the YouTube EJS solver and a supported JavaScript runtime
- [ffmpeg](https://ffmpeg.org) and ffprobe for merging video and extracting audio

## Run

Build in `blood/` and start the executable from the repository root so ixian finds the bundled plugins.

```sh
(cd blood && blood pkg fetch && blood build --release --opt s --lto full -o ixian)
./blood/ixian
```

The server listens on `http://127.0.0.1:3000` by default. Blood is pre-alpha.
Keep the service local or use an authenticated reverse proxy for remote access.

## Docker

From the repository root, build and start the [Compose service](../compose.yaml).

```sh
docker compose up --build --wait
curl -fsS http://127.0.0.1:3000/healthz
```

**Upgrading an existing Compose installation** — Use the same Compose project name
and directory to keep the media cache, yt-dlp cache and cookie volumes. Let active
jobs finish first. Restarting clears the in-memory job registry. The Blood server
can read existing cache objects. Check for `"implementation":"blood"` in the health
response. A previously pulled image stays unchanged until you replace the container.

For standalone Docker, build the default image from the same checkout.

```sh
docker build -t ixian .
docker run -d --init --name ixian -p 127.0.0.1:3000:3000 --restart unless-stopped ixian
```

`--init` reaps child processes and forwards `SIGTERM`. Compose sets `init: true`
and a shutdown grace period.

The [Release workflow](releases.md) publishes a multi-arch image for `linux/amd64`
and `linux/arm64` to GitHub Container Registry. Merging a PR does not update
`ghcr.io/zeromask1337/ixian:latest`. Images through `v1.1.1` contain the old Rust
server. For immutable deployments, use the digest from the **Release** summary
or GitHub release notes for a release that includes the migration.

```sh
docker pull ghcr.io/zeromask1337/ixian@sha256:<digest>
```

The builder verifies the Blood compiler archive, fetches locked dependencies and
runs the Blood tests, type checker and linter. The runtime uses `node:24-bookworm-slim`
with Node, yt-dlp, EJS and ffmpeg. It sets `HOST=0.0.0.0`, `YTDLP_PATH`,
`YTDLP_PLUGIN_DIR`, `IXIAN_COOKIE_DIR=/data/cookies` and `--js-runtimes node`.
Override [settings](#config-env) with Docker's `-e` flag.

yt-dlp is pinned with the `YTDLP_VERSION` build arg so extractor behavior does not change between
builds of the same source. The
[`Bump yt-dlp`](../.github/workflows/bump-ytdlp.yml) workflow checks PyPI daily and opens a PR when a
new release appears. After merging, include the new pin in the next [release](releases.md).

Mount a volume at `/data/cookies` to persist the [cookie store](cookies.md#cookie-store) across restarts:

```sh
docker run -d --init --name ixian -p 127.0.0.1:3000:3000 --restart unless-stopped \
  -v ixian-cookies:/data/cookies \
  -e IXIAN_TOKEN='change-me' \
  ixian
```

For a bind mount, make it writable by the container user (uid/gid `1000`):
`mkdir -p ./cookies && sudo chown 1000:1000 ./cookies && chmod 700 ./cookies`, then
`-v "$PWD/cookies:/data/cookies"`.

The image healthcheck polls `/healthz`, and `SIGTERM` triggers a graceful shutdown: stop accepting,
kill yt-dlp/ffmpeg process groups, then remove temp dirs.

## Operations

- On `SIGTERM` or `SIGINT` the server stops accepting requests and cancels in-flight work. Connections get up to `IXIAN_SHUTDOWN_GRACE_MS` to drain.
- Jobs are held in memory (a restart loses history) but finished media is kept on disk for `JOB_TTL_MS`. See [async jobs](api.md#async-jobs).
- Each download uses a private scratch directory under `$TMPDIR/ixian-work`; startup and hourly cleanup remove marked orphans. See [limits and scratch handling](api.md#limits).
- The cache lives under `IXIAN_CACHE_DIR` (one process per directory); see [cache behavior](api.md#cache).
- Health and version info are at `GET /healthz`; see [healthz](api.md#get-healthz).

## Config (env)

| var | default | description |
| --- | --- | --- |
| `PORT` | `3000` | listen port |
| `HOST` | `127.0.0.1` | listen host (only local by default) |
| `YTDLP_PATH` | `yt-dlp` | yt-dlp binary |
| `YTDLP_PLUGIN_DIR` | `<repo>/yt-dlp-plugins` | yt-dlp plugin directory (skipped when missing) |
| `YTDLP_FORMAT` | best playable mp4 (H.264/AAC) | selector for `quality=best` when `format` is not passed |
| `YTDLP_TIMEOUT_MS` | `600000` | default per-download timeout (capped at 600000 ms) |
| `YTDLP_INFO_TIMEOUT_MS` | `15000` | default `/info` probe timeout |
| `MAX_CONCURRENT` | `4` | maximum downloads running at once, sync and async jobs combined |
| `MAX_QUEUE` | `32` | maximum async jobs waiting for a download slot |
| `JOB_TTL_MS` | `3600000` | how long finished jobs/files are kept |
| `TMPDIR` | `/tmp` | parent of the private `ixian-work` directory and the default cache |
| `FFMPEG_PATH` | `ffmpeg` | ffmpeg binary for `compatibility=quicktime` |
| `FFPROBE_PATH` | `ffprobe` | ffprobe binary used to detect codecs |
| `IXIAN_SHUTDOWN_GRACE_MS` | `15000` | hard limit for draining connections after `SIGTERM` |
| `IXIAN_LOG` | `info` | use `off` to disable request logs. Falls back to the legacy `RUST_LOG` setting |
| `IXIAN_YOUTUBE_FAST` | `on` | [reduce discovery time](blood.md#youtube-download-latency) for eligible anonymous YouTube downloads |
| `IXIAN_YOUTUBE_PROXY` | unset | server-side HTTP, HTTPS or SOCKS5 endpoint for YouTube, without credentials or a path |
| `IXIAN_SNI` | `example.com` | decoy TLS SNI for Meta hosts (empty/`off` disables); see [Instagram notes](cookies.md#platform-notes) |
| `IXIAN_IG_CDN_HOST` | `scontent.cdninstagram.com` | shared Instagram CDN host (empty disables the rewrite) |
| `IXIAN_COOKIE_DIR` | unset | cookie store directory (Docker: `/data/cookies`); auto-loads `<platform>.txt` and enables cookie writes |
| `IXIAN_CACHE_DIR` | `<tmp>/ixian-cache` | disk cache directory (`off` disables caching) |
| `CACHE_TTL` | `604800` | entry lifetime in seconds (`0` never expires) |
| `CACHE_MAX_BYTES` | `10737418240` | LRU byte budget (`0` unlimited) |
| `IXIAN_TOKEN` | unset | require `Authorization: Bearer <token>` on cookie writes and cache admin routes; unset leaves them open |

## CI

[CI](../.github/workflows/ci.yml) builds the default image on native Blacksmith
amd64 and arm64 runners and runs the API, media and plugin tests inside it with
external networking disabled. It also checks the Apple Shortcut generator and release
safeguards. [Release](../.github/workflows/release.yml) rehearses packaging on relevant
PRs and repeats CI on manual dispatch.

[`bump-ytdlp.yml`](../.github/workflows/bump-ytdlp.yml) runs daily, compares the Dockerfile's pinned
`YTDLP_VERSION` with PyPI, and opens a PR when a newer yt-dlp exists.
