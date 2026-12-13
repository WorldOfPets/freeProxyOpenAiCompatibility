#!/usr/bin/env python
"""Capture docs screenshots of the local ``/ui`` console.

The script starts a real FreeProxyAPI app on a free loopback port with a
``httpx.MockTransport`` upstream. It never reads ``.env``, auth files or the
internet: providers, tokens and logs are local fakes created in a temporary
directory.

Usage:

    uv run python scripts/ui_screenshots.py

Playwright's Chromium is required once:

    uv run playwright install chromium
"""

from __future__ import annotations

import argparse
import asyncio
import binascii
import json
import logging
import re
import shutil
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from freeproxy.auth.paths import AuthPaths
from freeproxy.auth.store import TokenStore
from freeproxy.config import ProviderConfig, ProxyConfig, Settings
from freeproxy.egress import EgressProxyMode, ProxyEndpoint, ProxyPool, parse_proxy_urls
from freeproxy.main import create_app
from freeproxy.ui import payloads as ui_payloads

ADMIN_KEY = "screenshot-admin-key"
CLIENT_KEY = "screenshot-client-key"
AUTH_STORE_LABEL = "tokens.json"

ANSWER = (
    "Circuit breaker — это защитный механизм: после серии ошибок он временно "
    "перестаёт отправлять запросы к провайдеру и даёт ему восстановиться. "
    "В FreeProxyAPI breaker открывается автоматически, а сбросить его можно "
    "на странице «Провайдеры»."
)
REASONING = (
    "Нужно дать короткое объяснение и упомянуть, что сброс доступен в локальной "
    "консоли. Не углубляться в реализацию полуоткрытого состояния."
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _provider(
    provider_id: str,
    *,
    name: str,
    models: list[str],
    default_model: str,
    max_rpm: int,
    concurrency: int,
    daily: int = 0,
    enabled: bool = True,
    secure: bool = False,
    egress_proxy: bool = False,
    egress_allow_hosts: list[str] | None = None,
    egress_region: str | None = None,
) -> ProviderConfig:
    scheme = "https" if secure else "http"
    return ProviderConfig(
        id=provider_id,
        name=name,
        base_url=f"{scheme}://{provider_id}.test/v1",
        api_key="screenshot-upstream-key",
        prefix=provider_id,
        enabled=enabled,
        models=models,
        default_model=default_model,
        health_url=f"{scheme}://{provider_id}.test/health",
        max_rpm=max_rpm,
        max_requests_per_day=daily,
        max_concurrency=concurrency,
        timeout_seconds=20,
        egress_proxy=egress_proxy,
        egress_allow_hosts=egress_allow_hosts,
        egress_region=egress_region,
    )


async def _egress_health_probe(endpoint: ProxyEndpoint) -> float:
    """Keep the screenshot app offline with plausible per-endpoint latencies."""
    return (42.0, 27.0, 18.0)[endpoint.index]


def _egress_transport(
    _endpoint: ProxyEndpoint, _verify: bool | ssl.SSLContext
) -> httpx.AsyncBaseTransport:
    """Serve pool traffic through the same in-process upstream stub."""
    return httpx.MockTransport(_upstream)


def _egress_pool() -> ProxyPool:
    return ProxyPool(
        parse_proxy_urls("http://8.8.8.8:8080,https://1.1.1.1:8443,socks5://9.9.9.9:1080"),
        mode=EgressProxyMode.EGRESS,
        regions={
            "http://8.8.8.8:8080": "eu",
            "https://1.1.1.1:8443": "us",
        },
        health_interval_seconds=3600,
        health_timeout_seconds=1,
        transport_factory=_egress_transport,
        health_probe=_egress_health_probe,
    )


def _config() -> ProxyConfig:
    providers = [
        _provider(
            "glm",
            name="GLM",
            models=["glm-4.7", "glm-5.3-flash"],
            default_model="glm-4.7",
            max_rpm=120,
            concurrency=4,
            secure=True,
            egress_proxy=True,
            egress_allow_hosts=["glm.test", "*.glm.test"],
            egress_region="eu",
        ),
        _provider(
            "qwen",
            name="Qwen",
            models=["qwen3.7-max", "qwen3-coder-plus"],
            default_model="qwen3.7-max",
            max_rpm=60,
            concurrency=2,
            secure=True,
            egress_proxy=True,
            egress_region="us",
        ),
        _provider(
            "deepseek",
            name="DeepSeek",
            models=["deepseek-chat", "deepseek-reasoner"],
            default_model="deepseek-chat",
            max_rpm=30,
            concurrency=2,
            daily=2_000,
            secure=True,
            egress_proxy=True,
        ),
        _provider(
            "arena",
            name="Arena",
            models=["arena-chat"],
            default_model="arena-chat",
            max_rpm=20,
            concurrency=1,
            enabled=False,
        ),
        ProviderConfig(
            id="yandex",
            name="YandexGPT",
            base_url="http://yandex.test/v1",
            api_key="",
            auth_mode="api-key",
            auth_required=True,
            folder_id="",
            model_template="gpt://{folder}/{model}",
            rewrite_response_model=True,
            discover_models=False,
            prefix="yandex",
            enabled=False,
            models=["yandexgpt-5.1"],
            default_model="yandexgpt-5.1",
            health_url="http://yandex.test/health",
            max_rpm=10,
            max_requests_per_day=400,
            max_concurrency=2,
            timeout_seconds=20,
        ),
    ]
    return ProxyConfig(
        providers=providers,
        aliases={
            "auto": ["glm/glm-4.7", "qwen/qwen3.7-max", "deepseek/deepseek-chat"],
            "coding": ["qwen/qwen3-coder-plus", "glm/glm-4.7"],
        },
    )


def _settings(port: int = 8080) -> Settings:
    return Settings(
        _env_file=None,
        host="127.0.0.1",
        port=port,
        app_name="FreeProxyAPI",
        version="0.1.0",
        environment="local",
        admin_api_key=ADMIN_KEY,
        api_keys=CLIENT_KEY,
        allow_anonymous=False,
        proxy_mode="off",
        proxy_urls="",
        default_alias="auto",
        strict_models=False,
        cors_origins="",
        rate_limit_profile="balanced",
        client_rpm=1_000,
        client_daily_requests=10_000,
        anonymous_daily_requests=10_000,
        client_max_concurrency=2,
        global_rpm=10_000,
        global_max_concurrency=10,
        max_output_tokens=8_192,
        default_max_tokens=4_096,
        max_body_bytes=1_000_000,
        model_discovery_ttl_seconds=3_600,
        model_discovery_timeout_seconds=1,
        verification_mode="hybrid",
        verification_hold_seconds=90,
        verification_ttl_seconds=600,
        verification_max_attempts=3,
        verification_retry_after_seconds=5,
        log_level="WARNING",
        log_format="text",
        giga_auth_key="screenshot-giga-auth-key",
        giga_client_id="screenshot-giga-client-id",
        giga_client_secret="screenshot-giga-client-secret",
        giga_verify_ssl=True,
        giga_ca_bundle=None,
    )


def _sse_body() -> bytes:
    chunks = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "reasoning_content": REASONING},
                    "finish_reason": None,
                }
            ]
        },
        *[
            {"choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}]}
            for part in (ANSWER[:130], ANSWER[130:310], ANSWER[310:])
        ],
        {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 57, "total_tokens": 99},
        },
    ]
    lines = [f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks]
    lines.append("data: [DONE]\n\n")
    return "".join(lines).encode("utf-8")


async def _upstream(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if request.method == "GET" and request.url.path.endswith("/health"):
        await asyncio.sleep(0.12 if host != "deepseek.test" else 0.24)
        if host == "deepseek.test":
            return httpx.Response(503, json={"ok": False})
        return httpx.Response(200, json={"ok": True})
    if request.method == "GET" and request.url.path.endswith("/models"):
        return httpx.Response(200, json={"object": "list", "data": []})
    if request.method == "POST" and request.url.path.endswith("/chat/completions"):
        return httpx.Response(
            200,
            content=_sse_body(),
            headers={"content-type": "text/event-stream; charset=utf-8"},
        )
    return httpx.Response(404, json={"error": {"message": "not found"}})


def _auth_paths(root: Path) -> AuthPaths:
    paths = AuthPaths(
        store=root / "tokens.json",
        browser_dir=root / "browser",
    )
    store = TokenStore(paths.store)
    store.upsert("glm", {"token": "screenshot-glm-token-000000"})
    store.upsert("qwen", {"token": "screenshot-qwen-token-000000"})
    for provider in ("glm", "qwen"):
        (paths.browser_dir / provider).mkdir(parents=True, exist_ok=True)
    return paths


def _pin_auth_store_label(store: Path) -> None:
    """Keep the /ui/auth store label stable without a fixed on-disk path.

    The real store lives in a per-run temporary directory, so its absolute
    path changes between runs. Only the rendered label is pinned; every
    filesystem read and write still uses *store*.
    """
    original = ui_payloads.safe_path

    def display(value: str | Path) -> str:
        try:
            if Path(value) == store:
                return AUTH_STORE_LABEL
        except (TypeError, ValueError):
            pass
        return original(value)

    ui_payloads.safe_path = display


def _add_log(
    buffer: Any,
    message: str,
    *,
    level: int = logging.INFO,
    **extra: Any,
) -> None:
    record = logging.LogRecord("freeproxy.gateway", level, __file__, 1, message, (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    buffer.add(record)


def _seed_logs(buffer: Any) -> None:
    _add_log(buffer, "proxy started", event="startup")
    _add_log(
        buffer,
        "request completed",
        provider="glm",
        status_code=200,
        route="/v1/chat/completions",
        duration_ms=812,
    )
    _add_log(
        buffer,
        "request completed",
        provider="glm",
        status_code=200,
        route="/v1/chat/completions",
        duration_ms=944,
    )
    _add_log(
        buffer,
        "health check failed for deepseek",
        level=logging.WARNING,
        provider="deepseek",
        status_code=503,
    )
    _add_log(
        buffer,
        "provider breaker opened after 3 consecutive failures",
        level=logging.WARNING,
        provider="deepseek",
        status_code=503,
        event="breaker_open",
    )
    _add_log(
        buffer,
        "client rate limit exceeded",
        level=logging.WARNING,
        provider="qwen",
        status_code=429,
        route="/v1/chat/completions",
    )
    _add_log(
        buffer,
        "verification awaiting human",
        level=logging.WARNING,
        provider="qwen",
        verification_id="vf-demo",
        reason="captcha",
        action="open_browser",
    )
    _add_log(
        buffer,
        "upstream stream ended unexpectedly",
        level=logging.ERROR,
        provider="deepseek",
        status_code=502,
        route="/v1/chat/completions",
    )
    _add_log(
        buffer,
        "configuration loaded",
        event="config",
    )


def _start_server(app: Any, port: int) -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="ui-screenshot-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start in time")
        if not thread.is_alive():
            raise RuntimeError("uvicorn thread exited before startup")
        time.sleep(0.05)
    return server, thread


def _prime_app(app: Any, base_url: str) -> None:
    app.state.started_at = time.time() - 9_374
    with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
        client.get("/readyz")
        for prompt in ("Привет", "Что такое circuit breaker?"):
            response = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {CLIENT_KEY}"},
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": True,
                },
            )
            response.raise_for_status()

    pool = getattr(app.state, "egress_pool", None)
    if pool is not None:
        # Show one healthy HTTP endpoint, one cooling-down HTTPS endpoint and
        # one healthy SOCKS5 endpoint in the read-only egress card.
        pool.mark_success(0, 42.5)
        pool.mark_success(1, 27.0)
        pool.mark_failure(1, "connect timeout")
        pool.mark_failure(1, "connect timeout")
        pool.mark_success(2, 18.4)

    runtime = app.state.runtimes["deepseek"]
    for _ in range(3):
        runtime.record_failure(status_code=503)

    metrics = app.state.metrics
    metrics.gateway_requests = 1_486
    metrics.gateway_errors = 7
    metrics.client_rate_limited = 3
    metrics.prompt_tokens = 428_500
    metrics.completion_tokens = 96_734
    metrics.verification_required_errors = 1

    buffer = getattr(app.state, "log_buffer", None)
    if buffer is not None:
        _seed_logs(buffer)


def _check_auth_store_label(base_url: str) -> None:
    """Fail fast if /ui/auth stops rendering the pinned auth store label."""
    with httpx.Client(
        base_url=base_url, timeout=30, trust_env=False, follow_redirects=True
    ) as client:
        login_page = client.get("/ui/login")
        login_page.raise_for_status()
        match = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text)
        if match is None:
            raise SystemExit("/ui/login did not expose a CSRF token")
        login = client.post(
            "/ui/login",
            data={"admin_key": ADMIN_KEY, "csrf_token": match.group(1)},
        )
        login.raise_for_status()
        auth_page = client.get("/ui/auth")
        auth_page.raise_for_status()

    label = f'<code class="auth-store__path">{AUTH_STORE_LABEL}</code>'
    if label not in auth_page.text:
        raise SystemExit(
            f"/ui/auth did not render the pinned auth store label {AUTH_STORE_LABEL!r}"
        )


def _optimize_png(path: Path) -> None:
    """Recompress PNG IDAT with zlib level 9 without extra dependencies."""
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return
    offset = 8
    output = bytearray(b"\x89PNG\r\n\x1a\n")
    idat = bytearray()
    while offset < len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        offset += 12 + length
        if kind == b"IDAT":
            idat.extend(payload)
        elif kind == b"IEND":
            break
        else:
            output.extend(struct.pack(">I", length))
            output.extend(kind)
            output.extend(payload)
            output.extend(struct.pack(">I", binascii.crc32(kind + payload) & 0xFFFFFFFF))
    if idat:
        compressed = zlib.compress(zlib.decompress(bytes(idat)), 9)
        output.extend(struct.pack(">I", len(compressed)))
        output.extend(b"IDAT")
        output.extend(compressed)
        output.extend(struct.pack(">I", binascii.crc32(b"IDAT" + compressed) & 0xFFFFFFFF))
    output.extend(b"\x00\x00\x00\x00IEND")
    output.extend(struct.pack(">I", binascii.crc32(b"IEND") & 0xFFFFFFFF))
    path.write_bytes(bytes(output))


def _login(page: Any, base_url: str) -> None:
    page.goto(f"{base_url}/ui/login", wait_until="load")
    page.fill("#admin-key", ADMIN_KEY)
    page.click("button[type=submit]")
    page.wait_for_url(f"{base_url}/ui")
    page.wait_for_selector(".status-strip")


def _open(page: Any, base_url: str, path: str, selector: str) -> None:
    page.goto(f"{base_url}{path}", wait_until="load")
    page.wait_for_selector(selector)


def _capture(page: Any, output: Path, slug: str, device: str) -> Path:
    path = output / f"{slug}-{device}.png"
    page.screenshot(path=str(path), full_page=False, animations="disabled")
    return path


def _capture_playground(page: Any, output: Path, device: str, base_url: str) -> None:
    page.goto(f"{base_url}/ui/playground", wait_until="load")
    page.fill("#playground-prompt", "Объясни коротко, что такое circuit breaker.")
    page.select_option("#playground-model", "auto")
    page.click("#playground-form button[type=submit]")
    page.wait_for_function(
        "() => document.querySelector('[data-test-chat-status-badge]')?.textContent?.startsWith('готово')"
    )
    page.wait_for_function(
        "() => (document.querySelector('[data-test-chat-output]')?.textContent || '').length > 80"
    )
    page.evaluate(
        "() => document.querySelector('.output-card')?.scrollIntoView({block: 'start', behavior: 'instant'})"
    )
    page.evaluate("window.scrollBy({top: -72, behavior: 'instant'})")
    page.wait_for_timeout(120)
    _capture(page, output, "playground", device)


def _run_browser(base_url: str, output: Path) -> int:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright не установлен: выполните `uv sync`.")
        return 1

    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except PlaywrightError as exc:
            print("Chromium для Playwright не установлен.")
            print("Выполните: uv run playwright install chromium")
            print(str(exc).splitlines()[0])
            return 1

        try:
            desktop = browser.new_context(
                viewport={"width": 1440, "height": 900},
                color_scheme="light",
                reduced_motion="reduce",
            )
            page = desktop.new_page()
            page.goto(f"{base_url}/ui/login", wait_until="load")
            _capture(page, output, "login", "desktop")
            _login(page, base_url)

            _open(page, base_url, "/ui", ".status-strip")
            _capture(page, output, "dashboard", "desktop")
            _open(page, base_url, "/ui/providers", ".provider-table")
            _capture(page, output, "providers", "desktop")
            _open(page, base_url, "/ui/models", ".alias-list")
            _capture(page, output, "models", "desktop")
            _open(page, base_url, "/ui/auth", ".auth-table")
            _capture(page, output, "auth", "desktop")
            _open(page, base_url, "/ui/logs", ".logs-wrap")
            _capture(page, output, "logs", "desktop")
            _capture_playground(page, output, "desktop", base_url)
            _open(page, base_url, "/ui/opencode", ".code-block")
            page.wait_for_timeout(150)
            _capture(page, output, "opencode", "desktop")
            desktop.close()

            mobile = browser.new_context(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
                color_scheme="light",
                reduced_motion="reduce",
            )
            page = mobile.new_page()
            page.goto(f"{base_url}/ui/login", wait_until="load")
            _capture(page, output, "login", "mobile")
            _login(page, base_url)

            _open(page, base_url, "/ui", ".status-strip")
            _capture(page, output, "dashboard", "mobile")
            _open(page, base_url, "/ui/providers", ".provider-table")
            # The enabled egress card is taller than the standard 390x844
            # viewport; capture the whole read-only card for the docs.
            page.set_viewport_size({"width": 390, "height": 1400})
            page.wait_for_timeout(100)
            _capture(page, output, "providers", "mobile")
            page.set_viewport_size({"width": 390, "height": 844})
            _open(page, base_url, "/ui/models", ".alias-list")
            _capture(page, output, "models", "mobile")
            _open(page, base_url, "/ui/auth", ".auth-table")
            _capture(page, output, "auth", "mobile")
            _open(page, base_url, "/ui/logs", ".logs-wrap")
            _capture(page, output, "logs", "mobile")
            _capture_playground(page, output, "mobile", base_url)
            _open(page, base_url, "/ui/opencode", ".code-block")
            page.wait_for_timeout(150)
            _capture(page, output, "opencode", "mobile")
            mobile.close()

            dark = browser.new_context(
                viewport={"width": 1440, "height": 900},
                color_scheme="dark",
                reduced_motion="reduce",
            )
            page = dark.new_page()
            _login(page, base_url)
            page.wait_for_selector("[data-theme-toggle]", state="visible")
            page.click("[data-theme-toggle]")
            page.wait_for_function("() => document.documentElement.dataset.theme === 'dark'")
            _capture(page, output, "dashboard", "dark")
            dark.close()
        finally:
            browser.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/images/ui"),
        help="directory for PNG screenshots (default: docs/images/ui)",
    )
    args = parser.parse_args()

    output: Path = args.output
    output.mkdir(parents=True, exist_ok=True)

    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    # Bind a free port but advertise the normal local URL in generated configs,
    # so repeated screenshot runs produce stable images.
    egress_pool = _egress_pool()
    app = create_app(
        _settings(),
        _config(),
        http_transport=httpx.MockTransport(_upstream),
        start_discovery=False,
        egress_pool=egress_pool,
        # Keep the Yandex source snapshot isolated from the repository .env.
        yandex_env={},
    )

    # Each run gets its own auth root, so parallel runs cannot collide.
    auth_root = Path(tempfile.mkdtemp(prefix="freeproxy-ui-screenshots-")).resolve()
    try:
        paths = _auth_paths(auth_root)
        _pin_auth_store_label(paths.store)

        server, thread = _start_server(app, port)
        try:
            # ``create_app`` wires the default loader during lifespan; replace it
            # only after startup so screenshots never touch the real auth store.
            app.state.auth_paths_loader = lambda: paths
            _prime_app(app, base_url)
            _check_auth_store_label(base_url)
            print(f"UI: {base_url}/ui")
            code = _run_browser(base_url, output)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    finally:
        shutil.rmtree(auth_root, ignore_errors=True)
        if auth_root.exists():
            print(
                f"warning: could not remove temporary auth root: {auth_root}",
                file=sys.stderr,
            )

    if code:
        return code

    for path in sorted(output.glob("*.png")):
        _optimize_png(path)
        print(f"saved {path} ({path.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
