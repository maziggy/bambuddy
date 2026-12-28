# Build frontend. The Vite output is static and architecture-independent, so
# keep this stage on the native build platform for cross-platform builds.
FROM --platform=$BUILDPLATFORM node:22-bookworm-slim AS frontend-builder

WORKDIR /app/frontend

# Copy package files first for better caching
COPY frontend/package*.json ./

# Use cache mount for npm
RUN --mount=type=cache,target=/root/.npm \
    npm ci

COPY frontend/ ./
COPY backend/app/resources/filaments/generic_ids.json /app/backend/app/resources/filaments/generic_ids.json
# Releases validate both referenced TypeScript projects before bundling.
RUN npm run typecheck && npm run build

# Build FFmpeg for the target platform. Only the CLI and its corresponding
# source are carried into the runtime image.
FROM python:3.13-slim-trixie AS ffmpeg-builder

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    ca-certificates curl dpkg-dev gcc gnupg libc6-dev libgnutls28-dev libx264-dev make nasm pkg-config xz-utils zlib1g-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /ffmpeg-build

# The official release key fingerprint is published at ffmpeg.org/download.html.
ARG FFMPEG_VERSION=9.1
RUN set -eu; \
    archive="ffmpeg-${FFMPEG_VERSION}.tar.xz"; \
    url="https://ffmpeg.org/releases/${archive}"; \
    curl -fsSL --retry 3 "$url" -o "$archive"; \
    curl -fsSL --retry 3 "${url}.asc" -o "${archive}.asc"; \
    curl -fsSL --retry 3 https://ffmpeg.org/ffmpeg-devel.asc -o release-key.asc; \
    echo '1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433  '"$archive" | sha256sum -c -; \
    export GNUPGHOME=/ffmpeg-build/gnupg; \
    install -d -m 700 "$GNUPGHOME"; \
    gpg --batch --import release-key.asc; \
    gpg --batch --status-fd 1 --verify "${archive}.asc" "$archive" > verification.status; \
    grep -F '[GNUPG:] VALIDSIG FCF986EA15E6E293A5644F10B4322F04D67658D8 ' verification.status; \
    tar -xf "$archive"; \
    cd "ffmpeg-${FFMPEG_VERSION}"; \
    export DEB_BUILD_MAINT_OPTIONS=hardening=+all; \
    ./configure --disable-autodetect --disable-debug --disable-doc --disable-ffplay \
        --extra-cflags="$(dpkg-buildflags --get CFLAGS) $(dpkg-buildflags --get CPPFLAGS)" \
        --extra-ldflags="$(dpkg-buildflags --get LDFLAGS)" \
        --enable-gpl --enable-gnutls --enable-libx264 --enable-zlib; \
    make -s -j "$(nproc)" ffmpeg ffprobe; \
    install -Dm755 ffmpeg /ffmpeg-runtime/bin/ffmpeg; \
    install -Dm755 ffprobe /ffmpeg-runtime/bin/ffprobe; \
    install -d /ffmpeg-runtime/share/doc/ffmpeg; \
    install -m644 COPYING.* LICENSE.md "../$archive" "../${archive}.asc" /ffmpeg-runtime/share/doc/ffmpeg/

# Production image
FROM python:3.13-slim-trixie

WORKDIR /app

# Install system dependencies. Upgrade packages inherited from the slim base
# first so known-fixed Debian security updates (including util-linux and its
# libraries) are applied even when those packages are not installed below.
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends \
    curl \
    default-jre-headless \
    libgnutls30t64 \
    libx264-164 \
    zlib1g \
    gnupg \
    iproute2 \
    libcap2-bin \
    libcairo2 \
    libharfbuzz-subset0 \
    libjpeg62-turbo \
    libopenjp2-7 \
    libpango-1.0-0 \
    libpangoft2-1.0-0 \
    libstdc++6 \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ffmpeg-builder /ffmpeg-runtime/ /usr/local/

# go2rtc: embedded camera restreaming sidecar (see
# backend/app/services/go2rtc_client.py and deploy/docker-entrypoint.sh for
# how PrintOps drives it). Static Go binary, no runtime dependencies beyond
# what's already in this image. Fetched per-target-architecture so the
# multi-arch buildx pipeline (.github/workflows/release-container.yml,
# linux/amd64 + linux/arm64) stays correct without QEMU emulation cost —
# TARGETARCH is populated automatically by buildx for the runtime stage.
ARG GO2RTC_VERSION=1.9.14
ARG TARGETARCH
RUN case "$TARGETARCH" in \
        amd64) GO2RTC_ASSET="go2rtc_linux_amd64"; GO2RTC_SHA256="32d616af226bd731678ffde328b94cfb94e30339bfefc469cfb76323144615a6" ;; \
        arm64) GO2RTC_ASSET="go2rtc_linux_arm64"; GO2RTC_SHA256="359fabade8a7a51e81a55fe6df6b0ef81764a5e1d63179577534eaaa71904b50" ;; \
        *) echo "unsupported TARGETARCH for go2rtc: ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
 && curl -fsSL -o /usr/local/bin/go2rtc \
        "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/${GO2RTC_ASSET}" \
 && echo "${GO2RTC_SHA256}  /usr/local/bin/go2rtc" | sha256sum -c - \
 && chmod +x /usr/local/bin/go2rtc

# The optional Tailscale integration talks directly to the host daemon through
# its mounted Unix socket. No Tailscale executable is shipped in this image.

# Allow binding to privileged ports (e.g. 990/FTPS) as non-root user.
# File capabilities are more reliable than Docker cap_add with user: directive,
# which depends on ambient capability support in the container runtime.
RUN setcap cap_net_bind_service=+ep "$(readlink -f /usr/local/bin/python3)"

# Install Python dependencies with cache mount.
# pip and setuptools are upgraded before dependency installation to keep the
# build-time installer path on patched versions. Package-manager tooling is
# removed again from the final runtime image: Docker installations update by
# replacing the image, and dropping pip also removes pip's vendored libraries
# from Trivy's runtime scan surface.
COPY requirements.lock.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    apt-get update \
 && apt-get install -y --no-install-recommends g++ \
 && python -m pip install --root-user-action=ignore --upgrade 'pip>=26.2' 'setuptools>=84.1.0' \
 && python -m pip install --root-user-action=ignore --require-hashes -r requirements.lock.txt \
 && python -m pip uninstall -y pip setuptools wheel \
 && rm -rf /usr/local/lib/python*/site-packages/pip* \
           /usr/local/lib/python*/site-packages/setuptools* \
           /usr/local/lib/python*/site-packages/wheel* \
 && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.* \
 && apt-get purge -y --auto-remove g++ \
 && rm -rf /var/lib/apt/lists/*

# Stage the signed, hash-pinned veraPDF CLI at image-build time.  Document
# rendering is fully offline at runtime; container startup never downloads
# executable code or validator data.
COPY scripts/vendor_pdf_runtime.py ./scripts/vendor_pdf_runtime.py
COPY backend/app/resources/pdf/runtime-manifest.json backend/app/resources/pdf/verapdf-signing-key.asc ./backend/app/resources/pdf/
RUN python scripts/vendor_pdf_runtime.py \
      --destination /opt/verapdf \
      --cache-dir /tmp/verapdf-download \
 && rm -rf /tmp/verapdf-download
ENV VERAPDF_CLI=/opt/verapdf/verapdf
ENV WEASYPRINT_CLI=/usr/local/bin/weasyprint

# Copy backend
COPY backend/ ./backend/

# Capture the current git branch at build time. `.git/HEAD` is the only
# .git metadata the build context lets through (see .dockerignore); it
# contains `ref: refs/heads/<branch>`, which the SpoolBuddy remote-update
# flow reads at runtime via detect_current_branch() in spoolbuddy_ssh.py.
# Without this, the production image has no git metadata at all and would
# always pull `main` on the remote device regardless of which branch
# PrintOps itself was built from.
COPY .git/HEAD ./.git/HEAD

# Copy built frontend from builder stage
COPY --from=frontend-builder /app/static ./static

# Copy embedded GCode viewer static assets (PrettyGCode + PrintOps adapter).
# Served by the explicit @app.get("/gcode-viewer/{...}") routes in main.py,
# which resolve files under (static_dir.parent / "gcode_viewer") = /app/gcode_viewer/.
# Without this COPY the routes return a bare 404 at request time and the 3D
# Preview iframe shows {"detail":"Not Found"} (see #1218). The directory is
# vendored third-party JS — the Vite build does NOT stage it into static/,
# the dev server serves it via a configureServer middleware that's dev-only.
COPY gcode_viewer/ ./gcode_viewer/

# Pre-own fresh volumes for the default runtime identity. The sentinel keeps
# Docker from reapplying image ownership to a volume after Compose prepares it.
# Source files must be readable even when the build checkout has umask 077.
RUN chmod -R a+rX /app/backend /app/gcode_viewer /app/static /app/.git \
 && install -d -m 0750 -o 1000 -g 1000 /app/data /app/logs \
 && install -m 0640 -o 1000 -g 1000 /dev/null /app/data/.printops \
 && install -m 0640 -o 1000 -g 1000 /dev/null /app/logs/.printops

COPY --chmod=0755 deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# Environment variables
ARG APP_VERSION=1.2.8.8
ENV PYTHONUNBUFFERED=1
ENV APP_VERSION=${APP_VERSION}
ENV DATA_DIR=/app/data
ENV LOG_DIR=/app/logs
ENV PORT=8000
# Provide a local username + home for tools that call getpass.getuser() /
# os.path.expanduser() under arbitrary PUIDs. With `user: "1001:1001"` the
# stock python:3.13-slim image has no /etc/passwd entry for that UID, so
# pwd.getpwuid() raises and breaks libraries that do host-level user lookups
# (notably asyncssh, which uses the local username for ~/.ssh/config host
# matching during the SpoolBuddy remote-update flow). Setting LOGNAME/USER
# makes getpass.getuser() resolve via env vars instead of the passwd db;
# HOME=/app gives a writable home that is guaranteed to exist.
ENV HOME=/app
ENV USER=printops
ENV LOGNAME=printops

# Matplotlib (imported lazily by the STL thumbnail generator) tries to create
# its font/style cache at $HOME/.config/matplotlib on first import. /app is
# root-owned and not writable by the PUID:PGID the entrypoint drops to,
# which trips an EPERM warning in everyone's logs and forces matplotlib
# to fall back to a per-restart temp dir (paying the font-scan cost on
# every container restart). Pinning the cache dir to /tmp/matplotlib
# silences the warning and keeps the cache alive for the container's
# lifetime. /tmp is writable by any uid, so this works regardless of PUID.
ENV MPLCONFIGDIR=/tmp/matplotlib

EXPOSE 322
EXPOSE 990
EXPOSE 3000
EXPOSE 3002
EXPOSE 6000
EXPOSE 8000
EXPOSE 8554
EXPOSE 8883
EXPOSE 50000-50100

USER 1000:1000

# Health probes inherit the same non-root identity as the application.
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; uid, gid = os.getuid(), os.getgid(); assert uid > 0 and gid > 0; assert (uid, gid) == (int(os.environ.get('PUID', uid)), int(os.environ.get('PGID', gid))); urllib.request.urlopen(f'http://localhost:{os.environ.get(\"PORT\", \"8000\")}/health', timeout=5).close()"

# Run the application
# Use standard asyncio loop (uvloop has permission issues in some Docker environments)
# Port is configurable via PORT (default 8000); bind address via HOST (default
# 0.0.0.0). Set HOST=127.0.0.1 to bind loopback only, e.g. when a reverse proxy
# on the same host fronts the app. The shell expands these environment values
# and then replaces itself so Python/Uvicorn is the non-root PID 1.
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["sh", "-c", "exec python -m uvicorn backend.app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000} --loop asyncio"]
