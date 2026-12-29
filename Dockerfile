FROM rust:1.99.1-slim-bookworm AS builder
WORKDIR /app

# Build dependencies in their own layer so source edits stay cheap.
COPY Cargo.toml Cargo.lock ./
RUN mkdir src \
  && echo 'fn main() {}' > src/main.rs \
  && cargo build --release --locked --bin ixian \
  && rm -rf src

COPY src ./src
RUN touch src/main.rs && cargo build --release --locked --bin ixian

FROM debian:bookworm-slim AS blood-builder
ARG TARGETARCH
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git clang-16 libc6-dev \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; case "$TARGETARCH" in \
      amd64) arch=x86_64; sha=48d8559540831112ae35d5699db990eec5176566eee8e3ac29505fd34e62c1e6 ;; \
      arm64) arch=arm64; sha=5dfb7513c951b806aa32caf6c2bfedefd07e509571634624f5f27062ad219870 ;; \
      *) exit 1 ;; \
    esac; \
    curl -fsSL --retry 3 "https://github.com/anomalyco/blood/releases/download/v0.0.26/blood-0.0.26-linux-$arch.tar.gz" -o blood.tar.gz; \
    echo "$sha  blood.tar.gz" | sha256sum -c -; \
    mkdir /opt/blood; tar -xzf blood.tar.gz -C /opt/blood; rm blood.tar.gz
ENV BLOOD_CC=clang-16 PATH="/opt/blood:${PATH}"
COPY blood/package.blood blood/package.lock blood/posix.c ./
RUN blood --version && blood pkg fetch
COPY blood/*.blood ./
RUN blood test && blood check && blood lint \
    && blood build --release --opt s --lto full -o /app/ixian

FROM node:24-bookworm-slim AS runtime

# Pin yt-dlp so extractor behavior is stable for a given source revision; the
# scheduled workflow in .github/workflows/bump-ytdlp.yml opens a PR when a new
# PyPI release appears.
ARG YTDLP_VERSION=2026.12.12

# yt-dlp from PyPI (pinned) + ffmpeg for muxing/transcoding.
# yt-dlp-ejs ships the YouTube challenge solver locally; no runtime GitHub fetch.
# `default,curl-cffi` extras: TikTok (and others) impersonate a browser, which
# needs curl_cffi; without it TikTok extraction fails with "no impersonate
# target is available" -> HTTP 502.
# Force IPv4: some container networks resolve IPv6 first but cannot route it.
RUN echo 'Acquire::ForceIPv4 "true";' > /etc/apt/apt.conf.d/99force-ipv4 \
  && apt-get update \
  && apt-get install -y --no-install-recommends ffmpeg python3 python3-venv ca-certificates \
  && rm -rf /var/lib/apt/lists/* \
  && python3 -m venv /opt/yt-dlp \
  && /opt/yt-dlp/bin/pip install --no-cache-dir --timeout 60 --retries 5 \
    "yt-dlp[default,curl-cffi]==${YTDLP_VERSION}" yt-dlp-ejs

# Node is yt-dlp's JS runtime (YouTube EJS extraction)
RUN mkdir -p /home/node/.config/yt-dlp /home/node/.cache/yt-dlp \
  && printf -- '--js-runtimes node\n' > /home/node/.config/yt-dlp/config \
  && chown -R node:node /home/node/.config /home/node/.cache \
  && chmod 700 /home/node/.cache/yt-dlp

# Persistent cookie store (mount a volume at /data/cookies).
RUN mkdir -p /data/cookies \
  && chown node:node /data/cookies \
  && chmod 700 /data/cookies

ENV YTDLP_PATH=/opt/yt-dlp/bin/yt-dlp \
    YTDLP_PLUGIN_DIR=/app/yt-dlp-plugins \
    IXIAN_COOKIE_DIR=/data/cookies \
    RUST_LOG=ixian=info,tower_http=info \
    HOST=0.0.0.0 \
    PORT=3000

WORKDIR /app
COPY --chown=node:node yt-dlp-plugins ./yt-dlp-plugins
RUN find /app/yt-dlp-plugins -name __pycache__ -type d -prune -exec rm -rf {} +
USER node

EXPOSE 3000
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:'+(process.env.PORT||3000)+'/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"
CMD ["ixian"]

FROM runtime AS blood
COPY --from=blood-builder /app/ixian /usr/local/bin/ixian

FROM runtime AS rust
COPY --from=builder /app/target/release/ixian /usr/local/bin/ixian
