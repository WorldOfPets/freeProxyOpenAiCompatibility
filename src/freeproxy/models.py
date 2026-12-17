"""List configured models and aliases without guessing.

``freeproxy-models`` answers "which models can I call?" from two sources:

* the local provider registry (``config/providers.json`` via ``Settings``) which
  defines aliases, providers, their route prefixes and static model lists;
* the running gateway's ``GET /v1/models``, which is what clients actually see
  after background model discovery.

The gateway probe is short (3 s), does not follow redirects and ignores proxy
environment variables. When the gateway is unreachable the command falls back
to local configuration and prints a note. Key values are never printed: the
first client key is only used in the ``Authorization`` header of the probe.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from pydantic import ValidationError

from .cli_io import (
    JsonErrorArgumentParser,
    emit_json_error,
    json_dumps,
    make_output_robust,
)
from .config import (
    ConfigurationError,
    ProviderConfig,
    Settings,
    load_proxy_config,
    validation_errors,
)
from .http_safety import InsecureHTTPError, check_http_key_safety

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
NETWORK_TIMEOUT_SECONDS = 3.0
_WILDCARD_HOSTS = {"0.0.0.0", "::", "*"}


class ModelsError(Exception):
    """A user-facing settings or configuration failure (exit 1)."""


class UsageError(ModelsError):
    """A user-facing argument failure (exit 2)."""


def _read_error(exc: BaseException) -> str:
    if isinstance(exc, UnicodeError):
        return "not valid UTF-8"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _read_env(root: Path) -> tuple[dict[str, str], str | None]:
    """Return .env values overlaid with the process environment."""
    values: dict[str, str] = {}
    error: str | None = None
    path = root / ".env"
    if path.is_file():
        try:
            loaded = dotenv_values(path)
        except (OSError, UnicodeError) as exc:
            error = f"cannot read {path}: {_read_error(exc)}"
        else:
            values = {str(key): str(value) for key, value in loaded.items() if value is not None}
    values.update(os.environ)
    return values, error


def _load_settings(root: Path) -> tuple[Settings | None, str | None]:
    env_file = root / ".env"
    try:
        settings = Settings(_env_file=str(env_file) if env_file.is_file() else None)
    except ValidationError as exc:
        errors = validation_errors(exc)
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg", "invalid value")).removeprefix("Value error, ")
        detail = f"{location}: {message}" if location else message
        return None, detail
    except (OSError, UnicodeError) as exc:
        return None, f"cannot load settings from {env_file}: {_read_error(exc)}"
    return settings, None


def _resolve_path(root: Path, value: Path | str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _gateway_base(host: str, port: int) -> str:
    if host in _WILDCARD_HOSTS:
        host = DEFAULT_HOST
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _new_client() -> httpx.Client:
    return httpx.Client(
        timeout=NETWORK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    )


def _fetch_advertised(base_url: str, api_key: str) -> tuple[list[str], str | None]:
    """Return (model ids, note). A note means the local fallback was used."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        with _new_client() as client:
            response = client.get(f"{base_url}/v1/models", headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, UnicodeError):
        return [], "шлюз недоступен, показаны локальные данные"

    if not 200 <= response.status_code < 300:
        return [], f"шлюз ответил HTTP {response.status_code}, показаны локальные данные"

    try:
        payload = response.json()
    except ValueError:
        return [], "некорректный ответ /v1/models, показаны локальные данные"

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return [], "некорректный ответ /v1/models, показаны локальные данные"

    model_ids: list[str] = []
    for item in data:
        model_id = item.get("id") if isinstance(item, dict) else item
        if isinstance(model_id, str) and model_id:
            model_ids.append(model_id)
    return model_ids, None


def _provider_payload(provider: ProviderConfig) -> dict[str, Any]:
    return {
        "id": provider.id,
        "prefix": provider.route_prefix,
        "enabled": provider.enabled,
        "models": list(provider.models),
        "default_model": provider.default_model,
    }


def collect(
    *,
    include_network: bool = True,
    cwd: Path | None = None,
    provider: str | None = None,
    allow_insecure_http: bool = False,
) -> dict[str, Any]:
    """Build the report payload. Raises :class:`ModelsError` on bad config."""
    root = (cwd if cwd is not None else Path.cwd()).resolve()
    raw, env_error = _read_env(root)
    settings, settings_error = _load_settings(root)
    if settings_error is None and env_error is not None:
        settings_error = env_error
    if settings_error is not None or settings is None:
        raise ModelsError(f"settings: {settings_error or 'cannot load settings'}")

    providers_file = _resolve_path(root, settings.providers_file)
    try:
        config = load_proxy_config(
            providers_file,
            env=raw,
            auth_store=settings.auth_store_path,
        )
    except ConfigurationError as exc:
        raise ModelsError(f"config: {exc}") from None
    except (OSError, UnicodeError) as exc:
        raise ModelsError(f"config: cannot read {providers_file}: {_read_error(exc)}") from None

    providers = [_provider_payload(item) for item in config.providers]
    if provider is not None:
        selected = [item for item in providers if provider in {item["id"], item["prefix"]}]
        if not selected:
            available = ", ".join(item["id"] for item in providers) or "none"
            raise UsageError(f"unknown provider '{provider}' (available: {available})")
        providers = selected

    aliases = {name: list(targets) for name, targets in sorted(config.aliases.items())}

    advertised: list[str] = []
    note: str | None = None
    source = "local"
    if include_network:
        base_url = _gateway_base(settings.host, settings.port)
        api_key = settings.api_key_list[0] if settings.api_key_list else ""
        warning = check_http_key_safety(
            base_url,
            has_secret=bool(api_key.strip()),
            allow_insecure_http=allow_insecure_http,
        )
        if warning:
            print(warning, file=sys.stderr)
        advertised, note = _fetch_advertised(base_url, api_key)
        if note is None:
            source = "gateway"

    return {
        "aliases": aliases,
        "providers": providers,
        "advertised": advertised,
        "source": source,
        "default_alias": settings.default_alias,
        "note": note,
    }


def render(data: Mapping[str, Any], *, aliases_only: bool = False) -> str:
    """Render the report in Russian for humans."""
    aliases = data["aliases"]
    providers = data["providers"]
    lines = ["FreeProxyAPI models", ""]
    note = data.get("note")
    if note:
        lines.extend([f"Примечание: {note}", ""])

    lines.append("Alias'ы")
    if not aliases:
        lines.append("  нет alias'ов")
    else:
        for name, targets in aliases.items():
            lines.append(f"  {name}: {' -> '.join(targets)}")
    lines.append(f"  default: {data['default_alias']}")

    if not aliases_only:
        lines.extend(["", "Модели по провайдерам"])
        if not providers:
            lines.append("  нет провайдеров")
        for item in providers:
            enabled = "да" if item["enabled"] else "нет"
            lines.append(
                f"  {item['id']}  prefix={item['prefix']}  enabled={enabled}  "
                f"моделей: {len(item['models'])}"
            )
            if item["models"]:
                lines.extend(f"    {model}" for model in item["models"])
            else:
                lines.append("    (статический список не задан)")
            lines.append(f"    default: {item['default_model']}")

    lines.extend(["", "Итого"])
    if not aliases_only:
        enabled_count = sum(1 for item in providers if item["enabled"])
        model_count = sum(len(item["models"]) for item in providers)
        lines.append(f"  Провайдеров: {len(providers)} (включено {enabled_count})")
        lines.append(f"  Моделей в конфиге: {model_count}")
        if data["source"] == "gateway":
            lines.append(f"  Рекламируется шлюзом: {len(data['advertised'])}")
        elif note:
            lines.append("  Рекламируется шлюзом: недоступно")
        else:
            lines.append("  Рекламируется шлюзом: не проверялось (--no-network)")
    lines.append(f"  Alias'ов: {len(aliases)}, default: {data['default_alias']}")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-models",
        description="Show configured models, aliases and what the gateway advertises.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--no-network",
        action="store_true",
        help="local configuration only; do not call /v1/models",
    )
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="allow sending the API key over plaintext HTTP to a non-loopback host",
    )
    parser.add_argument(
        "--provider",
        metavar="ID",
        help="show one provider by id or route prefix",
    )
    parser.add_argument(
        "--aliases",
        action="store_true",
        help="show aliases only (human output; mutually exclusive with --provider)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.provider is not None and args.aliases:
        parser.error("--provider and --aliases are mutually exclusive")

    try:
        data = collect(
            include_network=not args.no_network,
            provider=args.provider,
            allow_insecure_http=args.allow_insecure_http,
        )
    except (UsageError, InsecureHTTPError) as exc:
        if args.json:
            return emit_json_error(str(exc), code=2)
        print(f"freeproxy-models: {exc}", file=sys.stderr)
        return 2
    except ModelsError as exc:
        if args.json:
            return emit_json_error(str(exc), code=1)
        print(f"freeproxy-models: error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        payload = {key: value for key, value in data.items() if key != "note"}
        print(json_dumps(payload, indent=2))
    else:
        print(render(data, aliases_only=args.aliases))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
