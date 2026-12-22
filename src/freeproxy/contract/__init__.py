"""Stable JSON machine contract for desktop clients (``freeproxy-ctl``)."""

from __future__ import annotations

from .envelope import SCHEMA_VERSION, ContractError

__all__ = ["SCHEMA_VERSION", "ContractError"]
