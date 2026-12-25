"""Gateway lifecycle and first-run bootstrap commands for ``freeproxy-ctl``."""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from .. import down, paths, state, up
from ..config import env_flag
from ..down import DownError
from ..fslinks import is_link_like
from ..sanitize import safe_path
from ..setup.backup import atomic_write_bytes
from .envelope import EXIT_USAGE, ContractError, secret_values
from .runtime import capture_streams, captured_warnings, plain_lines, warning_lines

DEFAULT_LOCK_TIMEOUT = state.DEFAULT_GATEWAY_LOCK_TIMEOUT


def _resolve_lock_timeout(args: argparse.Namespace, operation_timeout: float | None) -> float:
    explicit = getattr(args, "lock_timeout", None)
    if explicit is not None:
        return float(explicit)
    if operation_timeout is not None:
        return max(DEFAULT_LOCK_TIMEOUT, operation_timeout + 30.0)
    return DEFAULT_LOCK_TIMEOUT


@contextmanager
def _gateway_lock(timeout_seconds: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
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
        with state.gateway_lock(timeout_seconds=timeout_seconds, directory=directory):
            yield
    except state.GatewayLockTimeoutError as exc:
        raise ContractError(
            "state_busy",
            str(exc),
            hint=(
                "Another gateway start/stop/restart is still running; retry after it "
                "finishes or increase --lock-timeout."
            ),
        ) from None
    except state.GatewayLockError as exc:
        raise ContractError(
            "state_error",
            str(exc),
            hint="Check the state directory permissions and remove stale lock links.",
        ) from None
    except OSError as exc:
        raise ContractError(
            "state_error",
            f"cannot lock the state directory ({exc.strerror or type(exc).__name__}).",
            hint="Check the state directory permissions and remove stale lock links.",
        ) from None


def _stop_unlocked() -> tuple[dict[str, Any], list[str]]:
    with capture_streams() as (_out, err):
        try:
            result, _code = down.stop_gateway(force=False, dry_run=False)
        except DownError as exc:
            raise ContractError("stop_failed", exc.message, hint=exc.hint) from None
    secrets = secret_values()
    warnings = captured_warnings(err, secrets=secrets)

    if result.action in {"none", "removed-stale"}:
        return (
            {
                "running": bool(result.running),
                "pid": result.pid,
                "action": result.action,
                "stopped": False,
            },
            warnings,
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
            warnings,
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
    details: dict[str, Any] = {}
    structured = (
        exc.code
        if exc.code
        in {
            "start_timeout",
            "start_blocked",
            "port_in_use",
            "start_conflict",
        }
        else None
    )
    if structured == "start_timeout":
        details["timeout_seconds"] = timeout
    if structured is not None:
        return ContractError(structured, exc.message, hint=exc.hint, details=details)
    return ContractError("start_failed", exc.message, hint=exc.hint)


def _start_unlocked(
    *,
    timeout: float,
    allow_insecure_http: bool,
    force: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    with capture_streams() as (out, err):
        try:
            result = up.run_noninteractive(
                timeout=timeout,
                allow_insecure_http=allow_insecure_http,
                force=force,
            )
        except up.UpError as exc:
            raise _start_error(exc, timeout=timeout) from None
        except OSError as exc:
            raise ContractError(
                "start_failed",
                f"cannot start the gateway ({exc.strerror or type(exc).__name__}).",
            ) from None

    secrets = secret_values()
    warnings = warning_lines(out, secrets=secrets)
    for item in captured_warnings(err, secrets=secrets):
        if item not in warnings:
            warnings.append(item)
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
    force = bool(getattr(args, "force", False))
    lock_timeout = _resolve_lock_timeout(args, timeout)
    with _gateway_lock(lock_timeout):
        return _start_unlocked(
            timeout=timeout,
            allow_insecure_http=allow_insecure_http,
            force=force,
        )


def stop_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    lock_timeout = _resolve_lock_timeout(args, None)
    with _gateway_lock(lock_timeout):
        return _stop_unlocked()


def restart_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    timeout = float(getattr(args, "timeout", up.DEFAULT_TIMEOUT))
    allow_insecure_http = bool(getattr(args, "allow_insecure_http", False))
    force = bool(getattr(args, "force", False))
    lock_timeout = _resolve_lock_timeout(args, timeout)
    with _gateway_lock(lock_timeout):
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
            force=force,
        )
    return {**start_data, "stop": stop_data}, warnings


def _providers_template(cwd: Path, target: Path) -> Path | None:
    candidates: list[Path] = []
    root = up.repo_root(cwd)
    if root is not None:
        candidates.append(root / "config" / "providers.json")
    candidates.append(Path(__file__).resolve().parents[3] / "config" / "providers.json")
    runtime_template = paths.runtime_asset("config", "providers.json")
    if runtime_template is not None:
        candidates.append(runtime_template)
    for candidate in candidates:
        try:
            if candidate.is_file() and candidate.resolve() != target.resolve():
                return candidate
        except OSError:
            continue
    return None


def _prepare_providers_config(cwd: Path) -> tuple[Path, Path | None]:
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
        return target, None
    if os.path.lexists(target):
        raise ContractError(
            "init_failed",
            f"{target} exists but is not a regular file.",
            hint="Move it away or choose another working directory.",
        )
    template = _providers_template(cwd, target)
    if template is None:
        raise ContractError(
            "init_failed",
            "providers config template not found: config/providers.json.",
            hint=(
                "Copy config/providers.json into the working directory (or use the "
                "portable archive that ships it), then re-run init."
            ),
        )
    return target, template


def _write_providers_config(target: Path, payload: bytes) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, payload)
    except OSError as exc:
        raise ContractError(
            "init_failed",
            f"cannot write providers config {target} ({exc.strerror or type(exc).__name__}).",
            hint="Check the working directory permissions.",
        ) from None


def _remove_new_env(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _rollback_init_error(
    message: str,
    hint: str | None,
    plan: up.EnvPlan,
    config_path: Path,
    config_dir_existed: bool,
) -> ContractError:
    env_created = plan.action == "create"
    env_removed = _remove_new_env(plan.path) if env_created else False
    if not config_dir_existed:
        with suppress(OSError):
            config_path.parent.rmdir()
    return ContractError(
        "init_failed",
        message,
        hint=hint,
        details={
            "env_created": env_created,
            "env_removed": env_removed,
            "config_exists": config_path.is_file(),
            "providers_file": safe_path(config_path),
        },
    )


def _fresh_key_clear_blocked(plan: up.EnvPlan) -> bool:
    """Keep a generated admin key when the process env would override it."""
    process = os.environ
    if up._loopback_ui_reasons(plan.values, process, None):  # noqa: SLF001
        return True
    if (up.env_value(process, "FP_ADMIN_API_KEY") or "").strip():
        return True
    local_ui = up.env_value(process, "FP_LOCAL_UI")
    return local_ui is not None and not up.env_flag(process, "FP_LOCAL_UI")


def init_command(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    del args
    cwd = paths.working_dir().resolve()
    config_path, template = _prepare_providers_config(cwd)
    config_dir_existed = os.path.lexists(config_path.parent)
    template_bytes: bytes | None = None
    if template is not None:
        try:
            template_bytes = template.read_bytes()
        except OSError as exc:
            raise ContractError(
                "init_failed",
                "cannot read the providers config template "
                f"({exc.strerror or type(exc).__name__}).",
                hint="Check the template permissions or restore config/providers.json.",
            ) from None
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
        if plan.action == "create" and not _fresh_key_clear_blocked(plan):
            try:
                up.clear_fresh_admin_key(plan.path)
            except up.UpError as exc:
                raise _rollback_init_error(
                    exc.message, exc.hint, plan, config_path, config_dir_existed
                ) from None

    if template_bytes is not None:
        try:
            _write_providers_config(config_path, template_bytes)
        except ContractError as exc:
            raise _rollback_init_error(
                exc.message, exc.hint, plan, config_path, config_dir_existed
            ) from None
    config_action = "created" if template is not None else "existing"
    secrets = secret_values()
    warnings = captured_warnings(err, secrets=secrets)
    notes = plain_lines(out, secrets=secrets)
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
