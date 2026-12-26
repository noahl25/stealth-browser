# syntax=docker/dockerfile:1

FROM cloudflare/cloudflared:latest AS cloudflared
FROM python:3.14-slim-bookworm

ADD https://github.com/novnc/noVNC/archive/refs/tags/v1.6.0.tar.gz /tmp/novnc.tar.gz

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    CLOAKBROWSER_CACHE_DIR=/opt/cloakbrowser \
    CLOAKBROWSER_AUTO_UPDATE=false

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN python -m pip install --no-cache-dir uv==0.11.17 \
    && uv sync --frozen --no-dev --no-install-project

# Playwright maintains the Chromium libraries, fonts, and Xvfb dependencies.
RUN .venv/bin/python -m playwright install-deps chromium \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libgtk-3-0 \
        libx11-xcb1 \
        libxshmfence1 \
        x11vnc \
    && mkdir -p /opt/noVNC \
    && tar -xzf /tmp/novnc.tar.gz --strip-components=1 -C /opt/noVNC \
    && rm -f /tmp/novnc.tar.gz \
    && rm -rf /var/lib/apt/lists/*

RUN .venv/bin/python -m cloakbrowser install

COPY --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared

COPY README.md browser_utils.py human_takeover.py mcp_server.py file_transfer.py ./

RUN groupadd --gid 10001 browser \
    && useradd --uid 10001 --gid browser --create-home --shell /usr/sbin/nologin browser \
    && install -d -o browser -g browser /home/browser/stealth-browser

USER browser

ENV HOME=/home/browser \
    STEALTH_BROWSER_PROFILE=/home/browser/stealth-browser \
    STEALTH_MCP_HOST=0.0.0.0 \
    STEALTH_MCP_PORT=8000 \
    STEALTH_NOVNC_DIR=/opt/noVNC \
    XDG_CACHE_HOME=/tmp/cache \
    XDG_CONFIG_HOME=/tmp/config

VOLUME ["/home/browser/stealth-browser"]
EXPOSE 8000

CMD ["/app/.venv/bin/python", "mcp_server.py", "--transport=streamable-http"]

