from __future__ import annotations

import json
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
