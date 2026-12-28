"""Read Claude Code's final JSON result for the local Claude executors."""

import json

from mcp_a2a_bridge.usage import token_usage


def claude_reply(
    stdout: bytes, stderr: bytes, returncode: int, empty_reply: str
) -> tuple[str, dict[str, int] | None]:
    output = ""
    diagnostics = stderr.decode(errors="replace").strip()
    usage = None
    try:
        result = json.loads(stdout)
    except ValueError:
        result = None
    if isinstance(result, dict):
        if isinstance(result.get("result"), str):
            output = result["result"].strip()
        if not output and isinstance(result.get("errors"), list):
            output = "\n".join(error for error in result["errors"] if isinstance(error, str))
        usage = token_usage(result.get("usage"))
    if returncode == 0:
        return output or diagnostics or empty_reply, usage
    detail = diagnostics or output or "Claude exited without an error message."
    return f"Claude exited with status {returncode}: {detail}", usage
