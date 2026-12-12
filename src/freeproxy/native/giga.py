"""Native GigaChat (Sber) provider.

GigaChat exposes an OpenAI-compatible chat endpoint, but it does not implement
OpenAI ``tools``. The adapter translates ``tools``/``tool_choice`` to GigaChat's
legacy ``functions``/``function_call`` request fields and translates legacy
``function_call`` responses back to OpenAI ``tool_calls``. Requests without
tool fields are forwarded unchanged. OAuth token management and error mapping
stay provider-specific.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import ssl
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .common import (
    MAX_JSON_BODY_BYTES,
    MAX_SSE_LINE_BYTES,
    NativeError,
    clean_inline_message,
    native_error_body,
    native_network_error,
    openai_error_event,
    read_bounded_body,
    retry_after_seconds,
)

logger = logging.getLogger("freeproxy.native.giga")

GIGA_MODELS: tuple[str, ...] = (
    "GigaChat-3-Ultra",
    "GigaChat-3-Pro",
    "GigaChat-3-Lightning",
    "GigaChat-2-Max",
    "GigaChat-2-Pro",
    "GigaChat-2",
)

DEFAULT_SCOPE = "GIGACHAT_API_PERS"
DEFAULT_MODEL = "GigaChat-3-Ultra"
DEFAULT_BASE_URL = "https://api.giga.chat/v1"
DEFAULT_TOKEN_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"

TOKEN_REFRESH_MARGIN_SECONDS = 60.0
DEFAULT_TOKEN_TTL_SECONDS = 1800.0
MAX_ERROR_DETAIL_CHARS = 300

ClientFactory = Callable[..., httpx.AsyncClient]


def build_http_client(
    *,
    transport: httpx.AsyncBaseTransport | None,
    verify: bool | ssl.SSLContext,
    timeout_seconds: float,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        verify=verify,
        timeout=httpx.Timeout(timeout_seconds, connect=min(30.0, timeout_seconds)),
        follow_redirects=False,
        trust_env=False,
    )


def _redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _ca_bundle_problem(path: Path) -> str | None:
    """Return a safe error message when the configured CA bundle is unusable."""
    if not path.is_file():
        return f"GIGA_CA_BUNDLE not found: {path}"
    try:
        with path.open("rb") as handle:
            handle.read(1)
    except OSError:
        return f"GIGA_CA_BUNDLE is not readable: {path}"
    return None


def resolve_giga_verify(
    verify_ssl: bool,
    ca_bundle: Path | None,
) -> tuple[bool | ssl.SSLContext, str | None]:
    """Resolve the httpx ``verify`` value and a safe configuration error.

    Returns ``True``/``False`` or an ``ssl.SSLContext`` loaded from the CA
    bundle. The same value is used by the direct clients and by the egress
    proxy transport: httpx ignores an AsyncClient's ``verify`` when a custom
    transport is supplied, so the proxy transport must receive it explicitly.
    A missing, unreadable or unloadable bundle fails closed with ``verify=True``
    instead of handing an invalid file to httpx or silently disabling TLS
    verification.
    """
    if not verify_ssl:
        logger.warning(
            "GigaChat TLS certificate verification is disabled "
            "(GIGA_VERIFY_SSL=false); this is insecure"
        )
        return False, None
    if ca_bundle is None:
        return True, None
    expanded = Path(ca_bundle).expanduser()
    problem = _ca_bundle_problem(expanded)
    if problem:
        logger.warning(
            "GigaChat CA bundle is missing or unreadable (%s); the "
            "provider stays up but chat and token requests fail closed "
            "until GIGA_CA_BUNDLE is fixed",
            expanded,
        )
        return True, problem
    try:
        context = ssl.create_default_context(cafile=str(expanded))
    except (OSError, ssl.SSLError, ValueError):
        # The file exists and is readable but is not a loadable PEM bundle
        # (empty, truncated, wrong encoding). Never echo its content.
        logger.warning(
            "GigaChat CA bundle is not a loadable PEM bundle (%s); the "
            "provider stays up but chat and token requests fail closed "
            "until GIGA_CA_BUNDLE is fixed",
            expanded,
        )
        return True, f"GIGA_CA_BUNDLE is not a loadable PEM bundle: {expanded}"
    return context, None


def _json_error_message(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    error = value.get("error")
    if isinstance(error, dict):
        for key in ("message", "detail", "description"):
            message = error.get(key)
            if isinstance(message, str) and message.strip():
                return message.strip()
    for key in ("message", "detail", "description", "error"):
        message = value.get(key)
        if isinstance(message, str) and message.strip():
            return message.strip()
    return ""


def _short_error_detail(
    response: httpx.Response,
    body: bytes | str,
    secrets: Sequence[str],
) -> str:
    """Return a short, secret-free error detail without dumping HTML."""
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    text = text.strip()
    if not text:
        return ""
    content_type = response.headers.get("content-type", "").lower()
    detail = text
    if "json" in content_type or text.startswith("{"):
        with contextlib.suppress(ValueError):
            parsed = json.loads(text)
            detail = _json_error_message(parsed) or text
    detail = re.sub(r"<[^>]+>", " ", detail)
    detail = re.sub(r"\s+", " ", detail).strip()
    if len(detail) > MAX_ERROR_DETAIL_CHARS:
        detail = detail[:MAX_ERROR_DETAIL_CHARS] + "..."
    return _redact(detail, secrets)


def _upstream_message(
    status: int,
    response: httpx.Response,
    body: bytes | str,
    secrets: Sequence[str],
) -> str:
    detail = _short_error_detail(response, body, secrets)
    message = f"GigaChat upstream error (HTTP {status})"
    return f"{message}: {detail}" if detail else message


def _as_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _inline_error_details(payload: dict[str, Any]) -> tuple[int | None, str]:
    """Return ``(code, message)`` for a 2xx inline error envelope."""
    code = _as_code(payload.get("code")) or _as_code(payload.get("status"))
    for key in ("error", "detail", "message"):
        value = payload.get(key)
        if isinstance(value, dict):
            nested_code = _as_code(value.get("code")) or _as_code(value.get("status"))
            if nested_code is not None and code is None:
                code = nested_code
            message = _json_error_message(value) or _json_error_message(payload)
            if message:
                return nested_code or code, message
        elif isinstance(value, str) and value.strip():
            return code, value.strip()
    return code, _json_error_message(payload)


def _inline_native_error(
    code: int | None,
    message: str,
    *,
    retry_after: int | None = None,
) -> NativeError:
    """Map an explicit inline GigaChat error code to a structured NativeError."""
    if code in {401, 40003, 403}:
        status = 403 if code == 403 else 401
        return NativeError(
            status,
            f"GigaChat upstream authentication error: {message}",
            "upstream_auth_error",
            retry_after=retry_after,
            verification_reason="auth",
            verification_action="env_config",
        )
    if code == 429:
        return NativeError(
            429,
            f"GigaChat rate limit: {message}",
            "upstream_rate_limited",
            retry_after=retry_after,
        )
    return NativeError(
        502,
        f"GigaChat error: {message}",
        "upstream_error",
        retry_after=retry_after,
    )


def _has_usable_choices(payload: dict[str, Any]) -> bool:
    choices = payload.get("choices")
    return isinstance(choices, list) and any(isinstance(choice, dict) for choice in choices)


def _error_from_body(
    response: httpx.Response,
    body: bytes,
    secrets: Sequence[str],
) -> NativeError:
    """Map a 2xx non-SSE/inline-error body to a structured NativeError."""
    retry_after = retry_after_seconds(response)
    text = body.decode("utf-8", "replace")
    payload: Any = None
    with contextlib.suppress(ValueError):
        payload = json.loads(text)
    if isinstance(payload, dict):
        code, message = _inline_error_details(payload)
        detail = _redact(clean_inline_message(message), secrets)
        detail = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", detail)).strip()
        if not detail and code is not None:
            detail = f"upstream error (code {code})"
        if detail:
            return _inline_native_error(code, detail, retry_after=retry_after)
    detail = _short_error_detail(response, body, secrets)
    if not detail:
        return NativeError(
            502,
            "GigaChat returned an empty response",
            "upstream_error",
            retry_after=retry_after,
        )
    lowered = text.lower()
    hint = (
        " (HTML error page)"
        if any(marker in lowered for marker in ("<html", "<!doctype", "<body"))
        else ""
    )
    return NativeError(
        502,
        f"GigaChat returned an unexpected upstream response{hint}: {detail}",
        "upstream_error",
        retry_after=retry_after,
    )


def _request_arguments(arguments: Any) -> Any:
    """OpenAI sends tool arguments as a JSON string; legacy functions wants an object."""
    if isinstance(arguments, str):
        try:
            return json.loads(arguments)
        except ValueError:
            logger.warning(
                "native GigaChat: tool call arguments are not valid JSON; forwarding the raw string"
            )
            return arguments
    return arguments if arguments is not None else {}


def _response_arguments(arguments: Any) -> str:
    """Render legacy function_call arguments as an OpenAI JSON string."""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            # Documented fallback: forward the upstream string as-is.
            return arguments
    if arguments is None:
        return "{}"
    return json.dumps(arguments, ensure_ascii=False)


def _function_content(content: Any) -> str:
    """GigaChat requires ``function`` message content to be a valid JSON string.

    OpenAI tool output is free-form text, so plain text is encoded as a JSON
    string; content that already parses as JSON is forwarded unchanged.
    """
    if content is None:
        return json.dumps("", ensure_ascii=False)
    if isinstance(content, str):
        try:
            json.loads(content)
        except ValueError:
            return json.dumps(content, ensure_ascii=False)
        return content
    return json.dumps(content, ensure_ascii=False, default=str)


def _legacy_function_definitions(tools: list[Any]) -> list[dict[str, Any]]:
    functions: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name:
            continue
        parameters = function.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {"type": "object", "properties": {}}
        description = function.get("description")
        functions.append(
            {
                "name": name,
                "description": description if isinstance(description, str) else "",
                "parameters": parameters,
            }
        )
    return functions


def _translate_tool_choice(choice: Any, functions: list[Any]) -> Any:
    """Map OpenAI tool_choice to GigaChat legacy function_call."""
    if isinstance(choice, str) and choice in {"auto", "none"}:
        return choice
    if isinstance(choice, dict):
        function = choice.get("function")
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name:
            return {"name": name}
        logger.warning("native GigaChat: tool_choice has no function name; dropping function_call")
        return None
    if choice == "required":
        names = [
            function["name"]
            for function in functions
            if isinstance(function, dict) and isinstance(function.get("name"), str)
        ]
        if len(names) == 1:
            return {"name": names[0]}
        logger.warning(
            "native GigaChat: legacy functions have no 'required' mode; using 'auto' instead"
        )
        return "auto"
    logger.warning("native GigaChat: unsupported tool_choice dropped")
    return None


def _translate_assistant_tool_calls(
    message: dict[str, Any],
    resolved_names: dict[str, str],
) -> dict[str, Any]:
    calls = [call for call in message.get("tool_calls", []) if isinstance(call, dict)]
    if not calls:
        # An empty tool_calls list means "no tool calls"; drop the field instead
        # of forwarding an invalid/legacy shape and keep content untouched.
        return {
            key: value
            for key, value in message.items()
            if key not in {"tool_calls", "tool_call_id"}
        }
    if len(calls) > 1:
        logger.warning(
            "native GigaChat: legacy functions support one call per assistant "
            "message; sending the first of %d",
            len(calls),
        )
    first = calls[0] if calls else {}
    function = first.get("function") if isinstance(first.get("function"), dict) else {}
    name = function.get("name")
    if not isinstance(name, str) or not name:
        logger.warning("native GigaChat: assistant tool call has no function name; dropping it")
        name = None
    else:
        call_id = first.get("id")
        if isinstance(call_id, str) and call_id:
            resolved_names[call_id] = name

    translated = {
        key: value for key, value in message.items() if key not in {"tool_calls", "tool_call_id"}
    }
    if name is not None:
        translated["function_call"] = {
            "name": name,
            "arguments": _request_arguments(function.get("arguments")),
        }
    return translated


def _translate_tool_message(
    message: dict[str, Any],
    resolved_names: dict[str, str],
) -> dict[str, Any]:
    translated = {key: value for key, value in message.items() if key != "tool_call_id"}
    translated["role"] = "function"
    translated["content"] = _function_content(message.get("content"))
    current_name = message.get("name")
    if not isinstance(current_name, str) or not current_name:
        tool_call_id = message.get("tool_call_id")
        resolved = resolved_names.get(tool_call_id) if isinstance(tool_call_id, str) else None
        if resolved is not None:
            translated["name"] = resolved
        else:
            translated.pop("name", None)
            logger.warning(
                "native GigaChat: tool result has no resolvable function name; "
                "sending role=function without a name"
            )
    return translated


def _translate_function_message(message: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy ``role:"function"`` content to valid JSON without mutation."""
    translated = dict(message)
    translated["content"] = _function_content(message.get("content"))
    return translated


def _translate_messages(messages: list[Any]) -> list[Any]:
    resolved_names: dict[str, str] = {}
    translated: list[Any] = []
    for message in messages:
        if not isinstance(message, dict):
            translated.append(message)
            continue
        role = message.get("role")
        if role == "assistant" and isinstance(message.get("tool_calls"), list):
            translated.append(_translate_assistant_tool_calls(message, resolved_names))
        elif role == "tool":
            translated.append(_translate_tool_message(message, resolved_names))
        elif role == "function":
            translated.append(_translate_function_message(message))
        elif "tool_call_id" in message:
            translated.append(
                {key: value for key, value in message.items() if key != "tool_call_id"}
            )
        else:
            translated.append(message)
    return translated


def translate_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Translate OpenAI tools to GigaChat legacy functions.

    Returns the original object when there is nothing to translate so tool-free
    requests keep a byte-identical body. An empty or fully invalid ``tools``
    list is dropped instead of producing an empty GigaChat ``functions`` array.
    """
    tools = payload.get("tools")
    has_tools_key = "tools" in payload
    has_tools = isinstance(tools, list) and bool(tools)
    has_tool_choice = "tool_choice" in payload
    messages = payload.get("messages")
    needs_messages = isinstance(messages, list) and any(
        isinstance(message, dict)
        and (
            isinstance(message.get("tool_calls"), list)
            or message.get("role") in {"tool", "function"}
            or "tool_call_id" in message
        )
        for message in messages
    )
    if not has_tools_key and not has_tool_choice and not needs_messages:
        return payload

    body = {key: value for key, value in payload.items() if key != "tools"}
    functions = body.get("functions")
    if not isinstance(functions, list):
        functions = []
    if has_tools and not functions:
        functions = _legacy_function_definitions(tools)
        if functions:
            body["functions"] = functions
    if not functions:
        body.pop("functions", None)

    if has_tool_choice and "function_call" not in body:
        function_call = _translate_tool_choice(body.get("tool_choice"), functions)
        if function_call is not None:
            body["function_call"] = function_call
    body.pop("tool_choice", None)

    if isinstance(messages, list):
        body["messages"] = _translate_messages(messages)
    return body


def translate_response(data: dict[str, Any]) -> dict[str, Any]:
    """Convert GigaChat legacy function_call responses to OpenAI tool_calls."""
    choices = data.get("choices")
    if not isinstance(choices, list):
        return data
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        function_call = message.get("function_call")
        if not isinstance(function_call, dict):
            continue
        name = function_call.get("name")
        if not isinstance(name, str) or not name:
            # OpenAI clients cannot consume a nameless legacy function_call, so
            # fail closed instead of leaking the legacy shape.
            raise NativeError(
                502,
                "GigaChat returned a function_call without a name",
                "upstream_error",
            )
        call_id = function_call.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_{uuid.uuid4().hex}"
        message["tool_calls"] = [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": _response_arguments(function_call.get("arguments")),
                },
            }
        ]
        choice["finish_reason"] = "tool_calls"
        message.pop("function_call", None)
        message.pop("functions_state_id", None)
        choice.pop("functions_state_id", None)
    return data


def translate_stream_chunk(data: dict[str, Any]) -> bool:
    """Translate a legacy function_call delta in place; return whether it changed."""
    choices = data.get("choices")
    if not isinstance(choices, list):
        return False
    changed = False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        function_call = delta.get("function_call")
        if not isinstance(function_call, dict):
            continue
        name = function_call.get("name")
        if not isinstance(name, str) or not name:
            logger.warning(
                "native GigaChat: streaming function_call has no name; leaving the chunk unchanged"
            )
            continue
        call_id = function_call.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_{uuid.uuid4().hex}"
        delta["tool_calls"] = [
            {
                "index": 0,
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": _response_arguments(function_call.get("arguments")),
                },
            }
        ]
        choice["finish_reason"] = "tool_calls"
        delta.pop("function_call", None)
        delta.pop("functions_state_id", None)
        choice.pop("functions_state_id", None)
        changed = True
    return changed


def _translate_sse_line(line: bytes) -> bytes:
    """Translate one complete SSE line, preserving framing and line endings."""
    core = line
    ending = b""
    if core.endswith(b"\n"):
        core, ending = core[:-1], b"\n"
    if core.endswith(b"\r"):
        core, ending = core[:-1], b"\r" + ending
    if not core.startswith(b"data:"):
        return line
    raw = core[5:].strip()
    if not raw or raw == b"[DONE]":
        return line
    try:
        data = json.loads(raw)
    except ValueError:
        return line
    if not isinstance(data, dict) or not translate_stream_chunk(data):
        return line
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    return b"data: " + encoded + ending


class GigaTokenManager:
    """OAuth access-token cache shared by all requests.

    ``expires_at`` from the OAuth response is in epoch milliseconds. A missing
    or invalid value falls back to a 30-minute TTL. Tokens are refreshed 60
    seconds before expiry and concurrent callers share a single refresh.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        auth_key: str = "",
        client_id: str = "",
        client_secret: str = "",
        scope: str = DEFAULT_SCOPE,
        token_url: str = DEFAULT_TOKEN_URL,
        clock: Callable[[], float] = time.time,
        config_error: str | None = None,
    ) -> None:
        self.client = client
        self.auth_key = auth_key.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.scope = scope.strip() or DEFAULT_SCOPE
        self.token_url = token_url
        self.clock = clock
        self.config_error = config_error
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.auth_key or (self.client_id and self.client_secret))

    @property
    def token(self) -> str | None:
        return self._token

    def redaction_secrets(self) -> list[str]:
        values = [self.auth_key, self.client_id, self.client_secret, self._token or ""]
        if self.client_id and self.client_secret:
            credentials = f"{self.client_id}:{self.client_secret}".encode()
            values.append(base64.b64encode(credentials).decode())
        return [value for value in values if value]

    def _secrets(self) -> list[str]:
        return self.redaction_secrets()

    def _authorization(self) -> str:
        if self.config_error:
            raise NativeError(
                503,
                self.config_error,
                "provider_not_configured",
                verification_reason="auth",
                verification_action="env_config",
            )
        if self.auth_key:
            return f"Bearer {self.auth_key}"
        if self.client_id and self.client_secret:
            credentials = f"{self.client_id}:{self.client_secret}".encode()
            return "Basic " + base64.b64encode(credentials).decode()
        raise NativeError(
            503,
            "GigaChat credentials are not configured. Set GIGA_AUTH_KEY or "
            "GIGA_CLIENT_ID and GIGA_CLIENT_SECRET.",
            "provider_not_configured",
            verification_reason="auth",
            verification_action="env_config",
        )

    def _fresh(self, now: float) -> bool:
        return bool(self._token) and now < self._expires_at - TOKEN_REFRESH_MARGIN_SECONDS

    async def access_token(self) -> str:
        self._authorization()
        if self._fresh(self.clock()):
            assert self._token is not None
            return self._token
        async with self._lock:
            if self._fresh(self.clock()):
                assert self._token is not None
                return self._token
            return await self._refresh_locked()

    async def force_refresh(self, used_token: str | None = None) -> str:
        """Refresh after a 401, unless another caller already replaced ``used_token``."""
        self._authorization()
        async with self._lock:
            if (
                used_token is not None
                and self._token
                and self._token != used_token
                and self._fresh(self.clock())
            ):
                return self._token
            return await self._refresh_locked()

    async def _refresh_locked(self) -> str:
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "RqUID": str(uuid.uuid4()),
            "Authorization": self._authorization(),
        }
        try:
            response = await self.client.post(
                self.token_url,
                headers=headers,
                data={"scope": self.scope},
            )
        except httpx.HTTPError as exc:
            raise NativeError(
                503,
                f"GigaChat OAuth request failed: {type(exc).__name__}",
                "upstream_unavailable",
            ) from exc

        if response.status_code >= 400:
            body = await read_bounded_body(response)
            message = _upstream_message(
                response.status_code,
                response,
                body,
                self._secrets(),
            )
            retry_after = retry_after_seconds(response)
            status = response.status_code
            await response.aclose()
            if status in {401, 403}:
                raise NativeError(
                    502,
                    message,
                    "upstream_auth_error",
                    retry_after=retry_after,
                    verification_reason="auth",
                    verification_action="env_config",
                )
            if status == 429:
                raise NativeError(
                    429,
                    message,
                    "upstream_rate_limited",
                    retry_after=retry_after,
                )
            if status >= 500:
                raise NativeError(
                    503,
                    message,
                    "upstream_unavailable",
                    retry_after=retry_after,
                )
            raise NativeError(
                502,
                message,
                "upstream_error",
                retry_after=retry_after,
            )

        try:
            data = response.json()
        except ValueError:
            await response.aclose()
            raise NativeError(
                502,
                "GigaChat OAuth returned a non-JSON response",
                "upstream_error",
            ) from None
        await response.aclose()

        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise NativeError(
                502,
                "GigaChat OAuth response has no access_token",
                "upstream_error",
            )

        now = self.clock()
        expires_at = now + DEFAULT_TOKEN_TTL_SECONDS
        raw_expires = data.get("expires_at") if isinstance(data, dict) else None
        if raw_expires is not None:
            with contextlib.suppress(TypeError, ValueError, OverflowError):
                parsed = float(raw_expires) / 1000.0
                if parsed > now:
                    expires_at = parsed
        self._token = token.strip()
        self._expires_at = expires_at
        return self._token


class GigaCompletion:
    """An already-opened upstream response whose bytes are forwarded as-is."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self._closed = False

    async def chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self.response.aiter_bytes():
            if chunk:
                yield chunk

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.response.aclose()


class GigaService:
    def __init__(
        self,
        *,
        auth_key: str = "",
        client_id: str = "",
        client_secret: str = "",
        scope: str = DEFAULT_SCOPE,
        token_url: str = DEFAULT_TOKEN_URL,
        base_url: str = DEFAULT_BASE_URL,
        ca_bundle: Path | None = None,
        verify_ssl: bool = True,
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        token_transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        client_factory: ClientFactory = build_http_client,
        model: str = DEFAULT_MODEL,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.chat_url = f"{self.base_url}/chat/completions"
        self.model = model
        self.auth_key = auth_key.strip()
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.ca_bundle = ca_bundle
        self.verify_ssl = verify_ssl
        self.verify, self.config_error = resolve_giga_verify(verify_ssl, ca_bundle)
        self._client = client_factory(
            transport=transport,
            verify=self.verify,
            timeout_seconds=timeout_seconds,
        )
        # OAuth traffic must stay off the egress proxy pool: the token request
        # carries the provider credentials and is never routed through it.
        self._token_client = client_factory(
            transport=token_transport,
            verify=self.verify,
            timeout_seconds=timeout_seconds,
        )
        self.tokens = GigaTokenManager(
            self._token_client,
            auth_key=self.auth_key,
            client_id=self.client_id,
            client_secret=self.client_secret,
            scope=scope,
            token_url=token_url,
            clock=clock,
            config_error=self.config_error,
        )
        self._closed = False

    @property
    def configured(self) -> bool:
        return self.tokens.configured

    def _secrets(self) -> list[str]:
        return self.tokens.redaction_secrets()

    def _chat_headers(self, token: str, *, stream: bool) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        }

    async def _send_once(
        self,
        payload: dict[str, Any],
        token: str,
        *,
        stream: bool,
    ) -> httpx.Response:
        request = self._client.build_request(
            "POST",
            self.chat_url,
            headers=self._chat_headers(token, stream=stream),
            json=payload,
        )
        return await self._client.send(request, stream=True)

    async def _send(self, payload: dict[str, Any], *, stream: bool) -> httpx.Response:
        token = await self.tokens.access_token()
        response = await self._send_once(payload, token, stream=stream)
        if response.status_code == 401:
            await response.aclose()
            token = await self.tokens.force_refresh(token)
            response = await self._send_once(payload, token, stream=stream)
        return response

    async def _raise_for_error(self, response: httpx.Response) -> None:
        status = response.status_code
        retry_after = retry_after_seconds(response)
        body = await read_bounded_body(response)
        message = _upstream_message(status, response, body, self._secrets())
        await response.aclose()
        if status in {401, 403}:
            raise NativeError(
                status,
                message,
                "upstream_auth_error",
                retry_after=retry_after,
                verification_reason="auth",
                verification_action="env_config",
            )
        if status == 429:
            raise NativeError(429, message, "upstream_rate_limited", retry_after=retry_after)
        if status >= 500:
            raise NativeError(502, message, "upstream_error")
        raise NativeError(status, message, "upstream_error", retry_after=retry_after)

    async def chat(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = translate_request(payload)
        response = await self._send(payload, stream=False)
        if response.status_code >= 400:
            await self._raise_for_error(response)
        try:
            body = await read_bounded_body(response, limit=MAX_JSON_BODY_BYTES)
        finally:
            await response.aclose()
        if not body.strip():
            raise NativeError(
                502,
                "GigaChat returned an empty response",
                "upstream_error",
            )
        try:
            data = json.loads(body)
        except ValueError:
            raise _error_from_body(response, body, self._secrets()) from None
        if not isinstance(data, dict):
            raise NativeError(
                502,
                "GigaChat returned an unexpected JSON value",
                "upstream_error",
            )
        if not _has_usable_choices(data):
            raise _error_from_body(response, body, self._secrets())
        return translate_response(data)

    async def open_stream(self, payload: dict[str, Any]) -> GigaCompletion:
        payload = translate_request(payload)
        response = await self._send(payload, stream=True)
        if response.status_code >= 400:
            await self._raise_for_error(response)
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code == 204 or "text/event-stream" not in content_type:
            try:
                body = await read_bounded_body(response)
            finally:
                await response.aclose()
            raise _error_from_body(response, body, self._secrets())
        return GigaCompletion(response)

    async def stream_chat(self, completion: GigaCompletion) -> AsyncIterator[bytes]:
        buffer = b""
        saw_data = False
        try:
            async for chunk in completion.chunks():
                if b"\n" not in chunk and len(buffer) + len(chunk) > MAX_SSE_LINE_BYTES:
                    raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
                buffer += chunk
                while (index := buffer.find(b"\n")) >= 0:
                    if index + 1 > MAX_SSE_LINE_BYTES:
                        raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
                    line = buffer[: index + 1]
                    buffer = buffer[index + 1 :]
                    saw_data = saw_data or line.lstrip().startswith(b"data:")
                    yield _translate_sse_line(line)
                if len(buffer) > MAX_SSE_LINE_BYTES:
                    raise NativeError(502, "Upstream SSE line is too large", "upstream_error")
            if buffer:
                saw_data = saw_data or buffer.lstrip().startswith(b"data:")
                yield _translate_sse_line(buffer)
            if not saw_data:
                yield openai_error_event(
                    "GigaChat returned an empty stream",
                    "upstream_error",
                )
                yield b"data: [DONE]\n\n"
        except NativeError as exc:
            logger.warning("native GigaChat stream rejected: %s", exc.code)
            yield openai_error_event(exc.message, exc.code)
            yield b"data: [DONE]\n\n"
        except httpx.HTTPError as exc:
            failure = native_network_error("GigaChat", exc)
            logger.warning("native GigaChat stream error: %s", type(exc).__name__)
            yield openai_error_event(failure.message, failure.code)
            yield b"data: [DONE]\n\n"
        finally:
            await completion.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        results = await asyncio.gather(
            self._client.aclose(),
            self._token_client.aclose(),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                logger.warning(
                    "native GigaChat client close failed: %s",
                    type(result).__name__,
                )


def _native_error_response(exc: NativeError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status_code,
        content=native_error_body(exc),
        headers=headers,
    )


def create_giga_app(
    *,
    auth_key: str = "",
    client_id: str = "",
    client_secret: str = "",
    scope: str = DEFAULT_SCOPE,
    token_url: str = DEFAULT_TOKEN_URL,
    base_url: str = DEFAULT_BASE_URL,
    ca_bundle: Path | None = None,
    verify_ssl: bool = True,
    timeout_seconds: float = 120.0,
    model: str = DEFAULT_MODEL,
    transport: httpx.AsyncBaseTransport | None = None,
    token_transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
    client_factory: ClientFactory = build_http_client,
) -> FastAPI:
    service = GigaService(
        auth_key=auth_key,
        client_id=client_id,
        client_secret=client_secret,
        scope=scope,
        token_url=token_url,
        base_url=base_url,
        ca_bundle=ca_bundle,
        verify_ssl=verify_ssl,
        timeout_seconds=timeout_seconds,
        transport=transport,
        token_transport=token_transport,
        clock=clock,
        client_factory=client_factory,
        model=model,
    )
    app = FastAPI()

    async def close() -> None:
        await service.aclose()

    app.state.service = service
    app.state.close = close
    app.state.default_model = model

    @app.get("/health")
    async def health() -> JSONResponse:
        configured = service.configured
        healthy = configured and service.config_error is None
        content: dict[str, Any] = {"healthy": healthy, "mode": "native-giga"}
        if service.config_error:
            content["detail"] = service.config_error
        return JSONResponse(
            status_code=200 if healthy else 503,
            content=content,
        )

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {
                    "id": model_id,
                    "object": "model",
                    "created": 0,
                    "owned_by": "giga",
                }
                for model_id in GIGA_MODELS
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Any:
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"error": {"message": "Invalid JSON", "type": "invalid_request_error"}},
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "Request body must be an object",
                        "type": "invalid_request_error",
                    }
                },
            )
        if not isinstance(payload.get("messages"), list) or not payload["messages"]:
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": "messages must be a non-empty array",
                        "type": "invalid_request_error",
                    }
                },
            )
        try:
            if service.config_error:
                raise NativeError(
                    503,
                    service.config_error,
                    "provider_not_configured",
                    verification_reason="auth",
                    verification_action="env_config",
                )
            if not service.configured:
                raise NativeError(
                    503,
                    "GigaChat credentials are not configured. Set GIGA_AUTH_KEY or "
                    "GIGA_CLIENT_ID and GIGA_CLIENT_SECRET.",
                    "provider_not_configured",
                    verification_reason="auth",
                    verification_action="env_config",
                )
            if payload.get("stream") is True:
                completion = await service.open_stream(payload)
                return StreamingResponse(
                    service.stream_chat(completion),
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                )
            return JSONResponse(content=await service.chat(payload))
        except NativeError as exc:
            return _native_error_response(exc)
        except httpx.HTTPError as exc:
            failure = native_network_error("GigaChat", exc)
            logger.warning("native GigaChat network error: %s", type(exc).__name__)
            return JSONResponse(
                status_code=failure.status_code,
                content=native_error_body(failure),
            )
        except Exception:
            logger.exception("native GigaChat error")
            return JSONResponse(
                status_code=502,
                content={
                    "error": {
                        "message": "Native GigaChat error",
                        "type": "upstream_error",
                        "code": "native_error",
                        "param": None,
                    }
                },
            )

    return app
