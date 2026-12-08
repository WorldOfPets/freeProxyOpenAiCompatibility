from __future__ import annotations

import errno
import json
import os
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values

from freeproxy.auth import cleanup, vault
from freeproxy.auth import cli as auth_cli
from freeproxy.auth import paths as auth_paths
from freeproxy.auth.cleanup import (
    execute,
    has_changes,
    is_confirmed,
    plan,
    render_outcome,
    render_plan,
)
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import TokenStore

from ._platform import assert_private_mode

SECRETS = {
    "glm": "glm-token-value",
    "qwen": "qwen-token-value",
    "deepseek": "deepseek-token-value",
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
    """Keep the default ``.env``/relative paths inside the test tmp dir."""
    monkeypatch.chdir(tmp_path)


def _seed_store(paths: AuthPaths, providers: tuple[str, ...] = ("glm", "qwen", "deepseek")) -> None:
    store = TokenStore(paths.store)
    for provider in providers:
        store.upsert(provider, {"token": SECRETS[provider]})


def _backups(path: Path) -> list[Path]:
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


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


def _audit_records(paths: AuthPaths) -> list[dict]:
    path = paths.secrets_dir / "audit.log"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _write_env(path: Path, ca_bundle: Path | None = None) -> str:
    body = "\n".join(
        [
            "GIGA_AUTH_KEY=giga-auth-secret",
            "GIGA_CLIENT_ID=giga-client-id",
            "GIGA_CLIENT_SECRET=giga-client-secret",
            "GIGA_SCOPE=GIGACHAT_API_PERS",
            "GIGA_CA_BUNDLE="
            + (str(ca_bundle) if ca_bundle is not None else "secrets/certs/giga-ca-bundle.pem"),
            "OTHER_SETTING=keep-me",
            "FP_KEY=client-key",
        ]
    )
    path.write_text(body + "\n", encoding="utf-8")
    return body + "\n"


def _write_env_with_vault_passphrase(path: Path, passphrase: str = "vault-passphrase-value") -> str:
    body = "\n".join(
        [
            "GIGA_AUTH_KEY=giga-auth-secret",
            "GIGA_CLIENT_ID=giga-client-id",
            "GIGA_CLIENT_SECRET=giga-client-secret",
            "GIGA_SCOPE=GIGACHAT_API_PERS",
            f"FP_AUTH_PASSPHRASE={passphrase}",
            "KEEP_ME=keep-me",
            "FP_KEY=client-key",
        ]
    )
    path.write_text(body + "\n", encoding="utf-8")
    return body + "\n"


def test_clear_one_provider_removes_only_that_entry(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths)
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("cookie-data", encoding="utf-8")
    export = paths.export_dir_for("qwen")
    export.mkdir(parents=True)
    (export / "auth_token.txt").write_text("exported", encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="qwen")
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert not outcome.warnings
    assert outcome.store_entries == ("qwen",)
    assert outcome.changed
    store = TokenStore(paths.store)
    assert store.provider("qwen") is None
    assert store.provider("glm") is not None
    assert store.provider("deepseek") is not None
    assert not profile.exists()
    assert not export.exists()

    backups = _backups(paths.store)
    assert len(backups) == 1
    assert_private_mode(backups[0])
    assert SECRETS["glm"] in backups[0].read_text(encoding="utf-8")


def test_clear_giga_env_keeps_ca_and_unrelated_lines(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    ca_bundle = tmp_path / "certs" / "giga-ca-bundle.pem"
    ca_bundle.parent.mkdir(parents=True)
    ca_bundle.write_text("ca", encoding="utf-8")
    original = _write_env(env_file, ca_bundle)

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    assert cleanup_plan.ca_bundle is None
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.env_keys == (
        "GIGA_AUTH_KEY",
        "GIGA_CLIENT_ID",
        "GIGA_CLIENT_SECRET",
        "GIGA_CA_BUNDLE",
    )
    text = env_file.read_text(encoding="utf-8")
    assert "GIGA_AUTH_KEY=" not in text
    assert "GIGA_CLIENT_ID=" not in text
    assert "GIGA_CLIENT_SECRET=" not in text
    assert "GIGA_CA_BUNDLE=" not in text
    assert "GIGA_SCOPE=GIGACHAT_API_PERS" in text
    assert "OTHER_SETTING=keep-me" in text
    assert "FP_KEY=client-key" in text
    assert text != original
    assert ca_bundle.is_file()
    backups = _backups(env_file)
    assert len(backups) == 1
    assert_private_mode(backups[0])
    assert "giga-auth-secret" not in render_plan(cleanup_plan)
    assert "giga-auth-secret" not in render_outcome(outcome)


def test_clear_yandex_removes_store_entry_and_warns_about_env(tmp_path):
    paths = _paths(tmp_path)
    store = TokenStore(paths.store)
    store.upsert("yandex", {"api_key": "test-yandex-key", "folder_id": "folder-1"})
    env_file = tmp_path / ".env"
    env_file.write_text(
        "YANDEX_API_KEY=env-key\nYANDEX_FOLDER_ID=env-folder\nKEEP_ME=1\n",
        encoding="utf-8",
    )

    cleanup_plan = plan(paths=paths, provider="yandex", env_file=env_file)
    rendered = render_plan(cleanup_plan)
    assert "YANDEX_API_KEY" in rendered
    assert "take precedence" in rendered
    assert "test-yandex-key" not in rendered
    assert "folder-1" not in rendered

    outcome = execute(cleanup_plan)
    assert outcome.store_entries == ("yandex",)
    assert store.provider("yandex") is None
    assert "YANDEX_API_KEY=env-key" in env_file.read_text(encoding="utf-8")
    assert "KEEP_ME=1" in env_file.read_text(encoding="utf-8")


def test_clear_all_removes_vault_passphrase_and_keeps_other_env(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    _write_env_with_vault_passphrase(env_file)
    passphrase = "vault-passphrase-value"

    cleanup_plan = plan(paths=paths, provider="all", env_file=env_file)
    assert "FP_AUTH_PASSPHRASE" in cleanup_plan.env_keys
    rendered_plan = render_plan(cleanup_plan)
    assert "FP_AUTH_PASSPHRASE" in rendered_plan
    assert passphrase not in rendered_plan

    outcome = execute(cleanup_plan)
    text = env_file.read_text(encoding="utf-8")
    assert "FP_AUTH_PASSPHRASE=" not in text
    assert "GIGA_AUTH_KEY=" not in text
    assert "GIGA_CLIENT_ID=" not in text
    assert "GIGA_CLIENT_SECRET=" not in text
    assert "GIGA_SCOPE=GIGACHAT_API_PERS" in text
    assert "KEEP_ME=keep-me" in text
    assert "FP_KEY=client-key" in text
    assert passphrase not in render_outcome(outcome)


def test_clear_single_provider_keeps_vault_passphrase(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    _write_env_with_vault_passphrase(env_file)

    execute(plan(paths=paths, provider="qwen", env_file=env_file))
    assert "FP_AUTH_PASSPHRASE=vault-passphrase-value" in env_file.read_text(encoding="utf-8")

    execute(plan(paths=paths, provider="giga", env_file=env_file))
    text = env_file.read_text(encoding="utf-8")
    assert "FP_AUTH_PASSPHRASE=vault-passphrase-value" in text
    assert "GIGA_AUTH_KEY=" not in text
    assert "KEEP_ME=keep-me" in text


def test_clear_all_dry_run_reports_vault_passphrase_without_changing_env(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    original = _write_env_with_vault_passphrase(env_file)

    cleanup_plan = plan(paths=paths, provider="all", env_file=env_file, dry_run=True)
    assert "FP_AUTH_PASSPHRASE" in render_plan(cleanup_plan)

    outcome = execute(cleanup_plan)
    assert env_file.read_text(encoding="utf-8") == original
    rendered = render_outcome(outcome)
    assert "FP_AUTH_PASSPHRASE" in rendered
    assert "vault-passphrase-value" not in rendered
    assert "Would remove" in rendered


def test_cli_clear_all_audit_hides_vault_passphrase(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    args = _cli_paths(monkeypatch, paths)
    env_file = Path(".env")
    with env_file.open("a", encoding="utf-8") as handle:
        handle.write("FP_AUTH_PASSPHRASE=vault-passphrase-value\nKEEP_ME=keep-me\n")

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "all", "--yes"])
    assert exc.value.code == 0

    text = env_file.read_text(encoding="utf-8")
    assert "FP_AUTH_PASSPHRASE=" not in text
    assert "GIGA_AUTH_KEY=" not in text
    assert "KEEP_ME=keep-me" in text
    assert "FP_KEY=keep" in text

    captured = capsys.readouterr()
    audit_text = (paths.secrets_dir / "audit.log").read_text(encoding="utf-8")
    assert "vault-passphrase-value" not in captured.out
    assert "vault-passphrase-value" not in captured.err
    assert "vault-passphrase-value" not in audit_text


def test_clear_giga_env_removes_bom_prefixed_key(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeffGIGA_AUTH_KEY=fake-giga-secret\n"
        "GIGA_SCOPE=GIGACHAT_API_PERS\n"
        "OTHER_SETTING=keep-me\n",
        encoding="utf-8",
    )

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    assert has_changes(cleanup_plan) is True
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.env_keys == ("GIGA_AUTH_KEY",)
    text = env_file.read_text(encoding="utf-8")
    assert "GIGA_AUTH_KEY" not in text
    assert "GIGA_SCOPE=GIGACHAT_API_PERS" in text
    assert "OTHER_SETTING=keep-me" in text
    values = dotenv_values(env_file)
    assert not any(key.upper() == "GIGA_AUTH_KEY" for key in values)
    assert values["OTHER_SETTING"] == "keep-me"
    backups = _backups(env_file)
    assert len(backups) == 1
    assert_private_mode(backups[0])
    assert "\ufeffGIGA_AUTH_KEY" in backups[0].read_text(encoding="utf-8")


def test_clear_giga_env_removes_lowercase_key(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "giga_auth_key=fake-giga-secret\nGIGA_CLIENT_ID=fake-client-id\nOTHER_SETTING=keep-me\n",
        encoding="utf-8",
    )

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    assert has_changes(cleanup_plan) is True
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.env_keys == ("GIGA_AUTH_KEY", "GIGA_CLIENT_ID")
    text = env_file.read_text(encoding="utf-8")
    assert "giga_auth_key" not in text
    assert "GIGA_CLIENT_ID" not in text
    assert "OTHER_SETTING=keep-me" in text


def test_clear_giga_env_removes_exported_lowercase_key(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "export giga_auth_key=fake-giga-secret\n"
        "export GIGA_CLIENT_SECRET=fake-client-secret\n"
        "OTHER_SETTING=keep-me\n",
        encoding="utf-8",
    )

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.env_keys == ("GIGA_AUTH_KEY", "GIGA_CLIENT_SECRET")
    text = env_file.read_text(encoding="utf-8")
    assert "giga_auth_key" not in text
    assert "GIGA_CLIENT_SECRET" not in text
    assert "OTHER_SETTING=keep-me" in text


def test_clear_giga_env_matches_mixed_case_and_preserves_unrelated_lines(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "Giga_Auth_Key=fake-giga-secret\n"
        "giga_client_id=fake-client-id\n"
        "giga_scope=GIGACHAT_API_PERS\n"
        "Other_Setting=keep-me\n",
        encoding="utf-8",
    )

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.env_keys == ("GIGA_AUTH_KEY", "GIGA_CLIENT_ID")
    text = env_file.read_text(encoding="utf-8")
    assert "Giga_Auth_Key" not in text
    assert "giga_client_id" not in text
    assert "giga_scope=GIGACHAT_API_PERS" in text
    assert "Other_Setting=keep-me" in text


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("\ufeffgiga_ca_bundle=secrets/cert.pem # local CA\n", "secrets/cert.pem"),
        ('GIGA_CA_BUNDLE="secrets/cert.pem" # local CA\n', "secrets/cert.pem"),
        ("giga_ca_bundle='secrets/cert.pem'\n", "secrets/cert.pem"),
    ],
)
def test_read_env_file_resolves_giga_ca_bundle_like_dotenv(tmp_path, line, expected):
    env_file = tmp_path / ".env"
    env_file.write_text(line, encoding="utf-8")

    values = cleanup._read_env_file(env_file)
    assert values["GIGA_CA_BUNDLE"] == expected

    cleanup_plan = plan(paths=_paths(tmp_path), provider="giga", env_file=env_file, include_ca=True)
    assert cleanup_plan.ca_bundle == tmp_path / expected


def test_clear_giga_include_ca_deletes_only_bundle(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    ca_dir = tmp_path / "certs"
    ca_dir.mkdir()
    bundle = ca_dir / "giga-ca-bundle.pem"
    bundle.write_text("bundle", encoding="utf-8")
    root = ca_dir / "russian_trusted_root_ca.pem"
    root.write_text("root", encoding="utf-8")
    _write_env(env_file, bundle)

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file, include_ca=True)
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert outcome.ca_removed == bundle
    assert not bundle.exists()
    assert root.is_file()
    assert ca_dir.is_dir()
    assert "giga-auth-secret" not in render_outcome(outcome)


def test_clear_all_removes_browser_providers_and_giga_env(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths)
    for provider in ("glm", "qwen", "deepseek"):
        profile = paths.browser_profile(provider)
        profile.mkdir(parents=True)
        (profile / "marker").write_text(provider, encoding="utf-8")
        export = paths.export_dir_for(provider)
        export.mkdir(parents=True)
        (export / "marker").write_text(provider, encoding="utf-8")
    upstream_env = paths.upstream_env_path
    upstream_env.parent.mkdir(parents=True, exist_ok=True)
    upstream_env.write_text("ZAI_TOKEN=glm-token-value\n", encoding="utf-8")
    unrelated = paths.export_dir / "keep.txt"
    unrelated.write_text("keep", encoding="utf-8")

    env_file = tmp_path / ".env"
    bundle = tmp_path / "giga.pem"
    bundle.write_text("ca", encoding="utf-8")
    _write_env(env_file, bundle)
    keep_file = tmp_path / "notes.txt"
    keep_file.write_text("notes", encoding="utf-8")

    cleanup_plan = plan(
        paths=paths, provider="all", env_file=env_file, include_ca=True, dry_run=False
    )
    assert cleanup_plan.confirmation_phrase == "clear all"
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    store = TokenStore(paths.store)
    for provider in ("glm", "qwen", "deepseek"):
        assert store.provider(provider) is None
        assert not paths.browser_profile(provider).exists()
        assert not paths.export_dir_for(provider).exists()
    assert not upstream_env.exists()
    assert unrelated.is_file()
    assert keep_file.is_file()
    text = env_file.read_text(encoding="utf-8")
    assert "GIGA_AUTH_KEY=" not in text
    assert "OTHER_SETTING=keep-me" in text
    assert not bundle.exists()


def test_dry_run_changes_nothing(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths)
    profile = paths.browser_profile("glm")
    profile.mkdir(parents=True)
    (profile / "marker").write_text("profile", encoding="utf-8")
    export = paths.export_dir_for("glm")
    export.mkdir(parents=True)
    (export / "marker").write_text("export", encoding="utf-8")
    env_file = tmp_path / ".env"
    _write_env(env_file)
    store_bytes = paths.store.read_bytes()
    env_bytes = env_file.read_bytes()

    cleanup_plan = plan(paths=paths, provider="all", env_file=env_file, dry_run=True)
    assert has_changes(cleanup_plan)
    outcome = execute(cleanup_plan)

    assert outcome.dry_run
    assert not outcome.changed
    assert outcome.would_remove
    assert not outcome.backups
    assert paths.store.read_bytes() == store_bytes
    assert env_file.read_bytes() == env_bytes
    assert profile.is_dir()
    assert export.is_dir()
    assert TokenStore(paths.store).provider("glm") is not None
    assert "Would remove" in render_outcome(outcome)


def test_confirmation_phrases():
    one = plan(paths=_paths(Path("/tmp/does-not-exist")), provider="giga")
    every = plan(paths=_paths(Path("/tmp/does-not-exist")), provider="all")
    assert one.confirmation_phrase == "yes"
    assert is_confirmed("YES\n", one)
    assert not is_confirmed("", one)
    assert every.confirmation_phrase == "clear all"
    assert is_confirmed("clear all", every)
    assert not is_confirmed("yes", every)


def _cli_paths(monkeypatch, paths: AuthPaths) -> list[str]:
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(paths.store))
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))
    Path(".env").write_text(
        "GIGA_AUTH_KEY=test-giga-secret\nGIGA_SCOPE=GIGACHAT_API_PERS\nFP_KEY=keep\n",
        encoding="utf-8",
    )
    return ["--store", str(paths.store)]


def test_cli_aborts_on_eof_without_changes(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)

    def _eof() -> str:
        raise EOFError

    monkeypatch.setattr(auth_cli, "_read_line", _eof)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen"])
    assert exc.value.code == 0
    assert TokenStore(paths.store).provider("qwen") is not None


def test_cli_typed_yes_proceeds(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)
    monkeypatch.setattr(auth_cli, "_read_line", lambda: "yes")
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen"])
    assert exc.value.code == 0
    assert TokenStore(paths.store).provider("qwen") is None


def test_cli_all_requires_stronger_phrase(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)

    monkeypatch.setattr(auth_cli, "_read_line", lambda: "yes")
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "all"])
    assert exc.value.code == 0
    assert TokenStore(paths.store).provider("qwen") is not None

    monkeypatch.setattr(auth_cli, "_read_line", lambda: "clear all")
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "all"])
    assert exc.value.code == 0
    assert TokenStore(paths.store).provider("qwen") is None
    env_text = Path(".env").read_text(encoding="utf-8")
    assert "GIGA_AUTH_KEY=" not in env_text
    assert "FP_KEY=keep" in env_text


def test_cli_missing_files_exit_zero(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    args = _cli_paths(monkeypatch, paths)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "deepseek", "--yes"])
    assert exc.value.code == 0


def test_cli_unknown_provider_is_usage_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    args = _cli_paths(monkeypatch, paths)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "bogus", "--dry-run"])
    assert exc.value.code == 2


def test_locked_profile_warns_and_continues(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("glm",))
    profile = paths.browser_profile("glm")
    profile.mkdir(parents=True)
    (profile / "marker").write_text("locked", encoding="utf-8")

    def _locked(path, *args, **kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy", str(path))

    monkeypatch.setattr(cleanup.shutil, "rmtree", _locked)
    outcome = execute(plan(paths=paths, provider="glm"))

    assert outcome.errors == []
    assert outcome.warnings
    assert str(profile) in outcome.warnings[0]
    assert profile.is_dir()
    assert TokenStore(paths.store).provider("glm") is None


def test_output_never_contains_token_values(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    cleanup_plan = plan(paths=paths, provider="qwen")
    before = render_plan(cleanup_plan)
    outcome = execute(cleanup_plan)
    after = render_outcome(outcome)
    for value in SECRETS.values():
        assert value not in before
        assert value not in after


def test_absent_env_keys_are_not_reported_as_missing_file(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER_SETTING=keep-me\n", encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file, dry_run=True)
    outcome = execute(cleanup_plan)

    assert has_changes(cleanup_plan) is False
    assert env_file not in outcome.missing
    assert outcome.missing == []
    assert "remove none" in render_plan(cleanup_plan)
    assert "Not found (skipped)" not in render_outcome(outcome)


def test_absent_store_entries_are_not_reported_as_missing_file(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))

    cleanup_plan = plan(paths=paths, provider="glm", dry_run=True)
    outcome = execute(cleanup_plan)

    assert paths.store.is_file()
    assert paths.store not in outcome.missing


def test_cli_clear_writes_audit_log_without_token_values(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    (profile / "Cookies").write_text("cookie-data", encoding="utf-8")
    args = _cli_paths(monkeypatch, paths)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 0

    records = _audit_records(paths)
    assert len(records) == 1
    record = records[0]
    assert record["action"] == "clear"
    assert record["providers"] == ["qwen"]
    assert record["dry_run"] is False
    assert record["outcome"] == "ok"
    assert any("tokens.json" in item for item in record["paths"])
    assert any("browser" in item for item in record["paths"])
    serialized = json.dumps(record)
    for value in SECRETS.values():
        assert value not in serialized


def test_cli_clear_dry_run_is_audited_and_changes_nothing(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--dry-run"])
    assert exc.value.code == 0

    assert TokenStore(paths.store).provider("qwen") is not None
    record = _audit_records(paths)[-1]
    assert record["action"] == "clear"
    assert record["dry_run"] is True
    assert record["outcome"] == "dry-run"
    assert record["paths"]
    for value in SECRETS.values():
        assert value not in json.dumps(record)


def test_cli_clear_cancel_is_audited(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)
    monkeypatch.setattr(auth_cli, "_read_line", lambda: "no")

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen"])
    assert exc.value.code == 0

    assert TokenStore(paths.store).provider("qwen") is not None
    record = _audit_records(paths)[-1]
    assert record["action"] == "clear"
    assert record["dry_run"] is False
    assert record["outcome"] == "cancelled"
    for value in SECRETS.values():
        assert value not in json.dumps(record)


def test_cli_clear_survives_audit_write_failure(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)
    monkeypatch.setattr(auth_cli, "append_audit", lambda *args, **kwargs: False)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 0
    assert TokenStore(paths.store).provider("qwen") is None
    assert not (paths.secrets_dir / "audit.log").exists()


def test_clear_all_keeps_store_backup_on_error(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    env_file = tmp_path / ".env"
    env_file.write_text("GIGA_AUTH_KEY=secret\n", encoding="utf-8")
    cleanup_plan = plan(paths=paths, provider="all", env_file=env_file)

    def _fail(cleanup_plan, outcome):
        outcome.errors.append("simulated env failure")

    monkeypatch.setattr(cleanup, "_execute_env", _fail)
    outcome = execute(cleanup_plan)

    assert outcome.errors
    assert outcome.backups
    assert all(backup.exists() for backup in outcome.backups)


def test_clear_all_keeps_backups_when_profile_is_busy(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    (profile / "marker").write_text("locked", encoding="utf-8")

    def _locked(path, *args, **kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy", str(path))

    monkeypatch.setattr(cleanup.shutil, "rmtree", _locked)
    outcome = execute(plan(paths=paths, provider="all"))

    assert outcome.errors == []
    assert outcome.warnings
    assert outcome.backups
    assert all(backup.exists() for backup in outcome.backups)


@pytest.mark.parametrize("kind", ("symlink", "junction"))
def test_clear_refuses_external_profile_through_link_like_root(tmp_path, kind):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    external = tmp_path / "external-browser"
    profile = external / "qwen"
    profile.mkdir(parents=True)
    (profile / "marker").write_text("outside", encoding="utf-8")
    _redirect_dir_or_skip(paths.browser_dir, external, kind)

    cleanup_plan = plan(paths=paths, provider="qwen")
    outcome = execute(cleanup_plan)

    assert any("symlink or junction" in error for error in outcome.errors)
    assert profile.is_dir()
    assert (profile / "marker").read_text(encoding="utf-8") == "outside"


def test_clear_skips_symlinked_upstream_env(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("glm",))
    outside = tmp_path / "outside.env"
    outside.write_text("ZAI_TOKEN=keep\n", encoding="utf-8")
    env_path = paths.upstream_env_path
    env_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        env_path.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")

    outcome = execute(plan(paths=paths, provider="glm"))

    assert any("symlink or junction" in error for error in outcome.errors)
    assert outside.read_text(encoding="utf-8") == "ZAI_TOKEN=keep\n"
    assert env_path.is_symlink()


def test_clear_junction_on_secrets_refuses_and_keeps_external_tree(tmp_path, monkeypatch):
    external = tmp_path / "external-secrets"
    profile = external / "browser" / "qwen"
    profile.mkdir(parents=True)
    (profile / "marker").write_text("outside", encoding="utf-8")
    (external / "tokens.json").write_text(
        json.dumps({"version": 1, "providers": {"qwen": {"token": "qwen-token-value"}}}),
        encoding="utf-8",
    )
    secrets = tmp_path / "secrets"
    _junction_dir_or_skip(secrets, external)
    paths = AuthPaths(store=secrets / "tokens.json", browser_dir=secrets / "browser")
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", str(paths.browser_dir))

    with pytest.raises(SystemExit) as exc:
        auth_cli.main(["--store", str(paths.store), "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 1
    assert profile.is_dir()
    assert (profile / "marker").read_text(encoding="utf-8") == "outside"
    assert list((external / "tokens.json").parent.glob("tokens.json.bak-*"))


def test_cli_clear_link_like_root_exits_one_and_keeps_backups(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    external = tmp_path / "external-browser"
    profile = external / "qwen"
    profile.mkdir(parents=True)
    (profile / "marker").write_text("outside", encoding="utf-8")
    _junction_dir_or_skip(paths.browser_dir, external)
    args = _cli_paths(monkeypatch, paths)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 1
    assert profile.is_dir()
    assert (profile / "marker").read_text(encoding="utf-8") == "outside"
    assert _backups(paths.store)


def test_cli_clear_errors_are_audited(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    paths.store.parent.mkdir(parents=True)
    paths.store.write_text("{not-json", encoding="utf-8")
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    args = _cli_paths(monkeypatch, paths)

    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 1
    assert _audit_records(paths)[-1]["outcome"] == "errors"


def test_clear_all_removes_backups_and_vaults(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    profile_backup = paths.browser_dir / "qwen.bak-20260101-000000"
    profile_backup.mkdir(parents=True)
    (profile_backup / "marker").write_text("old-profile", encoding="utf-8")
    export_backup = paths.export_dir / "qwen.bak-20260101-000000"
    export_backup.mkdir(parents=True)
    (export_backup / "marker").write_text("old-export", encoding="utf-8")
    vault = paths.secrets_dir / "auth.vault"
    vault.write_bytes(b"encrypted")
    outside = tmp_path / "outside.vault"
    outside.write_bytes(b"keep")

    cleanup_plan = plan(paths=paths, provider="all")
    assert profile_backup in cleanup_plan.profile_backups
    assert export_backup in cleanup_plan.export_backups
    assert vault in cleanup_plan.vaults
    rendered = render_plan(cleanup_plan)
    assert str(profile_backup) in rendered
    assert str(export_backup) in rendered
    assert str(vault) in rendered

    execute(cleanup_plan)
    assert not profile_backup.exists()
    assert not export_backup.exists()
    assert not vault.exists()
    assert outside.is_file()


def test_clear_dry_run_lists_backups_and_vaults_without_deleting(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    profile_backup = paths.browser_dir / "qwen.bak-20260101-000000"
    profile_backup.mkdir(parents=True)
    export_backup = paths.export_dir / "qwen.bak-20260101-000000"
    export_backup.mkdir(parents=True)
    vault = paths.secrets_dir / "auth.vault"
    vault.write_bytes(b"encrypted")

    cleanup_plan = plan(paths=paths, provider="all", dry_run=True)
    outcome = execute(cleanup_plan)

    assert profile_backup.is_dir()
    assert export_backup.is_dir()
    assert vault.is_file()
    rendered = render_outcome(outcome)
    assert str(profile_backup) in rendered
    assert str(export_backup) in rendered
    assert str(vault) in rendered
    assert "Would remove" in rendered


def test_clear_scans_default_browser_backups_but_not_outside_secrets(tmp_path):
    paths = AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=tmp_path / "custom-browser",
    )
    _seed_store(paths, ("qwen",))
    default_backup = paths.secrets_dir / "browser" / "qwen.bak-20260101-000000"
    default_backup.mkdir(parents=True)
    outside_backup = paths.browser_dir / "qwen.bak-20260101-000000"
    outside_backup.mkdir(parents=True)

    cleanup_plan = plan(paths=paths, provider="qwen")
    assert default_backup in cleanup_plan.profile_backups
    assert outside_backup not in cleanup_plan.profile_backups
    execute(cleanup_plan)
    assert not default_backup.exists()
    assert outside_backup.exists()


def test_clear_all_removes_store_env_backups_and_staging(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    store_backup = paths.store.with_name(paths.store.name + ".bak-20260101-000000")
    store_backup.write_text("old-store", encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("GIGA_AUTH_KEY=secret\nOTHER=keep\n", encoding="utf-8")
    env_backup = tmp_path / ".env.bak-20260101-000000"
    env_backup.write_text("old-env", encoding="utf-8")
    staging = paths.secrets_dir / f"{vault.EXPORT_STAGING_PREFIX}old"
    staging.mkdir(parents=True)
    (staging / "plaintext").write_text("x", encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="all", env_file=env_file)
    assert store_backup in cleanup_plan.store_backups
    assert env_backup in cleanup_plan.env_backups
    assert staging in cleanup_plan.staging_dirs
    rendered = render_plan(cleanup_plan)
    assert str(store_backup) in rendered
    assert str(env_backup) in rendered
    assert str(staging) in rendered

    outcome = execute(cleanup_plan)
    assert outcome.errors == []
    assert not store_backup.exists()
    assert not env_backup.exists()
    assert not staging.exists()
    assert not list(paths.store.parent.glob(f"{paths.store.name}.bak-*"))
    assert not list(tmp_path.glob(".env.bak-*"))


def test_clear_one_provider_keeps_store_backup_and_vault(tmp_path):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    store_backup = paths.store.with_name(paths.store.name + ".bak-20260101-000000")
    store_backup.write_text("old-store", encoding="utf-8")
    vault = paths.secrets_dir / "auth.vault"
    vault.write_bytes(b"encrypted")

    execute(plan(paths=paths, provider="qwen"))

    assert store_backup.exists()
    assert vault.exists()


@pytest.mark.parametrize("blank", ["", "   "])
def test_clear_blank_browser_dir_env_keeps_cwd_decoy(tmp_path, monkeypatch, blank):
    decoy = tmp_path / "deepseek"
    decoy.mkdir()
    (decoy / "marker").write_text("keep", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "secrets" / "tokens.json"))
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", blank)

    paths = AuthPaths.from_env()
    assert paths.browser_dir == Path("secrets/browser")
    _seed_store(paths, ("deepseek",))

    cleanup_plan = plan(paths=paths, provider="deepseek")
    assert cleanup_plan.browser_root.resolve() != Path.cwd().resolve()
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert decoy.is_dir()
    assert (decoy / "marker").read_text(encoding="utf-8") == "keep"
    assert decoy not in outcome.removed
    assert decoy not in outcome.would_remove


def test_clear_blank_browser_dir_object_keeps_cwd_decoy(tmp_path):
    decoy = tmp_path / "deepseek"
    decoy.mkdir()
    (decoy / "marker").write_text("keep", encoding="utf-8")
    paths = AuthPaths(
        store=tmp_path / "secrets" / "tokens.json",
        browser_dir=Path(""),
    )
    _seed_store(paths, ("deepseek",))

    cleanup_plan = plan(paths=paths, provider="deepseek")
    assert cleanup_plan.browser_root.resolve() != Path.cwd().resolve()
    assert any("working directory" in note for note in cleanup_plan.notes)
    outcome = execute(cleanup_plan)

    assert outcome.errors == []
    assert decoy.is_dir()
    assert (decoy / "marker").read_text(encoding="utf-8") == "keep"
    assert decoy not in outcome.removed


def test_clear_parent_browser_root_cannot_target_cwd(tmp_path, monkeypatch):
    project = tmp_path / "deepseek"
    project.mkdir()
    marker = project / "marker"
    marker.write_text("keep", encoding="utf-8")
    monkeypatch.chdir(project)

    paths = AuthPaths(
        store=tmp_path / "store" / "tokens.json",
        browser_dir=Path(".."),
    )
    _seed_store(paths, ("deepseek",))

    cleanup_plan = plan(paths=paths, provider="deepseek")
    assert cleanup_plan.browser_root.resolve() != project.resolve()
    outcome = execute(cleanup_plan)

    assert project.is_dir()
    assert marker.read_text(encoding="utf-8") == "keep"
    assert project not in outcome.removed


def test_removal_refusal_rejects_target_cwd_and_ancestors(tmp_path, monkeypatch):
    project = tmp_path / "deepseek"
    project.mkdir()
    monkeypatch.chdir(project)

    for target in (Path("../deepseek"), Path("..")):
        refusal = cleanup._removal_refusal(target, (Path(".."),))
        assert refusal is not None
        assert refusal[1] is True
        assert "working directory" in refusal[0] or "symlink" in refusal[0]


@pytest.mark.skipif(os.name == "nt", reason="symlinks are exercised on POSIX")
def test_removal_refusal_keeps_symlink_root_security_signal(tmp_path, monkeypatch):
    project = tmp_path / "deepseek"
    project.mkdir()
    monkeypatch.chdir(project)
    link = tmp_path / "browser-link"
    link.symlink_to(project, target_is_directory=True)

    refusal = cleanup._removal_refusal(link / "qwen", (link,))
    assert refusal is not None
    assert refusal[1] is True
    assert "symlink" in refusal[0]


def test_clear_custom_non_cwd_browser_dir_still_works(tmp_path):
    custom = tmp_path / "custom-browser"
    paths = AuthPaths(store=tmp_path / "secrets" / "tokens.json", browser_dir=custom)
    _seed_store(paths, ("qwen",))
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    (profile / "marker").write_text("profile", encoding="utf-8")

    outcome = execute(plan(paths=paths, provider="qwen"))

    assert outcome.errors == []
    assert not outcome.warnings
    assert not profile.exists()
    assert profile in outcome.removed


def test_clear_absolute_default_store_deduplicates_backups(tmp_path):
    paths = AuthPaths(
        store=(tmp_path / "secrets" / "tokens.json").resolve(),
        browser_dir=(tmp_path / "secrets" / "browser").resolve(),
    )
    _seed_store(paths, ("qwen",))
    backup = paths.browser_dir / "qwen.bak-20260101-000000"
    backup.mkdir(parents=True)

    cleanup_plan = plan(paths=paths, provider="all")
    matching = [item for item in cleanup_plan.profile_backups if item.resolve() == backup.resolve()]
    assert len(matching) == 1
    assert render_plan(cleanup_plan).count(str(backup)) == 1


def test_clear_custom_store_scans_literal_secrets_roots(tmp_path):
    paths = AuthPaths(
        store=tmp_path / "other" / "tokens.json",
        browser_dir=tmp_path / "other" / "browser",
    )
    _seed_store(paths, ("qwen",))
    legacy_backup = tmp_path / "secrets" / "browser" / "qwen.bak-20260101-000000"
    legacy_backup.mkdir(parents=True)
    legacy_vault = tmp_path / "secrets" / "auth.vault"
    legacy_vault.write_bytes(b"encrypted")
    legacy_staging = tmp_path / "secrets" / f"{vault.EXPORT_STAGING_PREFIX}old"
    legacy_staging.mkdir(parents=True)

    cleanup_plan = plan(paths=paths, provider="all")
    assert legacy_backup.resolve() in {item.resolve() for item in cleanup_plan.profile_backups}
    assert legacy_vault.resolve() in {item.resolve() for item in cleanup_plan.vaults}
    assert legacy_staging.resolve() in {item.resolve() for item in cleanup_plan.staging_dirs}

    execute(cleanup_plan)
    assert not legacy_backup.exists()
    assert not legacy_vault.exists()
    assert not legacy_staging.exists()


def test_cli_clear_with_locked_profile_is_audited_as_partial(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    profile = paths.browser_profile("qwen")
    profile.mkdir(parents=True)
    args = _cli_paths(monkeypatch, paths)

    def _locked(path, *args, **kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy", str(path))

    monkeypatch.setattr(cleanup.shutil, "rmtree", _locked)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 0
    assert _audit_records(paths)[-1]["outcome"] == "partial"


def test_cli_clear_interrupted_is_audited(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)

    def _interrupt(cleanup_plan):
        raise KeyboardInterrupt

    monkeypatch.setattr(auth_cli, "execute", _interrupt)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen", "--yes"])
    assert exc.value.code == 130
    assert _audit_records(paths)[-1]["outcome"] == "interrupted"


def test_cli_clear_confirmation_interrupt_is_audited(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    _seed_store(paths, ("qwen",))
    args = _cli_paths(monkeypatch, paths)

    def _interrupt():
        raise KeyboardInterrupt

    monkeypatch.setattr(auth_cli, "_read_line", _interrupt)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "qwen"])
    assert exc.value.code == 130
    assert _audit_records(paths)[-1]["outcome"] == "interrupted"
    assert TokenStore(paths.store).provider("qwen") is not None


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EACCES, "Permission denied"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=["oserror", "unicode"],
)
def test_clear_giga_env_read_error_fails_closed(tmp_path, monkeypatch, error):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    original_bytes = b"GIGA_AUTH_KEY=fake-giga-secret\nOTHER_SETTING=keep-me\n"
    env_file.write_bytes(original_bytes)
    original_read_text = Path.read_text

    def _broken_read_text(self, *args, **kwargs):
        if self == env_file:
            raise error
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _broken_read_text)

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    assert cleanup_plan.env_read_error is not None
    assert str(env_file) in cleanup_plan.env_read_error
    assert has_changes(cleanup_plan) is True
    assert "ERROR" in render_plan(cleanup_plan)
    outcome = execute(cleanup_plan)
    assert outcome.errors
    assert str(env_file) in outcome.errors[0]
    assert outcome.removed == []
    assert outcome.backups == []
    assert _backups(env_file) == []
    assert env_file.read_bytes() == original_bytes


def test_cli_clear_giga_env_unreadable_exits_1(tmp_path, monkeypatch, capsys):
    paths = _paths(tmp_path)
    args = _cli_paths(monkeypatch, paths)
    env_file = Path(".env").resolve()
    original_bytes = env_file.read_bytes()
    original_read_text = Path.read_text

    def _broken_read_text(self, *args, **kwargs):
        if self == env_file:
            raise OSError(errno.EACCES, "Permission denied")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _broken_read_text)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "giga", "--yes"])

    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Nothing to remove" not in captured.out
    assert str(env_file) in captured.out
    assert "ERROR" in captured.out
    assert _backups(env_file) == []
    assert env_file.read_bytes() == original_bytes


def test_clear_giga_env_rejects_multiline_quoted_value(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    body = 'GIGA_CLIENT_SECRET="part1\npart2"\nOTHER_SETTING=keep-me\n'
    env_file.write_text(body, encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file)
    assert has_changes(cleanup_plan) is True
    outcome = execute(cleanup_plan)

    assert outcome.errors
    assert any("multiline .env values are not supported" in error for error in outcome.errors)
    assert outcome.removed == []
    assert outcome.backups == []
    assert _backups(env_file) == []
    assert env_file.read_text(encoding="utf-8") == body


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EACCES, "Permission denied"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
    ],
    ids=["oserror", "unicode"],
)
def test_cli_dotenv_read_error_exits_1_cleanly(tmp_path, monkeypatch, capsys, error):
    paths = _paths(tmp_path)
    args = _cli_paths(monkeypatch, paths)
    env_file = Path(".env").resolve()
    original_bytes = env_file.read_bytes()
    secret = "test-giga-secret"

    def _broken_dotenv_values(*args, **kwargs):
        raise error

    monkeypatch.setattr(auth_paths, "dotenv_values", _broken_dotenv_values)
    with pytest.raises(SystemExit) as exc:
        auth_cli.main([*args, "clear", "--provider", "giga", "--yes"])

    assert exc.value.code == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Traceback" not in output
    assert "ERROR" in captured.err
    assert ".env" in captured.err
    assert secret not in output
    assert _backups(env_file) == []
    assert env_file.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "name", ["tokens.json", "tokens.sqlite", "upstream.env", "deepseek-auth.json"]
)
def test_include_ca_refuses_protected_credential_names(tmp_path, name):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    protected = tmp_path / name
    protected.write_text("fake-credential-value", encoding="utf-8")
    env_file.write_text(f"GIGA_CA_BUNDLE={name}\n", encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file, include_ca=True)
    assert cleanup_plan.ca_bundle == protected
    outcome = execute(cleanup_plan)

    assert protected.is_file()
    assert protected.read_text(encoding="utf-8") == "fake-credential-value"
    assert protected not in outcome.removed
    assert any("protected credential" in warning for warning in outcome.warnings)
    assert outcome.errors == []


def test_include_ca_refuses_env_name_in_another_directory(tmp_path):
    paths = _paths(tmp_path)
    env_file = tmp_path / ".env"
    nested = tmp_path / "nested"
    nested.mkdir()
    protected = nested / ".env"
    protected.write_text("FAKE_SECRET=keep-me\n", encoding="utf-8")
    env_file.write_text("GIGA_CA_BUNDLE=nested/.env\n", encoding="utf-8")

    cleanup_plan = plan(paths=paths, provider="giga", env_file=env_file, include_ca=True)
    assert cleanup_plan.ca_bundle == protected
    outcome = execute(cleanup_plan)

    assert protected.read_text(encoding="utf-8") == "FAKE_SECRET=keep-me\n"
    assert protected not in outcome.removed
    assert any("protected credential" in warning for warning in outcome.warnings)
