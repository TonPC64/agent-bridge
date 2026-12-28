from pathlib import Path

from examples import run_agy_co_developer as agy


def test_command_pins_helium_high_model(monkeypatch):
    monkeypatch.setattr(agy, "AGY_BIN", "/usr/bin/agy")
    cmd = agy.build_command("hello")
    assert cmd[cmd.index("--model") + 1] == "gemini-helium-high"
    assert cmd[cmd.index("--output-format") + 1] == "json"


def test_agy_reply_keeps_reported_total_without_double_counting_cache_or_thinking():
    output = (
        b'{"response":"done","usage":{"input_tokens":20,"output_tokens":7,'
        b'"cache_read_tokens":14,"thinking_tokens":5,"total_tokens":27}}'
    )
    assert agy.agy_reply(output) == ("done", {"input_tokens": 20, "output_tokens": 7, "total_tokens": 27})
    assert agy.agy_reply(b"") == ("", None)


def test_split_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(agy, "ALLOWED_ROOTS", [tmp_path.resolve()])
    repo = tmp_path / "repo"
    repo.mkdir()
    default = Path("/default")
    assert agy.split_cwd("do it", default) == (default, "do it", None)
    assert agy.split_cwd(f"cwd: {repo}\ndo it", default) == (repo.resolve(), "do it", None)
    assert agy.split_cwd("cwd: /etc\ndo it", default)[2] is not None
    assert agy.split_cwd(f"cwd: {tmp_path}/../x\ndo it", default)[2] is not None
