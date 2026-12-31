#!/bin/sh
set -eu

if [ "$#" -gt 0 ]; then
  exec "$@"
fi

case "${AGENT_BRIDGE_MODE:-dashboard}" in
  dashboard)
    exec agent-bridge-dashboard
    ;;
  mcp)
    exec agent-bridge
    ;;
  *)
    echo "Unsupported AGENT_BRIDGE_MODE: ${AGENT_BRIDGE_MODE} (expected 'dashboard' or 'mcp')" >&2
    exit 2
    ;;
esac
