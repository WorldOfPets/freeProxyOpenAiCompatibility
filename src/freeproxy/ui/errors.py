from __future__ import annotations


class UIError(Exception):
    """A safe, operator-facing UI error rendered as HTML or JSON.

    ``message`` never contains request bodies, paths from exceptions or
    credentials: routes construct it explicitly.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        code: str = "ui_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


__all__ = ["UIError"]
