from __future__ import annotations

import tomllib
from pathlib import Path

from freeproxy import __version__
from freeproxy.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def _project_metadata() -> dict[str, object]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        return tomllib.load(handle)["project"]


def test_release_version_is_consistent() -> None:
    project = _project_metadata()

    assert project["version"] == __version__
    assert Settings.model_fields["version"].default == __version__


def test_pyproject_metadata_lists_supported_providers() -> None:
    project = _project_metadata()
    keywords = project["keywords"]
    assert isinstance(keywords, list)
    text = f"{project['description']} {' '.join(str(item) for item in keywords)}".lower()

    for provider in (
        "glm",
        "qwen",
        "deepseek",
        "gigachat",
        "yandex",
        "yandexgpt",
        "arena",
        "pollinations",
    ):
        assert provider in text
