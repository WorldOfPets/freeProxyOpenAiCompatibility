from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from .auth_throttle import ProxyNetwork, parse_trusted_proxies
from .egress import (
    DEFAULT_PROXY_HEALTH_URL,
    EgressProxyMode,
    decode_proxy_regions_json,
    normalize_host_pattern,
    normalize_region_tag,
    parse_proxy_regions,
    parse_proxy_urls,
)
from .errors import ConfigurationError
from .ports import DEFAULT_PORT, parse_port

logger = logging.getLogger("freeproxy.config")

DEFAULT_AUTH_STORE_PATH = Path("secrets/tokens.json")
# Fixed config/credential paths that must never be reused as the sticky-chat
# store: the gateway rewrites that file, so a collision could corrupt or expose
# credentials and the provider registry.
_RESERVED_CHAT_SESSIONS_PATHS: tuple[Path, ...] = (
    Path(".env"),
    Path("config/providers.json"),
    Path("config/providers.local.json"),
)
DEFAULT_GIGA_SCOPE = "GIGACHAT_API_PERS"
DEFAULT_GIGA_MODEL = "GigaChat-3-Ultra"
DEFAULT_GIGA_BASE_URL = "https://api.giga.chat/v1"
DEFAULT_GIGA_TOKEN_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"


class RateLimitProfile(StrEnum):
    """Gateway-side pacing policy presets.

    ``balanced`` preserves every configured limit (the historical behaviour).
    ``safe`` caps limits and spaces upstream requests to reduce ban risk.
    ``max`` disables gateway limits; upstream quotas and 429 responses still
    apply and are never bypassed.
    """

    SAFE = "safe"
    BALANCED = "balanced"
    MAX = "max"


# The auth CLI documented `FP_AUTH_STORE` while `Settings.auth_store_path`
# auto-mapped to `FP_AUTH_STORE_PATH`, so the gateway and `freeproxy-auth`
# could read different stores. Both names are accepted everywhere; the
# canonical, more specific `FP_AUTH_STORE_PATH` wins when both are set.
AUTH_STORE_ENV_NAMES: tuple[str, ...] = ("FP_AUTH_STORE_PATH", "FP_AUTH_STORE")

# GigaChat uses its own namespaced variables. The canonical name and the
# documented ``FP_`` alias are both accepted; a blank canonical value must not
# hide a non-blank alias (`.env.example` ships empty canonical lines).
GIGA_ENV_FIELDS: tuple[str, ...] = (
    "GIGA_AUTH_KEY",
    "GIGA_CLIENT_ID",
    "GIGA_CLIENT_SECRET",
    "GIGA_SCOPE",
    "GIGA_MODEL",
    "GIGA_BASE_URL",
    "GIGA_TOKEN_URL",
    "GIGA_CA_BUNDLE",
    "GIGA_VERIFY_SSL",
    "GIGA_ALLOW_INSECURE_HTTP",
    "GIGA_TIMEOUT_SECONDS",
)
GIGA_ENV_NAMES: frozenset[str] = frozenset(
    key for base in GIGA_ENV_FIELDS for key in (base, f"FP_{base}")
)

# Values shipped in `.env.example` or pasted from documentation. They must never
# be treated as real credentials: anyone can read them from the repository.
PLACEHOLDER_PREFIXES = (
    "replace-with",
    "replace_with",
    "replaceme",
    "changeme",
    "change-me",
    "your-",
    "your_",
    "<",
    "sk-your-",
    "sk-test-",
    "sk-placeholder-",
)

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_RESERVED_HEADERS = {
    "authorization",
    "content-length",
    "content-type",
    "host",
    "x-api-key",
    "transfer-encoding",
    "connection",
    # Gateway-internal correlation and sticky-chat headers. An operator-provided
    # ``extra_headers`` value must never impersonate them on an upstream request.
    "x-freeproxy-chat-key",
    # Gateway-internal response header; reserved so extra_headers cannot inject
    # it into upstream requests.
    "x-freeproxy-chat-reused",
    "x-freeproxy-request-id",
    "x-freeproxy-session",
    "x-freeproxy-stateless",
    "x-agent-session",
}
# Shared with the UI router: a provider id from a URL path is validated against
# this exact pattern before it can reach a runtime lookup or an audit field.
PROVIDER_ID_PATTERN = r"^[a-z][a-z0-9_-]{1,31}$"
_STICKY_CHAT_NATIVE = frozenset({"deepseek", "qwen", "glm"})
_ALIAS_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MODEL_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:/@+#-]{1,200}$")
_FOLDER_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_HEADER_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
_TRUE_VALUES = {"1", "true", "yes", "on"}
# pydantic's bool parser also accepts the one-letter spellings.
_BOOL_TRUE_VALUES = _TRUE_VALUES | {"t", "y"}
_BOOL_FALSE_VALUES = {"0", "false", "no", "off", "f", "n"}


def resolve_auth_store_path_layers(
    dotenv_values: Mapping[str, str] | None = None,
    process_env: Mapping[str, str] | None = None,
    default: Path = DEFAULT_AUTH_STORE_PATH,
) -> Path:
    """Resolve the token store path with pydantic-settings layer precedence.

    The process environment wins over ``.env``. Inside one source the canonical
    ``FP_AUTH_STORE_PATH`` wins over the legacy ``FP_AUTH_STORE`` alias. A name
    that is present but blank/whitespace means "use the default" and must not
    fall through to a lower-precedence source. Lookups are case-insensitive to
    match pydantic-settings.
    """
    for layer in (process_env or {}, dotenv_values or {}):
        for name in AUTH_STORE_ENV_NAMES:
            value = env_value(layer, name)
            if value is not None:
                stripped = value.strip()
                return Path(stripped) if stripped else default
    return default


def resolve_auth_store_path(
    env: Mapping[str, str] | None = None,
    default: Path = DEFAULT_AUTH_STORE_PATH,
) -> Path:
    """Resolve the token store path from one already-merged env mapping."""
    source = os.environ if env is None else env
    return resolve_auth_store_path_layers(process_env=source, default=default)


def is_safe_model_id(value: str) -> bool:
    # Model IDs may contain '/' and ':' for namespaces and variants, but a
    # folder-scoped URI such as ``gpt://<folder>/<model>`` is an upstream
    # detail and must never appear in public models, aliases or requests.
    return bool(MODEL_ID_PATTERN.fullmatch(value)) and "://" not in value


def is_placeholder_key(value: str) -> bool:
    """True for public example values such as ``replace-with-...``."""
    lowered = value.strip().lower()
    return any(lowered.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES)


def validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Return pydantic errors without the parsed input mapping.

    ``ValidationError.errors()`` includes the input by default, which can echo
    API keys and other secrets into diagnostics. Every CLI/doctor formatter must
    use this helper instead of calling ``errors()`` directly.
    """
    return exc.errors(include_input=False)


def is_loopback_host(value: str) -> bool:
    host = value.strip().lower()
    if host == "localhost":
        return True
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_ipv6_literal(value: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(value), ipaddress.IPv6Address)
    except ValueError:
        return False


def _validate_bind_host(host: str) -> None:
    """Reject a bind host that carries a port or malformed IPv6 brackets.

    ``ipaddress`` is used instead of a string heuristic so legitimate IPv6
    literals such as ``::``, ``::1`` and ``2001:db8::1`` keep working, with or
    without brackets. A colon in any other form is a host:port mistake, and a
    bracket that does not wrap a complete IPv6 literal would fail later in
    ``urlsplit``/uvicorn with a traceback. Wildcards (``*``, ``0.0.0.0``) and
    ordinary hostnames contain neither, so they pass through unchanged.

    This validator only rejects values that cannot be a host. Brackets and the
    ``*`` wildcard are normalized for the bind address in
    ``Settings.bind_host``; do not duplicate that here, because ``host`` must
    keep the bracketed form for URL building.
    """
    if "[" in host or "]" in host:
        inner = host[1:-1] if host.startswith("[") and host.endswith("]") else None
        if inner is None or not _is_ipv6_literal(inner):
            raise ValueError(
                f"FP_HOST={host!r} is not a valid bind host; brackets are only "
                "for IPv6 literals such as [::1]"
            )
        return
    if ":" in host and not _is_ipv6_literal(host):
        raise ValueError(
            f"FP_HOST={host!r} is not a valid bind host; use a hostname or IP "
            "literal without a port (IPv6 is ::1 or [::1])"
        )


class ProviderConfig(BaseModel):
    """Configuration of one upstream OpenAI-compatible proxy."""

    # Validation errors can otherwise echo egress allowlist entries (a
    # malformed entry may embed userinfo) and raw api_key values.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    id: str = Field(pattern=PROVIDER_ID_PATTERN)
    name: str = Field(min_length=1, max_length=80)
    base_url: str
    api_key: SecretStr = SecretStr("")
    auth_mode: Literal["bearer", "x-api-key", "api-key", "none"] = "bearer"
    # Yandex AI Studio-style folder/project ID. It is substituted into
    # ``model_template`` and is never logged or exposed to clients.
    folder_id: str = Field(
        default="",
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]*$",
        repr=False,
        exclude=True,
    )
    # Upstream model URI template, e.g. ``gpt://{folder}/{model}``. Only the
    # ``{model}`` and ``{folder}`` placeholders are supported; ``{model}`` must
    # appear exactly once. Plain providers keep the identity template.
    model_template: str = Field(default="{model}", min_length=1, max_length=300)
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    discover_models: bool = True
    supports_vision: bool = True
    # Replace the upstream model string (which may contain a folder ID) with
    # the public model ID in JSON, SSE and error bodies.
    rewrite_response_model: bool = False
    prefix: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    enabled: bool = True
    # When true, load_proxy_config enables this provider if the manual-login
    # token store already holds the required credentials (Yandex).
    auto_enable: bool = False
    models: list[str] = Field(default_factory=list)
    default_model: str = Field(min_length=1, max_length=200)
    models_path: str = "/models"
    chat_path: str = "/chat/completions"
    health_url: str | None = None
    rate_limit_profile: RateLimitProfile | None = None
    max_rpm: int = Field(default=20, ge=1, le=600)
    max_requests_per_day: int = Field(default=0, ge=0, le=1_000_000)
    max_concurrency: int = Field(default=2, ge=1, le=64)
    queue_timeout_seconds: float = Field(default=8.0, gt=0, le=120)
    timeout_seconds: float = Field(default=300.0, gt=0, le=1800)
    max_retries: int = Field(default=0, ge=0, le=3)
    extra_headers: dict[str, str] = Field(
        default_factory=dict,
        repr=False,
        exclude=True,
    )
    session_header: bool = False
    # Opt-in sticky upstream chat: one native chat per (provider,
    # conversation_key) is continued across requests instead of being created
    # and deleted per request. Only the native deepseek/qwen/glm transports can
    # continue a chat; the default keeps the stateless behaviour.
    chat_reuse: bool = False
    supports_tools: bool = True
    inject_max_tokens: bool = True
    auth_required: bool = True
    native: Literal["deepseek", "qwen", "glm", "giga", "arena"] | None = None
    # Marks a best-effort third-party demo provider. It stays disabled unless
    # the operator opts in explicitly with FP_DEMO_PROVIDER=true.
    demo: bool = False
    # When true, captcha/WAF/auth errors from this provider may pause the
    # request and create a human-in-the-loop verification session.
    verification: bool = False
    # Opt-in to the managed egress proxy pool. Auth, captcha, login and
    # verification traffic never uses the pool even when this is true.
    egress_proxy: bool = False
    # Explicit opt-in to sending this provider's API key over plaintext HTTP.
    # The default refuses ``http://`` with a non-empty api_key so credentials
    # never travel in clear text; https, keyless endpoints and native fake
    # ``http://*.native`` URLs stay valid without it.
    allow_insecure_http: bool = False
    # Opt-in to routing the Qwen/Arena Playwright context through the same
    # pool. It requires ``egress_proxy`` and only applies to browser natives:
    # with ``false`` the browser stays direct (``--no-proxy-server``) even when
    # HTTP control/catalog traffic uses the pool.
    egress_browser: bool = False
    # Optional destination allowlist for the egress pool. ``None`` (omitted or
    # null) allows every destination; a non-empty list denies everything else
    # by default. An empty list is ambiguous and rejected. It requires
    # ``egress_proxy`` and is rejected together with ``egress_browser`` because
    # the gateway cannot inspect browser traffic to enforce it.
    egress_allow_hosts: list[str] | None = None
    # Operator-declared region tag for the egress pool (for example ``eu``).
    # Only endpoints assigned to exactly this region are used; there is no
    # cross-region fallback. It requires ``egress_proxy`` and applies to HTTP
    # and browser egress alike.
    egress_region: str | None = None

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("base_url must be an absolute http(s) URL")
        if parts.username or parts.password:
            raise ValueError("base_url must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not contain a query or fragment")
        return value

    @field_validator("health_url")
    @classmethod
    def _validate_health_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("health_url must be an absolute http(s) URL")
        if parts.username or parts.password:
            raise ValueError("health_url must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("health_url must not contain a query or fragment")
        # ``${YANDEX_BASE_URL}/models`` keeps a trailing slash from the env
        # value; collapse duplicate path separators so health checks do not
        # request ``/v1//models``.
        path = re.sub(r"/{2,}", "/", parts.path)
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))

    @field_validator("models_path", "chat_path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        value = value.strip()
        if not value.startswith("/") or "://" in value:
            raise ValueError("upstream paths must start with '/'")
        return value

    @field_validator("default_model")
    @classmethod
    def _validate_default_model(cls, value: str) -> str:
        value = value.strip()
        if not is_safe_model_id(value):
            raise ValueError("default_model must be a safe ASCII model ID without '://'")
        return value

    @field_validator("models")
    @classmethod
    def _validate_models(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for model in value:
            model = model.strip()
            if not is_safe_model_id(model):
                raise ValueError(
                    "model IDs must be safe ASCII identifiers without '://', 1..200 characters"
                )
            if model not in seen:
                cleaned.append(model)
                seen.add(model)
        return cleaned

    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for name, header_value in value.items():
            normalized = name.strip().lower()
            if not _HEADER_NAME_PATTERN.fullmatch(name):
                raise ValueError(f"header '{name}' has an invalid name")
            if normalized in _RESERVED_HEADERS:
                raise ValueError(f"header '{name}' is reserved")
            try:
                header_value.encode("latin-1")
            except UnicodeEncodeError:
                raise ValueError(f"header '{name}' must be latin-1 encodable") from None
            if any(ch in header_value for ch in "\r\n"):
                raise ValueError(f"header '{name}' contains invalid characters")
            cleaned[name] = header_value
        return cleaned

    @field_validator("egress_allow_hosts")
    @classmethod
    def _validate_egress_allow_hosts(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError(
                "egress_allow_hosts must not be empty; omit it or set it to null "
                "to allow every destination"
            )
        cleaned: list[str] = []
        for index, item in enumerate(value, start=1):
            try:
                pattern = normalize_host_pattern(item)
            except ValueError as exc:
                raise ValueError(f"egress_allow_hosts entry {index}: {exc}") from None
            if pattern not in cleaned:
                cleaned.append(pattern)
        return cleaned

    @field_validator("egress_region")
    @classmethod
    def _validate_egress_region(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return normalize_region_tag(value)
        except ValueError as exc:
            raise ValueError(f"egress_region: {exc}") from None

    @field_validator("model_template")
    @classmethod
    def _validate_model_template(cls, value: str) -> str:
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
            raise ValueError("model_template must not contain whitespace or control characters")
        if not value:
            raise ValueError("model_template must not be empty")
        if value.count("{model}") != 1:
            raise ValueError("model_template must contain exactly one '{model}' placeholder")
        remainder = value.replace("{model}", "").replace("{folder}", "")
        if "{" in remainder or "}" in remainder:
            raise ValueError(
                "model_template supports only the '{model}' and '{folder}' placeholders"
            )
        return value

    @model_validator(mode="after")
    def _validate_folder(self) -> ProviderConfig:
        uses_folder = "{folder}" in self.model_template
        uses_upstream_uri = "gpt://" in self.model_template
        if uses_folder or uses_upstream_uri:
            if not self.rewrite_response_model:
                raise ValueError(
                    f"provider '{self.id}': rewrite_response_model must be true when "
                    "model_template uses '{folder}' or a gpt:// URI so responses do "
                    "not expose the folder ID"
                )
            if self.discover_models:
                raise ValueError(
                    f"provider '{self.id}': discover_models must be false when "
                    "model_template uses '{folder}' or a gpt:// URI because "
                    "discovered model IDs would contain the folder ID"
                )
            if self.enabled and uses_folder and not self.folder_id:
                raise ValueError(
                    f"provider '{self.id}': folder_id is required when model_template "
                    "uses the '{folder}' placeholder"
                )
        return self

    @model_validator(mode="after")
    def _validate_secrets(self) -> ProviderConfig:
        key = self.api_key.get_secret_value()
        if "${" in key:
            raise ValueError(f"provider '{self.id}': unresolved environment variable in api_key")
        if any(ch in key for ch in "\r\n"):
            raise ValueError(f"provider '{self.id}': api_key contains a newline")
        if self.enabled and self.auth_mode != "none" and self.auth_required and not key.strip():
            raise ValueError(f"provider '{self.id}': auth_required is true but api_key is empty")
        if self.egress_browser and not self.egress_proxy:
            raise ValueError(
                f"provider '{self.id}': egress_browser=true requires egress_proxy=true"
            )
        if self.egress_browser and self.native not in {"qwen", "arena"}:
            raise ValueError(
                f"provider '{self.id}': egress_browser is only supported for "
                "native qwen or arena providers"
            )
        if self.egress_allow_hosts is not None and not self.egress_proxy:
            raise ValueError(f"provider '{self.id}': egress_allow_hosts requires egress_proxy=true")
        if self.egress_region is not None and not self.egress_proxy:
            raise ValueError(f"provider '{self.id}': egress_region requires egress_proxy=true")
        if self.egress_region is not None and self.native == "qwen" and not self.egress_browser:
            raise ValueError(
                f"provider '{self.id}': egress_region has no effect for native qwen "
                "without egress_browser=true because Qwen chat is browser-only; set "
                "egress_browser=true or remove egress_region"
            )
        if self.egress_allow_hosts is not None and self.egress_browser:
            raise ValueError(
                f"provider '{self.id}': egress_allow_hosts cannot be enforced together "
                "with egress_browser=true because the gateway cannot inspect browser "
                "traffic; set egress_browser=false or enforce a destination ACL on the "
                "proxy itself"
            )
        if self.egress_allow_hosts is not None and self.native == "qwen":
            raise ValueError(
                f"provider '{self.id}': egress_allow_hosts is not supported for native "
                "qwen because its chat is browser-only and the gateway cannot enforce "
                "the allowlist; remove egress_allow_hosts or enforce a destination ACL "
                "on the proxy itself"
            )
        if (
            self.enabled
            and self.auth_mode != "none"
            and self.auth_required
            and is_placeholder_key(key)
        ):
            raise ValueError(f"provider '{self.id}': api_key is a public placeholder")
        # A disabled provider or auth_mode="none" never sends the key upstream,
        # so a plaintext http:// URL is safe there; enabled auth-bearing
        # providers still require https:// or the explicit opt-in below.
        if (
            self.enabled
            and self.auth_mode != "none"
            and not self.allow_insecure_http
            and key.strip()
            and not is_placeholder_key(key)
        ):
            if urlsplit(self.base_url).scheme == "http":
                raise ValueError(
                    f"provider '{self.id}': base_url uses plaintext HTTP with a non-empty "
                    "api_key; use an https:// URL or set allow_insecure_http=true to "
                    "explicitly allow sending the key over HTTP"
                )
            if self.health_url and urlsplit(self.health_url).scheme == "http":
                raise ValueError(
                    f"provider '{self.id}': health_url uses plaintext HTTP with a non-empty "
                    "api_key; use an https:// URL or set allow_insecure_http=true to "
                    "explicitly allow sending the key over HTTP"
                )
        if self.health_url:
            base = urlsplit(self.base_url)
            health = urlsplit(self.health_url)
            base_port = base.port or (443 if base.scheme == "https" else 80)
            health_port = health.port or (443 if health.scheme == "https" else 80)
            if (base.scheme, base.hostname, base_port) != (
                health.scheme,
                health.hostname,
                health_port,
            ):
                raise ValueError(
                    f"provider '{self.id}': health_url must share origin with base_url "
                    "because upstream auth headers are sent to it"
                )
        return self

    @model_validator(mode="after")
    def _validate_chat_reuse(self) -> ProviderConfig:
        if self.chat_reuse and self.native not in _STICKY_CHAT_NATIVE:
            raise ValueError(
                f"provider '{self.id}': chat_reuse is only supported for native "
                "deepseek, qwen and glm providers; Arena, GigaChat and Yandex "
                "cannot continue a web chat"
            )
        return self

    @property
    def route_prefix(self) -> str:
        return self.prefix or self.id

    @property
    def models_url(self) -> str:
        return f"{self.base_url}{self.models_path}"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}{self.chat_path}"

    @property
    def health_check_url(self) -> str:
        return self.health_url or f"{self.base_url}/health"

    def upstream_model(self, model: str) -> str:
        """Render the upstream model URI for a public model ID.

        Uses plain ``str.replace`` instead of ``str.format`` so an operator's
        template can never interpret model names as format expressions.
        """
        model = model.strip()
        if "{folder}" in self.model_template and not self.folder_id:
            raise ValueError(f"provider '{self.id}': folder_id is required to build the model URI")
        return self.model_template.replace("{folder}", self.folder_id).replace("{model}", model)


class ProxyConfig(BaseModel):
    """Validated provider registry and routing aliases."""

    # Nested provider errors must not echo the original registry, which can
    # contain malformed allowlist entries with userinfo or provider keys.
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    version: int = 1
    providers: list[ProviderConfig]
    aliases: dict[str, list[str]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_registry(self) -> ProxyConfig:
        if not self.providers:
            raise ValueError("at least one provider is required")

        ids = [provider.id for provider in self.providers]
        if len(ids) != len(set(ids)):
            raise ValueError("provider IDs must be unique")
        prefixes = [provider.route_prefix for provider in self.providers]
        if len(prefixes) != len(set(prefixes)):
            raise ValueError("provider prefixes must be unique")

        namespace_owner: dict[str, str] = {}
        for provider in self.providers:
            for namespace in {provider.id, provider.route_prefix}:
                owner = namespace_owner.get(namespace)
                if owner is not None and owner != provider.id:
                    raise ValueError(
                        f"provider namespace '{namespace}' is used by both "
                        f"'{owner}' and '{provider.id}'"
                    )
                namespace_owner[namespace] = provider.id

        provider_map = {provider.id: provider for provider in self.providers}
        for alias, targets in self.aliases.items():
            if alias in namespace_owner:
                raise ValueError(f"alias '{alias}' shadows a provider namespace")
            if not _ALIAS_PATTERN.match(alias):
                raise ValueError(f"invalid alias name '{alias}'")
            if not targets:
                raise ValueError(f"alias '{alias}' has no targets")
            for target in targets:
                provider_id, separator, model = target.partition("/")
                if provider_id not in provider_map:
                    raise ValueError(f"alias '{alias}' references unknown provider '{provider_id}'")
                if separator and not model:
                    raise ValueError(f"alias '{alias}' has an empty model")
                if not separator:
                    model = provider_map[provider_id].default_model
                if not is_safe_model_id(model):
                    raise ValueError(f"alias '{alias}' has an invalid model (no '://')")
        return self

    @property
    def provider_map(self) -> dict[str, ProviderConfig]:
        return {provider.id: provider for provider in self.providers}


def _blank_giga_entry(key: object, value: object) -> bool:
    """True for a blank GigaChat entry coming from the dotenv source."""
    return (
        isinstance(key, str)
        and key.upper() in GIGA_ENV_NAMES
        and (value is None or (isinstance(value, str) and not value.strip()))
    )


def _giga_alias_name(key: str) -> str | None:
    """Return the ``FP_GIGA_*`` alias for a canonical key, if there is one."""
    upper = key.upper()
    if upper.startswith("FP_") or upper not in GIGA_ENV_NAMES:
        return None
    return f"FP_{upper}"


def _dotenv_source_values(source: PydanticBaseSettingsSource) -> dict[str, str]:
    """Read the source's dotenv file through its public ``env_file`` settings.

    Filtering the source result loses a populated alias when the canonical line
    is blank, because pydantic stops at the first present alias. Re-reading the
    same file lets the wrapper restore that alias value without touching the
    private ``env_vars`` mapping.
    """
    env_file = getattr(source, "env_file", None)
    if env_file is None:
        return {}
    files = env_file if isinstance(env_file, (list, tuple)) else [env_file]
    encoding = getattr(source, "env_file_encoding", None) or "utf-8"
    values: dict[str, str] = {}
    for item in files:
        try:
            loaded = dotenv_values(Path(item), encoding=encoding)
        except (OSError, UnicodeError, ValueError):
            continue
        values.update({str(key): str(value) for key, value in loaded.items() if value is not None})
    return values


def _paths_collide(first: Path, second: Path) -> bool:
    """True when two configured paths may name the same file.

    Existing paths are compared by inode, which follows symlinks and resolves
    a case-only difference on a case-insensitive filesystem (macOS APFS).
    Missing paths fall back to a conservative case-insensitive string compare,
    because ``Path.resolve`` preserves case. Rejecting paths that differ only
    by case on a case-sensitive filesystem is safe for a store the gateway
    rewrites.
    """
    first_resolved = first.expanduser().resolve()
    second_resolved = second.expanduser().resolve()
    try:
        return os.path.samefile(first_resolved, second_resolved)
    except OSError:
        return str(first_resolved).casefold() == str(second_resolved).casefold()


class _BlankGigaFilterSource(PydanticBaseSettingsSource):
    """Hide blank GigaChat values from the dotenv source.

    pydantic-settings treats a present-but-empty value as real, and it wins
    over ``AliasChoices`` before validation. Filtering the dotenv source result
    lets ``FP_GIGA_*`` fill the gap while every other empty setting keeps its
    normal behaviour. ``FP_PORT=`` is handled separately by the port validator
    (blank means 8080, matching the launcher). The process-environment source
    is deliberately not wrapped.
    """

    def __init__(self, source: PydanticBaseSettingsSource) -> None:
        super().__init__(source.settings_cls)
        self._source = source

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        # Required by the abstract source protocol; ``__call__`` does the work
        # for this wrapper, so delegation is only here to satisfy the interface.
        return self._source.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        data = dict(self._source())
        blank_keys = [key for key, value in data.items() if _blank_giga_entry(key, value)]
        if not blank_keys:
            return data
        raw = _dotenv_source_values(self._source)
        for key in blank_keys:
            data.pop(key, None)
            alias = _giga_alias_name(key)
            if alias is None:
                continue
            alias_value = env_value(raw, alias)
            if alias_value is not None and alias_value.strip():
                data[key] = alias_value
        return data

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._source!r})"


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="FP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        populate_by_name=True,
        # ValidationError otherwise includes the parsed input mapping, which
        # can echo FP_API_KEYS / FP_ADMIN_API_KEY into logs and CLI errors.
        hide_input_in_errors=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Keep blank dotenv GigaChat values from hiding their alias."""
        return (
            init_settings,
            env_settings,
            _BlankGigaFilterSource(dotenv_settings),
            file_secret_settings,
        )

    app_name: str = "FreeProxyAPI"
    version: str = "0.1.0"
    environment: str = "local"
    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    server_limit_concurrency: int = Field(default=128, ge=10, le=10_000)

    api_keys: SecretStr = SecretStr("")
    allow_anonymous: bool = False
    admin_api_key: SecretStr = SecretStr("")
    trust_proxy_headers: bool = False
    # CSV of IP addresses or CIDR networks whose forwarding headers are
    # trusted when FP_TRUST_PROXY_HEADERS is enabled. Local reverse proxies
    # work out of the box; remote proxies must be listed explicitly.
    trusted_proxies: str = "127.0.0.0/8,::1/128"
    # Opt-in keyless loopback mode for /ui and /admin/*. Off by default: without
    # an admin key both surfaces stay closed, because a same-host reverse proxy
    # can present loopback peer/Host and bypass the loopback checks.
    local_ui: bool = False

    providers_file: Path = Path("config/providers.json")
    auth_store_path: Path = Field(
        default=DEFAULT_AUTH_STORE_PATH,
        validation_alias=AliasChoices(*AUTH_STORE_ENV_NAMES),
    )
    # Optional sticky-chat store override. Unset means
    # ``auth_store_path.parent / "chat_sessions.json"``.
    chat_sessions_file: Path | None = None
    chat_lock_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    chat_session_max_entries: int = Field(default=256, ge=1, le=10_000)
    qwen_headless: bool = True
    arena_headless: bool = True

    # GigaChat (Sber) uses its own GIGA_* environment namespace rather than
    # the FP_ prefix; both spellings are accepted for compatibility.
    giga_auth_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("GIGA_AUTH_KEY", "FP_GIGA_AUTH_KEY"),
    )
    giga_client_id: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("GIGA_CLIENT_ID", "FP_GIGA_CLIENT_ID"),
    )
    giga_client_secret: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices("GIGA_CLIENT_SECRET", "FP_GIGA_CLIENT_SECRET"),
    )
    giga_scope: str = Field(
        default=DEFAULT_GIGA_SCOPE,
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices("GIGA_SCOPE", "FP_GIGA_SCOPE"),
    )
    giga_model: str = Field(
        default=DEFAULT_GIGA_MODEL,
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("GIGA_MODEL", "FP_GIGA_MODEL"),
    )
    giga_base_url: str = Field(
        default=DEFAULT_GIGA_BASE_URL,
        validation_alias=AliasChoices("GIGA_BASE_URL", "FP_GIGA_BASE_URL"),
    )
    giga_token_url: str = Field(
        default=DEFAULT_GIGA_TOKEN_URL,
        validation_alias=AliasChoices("GIGA_TOKEN_URL", "FP_GIGA_TOKEN_URL"),
    )
    giga_ca_bundle: Path | None = Field(
        default=None,
        validation_alias=AliasChoices("GIGA_CA_BUNDLE", "FP_GIGA_CA_BUNDLE"),
    )
    giga_verify_ssl: bool = Field(
        default=True,
        validation_alias=AliasChoices("GIGA_VERIFY_SSL", "FP_GIGA_VERIFY_SSL"),
    )
    # Opt-in to plaintext HTTP for GIGA_BASE_URL/GIGA_TOKEN_URL when GigaChat
    # credentials are configured. Off by default so credentials never travel
    # unencrypted unless the operator explicitly accepts the risk.
    giga_allow_insecure_http: bool = Field(
        default=False,
        validation_alias=AliasChoices("GIGA_ALLOW_INSECURE_HTTP", "FP_GIGA_ALLOW_INSECURE_HTTP"),
    )
    giga_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        le=1800,
        validation_alias=AliasChoices("GIGA_TIMEOUT_SECONDS", "FP_GIGA_TIMEOUT_SECONDS"),
    )

    default_alias: str = "auto"
    strict_models: bool = False

    rate_limit_profile: RateLimitProfile = RateLimitProfile.BALANCED
    client_rpm: int = Field(default=30, ge=1, le=6000)
    client_daily_requests: int = Field(default=1000, ge=0, le=1_000_000)
    anonymous_daily_requests: int = Field(default=1000, ge=0, le=1_000_000)
    client_max_concurrency: int = Field(default=2, ge=1, le=64)
    global_rpm: int = Field(default=60, ge=1, le=10_000)
    global_max_concurrency: int = Field(default=8, ge=1, le=256)
    global_queue_timeout_seconds: float = Field(default=10.0, gt=0, le=120)

    max_body_bytes: int = Field(default=8_000_000, ge=1024, le=64_000_000)
    control_max_body_bytes: int = Field(default=512 * 1024, ge=1024, le=8_000_000)
    body_read_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    max_upstream_bytes: int = Field(default=16_000_000, ge=1024, le=128_000_000)
    max_output_tokens: int = Field(default=8192, ge=1, le=131_072)
    default_max_tokens: int = Field(default=4096, ge=1, le=131_072)

    request_connect_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    model_discovery_ttl_seconds: int = Field(default=300, ge=10, le=86_400)
    model_discovery_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    shutdown_timeout_seconds: float = Field(default=15.0, gt=0, le=120)

    verification_mode: Literal["off", "async", "hybrid"] = "hybrid"
    verification_hold_seconds: float = Field(default=90.0, gt=0, le=600)
    verification_ttl_seconds: int = Field(default=600, ge=30, le=3600)
    verification_max_attempts: int = Field(default=3, ge=1, le=10)
    verification_retry_after_seconds: int = Field(default=5, ge=1, le=120)
    verification_max_parked_per_client: int = Field(default=2, ge=1, le=32)
    verification_fallback_on_timeout: bool = False

    # Opt-in managed egress proxies. Disabled by default; ambient HTTP(S)_PROXY
    # variables are still ignored. FP_PROXY_URLS holds the credentials and is
    # never logged. The private-address policy is enforced by ProxyPool.start()
    # so a disabled pool stays valid while configured.
    proxy_urls: SecretStr = SecretStr("")
    # JSON object mapping each proxy safe_url to an operator-declared region.
    # NoDecode keeps pydantic-settings from JSON-decoding the raw env value, so
    # an empty FP_PROXY_REGIONS= means "no regions" instead of a parse error.
    proxy_regions: Annotated[dict[str, str], NoDecode] = Field(default_factory=dict)
    proxy_mode: EgressProxyMode = EgressProxyMode.OFF
    proxy_allow_private: bool = False
    proxy_health_url: str = DEFAULT_PROXY_HEALTH_URL
    proxy_health_interval_seconds: float = Field(default=60.0, gt=0, le=3600)
    proxy_health_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    proxy_failure_threshold: int = Field(default=2, ge=1, le=10)
    proxy_cooldown_seconds: float = Field(default=60.0, gt=0, le=3600)
    proxy_max_attempts: int = Field(default=2, ge=1, le=5)

    cors_origins: str = ""
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    @field_validator("port", mode="before")
    @classmethod
    def _blank_port_uses_default(cls, value: object) -> object:
        """Treat a blank FP_PORT like an omitted one and name FP_PORT errors.

        The launcher and docs define ``FP_PORT=`` as 8080. Without this,
        pydantic would reject the same .env/process value that
        ``freeproxy-up`` accepts, so dry-run and the real gateway disagree.
        Pydantic's own integer parser reports the field name ``port`` and can
        echo the raw input, so validate the range here with a message an
        operator can act on.
        """
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return DEFAULT_PORT
            try:
                return parse_port(text)
            except ValueError as exc:
                # parse_port guards int()'s digit limit and signs; re-raise with
                # the FP_PORT name and the rejected value an operator can act on.
                raise ValueError(
                    f"FP_PORT={text!r} is not a valid port; use an integer from 1 to 65535"
                ) from exc
        if isinstance(value, int) and not isinstance(value, bool):
            port = value
        else:
            return value
        if not 1 <= port <= 65535:
            raise ValueError(f"FP_PORT={value!r} is out of range; use an integer from 1 to 65535")
        return port

    @field_validator("providers_file", mode="before")
    @classmethod
    def _blank_providers_file(cls, value: object) -> object:
        # Pydantic parses an empty string as ``Path('.')``; treat a blank
        # override as "use the documented default" instead of the CWD.
        if isinstance(value, str):
            stripped = value.strip()
            return Path(stripped) if stripped else Path("config/providers.json")
        return value

    @field_validator("auth_store_path", mode="before")
    @classmethod
    def _blank_auth_store_path(cls, value: object) -> object:
        # Pydantic parses an empty string as ``Path('.')``; treat a blank
        # override as "use the documented default" instead of the CWD.
        if isinstance(value, str):
            stripped = value.strip()
            return Path(stripped) if stripped else DEFAULT_AUTH_STORE_PATH
        return value

    @field_validator("trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        try:
            parse_trusted_proxies(value)
        except ValueError as exc:
            raise ValueError(f"invalid FP_TRUSTED_PROXIES: {exc}") from None
        return value.strip()

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        value = value.upper()
        if value not in _LOG_LEVELS:
            raise ValueError(f"log level must be one of {sorted(_LOG_LEVELS)}")
        return value

    @field_validator("chat_sessions_file", mode="before")
    @classmethod
    def _blank_chat_sessions_file(cls, value: object) -> object:
        # A blank FP_CHAT_SESSIONS_FILE means "derive it from auth_store_path",
        # never ``Path('.')``.
        if isinstance(value, str):
            stripped = value.strip()
            return Path(stripped) if stripped else None
        return value

    @field_validator("giga_ca_bundle", mode="before")
    @classmethod
    def _blank_giga_ca_bundle(cls, value: object) -> object:
        """Treat a blank CA path as "no custom bundle", never as ``Path(".")``.

        Matches ``resolve_giga_env``/``up._ca_bundle_ok`` for a blank process
        value, which is authoritative.
        """
        if isinstance(value, str):
            stripped = value.strip()
            return Path(stripped) if stripped else None
        return value

    @field_validator(
        "giga_auth_key",
        "giga_client_id",
        "giga_client_secret",
        mode="before",
    )
    @classmethod
    def _strip_giga_secret(cls, value: object) -> object:
        if value is None:
            return ""
        return str(value).strip()

    @field_validator("giga_scope", mode="before")
    @classmethod
    def _blank_giga_scope(cls, value: object) -> object:
        text = "" if value is None else str(value).strip()
        return text or DEFAULT_GIGA_SCOPE

    @field_validator("giga_model", mode="before")
    @classmethod
    def _blank_giga_model(cls, value: object) -> object:
        # A blank value in the process environment is authoritative, so it is a
        # configuration error instead of a silent fallback to the default model.
        text = "" if value is None else str(value).strip()
        if not text:
            raise ValueError(
                "GIGA_MODEL must not be blank; set a model name or remove the variable"
            )
        return text

    @field_validator("giga_base_url", mode="before")
    @classmethod
    def _blank_giga_base_url(cls, value: object) -> object:
        text = "" if value is None else str(value).strip()
        return (text or DEFAULT_GIGA_BASE_URL).rstrip("/")

    @field_validator("giga_token_url", mode="before")
    @classmethod
    def _blank_giga_token_url(cls, value: object) -> object:
        text = "" if value is None else str(value).strip()
        return text or DEFAULT_GIGA_TOKEN_URL

    @field_validator("giga_base_url", "giga_token_url")
    @classmethod
    def _validate_giga_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("GigaChat URLs must be absolute http(s) URLs")
        if parts.username or parts.password:
            raise ValueError("GigaChat URLs must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("GigaChat URLs must not contain a query or fragment")
        return value

    @field_validator("giga_verify_ssl", mode="before")
    @classmethod
    def _normalize_giga_verify_ssl(cls, value: object) -> object:
        return parse_env_bool(value, name="GIGA_VERIFY_SSL")

    @field_validator("giga_allow_insecure_http", mode="before")
    @classmethod
    def _normalize_giga_allow_insecure_http(cls, value: object) -> object:
        if value is None:
            return False
        return parse_env_bool(value, name="GIGA_ALLOW_INSECURE_HTTP")

    @field_validator("giga_timeout_seconds", mode="before")
    @classmethod
    def _blank_giga_timeout(cls, value: object) -> object:
        # Name the variable in the error: pydantic's float parser would only
        # report the field name, and a blank process value is authoritative.
        if isinstance(value, str) and not value.strip():
            raise ValueError(
                "GIGA_TIMEOUT_SECONDS must not be blank; set a number of seconds "
                "or remove the variable"
            )
        return value

    @model_validator(mode="after")
    def _validate_giga_http(self) -> Settings:
        """Never send GigaChat credentials over plaintext HTTP without opt-in."""
        if self.giga_allow_insecure_http:
            return self
        auth_key = self.giga_auth_key.get_secret_value().strip()
        client_id = self.giga_client_id.get_secret_value().strip()
        client_secret = self.giga_client_secret.get_secret_value().strip()
        if not (auth_key or (client_id and client_secret)):
            return self
        for name, url in (
            ("GIGA_BASE_URL", self.giga_base_url),
            ("GIGA_TOKEN_URL", self.giga_token_url),
        ):
            if urlsplit(url).scheme.lower() == "http":
                raise ValueError(
                    f"{name} uses plaintext HTTP with configured GigaChat credentials; "
                    "use an https:// URL or set GIGA_ALLOW_INSECURE_HTTP=true to "
                    "explicitly allow sending GigaChat credentials over HTTP"
                )
        return self

    @field_validator("host", mode="before")
    @classmethod
    def _validate_host(cls, value: object) -> object:
        """Reject a blank bind host.

        pydantic would accept ``""`` and uvicorn treats an empty host as "bind
        every interface", which silently defeats every loopback check. A
        process-environment ``FP_HOST=""`` also wins over ``.env``, so validate
        the final value here rather than in one CLI path.
        """
        if value is None:
            return value
        if isinstance(value, (bytes, bytearray)):
            # Decode before the blank check: pydantic would otherwise coerce
            # b"" to "" and bind every interface.
            value = bytes(value).decode("utf-8", "replace")
        if isinstance(value, str):
            host = value.strip()
            if not host:
                raise ValueError(
                    "FP_HOST must not be empty or whitespace; use 127.0.0.1 for a "
                    "loopback-only instance"
                )
            _validate_bind_host(host)
            return host
        return value

    @field_validator("proxy_health_url")
    @classmethod
    def _validate_proxy_health_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("proxy_health_url must be an absolute http(s) URL")
        if parts.username or parts.password:
            raise ValueError("proxy_health_url must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("proxy_health_url must not contain a query or fragment")
        return value

    @field_validator("default_alias")
    @classmethod
    def _validate_default_alias(cls, value: str) -> str:
        value = value.strip()
        if not _ALIAS_PATTERN.fullmatch(value):
            raise ValueError("default_alias must match ^[a-z][a-z0-9_-]{0,31}$")
        return value

    @field_validator("proxy_regions", mode="before")
    @classmethod
    def _decode_proxy_regions(cls, value: object) -> object:
        """Decode ``FP_PROXY_REGIONS`` without echoing its raw value.

        ``NoDecode`` disables pydantic-settings' JSON decoding, so this
        validator receives the raw string and can treat an empty value as "no
        regions".  A mapping (programmatic ``Settings(...)``) passes through.
        """
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return dict(value)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return {}
            # Rejects exact duplicate JSON keys; the helper never echoes raw
            # input because proxy URLs may contain userinfo.
            return decode_proxy_regions_json(text)
        raise ValueError("FP_PROXY_REGIONS must be a JSON object")

    @model_validator(mode="after")
    def _validate_egress_proxy(self) -> Settings:
        try:
            endpoints = parse_proxy_urls(
                self.proxy_urls.get_secret_value(),
                allow_private=True,
            )
        except ValueError as exc:
            raise ValueError(f"invalid FP_PROXY_URLS: {exc}") from None
        try:
            # Canonicalise safe_url keys and lowercase tags so every downstream
            # consumer (pool, status, UI) sees the same mapping.
            self.proxy_regions = parse_proxy_regions(self.proxy_regions, endpoints)
        except ValueError as exc:
            raise ValueError(f"invalid FP_PROXY_REGIONS: {exc}") from None
        if self.proxy_mode is not EgressProxyMode.OFF and not endpoints:
            raise ValueError(
                f"FP_PROXY_MODE={self.proxy_mode.value} requires at least one proxy URL "
                "in FP_PROXY_URLS"
            )
        return self

    @model_validator(mode="after")
    def _validate_limits(self) -> Settings:
        if self.default_max_tokens > self.max_output_tokens:
            raise ValueError("FP_DEFAULT_MAX_TOKENS must be <= FP_MAX_OUTPUT_TOKENS")
        if self.allow_anonymous and not self.api_key_list and not is_loopback_host(self.host):
            raise ValueError(
                "FP_ALLOW_ANONYMOUS=true requires FP_HOST to be a loopback address "
                "(127.0.0.1, ::1 or localhost). Use FP_API_KEYS for a network-accessible host."
            )
        if not self.api_key_list and not self.allow_anonymous:
            raise ValueError(
                "Client authentication is not configured: FP_API_KEYS is empty and "
                "FP_ALLOW_ANONYMOUS is false. This is the key OpenCode/curl sends, "
                "not a provider token. Generate one with "
                '`uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`, '
                "set FP_API_KEYS=<key> in .env, or set FP_ALLOW_ANONYMOUS=true for a "
                "loopback-only test instance. Provider tokens are configured separately "
                "with `uv run freeproxy-auth login ...`."
            )
        placeholder_keys = [key for key in self.api_key_list if is_placeholder_key(key)]
        if placeholder_keys:
            # Do not echo the value: a copied .env.example placeholder is
            # public, but real keys in a mixed list are not.
            raise ValueError(
                "FP_API_KEYS contains a public placeholder; remove it from .env "
                "and the process environment, or run "
                "`uv run freeproxy-up --force-env`"
            )
        if self.admin_key and is_placeholder_key(self.admin_key):
            raise ValueError(
                "FP_ADMIN_API_KEY is a public placeholder; remove it from .env "
                "and the process environment, or run "
                "`uv run freeproxy-up --force-env`"
            )
        short_keys = [key for key in self.api_key_list if len(key) < 16]
        if short_keys:
            raise ValueError("client API keys must be at least 16 characters")
        if self.admin_key and len(self.admin_key) < 16:
            raise ValueError("FP_ADMIN_API_KEY must be at least 16 characters")
        if self.admin_key and self.admin_key in self.api_key_list:
            raise ValueError("FP_ADMIN_API_KEY must not equal a client API key")
        if self.verification_hold_seconds >= self.verification_ttl_seconds:
            raise ValueError(
                "FP_VERIFICATION_HOLD_SECONDS must be less than FP_VERIFICATION_TTL_SECONDS"
            )
        return self

    @model_validator(mode="after")
    def _validate_chat_sessions_file(self) -> Settings:
        """Refuse an effective sticky-chat store that overwrites credentials.

        ``chat_sessions_path`` may be an explicit ``FP_CHAT_SESSIONS_FILE`` or
        derived from ``auth_store_path``; both are checked, so a token store
        named ``chat_sessions.json`` cannot be overwritten on commit. Existing
        paths are compared by inode and missing paths case-insensitively,
        because macOS APFS is case-insensitive while ``Path.resolve`` preserves
        case.
        """
        candidates: list[Path] = [
            self.auth_store_path,
            self.providers_file,
            *_RESERVED_CHAT_SESSIONS_PATHS,
        ]
        target = self.chat_sessions_path
        if any(_paths_collide(target, candidate) for candidate in candidates):
            # Never echo the path itself: it may be an operator's private location.
            raise ValueError(
                "effective chat_sessions_path (FP_CHAT_SESSIONS_FILE or the "
                "derived default) must not point at or collide with auth_store_path, "
                "providers_file, .env or the provider registry "
                "(config/providers.json or config/providers.local.json); choose a "
                "separate path"
            )
        return self

    @property
    def bind_host(self) -> str:
        """Host value uvicorn can bind; ``host`` keeps its URL form.

        Uvicorn does not accept every form that is valid in a URL: a bracketed
        IPv6 literal fails to bind on POSIX and ``*`` fails everywhere, while
        URL building needs ``[::1]`` to produce ``http://[::1]:8080``. Keep the
        operator's value in ``host`` and normalize only the bind address.
        """
        if self.host == "*":
            return "0.0.0.0"
        if self.host.startswith("[") and self.host.endswith("]"):
            return self.host[1:-1]
        return self.host

    @property
    def chat_sessions_path(self) -> Path:
        """Sticky-chat store path, next to the token store by default."""
        if self.chat_sessions_file is not None:
            return self.chat_sessions_file
        return self.auth_store_path.parent / "chat_sessions.json"

    @property
    def api_key_list(self) -> list[str]:
        raw = self.api_keys.get_secret_value()
        keys: list[str] = []
        for item in raw.split(","):
            item = item.strip()
            if item and item not in keys:
                keys.append(item)
        return keys

    @property
    def admin_key(self) -> str:
        return self.admin_api_key.get_secret_value().strip()

    @property
    def trusted_proxy_networks(self) -> tuple[ProxyNetwork, ...]:
        return parse_trusted_proxies(self.trusted_proxies)

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


def _load_env(env_file: Path | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    path = env_file or Path(".env")
    if path.is_file():
        try:
            for key, value in dotenv_values(path).items():
                if value is not None:
                    values[str(key)] = str(value)
        except OSError as exc:
            raise ConfigurationError(f"Cannot read {path}: {exc.strerror}") from None
    # Real environment variables always win over .env, matching pydantic-settings.
    values.update(os.environ)
    return values


def load_env_values(env_file: Path | None = None) -> dict[str, str]:
    """Public wrapper around the ``.env`` + process-environment merge."""
    return _load_env(env_file)


def env_value(env: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive lookup matching pydantic-settings; last entry wins."""
    wanted = name.upper()
    found: str | None = None
    for key, value in env.items():
        if key.upper() == wanted:
            found = value
    return found


def env_flag(env: Mapping[str, str], name: str) -> bool:
    """Return True for the same spellings as pydantic bools (case-insensitive)."""
    value = env_value(env, name)
    return value is not None and value.strip().lower() in _BOOL_TRUE_VALUES


def parse_env_bool(value: object, *, name: str = "value") -> bool:
    """Parse a boolean environment value consistently across every command.

    Accepts ``1/true/t/yes/y/on`` and ``0/false/f/no/n/off`` in any case, with
    surrounding whitespace ignored. A missing value (``None``) means ``True``,
    the GigaChat default. A present but blank value is a configuration error:
    blank values in the process environment are authoritative and must not
    silently flip a setting. Anything else raises ``ValueError`` naming the
    variable.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    text = str(value).strip().lower()
    if not text:
        raise ValueError(
            f"{name} must not be blank; set true/false, yes/no, on/off or 1/0, "
            "or remove the variable"
        )
    if text in _BOOL_TRUE_VALUES:
        return True
    if text in _BOOL_FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be a boolean (true/false, yes/no, on/off or 1/0), got {value!r}")


def resolve_giga_env(
    env: Mapping[str, str],
    name: str,
    env_file: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve a GigaChat variable with the same priority as ``Settings``.

    Process environment wins over ``.env``; inside each source the canonical
    ``GIGA_*`` name wins over its ``FP_GIGA_*`` alias.

    Inside ``.env`` a blank value means "unset": skip it and continue to the
    alias, then to the next source. In the process environment a present name
    (even blank or whitespace-only) is the answer and stops the search; that
    is how an operator disables a provider without editing ``.env``.
    """
    for candidate in (name, f"FP_{name}"):
        value = env_value(env, candidate)
        if value is not None:
            return value.strip()
    if env_file is not None:
        for candidate in (name, f"FP_{name}"):
            value = env_value(env_file, candidate)
            if value is not None and value.strip():
                return value.strip()
    return None


def _provider_flag(value: object) -> bool:
    """Match pydantic's bool coercion for raw registry values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _BOOL_TRUE_VALUES
    return bool(value)


def _raw_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _valid_api_key_value(value: str) -> bool:
    return (
        bool(value)
        and "${" not in value
        and not any(ch in value for ch in "\r\n")
        and not is_placeholder_key(value)
    )


def _valid_folder_value(value: str) -> bool:
    return bool(_FOLDER_ID_PATTERN.fullmatch(value))


def _valid_base_url_value(value: str) -> bool:
    if not value:
        return False
    parts = urlsplit(value)
    return (
        parts.scheme in {"http", "https"}
        and bool(parts.netloc)
        and not parts.username
        and not parts.password
        and not parts.query
        and not parts.fragment
    )


def _header_value(headers: object, name: str) -> str:
    if not isinstance(headers, dict):
        return ""
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == name.lower():
            return _raw_text(value)
    return ""


def _apply_auth_store_overlay(providers: list[Any], auth_store: Path | None) -> None:
    """Fill/enable ``auto_enable`` providers from the manual-login store.

    Env/config values win. Missing, unreadable or incomplete store data leaves
    the provider disabled instead of failing the whole registry. Only the
    provider ID and exception type are logged.
    """
    store = None
    if auth_store is not None:
        try:
            from .auth.store import TokenStore

            store = TokenStore(auth_store)
        except Exception as exc:  # noqa: BLE001 - config must never break on auth
            logger.warning(
                "auth store overlay unavailable (%s); auto_enable providers stay disabled",
                type(exc).__name__,
            )

    for provider in providers:
        if not isinstance(provider, dict):
            continue
        if "auto_enable" not in provider:
            continue
        if not _provider_flag(provider.get("auto_enable", False)):
            # auto_enable:false opts out of store-based enabling. Without an
            # explicit enabled flag the provider stays disabled.
            provider.setdefault("enabled", False)
            continue
        provider_id = provider.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            continue
        explicit_disabled = "enabled" in provider and not _provider_flag(provider["enabled"])

        stored: dict[str, Any] | None = None
        if store is not None:
            try:
                stored = store.provider(provider_id)
            except Exception as exc:  # noqa: BLE001 - log no values
                logger.warning(
                    "cannot read auth store entry for provider '%s' (%s); "
                    "keeping it disabled unless env/config has credentials",
                    provider_id,
                    type(exc).__name__,
                )

        api_key = _raw_text(provider.get("api_key"))
        if not _valid_api_key_value(api_key):
            stored_key = _raw_text(stored.get("api_key")) if isinstance(stored, dict) else ""
            if _valid_api_key_value(stored_key):
                api_key = stored_key
                provider["api_key"] = stored_key

        folder_id = _raw_text(provider.get("folder_id"))
        if not _valid_folder_value(folder_id):
            stored_folder = _raw_text(stored.get("folder_id")) if isinstance(stored, dict) else ""
            if _valid_folder_value(stored_folder):
                folder_id = stored_folder
                provider["folder_id"] = stored_folder

        base_url = _raw_text(provider.get("base_url"))
        stored_base_url = _raw_text(stored.get("base_url")) if isinstance(stored, dict) else ""
        if not _valid_base_url_value(base_url) and _valid_base_url_value(stored_base_url):
            provider["base_url"] = stored_base_url

        if _valid_folder_value(folder_id):
            extra_headers = provider.get("extra_headers")
            if not isinstance(extra_headers, dict):
                extra_headers = {}
                provider["extra_headers"] = extra_headers
            if not _header_value(extra_headers, "OpenAI-Project"):
                extra_headers["OpenAI-Project"] = folder_id
            if not _header_value(extra_headers, "x-project"):
                extra_headers["x-project"] = folder_id

        provider["enabled"] = bool(
            not explicit_disabled
            and _valid_api_key_value(api_key)
            and _valid_folder_value(folder_id)
        )


def _expand_env(value: str, env: Mapping[str, str], missing: set[str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        resolved = env.get(name)
        if resolved:
            return resolved
        if default is not None:
            return default
        missing.add(name)
        return ""

    return _ENV_PATTERN.sub(replace, value)


def _expand_tree(value: Any, env: Mapping[str, str], missing: set[str]) -> Any:
    if isinstance(value, dict):
        return {key: _expand_tree(item, env, missing) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_tree(item, env, missing) for item in value]
    if isinstance(value, str):
        return _expand_env(value, env, missing)
    return value


def load_proxy_config(
    path: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    auth_store: Path | None = None,
) -> ProxyConfig:
    config_path = Path(path)
    env_values = dict(env) if env is not None else _load_env()
    try:
        raw = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigurationError(
            f"Providers config not found: {config_path}. "
            "Run from the project root (where .env and config/providers.json "
            "live) or set FP_PROVIDERS_FILE."
        ) from None
    except OSError as exc:
        raise ConfigurationError(
            f"Cannot read providers config {config_path}: {exc.strerror}"
        ) from None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(
            f"Invalid JSON in {config_path} at line {exc.lineno}, column {exc.colno}"
        ) from None

    missing: set[str] = set()
    data = _expand_tree(parsed, env_values, missing)
    if missing:
        names = ", ".join(sorted(missing))
        raise ConfigurationError(
            f"Missing environment variables referenced by providers config: {names}. "
            "Set them in the environment or in .env."
        )

    # Manual-login providers (Yandex) stay disabled until the auth store has an
    # API key and folder ID. The overlay runs before demo switches so a
    # FP_DEMO_ONLY process can still disable them last.
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        _apply_auth_store_overlay(data["providers"], auth_store)

    # Demo providers are never enabled by accident: the registry ships them
    # disabled and only an explicit opt-in flips them on. A custom registry
    # that enables one deliberately is left untouched. Apply both switches to
    # the raw dict before validation so `_validate_secrets` sees the final
    # `enabled` state.
    opt_in = env_flag(env_values, "FP_DEMO_PROVIDER")
    demo_only = env_flag(env_values, "FP_DEMO_ONLY")
    demo_only_disabled: list[str] = []
    if isinstance(data, dict) and isinstance(data.get("providers"), list):
        for provider in data["providers"]:
            if not isinstance(provider, dict):
                continue
            is_demo = _provider_flag(provider.get("demo", False))
            if opt_in and is_demo:
                provider["enabled"] = True
            if demo_only and not is_demo:
                provider["enabled"] = False
                provider_id = provider.get("id")
                if isinstance(provider_id, str):
                    demo_only_disabled.append(provider_id)

    try:
        config = ProxyConfig.model_validate(data)
    except ValidationError as exc:
        details = []
        for error in validation_errors(exc)[:5]:
            location = ".".join(str(part) for part in error["loc"])
            details.append(f"{location}: {error['msg']}")
        raise ConfigurationError(
            f"Invalid providers config {config_path}: " + "; ".join(details)
        ) from None

    if demo_only_disabled:
        logger.warning(
            "FP_DEMO_ONLY disables non-demo provider(s): %s",
            ", ".join(demo_only_disabled),
        )
    if demo_only and not any(provider.demo and provider.enabled for provider in config.providers):
        raise ConfigurationError(
            "FP_DEMO_ONLY requires at least one enabled demo provider; "
            "set FP_DEMO_PROVIDER=true or enable a demo provider in the registry."
        )

    enabled_demos = [
        provider.id for provider in config.providers if provider.demo and provider.enabled
    ]
    if enabled_demos:
        logger.warning(
            "demo provider(s) enabled: %s; prompts are sent to a public third-party "
            "service that may log or cache them and has no uptime guarantee",
            ", ".join(enabled_demos),
        )
    return config
