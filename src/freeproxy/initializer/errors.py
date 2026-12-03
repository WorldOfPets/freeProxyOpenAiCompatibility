"""Errors raised by the Smart Setup wizard."""

from __future__ import annotations


class InitializerError(Exception):
    """A user-facing failure with an actionable hint."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class WizardCancelled(InitializerError):
    """Raised when the user interrupts the wizard (Ctrl+C or a declined prompt)."""

    def __init__(self, message: str = "Настройка отменена.") -> None:
        super().__init__(message)
