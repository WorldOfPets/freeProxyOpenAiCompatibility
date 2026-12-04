"""Internal HTTP clients must never pick up ambient ``HTTP(S)_PROXY`` settings.

The invariant is enforced with an AST scan so newly added clients cannot
silently start honouring the operator's shell proxy environment.
"""

from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _iter_sources() -> list[Path]:
    sources = sorted((ROOT / "src" / "freeproxy").rglob("*.py"))
    sources.extend(sorted((ROOT / "scripts").glob("*.py")))
    return sources


HTTPX_VERBS = {"get", "post", "put", "patch", "delete", "head", "options", "request", "stream"}


def _is_httpx_client_call(node: ast.Call) -> bool:
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in {"Client", "AsyncClient"}:
        return False
    value = func.value
    return isinstance(value, ast.Name) and value.id == "httpx"


def _is_httpx_verb_call(node: ast.Call) -> bool:
    """Catch ``httpx.post(...)`` and friends.

    The short-form helpers always build a client with the default
    ``trust_env=True`` and cannot be told otherwise, so they are forbidden for
    internal traffic even though they never appear as ``httpx.Client(...)``.
    """
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr not in HTTPX_VERBS:
        return False
    value = func.value
    return isinstance(value, ast.Name) and value.id == "httpx"


def _keyword_is_false(node: ast.Call, name: str) -> bool:
    for keyword in node.keywords:
        if keyword.arg != name:
            continue
        value = keyword.value
        return isinstance(value, ast.Constant) and value.value is False
    return False


def _violations() -> list[str]:
    problems: list[str] = []
    for source in _iter_sources():
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        rel = source.relative_to(ROOT)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_httpx_verb_call(node):
                problems.append(
                    f"{rel}:{node.lineno}: httpx.{node.func.attr}() uses trust_env=True; "
                    "build httpx.Client(trust_env=False) instead"
                )
                continue
            if _is_httpx_client_call(node) and not _keyword_is_false(node, "trust_env"):
                problems.append(f"{rel}:{node.lineno}: missing trust_env=False")
    return problems


def test_every_internal_httpx_client_disables_trust_env() -> None:
    problems = _violations()
    assert not problems, "httpx clients must pass trust_env=False:\n" + "\n".join(problems)


def _string_constants_in_function(tree: ast.Module, name: str) -> set[str]:
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            for child in ast.walk(node):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    values.add(child.value)
    return values


@pytest.mark.parametrize(
    ("relative", "function"),
    [
        ("src/freeproxy/auth/capture.py", "_launch_chrome"),
        ("src/freeproxy/auth/capture.py", "capture"),
        ("src/freeproxy/native/qwen.py", "_ensure_started"),
        ("src/freeproxy/native/arena.py", "_ensure_started"),
    ],
)
def test_browser_launches_disable_env_proxy(relative: str, function: str) -> None:
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    assert "--no-proxy-server" in _string_constants_in_function(tree, function)


@pytest.mark.parametrize(
    "relative",
    [
        "src/freeproxy/native/deepseek.py",
        "src/freeproxy/native/glm.py",
        "src/freeproxy/native/glm_captcha/solver.py",
        "src/freeproxy/native/glm_captcha/device_token_gen.py",
        "src/freeproxy/native/glm_captcha/captcha_param_gen.py",
        "src/freeproxy/auth/capture.py",
        "scripts/check_upstreams.py",
        "scripts/smoke.py",
    ],
)
def test_known_clients_are_covered(relative: str) -> None:
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    clients = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_httpx_client_call(node)
    ]
    assert clients, f"{relative} no longer builds an httpx client"
    for node in clients:
        assert _keyword_is_false(node, "trust_env"), f"{relative}:{node.lineno}"


def test_short_form_helpers_are_detected() -> None:
    tree = ast.parse("httpx.post('https://example.test')")
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert calls and all(_is_httpx_verb_call(call) for call in calls)

    tree = ast.parse("httpx.Client(trust_env=False)")
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert calls and not any(_is_httpx_verb_call(call) for call in calls)


def test_fetch_device_config_builds_a_client_without_env_proxy(monkeypatch) -> None:
    from freeproxy.native.glm_captcha import device_token_gen

    captured: dict[str, object] = {}
    closed: list[bool] = []

    def fake_client(*, timeout: int, trust_env: bool):
        captured["timeout"] = timeout
        captured["trust_env"] = trust_env

        class _Client:
            def post(self, url, *, headers=None, content=None):
                request = httpx.Request("POST", url, headers=headers, content=content)
                return httpx.Response(
                    200, request=request, json={"Success": True, "CertifyId": "cid"}
                )

            def close(self) -> None:
                closed.append(True)

        return _Client()

    monkeypatch.setattr(device_token_gen.httpx, "Client", fake_client)

    result = device_token_gen.fetch_device_config("access", "secret")

    assert result["CertifyId"] == "cid"
    assert captured["trust_env"] is False
    assert closed == [True]


def test_fetch_device_config_leaves_caller_owned_client_open() -> None:
    from freeproxy.native.glm_captcha import device_token_gen

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, json={"Success": True, "CertifyId": "cid"})

    client = httpx.Client(transport=httpx.MockTransport(handler), trust_env=False)
    try:
        result = device_token_gen.fetch_device_config("access", "secret", client=client)
        closed_by_helper = client.is_closed
    finally:
        client.close()

    assert result["CertifyId"] == "cid"
    assert closed_by_helper is False
