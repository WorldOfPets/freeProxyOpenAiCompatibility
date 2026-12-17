"""End-to-end smoke check for a running FreeProxyAPI gateway.

``freeproxy-doctor`` validates the local installation and ``freeproxy-status``
shows readiness, but neither sends a real chat request. ``freeproxy-check``
answers the question a new user actually has - "does it respond?" - and prints
the exact command to run when something is wrong.

The client API key is never printed: only presence and HTTP status codes are
reported.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .cli_io import JsonErrorArgumentParser, emit_json_error, json_dumps, make_output_robust
from .http_safety import InsecureHTTPError, check_http_key_safety, httpx_rejects_url

# Reuse the same .env/settings resolution as `freeproxy-status` so the two CLIs
# never disagree about which gateway or client key is configured.
from .status import (
    _base_url_argument,
    _client_key,
    _gateway_base,
    _host_port,
    _load_settings,
    _read_env,
)

PROBE_TIMEOUT_SECONDS = 10.0
CHAT_TIMEOUT_SECONDS = 90.0
DEFAULT_MODEL = "auto"
DEFAULT_API_KEY_ENV = "FREEPROXY_API_KEY"

_START_HINT = "Start the gateway with `uv run freeproxy-up` or `uv run freeproxy`."
_KEY_HINT = (
    "Client key was rejected. Copy FP_API_KEYS from .env, or pass "
    "`--api-key` / set the variable named by `--api-key-env`."
)
_READY_HINT = (
    "No upstream is ready. Run `uv run freeproxy-auth status`; for a first "
    "login run `uv run freeproxy-auth login deepseek` (or qwen / arena)."
)
_MODEL_HINT = "Call `GET /v1/models`; model IDs are case-sensitive. See `uv run freeproxy-models`."
_LOG_HINT = "Inspect the gateway log with `uv run freeproxy-logs` and retry."


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str
    hint: str | None = None
    status_code: int | None = None
    skipped: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "skipped": self.skipped,
            "status_code": self.status_code,
            "detail": self.detail,
            "hint": self.hint,
        }


@dataclass
class CheckReport:
    gateway: str
    checks: list[CheckResult]
    settings_error: str | None = None

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    def as_dict(self) -> dict[str, Any]:
        return {
            "gateway": self.gateway,
            "ok": self.ok,
            "settings_error": self.settings_error,
            "checks": [check.as_dict() for check in self.checks],
        }


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _clean_text(value: str, *, limit: int = 300) -> str:
    """Collapse control characters and bound an upstream-supplied message."""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _error_summary(response: httpx.Response) -> tuple[str | None, str | None]:
    """Return the gateway's own error message and hint, if it sent them."""
    payload = _json(response)
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return None, None
    message = error.get("message")
    hint = error.get("hint")
    return (
        _clean_text(message) if isinstance(message, str) and message.strip() else None,
        _clean_text(hint, limit=500) if isinstance(hint, str) and hint.strip() else None,
    )


def _call(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> tuple[httpx.Response | None, str | None]:
    try:
        response = client.request(method, url, headers=headers, json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        return None, type(exc).__name__
    return response, None


def _auth_headers(api_key: str) -> dict[str, str] | None:
    return {"Authorization": f"Bearer {api_key}"} if api_key else None


def _failed(name: str, detail: str, hint: str, status_code: int | None = None) -> CheckResult:
    return CheckResult(name, False, detail, hint=hint, status_code=status_code)


def check_health(client: httpx.Client, base_url: str) -> CheckResult:
    response, error = _call(client, "GET", f"{base_url}/health")
    if response is None:
        return _failed("health", f"request failed: {error}", _START_HINT)
    if response.status_code != 200:
        return _failed("health", f"HTTP {response.status_code}", _START_HINT, response.status_code)
    payload = _json(response)
    status = payload.get("status") if isinstance(payload, dict) else None
    detail = "HTTP 200" + (f", status={status}" if status else "")
    return CheckResult("health", True, detail, status_code=200)


def check_readyz(client: httpx.Client, base_url: str) -> CheckResult:
    response, error = _call(client, "GET", f"{base_url}/readyz")
    if response is None:
        return _failed("readyz", f"request failed: {error}", _START_HINT)
    payload = _json(response)
    providers = payload.get("providers") if isinstance(payload, dict) else None
    detail = f"HTTP {response.status_code}"
    if isinstance(providers, dict) and providers:
        ready = [
            name
            for name, value in providers.items()
            if isinstance(value, dict) and value.get("ok") is True
        ]
        detail += f", ready: {', '.join(ready) if ready else 'none'}"
    if response.status_code == 200:
        return CheckResult("readyz", True, detail, status_code=200)
    return _failed("readyz", detail, _READY_HINT, response.status_code)


def check_models(client: httpx.Client, base_url: str, api_key: str) -> CheckResult:
    response, error = _call(client, "GET", f"{base_url}/v1/models", headers=_auth_headers(api_key))
    if response is None:
        return _failed("models", f"request failed: {error}", _START_HINT)
    if response.status_code in {401, 403}:
        return _failed("models", f"HTTP {response.status_code}", _KEY_HINT, response.status_code)
    if response.status_code != 200:
        message, _ = _error_summary(response)
        detail = f"HTTP {response.status_code}" + (f": {message}" if message else "")
        return _failed("models", detail, _LOG_HINT, response.status_code)
    payload = _json(response)
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        return _failed("models", "HTTP 200, no models returned", _MODEL_HINT, 200)
    return CheckResult("models", True, f"HTTP 200, {len(items)} model(s)", status_code=200)


def check_chat(
    client: httpx.Client,
    base_url: str,
    api_key: str,
    model: str,
    timeout: float = CHAT_TIMEOUT_SECONDS,
) -> CheckResult:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        "max_tokens": 16,
    }
    response, error = _call(
        client,
        "POST",
        f"{base_url}/v1/chat/completions",
        headers=_auth_headers(api_key),
        body=body,
        timeout=timeout,
    )
    if response is None:
        return _failed("chat", f"request failed: {error}", _LOG_HINT)
    if response.status_code in {401, 403}:
        return _failed("chat", f"HTTP {response.status_code}", _KEY_HINT, response.status_code)
    if response.status_code == 404:
        return _failed("chat", "HTTP 404", _MODEL_HINT, 404)
    if response.status_code == 429:
        return _failed(
            "chat",
            "HTTP 429 (rate limit)",
            "Retry later; reduce concurrency or check `freeproxy-status`.",
            429,
        )
    if response.status_code != 200:
        message, server_hint = _error_summary(response)
        detail = f"HTTP {response.status_code}" + (f": {message}" if message else "")
        return _failed("chat", detail, server_hint or _READY_HINT, response.status_code)
    payload = _json(response)
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices:
        return _failed("chat", "HTTP 200, response has no choices", _LOG_HINT, 200)
    used_model = payload.get("model") or model
    return CheckResult(
        "chat", True, f"model={used_model}, {len(choices)} choice(s)", status_code=200
    )


def run_checks(
    base_url: str,
    api_key: str,
    *,
    model: str = DEFAULT_MODEL,
    include_chat: bool = True,
    chat_skip_reason: str | None = None,
    skip_chat_when_unready: bool = False,
    timeout: float = PROBE_TIMEOUT_SECONDS,
    chat_timeout: float = CHAT_TIMEOUT_SECONDS,
    transport: httpx.BaseTransport | None = None,
) -> CheckReport:
    client = httpx.Client(
        timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
    )
    try:
        health = check_health(client, base_url)
        readyz = check_readyz(client, base_url)
        models = check_models(client, base_url, api_key)
        checks = [health, readyz, models]
        if include_chat:
            if skip_chat_when_unready and not readyz.ok:
                reason = chat_skip_reason or "readyz is not ready"
                checks.append(
                    CheckResult(
                        "chat",
                        True,
                        f"skipped ({reason}); would use model={model}",
                        skipped=True,
                    )
                )
            else:
                checks.append(check_chat(client, base_url, api_key, model, chat_timeout))
        else:
            reason = chat_skip_reason or "--no-chat"
            checks.append(
                CheckResult(
                    "chat",
                    True,
                    f"skipped ({reason}); would use model={model}",
                    skipped=True,
                )
            )
    finally:
        client.close()
    return CheckReport(base_url, checks)


def _resolve_target(args: argparse.Namespace) -> tuple[str, str, str | None]:
    cwd = Path.cwd()
    env_file = cwd / ".env"
    raw, env_error = _read_env(cwd)
    settings, settings_error = _load_settings(env_file if env_file.is_file() else None)

    if args.base_url:
        base_url = args.base_url
    elif settings is not None:
        base_url = _gateway_base(settings.host, settings.port)
    else:
        host, port = _host_port(None, raw)
        base_url = _gateway_base(host, port)

    api_key = (args.api_key or "").strip()
    if not api_key:
        api_key = (os.environ.get(args.api_key_env) or "").strip()
    if not api_key:
        api_key = _client_key(settings, raw)
    return base_url, api_key, env_error or settings_error


def render(report: CheckReport) -> str:
    lines = ["FreeProxyAPI check", "", f"  gateway  {report.gateway}"]
    if report.settings_error:
        lines.append(f"  settings {report.settings_error}")
    lines.append("")

    for check in report.checks:
        if check.skipped:
            label = "SKIP"
        elif check.ok:
            label = "OK  "
        else:
            label = "FAIL"
        lines.append(f"  {label}  {check.name:<6}  {check.detail}")
        if check.hint:
            lines.append(f"        hint: {check.hint}")

    ok_count = sum(1 for check in report.checks if check.ok and not check.skipped)
    failed_count = sum(1 for check in report.checks if not check.ok)
    skipped_count = sum(1 for check in report.checks if check.skipped)
    lines.append("")
    lines.append(f"Summary: {ok_count} OK, {failed_count} failed, {skipped_count} skipped")
    if report.ok:
        lines.append("Result: gateway answered all checked endpoints.")
    else:
        lines.append("Result: fix the FAIL lines above, then rerun `uv run freeproxy-check`.")
    return "\n".join(lines)


def _timeout_argument(value: str) -> float:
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
        prog="freeproxy-check",
        description="Send real smoke requests to a running FreeProxyAPI gateway.",
    )
    parser.add_argument(
        "--base-url",
        type=_base_url_argument,
        help="gateway base URL override (default: settings host/port)",
    )
    parser.add_argument(
        "--api-key",
        help="client API key (default: FP_API_KEYS from .env)",
    )
    parser.add_argument(
        "--api-key-env",
        default=DEFAULT_API_KEY_ENV,
        help=f"environment variable holding the client key (default: {DEFAULT_API_KEY_ENV})",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"model used by the chat probe (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--timeout",
        type=_timeout_argument,
        default=PROBE_TIMEOUT_SECONDS,
        help=(
            "probe timeout in seconds, a finite number greater than zero "
            f"(default: {PROBE_TIMEOUT_SECONDS:g})"
        ),
    )
    parser.add_argument(
        "--no-chat",
        action="store_true",
        help="skip the real chat request and only probe health/readiness/models",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the API key over plaintext HTTP to a non-loopback host",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)

    base_url, api_key, settings_error = _resolve_target(args)
    warning: str | None = None
    try:
        warning = check_http_key_safety(
            base_url,
            has_secret=bool(api_key.strip()),
            allow_insecure_http=args.allow_insecure_http,
        )
    except InsecureHTTPError as exc:
        # A URL httpx cannot parse can never send a request; leave it to the
        # run_checks httpx.InvalidURL path that reports "invalid gateway URL".
        if not httpx_rejects_url(base_url):
            parser.error(str(exc))
    if warning:
        print(warning, file=sys.stderr)
    try:
        report = run_checks(
            base_url,
            api_key,
            model=args.model,
            include_chat=not args.no_chat,
            timeout=args.timeout,
            transport=transport,
        )
    except httpx.InvalidURL as exc:
        # A host:port in FP_HOST (or a raw fallback when Settings rejects it)
        # reaches httpx as an invalid URL. It is a configuration mistake, not a
        # failed probe, so report one clean error instead of a traceback.
        message = f"invalid gateway URL: {exc}"
        if args.json:
            return emit_json_error(message, code=1)
        print(f"freeproxy-check: error: {message}", file=sys.stderr)
        return 1
    report.settings_error = settings_error

    if args.json:
        print(json_dumps(report.as_dict(), indent=2))
    else:
        print(render(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
