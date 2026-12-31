from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

from freeproxy import __version__
from freeproxy.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def _project_metadata() -> dict[str, object]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]


def _lock_version() -> str:
    with (ROOT / "uv.lock").open("rb") as handle:
        lock = tomllib.load(handle)
    package = next(item for item in lock["package"] if item.get("name") == "freeproxyapi")
    return str(package["version"])


def _configured_provider_ids() -> set[str]:
    data = json.loads((ROOT / "config" / "providers.json").read_text(encoding="utf-8"))
    return {str(item["id"]) for item in data["providers"]}


def test_release_version_is_consistent() -> None:
    project = _project_metadata()

    assert project["version"] == __version__
    assert Settings.model_fields["version"].default == __version__
    assert _lock_version() == __version__


def test_agents_matrix_modes_match_cli() -> None:
    from freeproxy.setup.agents import AGENTS

    docs = (ROOT / "docs" / "agents.md").read_text(encoding="utf-8")
    missing = [
        f"{agent.display_name} ({agent.support})"
        for agent in AGENTS
        if f"| {agent.display_name} | `{agent.support}` |" not in docs
    ]
    assert missing == []


def test_pyproject_metadata_lists_supported_providers() -> None:
    project = _project_metadata()
    keywords = project["keywords"]
    assert isinstance(keywords, list)
    text = f"{project['description']} {' '.join(str(item) for item in keywords)}".lower()
    aliases = {"giga": "gigachat"}

    missing = sorted(
        provider
        for provider in _configured_provider_ids()
        if aliases.get(provider, provider) not in text
    )
    assert missing == []


def test_desktop_release_versions_match() -> None:
    script = ROOT / "packaging/check_release_version.py"
    version = str(_project_metadata()["version"])
    good = subprocess.run(
        [sys.executable, str(script), "--tag", f"v{version}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert good.returncode == 0, good.stderr
    bad = subprocess.run(
        [sys.executable, str(script), "--tag", "v0.0.0-invalid"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert "release tag" in bad.stderr


def test_windows_release_smokes_the_installer_before_upload() -> None:
    script = "./packaging/desktop/smoke_nsis.ps1"
    for workflow in ("ci.yml", "release.yml"):
        text = (ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")
        assert text.count(f"run: {script}") == 1
        assert text.index(f"run: {script}") < text.index(
            "path: src-tauri/target/release/bundle/nsis/*-setup.exe"
        )
    assert (ROOT / script.removeprefix("./")).is_file()
