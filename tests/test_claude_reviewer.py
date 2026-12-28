from pathlib import Path

from examples.claude_result import claude_reply
from examples.run_claude_reviewer import build_card, build_command


def test_reviewer_does_not_start_zsh():
    source = Path("examples/run_claude_reviewer.py").read_text()

    assert "asyncio.create_subprocess_exec(\n                *command," in source
    assert 'shell_command = ["/bin/zsh"' not in source


def test_process_reply_includes_stderr_for_failed_review():
    assert claude_reply(b"", b"authentication failed", 1, "empty")[0] == (
        "Claude exited with status 1: authentication failed"
    )


def test_process_reply_does_not_return_empty_success():
    assert claude_reply(b"", b"", 0, "empty") == ("empty", None)
    assert claude_reply(b'{"partial":', b"", 0, "empty") == ("empty", None)


def test_reviewer_uses_opus_1m_high_and_no_bare():
    cmd = build_command("review", preflighted=True)
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5[1m]"
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert "--bare" not in cmd  # --bare skips the keychain login
    assert "Opus 5.5" in build_card().description


def test_claude_returns_only_reply_and_counts_all_input_including_cache():
    output = (
        b'{"type":"result","result":"review done","usage":{"input_tokens":20,'
        b'"cache_creation_input_tokens":10,"cache_read_input_tokens":80,"output_tokens":4}}'
    )
    assert claude_reply(output, b"", 0, "empty") == (
        "review done", {"input_tokens": 110, "output_tokens": 4, "total_tokens": 114}
    )
