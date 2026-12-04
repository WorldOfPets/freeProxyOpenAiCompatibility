from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from .cli_io import make_output_robust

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
    "actor",
    "attempt",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s", "%Y-%m-%dT%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = []
        for field in _EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                extras.append(f"{field}={value}")
        return f"{base} {' '.join(extras)}".rstrip()


def configure_logging(level: str = "INFO", log_format: str = "json") -> None:
    # Log messages may contain non-ASCII text (provider names, paths, prompts).
    make_output_robust()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())

    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(level.upper())
    # Audit events (verification sessions, manual logins) must survive an
    # operator who sets FP_LOG_LEVEL=WARNING for the noisy request logs.
    logging.getLogger("freeproxy.audit").setLevel(logging.INFO)
