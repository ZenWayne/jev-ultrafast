# Jev Ultrafast Intranet E2E Test Workbench (Python 3.12 + uv + headless Chromium + CJK fonts)
# When running directly with Docker, pass --shm-size=1g so Chromium does not exhaust /dev/shm.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    JEV_BROWSER_MODE=headless \
    JEV_CHROME_PATH=/usr/bin/chromium \
    JEV_CHROME_NO_SANDBOX=true \
    JEV_BIND_HOST=0.0.0.0 \
    JEV_PORT=8766 \
    JEV_DB_PATH=/data/jev_workbench.sqlite3 \
    JEV_PROFILES_DIR=/data/profiles \
    JEV_ARTIFACTS_DIR=/data/artifacts

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    chromium \
    fonts-liberation \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /usr/local/bin/

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY jev_ultrafast ./jev_ultrafast

RUN uv sync --frozen --no-dev --no-editable \
    && useradd --create-home --uid 1000 --shell /usr/sbin/nologin jev \
    && mkdir -p /data/profiles /data/artifacts \
    && chown -R jev:jev /app /data

USER jev

EXPOSE 8766

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/healthz', timeout=3)"]

ENTRYPOINT ["/app/.venv/bin/jev-server"]
