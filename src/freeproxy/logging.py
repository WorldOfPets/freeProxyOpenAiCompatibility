from __future__ import annotations

import json
import logging
import sys
import threading
from collections import deque
from datetime import UTC, datetime
from typing import Any

from .cli_io import make_output_robust
from .sanitize import redact_text

_EXTRA_FIELDS = (
    "request_id",
    "client",
    "method",
    "path",
    "provider",
    "model",
    "status_code",
    "duration_ms",
    "upstream_status",
    "stream",
    "route",
    "rate_limit_profile",
    "provider_rate_limit_profile",
    "event",
    "verification_id",
    "reason",
    "action",
    "status",
    "state",
    "actor",
    "attempt",
)

_LOG_BUFFER_SIZE = 500
_LOG_BUFFER_MESSAGE_LIMIT = 2000
_LEVELS = {"critical", "error", "warning", "info", "debug", "notset"}


_STRUCTURED_ID_FIELDS = {"request_id", "verification_id"}
_EXCEPTION_TEXT_LIMIT = 8000


def _redacted_message(record: logging.LogRecord) -> str:
    return redact_text(record.getMessage(), limit=_LOG_BUFFER_MESSAGE_LIMIT)


def _redacted_extra(field: str, value: Any) -> Any:
    # Structured correlation IDs are not credentials and are needed to match a
    # UI log line with /admin/status and upstream requests.
    return _safe_extra(value, redact_bare_tokens=field not in _STRUCTURED_ID_FIELDS)


def _redacted_exception(formatter: logging.Formatter, record: logging.LogRecord) -> str | None:
    if not record.exc_info:
        return None
    rendered = formatter.formatException(record.exc_info)
    return redact_text(rendered, limit=_EXCEPTION_TEXT_LIMIT)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": _redacted_message(record),
        }
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = _redacted_extra(field, value)
        exception = _redacted_exception(self, record)
        if exception is not None:
            payload["exception"] = exception
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _escape_control_chars(value: Any) -> str:
    """Render a log extra so it can never start a new stdout line.

    Text output is line-oriented: a value with ``\\r``, ``\\n``, ``\\t`` or any
    other control character must stay on the line that owns the field. Printable
    Unicode (Cyrillic, CJK, ...) is left untouched.
    """
    parts: list[str] = []
    for char in str(value):
        code = ord(char)
        if char == "\n":
            parts.append("\\n")
        elif char == "\r":
            parts.append("\\r")
        elif char == "\t":
            parts.append("\\t")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            parts.append(f"\\x{code:02x}")
        elif code in (0x2028, 0x2029):
            parts.append(f"\\u{code:04x}")
        else:
            parts.append(char)
    return "".join(parts)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%dT%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record, self.datefmt)
        base = f"{timestamp} {record.levelname} {record.name} {_redacted_message(record)}"
        extras = []
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                extras.append(f"{field}={_escape_control_chars(_redacted_extra(field, value))}")
        line = f"{base} {' '.join(extras)}".rstrip()
        exception = _redacted_exception(self, record)
        if exception is not None:
            line = f"{line}\n{exception}"
        if record.stack_info:
            stack = redact_text(self.formatStack(record.stack_info), limit=_EXCEPTION_TEXT_LIMIT)
            line = f"{line}\n{stack}"
        return line


def _record_ts(record: logging.LogRecord) -> str:
    try:
        moment = datetime.fromtimestamp(record.created, UTC)
    except (OverflowError, OSError, ValueError):
        moment = datetime.now(UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_extra(value: Any, *, redact_bare_tokens: bool = True) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    return redact_text(value, limit=500, redact_bare_tokens=redact_bare_tokens)


def _record_payload(record: logging.LogRecord, seq: int) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "seq": seq,
        "ts": _record_ts(record),
        "level": record.levelname.lower(),
        "logger": record.name,
        "message": _redacted_message(record),
    }
    for field in _EXTRA_FIELDS:
        value = getattr(record, field, None)
        if value is not None:
            payload[field] = _redacted_extra(field, value)
    if record.exc_info and record.exc_info[0] is not None:
        payload["exception_type"] = record.exc_info[0].__name__
    return payload


class LogBuffer:
    """Bounded, thread-safe ring buffer of sanitized log records.

    Entries are numbered with a monotonically increasing ``seq`` so the UI can
    poll ``after=<seq>`` without gaps.  Tracebacks, pending prompts and request
    bodies are never stored: only the redacted message, allowlisted extras and
    the exception *type*.
    """

    def __init__(self, maxlen: int = _LOG_BUFFER_SIZE) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be >= 1")
        self._entries: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._seq = 0
        self._lock = threading.Lock()

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def add(self, record: logging.LogRecord) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            payload = _record_payload(record, self._seq)
            self._entries.append(payload)
            return dict(payload)

    def page(
        self,
        *,
        after: int = 0,
        limit: int = 100,
        level: str | None = None,
        provider: str | None = None,
        tail: bool = False,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Return entries, next cursor and buffer size from one locked view.

        ``tail=True`` returns the newest matching window in chronological
        order (highest ``seq`` last) and advances the cursor to the buffer's
        latest ``seq`` so a later ``after=<next_after>`` poll only sees newer
        entries.
        """
        limit = max(1, min(int(limit), 200))
        wanted_level = (level or "").strip().lower()
        if wanted_level and wanted_level not in _LEVELS:
            wanted_level = ""
        wanted_provider = (provider or "").strip()
        with self._lock:
            result: list[dict[str, Any]] = []
            if tail:
                matches: list[dict[str, Any]] = []
                for entry in reversed(self._entries):
                    if wanted_level and entry["level"] != wanted_level:
                        continue
                    if wanted_provider and str(entry.get("provider") or "") != wanted_provider:
                        continue
                    matches.append(dict(entry))
                    if len(matches) >= limit:
                        break
                result = list(reversed(matches))
                next_after = self._entries[-1]["seq"] if self._entries else after
                return result, max(after, next_after), len(self._entries)
            for entry in self._entries:
                if entry["seq"] <= after:
                    continue
                if wanted_level and entry["level"] != wanted_level:
                    continue
                if wanted_provider and str(entry.get("provider") or "") != wanted_provider:
                    continue
                result.append(dict(entry))
                if len(result) >= limit:
                    break
            if result:
                next_after = result[-1]["seq"]
            elif self._entries:
                next_after = self._entries[-1]["seq"]
            else:
                next_after = after
            return result, max(after, next_after), len(self._entries)

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(entry) for entry in self._entries]


class LogBufferHandler(logging.Handler):
    """Feed :class:`LogBuffer` from the root logger."""

    def __init__(self, buffer: LogBuffer) -> None:
        super().__init__()
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        # The UI polls its own log endpoint every couple of seconds; storing
        # those access-log records would evict real entries from the ring
        # buffer. stdout access logging remains unchanged.
        if getattr(record, "path", "") == "/ui/api/logs":
            return
        try:
            self.buffer.add(record)
        except Exception:  # noqa: BLE001 - logging must never break the caller
            self.handleError(record)


def configure_logging(level: str = "INFO", log_format: str = "json") -> LogBuffer:
    # Log messages may contain non-ASCII text (provider names, paths, prompts).
    make_output_robust()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    buffer = LogBuffer()
    buffer_handler = LogBufferHandler(buffer)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.addHandler(buffer_handler)
    root.setLevel(level.upper())

    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(level.upper())
    # Audit events (verification sessions, manual logins) must survive an
    # operator who sets FP_LOG_LEVEL=WARNING for the noisy request logs.
    logging.getLogger("freeproxy.audit").setLevel(logging.INFO)
    return buffer


__all__ = [
    "JsonFormatter",
    "LogBuffer",
    "LogBufferHandler",
    "TextFormatter",
    "configure_logging",
    "_EXTRA_FIELDS",
]
