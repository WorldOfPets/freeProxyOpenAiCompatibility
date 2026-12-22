"""``freeproxy-verify``: operator-driven human verification CLI.

The gateway only coordinates sessions. This CLI talks to the admin API,
opens the existing browser profile only after an explicit confirmation and
lets the human pass captcha/WAF/login manually. Nothing is solved or bypassed
automatically.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from ..auth.capture import AuthCaptureError
from ..auth.egress_notice import auth_direct_notice
from ..auth.paths import AuthPaths
from ..cli_io import (
    JsonErrorArgumentParser,
    emit_json_error,
    json_dumps,
    make_output_robust,
)
from ..http_safety import InsecureHTTPError, check_http_key_safety, httpx_rejects_url
from ..status import _base_url_argument
from .browser import (
    VERIFICATION_PROVIDERS,
    capture_provider,
    profile_info,
)
from .models import VerificationAction, VerificationStatus

_ACTIVE = {
    VerificationStatus.PENDING.value,
    VerificationStatus.AWAITING_HUMAN.value,
    VerificationStatus.VERIFYING.value,
}
_WILDCARD_HOSTS = {"0.0.0.0", "::", "[::]", "*"}
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = "8080"


class VerifyCliError(RuntimeError):
    pass


def _positive_timeout(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number of seconds") from None
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("timeout must be a finite number")
    if timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return timeout


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-verify",
        description=(
            "Human-in-the-loop verification for Qwen/DeepSeek/Arena. GLM "
            "auth/captcha is non-parkable; use `freeproxy-auth login glm` only for "
            "capturing its token. Lists waiting sessions or opens the saved browser "
            "profile after your explicit confirmation. Captcha is never solved "
            "automatically."
        ),
    )
    parser.add_argument("--list", action="store_true", help="List verification sessions")
    parser.add_argument("--session", metavar="ID", help="Handle one verification session")
    parser.add_argument(
        "--provider",
        choices=VERIFICATION_PROVIDERS,
        help="Pick the newest pending session for this provider",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the plan without opening a browser or changing the session",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open a browser; complete/cancel a session after a manual action",
    )
    parser.add_argument("--json", action="store_true", help="Machine-readable output")
    parser.add_argument(
        "--base-url",
        type=_base_url_argument,
        help="Gateway base URL (default: FP_HOST/FP_PORT or http://127.0.0.1:8080)",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the admin key over plaintext HTTP to a non-loopback host",
    )
    parser.add_argument("--admin-key", help="Admin key (default: FP_ADMIN_API_KEY)")
    parser.add_argument(
        "--timeout",
        type=_positive_timeout,
        default=30.0,
        help="HTTP timeout in seconds (must be greater than zero)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Non-interactive confirmation (still requires a human in the browser)",
    )
    return parser


def dotenv_config(cwd: Path | None = None) -> dict[str, str]:
    """Read non-secret connection settings from ``cwd/.env`` plus environment."""
    values: dict[str, str] = {}
    base = Path.cwd() if cwd is None else cwd
    path = base / ".env"
    if path.is_file():
        try:
            for key, value in dotenv_values(path).items():
                if value is not None:
                    values[str(key)] = str(value)
        except OSError:
            pass
    values.update(os.environ)
    return values


def base_url(explicit: str | None, *, cwd: Path | None = None) -> str:
    """Resolve the gateway base URL, optionally reading ``cwd/.env``."""
    if explicit:
        return explicit.rstrip("/")
    env = _dotenv_config() if cwd is None else dotenv_config(cwd)
    host = (env.get("FP_HOST") or _DEFAULT_HOST).strip() or _DEFAULT_HOST
    port = (env.get("FP_PORT") or _DEFAULT_PORT).strip() or _DEFAULT_PORT
    if host in _WILDCARD_HOSTS:
        host = _DEFAULT_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def admin_key(explicit: str | None, *, cwd: Path | None = None) -> str:
    """Resolve the admin key, optionally reading ``cwd/.env``."""
    if explicit:
        return explicit.strip()
    env = _dotenv_config() if cwd is None else dotenv_config(cwd)
    return (env.get("FP_ADMIN_API_KEY") or "").strip()


def _dotenv_config() -> dict[str, str]:
    """Compatibility wrapper used by the CLI and existing tests."""
    return dotenv_config()


def _base_url(explicit: str | None) -> str:
    return base_url(explicit)


def _admin_key(explicit: str | None) -> str:
    return admin_key(explicit)


class AdminClient:
    def __init__(self, base_url: str, admin_key: str, timeout: float) -> None:
        self.base_url = base_url
        self.admin_key = admin_key
        self._client = httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)),
            trust_env=False,
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self, *, post: bool) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.admin_key:
            headers["X-Admin-Key"] = self.admin_key
        elif post:
            headers["X-FreeProxy-Admin"] = "true"
        return headers

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        post: bool = False,
    ) -> dict[str, Any]:
        response = await self._client.request(
            method,
            path,
            params=params,
            headers=self._headers(post=post),
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.status_code >= 400:
            message = "gateway request failed"
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    message = str(error.get("message") or error.get("code") or message)
            raise VerifyCliError(f"{response.status_code}: {message}")
        return payload if isinstance(payload, dict) else {}

    async def list(self, provider: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": 100}
        if provider:
            params["provider"] = provider
        payload = await self.request("GET", "/admin/verifications", params=params)
        items = payload.get("verifications")
        return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []

    async def get(self, session_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/admin/verifications/{session_id}")

    async def prepare(self, session_id: str) -> dict[str, Any]:
        return await self.request("POST", f"/admin/verifications/{session_id}/prepare", post=True)

    async def complete(self, session_id: str) -> dict[str, Any]:
        return await self.request("POST", f"/admin/verifications/{session_id}/complete", post=True)

    async def cancel(self, session_id: str) -> dict[str, Any]:
        return await self.request("POST", f"/admin/verifications/{session_id}/cancel", post=True)


def _session_view(session: dict[str, Any]) -> str:
    expires = session.get("expires_at") or "?"
    return (
        f"{session.get('id')}  provider={session.get('provider')}  "
        f"reason={session.get('reason')}  action={session.get('action')}  "
        f"status={session.get('status')}  expires={expires}"
    )


def _print_list(sessions: list[dict[str, Any]], *, as_json: bool) -> None:
    if as_json:
        print(json_dumps({"verifications": sessions}, indent=2))
        return
    if not sessions:
        print("No verification sessions.")
        return
    for session in sessions:
        print(_session_view(session))
        command = session.get("command")
        if command:
            print(f"  command: {command}")


def _confirm(question: str, *, default: bool = False) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    try:
        answer = input(f"{question} {suffix}: ").strip().lower()
    except (EOFError, OSError):
        return False
    if not answer:
        return default
    return answer in {"y", "yes", "д", "да"}


async def _cancel_quietly(client: AdminClient, session_id: str) -> None:
    with suppress(Exception):
        await client.cancel(session_id)


def _resolve_within_roots(value: str | Path, roots: tuple[Path, ...]) -> Path | None:
    """Resolve *value* only when it is strictly inside one of the allowed roots."""
    try:
        candidate = Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    for root in roots:
        try:
            resolved_root = root.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if candidate != resolved_root and candidate.is_relative_to(resolved_root):
            return candidate
    return None


def _browser_dir_from_profile(
    profile: Path,
    paths: AuthPaths,
) -> Path | None:
    """Derive browser_dir without escaping the configured roots."""
    browser_dir = profile.parent
    try:
        secrets = paths.secrets_dir.expanduser().resolve()
        configured_browser = paths.browser_dir.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if browser_dir == configured_browser:
        return browser_dir
    if browser_dir != secrets and browser_dir.is_relative_to(secrets):
        return browser_dir
    return None


def _normalise_browser_channel(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    channel = value.strip().lower()
    return channel if channel in {"chrome", "chromium"} else None


def _normalise_timeout(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 30 <= value <= 3600 else None


async def _capture_after_confirmation(
    provider: str,
    *,
    yes: bool,
    store_path: str | None = None,
    profile_dir: str | None = None,
    browser_channel: object = None,
    timeout_seconds: object = None,
) -> None:
    paths = await asyncio.to_thread(AuthPaths.from_env)
    updates: dict[str, Any] = {}
    if store_path:
        safe_store = _resolve_within_roots(
            store_path,
            (paths.secrets_dir, paths.store.parent),
        )
        if safe_store is None:
            print(
                "WARNING: ignoring token-store path from the admin response: "
                "it is outside the configured secrets directory.",
                file=sys.stderr,
            )
        else:
            updates["store"] = safe_store
    if profile_dir:
        safe_profile = _resolve_within_roots(
            profile_dir,
            (paths.browser_dir, paths.secrets_dir),
        )
        if safe_profile is None:
            print(
                "WARNING: ignoring browser-profile path from the admin response: "
                "it is outside the configured profile/secrets directory.",
                file=sys.stderr,
            )
        else:
            derived = _browser_dir_from_profile(safe_profile, paths)
            if derived is None:
                print(
                    "WARNING: ignoring browser-profile path from the admin response: "
                    "its parent directory escapes the configured roots.",
                    file=sys.stderr,
                )
            else:
                updates["browser_dir"] = derived
    channel = _normalise_browser_channel(browser_channel)
    if channel:
        updates["browser_channel"] = channel
    timeout = _normalise_timeout(timeout_seconds)
    if timeout:
        updates["timeout_seconds"] = timeout
    if updates:
        paths = replace(paths, **updates)

    async def confirm() -> None:
        print(
            f"[{provider}] Пройдите проверку в открытом окне вручную. "
            "Когда чат снова работает, вернитесь в терминал и нажмите Enter..."
        )
        try:
            await asyncio.to_thread(input, "> ")
        except EOFError:
            raise VerifyCliError(
                "stdin closed before verification confirmation; session cancelled"
            ) from None

    await capture_provider(
        provider,
        paths,
        confirm=None if yes else confirm,
        headless=False,
        rotate_auth_epoch=False,
    )


async def _complete(
    client: AdminClient,
    session: dict[str, Any],
    *,
    as_json: bool,
) -> dict[str, Any]:
    session_id = str(session.get("id") or "")
    if session.get("status") == VerificationStatus.COMPLETED.value:
        result = {"ok": True, "session": session, "message": "already completed"}
        if not as_json:
            print("Verification session is already completed.")
        return result
    completed = await client.complete(session_id)
    payload = completed.get("session") if isinstance(completed, dict) else None
    completed_session = payload if isinstance(payload, dict) else completed
    result = {
        "ok": True,
        "session": completed_session,
        "message": "verification completed",
    }
    if not as_json:
        print(f"[{session.get('provider')}] Проверка завершена; запрос будет повторён.")
    return result


async def _handle_session(
    client: AdminClient,
    session: dict[str, Any],
    *,
    dry_run: bool,
    no_open: bool,
    yes: bool,
    as_json: bool,
) -> int:
    session_id = str(session.get("id") or "")
    provider = str(session.get("provider") or "")
    status = str(session.get("status") or "")
    action = str(session.get("action") or "")

    if status == VerificationStatus.COMPLETED.value:
        if as_json:
            print(json_dumps({"ok": True, "session": session}, indent=2))
        else:
            print("Verification session is already completed.")
        return 0
    if status not in _ACTIVE:
        message = f"Verification session {session_id} is {status}; trigger a new request."
        if as_json:
            print(json_dumps({"ok": False, "session": session, "error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    if provider not in VERIFICATION_PROVIDERS:
        message = (
            f"Provider '{provider}' has no browser profile. "
            "Update its environment credentials/restart the gateway."
        )
        if as_json:
            print(json_dumps({"ok": False, "session": session, "error": message}))
        else:
            print(message, file=sys.stderr)
        return 1
    if action in {VerificationAction.WAIT.value, VerificationAction.NONE.value}:
        instruction = session.get("instruction") or "No browser action is available."
        if as_json:
            print(json_dumps({"ok": False, "session": session, "error": instruction}))
        else:
            print(instruction, file=sys.stderr)
        return 1

    if dry_run:
        paths = await asyncio.to_thread(AuthPaths.from_env)
        plan = {
            "session": session,
            "profile": profile_info(provider, paths),
            "would_open_browser": not no_open,
            "command": f"uv run freeproxy-verify --session {session_id}",
        }
        if as_json:
            print(json_dumps(plan, indent=2))
        else:
            print(f"Would prepare session {session_id} for {provider} ({action}).")
            print(f"Profile: {plan['profile']['profile_dir']}")
            if no_open:
                print("Browser will NOT be opened (--no-open).")
        return 0

    if not no_open:
        try:
            notice = auth_direct_notice(provider, _dotenv_config())
        except Exception:  # noqa: BLE001 - informational warning must not cancel the session
            notice = None
        if notice:
            print(f"[{provider}] WARNING: {notice}", file=sys.stderr)

    completed = False
    try:
        prepared = await client.prepare(session_id)
    except BaseException:
        # The admin may have released the profile and moved the session to
        # awaiting_human before the interruption reached us.
        await _cancel_quietly(client, session_id)
        raise
    try:
        instruction = str(prepared.get("instruction") or "")
        profile = prepared.get("profile") if isinstance(prepared.get("profile"), dict) else {}
        if not as_json:
            print(f"Session {session_id}: {prepared.get('provider')} / {prepared.get('reason')}")
            if instruction:
                print(instruction)
            if profile.get("profile_dir"):
                print(f"Profile: {profile['profile_dir']}")

        proceed = yes
        if not proceed:
            if no_open:
                proceed = _confirm(
                    f"Вы уже прошли проверку для {provider} вручную и хотите завершить сессию?"
                )
            else:
                proceed = _confirm(f"Открыть профиль {provider} и пройти проверку вручную?")
        elif not as_json:
            print(
                "WARNING: --yes suppresses the terminal confirmation; a human must still "
                "complete the challenge in the browser."
            )

        if not proceed:
            await _cancel_quietly(client, session_id)
            print("Cancelled: no browser opened.")
            return 0

        if not no_open:
            try:
                store_path = prepared.get("store_path")
                profile_dir = prepared.get("profile_dir")
                if isinstance(prepared.get("profile"), dict):
                    store_path = store_path or prepared["profile"].get("store_path")
                    profile_dir = profile_dir or prepared["profile"].get("profile_dir")
                await _capture_after_confirmation(
                    provider,
                    yes=yes,
                    store_path=store_path,
                    profile_dir=profile_dir,
                    browser_channel=prepared.get("browser_channel"),
                    timeout_seconds=prepared.get("timeout_seconds"),
                )
            except AuthCaptureError as exc:
                await _cancel_quietly(client, session_id)
                message = f"Browser verification failed: {exc}"
                if as_json:
                    print(json_dumps({"ok": False, "cancelled": True, "error": message}))
                else:
                    print(message, file=sys.stderr)
                return 1
            except Exception as exc:  # noqa: BLE001 - report without secrets
                await _cancel_quietly(client, session_id)
                message = f"Browser verification failed: {type(exc).__name__}"
                if as_json:
                    print(json_dumps({"ok": False, "cancelled": True, "error": message}))
                else:
                    print(message, file=sys.stderr)
                return 1

        try:
            result = await _complete(client, prepared, as_json=as_json)
            completed = True
            if as_json:
                result["prepared"] = prepared
                print(json_dumps(result, indent=2))
        except VerifyCliError as exc:
            await _cancel_quietly(client, session_id)
            message = f"Complete failed: {exc}"
            if as_json:
                print(json_dumps({"ok": False, "session": prepared, "error": message}))
            else:
                print(message, file=sys.stderr)
                print(
                    "The verification session was cancelled; trigger a new request to "
                    "start a fresh round.",
                    file=sys.stderr,
                )
            return 1
        return 0
    except BaseException:
        if not completed:
            await _cancel_quietly(client, session_id)
        raise


async def _run(args: argparse.Namespace) -> int:
    client = AdminClient(_base_url(args.base_url), _admin_key(args.admin_key), args.timeout)
    try:
        if args.list:
            sessions = await client.list(provider=args.provider)
            if not args.json:
                sessions = [session for session in sessions if session.get("status") in _ACTIVE]
            _print_list(sessions, as_json=args.json)
            return 0

        if args.session:
            session = await client.get(args.session)
            return await _handle_session(
                client,
                session,
                dry_run=args.dry_run,
                no_open=args.no_open,
                yes=args.yes,
                as_json=args.json,
            )

        if args.provider:
            sessions = await client.list(provider=args.provider)
            session = next(
                (item for item in sessions if item.get("status") in _ACTIVE),
                None,
            )
            if session is None:
                message = f"No pending verification session for provider '{args.provider}'."
                if args.json:
                    print(json_dumps({"ok": False, "error": message}))
                else:
                    print(message, file=sys.stderr)
                return 1
            return await _handle_session(
                client,
                session,
                dry_run=args.dry_run,
                no_open=args.no_open,
                yes=args.yes,
                as_json=args.json,
            )

        sessions = await client.list()
        sessions = [session for session in sessions if session.get("status") in _ACTIVE]
        _print_list(sessions, as_json=args.json)
        return 0
    finally:
        await client.aclose()


def main(argv: list[str] | None = None) -> None:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not (args.list or args.session or args.provider):
        # Listing is the least surprising default for a bare invocation.
        args.list = True
    if args.dry_run and args.no_open:
        parser.error("--dry-run and --no-open are mutually exclusive")
    if args.json and not args.list and not args.dry_run and not args.yes:
        parser.error("--json requires --yes for interactive sessions")
    warning: str | None = None
    target_url = _base_url(args.base_url)
    try:
        warning = check_http_key_safety(
            target_url,
            has_secret=bool(_admin_key(args.admin_key)),
            allow_insecure_http=args.allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        # A URL httpx cannot parse can never send a request; leave it to the
        # existing httpx.InvalidURL path that reports "invalid gateway URL".
        if not httpx_rejects_url(target_url):
            parser.error(str(exc))
    if warning:
        print(warning, file=sys.stderr)
    try:
        raise SystemExit(asyncio.run(_run(args)))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130) from None
    except VerifyCliError as exc:
        if args.json:
            raise SystemExit(emit_json_error(str(exc), code=1)) from None
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except httpx.InvalidURL as exc:
        # FP_HOST/FP_PORT are raw env values here, so a host:port or a
        # non-numeric port must not escape as a traceback.
        message = f"invalid gateway URL: {exc}"
        if args.json:
            raise SystemExit(emit_json_error(message, code=1)) from None
        print(f"ERROR: {message}", file=sys.stderr)
        raise SystemExit(1) from None
    except httpx.HTTPError as exc:
        message = f"gateway is unavailable ({type(exc).__name__})"
        if args.json:
            raise SystemExit(emit_json_error(message, code=1)) from None
        print(f"ERROR: {message}", file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError) as exc:
        message = f"{type(exc).__name__}: {exc}"
        if args.json:
            raise SystemExit(emit_json_error(message, code=1)) from None
        print(f"ERROR: {message}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
