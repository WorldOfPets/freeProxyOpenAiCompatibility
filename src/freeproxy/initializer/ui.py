"""Console helpers for the Smart Setup wizard.

Everything the user reads is Russian. The module never prints secret values:
callers pass only paths, flags, lengths and status codes. Colour is opt-in and
is suppressed automatically for non-terminals or when ``NO_COLOR`` is set, so
captured/redirected output stays clean ASCII-free of escape sequences.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable
from typing import TextIO

_STYLES = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "red": "\033[31m",
    "cyan": "\033[36m",
}

_STATUS_MARKERS = {
    "ok": ("\u2714", "green"),  # ✔
    "warn": ("\u26a0", "yellow"),  # ⚠
    "error": ("\u2716", "red"),  # ✖
    "skip": ("\u2013", "dim"),  # –
    "info": ("\u2022", "cyan"),  # •
}


def supports_color(stream: TextIO | None = None) -> bool:
    """True only when *stream* is a terminal and ``NO_COLOR`` is unset."""
    target = stream if stream is not None else sys.stdout
    return bool(getattr(target, "isatty", lambda: False)()) and "NO_COLOR" not in os.environ


class Console:
    """Thin, mockable wrapper around stdout/stderr with optional colour."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        err: TextIO | None = None,
        color: bool | None = None,
    ) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.err = err if err is not None else sys.stderr
        self.color = supports_color(self.stream) if color is None else color

    # -- low level -------------------------------------------------------
    def paint(self, text: str, style: str) -> str:
        if not self.color or style not in _STYLES:
            return text
        return f"{_STYLES[style]}{text}{_STYLES['reset']}"

    def line(self, text: str = "") -> None:
        print(text, file=self.stream)

    def error_line(self, text: str) -> None:
        print(text, file=self.err)

    # -- structured output ----------------------------------------------
    def heading(self, text: str) -> None:
        self.line()
        self.line(self.paint(text, "bold"))

    def stage(self, number: int, total: int, title: str) -> None:
        label = f"[{number}/{total}]"
        self.line()
        self.line(f"{self.paint(label, 'cyan')} {self.paint(title, 'bold')}")

    def progress(self, number: int, total: int) -> None:
        """Render a text progress bar (never relies on ANSI to work)."""
        total = max(total, 1)
        filled = max(0, min(number, total))
        width = 20
        bar = "\u2588" * round(width * filled / total)
        bar = bar.ljust(width, "\u2591")
        self.line(f"  {self.paint(bar, 'green')} {number}/{total}")

    def status(self, level: str, text: str, detail: str | None = None) -> None:
        marker, style = _STATUS_MARKERS.get(level, _STATUS_MARKERS["info"])
        suffix = f"  {self.paint(detail, 'dim')}" if detail else ""
        self.line(f"  {self.paint(marker, style)} {text}{suffix}")

    def ok(self, text: str, detail: str | None = None) -> None:
        self.status("ok", text, detail)

    def warn(self, text: str, detail: str | None = None) -> None:
        self.status("warn", text, detail)

    def error(self, text: str, detail: str | None = None) -> None:
        self.status("error", text, detail)

    def skip(self, text: str, detail: str | None = None) -> None:
        self.status("skip", text, detail)

    def info(self, text: str, detail: str | None = None) -> None:
        self.status("info", text, detail)

    def bullet_list(self, items: Iterable[str]) -> None:
        for item in items:
            self.line(f"  {self.paint('\u2022', 'cyan')} {item}")


def is_interactive(stream: TextIO | None = None) -> bool:
    """True when *stream* (default stdin) is a real terminal."""
    target = stream if stream is not None else sys.stdin
    return bool(getattr(target, "isatty", lambda: False)())


def banner(version: str = "") -> list[str]:
    """Welcome banner lines (Russian, plain text)."""
    title = "FreeProxyAPI - Smart Setup"
    if version:
        title = f"{title} (версия {version})"
    return [
        "=" * 60,
        f"  {title}",
        "=" * 60,
        "",
        "  Пошаговый помощник: окружение -> конфигурация -> провайдеры",
        "  -> AI-клиент -> запуск -> проверка.",
        "  Секреты не печатаются. В любой момент можно нажать Ctrl+C.",
    ]
