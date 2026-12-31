"""Resolve the wizard's non-secret preference against the current model registry."""

from __future__ import annotations

import os
from collections.abc import Collection
from typing import Any

from . import paths
from .config import ProviderConfig


def preferred_provider_id() -> str | None:
    from .contract.desktop import SettingsError, load_settings

    if not paths.is_portable() or os.environ.get("FREEPROXY_DESKTOP") != "1":
        return None
    try:
        provider_id = load_settings()["default_provider"]
    except SettingsError:
        # Preferences are optional. Never use an unreadable or unsafe settings file.
        return None
    return provider_id if isinstance(provider_id, str) else None


def preferred_route(provider: ProviderConfig | None, models: Collection[str]) -> str | None:
    if provider is None or not provider.enabled or not models:
        return None
    model = provider.default_model if provider.default_model in models else min(models)
    return f"{provider.route_prefix}/{model}"


def select_opencode_default(config: dict[str, Any], provider: ProviderConfig, route: str) -> bool:
    """Set a default only in a freshly generated config; keep model-specific metadata."""
    providers = config.get("providers")
    freeproxy = providers.get("freeproxy") if isinstance(providers, dict) else None
    models = freeproxy.get("models") if isinstance(freeproxy, dict) else None
    if not isinstance(models, dict):
        return False
    for key, entry in models.items():
        if isinstance(entry, dict) and entry.get("modelID") == route:
            config["model"] = f"freeproxy/{key}"
            return True
    key = f"desktop-{provider.id}"
    while key in models:
        key += "-default"
    models[key] = {
        "name": route,
        "modelID": route,
        "capabilities": {
            "tools": provider.supports_tools,
            "input": ["text"],
            "output": ["text"],
            "freeform": [],
        },
    }
    config["model"] = f"freeproxy/{key}"
    return True
