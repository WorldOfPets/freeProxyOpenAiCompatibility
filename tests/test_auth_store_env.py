from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from freeproxy import doctor, status
from freeproxy.auth import cli as auth_cli
from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import AuthStoreError, TokenStore
from freeproxy.config import AUTH_STORE_ENV_NAMES, Settings, resolve_auth_store_path

DEFAULT_STORE = Path("secrets/tokens.json")


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # Keep the repository .env out of these assertions and start from a clean
    # set of auth-store variables.
    monkeypatch.chdir(tmp_path)
    for name in AUTH_STORE_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name in (
        "FP_AUTH_BROWSER_DIR",
        "FP_AUTH_TIMEOUT_SECONDS",
        "FP_DEEPSEEK_REPO",
        "FP_QWEN_REPO",
        "FP_GLM_REPO",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("freeproxy.doctor._probe_browser_executable", lambda executable: True)
    yield


TEST_KEY = "test-key-0123456789abcdef"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "api_keys": TEST_KEY,
    }
    values.update(overrides)
    return Settings(**values)


def _settings_from_cwd(**overrides: object) -> Settings:
    """Load ``.env`` from the (temporary) working directory like the gateway."""
    values: dict[str, object] = {"api_keys": TEST_KEY}
    values.update(overrides)
    return Settings(**values)


def _assert_paths_agree(expected: Path) -> None:
    settings_path = _settings_from_cwd().auth_store_path
    cli_path = AuthPaths.from_env().store
    assert settings_path == cli_path == expected


def test_settings_auth_store_path_defaults_when_unset() -> None:
    assert _settings().auth_store_path == DEFAULT_STORE


def test_settings_reads_legacy_auth_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_STORE", "legacy/tokens.json")
    assert _settings().auth_store_path == Path("legacy/tokens.json")


def test_settings_reads_canonical_auth_store_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "canonical/tokens.json")
    assert _settings().auth_store_path == Path("canonical/tokens.json")


def test_settings_prefers_canonical_auth_store_path_when_both_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FP_AUTH_STORE", "legacy/tokens.json")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "canonical/tokens.json")
    assert _settings().auth_store_path == Path("canonical/tokens.json")


def test_settings_explicit_auth_store_path_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "canonical/tokens.json")
    assert _settings(auth_store_path="explicit.json").auth_store_path == Path("explicit.json")


def test_settings_reads_legacy_auth_store_from_dotenv(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FP_AUTH_STORE=dotenv/tokens.json\n", encoding="utf-8")
    assert _settings(_env_file=env_file).auth_store_path == Path("dotenv/tokens.json")


def test_cli_auth_paths_read_legacy_store_from_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE=dotenv/tokens.json\n", encoding="utf-8")
    assert AuthPaths.from_env().store == Path("dotenv/tokens.json")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, DEFAULT_STORE),
        ({"FP_AUTH_STORE": "legacy/tokens.json"}, Path("legacy/tokens.json")),
        ({"FP_AUTH_STORE_PATH": "canonical/tokens.json"}, Path("canonical/tokens.json")),
        (
            {"FP_AUTH_STORE": "legacy/tokens.json", "FP_AUTH_STORE_PATH": "canonical/tokens.json"},
            Path("canonical/tokens.json"),
        ),
    ],
)
def test_cli_auth_paths_match_settings(
    env: dict[str, str],
    expected: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert _settings().auth_store_path == AuthPaths.from_env().store == expected


def test_cli_auth_paths_explicit_store_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_STORE", "legacy/tokens.json")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "canonical/tokens.json")
    assert AuthPaths.from_env(store="explicit.json").store == Path("explicit.json")


def test_blank_dotenv_canonical_uses_default(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=\n", encoding="utf-8")
    _assert_paths_agree(DEFAULT_STORE)


def test_dotenv_canonical_defers_to_process_env_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv-canonical.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "env-legacy.json")
    _assert_paths_agree(Path("env-legacy.json"))


def test_canonical_wins_within_dotenv_source(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "FP_AUTH_STORE=dotenv-legacy.json\nFP_AUTH_STORE_PATH=dotenv-canonical.json\n",
        encoding="utf-8",
    )
    _assert_paths_agree(Path("dotenv-canonical.json"))


def test_canonical_wins_within_process_env_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_STORE", "env-legacy.json")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "env-canonical.json")
    _assert_paths_agree(Path("env-canonical.json"))


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_process_env_stops_dotenv_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank: str,
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv-canonical.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", blank)
    _assert_paths_agree(DEFAULT_STORE)


def test_blank_process_legacy_stops_dotenv_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE_PATH=dotenv-canonical.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE", "")
    _assert_paths_agree(DEFAULT_STORE)


def test_explicit_store_argument_beats_layered_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text("FP_AUTH_STORE=dotenv-legacy.json\n", encoding="utf-8")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "env-canonical.json")
    assert AuthPaths.from_env(store="explicit.json").store == Path("explicit.json")


_PATH_ENV_ATTRIBUTES = {
    "FP_AUTH_BROWSER_DIR": "browser_dir",
    "FP_DEEPSEEK_REPO": "deepseek_repo",
    "FP_QWEN_REPO": "qwen_repo",
    "FP_GLM_REPO": "glm_repo",
}

_PATH_DEFAULTS = {
    "browser_dir": Path("secrets/browser"),
    "deepseek_repo": Path("../FreeDeepseekAPI"),
    "qwen_repo": Path("../FreeQwenApi"),
    "glm_repo": Path("../GLM-Free-API"),
}


@pytest.mark.parametrize(("name", "attribute"), _PATH_ENV_ATTRIBUTES.items())
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_path_env_falls_back_to_default(
    name: str,
    attribute: str,
    blank: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(name, blank)
    assert getattr(AuthPaths.from_env(), attribute) == _PATH_DEFAULTS[attribute]


def test_empty_process_env_wins_over_dotenv_but_uses_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".env").write_text(
        "FP_AUTH_BROWSER_DIR=dotenv/browser\n"
        "FP_DEEPSEEK_REPO=dotenv/deepseek\n"
        "FP_QWEN_REPO=dotenv/qwen\n"
        "FP_GLM_REPO=dotenv/glm\n",
        encoding="utf-8",
    )
    for name in _PATH_ENV_ATTRIBUTES:
        monkeypatch.setenv(name, "")
    paths = AuthPaths.from_env()
    for attribute, expected in _PATH_DEFAULTS.items():
        assert getattr(paths, attribute) == expected


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_explicit_path_overrides_use_defaults(blank: str) -> None:
    paths = AuthPaths.from_env(
        browser_dir=blank,
        deepseek_repo=blank,
        qwen_repo=blank,
        glm_repo=blank,
    )
    for attribute, expected in _PATH_DEFAULTS.items():
        assert getattr(paths, attribute) == expected


def test_explicit_custom_browser_dir_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_BROWSER_DIR", "env/browser")
    assert AuthPaths.from_env(browser_dir="explicit/browser").browser_dir == Path(
        "explicit/browser"
    )


def test_explicit_path_dot_overrides_keep_normal_semantics() -> None:
    paths = AuthPaths.from_env(browser_dir=Path("."), deepseek_repo=Path("."))
    assert paths.browser_dir == Path(".")
    assert paths.deepseek_repo == Path(".")


@pytest.mark.parametrize("name", ["fp_auth_store_path", "Fp_Auth_Store_Path"])
def test_case_insensitive_process_env(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.setenv(name, "env-canonical.json")
    _assert_paths_agree(Path("env-canonical.json"))


def test_case_insensitive_dotenv_key(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("fp_auth_store_path=dotenv-canonical.json\n", encoding="utf-8")
    _assert_paths_agree(Path("dotenv-canonical.json"))


def _write_invalid_settings_env(tmp_path: Path, store_lines: str) -> None:
    (tmp_path / ".env").write_text(
        "FP_API_KEYS=\nFP_ALLOW_ANONYMOUS=false\n" + store_lines,
        encoding="utf-8",
    )


def _status_store(tmp_path: Path) -> Path:
    payload = status.collect(include_network=False, cwd=tmp_path)
    assert payload["settings"]["error"] is not None
    return Path(payload["auth"]["store"])


def _doctor_store(tmp_path: Path) -> Path:
    findings = doctor.run_checks(include_network=False, cwd=tmp_path)
    messages = [item.message for item in findings if item.check == "auth-store"]
    assert messages, "doctor did not report an auth-store finding"
    prefix = "Auth store not found: "
    assert messages[0].startswith(prefix)
    return Path(messages[0][len(prefix) :].removesuffix("."))


def test_invalid_settings_fall_back_to_process_legacy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_invalid_settings_env(tmp_path, "FP_AUTH_STORE_PATH=dotenv-canonical.json\n")
    monkeypatch.setenv("FP_AUTH_STORE", "env-legacy.json")
    expected = tmp_path / "env-legacy.json"
    assert _status_store(tmp_path) == expected
    assert _doctor_store(tmp_path) == expected


def test_invalid_settings_fall_back_to_process_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_invalid_settings_env(tmp_path, "FP_AUTH_STORE=dotenv-legacy.json\n")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", "env-canonical.json")
    expected = tmp_path / "env-canonical.json"
    assert _status_store(tmp_path) == expected
    assert _doctor_store(tmp_path) == expected


@pytest.mark.parametrize("blank", ["", "   "])
def test_invalid_settings_blank_process_env_stops_dotenv_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blank: str,
) -> None:
    _write_invalid_settings_env(tmp_path, "FP_AUTH_STORE=dotenv-legacy.json\n")
    monkeypatch.setenv("FP_AUTH_STORE_PATH", blank)
    expected = tmp_path / DEFAULT_STORE
    assert _status_store(tmp_path) == expected
    assert _doctor_store(tmp_path) == expected


@pytest.mark.parametrize("blank", ["", "   "])
def test_cli_auth_paths_blank_explicit_store_raises(
    monkeypatch: pytest.MonkeyPatch,
    blank: str,
) -> None:
    monkeypatch.setenv("FP_AUTH_STORE", "legacy/tokens.json")
    with pytest.raises(ValueError, match="blank"):
        AuthPaths.from_env(store=blank)


@pytest.mark.parametrize("blank", ["", "   "])
def test_auth_cli_blank_store_exits_cleanly(
    blank: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        auth_cli.main(["--store", blank, "status"])
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "ERROR: cannot resolve auth paths:" in captured.err
    assert "store" in captured.err.lower() or "path" in captured.err.lower()


def test_auth_cli_browser_choices() -> None:
    parser = auth_cli.build_parser()
    assert parser.parse_args(["--browser", "chrome", "status"]).browser == "chrome"
    assert parser.parse_args(["--browser", "chromium", "status"]).browser == "chromium"
    with pytest.raises(SystemExit) as info:
        parser.parse_args(["--browser", "nosuch", "status"])
    assert info.value.code == 2


@pytest.mark.parametrize("timeout", ["0", "-1"])
def test_auth_cli_timeout_must_be_positive(
    timeout: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as info:
        auth_cli.main(["--timeout", timeout, "status"])
    assert info.value.code == 2
    assert "greater than zero" in capsys.readouterr().err


@pytest.mark.parametrize("timeout", [0, -1])
def test_auth_paths_rejects_non_positive_explicit_timeout(timeout: int) -> None:
    with pytest.raises(ValueError, match="greater than zero"):
        AuthPaths.from_env(timeout_seconds=timeout)


@pytest.mark.parametrize("value", ["0", "-1"])
def test_auth_paths_rejects_non_positive_env_timeout(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("FP_AUTH_TIMEOUT_SECONDS", value)

    with pytest.raises(ValueError, match="greater than zero"):
        AuthPaths.from_env()


def test_auth_paths_blank_env_timeout_uses_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FP_AUTH_TIMEOUT_SECONDS", "   ")

    assert AuthPaths.from_env().timeout_seconds == 600


def test_auth_cli_invalid_timeout_does_not_echo_raw_value(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FP_AUTH_TIMEOUT_SECONDS", "not-a-number")
    with pytest.raises(SystemExit) as excinfo:
        auth_cli.main(["status"])
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "FP_AUTH_TIMEOUT_SECONDS must be an integer" in captured.err
    assert "not-a-number" not in captured.err


@pytest.mark.parametrize("value", ["0", "-1"])
def test_auth_cli_env_timeout_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    monkeypatch.setenv("FP_AUTH_TIMEOUT_SECONDS", value)

    with pytest.raises(SystemExit) as excinfo:
        auth_cli.main(["status"])

    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    assert "FP_AUTH_TIMEOUT_SECONDS must be greater than zero" in captured.err
    assert "Traceback" not in captured.err


def test_cli_auth_paths_explicit_path_dot_is_preserved() -> None:
    assert AuthPaths.from_env(store=Path(".")).store == Path(".")


def test_settings_model_config_keeps_source_precedence() -> None:
    assert Settings.model_config.get("case_sensitive") is False
    assert Settings.model_config.get("env_ignore_empty", False) is False


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, DEFAULT_STORE),
        ({"FP_AUTH_STORE": "legacy.json"}, Path("legacy.json")),
        ({"FP_AUTH_STORE_PATH": "canonical.json"}, Path("canonical.json")),
        (
            {"FP_AUTH_STORE": "legacy.json", "FP_AUTH_STORE_PATH": "canonical.json"},
            Path("canonical.json"),
        ),
        (
            {"FP_AUTH_STORE": "legacy.json", "FP_AUTH_STORE_PATH": ""},
            DEFAULT_STORE,
        ),
        ({"fp_auth_store_path": "canonical.json"}, Path("canonical.json")),
    ],
)
def test_single_mapping_resolver_precedence(
    env: dict[str, str],
    expected: Path,
) -> None:
    assert resolve_auth_store_path(env) == expected


def test_token_store_upsert_uses_a_private_lock_file(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "tokens.json")
    store.upsert("glm", {"token": "glm-token"})
    store.upsert("qwen", {"token": "qwen-token"})

    data = store.load()["providers"]
    assert data["glm"]["token"] == "glm-token"
    assert data["qwen"]["token"] == "qwen-token"

    lock_path = store.path.with_name(store.path.name + ".lock")
    assert lock_path.is_file()
    if os.name == "posix":
        assert (lock_path.stat().st_mode & 0o777) == 0o600
        assert (store.path.stat().st_mode & 0o777) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_lock_does_not_tighten_existing_non_secrets_dir(tmp_path: Path) -> None:
    store_dir = tmp_path / "data"
    store_dir.mkdir()
    store_dir.chmod(0o755)
    store = TokenStore(store_dir / "tokens.json")

    store.upsert("glm", {"token": "glm-token"})

    assert (store_dir.stat().st_mode & 0o777) == 0o755
    assert (store.path.stat().st_mode & 0o777) == 0o600
    lock = store.path.with_name(store.path.name + ".lock")
    assert (lock.stat().st_mode & 0o777) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_lock_tightens_secrets_dir(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    secrets.chmod(0o755)
    store = TokenStore(secrets / "tokens.json")

    store.upsert("glm", {"token": "glm-token"})

    assert (secrets.stat().st_mode & 0o777) == 0o700


def test_lock_refuses_precreated_symlink(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    lock = tmp_path / "tokens.json.lock"
    try:
        lock.symlink_to(victim)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")

    store = TokenStore(tmp_path / "tokens.json")
    with pytest.raises(AuthStoreError, match="symlink"):
        store.upsert("glm", {"token": "glm-token"})

    assert victim.read_text(encoding="utf-8") == "untouched"


@pytest.mark.skipif(os.name != "posix", reason="symlinks are POSIX-tested here")
def test_lock_refuses_symlink_ancestor(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable on this platform")

    store = TokenStore(linked / "nested" / "tokens.json")
    with pytest.raises(AuthStoreError, match="symlink"):
        store.upsert("glm", {"token": "glm-token"})
    assert not (real / "nested").exists()
