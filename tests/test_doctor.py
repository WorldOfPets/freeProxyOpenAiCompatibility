from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from freeproxy import doctor
from freeproxy.doctor import ERROR, OK, WARN, main, run_checks, summarize

from ._platform import requires_posix

KEY = "client-key-0123456789abcdef"
ADMIN = "admin-key-0123456789abcdefgh"

TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIDHzCCAgegAwIBAgIUbnRKhqGvVWV0pF2CfrMbgaxO6YwwDQYJKoZIhvcNAQEL
BQAwHzEdMBsGA1UEAwwURnJlZVByb3h5QVBJIFRlc3QgQ0EwHhcNMjYxMTI5MDgw
NzI0WhcNMzYxMTI2MDgwNzI0WjAfMR0wGwYDVQQDDBRGcmVlUHJveHlBUEkgVGVz
dCBDQTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBAL1IIXo5y0LBo7VV
HhaqJWZFMYN4EUPGSZgiDZp5Xdt7r4Yx5IEnG0gtI6JN61B8ijvy2zbdycVwqjIe
X17codrs+WJz5j9p8I78QsIAg4EmwCOY9jQDmEVLE0L/d+HXgBgiNhiC3YLqb+DK
AZ09meHkD7XX/GwiviQEJKZ7FRNDT5PKiPeo5aE8qGZUfdcmYKO/vy7YNy6KG6+c
rr0Y+fa+Mb4sjBBA5zRCeOx0D3UBSvhtjE8MPvhQJUbl1mpEaon56/d9FX+iBHGx
EwfHGLaRwNN4ckLWiMWZytIswVYD92SFvKfXdH2/SAdED0e0ByXj+5gJj9jKK3sn
nRc0mDUCAwEAAaNTMFEwHQYDVR0OBBYEFBJNTnQqhv2Eyuib5vsEWs33eMCdMB8G
A1UdIwQYMBaAFBJNTnQqhv2Eyuib5vsEWs33eMCdMA8GA1UdEwEB/wQFMAMBAf8w
DQYJKoZIhvcNAQELBQADggEBAFRDlN1WeyMGAhCyYlSw2E9IFTKE0vpd1GLQb7ZK
h9m0oig/nJya5HwS2wT4svXtEUA1J0yaG6eDzQ9ZbCMwbiNXGZRJf3gP1yYWXY0z
SfcRWZStEmGsULxTQboF1PX1pyBz3Ojyw4mk4GWRhb6vM62RfolJI9M8jHqToH5D
kQsjWulZArMF01pCzSAJ2e/R1dQiNc9uYn9+WkhD1vaI5168D6iJNNN65Hn1pbKF
UDbdm9TEAjsCcBRHBLQvYHjH0UNyk0wyY3V7DmxzO5uL11fcWKJO4l5vfTxrIz0G
jDXrPSMMtyThDRURbLJvocoixlcYlFRWH2JTfweQyWSTiWw=
-----END CERTIFICATE-----
"""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith(("FP_", "GIGA_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)


class _FakePopen:
    """Minimal Popen stand-in for browser probe tests."""

    def __init__(
        self,
        stdout: str = "",
        stderr: str = "",
        returncode: int = 0,
        *,
        pid: int = 999999,
    ) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.pid = pid
        self.stdout = None
        self.stderr = None
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        return self._stdout, self._stderr

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


_REAL_SUBPROCESS_POPEN = doctor.subprocess.Popen


@pytest.fixture(autouse=True)
def _no_real_browser_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests never start a real Chrome/Chromium process."""

    def guarded_popen(command: object, *args: object, **kwargs: object) -> object:
        if isinstance(command, (list, tuple)) and "--headless=new" in command:
            return _FakePopen(stdout="<html></html>\n")
        return _REAL_SUBPROCESS_POPEN(command, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(doctor.subprocess, "Popen", guarded_popen)


def _write_env(root: Path, values: dict[str, str]) -> Path:
    path = root / ".env"
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    path.chmod(0o600)
    return path


def _write_providers(
    root: Path,
    *,
    enabled: bool = True,
    native: str | None = "deepseek",
    provider_id: str | None = None,
    base_url: str | None = None,
    egress_proxy: bool = False,
    egress_browser: bool = False,
    egress_allow_hosts: list[str] | None = None,
    egress_region: str | None = None,
) -> Path:
    provider_id = provider_id or native or "generic"
    model = f"{provider_id}-chat"
    config = {
        "version": 1,
        "providers": [
            {
                "id": provider_id,
                "name": f"{provider_id} native",
                "base_url": base_url or f"http://{provider_id}.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": native,
                "prefix": provider_id,
                "enabled": enabled,
                "models": [model],
                "default_model": model,
                "egress_proxy": egress_proxy,
                "egress_browser": egress_browser,
                "egress_allow_hosts": egress_allow_hosts,
                "egress_region": egress_region,
            }
        ],
        "aliases": {"auto": [f"{provider_id}/{model}"]},
    }
    path = root / "config" / "providers.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _write_multi_store_providers(root: Path, *, arena_enabled: bool) -> Path:
    def store_provider(provider_id: str, model: str, *, enabled: bool) -> dict[str, object]:
        return {
            "id": provider_id,
            "name": f"{provider_id} native",
            "base_url": f"http://{provider_id}.native",
            "auth_mode": "none",
            "auth_required": False,
            "native": provider_id,
            "prefix": provider_id,
            "enabled": enabled,
            "models": [model],
            "default_model": model,
        }

    config = {
        "version": 1,
        "providers": [
            store_provider("deepseek", "deepseek-chat", enabled=True),
            store_provider("arena", "gemini-3.8-flash-high", enabled=arena_enabled),
        ],
        "aliases": {"auto": ["deepseek/deepseek-chat"]},
    }
    path = root / "config" / "providers.multi.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _write_giga_providers(root: Path) -> Path:
    config = {
        "version": 1,
        "providers": [
            {
                "id": "giga",
                "name": "GigaChat native",
                "base_url": "http://giga.native",
                "auth_mode": "none",
                "auth_required": False,
                "native": "giga",
                "prefix": "giga",
                "enabled": True,
                "models": ["GigaChat"],
                "default_model": "GigaChat",
            }
        ],
        "aliases": {"auto": ["giga/GigaChat"]},
    }
    path = root / "config" / "providers.giga.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _write_store(
    root: Path,
    *,
    provider: str = "deepseek",
    token: str = "t" * 48,
    expires_at: int | float | None = None,
    cookies: bool = True,
) -> Path:
    entry: dict[str, object] = {"token": token, "updated_at": "2026-01-01T00:00:00Z"}
    if expires_at is not None:
        entry["expires_at"] = expires_at
    if cookies:
        entry["cookies"] = [{"name": "session", "value": "cookie-secret-value"}]
    path = root / "secrets" / "tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "providers": {provider: entry}}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def _setup(
    root: Path,
    *,
    api_keys: str = KEY,
    admin_key: str = ADMIN,
    store: bool = True,
    providers: bool = True,
    extra: dict[str, str] | None = None,
) -> Path:
    providers_path = _write_providers(root) if providers else root / "config" / "providers.json"
    if store:
        _write_store(root)
    values = {
        "FP_API_KEYS": api_keys,
        "FP_ADMIN_API_KEY": admin_key,
        "FP_PROVIDERS_FILE": str(providers_path),
        "FP_AUTH_STORE_PATH": str(root / "secrets" / "tokens.json"),
        "FP_HOST": "127.0.0.1",
        "FP_PORT": "18080",
    }
    if extra:
        values.update(extra)
    return _write_env(root, values)


def _run(root: Path, **kwargs: object):
    return run_checks(include_network=False, cwd=root, **kwargs)


def _messages(findings, level=None) -> str:
    return "\n".join(
        f"{item.level} {item.check} {item.message} {item.hint or ''}"
        for item in findings
        if level is None or item.level == level
    )


def test_clean_setup_exits_zero_without_errors(tmp_path: Path) -> None:
    _setup(tmp_path)
    findings = _run(tmp_path)
    assert summarize(findings)["error"] == 0
    assert any(item.level == OK and item.check == "settings" for item in findings)
    assert any(item.level == OK and "client API key" in item.message for item in findings)
    assert not [item for item in findings if item.check == "gateway"]


def test_windows_env_acl_finding_warns_for_unexpected_principals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor,
        "_windows_acl_issues",
        lambda _path: (["S-1-1-0"], None),
    )

    finding = doctor._windows_env_acl_finding(tmp_path / ".env")

    assert finding.level == WARN
    assert "S-1-1-0" in finding.message
    assert "Restrict the file" in (finding.hint or "")


def test_windows_env_acl_finding_warns_when_acl_cannot_be_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor,
        "_windows_acl_issues",
        lambda _path: (None, "PowerShell unavailable"),
    )

    finding = doctor._windows_env_acl_finding(tmp_path / ".env")

    assert finding.level == WARN
    assert "Cannot verify the Windows ACL" in finding.message


@requires_posix
def test_env_permissions_warn(tmp_path: Path) -> None:
    env_path = _setup(tmp_path)
    env_path.chmod(0o644)
    findings = _run(tmp_path)
    assert ".env mode is 0644" in _messages(findings, WARN)


def test_parent_repo_env_warns_with_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / ".env").write_text("FP_API_KEYS=parent-key-0123456789abcdef\n", encoding="utf-8")
    child = repo / "sub"
    child.mkdir()
    providers_path = _write_providers(tmp_path)

    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_ADMIN_API_KEY", ADMIN)
    monkeypatch.setenv("FP_PROVIDERS_FILE", str(providers_path))
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "secrets" / "tokens.json"))
    _write_store(tmp_path)

    findings = _run(child)
    warnings = _messages(findings, WARN)
    assert str(repo / ".env") in warnings
    assert "current working directory" in warnings


def test_placeholder_key_is_error(tmp_path: Path) -> None:
    _setup(tmp_path, api_keys="replace-with-a-long-random-key-0123456789")
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "client-auth"]
    assert errors
    assert "public placeholder" in errors[0].message


def test_placeholder_key_with_remote_bind_mentions_exposure(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        api_keys="replace-with-a-long-random-key-0123456789",
        extra={"FP_HOST": "0.0.0.0"},
    )
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "client-auth"]
    assert errors
    assert "beyond loopback" in errors[0].message


def test_blank_fp_host_is_an_env_error(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_HOST": ""})
    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "env"
        and "FP_HOST is empty or whitespace" in item.message
    ]
    assert errors
    assert "uvicorn treats as all interfaces" in errors[0].message
    assert not any(
        item.level == OK and item.check == "env" and "Gateway bind" in item.message
        for item in findings
    )


def test_placeholder_admin_key_is_error_and_hint_says_regenerated(tmp_path: Path) -> None:
    _setup(tmp_path, admin_key="replace-with-a-long-random-admin-key-0123456789")
    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "client-auth"
        and "FP_ADMIN_API_KEY" in item.message
    ]
    assert errors
    hint = errors[0].hint or ""
    assert "generated random key" in hint
    assert "--force-env" in hint


def test_missing_admin_key_mentions_local_ui_opt_in(tmp_path: Path) -> None:
    _setup(tmp_path, admin_key="")
    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "client-auth"
        and "FP_ADMIN_API_KEY is not set" in item.message
    ]
    assert warnings
    assert "disabled" in warnings[0].message
    hint = warnings[0].hint or ""
    assert "uv run freeproxy-up --keyless-ui" in hint
    assert "FP_LOCAL_UI=true" in hint
    assert "--local-ui" not in hint


def test_local_ui_without_admin_key_is_a_warning(tmp_path: Path) -> None:
    _setup(tmp_path, admin_key="", extra={"FP_LOCAL_UI": "true"})
    findings = _run(tmp_path)
    warnings = [
        item for item in findings if item.level == WARN and "FP_LOCAL_UI is enabled" in item.message
    ]
    assert warnings
    assert "same-host reverse proxy" in (warnings[0].hint or "")


def test_short_admin_key_is_error_with_clear_hint(tmp_path: Path) -> None:
    _setup(tmp_path, admin_key="short-key")
    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and "shorter than 16 characters" in item.message
    ]
    assert errors
    hint = errors[0].hint or ""
    assert "uv run freeproxy-up --keyless-ui" in hint
    assert "--local-ui" not in hint


def test_placeholder_key_with_anonymous_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        api_keys="replace-with-a-long-random-key-0123456789",
        extra={"FP_ALLOW_ANONYMOUS": "true"},
    )
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "client-auth"]
    assert errors
    assert "public placeholder" in _messages(findings, ERROR)
    assert "--force-env" in (errors[0].hint or "")


def test_placeholder_key_with_anonymous_fails_doctor_main(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(
        tmp_path,
        api_keys="replace-with-a-long-random-key-0123456789",
        extra={"FP_ALLOW_ANONYMOUS": "true"},
    )
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])

    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert output["summary"]["error"] >= 1
    assert any("public placeholder" in item["message"] for item in output["findings"])
    assert all("repairable" not in item for item in output["findings"])


def test_json_argparse_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--json", "--nope"])
    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "unrecognized arguments" in payload["error"]


def test_short_key_warns_even_when_settings_fails(tmp_path: Path) -> None:
    _setup(tmp_path, api_keys="shortkey123")
    findings = _run(tmp_path)
    assert "too short" in _messages(findings, WARN)
    assert any(item.level == ERROR and item.check == "settings" for item in findings)


def test_duplicate_keys_warn(tmp_path: Path) -> None:
    _setup(tmp_path, api_keys=f"{KEY},{KEY}")
    findings = _run(tmp_path)
    assert "Duplicate client API keys" in _messages(findings, WARN)


def test_anonymous_access_warns(tmp_path: Path) -> None:
    _setup(tmp_path, api_keys="", extra={"FP_ALLOW_ANONYMOUS": "true"})
    findings = _run(tmp_path)
    assert "Anonymous access is enabled" in _messages(findings, WARN)


def test_missing_auth_store_warns_with_login_hint(tmp_path: Path) -> None:
    _setup(tmp_path, store=False)
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "Auth store not found" in warnings
    assert "uv run freeproxy-auth login deepseek" in warnings
    assert "(or qwen / arena)" in warnings
    assert "glm" not in warnings


def test_expired_token_warns_with_login_hint(tmp_path: Path) -> None:
    _setup(tmp_path, store=False)
    _write_store(tmp_path, expires_at=1)
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "expired" in warnings
    assert "uv run freeproxy-auth login deepseek" in warnings
    assert "uv run freeproxy-auth login glm" not in warnings


@pytest.mark.parametrize("expired", [False, True])
def test_glm_auth_hint_is_fail_closed_not_login(tmp_path: Path, expired: bool) -> None:
    _setup(tmp_path, store=False)
    _write_providers(tmp_path, native="glm", provider_id="glm")
    if expired:
        _write_store(tmp_path, provider="glm", expires_at=1)
    else:
        _write_store(tmp_path, provider="deepseek")
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "Native GLM is fail-closed on captcha" in warnings
    assert "not make it chat-capable" in warnings
    assert "uv run freeproxy-auth login glm" not in warnings


def test_gigachat_credentials_without_ca_is_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert errors
    assert "GIGA_CA_BUNDLE" in errors[0].message
    assert "uv run freeproxy-ca install" in (errors[0].hint or "")


def test_gigachat_loadable_ca_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(ca_path))
    findings = _run(tmp_path)
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert any(item.level == OK and "loads" in item.message for item in findings)


def test_gigachat_verify_disabled_warns_not_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_VERIFY_SSL", "false")
    findings = _run(tmp_path)
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert "verification is disabled" in _messages(findings, WARN)


def test_playwright_cache_dir_is_platform_specific() -> None:
    home = Path("/Users/example")
    assert (
        doctor._playwright_cache_dir("darwin", {}, home)
        == home / "Library" / "Caches" / "ms-playwright"
    )
    assert doctor._playwright_cache_dir("linux", {}, home) == home / ".cache" / "ms-playwright"
    assert (
        doctor._playwright_cache_dir(
            "win32", {"LOCALAPPDATA": r"C:\Users\example\AppData\Local"}, home
        )
        == Path(r"C:\Users\example\AppData\Local") / "ms-playwright"
    )
    assert (
        doctor._playwright_cache_dir("win32", {}, home)
        == home / "AppData" / "Local" / "ms-playwright"
    )


def test_playwright_cache_dir_env_override() -> None:
    override = "/custom/playwright-browsers"
    assert doctor._playwright_cache_dir(
        "darwin", {"PLAYWRIGHT_BROWSERS_PATH": override}, Path("/Users/example")
    ) == Path(override)
    # Playwright treats "0" as "browsers live inside the package"; use the default.
    assert doctor._playwright_cache_dir(
        "linux", {"PLAYWRIGHT_BROWSERS_PATH": "0"}, Path("/home/example")
    ) == Path("/home/example/.cache/ms-playwright")


def test_chrome_candidates_are_platform_specific() -> None:
    darwin = doctor._chrome_candidates("darwin", {})
    assert darwin[0] == Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    linux = doctor._chrome_candidates("linux", {})
    assert Path("/opt/google/chrome/chrome") in linux
    assert Path("/usr/bin/google-chrome") in linux
    assert Path("/usr/bin/google-chrome-stable") in linux
    windows = doctor._chrome_candidates(
        "win32",
        {
            "PROGRAMFILES": r"C:\Program Files",
            "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
            "LOCALAPPDATA": r"C:\Users\example\AppData\Local",
        },
    )
    assert Path(r"C:\Program Files") / "Google" / "Chrome" / "Application" / "chrome.exe" in windows
    assert (
        Path(r"C:\Program Files") / "Microsoft" / "Edge" / "Application" / "msedge.exe" in windows
    )
    assert len(windows) == 6


def test_chrome_candidates_include_chromium_and_edge() -> None:
    darwin = doctor._chrome_candidates("darwin", {})
    assert Path("/Applications/Chromium.app/Contents/MacOS/Chromium") in darwin
    assert Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge") in darwin

    linux = doctor._chrome_candidates("linux", {})
    assert Path("/usr/bin/chromium") in linux
    assert Path("/usr/bin/chromium-browser") in linux
    assert Path("/usr/bin/microsoft-edge") in linux


def test_chrome_candidates_use_path_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str | None]] = []

    def fake_which(name: str, path: str | None = None) -> str | None:
        calls.append((name, path))
        return "/custom/bin/chromium" if name == "chromium" else None

    monkeypatch.setattr(doctor.shutil, "which", fake_which)
    candidates = doctor._chrome_candidates("linux", {"PATH": "/custom/bin"})

    assert Path("/custom/bin/chromium") in candidates
    assert ("chromium", "/custom/bin") in calls


def test_chrome_path_env_override_comes_first() -> None:
    override = "/custom/chrome"
    candidates = doctor._chrome_candidates("linux", {"FP_AUTH_CHROME_PATH": override})
    assert candidates[0] == Path(override)
    assert Path("/opt/google/chrome/chrome") in candidates
    # `freeproxy-auth` also accepts the generic CHROME_PATH override.
    assert doctor._chrome_candidates("linux", {"CHROME_PATH": override})[0] == Path(override)


def test_blank_specific_chrome_override_does_not_hide_generic() -> None:
    candidates = doctor._chrome_candidates(
        "linux", {"FP_AUTH_CHROME_PATH": "   ", "CHROME_PATH": "/generic/chrome"}
    )

    assert candidates[0] == Path("/generic/chrome")


def test_chrome_candidates_deduplicate_override_and_platform_path() -> None:
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

    candidates = doctor._chrome_candidates("darwin", {"FP_AUTH_CHROME_PATH": chrome})

    assert candidates.count(Path(chrome)) == 1


def test_giga_enabled_without_credentials_warns_about_giga_env(
    tmp_path: Path,
) -> None:
    _setup(tmp_path, extra={"FP_PROVIDERS_FILE": str(_write_giga_providers(tmp_path))})
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "GigaChat provider is enabled" in warnings
    assert "no usable token" not in warnings


def test_giga_with_auth_key_and_verify_disabled_warns_only_about_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"FP_PROVIDERS_FILE": str(_write_giga_providers(tmp_path))})
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_VERIFY_SSL", "false")

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert "GigaChat provider is enabled" not in messages
    assert "verification is disabled" in _messages(findings, WARN)


def test_gigachat_auth_key_with_partial_client_pair_is_not_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_CLIENT_ID", "fake-client-id")
    findings = _run(tmp_path)
    assert "credentials are incomplete" not in _messages(findings)
    assert any(
        item.level == OK and item.check == "gigachat" and "client_secret=MISSING" in item.message
        for item in findings
    )


def test_gigachat_partial_client_pair_without_auth_key_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("GIGA_CLIENT_ID", "fake-client-id")
    findings = _run(tmp_path)
    assert any(
        item.level == WARN
        and item.check == "gigachat"
        and "credentials are incomplete" in item.message
        for item in findings
    )


def test_giga_enabled_with_auth_key_has_no_token_store_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga")
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("GIGA_CA_BUNDLE", str(ca_path))

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert not [item for item in findings if item.level == ERROR and item.check == "providers"]
    assert not [item for item in findings if item.level == WARN and item.check == "gigachat"]


def test_giga_enabled_without_credentials_warns_missing_gigachat_creds(tmp_path: Path) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga")

    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "GigaChat provider is enabled" in warnings
    assert "GIGA_AUTH_KEY" in warnings
    assert "disable the giga provider" in warnings
    assert "no usable token" not in _messages(findings)


def test_giga_disabled_without_credentials_is_not_configured_ok(tmp_path: Path) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga", enabled=False)

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "GigaChat provider is enabled" not in messages
    assert any(
        item.level == OK and item.check == "gigachat" and "not configured" in item.message
        for item in findings
    )


def test_arena_enabled_headless_warns(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_ARENA_HEADLESS": "true"})
    _write_providers(tmp_path, native="arena")

    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)

    assert "Arena provider is enabled in headless mode" in warnings
    assert "Cloudflare/reCAPTCHA may block requests" in warnings
    assert "FP_ARENA_HEADLESS=false" in warnings


def test_arena_enabled_with_visible_browser_does_not_warn(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_ARENA_HEADLESS": "false"})
    _write_providers(tmp_path, native="arena")

    findings = _run(tmp_path)

    assert "Arena provider is enabled in headless mode" not in _messages(findings)


def test_arena_disabled_does_not_warn_about_headless(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_ARENA_HEADLESS": "true"})
    _write_providers(tmp_path, native="arena", enabled=False)

    findings = _run(tmp_path)

    assert "headless mode" not in _messages(findings)


def test_fp_giga_auth_key_with_ca_has_no_gigachat_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga")
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(ca_path))

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert not [item for item in findings if item.level == WARN and item.check == "gigachat"]
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert "credentials missing" not in messages


def test_fp_giga_alias_with_empty_canonical_lines_has_no_gigachat_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"GIGA_AUTH_KEY": "", "GIGA_CA_BUNDLE": ""})
    _write_providers(tmp_path, native="giga")
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(ca_path))

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert not [item for item in findings if item.level == WARN and item.check == "gigachat"]
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert "credentials missing" not in messages


def test_fp_giga_auth_key_without_ca_errors_not_missing_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert errors
    assert "GIGA_CA_BUNDLE" in errors[0].message
    messages = _messages(findings)
    assert "GigaChat provider is enabled" not in messages
    assert "credentials are incomplete" not in messages
    assert not [item for item in findings if item.level == WARN and item.check == "gigachat"]


def test_fp_giga_client_pair_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("FP_GIGA_CLIENT_ID", "fake-client-id")
    monkeypatch.setenv("FP_GIGA_CLIENT_SECRET", "fake-client-secret")

    findings = _run(tmp_path)
    assert any(
        item.level == OK
        and item.check == "gigachat"
        and "client_id=SET" in item.message
        and "client_secret=SET" in item.message
        for item in findings
    )
    messages = _messages(findings)
    assert "credentials are incomplete" not in messages
    assert "credentials are missing" not in messages


def test_fp_giga_invalid_ca_bundle_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(tmp_path / "missing-ca.pem"))

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "gigachat"]
    assert errors
    assert "GIGA_CA_BUNDLE" in errors[0].message
    assert "does not exist" in errors[0].message


def test_giga_provider_skip_uses_native_not_provider_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, native="giga", provider_id="custom-giga")
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(ca_path))

    findings = _run(tmp_path)
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert not [item for item in findings if item.level == WARN and item.check == "gigachat"]
    assert not [item for item in findings if item.level == ERROR and item.check == "providers"]


def test_fp_giga_alias_used_when_settings_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, api_keys="")
    _write_providers(tmp_path, native="giga")
    ca_path = tmp_path / "sber-ca.pem"
    ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_CA_BUNDLE", str(ca_path))

    findings = _run(tmp_path)
    assert any(item.level == ERROR and item.check == "settings" for item in findings)
    assert not [
        item
        for item in findings
        if item.level == WARN
        and item.check == "gigachat"
        and "GigaChat provider is enabled" in item.message
    ]
    messages = _messages(findings)
    assert "no usable token" not in messages
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]


def test_fp_giga_verify_ssl_alias_used_when_settings_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, api_keys="")
    _write_providers(tmp_path, native="giga")
    monkeypatch.setenv("FP_GIGA_AUTH_KEY", "fake-giga-auth-key")
    monkeypatch.setenv("FP_GIGA_VERIFY_SSL", "false")

    findings = _run(tmp_path)
    assert any(item.level == ERROR and item.check == "settings" for item in findings)
    assert "verification is disabled" in _messages(findings, WARN)
    assert not [item for item in findings if item.level == ERROR and item.check == "gigachat"]


def test_browser_missing_warns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "pw-cache")
    monkeypatch.setattr(
        doctor, "_chrome_candidates", lambda *, env=None: [tmp_path / "missing-chrome"]
    )
    monkeypatch.setattr(doctor, "_playwright_available", lambda: False)
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "playwright" in warnings
    assert "playwright install chromium" in warnings


def _bundled_chromium_exe(cache: Path, build: str = "chromium-1234") -> Path:
    if os.name == "nt":
        exe = cache / build / "chrome-win" / "chrome.exe"
    else:
        exe = cache / build / "chrome-linux" / "chrome"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("", encoding="utf-8")
    if os.name != "nt":
        exe.chmod(0o755)
    return exe


def _executable_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _chrome_exe_path(root: Path, name: str = "Google Chrome") -> Path:
    return root / (f"{name}.exe" if os.name == "nt" else name)


def _non_executable_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o644)
    return path


@pytest.mark.parametrize(
    "relative",
    [
        "chromium-1/chrome-linux/chrome",
        "chromium-1/chrome-linux64/chrome",
        "chromium-1/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-1/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/"
        "Google Chrome for Testing",
        "chromium-1/chrome-win/chrome.exe",
        "chromium-1/chrome-win64/chrome.exe",
    ],
)
def test_bundled_chromium_executable_layouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    chromium_dir = tmp_path / "chromium-1"
    exe = chromium_dir / relative.split("/", 1)[1]
    _executable_file(exe)
    # Layout discovery is platform-independent; the executable bit is only
    # enforced for the real host platform in _is_executable_file.
    monkeypatch.setattr(doctor, "_is_executable_file", lambda path: path.is_file())

    assert doctor._bundled_chromium_executable([chromium_dir]) == exe


def test_bundled_chromium_executable_missing_returns_none(tmp_path: Path) -> None:
    chromium_dir = tmp_path / "chromium-1"
    chromium_dir.mkdir()

    assert doctor._bundled_chromium_executable([chromium_dir]) is None


@pytest.mark.parametrize("mode", ["exit", "empty", "oserror", "timeout"])
def test_browser_probe_failure_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    cleanup_calls: list[object] = []

    class FakePopen(_FakePopen):
        def __init__(self, command: list[str], **kwargs: object) -> None:
            assert command[0] == str(chrome)
            assert "--headless=new" in command and "--dump-dom" in command
            assert kwargs["stdin"] == subprocess.DEVNULL
            assert kwargs["stdout"] == subprocess.PIPE
            assert kwargs["stderr"] == subprocess.PIPE
            assert kwargs["text"] is True
            assert kwargs["encoding"] == "utf-8"
            assert kwargs["errors"] == "replace"
            super().__init__()
            self.command = command
            self.timeout = kwargs
            self.timed_out = False

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            if timeout is not None:
                assert timeout == doctor._BROWSER_PROBE_TIMEOUT_SECONDS
            if mode == "timeout":
                if not self.timed_out:
                    self.timed_out = True
                    raise subprocess.TimeoutExpired(self.command, timeout)
                return "", ""
            if mode == "empty":
                return "  \n", ""
            if mode == "exit":
                self.returncode = 1
                return "", "error"
            return super().communicate(timeout=timeout)

    def fake_popen(command: list[str], **kwargs: object) -> FakePopen:
        if mode == "oserror":
            raise OSError("cannot execute")
        return FakePopen(command, **kwargs)

    def fake_cleanup(process: FakePopen) -> None:
        cleanup_calls.append(process)
        process.kill()

    monkeypatch.setattr(doctor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(doctor, "_kill_browser_probe_process", fake_cleanup)

    assert doctor._probe_browser_executable(chrome) is False
    if mode == "timeout":
        assert len(cleanup_calls) == 1
        assert cleanup_calls[0].killed is True  # type: ignore[attr-defined]
    else:
        assert cleanup_calls == []


def test_browser_probe_keyboard_interrupt_cleans_up_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    cleanup_calls: list[object] = []

    class InterruptingPopen(_FakePopen):
        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            raise KeyboardInterrupt

    def fake_popen(command: list[str], **kwargs: object) -> InterruptingPopen:
        return InterruptingPopen()

    def fake_cleanup(process: InterruptingPopen) -> None:
        cleanup_calls.append(process)
        process.kill()

    monkeypatch.setattr(doctor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(doctor, "_kill_browser_probe_process", fake_cleanup)

    with pytest.raises(KeyboardInterrupt):
        doctor._probe_browser_executable(chrome)

    assert len(cleanup_calls) == 1
    assert cleanup_calls[0].killed is True  # type: ignore[attr-defined]


def test_browser_probe_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    calls: list[tuple[list[str], dict[str, object], float | None]] = []

    class FakePopen:
        def __init__(self, command: list[str], **kwargs: object) -> None:
            self.command = command
            self.kwargs = kwargs
            self.returncode = 0
            self.pid = 999999
            self.stdout = None
            self.stderr = None

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            calls.append((self.command, self.kwargs, timeout))
            return "<html></html>\n", ""

    monkeypatch.setattr(doctor.subprocess, "Popen", FakePopen)

    assert doctor._probe_browser_executable(chrome) is True
    assert len(calls) == 1
    command, kwargs, timeout = calls[0]
    assert command[0] == str(chrome)
    assert "--headless=new" in command and "--dump-dom" in command
    assert any(arg.startswith("--user-data-dir=") for arg in command)
    assert timeout == doctor._BROWSER_PROBE_TIMEOUT_SECONDS
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["text"] is True
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    if os.name == "nt":
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        assert kwargs["start_new_session"] is True


def test_browser_probe_uses_allowlisted_env_and_disables_networking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    captured: list[tuple[list[str], dict[str, object]]] = []

    class FakePopen:
        def __init__(self, command: list[str], **kwargs: object) -> None:
            self.command = command
            self.kwargs = kwargs
            self.returncode = 0
            self.pid = 999999
            self.stdout = None
            self.stderr = None

        def communicate(self, timeout: float | None = None) -> tuple[str, str]:
            captured.append((self.command, self.kwargs))
            return "<html></html>\n", ""

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.setenv(name, f"http://proxy.invalid/{name}")
        monkeypatch.setenv(name.lower(), f"http://proxy.invalid/{name.lower()}")
    monkeypatch.setenv("FP_API_KEYS", "secret-client-key")
    monkeypatch.setenv("GIGA_AUTH_KEY", "secret-giga-key")
    monkeypatch.setenv("FP_PROBE_KEEP_ME", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(doctor.subprocess, "Popen", FakePopen)

    assert doctor._probe_browser_executable(chrome) is True

    command, kwargs = captured[0]
    for flag in (
        "--no-proxy-server",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-default-apps",
        "--disable-extensions",
        "--host-resolver-rules=MAP * ~NOTFOUND",
    ):
        assert flag in command
    env = kwargs["env"]
    assert isinstance(env, dict)
    for forbidden in (
        "FP_API_KEYS",
        "GIGA_AUTH_KEY",
        "FP_PROBE_KEEP_ME",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        assert forbidden not in env
    assert env["PATH"] == os.environ.get("PATH")
    assert env["HOME"] == str(tmp_path)
    assert env["DISPLAY"] == ":99"


def test_browser_probe_windows_cleanup_uses_taskkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _FakePopen(pid=4321)
    runs: list[tuple[list[str], dict[str, object]]] = []
    communicate_calls: list[float | None] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        runs.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "", "")

    def fake_communicate(timeout: float | None = None) -> tuple[str, str]:
        communicate_calls.append(timeout)
        return "", ""

    process.communicate = fake_communicate  # type: ignore[method-assign]
    monkeypatch.setattr(doctor.subprocess, "run", fake_run)

    doctor._kill_browser_probe_process(process, windows=True)  # type: ignore[arg-type]

    assert len(runs) == 1
    command, kwargs = runs[0]
    assert command == ["taskkill", "/F", "/T", "/PID", "4321"]
    assert kwargs["timeout"] == 2
    assert kwargs["check"] is False
    assert process.killed is True
    assert communicate_calls == [1]


def test_browser_probe_popen_kwargs_use_windows_process_group() -> None:
    kwargs = doctor._browser_probe_popen_kwargs(windows=True)

    assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    assert "start_new_session" not in kwargs


@requires_posix
def test_browser_probe_timeout_kills_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pids_file = tmp_path / "pids.txt"
    script = tmp_path / "fake-chrome"
    script.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        "child=$!\n"
        f'printf "%s\\n%s\\n" "$$" "$child" > {shlex.quote(str(pids_file))}\n'
        'wait "$child"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setattr(doctor.subprocess, "Popen", _REAL_SUBPROCESS_POPEN)
    monkeypatch.setattr(doctor, "_BROWSER_PROBE_TIMEOUT_SECONDS", 1.0)

    pids: list[int] = []
    try:
        assert doctor._probe_browser_executable(script) is False
        pids = [int(line) for line in pids_file.read_text(encoding="utf-8").split()[:2]]
        assert len(pids) == 2
        assert pids[0] != pids[1]
        deadline = time.monotonic() + 2.0
        remaining = set(pids)
        while remaining and time.monotonic() < deadline:
            alive: set[int] = set()
            for pid in remaining:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                alive.add(pid)
            remaining = alive
            if remaining:
                time.sleep(0.02)
        assert not remaining, f"processes still alive: {sorted(remaining)}"
    finally:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def test_browser_probe_skips_non_executable_file_without_spawning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _non_executable_file(tmp_path / "Google Chrome")
    monkeypatch.setattr(
        doctor.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    assert doctor._probe_browser_executable(chrome) is False


def test_browser_probe_missing_file_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        doctor.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    assert doctor._probe_browser_executable(tmp_path / "missing") is False


def test_browser_findings_reports_probe_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings({})

    assert not [item for item in findings if item.level == WARN]
    assert any(
        item.level == OK and item.check == "browser" and "startup check passed" in item.message
        for item in findings
    )


def test_browser_findings_reports_probe_failure_as_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path, "broken-chrome"))
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: False)

    findings = doctor._browser_findings({})

    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert warnings
    assert "could not be launched" in warnings[0].message
    hint = warnings[0].hint or ""
    assert "chmod +x" in hint
    assert "uv run playwright install chromium" in hint
    assert "FP_AUTH_CHROME_PATH" in hint
    assert "FP_AUTH_BROWSER_CHANNEL" in hint
    assert not [item for item in findings if item.level == ERROR]
    assert not any(
        item.level == OK and "Chrome-compatible browser found" in item.message for item in findings
    )


def test_browser_findings_non_executable_chrome_path_warns_not_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _non_executable_file(tmp_path / "Google Chrome")
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(
        doctor,
        "_probe_browser_executable",
        lambda executable: pytest.fail("must not probe a non-executable file"),
    )

    findings = doctor._browser_findings({"FP_AUTH_CHROME_PATH": str(chrome)})

    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert warnings
    assert "not executable" in warnings[0].message
    hint = warnings[0].hint or ""
    assert "chmod +x" in hint
    assert "FP_AUTH_CHROME_PATH" in hint
    assert "FP_AUTH_BROWSER_CHANNEL" in hint
    assert "uv run playwright install chromium" in hint
    messages = "\n".join(item.message for item in findings)
    assert "Chrome-compatible browser found" not in messages
    assert "startup check passed" not in messages
    assert not any(item.level == OK and str(chrome) in item.message for item in findings)


def test_browser_findings_prefers_executable_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = _non_executable_file(tmp_path / "bad-chrome")
    good = _executable_file(_chrome_exe_path(tmp_path, "good-chrome"))
    probed: list[Path] = []

    def fake_probe(executable: Path) -> bool:
        probed.append(Path(executable))
        return True

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [bad, good])
    monkeypatch.setattr(doctor, "_probe_browser_executable", fake_probe)

    findings = doctor._browser_findings({})

    assert probed == [good]
    assert any(
        item.level == OK
        and item.check == "browser"
        and "Chrome-compatible browser found" in item.message
        and str(good) in item.message
        for item in findings
    )
    assert not [item for item in findings if item.level == WARN]


def test_browser_findings_warns_when_bundled_executable_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "pw-cache"
    (cache / "chromium-1234").mkdir(parents=True)
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(
        doctor, "_chrome_candidates", lambda *, env=None: [tmp_path / "missing-chrome"]
    )
    monkeypatch.setattr(
        doctor.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("must not spawn")
    )

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": "chromium"})

    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert warnings
    assert any("executable is missing" in item.message for item in warnings)
    assert any("playwright install chromium" in (item.hint or "") for item in warnings)


def test_chrome_channel_missing_warns_about_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"FP_AUTH_BROWSER_CHANNEL": "chrome"})
    cache = tmp_path / "pw-cache"
    (cache / "chromium-1234").mkdir(parents=True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(
        doctor, "_chrome_candidates", lambda *, env=None: [tmp_path / "missing-chrome"]
    )
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    findings = _run(tmp_path)
    warnings = _messages(findings, WARN)
    assert "falls back to bundled Chromium" in warnings
    assert str(cache / "chromium-1234") in warnings
    hints = "\n".join(item.hint or "" for item in findings)
    assert "FP_AUTH_BROWSER_CHANNEL=chromium" in hints
    assert "unset FP_AUTH_BROWSER_CHANNEL" not in hints


def test_chrome_channel_with_chrome_and_no_chromium_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"FP_AUTH_BROWSER_CHANNEL": "chrome"})
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "pw-cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = _run(tmp_path)
    browser_warnings = [item for item in findings if item.check == "browser" and item.level == WARN]
    assert not browser_warnings
    assert any(
        item.level == OK and item.check == "browser" and str(chrome) in item.message
        for item in findings
    )
    assert any(
        item.level == OK and "Chrome-compatible browser found" in item.message for item in findings
    )


def test_whitespace_browser_channel_falls_back_to_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "pw-cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": "   "})

    assert any(
        item.level == OK and item.check == "browser" and "channel=chrome" in item.message
        for item in findings
    )
    assert not [item for item in findings if item.level == WARN]


def test_default_browser_channel_is_chrome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path))
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "pw-cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [chrome])
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings({})

    assert any(
        item.level == OK and item.check == "browser" and "channel=chrome" in item.message
        for item in findings
    )
    assert not [item for item in findings if item.level == WARN]


def test_explicit_chromium_channel_uses_bundled_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "pw-cache"
    _bundled_chromium_exe(cache)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(
        doctor, "_chrome_candidates", lambda *, env=None: [tmp_path / "missing-chrome"]
    )
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": "chromium"})

    assert any(item.level == OK and "Bundled Chromium found" in item.message for item in findings)
    assert any(item.level == OK and "startup check passed" in item.message for item in findings)
    assert not [item for item in findings if item.level == WARN]


def test_browser_findings_honours_chrome_path_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome = _executable_file(_chrome_exe_path(tmp_path, "custom-chrome"))
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings({"FP_AUTH_CHROME_PATH": str(chrome)})

    assert any(
        item.level == OK and item.check == "browser" and str(chrome) in item.message
        for item in findings
    )


@pytest.mark.parametrize("env_name", ["FP_AUTH_CHROME_PATH", "CHROME_PATH"])
def test_browser_findings_broken_override_warns_and_falls_back_to_system_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    override = _non_executable_file(tmp_path / "configured-chrome")
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))
    probed: list[Path] = []

    def fake_probe(executable: Path) -> bool:
        probed.append(Path(executable))
        return True

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [override, system_chrome])
    monkeypatch.setattr(doctor, "_probe_browser_executable", fake_probe)

    findings = doctor._browser_findings({env_name: str(override)})

    assert probed == [system_chrome]
    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert warnings
    assert any(
        "not executable" in item.message
        and "ignored" in item.message
        and "runtime falls back to" in item.message
        and str(override) in item.message
        for item in warnings
    )
    assert any(
        item.level == OK
        and item.check == "browser"
        and "Chrome-compatible browser found" in item.message
        and str(system_chrome) in item.message
        for item in findings
    )
    assert not any(item.level == OK and str(override) in item.message for item in findings)


@pytest.mark.parametrize("env_name", ["FP_AUTH_CHROME_PATH", "CHROME_PATH"])
def test_browser_findings_valid_override_is_probed_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    override = _executable_file(_chrome_exe_path(tmp_path, "override-chrome"))
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))
    probed: list[Path] = []

    def fake_probe(executable: Path) -> bool:
        probed.append(Path(executable))
        return True

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [override, system_chrome])
    monkeypatch.setattr(doctor, "_probe_browser_executable", fake_probe)

    findings = doctor._browser_findings({env_name: str(override)})

    assert probed == [override]
    assert not [item for item in findings if item.level == WARN]
    assert any(
        item.level == OK
        and item.check == "browser"
        and "Chrome-compatible browser found" in item.message
        and str(override) in item.message
        for item in findings
    )
    assert not any(str(system_chrome) in item.message for item in findings)


@pytest.mark.parametrize("env_name", ["FP_AUTH_CHROME_PATH", "CHROME_PATH"])
def test_browser_findings_missing_override_warns_and_falls_back_to_system_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    override = tmp_path / "missing-chrome"
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))
    probed: list[Path] = []

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: tmp_path / "cache")
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [override, system_chrome])
    monkeypatch.setattr(
        doctor, "_probe_browser_executable", lambda executable: probed.append(executable) or True
    )

    findings = doctor._browser_findings({env_name: str(override)})

    assert probed == [system_chrome]
    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert any("did not" in item.message or "not found" in item.message for item in warnings)
    assert any(
        "ignored" in item.message
        and "runtime falls back to" in item.message
        and str(override) in item.message
        for item in warnings
    )
    assert any(
        item.level == OK
        and item.check == "browser"
        and "Chrome-compatible browser found" in item.message
        and str(system_chrome) in item.message
        for item in findings
    )
    assert not any(item.level == OK and str(override) in item.message for item in findings)


def test_browser_findings_honours_playwright_cache_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "custom-cache"
    _bundled_chromium_exe(cache, "chromium-9999")
    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_probe_browser_executable", lambda executable: True)

    findings = doctor._browser_findings(
        {
            "FP_AUTH_BROWSER_CHANNEL": "chromium",
            "PLAYWRIGHT_BROWSERS_PATH": str(cache),
        }
    )

    assert any(
        item.level == OK and item.check == "browser" and str(cache) in item.message
        for item in findings
    )


def test_auth_store_skips_providers_disabled_in_config(tmp_path: Path) -> None:
    providers_path = _write_multi_store_providers(tmp_path, arena_enabled=False)
    _setup(tmp_path, extra={"FP_PROVIDERS_FILE": str(providers_path)})

    findings = _run(tmp_path)
    messages = _messages(findings)

    assert "arena: no token" not in messages
    assert any(
        item.level == OK and item.check == "auth-store" and item.message.startswith("deepseek:")
        for item in findings
    )


def test_auth_store_reports_enabled_arena_without_cookies(tmp_path: Path) -> None:
    providers_path = _write_multi_store_providers(tmp_path, arena_enabled=True)
    _setup(tmp_path, extra={"FP_PROVIDERS_FILE": str(providers_path)})

    findings = _run(tmp_path)

    assert "arena: no token" in _messages(findings, WARN)


def test_auth_store_reports_all_providers_when_config_is_invalid(tmp_path: Path) -> None:
    _setup(tmp_path)
    (tmp_path / "config" / "providers.json").write_text("{not-json", encoding="utf-8")

    findings = _run(tmp_path)

    assert "arena: no token" in _messages(findings, WARN)


def test_invalid_providers_config_is_error(tmp_path: Path) -> None:
    _setup(tmp_path, providers=False)
    bad = tmp_path / "config" / "providers.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not-json", encoding="utf-8")
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "providers"]
    assert errors
    assert "invalid" in errors[0].message.lower()


def test_non_utf8_env_file_is_graceful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path)
    (tmp_path / ".env").write_bytes(b"FP_API_KEYS=key-\xff\n")
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out
    assert "Traceback" not in output
    data = json.loads(output)
    assert code == 1
    errors = [
        item for item in data["findings"] if item["level"] == ERROR and item["check"] == "settings"
    ]
    assert errors
    assert "UTF-8" in errors[0]["message"]


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0,
    reason="root can read files with mode 000",
)
@requires_posix
def test_unreadable_env_file_is_graceful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env_path = _setup(tmp_path)
    env_path.chmod(0o000)
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out
    assert "Traceback" not in output
    data = json.loads(output)
    assert code == 1
    errors = [
        item for item in data["findings"] if item["level"] == ERROR and item["check"] == "settings"
    ]
    assert errors
    assert "Permission denied" in errors[0]["message"]


def test_non_utf8_providers_config_is_graceful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path)
    (tmp_path / "config" / "providers.json").write_bytes(b'{"version": 1, "providers": [\xff]}')
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out
    assert "Traceback" not in output
    data = json.loads(output)
    assert code == 1
    errors = [
        item for item in data["findings"] if item["level"] == ERROR and item["check"] == "providers"
    ]
    assert errors
    assert "UTF-8" in errors[0]["message"]


def _client_for(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=1.0,
        follow_redirects=False,
        trust_env=False,
    )


def test_gateway_down_warns_and_reports_free_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    monkeypatch.setattr(doctor, "_port_is_free", lambda host, port: True)
    findings = run_checks(include_network=True, cwd=tmp_path)
    warnings = _messages(findings, WARN)
    assert "not reachable" in warnings
    assert "uv run freeproxy" in warnings
    assert any(item.level == OK and "Port 18080 is free" in item.message for item in findings)
    assert not [item for item in findings if item.level == ERROR]


def test_gateway_up_reports_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/v1/models":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            return httpx.Response(200, json={"object": "list", "data": [{"id": "auto"}]})
        return httpx.Response(404)

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)
    assert not [item for item in findings if item.level == ERROR]
    assert any(item.level == OK and "1 model(s)" in item.message for item in findings)


def test_gateway_non_loopback_http_models_requires_allow_insecure_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"FP_HOST": "192.0.2.10"})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        raise AssertionError(f"unexpected request {request.url.path}")

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)

    assert "/v1/models" not in seen
    warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "gateway" and "/v1/models" in item.message
    ]
    assert warnings
    assert "allow-insecure-http" in (warnings[0].hint or "")
    assert not [item for item in findings if item.level == ERROR]
    assert KEY not in _messages(findings)


def test_gateway_non_loopback_http_models_with_flag_sends_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, extra={"FP_HOST": "192.0.2.10"})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/v1/models":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected request {request.url.path}")

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path, allow_insecure_http=True)

    assert "/v1/models" in seen
    assert any(item.level == OK and "1 model(s)" in item.message for item in findings)
    assert not [item for item in findings if item.level == ERROR]
    assert KEY not in _messages(findings)


def test_gateway_loopback_http_warning_does_not_change_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        raise AssertionError(f"unexpected request {request.url.path}")

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)

    gateway = [item for item in findings if item.check == "gateway"]
    assert len(gateway) == 3
    assert not any("plaintext HTTP" in item.message for item in gateway)
    assert any(item.level == OK and "1 model(s)" in item.message for item in gateway)
    assert not [item for item in findings if item.level == ERROR]


def test_doctor_accepts_allow_insecure_http_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network", "--allow-insecure-http"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["error"] == 0


def test_lowercase_env_resolves_bind_and_client_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    providers = _write_providers(tmp_path)
    _write_store(tmp_path)
    (tmp_path / ".env").write_text(
        f"fp_api_keys={KEY}\n"
        f"fp_admin_api_key={ADMIN}\n"
        f"fp_providers_file={providers}\n"
        f"fp_auth_store_path={tmp_path / 'secrets' / 'tokens.json'}\n"
        "fp_host=127.0.0.1\n"
        "fp_port=18080\n",
        encoding="utf-8",
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        if request.url.path == "/v1/models":
            assert request.headers["authorization"] == f"Bearer {KEY}"
            return httpx.Response(200, json={"object": "list", "data": [{"id": "auto"}]})
        return httpx.Response(404)

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)

    assert not [item for item in findings if item.level == ERROR]
    assert seen and seen[0].startswith("http://127.0.0.1:18080/health")
    assert any(item.level == OK and "1 model(s)" in item.message for item in findings)


def test_gateway_401_on_models_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "gateway"]
    assert errors
    hint = errors[0].hint or ""
    assert "FP_API_KEYS" in hint
    assert "another checkout" in hint
    assert "stale gateway" in hint


def test_readyz_503_warns_with_secret_free_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(
                503,
                json={
                    "status": "not_ready",
                    "providers": {"deepseek": {"ok": False}, "qwen": {"ok": True}},
                },
            )
        return httpx.Response(
            200,
            json={"object": "list", "data": []},
        )

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)
    warnings = _messages(findings, WARN)
    assert "GET /readyz -> 503" in warnings
    assert "not ready: deepseek" in warnings
    assert not [item for item in findings if item.level == ERROR]


def test_json_shape_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)
    code = main(["--json", "--no-network"])
    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert isinstance(output["findings"], list)
    assert set(output["summary"]) == {"ok", "warn", "error"}
    assert output["summary"]["error"] == 0
    assert all("repairable" not in item for item in output["findings"])

    (tmp_path / "config" / "providers.json").write_text("{not-json", encoding="utf-8")
    code = main(["--json", "--no-network"])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert output["summary"]["error"] >= 1


def test_invalid_port_is_error_without_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path, extra={"FP_PORT": "99999"})

    findings = run_checks(include_network=True, cwd=tmp_path)
    errors = [item for item in findings if item.level == ERROR and "FP_PORT" in item.message]
    assert errors
    assert not [item for item in findings if item.check == "gateway"]

    monkeypatch.chdir(tmp_path)
    code = main(["--json"])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert output["summary"]["error"] >= 1
    assert any("FP_PORT" in item["message"] for item in output["findings"])


@pytest.mark.parametrize(
    "host",
    ["x:y", "http://127.0.0.1", "127.0.0.1:8080", "127.0.0.1/path", "host/path"],
)
def test_invalid_host_is_error_without_traceback(
    tmp_path: Path, host: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path, extra={"FP_HOST": host})

    findings = run_checks(include_network=True, cwd=tmp_path)
    errors = [item for item in findings if item.level == ERROR and "FP_HOST" in item.message]
    assert errors
    assert not [item for item in findings if item.check == "gateway"]

    monkeypatch.chdir(tmp_path)
    code = main(["--json"])
    output = json.loads(capsys.readouterr().out)
    assert code == 1
    assert any("FP_HOST" in item["message"] for item in output["findings"])


class _BusySocket:
    """Stand-in socket whose bind always reports the port as taken."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        pass

    def __enter__(self) -> _BusySocket:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def setsockopt(self, *args: object, **kwargs: object) -> None:
        pass

    def bind(self, address: object) -> None:
        raise OSError("address already in use")


def test_bind_target_validation_accepts_ipv6_brackets_and_wildcards() -> None:
    assert doctor._clean_host("[::1]") == ("[::1]", None)
    assert doctor._clean_host("0.0.0.0") == ("0.0.0.0", None)
    assert doctor._clean_host("")[0] is None
    assert doctor._clean_port("18080") == (18080, None)
    assert doctor._clean_port("0")[0] is None
    assert doctor._clean_port("abc")[0] is None


@pytest.mark.parametrize(
    "host",
    ["::1", "fe80::1", "2001:db8::1", "::", "0.0.0.0", "*", "localhost"],
)
def test_clean_host_accepts_ip_literals_and_hostnames(host: str) -> None:
    assert doctor._clean_host(host) == (host, None)


@pytest.mark.parametrize(
    "host",
    ["x:y", "127.0.0.1:8080", "http://127.0.0.1", "host/path", "[not-an-ip]"],
)
def test_clean_host_rejects_urls_paths_and_ports(host: str) -> None:
    cleaned, error = doctor._clean_host(host)
    assert cleaned is None
    assert error


@pytest.mark.parametrize(
    "host",
    ["::1", "fe80::1", "[::1]", "::", "0.0.0.0", "*", "localhost"],
)
def test_valid_host_produces_no_env_error(tmp_path: Path, host: str) -> None:
    _setup(tmp_path, extra={"FP_HOST": host})
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and "FP_HOST" in item.message]
    assert not errors
    assert any(item.level == OK and "Gateway bind" in item.message for item in findings)


def test_gateway_probe_brackets_bare_ipv6(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, extra={"FP_HOST": "::1"})
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/readyz":
            return httpx.Response(200, json={"status": "ready", "providers": {}})
        return httpx.Response(200, json={"object": "list", "data": []})

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    findings = run_checks(include_network=True, cwd=tmp_path)
    assert seen
    assert seen[0].startswith("http://[::1]:18080/health")
    assert not [item for item in findings if item.level == ERROR]


def test_busy_port_warns_without_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    monkeypatch.setattr(doctor, "_new_client", lambda: _client_for(handler))
    monkeypatch.setattr(doctor.socket, "socket", _BusySocket)
    findings = run_checks(include_network=True, cwd=tmp_path)
    warnings = _messages(findings, WARN)
    assert "already in use" in warnings
    assert not [item for item in findings if item.level == ERROR]


def test_port_is_free_detects_real_loopback_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        assert doctor._port_is_free("127.0.0.1", port) is False
    assert doctor._port_is_free("127.0.0.1", port) is True


@pytest.mark.parametrize("host", ["127.0.0.1\x00", "::1\x00"])
def test_port_is_free_rejects_embedded_nul(host: str) -> None:
    assert doctor._port_is_free(host, 8080) is False


def test_missing_auth_store_emits_single_warn(tmp_path: Path) -> None:
    _setup(tmp_path, store=False)
    findings = _run(tmp_path)
    store_findings = [item for item in findings if item.check == "auth-store"]
    assert len(store_findings) == 1
    assert store_findings[0].level == WARN
    assert "Auth store not found" in store_findings[0].message
    assert not [item for item in findings if "no token" in item.message]
    assert not [item for item in findings if "no usable token" in item.message]


def test_invalid_auth_store_json_warns_once(tmp_path: Path) -> None:
    _setup(tmp_path, store=False)
    path = tmp_path / "secrets" / "tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")

    findings = _run(tmp_path)
    store_findings = [item for item in findings if item.check == "auth-store"]
    assert len(store_findings) == 1
    assert store_findings[0].level == WARN
    assert "not readable" in store_findings[0].message
    assert not [item for item in findings if item.level == ERROR]


@pytest.mark.parametrize("expires_at", [1_700_000_000_000, 10**20, float("inf"), float("nan")])
def test_implausible_expiry_is_reported_as_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    expires_at: int | float,
) -> None:
    _setup(tmp_path, store=False)
    _write_store(tmp_path, expires_at=expires_at)
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])

    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err
    data = json.loads(captured.out)
    store_findings = [item for item in data["findings"] if item["check"] == "auth-store"]
    assert any("expiry unknown" in item["message"] for item in store_findings)
    assert code == 0


def test_non_utf8_auth_store_is_graceful(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path, store=False)
    path = tmp_path / "secrets" / "tokens.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'{"providers": {"deepseek": {"token": "\xff"}}}')
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out
    assert "Traceback" not in output
    data = json.loads(output)
    store_findings = [item for item in data["findings"] if item["check"] == "auth-store"]
    assert len(store_findings) == 1
    assert store_findings[0]["level"] == WARN
    assert "not readable" in store_findings[0]["message"]
    assert code == 0


def test_parent_env_outside_repo_root_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("FP_API_KEYS=parent-key-0123456789abcdef\n", encoding="utf-8")
    child = home / "project"
    child.mkdir()

    providers_path = _write_providers(tmp_path)
    monkeypatch.setenv("FP_API_KEYS", KEY)
    monkeypatch.setenv("FP_ADMIN_API_KEY", ADMIN)
    monkeypatch.setenv("FP_PROVIDERS_FILE", str(providers_path))
    monkeypatch.setenv("FP_AUTH_STORE_PATH", str(tmp_path / "secrets" / "tokens.json"))
    _write_store(tmp_path)

    findings = _run(child)
    messages = _messages(findings)
    assert str(home / ".env") not in messages
    assert "No .env in" in messages


def test_cli_no_network_skips_gateway_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup(tmp_path)
    monkeypatch.chdir(tmp_path)
    code = main(["--json", "--no-network"])
    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert not [item for item in output["findings"] if item["check"] == "gateway"]


def test_settings_error_keeps_actionable_hint(tmp_path: Path) -> None:
    _setup(tmp_path, api_keys="")
    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "settings"]
    assert errors
    message = errors[0].message
    assert "FP_API_KEYS" in message
    assert "Generate one" in message
    assert "token_urlsafe" in message


def test_output_never_contains_secret_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_key = "client-secret-sentinel-0123456789"
    secret_admin = "admin-secret-sentinel-0123456789"
    secret_giga = "giga-secret-sentinel"
    secret_token = "token-secret-sentinel-0123456789"
    _setup(tmp_path, api_keys=secret_key, admin_key=secret_admin)
    _write_store(tmp_path, token=secret_token)
    monkeypatch.setenv("GIGA_AUTH_KEY", secret_giga)
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out
    assert code == 1  # missing GIGA_CA_BUNDLE is an ERROR
    for secret in (secret_key, secret_admin, secret_giga, secret_token, "cookie-secret-value"):
        assert secret not in output


def test_egress_mode_without_urls_is_error(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_PROXY_MODE": "egress"})

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]

    assert errors
    assert "FP_PROXY_MODE=egress" in errors[0].message
    assert "FP_PROXY_URLS is empty" in errors[0].message


def test_egress_invalid_url_is_error_without_credentials(tmp_path: Path) -> None:
    secret_user = "egress-user-sentinel"
    secret_pass = "egress-pass-sentinel"
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": f"http://{secret_user}:{secret_pass}@proxy.example:8080/path",
        },
    )

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]
    messages = _messages(findings)

    assert errors
    assert "proxy entry 1" in errors[0].message
    assert secret_user not in messages
    assert secret_pass not in messages


def test_egress_private_literal_requires_allow_private(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]

    assert errors
    assert "private or local" in errors[0].message


def test_egress_private_literal_allowed_when_configured(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
            "FP_PROXY_ALLOW_PRIVATE": "true",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)

    assert not [item for item in findings if item.level == ERROR and item.check == "egress"]


def test_egress_raw_fallback_env_keys_are_case_insensitive(tmp_path: Path) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = doctor._Context(
        cwd=tmp_path,
        raw={
            "fp_proxy_mode": "egress",
            "fp_proxy_urls": "http://127.0.0.1:3128",
            "fp_proxy_allow_private": "true",
            "fp_providers_file": str(providers_path),
        },
        env_file=None,
        settings=None,
    )

    findings = doctor._egress_findings(ctx)

    assert not [item for item in findings if item.level == ERROR and item.check == "egress"]


def test_egress_raw_fallback_private_flag_still_defaults_to_false(tmp_path: Path) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = doctor._Context(
        cwd=tmp_path,
        raw={
            "fp_proxy_mode": "egress",
            "fp_proxy_urls": "http://127.0.0.1:3128",
            "fp_providers_file": str(providers_path),
        },
        env_file=None,
        settings=None,
    )

    findings = doctor._egress_findings(ctx)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]

    assert errors
    assert "private or local" in errors[0].message


def test_egress_mode_without_opt_in_warns_pool_unused(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )

    findings = _run(tmp_path)
    warnings = [item for item in findings if item.level == WARN and item.check == "egress"]
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]

    assert warnings
    assert "unused" in warnings[0].message
    assert not errors


def test_egress_opt_in_with_mode_off_warns_ignored(tmp_path: Path) -> None:
    _setup(tmp_path)
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    warnings = [item for item in findings if item.level == WARN and item.check == "egress"]

    assert warnings
    assert "ignored" in warnings[0].message


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_egress_browser_direct_warns_for_browser_natives(tmp_path: Path, native: str) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=native,
        egress_proxy=True,
        egress_browser=False,
    )

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]
    browser_warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_browser" in item.message
    ]

    assert not errors
    assert browser_warnings
    assert "browser traffic stays direct" in browser_warnings[0].message
    assert native in browser_warnings[0].message
    assert 'Set "egress_browser": true' in browser_warnings[0].hint


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_egress_browser_opt_in_has_no_direct_warning(tmp_path: Path, native: str) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=native,
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]
    browser_warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_browser" in item.message
    ]

    assert not errors
    assert not browser_warnings


@pytest.mark.parametrize("native", ["qwen", "arena"])
def test_egress_auth_direct_warns_for_browser_egress(tmp_path: Path, native: str) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=native,
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert warnings
    assert native in warnings[0].message
    assert "freeproxy-auth" in (warnings[0].hint or "")
    assert "freeproxy-verify has no such flag" in (warnings[0].hint or "")
    assert "egress_auth" not in warnings[0].message
    assert "egress_auth" not in (warnings[0].hint or "")


@pytest.mark.parametrize("native", ["glm", "deepseek"])
def test_egress_auth_direct_warns_for_http_natives(tmp_path: Path, native: str) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(tmp_path, native=native, egress_proxy=True)

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert warnings
    assert native in warnings[0].message


@pytest.mark.parametrize(
    ("native", "egress_browser"),
    [("qwen", True), ("glm", False)],
)
def test_egress_auth_direct_warns_in_all_mode(
    tmp_path: Path, native: str, egress_browser: bool
) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "all",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=native,
        egress_proxy=True,
        egress_browser=egress_browser,
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert warnings
    assert native in warnings[0].message


def test_egress_auth_direct_warning_uses_custom_provider_id(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native="qwen",
        provider_id="qwen-main",
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert warnings
    assert "qwen-main" in warnings[0].message


@pytest.mark.parametrize("native", ["glm", "deepseek"])
def test_egress_auth_direct_warning_absent_for_disabled_http_native(
    tmp_path: Path, native: str
) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(tmp_path, native=native, enabled=False, egress_proxy=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings


def test_egress_auth_direct_warning_absent_without_proxy_urls(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_PROXY_MODE": "egress"})
    _write_providers(tmp_path, native="qwen", egress_proxy=True, egress_browser=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings
    assert any(
        item.level == ERROR and item.check == "egress" and "FP_PROXY_URLS is empty" in item.message
        for item in findings
    )


def test_egress_auth_direct_warning_absent_for_socks_only_qwen_browser(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "socks5://proxy.example:1080",
        },
    )
    _write_providers(tmp_path, native="qwen", egress_proxy=True, egress_browser=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings
    assert any(
        item.level == ERROR and item.check == "egress" and "no http(s) proxy" in item.message
        for item in findings
    )


def test_egress_auth_direct_warning_present_for_socks_only_glm(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "socks5://proxy.example:1080",
        },
    )
    _write_providers(tmp_path, native="glm", egress_proxy=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert auth_warnings
    assert "glm" in auth_warnings[0].message


def test_egress_auth_direct_warning_absent_for_region_mismatch(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "us"}',
        },
    )
    _write_providers(
        tmp_path,
        native="qwen",
        egress_proxy=True,
        egress_browser=True,
        egress_region="eu",
    )

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings
    assert any(
        item.level == ERROR and item.check == "egress" and "requires egress region" in item.message
        for item in findings
    )


def test_egress_auth_direct_warning_absent_for_invalid_regions(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": "{not-json",
        },
    )
    _write_providers(tmp_path, native="glm", egress_proxy=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings
    assert any(
        item.level == ERROR
        and item.check == "egress"
        and "FP_PROXY_REGIONS is invalid" in item.message
        for item in findings
    )


def test_egress_auth_direct_warning_absent_when_pool_off(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "off",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(tmp_path, native="qwen", egress_proxy=True, egress_browser=True)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]

    assert not auth_warnings


def test_egress_auth_direct_warning_skips_qwen_without_browser_egress(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(tmp_path, native="qwen", egress_proxy=True, egress_browser=False)

    findings = _run(tmp_path)
    auth_warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "auth and verification stay direct" in item.message
    ]
    browser_warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_browser" in item.message
    ]

    assert not auth_warnings
    assert browser_warnings


def test_egress_private_url_with_mode_off_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "off",
            "FP_PROXY_URLS": "http://127.0.0.1:3128",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]
    warnings = [item for item in findings if item.level == WARN and item.check == "egress"]

    assert not errors
    assert any("ignored" in item.message for item in warnings)


def test_giga_egress_with_mode_off_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "off",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "GIGA_VERIFY_SSL": "false",
        },
    )
    _write_providers(tmp_path, native="giga", egress_proxy=True)

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]
    warnings = [item for item in findings if item.level == WARN and item.check == "egress"]

    assert not errors
    assert any("ignored" in item.message for item in warnings)


def test_giga_egress_opt_in_with_tls_verification_disabled_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "GIGA_VERIFY_SSL": "false",
        },
    )
    _write_providers(tmp_path, native="giga", egress_proxy=True)

    findings = _run(tmp_path)
    errors = [item for item in findings if item.level == ERROR and item.check == "egress"]

    assert errors
    assert "GIGA_VERIFY_SSL" in errors[0].message


def test_egress_output_never_contains_proxy_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_user = "egress-user-sentinel"
    secret_pass = "egress-pass-sentinel"
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": f"http://{secret_user}:{secret_pass}@proxy.example:8080",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)
    monkeypatch.chdir(tmp_path)

    code = main(["--json", "--no-network"])
    output = capsys.readouterr().out

    assert code == 0
    assert secret_user not in output
    assert secret_pass not in output
    assert "proxy.example" not in output
    assert "1 valid proxy URL" in output


def test_egress_allowlist_missing_generic_host_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=None,
        base_url="https://glm.test/v1",
        egress_proxy=True,
        egress_allow_hosts=["other.test"],
    )

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "egress_allow_hosts" in item.message
    ]

    assert errors
    assert "base_url" in errors[0].message
    assert "glm.test" in errors[0].message
    assert "fail closed" in errors[0].message
    assert "config/providers.json" in (errors[0].hint or "")
    assert "null" in (errors[0].hint or "")


def test_egress_allowlist_covering_generic_hosts_has_no_finding(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "all",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=None,
        base_url="https://glm.test/v1",
        egress_proxy=True,
        egress_allow_hosts=["glm.test"],
    )

    findings = _run(tmp_path)
    allowlist_findings = [
        item for item in findings if item.check == "egress" and "egress_allow_hosts" in item.message
    ]

    assert allowlist_findings == []


def test_egress_allowlist_missing_control_host_warns_in_egress_mode(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=None,
        base_url="https://glm.test/v1",
        egress_proxy=True,
        egress_allow_hosts=["other.test"],
    )

    findings = _run(tmp_path)
    control_findings = [
        item
        for item in findings
        if item.check == "egress"
        and "egress_allow_hosts" in item.message
        and "models_url" in item.message
    ]

    assert control_findings
    assert control_findings[0].level == WARN
    assert "all mode" in (control_findings[0].hint or "")


def test_egress_allowlist_native_provider_warns_unverifiable(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native="deepseek",
        egress_proxy=True,
        egress_allow_hosts=["chat.deepseek.com"],
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_allow_hosts" in item.message
    ]

    assert warnings
    assert "native provider" in warnings[0].message
    assert "real upstream host" in warnings[0].message


@pytest.mark.parametrize(
    ("mode", "needle"),
    [
        ("egress", "no effect"),
        ("all", "only to catalog HTTP"),
    ],
)
def test_egress_allowlist_arena_warns_about_partial_coverage(
    tmp_path: Path,
    mode: str,
    needle: str,
) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": mode,
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native="arena",
        egress_proxy=True,
        egress_allow_hosts=["arena.ai"],
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN
        and item.check == "egress"
        and "egress_allow_hosts" in item.message
        and "Arena" in item.message
    ]

    assert warnings
    assert needle in warnings[0].message
    assert "ACL" in (warnings[0].hint or "")


def test_egress_regions_unknown_key_is_error_without_secrets(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://other.example:8080": "eu"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "FP_PROXY_REGIONS" in item.message
    ]

    assert errors
    assert "unknown proxy" in errors[0].message
    assert "credentials" not in errors[0].message


def test_egress_regions_reject_credentials_in_key(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://alice:topsecret@proxy.example:8080": "eu"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "FP_PROXY_REGIONS" in item.message
    ]

    assert errors
    assert "credentials" in errors[0].message
    assert "topsecret" not in errors[0].message
    assert "alice" not in errors[0].message


def test_egress_regions_invalid_tag_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "eu west"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "FP_PROXY_REGIONS" in item.message
    ]

    assert errors
    assert "proxy regions entry 1" in errors[0].message


def test_egress_regions_valid_mapping_has_no_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "EU"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True, egress_region="eu")

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "region" in item.message.lower()
    ]
    assert any(
        item.level == OK and item.check == "egress" and "FP_PROXY_REGIONS" in item.message
        for item in findings
    )


def test_egress_provider_region_without_endpoint_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "us"}',
        },
    )
    _write_providers(tmp_path, egress_proxy=True, egress_region="eu")

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "requires egress region 'eu'" in item.message
    ]

    assert errors
    assert "cross-region" in (errors[0].hint or "")


def test_egress_provider_region_with_mode_off_is_not_error(tmp_path: Path) -> None:
    _setup(tmp_path, extra={"FP_PROXY_MODE": "off"})
    _write_providers(tmp_path, egress_proxy=True, egress_region="eu")

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "requires egress region" in item.message
    ]


def test_egress_disabled_provider_missing_region_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "us"}',
        },
    )
    _write_providers(
        tmp_path,
        enabled=False,
        egress_proxy=True,
        egress_region="eu",
    )

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "requires egress region" in item.message
    ]


@pytest.mark.parametrize(
    ("mode", "needle"),
    [
        ("egress", "no effect"),
        ("all", "only to Arena catalog HTTP"),
    ],
)
def test_egress_region_arena_without_browser_warns(
    tmp_path: Path,
    mode: str,
    needle: str,
) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": mode,
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "eu"}',
        },
    )
    _write_providers(
        tmp_path,
        native="arena",
        egress_proxy=True,
        egress_browser=False,
        egress_region="eu",
    )

    findings = _run(tmp_path)
    warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_region" in item.message
    ]

    assert warnings
    assert needle in warnings[0].message
    assert "egress_browser=true" in (warnings[0].hint or "")


def test_egress_region_arena_with_browser_has_no_region_warning(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "all",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_REGIONS": '{"http://proxy.example:8080": "eu"}',
        },
    )
    _write_providers(
        tmp_path,
        native="arena",
        egress_proxy=True,
        egress_browser=True,
        egress_region="eu",
    )

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "egress_region" in item.message
    ]


def test_egress_browser_with_socks_only_pool_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "socks5://socks.proxy:1080",
        },
    )
    _write_providers(
        tmp_path,
        native="qwen",
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "no http(s) proxy" in item.message
    ]

    assert errors
    assert "intentionally supports only HTTP(S)" in (errors[0].hint or "")
    assert "SOCKSv5" in (errors[0].hint or "")


def test_egress_browser_with_mixed_pool_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "socks5://socks.proxy:1080,http://http.proxy:8080",
        },
    )
    _write_providers(
        tmp_path,
        native="qwen",
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    assert not [
        item for item in findings if item.level == ERROR and "no http(s) proxy" in item.message
    ]


def test_egress_socks_without_browser_egress_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "socks5://socks.proxy:1080",
        },
    )
    _write_providers(tmp_path, egress_proxy=True)

    findings = _run(tmp_path)
    assert not [
        item for item in findings if item.level == ERROR and "no http(s) proxy" in item.message
    ]


def test_egress_browser_socks_only_with_mode_off_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "off",
            "FP_PROXY_URLS": "socks5://socks.proxy:1080",
        },
    )
    _write_providers(
        tmp_path,
        native="qwen",
        egress_proxy=True,
        egress_browser=True,
    )

    findings = _run(tmp_path)
    assert not [
        item for item in findings if item.level == ERROR and "no http(s) proxy" in item.message
    ]


def _egress_ctx(tmp_path: Path, *, raw: dict[str, str], providers_path: Path) -> doctor._Context:
    return doctor._Context(
        cwd=tmp_path,
        raw={**raw, "FP_PROVIDERS_FILE": str(providers_path)},
        env_file=None,
        settings=None,
    )


def test_egress_dns_private_resolution_is_error(tmp_path: Path, monkeypatch) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = _egress_ctx(
        tmp_path,
        raw={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
        providers_path=providers_path,
    )

    def fake_getaddrinfo(host, port, *, type=None):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(doctor.socket, "getaddrinfo", fake_getaddrinfo)

    findings = doctor._egress_findings(ctx, include_network=True)
    errors = [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "resolves to a private" in item.message
    ]

    assert errors
    assert "proxy.example" in errors[0].message
    assert "127.0.0.1" in errors[0].message


def test_egress_dns_private_resolution_allowed_when_opted_in(
    tmp_path: Path,
    monkeypatch,
) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = _egress_ctx(
        tmp_path,
        raw={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "FP_PROXY_ALLOW_PRIVATE": "true",
        },
        providers_path=providers_path,
    )

    def forbidden_getaddrinfo(*args, **kwargs):
        raise AssertionError("DNS must not be checked when private addresses are allowed")

    monkeypatch.setattr(doctor.socket, "getaddrinfo", forbidden_getaddrinfo)

    findings = doctor._egress_findings(ctx, include_network=True)
    assert not [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "resolves to a private" in item.message
    ]


def test_egress_dns_resolution_failure_is_warning(tmp_path: Path, monkeypatch) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = _egress_ctx(
        tmp_path,
        raw={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
        providers_path=providers_path,
    )

    def failing_getaddrinfo(*args, **kwargs):
        raise socket.gaierror("name resolution failed")

    monkeypatch.setattr(doctor.socket, "getaddrinfo", failing_getaddrinfo)

    findings = doctor._egress_findings(ctx, include_network=True)
    warnings = [
        item
        for item in findings
        if item.level == WARN and item.check == "egress" and "could not be resolved" in item.message
    ]

    assert warnings
    assert not [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "resolves to a private" in item.message
    ]


def test_egress_dns_check_is_skipped_without_network(tmp_path: Path, monkeypatch) -> None:
    providers_path = _write_providers(tmp_path, egress_proxy=True)
    ctx = _egress_ctx(
        tmp_path,
        raw={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
        providers_path=providers_path,
    )

    def forbidden_getaddrinfo(*args, **kwargs):
        raise AssertionError("--no-network must not resolve proxy hosts")

    monkeypatch.setattr(doctor.socket, "getaddrinfo", forbidden_getaddrinfo)

    findings = doctor._egress_findings(ctx)
    assert not [
        item
        for item in findings
        if item.level == ERROR
        and item.check == "egress"
        and "could not be resolved" in item.message
    ]


def test_egress_disabled_generic_http_upstream_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        enabled=False,
        native=None,
        base_url="http://glm.test/v1",
        egress_proxy=True,
    )

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "not HTTPS" in item.message
    ]


def test_egress_enabled_generic_http_upstream_is_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
        },
    )
    _write_providers(
        tmp_path,
        native=None,
        base_url="http://glm.test/v1",
        egress_proxy=True,
    )

    findings = _run(tmp_path)
    errors = [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "not HTTPS" in item.message
    ]

    assert errors


def test_egress_disabled_giga_tls_check_is_not_error(tmp_path: Path) -> None:
    _setup(
        tmp_path,
        extra={
            "FP_PROXY_MODE": "egress",
            "FP_PROXY_URLS": "http://proxy.example:8080",
            "GIGA_VERIFY_SSL": "false",
        },
    )
    _write_providers(tmp_path, enabled=False, native="giga", egress_proxy=True)

    findings = _run(tmp_path)
    assert not [
        item
        for item in findings
        if item.level == ERROR and item.check == "egress" and "GIGA_VERIFY_SSL" in item.message
    ]


@pytest.mark.parametrize("channel", ["playwright", "bundled"])
def test_playwright_channel_checks_bundled_chromium_not_system_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    cache = tmp_path / "pw-cache"
    bundled = _bundled_chromium_exe(cache)
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))
    probed: list[Path] = []

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [system_chrome])
    monkeypatch.setattr(
        doctor,
        "_probe_browser_executable",
        lambda executable: probed.append(Path(executable)) or True,
    )

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": channel})

    assert not [item for item in findings if item.level == WARN]
    assert any(item.level == OK and "Bundled Chromium found" in item.message for item in findings)
    assert not any("Chrome-compatible browser found" in item.message for item in findings)
    assert probed == [bundled]


@pytest.mark.parametrize("channel", ["playwright", "bundled"])
def test_playwright_channel_without_bundled_warns_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    cache = tmp_path / "pw-cache"
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [system_chrome])
    monkeypatch.setattr(
        doctor,
        "_probe_browser_executable",
        lambda executable: pytest.fail("must not probe system Chrome"),
    )

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": channel})

    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert warnings
    assert any(
        f"FP_AUTH_BROWSER_CHANNEL={channel}" in item.message and "bundled Chromium" in item.message
        for item in warnings
    )
    assert any("uv run playwright install chromium" in (item.hint or "") for item in warnings)
    assert not any("Chrome-compatible browser found" in item.message for item in findings)


@pytest.mark.parametrize("channel", ["bogus", "electron"])
def test_browser_findings_unknown_channel_warns_allowed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    cache = tmp_path / "pw-cache"
    _bundled_chromium_exe(cache)
    system_chrome = _executable_file(_chrome_exe_path(tmp_path, "system-chrome"))

    monkeypatch.setattr(doctor, "_playwright_available", lambda: True)
    monkeypatch.setattr(doctor, "_playwright_cache_dir", lambda *, env=None: cache)
    monkeypatch.setattr(doctor, "_chrome_candidates", lambda *, env=None: [system_chrome])
    monkeypatch.setattr(
        doctor,
        "_probe_browser_executable",
        lambda executable: pytest.fail("must not probe with an unknown channel"),
    )

    findings = doctor._browser_findings({"FP_AUTH_BROWSER_CHANNEL": channel})

    warnings = [item for item in findings if item.level == WARN and item.check == "browser"]
    assert any(
        "FP_AUTH_BROWSER_CHANNEL" in item.message and channel in item.message for item in warnings
    )
    assert any(
        all(value in item.message for value in ("chrome", "chromium", "playwright", "bundled"))
        for item in warnings
    )
    assert not any("Bundled Chromium found" in item.message for item in findings)
    assert not any("Chrome-compatible browser found" in item.message for item in findings)
