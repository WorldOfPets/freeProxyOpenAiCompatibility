"""Unit tests for the DeepSeek proof-of-work solver.

The real SHA3 WASM runtime is replaced with a deterministic fake: these tests
cover challenge validation, the module cache and the answer decoding contract
without downloading or executing upstream WebAssembly.
"""

from __future__ import annotations

import base64
import json
import struct

import httpx
import pytest

from freeproxy.native import pow as pow_module
from freeproxy.native.pow import PowError, PowSolver

WASM_URL = "https://pow.test/sha3.wasm"
WASM_MAGIC = b"\x00asm\x01\x00\x00\x00"


def test_build_header_keeps_missing_fields_as_null() -> None:
    header = PowSolver.build_header({}, 0, "/api/v0/chat/completion")

    assert json.loads(base64.b64decode(header)) == {
        "algorithm": None,
        "challenge": None,
        "salt": None,
        "answer": 0,
        "signature": None,
        "target_path": "/api/v0/chat/completion",
    }


@pytest.mark.asyncio
async def test_module_for_uses_cached_module(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = object()
    module = object()
    monkeypatch.setattr(pow_module, "_MODULE_CACHE", {WASM_URL: (engine, module)})

    async with httpx.AsyncClient() as client:
        solver = PowSolver(client, WASM_URL)
        assert await solver._module_for() is module

    assert solver._engine is engine
    assert solver._module is module


@pytest.mark.asyncio
async def test_module_for_downloads_and_caches_a_wasm_module(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == WASM_URL
        return httpx.Response(200, content=WASM_MAGIC)

    engine = object()
    module = object()
    monkeypatch.setattr(pow_module, "_MODULE_CACHE", {})
    monkeypatch.setattr(pow_module.wasmtime, "Engine", lambda: engine)
    monkeypatch.setattr(pow_module.wasmtime, "Module", lambda engine_arg, data: module)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        solver = PowSolver(client, WASM_URL)
        assert await solver._module_for() is module

    assert pow_module._MODULE_CACHE[WASM_URL] == (engine, module)
    assert solver._engine is engine


@pytest.mark.asyncio
async def test_module_for_rejects_a_non_wasm_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>not wasm</html>")

    monkeypatch.setattr(pow_module, "_MODULE_CACHE", {})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        solver = PowSolver(client, WASM_URL)
        with pytest.raises(PowError, match="WebAssembly"):
            await solver._module_for()


@pytest.mark.asyncio
async def test_module_for_propagates_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    monkeypatch.setattr(pow_module, "_MODULE_CACHE", {})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        solver = PowSolver(client, WASM_URL)
        with pytest.raises(httpx.HTTPStatusError):
            await solver._module_for()


@pytest.mark.asyncio
async def test_solve_requires_an_initialized_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_module_for(self: PowSolver) -> object:
        return object()

    monkeypatch.setattr(PowSolver, "_module_for", fake_module_for)

    async with httpx.AsyncClient() as client:
        solver = PowSolver(client, WASM_URL)
        with pytest.raises(PowError, match="engine"):
            await solver.solve({"challenge": "abc"})


@pytest.mark.asyncio
async def test_solve_passes_challenge_engine_and_module_to_solve_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # asyncio.to_thread is faked: this test proves argument wiring, not threading.
    calls: list[tuple[dict[str, str], object, object]] = []

    async def fake_module_for(self: PowSolver) -> object:
        self._engine = "engine"
        return "module"

    async def fake_to_thread(func: object, *args: object) -> object:
        return func(*args)

    def fake_solve_sync(challenge: dict[str, str], engine: object, module: object) -> int:
        calls.append((challenge, engine, module))
        return 7

    monkeypatch.setattr(PowSolver, "_module_for", fake_module_for)
    monkeypatch.setattr(pow_module.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(PowSolver, "_solve_sync", staticmethod(fake_solve_sync))

    async with httpx.AsyncClient() as client:
        solver = PowSolver(client, WASM_URL)
        assert await solver.solve({"challenge": "abc"}) == 7

    assert calls == [({"challenge": "abc"}, "engine", "module")]


class _FakeMemory:
    def __init__(self) -> None:
        self.data = bytearray(4096)
        self.writes: list[tuple[int, bytes]] = []
        self.solve_calls: list[tuple[int, int, int, int, int, float]] = []

    def write(self, store: object, payload: bytes, ptr: int) -> None:
        self.data[ptr : ptr + len(payload)] = payload
        self.writes.append((ptr, bytes(payload)))

    def read(self, store: object, start: int, end: int) -> bytes:
        return bytes(self.data[start:end])


def _install_fake_wasmtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int = 1,
    answer: float = 42.0,
    solve_error: Exception | None = None,
) -> tuple[_FakeMemory, list[int]]:
    memory = _FakeMemory()
    stack = {"value": 64, "adjusts": []}
    next_ptr = {"value": 128}

    def alloc(store: object, size: int, align: int) -> int:
        ptr = next_ptr["value"]
        next_ptr["value"] += max(size, 1)
        return ptr

    def stack_adjust(store: object, delta: int) -> int:
        stack["value"] += delta
        stack["adjusts"].append(delta)
        return stack["value"]

    def wasm_solve(
        store: object,
        stack_ptr: int,
        challenge_ptr: int,
        challenge_len: int,
        prefix_ptr: int,
        prefix_len: int,
        difficulty: float,
    ) -> None:
        memory.solve_calls.append(
            (stack_ptr, challenge_ptr, challenge_len, prefix_ptr, prefix_len, difficulty)
        )
        if solve_error is not None:
            raise solve_error
        struct.pack_into("<i", memory.data, stack_ptr, code)
        struct.pack_into("<d", memory.data, stack_ptr + 8, answer)

    exports = {
        "memory": memory,
        "__wbindgen_export_0": alloc,
        "__wbindgen_add_to_stack_pointer": stack_adjust,
        "wasm_solve": wasm_solve,
    }

    class _FakeInstance:
        def __init__(self, store: object, module: object, imports: list[object]) -> None:
            pass

        def exports(self, store: object) -> dict[str, object]:
            return exports

    monkeypatch.setattr(pow_module.wasmtime, "Store", lambda engine: object())
    monkeypatch.setattr(pow_module.wasmtime, "Instance", _FakeInstance)
    return memory, stack["adjusts"]


def test_solve_sync_writes_challenge_and_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    memory, adjusts = _install_fake_wasmtime(monkeypatch, code=1, answer=42.75)
    challenge = {"challenge": "abc", "salt": "salt", "expire_at": "99", "difficulty": 100}

    assert PowSolver._solve_sync(challenge, object(), object()) == 42
    assert memory.writes[0][1] == b"abc"
    assert memory.writes[1][1] == b"salt_99_"
    assert memory.solve_calls == [(48, 128, 3, 131, 8, 100.0)]
    assert adjusts == [-16, 16]


@pytest.mark.parametrize(
    ("code", "answer"),
    [(0, 42.0), (1, float("inf")), (1, float("nan")), (1, -1.0)],
)
def test_solve_sync_rejects_an_invalid_answer(
    monkeypatch: pytest.MonkeyPatch, code: int, answer: float
) -> None:
    _install_fake_wasmtime(monkeypatch, code=code, answer=answer)
    challenge = {"challenge": "abc", "salt": "salt", "difficulty": 100}

    with pytest.raises(PowError, match="no answer"):
        PowSolver._solve_sync(challenge, object(), object())


@pytest.mark.parametrize(
    "challenge",
    [
        {},
        {"challenge": "abc"},
        {"challenge": "abc", "salt": "salt"},
        {"challenge": "abc", "salt": "salt", "difficulty": None},
        {"challenge": "", "salt": "salt", "difficulty": 1},
        {"challenge": "abc", "salt": "", "difficulty": 1},
    ],
)
def test_solve_sync_requires_challenge_salt_and_difficulty(
    challenge: dict[str, object],
) -> None:
    with pytest.raises(PowError, match="missing"):
        PowSolver._solve_sync(challenge, object(), object())


def test_solve_sync_restores_the_stack_pointer_on_solver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _memory, adjusts = _install_fake_wasmtime(monkeypatch, solve_error=RuntimeError("boom"))
    challenge = {"challenge": "abc", "salt": "salt", "difficulty": 100}

    with pytest.raises(RuntimeError, match="boom"):
        PowSolver._solve_sync(challenge, object(), object())

    assert adjusts == [-16, 16]
