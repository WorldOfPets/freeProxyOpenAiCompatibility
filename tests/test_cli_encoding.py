"""CLI entry points must survive a cp1252 console or redirect (issue #56).

Every check runs the real module in a subprocess with ``PYTHONIOENCODING``
forced to cp1252, which is the default code page on English Windows. No real
upstream is contacted: the only network traffic is a loopback test server for
``freeproxy-check``.
"""

from __future__ import annotations

import codecs
import io
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from freeproxy.cli_io import json_dumps, make_output_robust
from tests.test_doctor import TEST_CA_PEM

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
KEY = "client-key-0123456789abcdef"
ADMIN = "admin-key-0123456789abcdefgh"


def _base_env() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("FP_", "GIGA_", "UPSTREAM_", "FREEPROXY_"))
    }
    env.pop("PYTHONUTF8", None)
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(SRC), env.get("PYTHONPATH", "")) if part
    )
    return env


@pytest.fixture(scope="module", autouse=True)
def cp1252_available() -> None:
    """Skip only when the platform cannot force cp1252; never skip on Windows."""

    if sys.platform == "win32":
        return
    try:
        codecs.lookup("cp1252")
    except LookupError:
        pytest.skip("the cp1252 codec is unavailable on this platform")
    completed = subprocess.run(
        [sys.executable, "-c", "import sys; print(sys.stdout.encoding)"],
        capture_output=True,
        env=_base_env(),
        text=True,
        check=False,
    )
    if completed.stdout.strip().lower() != "cp1252":
        pytest.skip("this platform does not honour PYTHONIOENCODING=cp1252")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _setup_project(root: Path) -> Path:
    providers = _write(
        root / "config" / "providers.json",
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {
                        "id": "deepseek",
                        "name": "DeepSeek",
                        "base_url": "http://deepseek.native",
                        "auth_mode": "none",
                        "auth_required": False,
                        "native": "deepseek",
                        "prefix": "deepseek",
                        "enabled": True,
                        "models": ["deepseek-chat"],
                        "default_model": "deepseek-chat",
                    }
                ],
                "aliases": {"auto": ["deepseek/deepseek-chat"]},
            }
        ),
    )
    _write(
        root / ".env",
        "".join(
            f"{name}={value}\n"
            for name, value in {
                "FP_API_KEYS": KEY,
                "FP_ADMIN_API_KEY": ADMIN,
                "FP_PROVIDERS_FILE": str(providers),
                "FP_AUTH_STORE_PATH": str(root / "secrets" / "tokens.json"),
                "FP_HOST": "127.0.0.1",
                "FP_PORT": "18080",
            }.items()
        ),
    )
    return root


def _run(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    merged = _base_env()
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=merged,
        capture_output=True,
        check=False,
        timeout=60,
    )


def _assert_clean(completed: subprocess.CompletedProcess[bytes]) -> None:
    stderr = completed.stderr.decode("utf-8", errors="replace")
    assert completed.returncode == 0, stderr
    assert "UnicodeEncodeError" not in stderr
    assert "Traceback" not in stderr


def _json_stdout(completed: subprocess.CompletedProcess[bytes]) -> object:
    # ASCII decoding fails if a caller ever goes back to ensure_ascii=False.
    return json.loads(completed.stdout.decode("ascii"))


class _RecordingStream:
    def __init__(self, encoding: str, errors: str | None = "strict") -> None:
        self.encoding = encoding
        self.errors = errors
        self.reconfigured = False

    def reconfigure(self, *, errors: str) -> None:
        self.reconfigured = True
        self.errors = errors


class _RaisingReconfigureStream:
    encoding = "cp1252"
    errors = "strict"

    def reconfigure(self, *, errors: str) -> None:
        raise TypeError("this reconfigure does not accept errors=")


class _NonCallableReconfigureStream:
    encoding = "cp1252"
    errors = "strict"
    reconfigure = None


def _text_stream(encoding: str, errors: str = "strict") -> tuple[io.TextIOWrapper, io.BytesIO]:
    raw = io.BytesIO()
    return io.TextIOWrapper(raw, encoding=encoding, errors=errors), raw


@pytest.mark.parametrize("encoding", ["utf-8", "utf_8", "utf-16", "utf-32", "utf-8-sig"])
def test_make_output_robust_leaves_utf_streams_untouched(
    encoding: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream(encoding)
    stderr = _RecordingStream(encoding)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stdout.errors == "strict"
    assert stderr.errors == "strict"
    assert stdout.reconfigured is False
    assert stderr.reconfigured is False


@pytest.mark.parametrize("encoding", ["cp1252", "cp1251", "ascii"])
def test_make_output_robust_guards_non_utf_streams(
    encoding: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream(encoding)
    stderr = _RecordingStream(encoding)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stdout.errors == "replace"
    assert stderr.errors == "backslashreplace"
    assert stdout.reconfigured is True
    assert stderr.reconfigured is True


def test_make_output_robust_replaces_on_cp1252_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout, raw = _text_stream("cp1252")
    stderr = _RecordingStream("utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()
    stdout.write("Привет")
    stdout.flush()

    assert stdout.errors == "replace"
    written = raw.getvalue().decode("cp1252")
    assert written == "?" * len("Привет")
    assert not any("\u0400" <= char <= "\u04ff" for char in written)


def test_make_output_robust_escapes_on_cp1252_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream("utf-8")
    stderr, raw = _text_stream("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()
    stderr.write("Привет")
    stderr.flush()

    assert stderr.errors == "backslashreplace"
    written = raw.getvalue().decode("cp1252")
    expected = "".join(f"\\u{ord(char):04x}" for char in "Привет")
    assert written == expected
    assert "\\u04" in written.lower()
    assert "Привет" not in written


@pytest.mark.parametrize(
    "errors",
    ["replace", "backslashreplace", "ignore", "xmlcharrefreplace", "namereplace", "Replace"],
)
def test_make_output_robust_leaves_safe_streams_alone(
    errors: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream("cp1252", errors=errors)
    stderr = _RecordingStream("cp1252", errors=errors)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stdout.errors == errors
    assert stderr.errors == errors
    assert stdout.reconfigured is False
    assert stderr.reconfigured is False


@pytest.mark.parametrize("errors", ["surrogateescape", "surrogatepass", None, "custom"])
def test_make_output_robust_guards_unsafe_streams(
    errors: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream("cp1252", errors=errors)
    stderr = _RecordingStream("cp1252", errors=errors)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stdout.errors == "replace"
    assert stderr.errors == "backslashreplace"
    assert stdout.reconfigured is True
    assert stderr.reconfigured is True


def test_make_output_robust_replaces_surrogateescape_cp1252_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout, raw = _text_stream("cp1252", errors="surrogateescape")
    stderr = _RecordingStream("utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()
    stdout.write("Привет")
    stdout.flush()

    assert stdout.errors == "replace"
    written = raw.getvalue().decode("cp1252")
    assert written == "?" * len("Привет")


def test_make_output_robust_escapes_surrogateescape_cp1252_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RecordingStream("utf-8")
    stderr, raw = _text_stream("cp1252", errors="surrogateescape")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()
    stderr.write("Привет")
    stderr.flush()

    assert stderr.errors == "backslashreplace"
    written = raw.getvalue().decode("cp1252")
    expected = "".join(f"\\u{ord(char):04x}" for char in "Привет")
    assert written == expected


def test_make_output_robust_swallows_reconfigure_type_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _RaisingReconfigureStream()
    stderr = _RecordingStream("cp1252")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stderr.reconfigured is True
    assert stderr.errors == "backslashreplace"


def test_make_output_robust_skips_non_callable_reconfigure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdout = _NonCallableReconfigureStream()
    stderr = _RecordingStream("utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    make_output_robust()

    assert stdout.errors == "strict"
    assert stderr.reconfigured is False


def test_json_dumps_is_ascii_and_roundtrips_cyrillic() -> None:
    payload = {
        "providers": [{"id": "провайдер", "name": "Провайдер", "models": ["модель-тест"]}],
        "path": r"C:\каталог\сертификат.pem",
    }

    dumped = json_dumps(payload, indent=2, sort_keys=True)

    assert dumped.isascii()
    assert json.loads(dumped) == payload


def test_models_human_output_is_cp1252_safe(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "каталог")
    completed = _run("-m", "freeproxy.models", "--no-network", cwd=root)

    _assert_clean(completed)
    stdout = completed.stdout.decode("cp1252")
    assert "Alias" in stdout
    assert "default:" in stdout


def test_models_json_is_ascii_and_parses(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "каталог")
    completed = _run("-m", "freeproxy.models", "--no-network", "--json", cwd=root)

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["source"] == "local"
    assert payload["default_alias"] == "auto"


def test_ca_check_json_with_cyrillic_path(tmp_path: Path) -> None:
    root = tmp_path / "каталог"
    root.mkdir()
    certificate = _write(root / "сертификат.pem", TEST_CA_PEM)
    completed = _run(
        "-m",
        "freeproxy.ca",
        "check",
        "--path",
        str(certificate),
        "--json",
        cwd=root,
    )

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["ok"] is True
    assert payload["path"] == str(certificate)


def test_status_json_is_ascii_and_parses(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "каталог")
    completed = _run("-m", "freeproxy.status", "--no-network", "--json", cwd=root)

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["config"]["providers_file"].startswith(str(root.resolve()))


class _GatewayHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        responses = {
            "/health": (200, {"status": "ok"}),
            "/readyz": (200, {"status": "ready", "providers": {}}),
            "/v1/models": (200, {"object": "list", "data": [{"id": "auto"}]}),
        }
        code, payload = responses.get(self.path, (404, {"error": "not found"}))
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@contextmanager
def _gateway() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_check_json_with_cyrillic_model(tmp_path: Path) -> None:
    root = tmp_path / "проверка"
    root.mkdir()
    with _gateway() as base_url:
        completed = _run(
            "-m",
            "freeproxy.check",
            "--base-url",
            base_url,
            "--no-chat",
            "--model",
            "модель-тест",
            "--json",
            "--timeout",
            "5",
            cwd=root,
        )

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["ok"] is True
    chat = next(item for item in payload["checks"] if item["name"] == "chat")
    assert "модель-тест" in chat["detail"]


def test_doctor_json_is_ascii_and_parses(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "каталог")
    completed = _run("-m", "freeproxy.doctor", "--no-network", "--json", cwd=root)

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["summary"]["error"] == 0
    assert any(str(root.resolve()) in item["message"] for item in payload["findings"])


def test_cp1251_human_output_with_e_acute(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "café")
    completed = _run(
        "-m",
        "freeproxy.status",
        "--no-network",
        cwd=root,
        env={"PYTHONIOENCODING": "cp1251"},
    )

    _assert_clean(completed)
    stdout = completed.stdout.decode("cp1251")
    assert "FreeProxyAPI status" in stdout
    assert "Auth store" in stdout


def test_down_json_is_ascii_and_parses(tmp_path: Path) -> None:
    completed = _run(
        "-m",
        "freeproxy.down",
        "--dry-run",
        "--json",
        cwd=tmp_path,
        env={"XDG_STATE_HOME": str(tmp_path / "state")},
    )

    _assert_clean(completed)
    payload = _json_stdout(completed)
    assert payload["running"] is False
    assert payload["action"] == "none"


def test_initializer_help_is_cp1252_safe(tmp_path: Path) -> None:
    completed = _run("-m", "freeproxy.initializer.cli", "--help", cwd=tmp_path)

    _assert_clean(completed)
    stdout = completed.stdout.decode("cp1252")
    assert "usage:" in stdout
    assert "freeproxy-init" in stdout


def test_logs_reads_cyrillic_path_and_content(tmp_path: Path) -> None:
    root = tmp_path / "каталог"
    root.mkdir()
    journal = root / "journal.log"
    journal.write_text("строка журнала\nsecond line\n", encoding="utf-8")

    completed = _run("-m", "freeproxy.logs", "--path", str(journal), cwd=root)

    _assert_clean(completed)
    stdout = completed.stdout.decode("cp1252")
    assert "second line" in stdout


def test_auth_help_is_cp1252_safe(tmp_path: Path) -> None:
    completed = _run("-m", "freeproxy.auth.cli", "--help", cwd=tmp_path)

    _assert_clean(completed)
    assert b"usage:" in completed.stdout


def test_logging_non_ascii_message_is_cp1252_safe(tmp_path: Path) -> None:
    script = (
        "from freeproxy.logging import configure_logging;"
        "import logging;"
        "configure_logging();"
        "logging.getLogger('test').warning('тест провайдера')"
    )
    completed = _run("-c", script, cwd=tmp_path)

    _assert_clean(completed)
    assert b"test" in completed.stdout
