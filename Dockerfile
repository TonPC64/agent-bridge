# syntax=docker/dockerfile:1.7

# Stage 1: Build the optional React/Vite dashboard bundle on Alpine
FROM node:24-alpine AS dashboard-build
WORKDIR /src/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

# Stage 2: Install Python dependencies into an isolated venv on pure Alpine
FROM alpine:latest AS python-build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
RUN apk add --no-cache python3 binutils
ENV UV_LINK_MODE=copy \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ ./src/
COPY --from=dashboard-build /src/dashboard/dist ./dashboard/dist
RUN uv venv --python /usr/bin/python3 /opt/venv \
 && uv pip install --python /opt/venv/bin/python --no-cache ".[dashboard]" \
 && find /opt/venv \( -type d -name __pycache__ -o -type d -name tests -o -type d -name test \) -exec rm -rf {} + \
 && find /opt/venv -type f \( -name '*.pyc' -o -name '*.pyo' -o -name '*.pyi' -o -name '*.proto' -o -name '*.c' -o -name '*.h' \) -delete \
 && find /opt/venv -type f -name '*.so*' -exec strip --strip-unneeded {} + 2>/dev/null || true

# Stage 3: Single pure minimal non-root Alpine image (supports dashboard & MCP modes)
FROM alpine:latest AS runtime
LABEL org.opencontainers.image.source="https://github.com/TonPC64/agent-bridge" \
      org.opencontainers.image.description="Agent Bridge connects coding agents to remote A2A and local ACP agents through one MCP server." \
      org.opencontainers.image.licenses="MIT"

ENV PATH="/opt/venv/bin:$PATH" \
    HOME="/var/lib/agent-bridge" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    AGENT_BRIDGE_MODE="dashboard" \
    AGENT_BRIDGE_DASHBOARD_HOST="127.0.0.1" \
    AGENT_BRIDGE_DASHBOARD_PORT="9100"

RUN apk add --no-cache python3 \
 && rm -rf /usr/lib/python*/ensurepip \
           /usr/lib/python*/idlelib \
           /usr/lib/python*/tkinter \
           /usr/lib/python*/turtle* \
           /usr/lib/python*/pydoc_data \
           /usr/lib/python*/test \
           /usr/lib/python*/site-packages/pip* \
 && find /usr/lib/python* -type d -name __pycache__ -exec rm -rf {} + \
 && find /usr/lib/python* -type f -name '*.pyc' -delete \
 && addgroup -S app \
 && adduser -S -G app -h /var/lib/agent-bridge -s /sbin/nologin app \
 && mkdir -p /var/lib/agent-bridge/.config/agent-bridge \
 && chown -R app:app /var/lib/agent-bridge

COPY --from=python-build /opt/venv /opt/venv
COPY --chmod=755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

USER app
WORKDIR /var/lib/agent-bridge
EXPOSE 9100

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD sh -c 'if [ "${AGENT_BRIDGE_MODE:-dashboard}" = "mcp" ]; then exit 0; fi; python3 -c "import os, urllib.request; host = os.environ.get(\"AGENT_BRIDGE_DASHBOARD_HOST\", \"127.0.0.1\"); host = \"127.0.0.1\" if host == \"0.0.0.0\" else host; port = os.environ.get(\"AGENT_BRIDGE_DASHBOARD_PORT\", \"9100\"); urllib.request.urlopen(f\"http://{host}:{port}/login\" if os.environ.get(\"AGENT_BRIDGE_DASHBOARD_TOKEN\") else f\"http://{host}:{port}/api/agents\", timeout=3)"' || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
