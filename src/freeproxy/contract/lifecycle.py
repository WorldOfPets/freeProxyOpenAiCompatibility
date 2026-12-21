"""Gateway lifecycle and first-run bootstrap commands for ``freeproxy-ctl``."""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import down, paths, up
from ..auth.fslinks import is_link_like
from ..auth.store import AuthStoreError, cross_process_lock
from ..config import env_flag
from ..down import DownError
from ..sanitize import safe_path
from ..setup.backup import atomic_write_bytes
from .envelope import EXIT_USAGE, ContractError, secret_values
from .runtime import capture_streams, plain_lines, warning_lines


@contextmanager
def _gateway_lock() -> Iterator[None]:
    """Serialize start/stop/restart on the shared state directory."""
    try:
        directory = up.ensure_state_dir()
    except up.UpError as exc:
        raise ContractError("state_error", exc.message, hint=exc.hint) from None
    except OSError as exc:
        raise ContractError(
            "state_error",
            f"cannot prepare the state directory ({exc.strerror or type(exc).__name__}).",
            hint="Check the state directory permissions.",
        ) from None

    try:
        lock = cross_process_lock(directory / "gateway")
        lock.__enter__()
    except (AuthStoreError, OSError) as exc:
        message = (
            str(exc)
            if isinstance(exc, AuthStoreError)
            else (f"cannot lock the state directory ({exc.strerror or type(exc).__name__}).")
        )
        raise ContractError(
            "state_error",
            message,
            hint="Check the state directory permissions and remove stale lock links.",
        ) from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def _stop_unlocked() -> tuple[dict[str, Any], list[str]]:
    try:
        result, _code = down.stop_gateway(force=False, dry_run=False)
    except DownError as exc:
        raise ContractError("stop_failed", exc.message, hint=exc.hint) from None

    if result.action in {"none", "removed-stale"}:
        return (
            {
                "running": bool(result.running),
                "pid": result.pid,
                "action": result.action,
                "stopped": False,
            },
            [],
        )
    if result.action == "stop" and result.stopped:
        return (
            {
                "running": False,
                "was_running": True,
                "pid": result.pid,
                "action": "stop",
                "stopped": True,
            },
            [],
        )
    if result.action == "refused":
        raise ContractError(
            "stop_refused",
            result.error or f"refusing to stop PID {result.pid}",
            hint=(
                "The PID file may be stale or point at another process; inspect it "
                "and remove it if the gateway is not running."
            ),
            details={"pid": result.pid, "action": result.action},
        )
    detail = result.error or f"gateway stop failed (action: {result.action})"
    raise ContractError(
        "stop_failed",
        detail,
        hint="Inspect the gateway process and the PID file.",
        details={"pid": result.pid, "action": result.action},
    )


def _start_error(exc: up.UpError, *, timeout: float) -> ContractError:
    if exc.code == "insecure_http":
        return ContractError(
            "insecure_http",
            exc.message,
            hint=exc.hint,
            exit_code=EXIT_USAGE,
        )
    lower = exc.message.lower()
    details: dict[str, Any] = {}
    if "did not become healthy" in lower:
        code = "start_timeout"
        details["timeout_seconds"] = timeout
    elif "blocking error finding" in lower:
        code = "start_blocked"
    elif "already in use" in lower and "port" in lower:
        code = "port_in_use"
    elif "refusing to overwrite its pid file" in lower or "still running" in lower:
        code = "start_conflict"
    else:
        code = "start_failed"
    return ContractError(code, exc.message, hint=exc.hint, details=details)


def _start_unlocked(
    *,
    timeout: float,
    allow_insecure_http: bool,
) -> tuple[dict[str, Any], list[str]]:
    with capture_streams() as (out, err):
        try:
            result = up.run_noninteractive(
                timeout=timeout,
                allow_insecure_http=allow_insecure_http,
            )
        except up.UpError as exc:
            raise _start_error(exc, timeout=timeout) from None
        except OSError as exc:
            raise ContractError(
                "start_failed",
                f"cannot start the gateway ({exc.strerror or type(exc).__name__}).",
            ) from None

    secrets = secret_values()
    warnings = warning_lines(out, err, secrets=secrets)
    data = {
        "pid": result.pid,
        "origin": result.origin,
        "action": result.action,
        "readiness": {
            "ready": bool(result.ready),
            "providers": list(result.providers or []),
            "provider_count": result.provider_count,
        },
    }
    return data, warnings


def start_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    timeout = float(getattr(args, "timeout", up.DEFAULT_TIMEOUT))
    allow_insecure_http = bool(getattr(args, "allow_insecure_http", False))
    with _gateway_lock():
        return _start_unlocked(timeout=timeout, allow_insecure_http=allow_insecure_http)


def stop_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    with _gateway_lock():
        return _stop_unlocked()


def restart_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    timeout = float(getattr(args, "timeout", up.DEFAULT_TIMEOUT))
    allow_insecure_http = bool(getattr(args, "allow_insecure_http", False))
    with _gateway_lock():
        try:
            stop_data, _warnings = _stop_unlocked()
        except ContractError as exc:
            raise ContractError(
                "restart_stop_failed",
                exc.message,
                hint=exc.hint,
                details={"stop_code": exc.code, "stop_details": exc.details},
            ) from None
        start_data, warnings = _start_unlocked(
            timeout=timeout,
            allow_insecure_http=allow_insecure_http,
        )
    return {**start_data, "stop": stop_data}, warnings


def _providers_template(cwd: Path, target: Path) -> Path | None:
    candidates: list[Path] = []
    root = up.repo_root(cwd)
    if root is not None:
        candidates.append(root / "config" / "providers.json")
    candidates.append(Path(__file__).resolve().parents[3] / "config" / "providers.json")
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.resolve() != target.resolve():
                return candidate
        except OSError:
            continue
    return None


def _bootstrap_providers(cwd: Path, warnings: list[str]) -> tuple[Path, str]:
    config_dir = cwd / "config"
    target = config_dir / "providers.json"
    if is_link_like(config_dir) or is_link_like(target):
        raise ContractError(
            "init_failed",
            "refusing to write providers config through a link or junction.",
            hint="Replace the link/junction with a regular directory/file and retry.",
        )
    if os.path.lexists(config_dir) and not config_dir.is_dir():
        raise ContractError(
            "init_failed",
            f"{config_dir} exists but is not a directory.",
            hint="Move it away or choose another working directory.",
        )
    if target.is_file():
        return target, "existing"
    if os.path.lexists(target):
        raise ContractError(
            "init_failed",
            f"{target} exists but is not a regular file.",
            hint="Move it away or choose another working directory.",
        )
    template = _providers_template(cwd, target)
    if template is None:
        warnings.append("providers config template not found; create config/providers.json")
        return target, "missing"
    try:
        config_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, template.read_bytes())
    except OSError as exc:
        raise ContractError(
            "init_failed",
            f"cannot write providers config {target} ({exc.strerror or type(exc).__name__}).",
            hint="Check the working directory permissions.",
        ) from None
    return target, "created"


def init_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    cwd = paths.working_dir().resolve()
    with capture_streams() as (out, err):
        try:
            plan = up.ensure_env(cwd, dry_run=False)
        except up.UpError as exc:
            raise ContractError("init_failed", exc.message, hint=exc.hint) from None
        except OSError as exc:
            raise ContractError(
                "init_failed",
                f"cannot prepare .env ({exc.strerror or type(exc).__name__}).",
                hint="Check the working directory permissions.",
            ) from None

    secrets = secret_values()
    warnings = warning_lines(err, secrets=secrets)
    notes = plain_lines(out, secrets=secrets)
    config_path, config_action = _bootstrap_providers(cwd, warnings)
    data = {
        "cwd": safe_path(cwd),
        "env": {
            "path": safe_path(plan.path),
            "action": plan.action,
            "client_key_configured": bool(plan.client_key),
            "client_key_length": len(plan.client_key),
            "anonymous": env_flag(plan.values, "FP_ALLOW_ANONYMOUS"),
        },
        "config": {
            "providers_file": safe_path(config_path),
            "action": config_action,
        },
        "notes": notes,
    }
    return data, warnings
