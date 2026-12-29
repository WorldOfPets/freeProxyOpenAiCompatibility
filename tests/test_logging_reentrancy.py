"""Regression tests for issue #260: reentrant ``LogBuffer.add`` deadlock.

``LogBuffer.add`` formats and redacts a record.  That calls ``str()`` on
message objects/arguments and allocates, so CPython may run arbitrary Python
code in the logging thread: a garbage-collection finalizer (for example a
pending asyncio Task's ``__del__``) can log through ``LogBufferHandler`` again
before the outer entry is appended.  With a non-reentrant lock held across
formatting the second ``add`` deadlocked forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import threading
import weakref
from collections import deque
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from freeproxy.logging import JsonFormatter, LogBuffer, LogBufferHandler

_THREAD_TIMEOUT = 5.0


def _run_in_thread(target: Callable[[], None], *, timeout: float = _THREAD_TIMEOUT) -> None:
    """Run ``target`` in a daemon thread and fail (not hang) on deadlock."""
    errors: list[BaseException] = []

    def runner() -> None:
        try:
            target()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    thread = threading.Thread(target=runner, name="logbuffer-reentrancy-test", daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    if thread.is_alive():
        pytest.fail("LogBuffer.add deadlocked re-entrant logging in the same thread")
    if errors:
        raise errors[0]


def _record(message: Any, *, level: int = logging.WARNING, **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("freeproxy.test", level, __file__, 1, message, (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


@contextlib.contextmanager
def _isolated_logger(
    name: str, handler: logging.Handler, *, level: int = logging.DEBUG
) -> Iterator[logging.Logger]:
    logger = logging.getLogger(name)
    previous_handlers = list(logger.handlers)
    previous_level = logger.level
    previous_propagate = logger.propagate
    previous_disabled = logger.disabled
    logger.handlers = [handler]
    logger.setLevel(level)
    logger.propagate = False
    logger.disabled = False
    try:
        yield logger
    finally:
        # If a regression leaves a worker deadlocked inside Handler.handle
        # while holding handler.lock, logging.shutdown() would block forever
        # at interpreter exit.  The test is already failing at that point;
        # make the handler's lock acquire/release no-ops so the process exits.
        def _noop_acquire() -> bool:
            return True

        def _noop_release() -> None:
            return None

        handler.acquire = _noop_acquire  # type: ignore[method-assign]
        handler.release = _noop_release  # type: ignore[method-assign]
        logger.handlers = previous_handlers
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
        logger.disabled = previous_disabled


@contextlib.contextmanager
def _isolated_root(
    *handlers: logging.Handler, level: int = logging.DEBUG
) -> Iterator[logging.Logger]:
    root = logging.getLogger()
    previous_handlers = list(root.handlers)
    previous_level = root.level
    root.handlers = list(handlers)
    root.setLevel(level)
    try:
        yield root
    finally:
        for handler in handlers:
            # A regression leaves a worker deadlocked while holding one of
            # these handler locks; make logging.shutdown() able to finish.
            def _noop_acquire() -> bool:
                return True

            def _noop_release() -> None:
                return None

            handler.acquire = _noop_acquire  # type: ignore[method-assign]
            handler.release = _noop_release  # type: ignore[method-assign]
        root.handlers = previous_handlers
        root.setLevel(previous_level)


class _ProbeLock:
    """Hold the real lock while the page thread signals the logging thread."""

    def __init__(
        self,
        real: Any,
        *,
        block_thread_name: str,
        held: threading.Event,
        proceed: threading.Event,
    ) -> None:
        self._real = real
        self._block_thread_name = block_thread_name
        self._held = held
        self._proceed = proceed
        self._armed = True

    def __enter__(self) -> _ProbeLock:
        self._real.acquire()
        if self._armed and threading.current_thread().name == self._block_thread_name:
            self._armed = False
            self._held.set()
            if not self._proceed.wait(timeout=_THREAD_TIMEOUT):
                self._real.release()
                raise TimeoutError("logging thread never reached the nested log")
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self._real.release()


def test_log_buffer_add_is_reentrant_from_same_thread() -> None:
    buffer = LogBuffer(maxlen=10)
    inner = _record("inner")

    class _Message:
        def __str__(self) -> str:
            buffer.add(inner)
            return "outer"

    def work() -> None:
        entry = buffer.add(_record(_Message()))
        assert entry["message"] == "outer"
        assert entry["seq"] == 2

    _run_in_thread(work)

    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == ["inner", "outer"]
    assert [entry["seq"] for entry in entries] == [1, 2]


def test_log_buffer_formatting_runs_outside_lock() -> None:
    buffer = LogBuffer(maxlen=10)
    started = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    class _BlockingMessage:
        def __str__(self) -> str:
            started.set()
            assert release.wait(timeout=_THREAD_TIMEOUT)
            return "outer blocked in __str__"

    def outer_worker() -> None:
        try:
            buffer.add(_record(_BlockingMessage()))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    outer = threading.Thread(target=outer_worker, name="logbuffer-blocked-format", daemon=True)
    outer.start()
    try:
        assert started.wait(timeout=_THREAD_TIMEOUT)
        # With formatting under LogBuffer._lock this add would block behind
        # the outer record; _run_in_thread bounds a regression to a timeout.
        _run_in_thread(lambda: buffer.add(_record("inner while outer formats")))
        assert [entry["message"] for entry in buffer.snapshot()] == ["inner while outer formats"]
    finally:
        release.set()
        outer.join(timeout=_THREAD_TIMEOUT)

    assert not outer.is_alive()
    assert errors == []
    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == [
        "inner while outer formats",
        "outer blocked in __str__",
    ]
    assert [entry["seq"] for entry in entries] == [1, 2]


def test_log_buffer_handler_survives_reentrant_logging() -> None:
    buffer = LogBuffer(maxlen=10)
    handler = LogBufferHandler(buffer)

    with _isolated_logger("freeproxy.test.log_reentrancy.handler", handler) as logger:

        class _Message:
            def __str__(self) -> str:
                logger.warning("inner from message __str__")
                return "outer handler message"

        _run_in_thread(lambda: logger.warning(_Message()))

    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == [
        "inner from message __str__",
        "outer handler message",
    ]
    assert [entry["seq"] for entry in entries] == [1, 2]
    assert all(entry["logger"] == logger.name for entry in entries)


def test_log_buffer_add_survives_finalizer_logging_during_formatting() -> None:
    buffer = LogBuffer(maxlen=10)
    handler = LogBufferHandler(buffer)

    with _isolated_logger("freeproxy.test.log_reentrancy.finalizer", handler) as logger:
        finalized = threading.Event()

        class _Target:
            pass

        def _on_finalize() -> None:
            logger.warning("finalizer log during formatting")
            finalized.set()

        class _Message:
            def __str__(self) -> str:
                # Dropping the only reference deterministically runs the
                # weakref finalizer in this thread while the outer record is
                # being formatted (no reliance on GC timing).
                weakref.finalize(_Target(), _on_finalize)
                return "outer after finalizer"

        _run_in_thread(lambda: logger.warning(_Message()))

    assert finalized.is_set()
    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == [
        "finalizer log during formatting",
        "outer after finalizer",
    ]
    assert [entry["seq"] for entry in entries] == [1, 2]


def test_log_buffer_survives_pending_task_finalizer_during_formatting() -> None:
    """Simulate the exact #260 chain: GC/``Task.__del__`` -> asyncio logger."""
    buffer = LogBuffer(maxlen=10)
    handler = LogBufferHandler(buffer)

    async def _pending() -> None:
        await asyncio.sleep(60)

    # WARNING drops the debug "Using selector" line from creating the loop.
    with _isolated_logger("asyncio", handler, level=logging.WARNING) as asyncio_logger:
        loop = asyncio.new_event_loop()
        task = loop.create_task(_pending())
        try:

            class _Message:
                def __str__(self) -> str:
                    # A GC pass may finalize a pending Task here; call the
                    # real finalizer deterministically instead of relying on
                    # GC timing.  It logs through loop.call_exception_handler.
                    task.__del__()
                    return "outer after task finalizer"

            _run_in_thread(lambda: asyncio_logger.warning(_Message()))
        finally:
            if not task.done():
                task.cancel()
            with contextlib.suppress(Exception):
                loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
            loop.close()

        entries = buffer.snapshot()
        task_entries = [
            entry
            for entry in entries
            if "Task was destroyed but it is pending!" in entry["message"]
        ]
        outer_entries = [
            entry for entry in entries if entry["message"] == "outer after task finalizer"
        ]
        assert len(task_entries) == 1
        assert len(outer_entries) == 1
        # The nested Task.__del__ record completes while the outer message is
        # still formatting, so it is committed first.
        assert task_entries[0]["seq"] < outer_entries[0]["seq"]


def test_log_buffer_failed_formatting_does_not_consume_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = LogBuffer()

    class _Broken:
        def __str__(self) -> str:
            raise ValueError("broken message")

    with pytest.raises(ValueError, match="broken message"):
        buffer.add(_record(_Broken()))
    assert buffer.snapshot() == []
    assert buffer.size == 0

    # A handler must never let a malformed record escape or corrupt the ring.
    handler = LogBufferHandler(buffer)
    handled: list[logging.LogRecord] = []
    monkeypatch.setattr(handler, "handleError", handled.append)
    with _isolated_logger("freeproxy.test.log_reentrancy.broken", handler) as logger:
        logger.warning(_Broken())

    assert len(handled) == 1
    assert buffer.snapshot() == []

    # A broken record does not burn a sequence number, so the UI cursor has
    # no gap when the next valid entry arrives.
    assert buffer.add(_record("first valid"))["seq"] == 1
    bad_args = logging.LogRecord(
        "freeproxy.test", logging.WARNING, __file__, 1, "bad args %d", ("not-an-int",), None
    )
    with pytest.raises(TypeError):
        buffer.add(bad_args)
    assert buffer.add(_record("second valid"))["seq"] == 2
    assert [entry["seq"] for entry in buffer.snapshot()] == [1, 2]


def test_log_buffer_handler_bounds_recursive_logging() -> None:
    buffer = LogBuffer(maxlen=100)
    handler = LogBufferHandler(buffer)

    with _isolated_logger("freeproxy.test.log_reentrancy.recursive", handler) as logger:

        class _RecursiveMessage:
            def __init__(self) -> None:
                self.calls = 0

            def __str__(self) -> str:
                self.calls += 1
                call = self.calls
                logger.warning(self)
                return f"recursive {call}"

        message = _RecursiveMessage()

        def work() -> None:
            logger.warning(message)
            # The depth guard must restore its thread-local state in this
            # worker after the recursive storm.
            logger.warning("after recursive logging")

        _run_in_thread(work)

    entries = buffer.snapshot()
    # Bounded by the handler's re-entrancy limit (16) instead of recursing to
    # RecursionError; each nested record is still stored in completion order.
    assert message.calls == len(entries) - 1 == 16
    assert [entry["seq"] for entry in entries] == list(range(1, len(entries) + 1))
    assert entries[-1]["message"] == "after recursive logging"
    assert {entry["message"] for entry in entries[:-1]} == {
        f"recursive {index}" for index in range(1, message.calls + 1)
    }


def test_log_buffer_handler_does_not_block_on_handler_lock() -> None:
    buffer = LogBuffer()
    handler = LogBufferHandler(buffer)

    with _isolated_logger("freeproxy.test.log_reentrancy.lock", handler) as logger:
        # A reentrant finalizer during page()/snapshot() logging would deadlock
        # if Handler.handle held handler.lock while another thread waited for
        # LogBuffer._lock (or for the root stdout handler lock).
        handler.acquire()
        try:
            _run_in_thread(lambda: logger.warning("while handler lock is held"))
        finally:
            handler.release()

    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == ["while handler lock is held"]


@pytest.mark.parametrize("read_method", ["page", "snapshot"])
def test_log_buffer_read_does_not_log_under_lock(read_method: str) -> None:
    """A read holding the buffer lock must not wait on the stdout handler lock.

    Thread A holds the root stdout handler lock while formatting its message
    and performs a nested log (the same shape as a ``__str__`` hook or GC
    finalizer logging during stdout formatting).  Thread B holds the buffer
    lock during a page/snapshot.  If the read logged while holding that lock
    (as the legacy ``deque.copy()`` allocation could), A waits for the buffer
    lock while B waits for the stdout lock: a permanent deadlock.
    """
    buffer = LogBuffer(maxlen=5)
    buffer.add(_record("existing"))
    handler = LogBufferHandler(buffer)
    stdout_handler = logging.StreamHandler(io.StringIO())
    stdout_handler.setFormatter(JsonFormatter())
    logger = logging.getLogger(f"freeproxy.test.log_reentrancy.root.{read_method}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    logger.disabled = False

    legacy_entries = getattr(buffer, "_entries", None)
    if legacy_entries is not None:

        class _LoggingCopyDeque(deque[dict[str, Any]]):
            def copy(self) -> deque[dict[str, Any]]:
                # Deterministically simulate the GC finalizer log that the
                # pre-fix code could run inside deque.copy() under the lock.
                logger.warning("B finalizer log during page copy")
                return super().copy()

        buffer._entries = _LoggingCopyDeque(legacy_entries, maxlen=5)  # noqa: SLF001

    lock_held = threading.Event()
    proceed = threading.Event()
    a_in_str = threading.Event()
    probe_lock = _ProbeLock(
        buffer._lock,  # noqa: SLF001
        block_thread_name="logbuffer-page-holder",
        held=lock_held,
        proceed=proceed,
    )
    buffer._lock = probe_lock  # noqa: SLF001
    errors: list[BaseException] = []

    class _OuterMessage:
        def __str__(self) -> str:
            a_in_str.set()
            assert lock_held.wait(timeout=_THREAD_TIMEOUT)
            proceed.set()
            logger.warning("A nested log while root stdout lock is held")
            return "A outer formatted"

    def run_a() -> None:
        try:
            logger.warning(_OuterMessage())
        except BaseException as exc:  # noqa: BLE001 - re-raised via errors
            errors.append(exc)

    def run_b() -> None:
        try:
            if read_method == "page":
                buffer.page(after=0, limit=10)
            else:
                buffer.snapshot()
        except BaseException as exc:  # noqa: BLE001 - re-raised via errors
            errors.append(exc)

    with _isolated_root(stdout_handler, handler):
        try:
            a = threading.Thread(target=run_a, name="logbuffer-stdout-holder", daemon=True)
            a.start()
            assert a_in_str.wait(timeout=_THREAD_TIMEOUT)
            b = threading.Thread(target=run_b, name="logbuffer-page-holder", daemon=True)
            b.start()
            a.join(timeout=_THREAD_TIMEOUT)
            b.join(timeout=_THREAD_TIMEOUT)
            assert not a.is_alive() and not b.is_alive(), (
                "deadlock between LogBuffer read and root stdout logging"
            )
            assert errors == []
        finally:
            buffer._lock = probe_lock._real  # noqa: SLF001

    entries = buffer.snapshot()
    assert entries[0]["message"] == "existing"
    assert "A nested log while root stdout lock is held" in [entry["message"] for entry in entries]
    assert entries[-1]["message"] == "A outer formatted"


def test_log_buffer_handler_restores_depth_after_base_exception() -> None:
    class _Boom(BaseException):
        pass

    class _Message:
        def __str__(self) -> str:
            raise _Boom

    buffer = LogBuffer()
    handler = LogBufferHandler(buffer)
    for _ in range(16):
        with pytest.raises(_Boom):
            handler.emit(_record(_Message()))

    # Without restoring the thread-local depth in finally, these failed emits
    # would exhaust the recursion budget and silently drop the next record.
    handler.emit(_record("after base exception"))

    entries = buffer.snapshot()
    assert [entry["message"] for entry in entries] == ["after base exception"]
    assert entries[0]["seq"] == 1


def test_log_buffer_add_and_views_return_independent_copies() -> None:
    buffer = LogBuffer()
    entry = buffer.add(_record("original"))

    entry["message"] = "mutated add result"
    snapshot = buffer.snapshot()
    snapshot[0]["message"] = "mutated snapshot"
    page_entry = buffer.page()[0][0]
    page_entry["message"] = "mutated page"
    tail_entry = buffer.page(tail=True)[0][0]
    tail_entry["message"] = "mutated tail"

    assert buffer.snapshot()[0]["message"] == "original"


def test_log_buffer_concurrent_writers_keep_every_entry() -> None:
    writers = 8
    per_writer = 250
    total = writers * per_writer
    buffer = LogBuffer(maxlen=total)
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []
    results: list[list[dict[str, Any]]] = [[] for _ in range(writers)]

    def writer(worker: int) -> None:
        try:
            barrier.wait(timeout=_THREAD_TIMEOUT)
            for index in range(per_writer):
                results[worker].append(
                    buffer.add(_record(f"worker-{worker}-{index}", level=logging.INFO))
                )
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(worker,), name=f"log-writer-{worker}", daemon=True)
        for worker in range(writers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    entries = buffer.snapshot()
    assert len(entries) == total
    assert [entry["seq"] for entry in entries] == list(range(1, total + 1))
    assert {entry["message"] for entry in entries} == {
        f"worker-{worker}-{index}" for worker in range(writers) for index in range(per_writer)
    }
    returned = [entry for chunk in results for entry in chunk]
    by_seq = {entry["seq"]: entry for entry in returned}
    assert set(by_seq) == set(range(1, total + 1))
    assert entries == [by_seq[seq] for seq in range(1, total + 1)]


def test_log_buffer_concurrent_writers_and_ring_eviction() -> None:
    writers = 4
    per_writer = 200
    maxlen = 300
    buffer = LogBuffer(maxlen=maxlen)
    barrier = threading.Barrier(writers)
    errors: list[BaseException] = []

    def writer(worker: int) -> None:
        try:
            barrier.wait(timeout=_THREAD_TIMEOUT)
            for index in range(per_writer):
                buffer.add(_record(f"ring-{worker}-{index}", level=logging.INFO))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(worker,), name=f"log-ring-{worker}", daemon=True)
        for worker in range(writers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15.0)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    total = writers * per_writer
    entries = buffer.snapshot()
    assert len(entries) == maxlen
    assert [entry["seq"] for entry in entries] == list(range(total - maxlen + 1, total + 1))
    last_page, next_after, size = buffer.page(tail=True, limit=10)
    assert [entry["seq"] for entry in last_page] == list(range(total - 9, total + 1))
    assert next_after == total
    assert size == maxlen


def test_log_buffer_concurrent_readers_and_writers() -> None:
    writers = 4
    per_writer = 400
    maxlen = 64
    buffer = LogBuffer(maxlen=maxlen)
    writers_done = threading.Event()
    readers_started = threading.Event()
    errors: list[BaseException] = []

    def writer(worker: int) -> None:
        try:
            for index in range(per_writer):
                buffer.add(_record(f"rw-{worker}-{index}", level=logging.INFO))
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    def reader() -> None:
        try:
            first = True
            while not writers_done.is_set():
                snapshot = buffer.snapshot()
                seqs = [entry["seq"] for entry in snapshot]
                assert len(snapshot) <= maxlen
                if seqs:
                    assert seqs == list(range(seqs[0], seqs[0] + len(seqs)))
                size = buffer.size
                assert 0 <= size <= maxlen

                entries, next_after, page_size = buffer.page(after=0, limit=10)
                assert len(entries) <= 10
                assert [entry["seq"] for entry in entries] == sorted(
                    entry["seq"] for entry in entries
                )
                assert 0 <= page_size <= maxlen
                if entries:
                    assert next_after >= entries[-1]["seq"]

                tail, tail_after, tail_size = buffer.page(tail=True, limit=5)
                assert len(tail) <= 5
                assert [entry["seq"] for entry in tail] == sorted(entry["seq"] for entry in tail)
                assert 0 <= tail_size <= maxlen
                if tail:
                    assert tail_after >= tail[-1]["seq"]
                writers_done.wait(0.001)
                if first:
                    readers_started.set()
                    first = False
        except BaseException as exc:  # noqa: BLE001 - re-raised in the test thread
            errors.append(exc)

    writer_threads = [
        threading.Thread(target=writer, args=(worker,), name=f"rw-writer-{worker}", daemon=True)
        for worker in range(writers)
    ]
    reader_threads = [
        threading.Thread(target=reader, name=f"rw-reader-{index}", daemon=True)
        for index in range(2)
    ]
    for thread in reader_threads:
        thread.start()
    assert readers_started.wait(timeout=_THREAD_TIMEOUT)
    for thread in writer_threads:
        thread.start()
    for thread in writer_threads:
        thread.join(timeout=15.0)
    writers_done.set()
    for thread in reader_threads:
        thread.join(timeout=5.0)

    assert not any(thread.is_alive() for thread in writer_threads + reader_threads)
    assert errors == []
    entries = buffer.snapshot()
    assert len(entries) == maxlen
    assert [entry["seq"] for entry in entries] == list(
        range(writers * per_writer - maxlen + 1, writers * per_writer + 1)
    )
