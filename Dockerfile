FROM python:3.13-slim AS calibre-bundle

ARG TARGETARCH
# Official binary bundle, pinned for both supported architectures. Keep the
# download/archive in this stage so they do not inflate the runtime image.
RUN python - <<'PYINSTALL'
import hashlib
import os
import shutil
import tarfile
import urllib.request

archives = {
    "amd64": ("x86_64", "7627722d7357a35fa5bf5524ea5f9ae2f11a08b46a9ec58d3120aa6412fa700e"),
    "arm64": ("arm64", "6c4edc6946a2582281a8759e40b156ae22cf53de357acfc5d8c989205a98661b"),
}
arch, expected = archives[os.environ["TARGETARCH"]]
url = f"https://download.calibre-ebook.com/9.20.0/calibre-9.20.0-{arch}.txz"
with urllib.request.urlopen(url, timeout=120) as source, open("/tmp/calibre.txz", "wb") as target:
    shutil.copyfileobj(source, target)
with open("/tmp/calibre.txz", "rb") as source:
    actual = hashlib.file_digest(source, "sha256").hexdigest()
if actual != expected:
    raise SystemExit("Calibre archive checksum mismatch")
with tarfile.open("/tmp/calibre.txz") as archive:
    archive.extractall("/opt/calibre", filter="data")
PYINSTALL

FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.18 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH" \
    BOOKSYNC_DATA_DIR=/data \
    BOOKSYNC_LOG_LEVEL=info

# Only system libraries needed by the headless bundle; no distro Qt/Calibre.
RUN apt-get update \
    && apt-get install -y --no-install-recommends util-linux \
       libegl1 libopengl0 libglx0 libxkbcommon0 libfontconfig1 libnss3 libgbm1 \
       libxcomposite1 libxdamage1 libxrandr2 libxtst6 libasound2t64 \
       libxkbfile1 libxcb-dri3-0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=calibre-bundle /opt/calibre /opt/calibre
RUN ln -s /opt/calibre/ebook-convert /usr/local/bin/ebook-convert

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

COPY alembic.ini ./
COPY migrations ./migrations
COPY docker-entrypoint.sh ./
RUN groupadd --system --gid 999 booksync \
    && useradd --system --uid 999 --gid booksync --create-home booksync \
    && mkdir -p /data /var/lib/shpindex/convert \
    && chown booksync:booksync /data /var/lib/shpindex/convert

USER booksync
EXPOSE 8000
CMD ["sh", "/app/docker-entrypoint.sh"]
