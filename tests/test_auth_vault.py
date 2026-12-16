from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import struct
import subprocess
import types
import zipfile
from pathlib import Path

import pytest

from freeproxy.auth import audit, fslinks, vault
from freeproxy.auth import cli as auth_cli
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import AuthStoreError, TokenStore, secure_write
from freeproxy.auth.vault import VaultAuthError, VaultError

PASSPHRASE = "correct horse battery staple"
SECRETS = {
    "deepseek": "deepseek-token-secret",
    "qwen": "qwen-token-secret",
    "glm": "glm-token-secret",
}


def _paths(tmp_path: Path) -> AuthPaths:
    return AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "secrets" / "browser",
        deepseek_repo=tmp_path / "repos" / "deepseek",
        qwen_repo=tmp_path / "repos" / "qwen",
        glm_repo=tmp_path / "repos" / "glm",
    )


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _seed(paths: AuthPaths) -> None:
    store = TokenStore(paths.store)
    for provider, token in SECRETS.items():
        store.upsert(
            provider,
            {"token": token, "cookies": [{"name": "sid", "value": f"cookie-{provider}"}]},
        )
        profile = paths.browser_profile(provider)
        (profile / "Default" / "Local Storage" / "leveldb").mkdir(parents=True)
        (profile / "Default" / "Local Storage" / "leveldb" / "000001.log").write_text(
            f"storage-{provider}", encoding="utf-8"
        )
        (profile / "Default" / "Preferences").write_text(f"prefs-{provider}", encoding="utf-8")
        (profile / "Default" / "Cookies").write_text(f"cookie-{provider}", encoding="utf-8")
        (profile / "Default" / "Cache" / "data_0").mkdir(parents=True)
        (profile / "Default" / "Cache" / "data_0" / "entry").write_text("cache", encoding="utf-8")
        (profile / "SingletonLock").write_text("lock", encoding="utf-8")
        exports = paths.export_dir_for(provider)
        exports.mkdir(parents=True)
        (exports / "auth_token.txt").write_text(f"export-{provider}", encoding="utf-8")


def _export(paths: AuthPaths, tmp_path: Path, providers: str | tuple[str, ...] = "all") -> Path:
    out = tmp_path / "auth.vault"
    vault.export_archive(paths, providers, out, PASSPHRASE)
    return out


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _custom_paths(tmp_path: Path) -> AuthPaths:
    return AuthPaths(
        store=tmp_path / "custom-store" / "tokens.json",
        browser_dir=tmp_path / "custom-browser",
        deepseek_repo=tmp_path / "repos" / "deepseek",
        qwen_repo=tmp_path / "repos" / "qwen",
        glm_repo=tmp_path / "repos" / "glm",
    )


def _manifest(entries: list[dict], providers: list[str] | None = None) -> dict:
    return {
        "format": vault.MANIFEST_FORMAT,
        "version": vault.ARCHIVE_VERSION,
        "created_at": "2026-01-01T00:00:00Z",
        "app_version": "0.1.0",
        "providers": providers or ["qwen"],
        "entries": entries,
    }


def _build_archive(
    tmp_path: Path,
    manifest: dict,
    files: dict[str, bytes],
    *,
    compression: int = zipfile.ZIP_STORED,
    passphrase: str = PASSPHRASE,
) -> Path:
    zip_path = tmp_path / "payload.zip"
    with zipfile.ZipFile(zip_path, "w", compression=compression) as archive:
        archive.writestr(vault.MANIFEST_NAME, json.dumps(manifest))
        for name, data in files.items():
            archive.writestr(name, data)
    out = tmp_path / "custom.vault"
    vault._encrypt_zip(zip_path, out, passphrase, n=2**10)
    return out


def _decrypted_entries(tmp_path: Path, archive: Path) -> dict[str, bytes]:
    zip_path = tmp_path / f"{archive.stem}-payload.zip"
    vault._decrypt_archive(archive, zip_path, PASSPHRASE)
    with zipfile.ZipFile(zip_path) as payload:
        return {info.filename: payload.read(info.filename) for info in payload.infolist()}


def _symlink_dir_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a directory symlink here: {exc}")


def _junction_dir_or_skip(link: Path, target: Path) -> None:
    if os.name != "nt":
        pytest.skip("directory junctions are Windows-only")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        pytest.skip(f"cannot create a directory junction here: {detail}")


def _redirect_dir_or_skip(link: Path, target: Path, kind: str) -> None:
    if kind == "junction":
        _junction_dir_or_skip(link, target)
    else:
        _symlink_dir_or_skip(link, target)


def test_yandex_token_only_round_trip(tmp_path):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert(
        "yandex",
        {"api_key": "test-yandex-key", "folder_id": "folder-1"},
    )
    out = tmp_path / "yandex.vault"
    exported = vault.export_archive(paths, "yandex", out, PASSPHRASE)
    assert exported.providers == ("yandex",)
    raw = out.read_bytes()
    assert b"test-yandex-key" not in raw
    assert b"folder-1" not in raw

    shutil.rmtree(paths.secrets_dir)
    result = vault.import_archive(paths, out, PASSPHRASE, providers=("yandex",))
    assert result.providers == ("yandex",)
    assert result.token_providers == ("yandex",)
    restored = TokenStore(paths.store).provider("yandex")
    assert restored is not None
    assert restored["api_key"] == "test-yandex-key"
    assert restored["folder_id"] == "folder-1"
    assert not paths.browser_profile("yandex").exists()
    assert not paths.export_dir_for("yandex").exists()


def test_export_import_round_trip(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path)

    raw = archive.read_bytes()
    assert raw[:7] == b"FPVAULT"
    assert raw[7] == 1
    for secret in (*SECRETS.values(), PASSPHRASE):
        assert secret.encode() not in raw

    shutil.rmtree(paths.secrets_dir)
    result = vault.import_archive(paths, archive, PASSPHRASE, providers=["all"])

    assert result.providers == ("deepseek", "qwen", "glm")
    assert result.token_providers == ("deepseek", "qwen", "glm")
    store = TokenStore(paths.store)
    for provider, token in SECRETS.items():
        assert store.provider(provider)["token"] == token
        profile = paths.browser_profile(provider)
        assert (profile / "Default" / "Cookies").read_text(encoding="utf-8") == f"cookie-{provider}"
        assert (profile / "Default" / "Preferences").is_file()
        assert not (profile / "Default" / "Cache").exists()
        assert not (profile / "SingletonLock").exists()
        assert (paths.export_dir_for(provider) / "auth_token.txt").is_file()


def test_export_cleans_plaintext_staging_and_sweeps_old(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    stale = paths.store.parent / f"{vault.EXPORT_STAGING_PREFIX}stale"
    stale.mkdir(parents=True)
    (stale / "payload").write_text("plaintext", encoding="utf-8")
    old = 1_600_000_000
    os.utime(stale, (old, old))
    out = tmp_path / "result.vault"

    vault.export_archive(paths, "qwen", out, PASSPHRASE)

    assert not stale.exists()
    assert not list(paths.store.parent.glob(f"{vault.EXPORT_STAGING_PREFIX}*"))
    assert not list(tmp_path.glob("*.zip"))
    assert out.is_file()


def test_fresh_staging_dirs_are_swept_by_preflight_export(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    fresh_export = paths.store.parent / f"{vault.EXPORT_STAGING_PREFIX}fresh"
    fresh_import = paths.store.parent / f"{vault.IMPORT_STAGING_PREFIX}fresh"
    for directory in (fresh_export, fresh_import):
        directory.mkdir(parents=True)
        (directory / "payload").write_text("plaintext", encoding="utf-8")

    vault.preflight_export(paths, "qwen")

    assert not fresh_export.exists()
    assert not fresh_import.exists()


def test_fresh_staging_dirs_are_swept_by_preflight_import(tmp_path):
    paths = _paths(tmp_path)
    archive = tmp_path / "dummy.vault"
    archive.write_bytes(b"not decrypted during preflight")
    fresh = paths.store.parent / f"{vault.IMPORT_STAGING_PREFIX}fresh"
    fresh.mkdir(parents=True)
    (fresh / "plaintext").write_text("payload", encoding="utf-8")

    vault.preflight_import(paths, archive)

    assert not fresh.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_staging_dirs_are_created_with_private_mode(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    for prefix in (vault.EXPORT_STAGING_PREFIX, vault.IMPORT_STAGING_PREFIX):
        staging = vault._new_staging(paths, prefix)
        try:
            assert staging.parent == paths.store.parent
            assert stat.S_IMODE(os.lstat(staging).st_mode) == 0o700
        finally:
            vault._cleanup_staging(staging)

    _seed(paths)
    modes: list[int] = []
    real_write = vault._write_zip

    def _record_mode(zip_path, *args, **kwargs):
        modes.append(stat.S_IMODE(os.lstat(zip_path.parent).st_mode))
        return real_write(zip_path, *args, **kwargs)

    monkeypatch.setattr(vault, "_write_zip", _record_mode)
    vault.export_archive(paths, "qwen", tmp_path / "private.vault", PASSPHRASE)
    assert modes == [0o700]


def test_sweep_skips_symlinked_staging_and_preserves_target(tmp_path):
    paths = _paths(tmp_path)
    paths.store.parent.mkdir(parents=True)
    target = tmp_path / "plaintext-target"
    target.mkdir()
    (target / "secret").write_text("keep", encoding="utf-8")
    links = [
        paths.store.parent / f"{vault.EXPORT_STAGING_PREFIX}link",
        paths.store.parent / f"{vault.IMPORT_STAGING_PREFIX}link",
    ]
    for link in links:
        _symlink_dir_or_skip(link, target)

    vault._sweep_stale_staging(paths)

    for link in links:
        assert link.is_symlink()
        vault._cleanup_staging(link)
        assert link.is_symlink()
    assert (target / "secret").read_text(encoding="utf-8") == "keep"


def test_sweep_ignores_regular_files_with_staging_prefix(tmp_path):
    paths = _paths(tmp_path)
    paths.store.parent.mkdir(parents=True)
    files = [
        paths.store.parent / f"{vault.EXPORT_STAGING_PREFIX}file",
        paths.store.parent / f"{vault.IMPORT_STAGING_PREFIX}file",
    ]
    for item in files:
        item.write_text("plaintext", encoding="utf-8")

    vault._sweep_stale_staging(paths)

    for item in files:
        assert item.is_file()
        assert item.read_text(encoding="utf-8") == "plaintext"


def test_export_failure_cleans_staging(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)

    def _fail(*args, **kwargs):
        raise OSError(errno.EIO, "disk full")

    monkeypatch.setattr(vault, "_encrypt_zip", _fail)
    with pytest.raises(OSError):
        vault.export_archive(paths, "qwen", tmp_path / "failed.vault", PASSPHRASE)

    assert not list(paths.store.parent.glob(f"{vault.EXPORT_STAGING_PREFIX}*"))
    assert not list(tmp_path.glob("*.zip"))


def test_staging_cleanup_failure_is_reported(tmp_path, monkeypatch, capsys):
    staging = tmp_path / "staging"

    def _busy(path):
        raise OSError(errno.EBUSY, "busy")

    monkeypatch.setattr(vault.shutil, "rmtree", _busy)
    vault._cleanup_staging(staging)

    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert str(staging) in captured.err


def test_export_refuses_auth_state_targets(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    for target in (
        paths.store,
        paths.store.with_name(paths.store.name + ".bak-1"),
        paths.audit_log,
        paths.upstream_env_path,
        Path(".env"),
        Path("config/providers.local.json"),
        paths.browser_dir,
        paths.browser_dir / "anything.vault",
        paths.export_dir / "anything.vault",
        paths.browser_profile("glm"),
        paths.export_dir_for("glm"),
        paths.secrets_dir / "deepseek-auth.json",
        paths.secrets_dir / "cache.sqlite",
    ):
        with pytest.raises(VaultError, match="refusing to overwrite|outside the auth"):
            vault.export_archive(paths, "qwen", target, PASSPHRASE)

    allowed = paths.secrets_dir / "auth.vault"
    result = vault.export_archive(paths, "qwen", allowed, PASSPHRASE)
    assert result.archive == allowed
    assert allowed.is_file()


@pytest.mark.skipif(
    os.path.normcase("A") == "A",
    reason="case-sensitive filesystem",
)
def test_export_refuses_case_insensitive_audit_target(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    target = paths.secrets_dir / "AUDIT.LOG"
    with pytest.raises(VaultError, match="refusing to overwrite auth state"):
        vault.export_archive(paths, "qwen", target, PASSPHRASE)
    assert not target.exists()


def test_export_refuses_credential_files_and_backups_anywhere(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    sibling_repo = paths.deepseek_repo
    sibling_repo.mkdir(parents=True)
    for target in (
        tmp_path / ".env.bak-20260101-000000",
        config_dir / "providers.local.json.bak-x",
        sibling_repo / "deepseek-auth.json",
    ):
        with pytest.raises(VaultError, match="refusing to overwrite a credential file"):
            vault.export_archive(paths, "qwen", target, PASSPHRASE)
        assert not target.exists()


def test_export_allows_vault_outside_secrets(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    target = tmp_path / "backups" / "auth-profile.vault"

    result = vault.export_archive(paths, "qwen", target, PASSPHRASE)

    assert result.archive == target
    assert target.is_file()


def test_export_does_not_follow_symlinked_browser_root(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    external = tmp_path / "external-browser"
    external.mkdir()
    (external / "Cookies").write_text("outside-browser-secret", encoding="utf-8")
    profile = paths.browser_profile("qwen")
    shutil.rmtree(profile)
    _symlink_dir_or_skip(profile, external)

    archive = tmp_path / "browser-symlink.vault"
    vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    entries = _decrypted_entries(tmp_path, archive)
    assert not any(name.startswith("browser/qwen/") for name in entries)
    assert all(b"outside-browser-secret" not in data for data in entries.values())


def test_export_does_not_follow_symlinked_export_root(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    external = tmp_path / "external-exports"
    external.mkdir()
    (external / "auth_token.txt").write_text("outside-export-secret", encoding="utf-8")
    exports = paths.export_dir_for("qwen")
    shutil.rmtree(exports)
    _symlink_dir_or_skip(exports, external)

    archive = tmp_path / "exports-symlink.vault"
    vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    entries = _decrypted_entries(tmp_path, archive)
    assert not any(name.startswith("exports/qwen/") for name in entries)
    assert all(b"outside-export-secret" not in data for data in entries.values())


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_export_refuses_link_like_browser_root(tmp_path, kind):
    paths = _paths(tmp_path)
    _seed(paths)
    external = tmp_path / "external-browser"
    (external / "qwen").mkdir(parents=True)
    (external / "qwen" / "Cookies").write_text("outside-browser-secret", encoding="utf-8")
    shutil.rmtree(paths.browser_dir)
    _redirect_dir_or_skip(paths.browser_dir, external, kind)

    archive = tmp_path / "browser-root-link.vault"
    with pytest.raises(VaultError, match="symlink or junction"):
        vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    assert not archive.exists()
    assert (external / "qwen" / "Cookies").is_file()


def test_export_refuses_junction_on_secrets_root(tmp_path):
    external = tmp_path / "external-secrets"
    (external / "browser" / "qwen").mkdir(parents=True)
    (external / "browser" / "qwen" / "Cookies").write_text("outside", encoding="utf-8")
    (external / "tokens.json").write_text(
        json.dumps({"version": 1, "providers": {"qwen": {"token": "qwen-token-secret"}}}),
        encoding="utf-8",
    )
    secrets = tmp_path / "secrets"
    _junction_dir_or_skip(secrets, external)
    paths = AuthPaths(store=secrets / "tokens.json", browser_dir=secrets / "browser")

    archive = tmp_path / "secrets-junction.vault"
    with pytest.raises(VaultError, match="configured auth directory is a symlink or junction"):
        vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    assert not archive.exists()
    assert (external / "browser" / "qwen" / "Cookies").is_file()


def test_export_warns_when_skipping_link_like_provider_dir(tmp_path, capsys):
    paths = _paths(tmp_path)
    _seed(paths)
    external = tmp_path / "external-qwen"
    external.mkdir()
    (external / "Cookies").write_text("outside", encoding="utf-8")
    shutil.rmtree(paths.browser_profile("qwen"))
    _junction_dir_or_skip(paths.browser_profile("qwen"), external)

    archive = tmp_path / "provider-junction.vault"
    result = vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    assert result.entries
    entries = _decrypted_entries(tmp_path, archive)
    assert not any(name.startswith("browser/qwen/") for name in entries)
    err = capsys.readouterr().err
    assert "symlink or junction" in err
    assert str(paths.browser_profile("qwen")) in err


def test_is_link_like_ignores_cloud_placeholders(tmp_path, monkeypatch):
    target = tmp_path / "placeholder"
    target.write_text("cloud-data", encoding="utf-8")
    monkeypatch.setattr(fslinks, "_REPARSE_POINT_ATTRIBUTE", 0x400)
    monkeypatch.setattr(fslinks, "_JUNCTION_TAG", 0xA0000003)
    monkeypatch.setattr(fslinks, "_SYMLINK_TAG", 0xA000000C)

    def _stat(tag: int) -> types.SimpleNamespace:
        return types.SimpleNamespace(st_file_attributes=0x400, st_reparse_tag=tag)

    monkeypatch.setattr(fslinks.os, "lstat", lambda _path: _stat(0x9000001A))
    assert vault._is_link_like(target) is False

    monkeypatch.setattr(fslinks.os, "lstat", lambda _path: _stat(0xA0000003))
    assert vault._is_link_like(target) is True

    monkeypatch.setattr(fslinks.os, "lstat", lambda _path: _stat(0xA000000C))
    assert vault._is_link_like(target) is True

    def _denied(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(fslinks.os, "lstat", _denied)
    assert vault._is_link_like(target) is False


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_export_refuses_link_like_export_root(tmp_path, kind):
    paths = _paths(tmp_path)
    _seed(paths)
    external = tmp_path / "external-exports"
    (external / "qwen").mkdir(parents=True)
    (external / "qwen" / "auth_token.txt").write_text("outside-export-secret", encoding="utf-8")
    shutil.rmtree(paths.export_dir)
    _redirect_dir_or_skip(paths.export_dir, external, kind)

    archive = tmp_path / "exports-root-link.vault"
    with pytest.raises(VaultError, match="symlink or junction"):
        vault.export_archive(paths, "qwen", archive, PASSPHRASE)

    assert not archive.exists()
    assert (external / "qwen" / "auth_token.txt").is_file()


@pytest.mark.parametrize(
    "name",
    (
        "auth_token.txt",
        "token.txt",
        "cookies.json",
        "baxia.json",
        "auth_token.txt.bak-20260101-000000",
        "cookies.json.bak-old",
    ),
)
def test_export_refuses_qwen_credential_output_names(tmp_path, name):
    paths = _paths(tmp_path)
    _seed(paths)
    target = tmp_path / "elsewhere" / name

    with pytest.raises(VaultError, match="refusing to overwrite a credential file"):
        vault.export_archive(paths, "qwen", target, PASSPHRASE)

    assert not target.exists()


def test_export_refuses_output_inside_provider_checkouts(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    for repo in (paths.deepseek_repo, paths.qwen_repo, paths.glm_repo):
        target = repo / "auth.vault"
        with pytest.raises(VaultError, match="provider checkout"):
            vault.export_archive(paths, "qwen", target, PASSPHRASE)
        assert not target.exists()


def test_export_refuses_trailing_dot_credential_name(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    target = tmp_path / "backups" / "tokens.json."
    if os.name != "nt":
        assert target.name.rstrip(" .") == "tokens.json"

    with pytest.raises(VaultError, match="refusing to overwrite a credential file"):
        vault.export_archive(paths, "qwen", target, PASSPHRASE)

    assert not target.exists()


def test_custom_browser_and_store_paths_round_trip(tmp_path):
    paths = _custom_paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path)

    shutil.rmtree(paths.browser_dir)
    paths.store.unlink()
    result = vault.import_archive(paths, archive, PASSPHRASE)

    assert result.providers == ("deepseek", "qwen", "glm")
    assert TokenStore(paths.store).provider("qwen")["token"] == SECRETS["qwen"]
    profile = paths.browser_profile("qwen")
    assert profile.resolve().is_relative_to(paths.browser_dir.resolve())
    assert (profile / "Default" / "Cookies").read_text(encoding="utf-8") == "cookie-qwen"
    assert (paths.export_dir_for("qwen") / "auth_token.txt").is_file()


def test_large_profile_round_trip_above_old_manifest_limit(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    source = paths.browser_profile("qwen") / "Default" / "Cookies"
    real_iter = vault._iter_profile_files

    def _iter(root, prefix):
        if prefix == "browser/qwen":
            for index in range(12_000):
                yield f"{prefix}/Default/file-{index:05d}", source
            return
        yield from real_iter(root, prefix)

    monkeypatch.setattr(vault, "_iter_profile_files", _iter)
    out = tmp_path / "large.vault"
    result = vault.export_archive(paths, "qwen", out, PASSPHRASE)
    assert result.entries > 12_000

    shutil.rmtree(paths.browser_profile("qwen"))
    restored = vault.import_archive(paths, out, PASSPHRASE, providers=("qwen",))
    assert restored.profiles
    assert (paths.browser_profile("qwen") / "Default" / "file-11999").is_file()


def test_export_fails_cleanly_when_entry_limit_exceeded(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setattr(vault, "MAX_ENTRIES", 2)
    out = tmp_path / "too-many.vault"

    with pytest.raises(VaultError, match="too many entries"):
        vault.export_archive(paths, "qwen", out, PASSPHRASE)

    assert not out.exists()
    assert not list(paths.store.parent.glob(f"{vault.EXPORT_STAGING_PREFIX}*"))


def test_per_provider_export_and_import_filter(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))

    shutil.rmtree(paths.secrets_dir)
    with pytest.raises(VaultError, match="not present in the archive"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("deepseek",))

    result = vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",))
    assert result.providers == ("qwen",)
    store = TokenStore(paths.store)
    assert store.provider("qwen") is not None
    assert store.provider("deepseek") is None
    assert paths.browser_profile("qwen").is_dir()
    assert not paths.browser_profile("deepseek").exists()


def test_wrong_passphrase_changes_nothing(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path)
    store_before = paths.store.read_bytes()
    profile_before = (paths.browser_profile("qwen") / "Default" / "Cookies").read_bytes()

    with pytest.raises(VaultAuthError, match="wrong passphrase or the archive was modified"):
        vault.import_archive(paths, archive, "wrong passphrase")

    assert paths.store.read_bytes() == store_before
    assert (paths.browser_profile("qwen") / "Default" / "Cookies").read_bytes() == profile_before
    assert not list(paths.browser_dir.glob("qwen.bak-*"))


def test_export_skips_names_the_importer_rejects(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    real_iter = vault._iter_profile_files

    def _iter(root, prefix):
        yield from real_iter(root, prefix)
        if prefix == "browser/qwen":
            yield "browser/qwen/CON", root / "does-not-exist"
            yield "browser/qwen/a:b", root / "does-not-exist"

    monkeypatch.setattr(vault, "_iter_profile_files", _iter)
    result = vault.export_archive(paths, "qwen", tmp_path / "safe.vault", PASSPHRASE)

    assert result.skipped == 2
    assert vault.import_archive(paths, result.archive, PASSPHRASE, providers=("qwen",), force=True)


def test_header_is_bound_as_aad(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path)
    raw = archive.read_bytes()
    header_length = struct.unpack(">I", raw[8:12])[0]
    header = raw[12 : 12 + header_length]
    replacement = header.replace(b'"version":1', b'"version":1.0', 1)
    assert replacement != header
    mutated = (
        raw[:8] + struct.pack(">I", len(replacement)) + replacement + raw[12 + header_length :]
    )
    archive.write_bytes(mutated)

    with pytest.raises(VaultAuthError):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_export_skips_casefold_collisions(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    source = paths.browser_profile("qwen") / "Default" / "Cookies"
    real_iter = vault._iter_profile_files

    def _iter(root, prefix):
        yield from real_iter(root, prefix)
        if prefix == "browser/qwen":
            yield "browser/qwen/Default/COOKIES", source

    monkeypatch.setattr(vault, "_iter_profile_files", _iter)
    result = vault.export_archive(paths, "qwen", tmp_path / "case.vault", PASSPHRASE)
    assert result.skipped == 1


def test_tampered_archive_fails_cleanly(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path)
    raw = bytearray(archive.read_bytes())
    raw[len(raw) // 2] ^= 0xFF
    archive.write_bytes(bytes(raw))

    with pytest.raises(VaultAuthError):
        vault.import_archive(paths, archive, PASSPHRASE)

    store = TokenStore(paths.store)
    assert store.provider("qwen") is not None


@pytest.mark.parametrize(
    "entry",
    (
        "browser/deepseek/../../evil.txt",
        "browser/deepseek/C:/evil.txt",
        "browser/deepseek/CON",
    ),
)
def test_unsafe_archive_entry_is_rejected(tmp_path, entry):
    paths = _paths(tmp_path)
    zip_path = tmp_path / "bad.zip"
    manifest = {
        "format": vault.MANIFEST_FORMAT,
        "version": vault.ARCHIVE_VERSION,
        "created_at": "2026-01-01T00:00:00Z",
        "app_version": "0.1.0",
        "providers": ["deepseek"],
        "entries": [{"path": entry, "size": 1, "kind": "browser"}],
    }
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(vault.MANIFEST_NAME, json.dumps(manifest))
        archive.writestr(entry, b"x")
    archive_path = tmp_path / "bad.vault"
    vault._encrypt_zip(zip_path, archive_path, PASSPHRASE)

    with pytest.raises(VaultError, match="unsafe archive entry"):
        vault.import_archive(paths, archive_path, PASSPHRASE)

    assert not (tmp_path / "evil.txt").exists()
    assert not (paths.browser_dir / "deepseek").exists()


def test_case_insensitive_entries_are_rejected(tmp_path):
    paths = _paths(tmp_path)
    manifest = _manifest(
        [
            {"path": "browser/qwen/Cookies", "size": 1, "kind": "browser"},
            {"path": "browser/qwen/cookies", "size": 1, "kind": "browser"},
        ]
    )
    archive = _build_archive(
        tmp_path,
        manifest,
        {"browser/qwen/Cookies": b"a", "browser/qwen/cookies": b"b"},
    )

    with pytest.raises(VaultError, match="case-insensitively"):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_oversize_manifest_is_rejected(tmp_path):
    paths = _paths(tmp_path)
    manifest = _manifest([], providers=["qwen"])
    manifest["padding"] = "x" * (vault.MAX_MANIFEST_BYTES + 1)
    archive = _build_archive(tmp_path, manifest, {})

    with pytest.raises(VaultError, match="manifest is too large"):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_too_many_entries_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MAX_ENTRIES", 2)
    paths = _paths(tmp_path)
    entries = [
        {"path": f"browser/qwen/Default/f{index}", "size": 1, "kind": "browser"}
        for index in range(3)
    ]
    archive = _build_archive(
        tmp_path,
        _manifest(entries),
        {entry["path"]: b"x" for entry in entries},
    )

    with pytest.raises(VaultError, match="too many entries"):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_total_uncompressed_limit_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "MAX_TOTAL_UNCOMPRESSED_BYTES", 2)
    paths = _paths(tmp_path)
    archive = _build_archive(
        tmp_path,
        _manifest([{"path": "browser/qwen/Default/Cookies", "size": 3, "kind": "browser"}]),
        {"browser/qwen/Default/Cookies": b"abc"},
    )

    with pytest.raises(VaultError, match="uncompressed size limit"):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_entry_size_mismatch_is_rejected(tmp_path):
    paths = _paths(tmp_path)
    archive = _build_archive(
        tmp_path,
        _manifest([{"path": "browser/qwen/Default/Cookies", "size": 1, "kind": "browser"}]),
        {"browser/qwen/Default/Cookies": b"too-large"},
    )

    with pytest.raises(VaultError, match="size does not match"):
        vault.import_archive(paths, archive, PASSPHRASE)


def test_unsupported_compression_is_vault_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))

    def _unsupported(*args, **kwargs):
        raise NotImplementedError("compression method not supported")

    monkeypatch.setattr(vault.zipfile.ZipFile, "open", _unsupported)
    with pytest.raises(VaultError, match="invalid"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",))


def test_broken_zip_entry_is_vault_error(tmp_path):
    paths = _paths(tmp_path)
    payload = b"SENTINEL-DATA"
    manifest = _manifest(
        [{"path": "browser/qwen/Default/Cookies", "size": len(payload), "kind": "browser"}]
    )
    zip_path = tmp_path / "broken.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(vault.MANIFEST_NAME, json.dumps(manifest))
        archive.writestr("browser/qwen/Default/Cookies", payload)
    zip_path.write_bytes(zip_path.read_bytes().replace(payload, b"SENTINEL-DATX"))
    archive_path = tmp_path / "broken.vault"
    vault._encrypt_zip(zip_path, archive_path, PASSPHRASE, n=2**10)

    with pytest.raises(VaultError, match="extract"):
        vault.import_archive(paths, archive_path, PASSPHRASE)


def test_non_utf8_token_store_is_vault_error(tmp_path):
    paths = _paths(tmp_path)
    paths.store.parent.mkdir(parents=True)
    paths.store.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(VaultError, match="Cannot read auth store"):
        vault.export_archive(paths, "qwen", tmp_path / "bad.vault", PASSPHRASE)


def test_existing_profile_is_refused_without_force(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    marker = paths.browser_profile("qwen") / "Default" / "Cookies"
    marker.write_text("OLD", encoding="utf-8")
    store_before = paths.store.read_bytes()

    with pytest.raises(VaultError, match="already exists"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",))

    assert marker.read_text(encoding="utf-8") == "OLD"
    assert paths.store.read_bytes() == store_before


def test_force_backs_up_and_replaces_profile(tmp_path):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    target = paths.browser_profile("qwen")
    (target / "Default" / "Cookies").write_text("OLD", encoding="utf-8")

    result = vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",), force=True)

    assert len(result.backups) == 2
    backup = next(item for item in result.backups if item.parent == paths.browser_dir)
    assert backup.name.startswith("qwen.bak-")
    assert (backup / "Default" / "Cookies").read_text(encoding="utf-8") == "OLD"
    assert (target / "Default" / "Cookies").read_text(encoding="utf-8") == "cookie-qwen"


def test_cross_device_profile_move_falls_back_to_shutil_move(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    target = paths.browser_profile("qwen")
    (target / "Default" / "Cookies").write_text("OLD", encoding="utf-8")

    real_replace = vault.os.replace

    def flaky_replace(src, dst):
        parts = Path(src).parts
        if "payload" in parts and "browser" in parts and Path(src).name == "qwen":
            raise OSError(errno.EXDEV, "cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(vault.os, "replace", flaky_replace)
    result = vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",), force=True)

    assert result.profiles == [target]
    assert (target / "Default" / "Cookies").read_text(encoding="utf-8") == "cookie-qwen"


def test_force_restores_backup_when_profile_move_fails(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    target = paths.browser_profile("qwen")
    marker = target / "Default" / "Cookies"
    marker.write_text("OLD", encoding="utf-8")

    real_replace = vault.os.replace

    def flaky_replace(src, dst):
        parts = Path(src).parts
        if "payload" in parts and "browser" in parts and Path(src).name == "qwen":
            raise OSError(errno.EBUSY, "Device or resource busy", str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(vault.os, "replace", flaky_replace)
    with pytest.raises(VaultError, match="cannot replace browser profile"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",), force=True)

    assert marker.read_text(encoding="utf-8") == "OLD"
    assert not list(paths.browser_dir.glob("qwen.bak-*"))


def test_rollback_failure_reports_backup_path(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    target = paths.browser_profile("qwen")
    marker = target / "Default" / "Cookies"
    marker.write_text("OLD", encoding="utf-8")

    real_replace = vault.os.replace

    def flaky_replace(src, dst):
        source = Path(src)
        if "payload" in source.parts and source.name == "qwen":
            raise OSError(errno.EBUSY, "Device or resource busy")
        if source.name.startswith("qwen.bak-"):
            raise OSError(errno.EPERM, "denied")
        return real_replace(src, dst)

    monkeypatch.setattr(vault.os, "replace", flaky_replace)
    with pytest.raises(VaultError, match="cannot replace browser profile"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",), force=True)

    captured = capsys.readouterr()
    assert "could not restore" in captured.err
    assert "qwen.bak-" in captured.err


def test_store_failure_rolls_back_replaced_exports(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    export_target = paths.export_dir_for("qwen")
    (export_target / "auth_token.txt").write_text("OLD", encoding="utf-8")
    store_before = paths.store.read_bytes()

    def _fail(self, data):
        raise OSError(errno.EIO, "disk full")

    monkeypatch.setattr(vault.TokenStore, "save", _fail)
    with pytest.raises(VaultError, match="cannot rewrite"):
        vault.import_archive(paths, archive, PASSPHRASE, providers=("qwen",), force=True)

    assert (export_target / "auth_token.txt").read_text(encoding="utf-8") == "OLD"
    assert paths.store.read_bytes() == store_before
    assert not list(paths.export_dir.glob("qwen.bak-*"))
    assert not list(paths.browser_dir.glob("qwen.bak-*"))


def test_resolve_passphrase_env_and_prompt(monkeypatch):
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    assert vault.resolve_passphrase(confirm=False) == PASSPHRASE

    monkeypatch.setenv(vault.PASSPHRASE_ENV, "short")
    with pytest.raises(VaultError, match="at least 12 characters"):
        vault.resolve_passphrase(confirm=False)

    monkeypatch.setenv(vault.PASSPHRASE_ENV, "")
    answers = iter([PASSPHRASE, PASSPHRASE])
    monkeypatch.setattr(vault, "getpass", lambda prompt="": next(answers))
    assert vault.resolve_passphrase(confirm=True) == PASSPHRASE

    monkeypatch.delenv(vault.PASSPHRASE_ENV)
    answers = iter([PASSPHRASE, PASSPHRASE])
    monkeypatch.setattr(vault, "getpass", lambda prompt="": next(answers))
    assert vault.resolve_passphrase(confirm=True) == PASSPHRASE

    answers = iter([PASSPHRASE, "different passphrase"])
    monkeypatch.setattr(vault, "getpass", lambda prompt="": next(answers))
    with pytest.raises(VaultError, match="do not match"):
        vault.resolve_passphrase(confirm=True)

    def _eof(prompt=""):
        raise EOFError

    monkeypatch.setattr(vault, "getpass", _eof)
    with pytest.raises(VaultError, match="cannot read passphrase"):
        vault.resolve_passphrase(confirm=False)


def test_audit_failure_is_reported_without_raising(tmp_path, monkeypatch, capsys):
    def _denied(*args, **kwargs):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(audit.os, "open", _denied)
    ok = audit.append_audit(
        tmp_path / "secrets" / "audit.log",
        action="clear",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )
    assert ok is False
    assert "WARNING" in capsys.readouterr().err


def test_audit_unwritable_target_is_reported(tmp_path, capsys):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    ok = audit.append_audit(
        blocker / "audit.log",
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )
    assert ok is False
    assert "WARNING" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_existing_arbitrary_parent_modes_are_not_tightened(tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    existing.chmod(0o755)

    vault._ensure_private_dir(existing)
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755

    secure_write(existing / "file", "x")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o755

    created = tmp_path / "new"
    vault._ensure_private_dir(created)
    assert stat.S_IMODE(created.stat().st_mode) == 0o700


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_existing_secrets_root_is_tightened(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    secrets.chmod(0o755)

    vault._ensure_private_dir(secrets)
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700

    secrets.chmod(0o755)
    secure_write(secrets / "tokens.json", "{}")
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700
    assert stat.S_IMODE((secrets / "tokens.json").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_audit_tightens_only_the_secrets_root(tmp_path):
    repository_root = tmp_path / "repo"
    repository_root.mkdir()
    repository_root.chmod(0o755)

    audit.append_audit(
        repository_root / "audit.log",
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )
    assert stat.S_IMODE(repository_root.stat().st_mode) == 0o755

    secrets = repository_root / "secrets"
    secrets.mkdir()
    secrets.chmod(0o755)
    audit.append_audit(
        secrets / "audit.log",
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700
    assert stat.S_IMODE((secrets / "audit.log").stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits only")
def test_chmod_private_tree_does_not_follow_links(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    (root / "inside").write_text("x", encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret"
    outside_file.write_text("y", encoding="utf-8")
    outside_file.chmod(0o644)
    outside_dir.chmod(0o755)
    try:
        (root / "dir-link").symlink_to(outside_dir, target_is_directory=True)
        (root / "file-link").symlink_to(outside_file)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")

    vault._chmod_private_tree(root)

    assert stat.S_IMODE(outside_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "inside").stat().st_mode) == 0o600


def test_audit_refuses_symlinked_log_path(tmp_path, capsys):
    outside = tmp_path / "outside.log"
    outside.write_text("keep\n", encoding="utf-8")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    link = secrets / "audit.log"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")

    ok = audit.append_audit(
        link,
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )

    assert ok is False
    assert "symlink or junction" in capsys.readouterr().err
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_audit_refuses_junction_parent(tmp_path, capsys):
    external = tmp_path / "external"
    external.mkdir()
    secrets = tmp_path / "secrets"
    _junction_dir_or_skip(secrets, external)

    ok = audit.append_audit(
        secrets / "audit.log",
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )

    assert ok is False
    assert "symlink or junction" in capsys.readouterr().err
    assert not (external / "audit.log").exists()


def test_audit_writes_when_only_a_higher_ancestor_is_a_link(tmp_path):
    real = tmp_path / "real"
    (real / "inner").mkdir(parents=True)
    link = tmp_path / "linked"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")

    ok = audit.append_audit(
        link / "inner" / "audit.log",
        action="profile export",
        providers=("qwen",),
        dry_run=False,
        outcome="ok",
    )

    assert ok is True
    assert (real / "inner" / "audit.log").is_file()


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_token_store_refuses_to_write_through_link_like_secrets_dir(tmp_path, kind):
    external = tmp_path / "external"
    external.mkdir()
    secrets = tmp_path / "secrets"
    _redirect_dir_or_skip(secrets, external, kind)
    store = TokenStore(secrets / "tokens.json")

    with pytest.raises(AuthStoreError, match="symlink or junction"):
        store.save({"providers": {"qwen": {"token": "qwen-token-secret"}}})

    assert list(external.iterdir()) == []
    assert not (external / "tokens.json").exists()


def test_token_store_writes_into_a_plain_secrets_dir(tmp_path):
    store = TokenStore(tmp_path / "secrets" / "tokens.json")

    store.save({"providers": {"glm": {"token": "glm-token-secret"}}})

    written = tmp_path / "secrets" / "tokens.json"
    assert written.is_file()
    payload = json.loads(written.read_text(encoding="utf-8"))
    assert payload["providers"]["glm"]["token"] == "glm-token-secret"
    assert TokenStore(written).provider("glm")["token"] == "glm-token-secret"


def test_zip_write_value_error_is_vault_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)

    def _bad(*args, **kwargs):
        raise ValueError("mtime before 1980")

    monkeypatch.setattr(vault.zipfile.ZipFile, "write", _bad)
    out = tmp_path / "bad.vault"
    with pytest.raises(VaultError, match="cannot add archive entry"):
        vault.export_archive(paths, "qwen", out, PASSPHRASE)
    assert not out.exists()


def test_manifest_recursion_error_is_vault_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)

    def _recursion(*args, **kwargs):
        raise RecursionError("nested")

    monkeypatch.setattr(vault.json, "dumps", _recursion)
    with pytest.raises(VaultError, match="serialize"):
        vault.export_archive(paths, "qwen", tmp_path / "deep.vault", PASSPHRASE)


def test_audit_construction_failure_returns_false(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(audit, "relative_display", _boom)
    assert (
        audit.append_audit(
            tmp_path / "secrets" / "audit.log",
            action="profile export",
            providers=("qwen",),
            dry_run=False,
            outcome="ok",
            affected_paths=[tmp_path / "archive"],
        )
        is False
    )

    monkeypatch.setattr(audit, "utc_timestamp", _boom)
    assert (
        audit.append_audit(
            tmp_path / "secrets" / "audit.log",
            action="profile export",
            providers=("qwen",),
            dry_run=False,
            outcome="ok",
        )
        is False
    )


def _cli_args(paths: AuthPaths) -> list[str]:
    return ["--store", str(paths.store)]


def test_cli_reads_passphrase_from_dotenv(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.delenv(vault.PASSPHRASE_ENV, raising=False)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    (tmp_path / ".env").write_text(f"{vault.PASSPHRASE_ENV}={PASSPHRASE}\n", encoding="utf-8")
    archive = tmp_path / "dotenv.vault"

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "export", "--out", str(archive)])
    assert exc.value.code == 0
    assert archive.is_file()


def test_cli_preflight_errors_before_passphrase_prompt(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    monkeypatch.delenv(vault.PASSPHRASE_ENV, raising=False)

    def _prompt(prompt=""):
        raise AssertionError("passphrase must not be requested")

    monkeypatch.setattr(vault, "getpass", _prompt)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "import", "--in", str(tmp_path / "missing.vault")]
        )
    assert exc.value.code == 1
    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "export", "--out", str(tmp_path / "empty.vault")]
        )
    assert exc.value.code == 1
    assert "passphrase must not be requested" not in capsys.readouterr().err


def test_cli_export_prints_overwrite_notice(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    out = tmp_path / "existing.vault"
    out.write_bytes(b"old")

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "export", "--out", str(out)])
    assert exc.value.code == 0
    assert f"Overwriting existing archive: {out}" in capsys.readouterr().out


def test_cli_export_warns_about_skipped_entries(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    real_iter = vault._iter_profile_files

    def _iter(root, prefix):
        yield from real_iter(root, prefix)
        if prefix == "browser/qwen":
            yield "browser/qwen/CON", root / "missing"

    monkeypatch.setattr(vault, "_iter_profile_files", _iter)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "export", "--out", str(tmp_path / "warn.vault")]
        )
    assert exc.value.code == 0
    assert "skipped 1 archive entries the importer would reject" in capsys.readouterr().err


def test_profile_commands_do_not_use_asyncio_run(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))

    def _fail(*args, **kwargs):
        raise AssertionError("asyncio.run must not wrap synchronous profile work")

    monkeypatch.setattr(auth_cli.asyncio, "run", _fail)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "export", "--out", str(tmp_path / "sync.vault")]
        )
    assert exc.value.code == 0


def test_cli_export_limit_failure_is_audited_as_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    monkeypatch.setattr(vault, "MAX_ENTRIES", 1)
    out = tmp_path / "limit.vault"

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "export", "--out", str(out)])
    assert exc.value.code == 1
    assert not out.exists()
    assert _records(paths.audit_log)[-1]["outcome"] == "error"


def test_cli_interrupted_export_audits_and_exits_130(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))

    def _interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(auth_cli, "export_archive", _interrupt)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "export", "--out", str(tmp_path / "cut.vault")]
        )
    assert exc.value.code == 130
    assert _records(paths.audit_log)[-1]["outcome"] == "interrupted"


def test_cli_interrupted_import_audits_and_exits_130(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    archive = _export(paths, tmp_path, ("qwen",))
    store_before = paths.store.read_bytes()
    cookie_before = (paths.browser_profile("qwen") / "Default" / "Cookies").read_bytes()
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))

    def _interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(auth_cli, "import_archive", _interrupt)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "import", "--in", str(archive), "--force"])
    assert exc.value.code == 130
    assert _records(paths.audit_log)[-1]["outcome"] == "interrupted"
    assert paths.store.read_bytes() == store_before
    assert (paths.browser_profile("qwen") / "Default" / "Cookies").read_bytes() == cookie_before


def test_cli_export_import_never_prints_secrets(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    archive = tmp_path / "cli.vault"

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "export", "--out", str(archive)])
    assert exc.value.code == 0

    shutil.rmtree(paths.browser_dir)
    paths.store.unlink()
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "import", "--in", str(archive)])
    assert exc.value.code == 0

    captured = capsys.readouterr()
    output = captured.out + captured.err
    for secret in (*SECRETS.values(), PASSPHRASE):
        assert secret not in output

    records = _records(paths.audit_log)
    assert [record["action"] for record in records] == ["profile export", "profile import"]
    serialized = json.dumps(records)
    for secret in (*SECRETS.values(), PASSPHRASE):
        assert secret not in serialized


def test_cli_wrong_passphrase_exits_three(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed(paths)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    archive = tmp_path / "cli.vault"
    with pytest.raises(SystemExit):
        auth_cli.main([*_cli_args(paths), "profile", "export", "--out", str(archive)])

    shutil.rmtree(paths.browser_dir)
    paths.store.unlink()
    monkeypatch.setenv(vault.PASSPHRASE_ENV, "wrong passphrase")
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*_cli_args(paths), "profile", "import", "--in", str(archive)])
    assert exc.value.code == 3
    assert not paths.store.exists()
    assert _records(paths.audit_log)[-1]["outcome"] == "auth-failed"


def test_cli_giga_export_has_clear_error(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    monkeypatch.setenv(vault.PASSPHRASE_ENV, PASSPHRASE)
    archive = tmp_path / "giga.vault"
    with pytest.raises(SystemExit) as exc:
        auth_cli.main(
            [*_cli_args(paths), "profile", "export", "--provider", "giga", "--out", str(archive)]
        )
    assert exc.value.code == 1
    assert "GigaChat credentials live in .env" in capsys.readouterr().err
