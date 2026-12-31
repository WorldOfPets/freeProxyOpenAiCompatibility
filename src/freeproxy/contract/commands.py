"""Read-only, diagnostics and OpenCode/auth commands for ``freeproxy-ctl``."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import stat
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

from .. import (
    browser_install,
    check,
    doctor,
    logs,
    models,
    opencode,
    opencode_install,
    opencode_launch,
    paths,
    state,
    status,
)
from ..auth.capture import AuthCaptureError, capture
from ..auth.manual import MANUAL_LOGIN_SPECS
from ..auth.paths import AuthPaths
from ..auth.store import AuthStoreError, TokenStore
from ..fslinks import is_link_like
from ..http_safety import InsecureHTTPError, check_http_key_safety, httpx_rejects_url
from ..opencode_plugin import PLUGIN_RELATIVE_PATH
from ..sanitize import safe_path
from ..verification import cli as verification_cli
from ..verification.browser import CaptureOutcome, capture_provider
from ..verification.cli import AdminClient, VerifyCliError
from . import desktop
from .envelope import (
    EXIT_USAGE,
    ContractError,
    ExecutablePath,
    redact_message,
    replace_secrets,
    secret_values,
)
from .runtime import capture_streams, captured_warnings

DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 200
MAX_LOG_LINE_CHARS = 1000
MAX_LOG_TAIL_BYTES = 256 * 1024

OPENCODE_VERSION_TIMEOUT_SECONDS = 5.0
OPENCODE_VERSION_OUTPUT_LIMIT = 4096
_VERSION_RE = re.compile(r"(?P<version>v?\d+\.\d+(?:\.\d+)?(?:[-+][0-9A-Za-z.-]{1,32})?)")
_VERSION_PROBE_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
    }
)


def _insecure_http_error(exc: InsecureHTTPError) -> ContractError:
    return ContractError(
        "insecure_http",
        str(exc),
        hint=(
            "Use an https:// gateway URL or pass --allow-insecure-http to send the "
            "API key over plaintext HTTP."
        ),
        exit_code=EXIT_USAGE,
    )


def _safe_auth_data(auth: dict[str, Any]) -> dict[str, Any]:
    safe = dict(auth)
    if safe.get("store") is not None:
        safe["store"] = safe_path(str(safe["store"]))
    giga = safe.get("gigachat")
    if isinstance(giga, dict):
        giga_copy = dict(giga)
        if giga_copy.get("ca_bundle_path") is not None:
            giga_copy["ca_bundle_path"] = safe_path(str(giga_copy["ca_bundle_path"]))
        safe["gigachat"] = giga_copy
    return safe


def _status_warning(root: Path, *, allow_insecure_http: bool) -> str | None:
    process_env, file_values, _error = status.read_sources(root)
    raw = {**file_values, **process_env}
    env_file = root / ".env"
    settings, _settings_error = status.load_settings(env_file if env_file.is_file() else None)
    host, port = status.host_port(settings, raw)
    target_url = status.gateway_base(host, port)
    has_secret = bool(status.admin_key(settings, raw) or status.client_key(settings, raw))
    try:
        return check_http_key_safety(
            target_url,
            has_secret=has_secret,
            allow_insecure_http=allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        if httpx_rejects_url(target_url):
            return None
        raise _insecure_http_error(exc) from None


def _settings_error(exc: desktop.SettingsError) -> ContractError:
    return ContractError("settings_error", exc.message, hint=exc.hint)


def _settings_payload(data: dict[str, Any]) -> dict[str, Any]:
    settings_data = dict(data)
    opencode_path = settings_data.get("opencode_path")
    if isinstance(opencode_path, str):
        settings_data["opencode_path"] = ExecutablePath(opencode_path)
    return {"path": safe_path(desktop.settings_path()), "settings": settings_data}


def settings_get_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = desktop.load_settings()
    except desktop.SettingsError as exc:
        raise _settings_error(exc) from None
    return _settings_payload(data), []


def settings_set_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    changes: dict[str, Any] = {}
    if hasattr(args, "wizard_completed"):
        changes["wizard_completed"] = args.wizard_completed
    if hasattr(args, "wizard_step"):
        changes["wizard_step"] = args.wizard_step
    if hasattr(args, "default_provider"):
        raw_provider = args.default_provider
        changes["default_provider"] = None if raw_provider == "null" else raw_provider
    if hasattr(args, "opencode_path"):
        raw_path = args.opencode_path
        changes["opencode_path"] = None if raw_path == "null" else raw_path
    try:
        data = desktop.update_settings(changes)
    except desktop.SettingsError as exc:
        raise _settings_error(exc) from None
    return _settings_payload(data), []


def wizard_state_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    with capture_streams() as (_out, err):
        try:
            data = desktop.wizard_state(paths.working_dir().resolve())
        except desktop.SettingsError as exc:
            raise _settings_error(exc) from None
    secrets = secret_values()
    return data, captured_warnings(err, secrets=secrets)


def status_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    root = paths.working_dir().resolve()
    endpoint_warning: str | None = None
    with capture_streams() as (_out, err):
        if not bool(args.no_network):
            endpoint_warning = _status_warning(
                root, allow_insecure_http=bool(args.allow_insecure_http)
            )
        data = status.collect(include_network=not bool(args.no_network), cwd=root)
        auth = data.get("auth")
        if isinstance(auth, dict):
            data["auth"] = _safe_auth_data(auth)
        config = data.get("config")
        if isinstance(config, dict) and config.get("providers_file"):
            data["config"] = {
                **config,
                "providers_file": safe_path(str(config["providers_file"])),
            }
    secrets = secret_values()
    if endpoint_warning:
        warnings.append(redact_message(endpoint_warning, secrets, limit=1000))
    warnings.extend(captured_warnings(err, secrets=secrets))
    return data, warnings


def doctor_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    with capture_streams() as (_out, err):
        findings = doctor.run_checks(
            include_network=not bool(args.no_network),
            cwd=paths.working_dir().resolve(),
            allow_insecure_http=bool(args.allow_insecure_http),
        )
        payload = doctor.payload(findings)
    secrets = secret_values()
    return payload, captured_warnings(err, secrets=secrets)


def _check_target(args: argparse.Namespace) -> tuple[str, str, str | None]:
    cwd = paths.working_dir().resolve()
    env_file = cwd / ".env"
    raw, env_error = status.read_env(cwd)
    settings, settings_error = status.load_settings(env_file if env_file.is_file() else None)
    if args.base_url:
        base_url = str(args.base_url)
    elif settings is not None:
        base_url = status.gateway_base(settings.host, settings.port)
    else:
        host, port = status.host_port(None, raw)
        base_url = status.gateway_base(host, port)
    return base_url, status.client_key(settings, raw), env_error or settings_error


def check_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    with capture_streams() as (_out, err):
        base_url, api_key, settings_error = _check_target(args)
        try:
            warning = check_http_key_safety(
                base_url,
                has_secret=bool(api_key.strip()),
                allow_insecure_http=bool(args.allow_insecure_http),
            )
        except InsecureHTTPError as exc:
            if httpx_rejects_url(base_url):
                raise ContractError(
                    "invalid_gateway_url",
                    "invalid gateway URL",
                    hint="Check FP_HOST/FP_PORT or pass --base-url.",
                ) from None
            raise _insecure_http_error(exc) from None
        try:
            report = check.run_checks(
                base_url,
                api_key,
                model=str(args.model),
                include_chat=not bool(args.no_chat),
                timeout=float(args.timeout),
            )
        except httpx.InvalidURL:
            raise ContractError(
                "invalid_gateway_url",
                "invalid gateway URL",
                hint="Check FP_HOST/FP_PORT or pass --base-url.",
            ) from None
        report.settings_error = settings_error
        payload = report.as_dict()
    secrets = secret_values()
    if warning:
        warnings.append(redact_message(warning, secrets, limit=1000))
    warnings.extend(captured_warnings(err, secrets=secrets))
    return payload, warnings


def models_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    with capture_streams() as (_out, err):
        try:
            data = models.collect(
                include_network=not bool(args.no_network),
                cwd=paths.working_dir().resolve(),
                provider=args.provider,
                allow_insecure_http=bool(args.allow_insecure_http),
            )
        except models.UsageError as exc:
            raise ContractError("usage_error", str(exc), exit_code=EXIT_USAGE) from None
        except InsecureHTTPError as exc:
            raise _insecure_http_error(exc) from None
        except models.ModelsError as exc:
            raise ContractError(
                "models_error",
                str(exc),
                hint="Fix .env settings and config/providers.json.",
            ) from None
    secrets = secret_values()
    warnings.extend(captured_warnings(err, secrets=secrets))
    note = data.pop("note", None)
    if isinstance(note, str) and note:
        warnings.append(redact_message(note, secrets, limit=1000))
    return data, warnings


def _read_log_tail(path: Path, line_count: int) -> tuple[list[str], bool] | None:
    if state.first_link_like_ancestor(path, is_link_like) is not None:
        raise ContractError(
            "logs_unavailable",
            "refusing to read the gateway log: the log path, state directory or an "
            "ancestor is a link or junction.",
            hint="Use a regular log file in the state directory.",
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ContractError(
            "logs_unavailable",
            f"cannot read the gateway log ({exc.strerror or type(exc).__name__}).",
            hint="Check the state directory permissions.",
        ) from None
    if not stat.S_ISREG(info.st_mode):
        raise ContractError(
            "logs_unavailable",
            "refusing to read the gateway log: it is not a regular file.",
            hint="Use a regular log file in the state directory.",
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ContractError(
            "logs_unavailable",
            f"cannot read the gateway log ({exc.strerror or type(exc).__name__}).",
            hint="Check the state directory permissions.",
        ) from None
    chunk_truncated = False
    raw = b""
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ContractError(
                "logs_unavailable",
                "refusing to read the gateway log: it is not a regular file.",
                hint="Use a regular log file in the state directory.",
            )
        handle = os.fdopen(descriptor, "rb")
        descriptor = -1
        try:
            with handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                chunk_truncated = size > MAX_LOG_TAIL_BYTES
                if chunk_truncated:
                    offset = size - MAX_LOG_TAIL_BYTES
                    handle.seek(offset - 1)
                    previous = handle.read(1)
                    handle.seek(offset)
                    raw = handle.read(MAX_LOG_TAIL_BYTES)
                    if previous != b"\n":
                        newline = raw.find(b"\n")
                        if newline != -1:
                            raw = raw[newline + 1 :]
                else:
                    handle.seek(0)
                    raw = handle.read()
        except OSError as exc:
            raise ContractError(
                "logs_unavailable",
                f"cannot read the gateway log ({exc.strerror or type(exc).__name__}).",
                hint="Check the state directory permissions.",
            ) from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    truncated = chunk_truncated or len(all_lines) > line_count
    return all_lines[-line_count:], truncated


def logs_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    line_count = int(args.lines)
    path = logs.log_path()
    path_label = safe_path(path)
    result = _read_log_tail(path, line_count)
    if result is None:
        warnings.append("log file does not exist")
        return (
            {
                "path": path_label,
                "exists": False,
                "lines": [],
                "line_count": 0,
                "truncated": False,
            },
            warnings,
        )
    tail, truncated = result
    secrets = secret_values()
    lines: list[str] = []
    for raw_line in tail:
        if len(raw_line) > MAX_LOG_LINE_CHARS:
            truncated = True
        lines.append(redact_message(raw_line, secrets, limit=MAX_LOG_LINE_CHARS))
    return (
        {
            "path": path_label,
            "exists": True,
            "lines": lines,
            "line_count": len(lines),
            "truncated": truncated,
        },
        warnings,
    )


def auth_status_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    with capture_streams() as (_out, err):
        data = status.collect(include_network=False, cwd=paths.working_dir().resolve())["auth"]
        safe = _safe_auth_data(data)
    secrets = secret_values()
    return safe, captured_warnings(err, secrets=secrets)


async def _capture_login(
    provider: str,
    auth_paths: AuthPaths,
    store: TokenStore,
) -> CaptureOutcome:
    return await capture_provider(
        provider,
        auth_paths,
        confirm=None,
        headless=False,
        store=store,
        export_files=True,
        capture_func=capture,
    )


def auth_login_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    provider = str(args.provider)
    if provider in MANUAL_LOGIN_SPECS:
        raise ContractError(
            "interactive_required",
            f"provider '{provider}' requires interactive credential input.",
            hint=(
                "Run `uv run freeproxy-auth login yandex` in a terminal or configure "
                "YANDEX_API_KEY and YANDEX_FOLDER_ID."
            ),
            details={"provider": provider},
        )
    try:
        auth_paths = AuthPaths.from_env()
    except (ValueError, OSError, UnicodeError) as exc:
        raise ContractError(
            "auth_failed",
            f"cannot resolve auth paths ({type(exc).__name__}).",
            hint="Fix FP_AUTH_* values in .env or the environment.",
        ) from None
    providers = ("deepseek", "qwen", "glm") if provider == "all" else (provider,)
    store = TokenStore(auth_paths.store)
    results: list[dict[str, Any]] = []
    for name in providers:
        with capture_streams() as (out, err):
            try:
                outcome = asyncio.run(_capture_login(name, auth_paths, store))
            except AuthCaptureError as exc:
                raise ContractError(
                    "auth_failed",
                    str(exc),
                    hint=(
                        "Run `uv run freeproxy-auth login <provider>` in a terminal with "
                        "a visible browser."
                    ),
                    details={"provider": name, "completed": results},
                ) from None
            except (AuthStoreError, OSError, UnicodeError, ValueError) as exc:
                raise ContractError(
                    "auth_failed",
                    f"{type(exc).__name__}: {exc}",
                    hint="Check the auth store and browser profile permissions.",
                    details={"provider": name, "completed": results},
                ) from None
        secrets = secret_values()
        warnings.extend(captured_warnings(err, secrets=secrets))
        results.append(
            {
                "provider": outcome.provider,
                "store": safe_path(outcome.store_path),
                "opened": outcome.opened,
                "token_length": outcome.token_length,
                "cookie_count": outcome.cookie_count,
                "expires_at": outcome.expires_at,
                "exported": [safe_path(item) for item in outcome.exported],
            }
        )
    return {"providers": results}, warnings


async def _list_sessions(client: AdminClient, provider: str | None) -> list[dict[str, Any]]:
    try:
        return await client.list(provider=provider)
    finally:
        await client.aclose()


def verify_list_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    root = paths.working_dir().resolve()
    with capture_streams() as (_out, err):
        try:
            base_url = verification_cli.base_url(getattr(args, "base_url", None), cwd=root)
            admin_key = verification_cli.admin_key(None, cwd=root)
        except (ValueError, OSError, UnicodeError) as exc:
            raise ContractError(
                "verify_failed",
                f"cannot resolve verification target ({type(exc).__name__}).",
                hint="Check FP_HOST, FP_PORT and FP_ADMIN_API_KEY.",
            ) from None
        try:
            endpoint_warning = check_http_key_safety(
                base_url,
                has_secret=bool(admin_key),
                allow_insecure_http=bool(getattr(args, "allow_insecure_http", False)),
            )
        except InsecureHTTPError as exc:
            if httpx_rejects_url(base_url):
                endpoint_warning = None
            else:
                raise _insecure_http_error(exc) from None
        provider = getattr(args, "provider", None)
        try:
            client = AdminClient(base_url, admin_key, 30.0)
            sessions = asyncio.run(_list_sessions(client, provider))
        except (VerifyCliError, httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            message = str(exc) if isinstance(exc, VerifyCliError) else type(exc).__name__
            data: dict[str, Any] = {
                "gateway": base_url,
                "available": False,
                "sessions": [],
                "error": message,
            }
        else:
            data = {
                "gateway": base_url,
                "available": True,
                "sessions": sessions,
                "error": None,
            }
    secrets = secret_values()
    if endpoint_warning:
        warnings.append(redact_message(endpoint_warning, secrets, limit=1000))
    warnings.extend(captured_warnings(err, secrets=secrets))
    return data, warnings


def _version_probe_env() -> dict[str, str]:
    """Only harmless process variables for the version probe."""
    return {
        name: value
        for name, value in os.environ.items()
        if name.upper() in _VERSION_PROBE_ENV_NAMES
    }


def _parse_opencode_version(output: str) -> str | None:
    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
    match = _VERSION_RE.search(first_line[:200])
    if match is None:
        return None
    return match.group("version")[:40]


def _probe_opencode_version(binary: str) -> tuple[str | None, str | None]:
    """Run ``opencode --version`` with bounded output; return (version, warning)."""
    limit = OPENCODE_VERSION_OUTPUT_LIMIT
    output = bytearray()
    overflow = threading.Event()
    try:
        process: Any = subprocess.Popen(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_version_probe_env(),
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None, "opencode --version failed"

    def read_output() -> None:
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        try:
            while len(output) <= limit:
                remaining = limit + 1 - len(output)
                chunk = stream.read(min(4096, remaining))
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", errors="replace")
                output.extend(chunk)
                if len(output) > limit:
                    overflow.set()
                    return
        except (OSError, ValueError):
            return

    reader = threading.Thread(
        target=read_output,
        name="freeproxy-opencode-version",
        daemon=True,
    )
    reader.start()
    deadline = time.monotonic() + OPENCODE_VERSION_TIMEOUT_SECONDS
    timed_out = False
    returncode: int | None = None
    try:
        while True:
            if overflow.is_set():
                with suppress(OSError):
                    process.kill()
                break
            returncode = process.poll()
            if returncode is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                with suppress(OSError):
                    process.kill()
                break
            time.sleep(min(0.02, remaining))
        try:
            returncode = process.wait(timeout=1.0)
        except (OSError, ValueError, subprocess.SubprocessError):
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                process.kill()
            try:
                returncode = process.wait(timeout=1.0)
            except (OSError, ValueError, subprocess.SubprocessError):
                returncode = None
    finally:
        reader.join(timeout=1.0)
        stream = getattr(process, "stdout", None)
        if stream is not None:
            with suppress(OSError, ValueError, AttributeError):
                stream.close()
    if timed_out:
        return None, "opencode --version timed out"
    if overflow.is_set() or len(output) > limit:
        return None, "opencode --version output exceeded limit"
    if returncode is None:
        return None, "opencode --version failed"
    if returncode != 0:
        return None, f"opencode --version exited with code {returncode}"
    text = bytes(output).decode("utf-8", errors="replace")
    version = _parse_opencode_version(text)
    if version is None:
        return None, "opencode --version returned an unrecognized version"
    return version, None


def _install_error(exc: opencode_install.OpenCodeInstallError) -> ContractError:
    return ContractError(exc.code, exc.message, hint=exc.hint)


def _opencode_status_data(
    root: Path, warnings: list[str], *, no_probe: bool = False, native_path: bool = False
) -> dict[str, Any]:
    resolution = opencode.resolve_binary()
    if resolution.warning:
        warnings.append(resolution.warning)
    binary = resolution.path
    version: str | None = None
    if binary is not None and not no_probe:
        version, version_warning = _probe_opencode_version(binary)
        if version_warning is not None:
            warnings.append(version_warning)
    data = opencode.status_snapshot(root, binary=binary, version=version, source=resolution.source)
    if native_path:
        data["binary_path"] = ExecutablePath(str(Path(binary).resolve())) if binary else None
    return data


def opencode_status_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    no_probe = bool(getattr(args, "no_probe", False))
    native_path = bool(getattr(args, "native_path", False))
    if native_path and not no_probe:
        raise ContractError(
            "usage_error", "--native-path requires --no-probe", exit_code=EXIT_USAGE
        )
    warnings: list[str] = []
    root = paths.working_dir().resolve()
    with capture_streams() as (_out, err):
        data = _opencode_status_data(root, warnings, no_probe=no_probe, native_path=native_path)
    secrets = secret_values()
    safe_warnings = [redact_message(item, secrets, limit=1000) for item in warnings]
    safe_warnings.extend(captured_warnings(err, secrets=secrets))
    return data, safe_warnings


def opencode_set_path_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    raw_path = str(args.path)
    canonical = opencode_install.canonical_binary_path(raw_path)
    if canonical is None:
        raise ContractError(
            "opencode_invalid_binary",
            "opencode path must be an absolute existing regular executable file "
            "without symlinks or junctions.",
            hint="Pass the full path to a working `opencode` executable (not a directory or link).",
        )
    version, probe_warning = _probe_opencode_version(str(canonical))
    if version is None:
        raise ContractError(
            "opencode_invalid_binary",
            f"the selected OpenCode binary failed --version ({probe_warning or 'invalid output'}).",
            hint="Check that the path points to a working OpenCode executable.",
        )
    if opencode_install.canonical_binary_path(str(canonical)) != canonical:
        raise ContractError(
            "opencode_invalid_binary",
            "the selected OpenCode binary changed or became a link during validation.",
            hint="Pass the full path to a stable regular executable file.",
        )
    try:
        desktop.update_settings({"opencode_path": str(canonical)})
    except desktop.SettingsError as exc:
        raise _settings_error(exc) from None
    warnings: list[str] = []
    root = paths.working_dir().resolve()
    with capture_streams() as (_out, err):
        data = opencode.status_snapshot(
            root,
            binary=str(canonical),
            version=version,
            source="manual",
        )
    secrets = secret_values()
    warnings.extend(captured_warnings(err, secrets=secrets))
    return data, warnings


def opencode_clear_path_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    no_probe = bool(getattr(args, "no_probe", False))
    try:
        desktop.update_settings({"opencode_path": None})
    except desktop.SettingsError as exc:
        raise _settings_error(exc) from None
    warnings: list[str] = []
    root = paths.working_dir().resolve()
    with capture_streams() as (_out, err):
        data = _opencode_status_data(root, warnings, no_probe=no_probe)
    secrets = secret_values()
    safe_warnings = [redact_message(item, secrets, limit=1000) for item in warnings]
    safe_warnings.extend(captured_warnings(err, secrets=secrets))
    return data, safe_warnings


def opencode_release_info_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = opencode_install.release_info()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return data, []


def opencode_install_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    expected = {
        key: getattr(args, f"expected_{key}", None)
        for key in ("version", "sha256", "url", "asset", "size")
    }
    supplied = any(value is not None for value in expected.values())
    if supplied and any(value is None for value in expected.values()):
        raise ContractError(
            "usage_error",
            "install confirmation requires the complete release preview.",
            exit_code=EXIT_USAGE,
        )
    try:
        data = (
            opencode_install.install_opencode(expected=expected)
            if supplied
            else opencode_install.install_opencode()
        )
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return data, []


def download_status_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = opencode_install.read_download_progress()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return data, []


def download_cancel_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = opencode_install.request_download_cancel()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return data, []


def browser_status_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    return browser_install.browser_status(), []


def browser_download_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data, warnings = browser_install.download_browser()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    secrets = secret_values()
    return data, [redact_message(item, secrets, limit=1000) for item in warnings]


def _browser_deps_data(data: dict[str, Any]) -> dict[str, Any]:
    manual = data.get("manual_command")
    if isinstance(manual, str):
        return {**data, "manual_command": ExecutablePath(manual)}
    return data


def browser_deps_check_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = browser_install.deps_check()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return _browser_deps_data(data), []


def browser_deps_install_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    try:
        data = browser_install.deps_install()
    except opencode_install.OpenCodeInstallError as exc:
        raise _install_error(exc) from None
    return _browser_deps_data(data), []


def opencode_configure_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    root = paths.working_dir().resolve()
    config_path = root / opencode.CONFIG_NAME
    plugin_path = root / PLUGIN_RELATIVE_PATH
    force = bool(getattr(args, "force", False))
    config_will_write = force or not config_path.exists()
    written: list[str] = []
    notes: list[str] = []
    with capture_streams() as (_out, err):
        try:
            notes = opencode.ensure_config(force=force, cwd=root)
            if config_will_write and config_path.is_file():
                written.append("config")
            try:
                notes.extend(opencode.ensure_plugin(cwd=root))
            except opencode.OpenCodeError as exc:
                raise ContractError(
                    "opencode_error",
                    exc.message,
                    hint=exc.hint,
                    details={
                        "written": written,
                        "config": safe_path(config_path),
                        "config_exists": config_path.is_file(),
                        "plugin": safe_path(plugin_path),
                        "plugin_exists": plugin_path.is_file(),
                    },
                ) from None
        except opencode.OpenCodeError as exc:
            raise ContractError(
                "opencode_error",
                exc.message,
                hint=exc.hint,
                details={
                    "written": written,
                    "config": safe_path(config_path),
                    "config_exists": config_path.is_file(),
                },
            ) from None
        except OSError as exc:
            raise ContractError(
                "opencode_error",
                f"cannot configure OpenCode ({exc.strerror or type(exc).__name__}).",
                details={"written": written},
            ) from None
    secrets = secret_values()
    warnings = captured_warnings(err, secrets=secrets)
    return (
        {
            "cwd": safe_path(root),
            "config": safe_path(config_path),
            "plugin": safe_path(plugin_path),
            "notes": [replace_secrets(note, secrets) for note in notes],
        },
        warnings,
    )


def _opencode_launch_plan_data(
    args: argparse.Namespace,
    root: Path,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    base_url_arg = getattr(args, "base_url", None)
    model_arg = getattr(args, "model", None)
    no_standalone = bool(getattr(args, "no_standalone", False))
    allow_insecure_http = bool(getattr(args, "allow_insecure_http", False))
    with capture_streams() as (_out, err):
        try:
            plan, notes = opencode.prepare(
                base_url=base_url_arg,
                model=model_arg,
                standalone=not no_standalone,
                dry_run=True,
                cwd=root,
                allow_insecure_http=allow_insecure_http,
                on_warning=warnings.append,
            )
        except opencode.OpenCodeError as exc:
            if exc.code == "insecure_http":
                raise ContractError(
                    "insecure_http",
                    exc.message,
                    hint=exc.hint,
                    exit_code=EXIT_USAGE,
                ) from None
            raise ContractError("opencode_error", exc.message, hint=exc.hint) from None
    secrets = secret_values()
    binary = plan.command[0]
    binary_name = binary.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or "opencode"
    launcher_args: list[str] = []
    if model_arg:
        launcher_args.extend(["--model", str(model_arg)])
    if os.environ.get("FREEPROXY_DESKTOP") == "1":
        # The terminal starts a fresh Python process with a filtered environment.
        # Carry the desktop preflight policy explicitly, never a secret.
        launcher_args.extend(["--desktop-loopback", "--base-url", plan.base_url])
    elif base_url_arg:
        launcher_args.extend(["--base-url", str(base_url_arg)])
    if no_standalone:
        launcher_args.append("--no-standalone")
    if allow_insecure_http:
        launcher_args.append("--allow-insecure-http")
    python_path = (
        sys.executable if os.path.isabs(sys.executable) else os.path.abspath(sys.executable)
    )
    portable = root == paths.app_home().resolve()
    data: dict[str, Any] = {
        "command": binary_name,
        "binary": safe_path(binary),
        "args": list(plan.command[1:]),
        "base_url": plan.base_url,
        "env_vars": [opencode.KEY_ENV_NAME],
        "client_key": plan.is_client_key,
        "launcher": "freeproxy-opencode",
        "module": "freeproxy.opencode",
        "launcher_module": "freeproxy.opencode",
        "python": ExecutablePath(python_path),
        "launcher_args": launcher_args,
        "cwd": ExecutablePath(str(root)),
        "workspace": ExecutablePath(str(root)),
        "portable": portable,
        "tty_required": True,
        "non_tty_flag": "--allow-non-tty",
    }
    if notes:
        data["notes"] = [replace_secrets(note, secrets) for note in notes]
    warnings.extend(captured_warnings(err, secrets=secrets))
    safe_warnings = [redact_message(item, secrets, limit=1000) for item in warnings]
    return data, safe_warnings


def opencode_launch_plan_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    root = paths.working_dir().resolve()
    return _opencode_launch_plan_data(args, root)


def opencode_launch_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    root = paths.working_dir().resolve()
    plan_data, warnings = _opencode_launch_plan_data(args, root)
    try:
        data = opencode_launch.launch_in_terminal(plan_data)
    except Exception as exc:  # noqa: BLE001 - typed launch failure, no secret text
        raise ContractError(
            "opencode_launch_failed",
            f"cannot open a terminal for OpenCode ({type(exc).__name__}).",
            hint="Use the command from `opencode launch-plan` or `opencode launch` fallback.",
        ) from None
    if data.get("opened") is False and isinstance(data.get("fallback_command"), str):
        data = {**data, "fallback_command": ExecutablePath(data["fallback_command"])}
    return data, warnings
