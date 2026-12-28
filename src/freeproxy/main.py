from __future__ import annotations

import argparse
import asyncio
import logging
import ssl
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from . import __version__
from .api import admin, chat, health, models, responses
from .api.body_limit import BodyLimitMiddleware, connection_close_headers
from .auth.paths import AuthPaths
from .auth_throttle import AuthThrottle
from .chat_sessions import ChatSessionRegistry
from .cli_io import make_output_robust
from .config import (
    ProviderConfig,
    ProxyConfig,
    Settings,
    is_loopback_host,
    load_env_values,
    load_proxy_config,
    validation_errors,
)
from .egress import EgressProxyMode, ProxyPool
from .errors import ConfigurationError, ProxyError, VerificationRequired
from .logging import configure_logging
from .metrics import Metrics
from .middleware import GatewayPauseMiddleware, RequestContextMiddleware
from .native.arena import create_arena_app
from .native.deepseek import create_deepseek_app
from .native.giga import create_giga_app, resolve_giga_verify
from .native.glm import create_glm_app
from .native.qwen import create_qwen_app
from .native.transport import StreamingASGITransport
from .profiles import build_client_policy, build_provider_policy
from .providers.base import ProviderRuntime
from .providers.http import ProviderHTTP
from .rate_limit import ClientLimiter
from .services.proxy import ProxyService
from .services.routing import ModelRouter
from .ui import UIError, UISessionStore, render_error_page
from .ui import router as ui_router
from .ui.rendering import STATIC_DIR
from .ui.security import UI_SECURITY_HEADERS, UISecurityHeadersMiddleware
from .ui.static import LoopbackOnlyStaticFiles
from .verification.broker import VerificationBroker
from .verification.browser import validate_refreshed_credentials

logger = logging.getLogger("freeproxy.lifecycle")


async def _discover_loop(
    runtimes: dict[str, ProviderRuntime],
    ttl_seconds: int,
    timeout_seconds: float,
) -> None:
    while True:
        # Disabled providers (including the opt-in demo) and static registries
        # must not be contacted for model discovery. Their config is still kept
        # for status output.
        enabled = [
            runtime
            for runtime in runtimes.values()
            if runtime.config.enabled and runtime.config.discover_models
        ]
        await asyncio.gather(
            *(runtime.refresh_models(timeout_seconds) for runtime in enabled),
            return_exceptions=True,
        )
        await asyncio.sleep(ttl_seconds)


def _build_client(
    settings: Settings, transport: httpx.AsyncBaseTransport | None
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(
            30.0,
            connect=settings.request_connect_timeout_seconds,
            write=30.0,
            pool=10.0,
        ),
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=10),
        follow_redirects=False,
        trust_env=False,
    )


def _giga_provider_config(provider: ProviderConfig, settings: Settings) -> ProviderConfig:
    """Apply GIGA_MODEL to the native GigaChat provider's default model."""
    if provider.native != "giga":
        return provider
    requested = settings.giga_model
    if requested in provider.models:
        if requested != provider.default_model:
            return provider.model_copy(update={"default_model": requested})
        return provider
    logger.warning(
        "GIGA_MODEL '%s' is not listed for provider '%s' (models: %s); keeping default_model '%s'",
        requested,
        provider.id,
        ", ".join(provider.models) or "none",
        provider.default_model,
    )
    return provider


def _browser_proxy_provider(
    pool: ProxyPool,
    provider_id: str,
    region: str | None = None,
) -> Callable[[], tuple[int, dict[str, str]] | None]:
    """Bind the egress pool to a Playwright ``proxy=`` selector.

    The returned callable yields ``(index, playwright_proxy)`` or ``None``
    when no healthy proxy is available; the browser transport fails closed in
    that case.  Only the index is ever logged.  ``region`` scopes the selection
    exactly like the HTTP transport, so one provider/region keeps one sticky
    endpoint for both paths.
    """

    def select() -> tuple[int, dict[str, str]] | None:
        state = pool.select(provider_id, region=region, browser_only=True)
        if state is None:
            return None
        return state.index, state.endpoint.playwright_proxy

    return select


def _require_https_egress_urls(provider: ProviderConfig) -> None:
    """Reject cleartext generic-provider URLs when the egress proxy is on.

    An HTTP upstream reached through an HTTP proxy sends the provider API key
    in cleartext to the proxy.  Requiring HTTPS preserves TLS end-to-end so
    the trusted proxy only sees a CONNECT tunnel.
    """
    for label, url in (
        ("base_url", provider.base_url),
        ("models_url", provider.models_url),
        ("health_check_url", provider.health_check_url),
    ):
        if urlsplit(url).scheme.lower() != "https":
            raise ConfigurationError(
                f"Provider '{provider.id}' uses the egress proxy but {label} is not "
                "HTTPS; provider credentials must not cross a plaintext proxy. "
                "Use https:// for the upstream."
            )


class ClientAPICORSMiddleware(CORSMiddleware):
    """Apply CORS only to the public client API surface.

    ``/admin`` and ``/ui`` are same-origin operator surfaces: emitting CORS
    headers (including preflight ``OPTIONS`` and early middleware responses)
    for them would contradict the Origin checks enforced by those routes.
    """

    @staticmethod
    def _is_operator_path(path: str) -> bool:
        return (
            path == "/admin"
            or path.startswith("/admin/")
            or path == "/ui"
            or path.startswith("/ui/")
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and self._is_operator_path(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    proxy_config: ProxyConfig | None = None,
    *,
    http_transport: httpx.AsyncBaseTransport | None = None,
    native_http_transports: dict[str, httpx.AsyncBaseTransport] | None = None,
    native_transports: dict[str, Any] | None = None,
    start_discovery: bool = True,
    egress_pool: ProxyPool | None = None,
    yandex_env: Mapping[str, str] | None = None,
    chat_sessions: ChatSessionRegistry | None = None,
) -> FastAPI:
    settings = settings or Settings()
    # Defense in depth: an already-constructed Settings may have been mutated
    # (e.g. model_copy) without re-running the model validator. Never trust it
    # to keep the anonymous/loopback invariant.
    if (
        settings.allow_anonymous
        and not settings.api_key_list
        and not is_loopback_host(settings.host)
    ):
        raise ConfigurationError(
            "FP_ALLOW_ANONYMOUS=true requires FP_HOST to be a loopback address "
            "(127.0.0.1, ::1 or localhost). Use FP_API_KEYS for a network-accessible host."
        )
    proxy_config = proxy_config or load_proxy_config(
        settings.providers_file,
        auth_store=settings.auth_store_path,
    )
    if settings.default_alias not in proxy_config.aliases:
        available = ", ".join(sorted(proxy_config.aliases)) or "none"
        raise ConfigurationError(
            f"FP_DEFAULT_ALIAS='{settings.default_alias}' is not defined in "
            f"providers config aliases (available: {available})"
        )
    log_buffer = configure_logging(settings.log_level, settings.log_format)
    if settings.admin_key and not is_loopback_host(settings.host):
        logger.warning(
            "UI and admin API are reachable over HTTP on non-loopback host %s; "
            "use a TLS reverse proxy",
            settings.host,
        )
    if settings.local_ui and not settings.admin_key:
        logger.warning(
            "FP_LOCAL_UI is enabled without FP_ADMIN_API_KEY: /ui and /admin/* are "
            "open to loopback callers. A same-host reverse proxy is NOT detected, "
            "so keep FP_ADMIN_API_KEY on a shared or proxied host."
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = egress_pool if egress_pool is not None else ProxyPool.from_settings(settings)
        client = _build_client(settings, http_transport)
        native_clients: list[httpx.AsyncClient] = []
        provider_clients: list[httpx.AsyncClient] = []
        native_closers: list[Any] = []
        discovery_task: asyncio.Task[None] | None = None
        verification: VerificationBroker | None = None
        registry = chat_sessions or ChatSessionRegistry(
            settings.chat_sessions_path,
            max_entries=settings.chat_session_max_entries,
            lock_timeout_seconds=settings.chat_lock_timeout_seconds,
        )
        try:
            # Loading never writes the store: an instance without any
            # chat_reuse provider leaves no chat_sessions.json behind.
            await registry.load()
            if any(provider.chat_reuse for provider in proxy_config.providers):
                # The JSON store and its salt are read once and rewritten by
                # one process. Multiple workers would clobber each other's
                # records (and the salt), so sticky chat only supports a
                # single gateway worker.
                logger.warning(
                    "sticky chat store is process-local; run a single gateway worker "
                    "(do not use uvicorn --workers > 1)"
                )
            if pool is not None:
                await pool.start()
            app.state.egress_pool = pool

            metrics = Metrics(started_at=time.time())
            runtimes: dict[str, ProviderRuntime] = {}
            client_policy = build_client_policy(settings)
            for provider in proxy_config.providers:
                provider_config = _giga_provider_config(provider, settings)
                provider_client = client
                control_client: httpx.AsyncClient | None = None
                profile_controller = None
                proxy_opt_in = pool is not None and pool.enabled and provider.egress_proxy
                if (
                    proxy_opt_in
                    and provider.enabled
                    and provider.egress_region is not None
                    and not pool.has_region(provider.egress_region)
                ):
                    raise ConfigurationError(
                        f"Provider '{provider.id}' requires egress region "
                        f"'{provider.egress_region}', but no configured proxy has that "
                        "region; set FP_PROXY_REGIONS or remove egress_region."
                    )
                if (
                    proxy_opt_in
                    and provider.enabled
                    and provider.egress_browser
                    and not pool.has_http_endpoint(provider.egress_region)
                ):
                    region_hint = (
                        f" in region '{provider.egress_region}'"
                        if provider.egress_region is not None
                        else ""
                    )
                    raise ConfigurationError(
                        f"Provider '{provider.id}' enables browser egress{region_hint}, "
                        "but the egress pool has no http(s) proxy. Browser egress in "
                        "phase 2 intentionally supports only HTTP(S): Playwright itself "
                        "supports SOCKSv5, but SOCKS5 is not implemented for browser "
                        "traffic. Add an http:// or https:// proxy or disable "
                        "egress_browser."
                    )
                if proxy_opt_in and provider.enabled and provider.native is None:
                    _require_https_egress_urls(provider)
                proxy_verify: bool | ssl.SSLContext = True
                if provider.native == "giga":
                    if proxy_opt_in and provider.enabled:
                        if not settings.giga_verify_ssl:
                            raise ConfigurationError(
                                "GigaChat egress proxying requires TLS verification; "
                                "set GIGA_VERIFY_SSL=true (or remove it) before enabling "
                                "egress_proxy for the giga provider"
                            )
                        if urlsplit(settings.giga_base_url).scheme.lower() != "https":
                            raise ConfigurationError(
                                "GigaChat egress proxying requires an HTTPS GIGA_BASE_URL; "
                                "the access token must not be sent through a plaintext proxy."
                            )
                    # The same CA/verify decision must reach the proxy
                    # transport: httpx ignores a custom transport's client
                    # ``verify`` argument. ``resolve_giga_verify`` returns
                    # ``True``/``False`` or an ``ssl.SSLContext`` built from the
                    # CA bundle (never a deprecated path string).
                    proxy_verify, _ = resolve_giga_verify(
                        settings.giga_verify_ssl, settings.giga_ca_bundle
                    )
                proxy_transport = (
                    pool.transport(
                        provider.id,
                        verify=proxy_verify,
                        allow_hosts=provider.egress_allow_hosts,
                        region=provider.egress_region,
                    )
                    if proxy_opt_in
                    else None
                )
                browser_proxy_provider = None
                browser_proxy_failure = None
                if proxy_opt_in and provider.egress_browser:
                    browser_proxy_provider = _browser_proxy_provider(
                        pool,
                        provider.id,
                        provider.egress_region,
                    )
                    browser_proxy_failure = pool.mark_failure
                if provider.native is not None:
                    # Test transports double as the direct token path for
                    # providers whose auth must never use the egress pool.
                    injected = (native_http_transports or {}).get(provider.native)
                    chat_transport = injected or proxy_transport
                    if provider.native == "deepseek":
                        native_app = create_deepseek_app(
                            settings.auth_store_path,
                            transport=chat_transport,
                            chat_sessions=registry,
                            provider_id=provider.id,
                        )
                    elif provider.native == "qwen":
                        native_app = create_qwen_app(
                            settings.auth_store_path,
                            transport=(native_transports or {}).get("qwen"),
                            headless=settings.qwen_headless,
                            model_ttl_seconds=settings.model_discovery_ttl_seconds,
                            proxy_provider=browser_proxy_provider,
                            proxy_failure=browser_proxy_failure,
                            chat_sessions=registry,
                            provider_id=provider.id,
                        )
                    elif provider.native == "glm":
                        native_app = create_glm_app(
                            settings.auth_store_path,
                            transport=(native_transports or {}).get("glm"),
                            http_transport=chat_transport,
                            chat_sessions=registry,
                            provider_id=provider.id,
                        )
                    elif provider.native == "arena":
                        injected_arena_http = (native_http_transports or {}).get("arena")
                        catalog_transport = injected_arena_http or (
                            proxy_transport
                            if proxy_opt_in
                            and pool is not None
                            and pool.mode is EgressProxyMode.ALL
                            else None
                        )
                        native_app = create_arena_app(
                            settings.auth_store_path,
                            transport=(native_transports or {}).get("arena"),
                            http_transport=catalog_transport,
                            headless=settings.arena_headless,
                            model_ttl_seconds=settings.model_discovery_ttl_seconds,
                            proxy_provider=browser_proxy_provider,
                            proxy_failure=browser_proxy_failure,
                        )
                    elif provider.native == "giga":
                        native_app = create_giga_app(
                            auth_key=settings.giga_auth_key.get_secret_value(),
                            client_id=settings.giga_client_id.get_secret_value(),
                            client_secret=settings.giga_client_secret.get_secret_value(),
                            scope=settings.giga_scope,
                            token_url=settings.giga_token_url,
                            base_url=settings.giga_base_url,
                            ca_bundle=settings.giga_ca_bundle,
                            verify_ssl=settings.giga_verify_ssl,
                            timeout_seconds=settings.giga_timeout_seconds,
                            model=provider_config.default_model,
                            transport=chat_transport,
                            # OAuth never uses the egress pool, even when chat does.
                            token_transport=injected,
                        )
                    else:
                        raise ConfigurationError(
                            f"Native provider '{provider.native}' is not implemented"
                        )
                    provider_client = httpx.AsyncClient(
                        transport=StreamingASGITransport(native_app),
                        base_url=provider.base_url,
                        timeout=httpx.Timeout(
                            provider.timeout_seconds,
                            connect=settings.request_connect_timeout_seconds,
                        ),
                        trust_env=False,
                    )
                    profile_controller = getattr(native_app.state, "profile_controller", None)
                    native_clients.append(provider_client)
                    closer = getattr(native_app.state, "close", None)
                    if closer is not None:
                        native_closers.append(closer)
                else:
                    injected = http_transport
                    chat_transport = injected or proxy_transport
                    control_transport = injected or (
                        proxy_transport
                        if proxy_opt_in and pool is not None and pool.mode is EgressProxyMode.ALL
                        else None
                    )
                    if chat_transport is None or chat_transport is injected:
                        chat_client = client
                    else:
                        chat_client = _build_client(settings, chat_transport)
                        provider_clients.append(chat_client)
                    if control_transport is None or control_transport is injected:
                        control_client = client
                    elif control_transport is chat_transport:
                        control_client = chat_client
                    else:
                        control_client = _build_client(settings, control_transport)
                        provider_clients.append(control_client)
                    provider_client = chat_client

                http = ProviderHTTP(
                    provider_client,
                    provider_config,
                    control_client=control_client,
                )
                runtimes[provider.id] = ProviderRuntime(
                    provider_config,
                    http,
                    metrics,
                    health_timeout_seconds=settings.model_discovery_timeout_seconds,
                    limit_policy=build_provider_policy(settings, provider_config),
                    profile_controller=profile_controller,
                )

            router = ModelRouter(
                proxy_config,
                runtimes,
                default_alias=settings.default_alias,
                strict_models=settings.strict_models,
            )
            client_limiter = ClientLimiter(
                client_rpm=client_policy.client_rpm,
                daily_requests=client_policy.daily_requests,
                anonymous_daily_requests=client_policy.anonymous_daily_requests,
                global_rpm=client_policy.global_rpm,
                max_concurrency=client_policy.max_concurrency,
                profile=client_policy.profile.value,
            )
            verification = VerificationBroker(
                mode=settings.verification_mode,
                hold_seconds=settings.verification_hold_seconds,
                ttl_seconds=settings.verification_ttl_seconds,
                max_attempts=settings.verification_max_attempts,
                retry_after_seconds=settings.verification_retry_after_seconds,
                metrics=metrics,
            )

            async def validate_verification(session: Any) -> tuple[bool, str]:
                return await asyncio.to_thread(
                    validate_refreshed_credentials,
                    session.provider,
                    settings.auth_store_path,
                )

            async def resume_profile(provider_id: str) -> None:
                runtime = runtimes.get(provider_id)
                if runtime is not None:
                    await runtime.resume_profile()
                    runtime.clear_verification()

            verification.set_completion_validator(validate_verification)
            verification.set_resume_callback(resume_profile)
            verification.start()
            proxy = ProxyService(
                settings,
                router,
                runtimes,
                metrics,
                global_max_concurrency=client_policy.global_max_concurrency,
                verification=verification,
                egress_pool=pool,
                chat_sessions=registry,
            )

            app.state.settings = settings
            app.state.proxy_config = proxy_config
            app.state.metrics = metrics
            app.state.runtimes = runtimes
            app.state.router = router
            app.state.client_limiter = client_limiter
            app.state.client_policy = client_policy
            app.state.proxy = proxy
            app.state.chat_sessions = registry
            app.state.verification_broker = verification
            app.state.auth_paths_loader = AuthPaths.from_env
            # Stable merged .env + process snapshot for UI/status source
            # labels. Tests may inject yandex_env to stay isolated.
            app.state.yandex_env = dict(yandex_env) if yandex_env is not None else load_env_values()
            app.state.started_at = time.time()

            if start_discovery:
                discovery_task = asyncio.create_task(
                    _discover_loop(
                        runtimes,
                        settings.model_discovery_ttl_seconds,
                        settings.model_discovery_timeout_seconds,
                    )
                )

            logger.info(
                "gateway started with providers: %s",
                ", ".join(
                    f"{provider.id}({provider.route_prefix})"
                    for provider in proxy_config.providers
                    if provider.enabled
                ),
                extra={"rate_limit_profile": settings.rate_limit_profile.value},
            )
            yield
        finally:
            if discovery_task is not None:
                discovery_task.cancel()
                with suppress(asyncio.CancelledError):
                    await discovery_task
            if verification is not None:
                await verification.aclose()
            for closer in native_closers:
                with suppress(Exception):
                    await closer()
            for native_client in native_clients:
                await native_client.aclose()
            for provider_client in provider_clients:
                await provider_client.aclose()
            await client.aclose()
            if pool is not None:
                await pool.aclose()
            try:
                await registry.aclose()
            except Exception as exc:  # noqa: BLE001 - shutdown must not fail on persistence
                logger.warning(
                    "could not persist chat sessions on shutdown (%s)",
                    type(exc).__name__,
                )
            logger.info("gateway stopped")

    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        description=(
            "Unified OpenAI-compatible gateway for GLM, Qwen, DeepSeek, "
            "GigaChat, YandexGPT, Arena and demo providers. Client keys, "
            "model routing, aliases and rate limits are enforced here."
        ),
        lifespan=lifespan,
    )

    # Available to early error handlers even before lifespan completes.
    app.state.settings = settings
    app.state.proxy_config = proxy_config
    app.state.started_at = time.time()
    app.state.log_buffer = log_buffer
    app.state.ui_sessions = UISessionStore()
    app.state.admin_auth_throttle = AuthThrottle()
    # Process-local operator pause, default off and reset on restart.
    app.state.gateway_paused = False
    app.state.ui_readiness_force = {"lock": None, "at": 0.0, "result": None}

    # Gateway pause sits between RequestContext and the router: it runs after
    # request IDs/security headers/access logging are installed, but before
    # auth and any provider work. Registration order is reversed at runtime,
    # so it is added before RequestContext (and BodyLimit is added after both).
    app.add_middleware(GatewayPauseMiddleware)
    app.add_middleware(
        RequestContextMiddleware,
        profile_ref=lambda: (
            app.state.client_policy.profile.value
            if getattr(app.state, "client_policy", None) is not None
            else settings.rate_limit_profile.value
        ),
    )
    # Body limit sits inside the client-API CORS middleware (added next) and
    # inside the UI security middleware (added last). CORS is scoped to the
    # client API only: operator paths (/admin, /ui) never get CORS headers,
    # even on early 413/408 responses, while UI security headers still apply
    # to /ui responses.
    app.add_middleware(BodyLimitMiddleware, settings_getter=lambda: app.state.settings)
    if settings.cors_origin_list:
        app.add_middleware(
            ClientAPICORSMiddleware,
            allow_origins=settings.cors_origin_list,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "X-API-Key",
                "X-Admin-Key",
                "X-FreeProxy-Provider",
                "X-FreeProxy-Session",
                "X-FreeProxy-Stateless",
                "X-Agent-Session",
                "X-Request-ID",
            ],
            expose_headers=[
                "X-Request-ID",
                "X-FreeProxy-Provider",
                "X-FreeProxy-Model",
                "X-FreeProxy-Route",
                "X-FreeProxy-Requested-Model",
                "X-FreeProxy-Fallback",
                "X-FreeProxy-Chat-Reused",
                "X-FreeProxy-Upstream-Status",
                "X-FreeProxy-Attempts",
                "X-FreeProxy-Verification",
                "X-FreeProxy-Verification-Reason",
                "X-RateLimit-Limit",
                "X-RateLimit-Remaining",
                "X-RateLimit-Reset",
                "X-RateLimit-Policy",
                "X-RateLimit-Scope",
                "X-RateLimit-Daily-Limit",
                "X-RateLimit-Daily-Remaining",
                "X-RateLimit-Daily-Reset",
                "X-RateLimit-Global-Limit",
                "X-RateLimit-Global-Remaining",
                "X-RateLimit-Global-Reset",
                "X-RateLimit-Provider-Limit",
                "X-RateLimit-Provider-Remaining",
                "X-RateLimit-Provider-Reset",
                "X-RateLimit-Profile",
                "X-Provider",
                "Retry-After",
            ],
        )

    app.add_middleware(UISecurityHeadersMiddleware)

    @app.exception_handler(ProxyError)
    async def proxy_error_handler(request: Request, exc: ProxyError) -> JSONResponse:
        headers = dict(exc.headers)
        if exc.status_code in {408, 413}:
            headers.update(connection_close_headers(request.scope))
        rate_headers = getattr(request.state, "rate_limit_headers", None)
        if isinstance(rate_headers, dict):
            for name, value in rate_headers.items():
                headers.setdefault(name, value)
        if exc.status_code >= 500:
            metrics = getattr(request.app.state, "metrics", None)
            if metrics is not None:
                metrics.gateway_errors += 1
                if isinstance(exc, VerificationRequired):
                    metrics.verification_required_errors += 1
        logger.warning(
            "proxy error",
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "provider": exc.provider,
                "status_code": exc.status_code,
                "route": getattr(request.state, "route", None),
            },
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.payload(),
            headers=headers,
        )

    @app.exception_handler(UIError)
    async def ui_error_handler(request: Request, exc: UIError) -> Any:
        close_headers = (
            connection_close_headers(request.scope) if exc.status_code in {408, 413} else None
        )
        if request.url.path.startswith("/ui/api/"):
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": {"message": exc.message, "code": exc.code}},
                headers=close_headers,
            )
        return render_error_page(
            request,
            exc.status_code,
            exc.code,
            exc.message,
            headers=close_headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if request.url.path.startswith("/ui"):
            return JSONResponse(
                status_code=422,
                content={
                    "error": {
                        "message": "Некорректный запрос.",
                        "code": "validation_error",
                    }
                },
            )
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "message": "Request validation failed",
                    "type": "invalid_request_error",
                    "code": "validation_error",
                    "param": None,
                    "details": jsonable_encoder(exc.errors()),
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> Any:
        code = {
            404: "not_found",
            405: "method_not_allowed",
        }.get(exc.status_code, "http_error")
        if request.url.path.startswith("/ui"):
            if request.url.path.startswith("/ui/api/"):
                return JSONResponse(
                    status_code=exc.status_code,
                    content={"error": {"message": str(exc.detail), "code": code}},
                    headers=exc.headers,
                )
            return render_error_page(request, exc.status_code, code, str(exc.detail))
        error_type = "invalid_request_error" if 400 <= exc.status_code < 500 else "api_error"
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "message": str(exc.detail),
                    "type": error_type,
                    "code": code,
                    "param": None,
                }
            },
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> Any:
        path = request.url.path
        is_ui = path == "/ui" or path.startswith("/ui/")
        if is_ui:
            # UI errors must not put a request body, prompt or token from the
            # exception text into logs; keep only the exception type.
            logger.error(
                "unhandled ui error (%s)",
                type(exc).__name__,
                extra={
                    "request_id": getattr(request.state, "request_id", None),
                    "event": "ui.unhandled_error",
                    "status": "failed",
                },
            )
        else:
            logger.exception(
                "unhandled error",
                extra={"request_id": getattr(request.state, "request_id", None)},
            )
        if path.startswith("/ui/api/"):
            return JSONResponse(
                status_code=500,
                content={
                    "error": {
                        "message": "Внутренняя ошибка UI.",
                        "code": "internal_error",
                    }
                },
                headers=dict(UI_SECURITY_HEADERS),
            )
        if is_ui:
            return render_error_page(
                request,
                500,
                "internal_error",
                "Внутренняя ошибка UI.",
                headers=dict(UI_SECURITY_HEADERS),
            )
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "message": "An unexpected error occurred",
                    "type": "api_error",
                    "code": "internal_error",
                    "param": None,
                }
            },
        )

    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(responses.router)
    app.include_router(models.router)
    app.include_router(admin.router)
    app.mount(
        "/ui/static",
        LoopbackOnlyStaticFiles(
            str(STATIC_DIR),
            settings_getter=lambda: app.state.settings,
        ),
        name="ui-static",
    )
    app.include_router(ui_router)

    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        components = schema.setdefault("components", {})
        components.setdefault("securitySchemes", {}).update(
            {
                "BearerAuth": {"type": "http", "scheme": "bearer"},
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                },
                "AdminKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-Admin-Key",
                },
            }
        )
        client_security = [{"BearerAuth": []}, {"ApiKeyAuth": []}]
        admin_security = [
            {"BearerAuth": []},
            {"ApiKeyAuth": []},
            {"AdminKeyAuth": []},
        ]
        for path, operations in schema.get("paths", {}).items():
            for operation in operations.values():
                if not isinstance(operation, dict):
                    continue
                if path.startswith("/admin"):
                    operation["security"] = admin_security
                elif path.startswith("/v1") or path == "/models":
                    operation["security"] = client_security
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
    return app


def _validation_error_summary(exc: ValidationError) -> str:
    """Format only pydantic locations and messages.

    ``str(ValidationError)`` includes ``input_value`` (and can echo secrets such
    as credentials in ``FP_PROXY_HEALTH_URL``); startup diagnostics must never
    print configuration values.
    """
    parts: list[str] = []
    for error in validation_errors(exc):
        location = ".".join(str(part) for part in error.get("loc", ())) or "settings"
        message = " ".join(str(error.get("msg", "invalid value")).split()) or "invalid value"
        parts.append(f"{location}: {message}")
    return ("; ".join(parts) or "invalid settings")[:1500]


def _build_settings(*, host: str | None = None, port: int | None = None) -> Settings:
    """Load ``Settings`` and turn configuration errors into a clean exit.

    CLI overrides are passed through ``Settings(**overrides)`` so Pydantic runs
    its ``model_validator`` again. ``model_copy`` would skip it and let
    ``--host 0.0.0.0`` bypass the anonymous/loopback guard.
    """
    overrides: dict[str, Any] = {}
    if host is not None:
        overrides["host"] = host
    if port is not None:
        overrides["port"] = port
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        raise SystemExit(f"Configuration error: {_validation_error_summary(exc)}") from None
    except ConfigurationError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None


def _serve(settings: Settings) -> None:
    # Pass an already-bound factory so the settings that reached uvicorn's bind
    # address are the same ones the app is built with. A string target would be
    # re-imported and would call Settings() again, dropping CLI overrides.
    def _app_factory() -> FastAPI:
        return create_app(settings=settings)

    try:
        uvicorn.run(
            _app_factory,
            factory=True,
            host=settings.bind_host,
            port=settings.port,
            log_config=None,
            access_log=False,
            server_header=False,
            proxy_headers=False,
            limit_concurrency=settings.server_limit_concurrency,
            timeout_graceful_shutdown=int(settings.shutdown_timeout_seconds),
        )
    except ConfigurationError as exc:
        # uvicorn loads the factory without catching its exceptions, so a bad
        # providers file would otherwise print a traceback. ConfigurationError
        # is startup-only here; runtime errors keep their normal handling.
        raise SystemExit(f"Configuration error: {exc}") from None


def _port(value: str) -> int:
    """argparse type: accept only TCP ports 1..65535."""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid port {value!r}: expected an integer") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"invalid port {port}: expected 1..65535")
    return port


def _host(value: str) -> str:
    """argparse type: reject a blank bind host (uvicorn would bind all)."""
    host = value.strip()
    if not host:
        raise argparse.ArgumentTypeError("host must not be empty or whitespace")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in host):
        raise argparse.ArgumentTypeError("host must not contain whitespace or control characters")
    return host


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy",
        description=(
            "Start the FreeProxyAPI OpenAI-compatible gateway with uvicorn. "
            "Configuration comes from the environment and .env; --host/--port "
            "override the bind address for this process only."
        ),
    )
    parser.add_argument(
        "--host",
        type=_host,
        metavar="HOST",
        help="bind host (default: FP_HOST or 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=_port,
        metavar="PORT",
        help="bind port 1..65535 (default: FP_PORT or 8080)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"freeproxy {__version__}",
    )
    return parser


def cli(argv: Sequence[str] | None = None) -> None:
    """Console entry point: parse argv, then start the gateway.

    ``--help``/``--version`` exit inside argparse before any settings, logging
    or uvicorn side effect runs.
    """
    make_output_robust()
    args = build_parser().parse_args(argv)
    settings = _build_settings(host=args.host, port=args.port)
    _serve(settings)


def main() -> None:
    """Legacy entry point kept for callers/tests that invoke it directly."""
    make_output_robust()
    _serve(_build_settings())


if __name__ == "__main__":
    cli()
