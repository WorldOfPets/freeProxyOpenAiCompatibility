from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from freeproxy.setup import backup as backup_module
from freeproxy.setup.agents.base import SetupContext, apply_overwrite, commit_write
from freeproxy.setup.backup import atomic_write, backup_file
from tests._platform import assert_symlink_target

_NOW = "20240102-030405"


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - platform guard
        pytest.skip(f"cannot create a symlink in this environment: {exc}")


@pytest.fixture(autouse=True)
def _fixed_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_module, "timestamp", lambda now=None: _NOW)


def test_backup_file_returns_none_for_missing_path(tmp_path: Path) -> None:
    assert backup_file(tmp_path / "absent.jsonc") is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_backup_file_regular_file_preserves_content_and_mode(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text("user config\n", encoding="utf-8")
    path.chmod(0o600)

    backup = backup_file(path)

    assert backup == tmp_path / f"opencode.jsonc.bak-{_NOW}"
    assert not backup.is_symlink()
    assert backup.read_text(encoding="utf-8") == "user config\n"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600


def test_backup_file_symlink_stores_link_not_target_contents(tmp_path: Path) -> None:
    target = tmp_path / "target.jsonc"
    target.write_text("target contents\n", encoding="utf-8")
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(target, link)

    backup = backup_file(link)

    assert backup is not None
    assert backup.is_symlink()
    assert_symlink_target(backup, target)
    # The target is untouched and the backup is a link, not a copy of its data.
    assert target.read_text(encoding="utf-8") == "target contents\n"
    assert backup.read_text(encoding="utf-8") == "target contents\n"


def test_backup_file_dangling_symlink_preserves_link_without_creating_target(
    tmp_path: Path,
) -> None:
    missing_target = tmp_path / "outside.jsonc"
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(missing_target, link)

    backup = backup_file(link)

    assert backup is not None
    assert backup.is_symlink()
    assert_symlink_target(backup, missing_target)
    assert not missing_target.exists()


def test_backup_file_skips_dangling_bak_symlink_and_never_writes_its_target(
    tmp_path: Path,
) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text("user config\n", encoding="utf-8")
    outside = tmp_path / "outside-target"
    occupied = tmp_path / f"opencode.jsonc.bak-{_NOW}"
    _symlink_or_skip(outside, occupied)

    backup = backup_file(path)

    assert backup == tmp_path / f"opencode.jsonc.bak-{_NOW}-1"
    assert backup is not None and backup.is_file() and not backup.is_symlink()
    assert backup.read_text(encoding="utf-8") == "user config\n"
    # The pre-existing dangling .bak-* link was neither followed nor written.
    assert occupied.is_symlink()
    assert_symlink_target(occupied, outside)
    assert not outside.exists()


def test_backup_file_skips_existing_valid_bak_symlink(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text("user config\n", encoding="utf-8")
    outside = tmp_path / "outside-target"
    outside.write_text("outside sentinel\n", encoding="utf-8")
    occupied = tmp_path / f"opencode.jsonc.bak-{_NOW}"
    _symlink_or_skip(outside, occupied)

    backup = backup_file(path)

    assert backup == tmp_path / f"opencode.jsonc.bak-{_NOW}-1"
    assert outside.read_text(encoding="utf-8") == "outside sentinel\n"


def test_atomic_write_replaces_symlink_without_touching_target(tmp_path: Path) -> None:
    target = tmp_path / "target.jsonc"
    target.write_text("target sentinel\n", encoding="utf-8")
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(target, link)

    atomic_write(link, "new config\n")

    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "new config\n"
    assert target.read_text(encoding="utf-8") == "target sentinel\n"


def test_atomic_write_replaces_dangling_symlink_without_creating_target(tmp_path: Path) -> None:
    missing_target = tmp_path / "outside.jsonc"
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(missing_target, link)

    atomic_write(link, "new config\n")

    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "new config\n"
    assert not missing_target.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_atomic_write_preserves_regular_file_mode(tmp_path: Path) -> None:
    path = tmp_path / "opencode.jsonc"
    path.write_text("old\n", encoding="utf-8")
    path.chmod(0o600)

    atomic_write(path, "new\n")

    assert path.read_text(encoding="utf-8") == "new\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "error",
    [PermissionError(13, "Access is denied"), OSError(5, "I/O error")],
    ids=["permission", "oserror"],
)
def test_atomic_write_temp_open_error_fails_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    calls: list[str] = []

    def fake_open(path: object, *args: object, **kwargs: object) -> int:
        calls.append(str(path))
        raise error

    monkeypatch.setattr(backup_module.os, "open", fake_open)

    with pytest.raises(type(error)):
        atomic_write(tmp_path / "opencode.jsonc", "new config\n")

    assert len(calls) == 1
    assert not list(tmp_path.glob(".*.tmp"))


def test_atomic_write_temp_name_collision_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open
    calls: list[str] = []

    def fake_open(path: object, flags: int, mode: int = 0o777) -> int:
        calls.append(str(path))
        if len(calls) <= 2:
            raise FileExistsError(17, "exists", str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(backup_module.os, "open", fake_open)

    atomic_write(tmp_path / "opencode.jsonc", "new config\n")

    assert len(calls) == 3
    assert (tmp_path / "opencode.jsonc").read_text(encoding="utf-8") == "new config\n"
    assert not list(tmp_path.glob(".*.tmp"))


def test_atomic_write_temp_name_search_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake_open(path: object, *args: object, **kwargs: object) -> int:
        calls.append(str(path))
        raise FileExistsError(17, "exists", str(path))

    monkeypatch.setattr(backup_module.os, "open", fake_open)

    with pytest.raises(OSError, match="no free temporary file name"):
        atomic_write(tmp_path / "opencode.jsonc", "new config\n")

    assert len(calls) == backup_module._TEMP_ATTEMPTS == 100
    assert not list(tmp_path.glob(".*.tmp"))


def _ctx(*, force: bool) -> SetupContext:
    return SetupContext(base_url="http://127.0.0.1:8080/v1", api_key_env="KEY", force=force)


def test_apply_overwrite_refuses_dangling_symlink_without_force(tmp_path: Path) -> None:
    missing_target = tmp_path / "outside.jsonc"
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(missing_target, link)

    result = apply_overwrite("opencode", link, "new config\n", _ctx(force=False), refusal="exists")

    assert result.action == "refused"
    assert result.error == "exists"
    assert link.is_symlink()
    assert_symlink_target(link, missing_target)
    assert not missing_target.exists()


def test_apply_overwrite_force_backs_up_link_and_replaces_without_target_write(
    tmp_path: Path,
) -> None:
    missing_target = tmp_path / "outside.jsonc"
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(missing_target, link)

    result = apply_overwrite("opencode", link, "new config\n", _ctx(force=True), refusal="exists")

    assert result.action == "updated"
    assert result.backup is not None
    assert result.backup.is_symlink()
    assert_symlink_target(result.backup, missing_target)
    assert not link.is_symlink()
    assert link.read_text(encoding="utf-8") == "new config\n"
    assert not missing_target.exists()


def test_commit_write_backs_up_dangling_symlink_as_link(tmp_path: Path) -> None:
    missing_target = tmp_path / "outside.jsonc"
    link = tmp_path / "opencode.jsonc"
    _symlink_or_skip(missing_target, link)

    result = commit_write("opencode", link, "new config\n")

    assert result.backup is not None
    assert result.backup.is_symlink()
    assert_symlink_target(result.backup, missing_target)
    assert not missing_target.exists()
    assert link.read_text(encoding="utf-8") == "new config\n"
