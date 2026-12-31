# syntax=docker/dockerfile:1.7

# Stage 1: Build the optional React/Vite dashboard bundle
FROM node:24-alpine AS dashboard-build
WORKDIR /src/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

# Stage 2: Build wheel & isolated virtualenv on Alpine (smallest Python distro)
FROM python:3.12-alpine AS python-build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
COPY --from=dashboard-build /src/dashboard/dist ./dashboard/dist
RUN uv venv /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-cache ".[dashboard]"

# Stage 3: Minimal non-root Alpine runtime image
FROM python:3.12-alpine AS runtime
LABEL org.opencontainers.image.source="https://github.com/TonPC64/agent-bridge" \
      org.opencontainers.image.description="Agent Bridge connects coding agents to remote A2A and local ACP agents through one MCP server." \
      org.opencontainers.image.licenses="MIT"

ENV PATH="/opt/venv/bin:$PATH" \
    HOME="/var/lib/agent-bridge" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    A2A_BRIDGE_DASHBOARD_HOST="127.0.0.1" \
    A2A_BRIDGE_DASHBOARD_PORT="9100"

RUN addgroup -S app \
 && adduser -S -G app -h /var/lib/agent-bridge -s /sbin/nologin app \
 && mkdir -p /var/lib/agent-bridge/.config/a2a-bridge \
 && chown -R app:app /var/lib/agent-bridge

COPY --from=python-build /opt/venv /opt/venv

USER app
WORKDIR /var/lib/agent-bridge
EXPOSE 9100

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; host = os.environ.get('A2A_BRIDGE_DASHBOARD_HOST', '127.0.0.1'); host = '127.0.0.1' if host == '0.0.0.0' else host; port = os.environ.get('A2A_BRIDGE_DASHBOARD_PORT', '9100'); urllib.request.urlopen(f'http://{host}:{port}/login' if os.environ.get('A2A_BRIDGE_DASHBOARD_TOKEN') else f'http://{host}:{port}/api/agents', timeout=3)" || exit 1

CMD ["agent-bridge-dashboard"]
