from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from freeproxy import help as help_module
from freeproxy.help import COMMANDS, COMMANDS_BY_NAME, Command

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
MODULE_COMMANDS = tuple(command for command in COMMANDS if command.module is not None)


def _script_targets() -> dict[str, str]:
    with PYPROJECT.open("rb") as handle:
        data = tomllib.load(handle)
    return dict(data["project"]["scripts"])


def test_registry_matches_pyproject_scripts() -> None:
    scripts = _script_targets()
    names = [command.name for command in COMMANDS]

    assert names == list(scripts), "COMMANDS must list every script once, in pyproject order"
    assert len(names) == len(set(names))

    for command in COMMANDS:
        module, _, entry = scripts[command.name].partition(":")
        expected_entry = "cli" if command.name in {"freeproxy", "freeproxy-demo"} else "main"
        assert entry == expected_entry
        assert command.module == module
        assert command.builder == "build_parser"


def test_main_lists_every_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main([]) == 0
    output = capsys.readouterr().out

    for command in COMMANDS:
        assert command.name in output
        assert command.summary in output


def test_main_prints_argparse_help_for_one_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["doctor"]) == 0
    output = capsys.readouterr().out

    assert "usage: freeproxy-doctor" in output
    assert "--no-network" in output


def test_main_describes_server_without_starting_it(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["freeproxy"]) == 0
    captured = capsys.readouterr()

    assert "usage: freeproxy" in captured.out
    assert "--host" in captured.out
    assert "--port" in captured.out
    assert "--version" in captured.out
    assert captured.err == ""


def test_help_command_can_print_its_own_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["freeproxy-help"]) == 0
    output = capsys.readouterr().out
    assert "usage: freeproxy-help" in output
    assert "--json" in output


def test_json_registry_is_stable_and_secret_free(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["--json"]) == 0
    first = capsys.readouterr().out
    assert help_module.main(["--json"]) == 0
    second = capsys.readouterr().out

    assert first == second
    payload = json.loads(first)
    assert list(payload) == ["commands"]
    assert [entry["name"] for entry in payload["commands"]] == [
        command.name for command in COMMANDS
    ]
    for entry in payload["commands"]:
        assert list(entry) == ["name", "summary", "usage"]
        assert entry["usage"].startswith("uv run ")
        blob = " ".join(entry.values()).lower()
        assert not any(word in blob for word in ("token", "secret", "cookie", "api_key"))


def test_json_for_single_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["doctor", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == COMMANDS_BY_NAME["freeproxy-doctor"].as_dict()


def test_unknown_command_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["nope"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unknown command" in captured.err


def test_unknown_command_json_fails(capsys: pytest.CaptureFixture[str]) -> None:
    assert help_module.main(["nope", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unknown command" in payload["error"]


def test_argparse_error_is_json_with_json_flag(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as info:
        help_module.main(["--json", "--nope"])
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_help_still_prints_human_text(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        help_module.main(["--help"])
    assert info.value.code == 0
    assert "usage: freeproxy-help" in capsys.readouterr().out


def test_import_failure_is_reported_without_traceback(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = Command("freeproxy-broken", "broken", module="freeproxy.missing_module")
    monkeypatch.setitem(help_module.COMMANDS_BY_NAME, "freeproxy-broken", broken)

    assert help_module.main(["freeproxy-broken"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot load help for freeproxy-broken" in captured.err
    assert "Traceback" not in captured.err


def test_json_output_is_cp1252_safe() -> None:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(ROOT / "src"), env.get("PYTHONPATH", "")) if part
    )

    completed = subprocess.run(
        [sys.executable, "-m", "freeproxy.help", "--json"],
        capture_output=True,
        env=env,
        check=False,
    )

    assert completed.returncode == 0
    stderr = completed.stderr.decode("utf-8", errors="replace")
    assert "UnicodeEncodeError" not in stderr
    assert "Traceback" not in stderr
    # ensure_ascii keeps the payload printable in legacy code pages.
    stdout = completed.stdout.decode("ascii")
    payload = json.loads(stdout)
    assert [entry["name"] for entry in payload["commands"]] == [
        command.name for command in COMMANDS
    ]
    assert [entry["summary"] for entry in payload["commands"]] == [
        command.summary for command in COMMANDS
    ]


@pytest.mark.parametrize("command", MODULE_COMMANDS, ids=lambda command: command.name)
def test_parsers_are_publicly_constructible(command: Command) -> None:
    assert command.module is not None
    module = importlib.import_module(command.module)
    parser = getattr(module, command.builder)()
    assert isinstance(parser, argparse.ArgumentParser)
    assert parser.prog == "freeproxy" or parser.prog.startswith("freeproxy-")
