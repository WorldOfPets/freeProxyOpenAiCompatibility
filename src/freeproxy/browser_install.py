"""Desktop browser readiness, Chromium download and Linux dependency helpers.

This module backs ``freeproxy-ctl browser status/download/deps-check/deps-install``.
It reuses the shared download state/lock/cancel primitives from
``opencode_install`` so only one download runs at a time.  No secrets are read
or written; browser processes are only spawned by explicit download/deps
commands.
"""

from __future__ import annotations

import codecs
import ctypes
import importlib.util
import json
import os
import platform
import queue
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from . import doctor, opencode_install, paths

_DEFAULT_OS_RELEASE_PATH = Path("/etc/os-release")
OS_RELEASE_PATH = _DEFAULT_OS_RELEASE_PATH
PKEXEC_PATH = "/usr/bin/pkexec"
APT_GET_PATH = "/usr/bin/apt-get"
DEPS_CHECK_TIMEOUT_SECONDS = 30.0
DEPS_INSTALL_TIMEOUT_SECONDS = 1800.0
CANCEL_WAIT_SECONDS = 5.0
POLL_SECONDS = 0.05
DOWNLOAD_TIMEOUT_SECONDS = 1800.0
MAX_OUTPUT_QUEUE = 256
MAX_OUTPUT_LINE_CHARS = 4096
PROGRESS_WRITE_INTERVAL_SECONDS = 0.2
MAX_DEPS_PACKAGES = 200
_BROWSER_CHILD_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "XAUTHORITY",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SHELL",
    }
)

_UNIT_FACTORS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
}
_UNITS = r"(?:KiB|MiB|GiB|KB|MB|GB|B)"
_PAIR_RE = re.compile(
    rf"(?P<done>\d+(?:\.\d+)?)\s*(?P<dunit>{_UNITS})\s*(?:/|of)\s*"
    rf"(?P<total>\d+(?:\.\d+)?)\s*(?P<tunit>{_UNITS})",
    re.IGNORECASE,
)
_PERCENT_OF_RE = re.compile(
    rf"(?P<percent>\d{{1,3}})\s*%\s*of\s*(?P<total>\d+(?:\.\d+)?)\s*(?P<tunit>{_UNITS})",
    re.IGNORECASE,
)
_BAR_PERCENT_RE = re.compile(
    rf"(?P<total>\d+(?:\.\d+)?)\s*(?P<tunit>{_UNITS})\s*\[[^\]]*\]\s*"
    r"(?P<percent>\d{1,3})\s*%",
    re.IGNORECASE,
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_DEPENDENCY_HEADER_RE = re.compile(r"Missing system dependencies \(\d+\):")
_INSTALLED_PACKAGE_RE = re.compile(r"Inst\s+(\S+)")
_SAFE_PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}$")
_SAFE_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")


def _to_bytes(number: str, unit: str) -> int:
    factor = _UNIT_FACTORS.get(unit.lower())
    if factor is None:
        raise ValueError("unknown size unit")
    return int(round(float(number) * factor))


class _ProgressParser:
    """Best-effort parser for Playwright download progress output."""

    def __init__(self) -> None:
        self.downloaded_bytes: int | None = None
        self.total_bytes: int | None = None

    def feed(self, text: str) -> bool:
        changed = False
        for raw_line in re.split(r"[\r\n]+", _ANSI_RE.sub("", text)):
            line = raw_line.strip()
            if not line:
                continue
            if self._parse_line(line):
                changed = True
        return changed

    def _set(self, downloaded: int | None, total: int | None) -> bool:
        if total is not None and total <= 0:
            total = None
        if downloaded is not None and downloaded < 0:
            downloaded = None
        if downloaded is not None and total is not None:
            downloaded = min(downloaded, total)
        if downloaded == self.downloaded_bytes and total == self.total_bytes:
            return False
        if downloaded is not None:
            self.downloaded_bytes = downloaded
        if total is not None:
            self.total_bytes = total
        return True

    def _parse_line(self, line: str) -> bool:
        match = _PAIR_RE.search(line)
        if match is not None:
            try:
                downloaded = _to_bytes(match.group("done"), match.group("dunit"))
                total = _to_bytes(match.group("total"), match.group("tunit"))
            except ValueError:
                pass
            else:
                return self._set(downloaded, total)
        for pattern in (_PERCENT_OF_RE, _BAR_PERCENT_RE):
            match = pattern.search(line)
            if match is None:
                continue
            try:
                percent = int(match.group("percent"))
                total = _to_bytes(match.group("total"), match.group("tunit"))
            except (TypeError, ValueError):
                continue
            if not 0 <= percent <= 100:
                continue
            downloaded = total if percent == 100 else int(round(total * percent / 100))
            if self._set(downloaded, total):
                return True
        return False


def playwright_chromium_version() -> str | None:
    """Return Playwright's bundled Chromium browserVersion when readable."""
    try:
        spec = importlib.util.find_spec("playwright")
        if spec is None or spec.origin is None:
            return None
        path = Path(spec.origin).resolve().parent / "driver" / "package" / "browsers.json"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError, AttributeError):
        return None
    browsers = data.get("browsers") if isinstance(data, dict) else None
    if not isinstance(browsers, list):
        return None
    for item in browsers:
        if not isinstance(item, dict) or item.get("name") != "chromium":
            continue
        version = item.get("browserVersion")
        if isinstance(version, str) and _SAFE_VERSION_RE.fullmatch(version):
            return version
    return None


def _merged_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Merge ``.env`` values with process/source env (process env wins)."""
    values: dict[str, str] = {}
    try:
        env_path = paths.env_file()
        if env_path.is_file():
            for key, value in dotenv_values(env_path).items():
                if value is not None:
                    values[str(key)] = str(value)
    except (OSError, UnicodeError, ValueError):
        pass
    values.update(dict(os.environ if source is None else source))
    return values


def _effective_playwright_path(env: Mapping[str, str]) -> str | None:
    value = (env.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    return value or None


def _browser_child_env(
    merged: Mapping[str, str],
    *,
    playwright_path: str | None,
) -> dict[str, str]:
    """Minimal allowlisted environment for Playwright Python children."""
    child = {key: value for key, value in merged.items() if key.upper() in _BROWSER_CHILD_ENV_NAMES}
    if playwright_path:
        child["PLAYWRIGHT_BROWSERS_PATH"] = playwright_path
    return child


def _browser_status_for_env(merged: Mapping[str, str]) -> dict[str, Any]:
    readiness = doctor.browser_readiness(env=merged)
    available = bool(readiness.get("available")) if isinstance(readiness, Mapping) else False
    channel = readiness.get("channel") if isinstance(readiness, Mapping) else None
    if not isinstance(channel, str) or not channel:
        channel = None
    version = playwright_chromium_version() if available else None
    return {"available": available, "channel": channel, "version": version}


def browser_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return merged ``.env`` and process/source environment for browser checks."""
    return _merged_env(source)


def browser_status() -> dict[str, Any]:
    """Read-only browser readiness without launching or probing a browser."""
    return _browser_status_for_env(browser_env())


def _poll_process(process: Any) -> int | None:
    poll = getattr(process, "poll", None)
    if callable(poll):
        returncode = poll()
        return int(returncode) if returncode is not None else None
    wait = getattr(process, "wait", None)
    if callable(wait):
        try:
            returncode = wait(timeout=POLL_SECONDS)
        except subprocess.TimeoutExpired:
            return None
        except TypeError:
            returncode = wait()
        if isinstance(returncode, int):
            return returncode
    returncode = getattr(process, "returncode", None)
    return int(returncode) if isinstance(returncode, int) else None


def _system_root() -> str | None:
    for name in ("SystemRoot", "SYSTEMROOT", "WINDIR"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return None


def _taskkill_executable() -> tuple[Path, str] | None:
    root = _system_root()
    if root is None:
        return None
    try:
        root_path = Path(root)
    except (TypeError, ValueError):
        return None
    if not root_path.is_absolute():
        return None
    executable = root_path / "System32" / "taskkill.exe"
    try:
        info = executable.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return executable, str(root_path)


def _taskkill_tree(pid: int) -> bool:
    found = _taskkill_executable()
    if found is None:
        return False
    executable, system_root = found
    try:
        completed = subprocess.run(
            [str(executable), "/T", "/F", "/PID", str(pid)],
            cwd=str(executable.parent),
            env={"SystemRoot": system_root},
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return getattr(completed, "returncode", 1) == 0


def _signal_posix_group(pid: int, *, force: bool) -> None:
    killpg = getattr(os, "killpg", None)
    signal_name = "SIGKILL" if force else "SIGTERM"
    sig = getattr(signal, signal_name, None)
    if callable(killpg) and isinstance(sig, int):
        with suppress(OSError, ValueError):
            killpg(pid, sig)


def _kernel32() -> Any:
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        raise OSError("Windows API is unavailable")
    kernel32 = win_dll("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p
    kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


class _WindowsJob:
    """Kill-on-demand Windows Job Object holding a browser installer tree."""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle

    @classmethod
    def attach(cls, process: Any) -> _WindowsJob | None:
        if os.name != "nt":
            return None
        raw_handle = getattr(process, "_handle", None)
        if raw_handle is None:
            return None
        job_handle: Any = None
        try:
            kernel32 = _kernel32()
            job_handle = kernel32.CreateJobObjectW(None, None)
            if not job_handle:
                return None
            if not kernel32.AssignProcessToJobObject(job_handle, int(raw_handle)):
                kernel32.CloseHandle(job_handle)
                return None
        except (AttributeError, OSError, TypeError, ValueError):
            if job_handle:
                with suppress(AttributeError, OSError, TypeError, ValueError):
                    _kernel32().CloseHandle(job_handle)
            return None
        return cls(int(job_handle))

    def terminate(self) -> bool:
        handle = self._handle
        if handle is None:
            return False
        try:
            return bool(_kernel32().TerminateJobObject(handle, 137))
        except (AttributeError, OSError, TypeError, ValueError):
            return False

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        with suppress(AttributeError, OSError, TypeError, ValueError):
            _kernel32().CloseHandle(handle)


def _posix_group_alive(pid: int) -> bool:
    killpg = getattr(os, "killpg", None)
    if not callable(killpg):
        return False
    try:
        killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _wait_posix_group_gone(pid: int, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        if not _posix_group_alive(pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_SECONDS)


def _terminate_process(
    process: Any,
    *,
    windows: bool | None = None,
    force: bool | None = None,
    job: _WindowsJob | None = None,
) -> None:
    """Terminate a child and its process tree on cancel, timeout or failure."""
    is_windows = (os.name == "nt") if windows is None else windows
    hard = False if force is None else force
    pid = getattr(process, "pid", None)
    pid_value = pid if isinstance(pid, int) and pid > 0 else None
    fallback_killed = False
    job_terminated = False
    if is_windows and job is not None:
        job_terminated = job.terminate()
    if pid_value is not None:
        if is_windows:
            if not job_terminated and not _taskkill_tree(pid_value):
                kill = getattr(process, "kill", None)
                if callable(kill):
                    with suppress(OSError):
                        kill()
                        fallback_killed = True
        else:
            _signal_posix_group(pid_value, force=hard)
    terminate = getattr(process, "terminate", None)
    if callable(terminate) and not hard and not fallback_killed and not job_terminated:
        with suppress(OSError):
            terminate()
    wait = getattr(process, "wait", None)
    force_needed = False
    if callable(wait):
        try:
            wait(timeout=CANCEL_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            force_needed = True
        except OSError:
            pass
    if force_needed:
        if pid_value is not None:
            if is_windows:
                if not job_terminated:
                    _taskkill_tree(pid_value)
            else:
                _signal_posix_group(pid_value, force=True)
        kill = getattr(process, "kill", None)
        if callable(kill):
            with suppress(OSError):
                kill()
        with suppress(OSError, subprocess.TimeoutExpired, TypeError):
            if callable(wait):
                wait(timeout=CANCEL_WAIT_SECONDS)
    if not is_windows and pid_value is not None and not _wait_posix_group_gone(pid_value, 1.0):
        _signal_posix_group(pid_value, force=True)
        _wait_posix_group_gone(pid_value, CANCEL_WAIT_SECONDS)


def _stream_chunks(stream: Any) -> Any:
    fileno = getattr(stream, "fileno", None)
    if callable(fileno):
        try:
            descriptor = fileno()
        except (AttributeError, OSError, ValueError):
            descriptor = None
        if isinstance(descriptor, int) and descriptor >= 0:
            while True:
                try:
                    chunk = os.read(descriptor, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                yield chunk
            return
    read = getattr(stream, "read", None)
    if callable(read):
        while True:
            chunk = read(4096)
            if not chunk:
                break
            yield chunk
        return
    yield from stream


def _pump_output(
    stream: Any,
    lines: queue.Queue[str],
    done: threading.Event | None = None,
) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""

    def emit(text: str) -> None:
        if not text:
            return
        if len(text) > MAX_OUTPUT_LINE_CHARS:
            text = text[:MAX_OUTPUT_LINE_CHARS]
        with suppress(queue.Full):
            lines.put_nowait(text)

    def feed(text: str) -> None:
        nonlocal buffer
        buffer += text
        while True:
            match = re.search(r"[\r\n]", buffer)
            if match is None:
                if len(buffer) > MAX_OUTPUT_LINE_CHARS:
                    emit(buffer[:MAX_OUTPUT_LINE_CHARS])
                    buffer = buffer[MAX_OUTPUT_LINE_CHARS:]
                break
            end = match.start()
            if end:
                emit(buffer[:end])
            buffer = buffer[end + 1 :]

    try:
        for chunk in _stream_chunks(stream):
            if isinstance(chunk, bytes):
                feed(decoder.decode(chunk))
            else:
                feed(str(chunk))
        feed(decoder.decode(b"", final=True))
        if buffer:
            emit(buffer)
    except Exception:  # noqa: BLE001 - stream teardown must not kill the reader thread
        pass
    finally:
        if done is not None:
            done.set()


class _ProgressThrottle:
    def __init__(self) -> None:
        self.last_write: float | None = None

    def should_write(self) -> bool:
        now = time.monotonic()
        if (
            self.last_write is None
            or now - self.last_write + 1e-9 >= PROGRESS_WRITE_INTERVAL_SECONDS
        ):
            self.last_write = now
            return True
        return False


def _playwright_install_command() -> list[str]:
    return [sys.executable, "-I", "-m", "playwright", "install", "chromium"]


def download_browser(
    *,
    popen: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
    status_func: Callable[[], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Run ``playwright install chromium`` with shared state/lock/cancel."""
    state_dir = paths.state_dir()
    lock = opencode_install.acquire_download_lock(state_dir)
    process: Any = None
    job: _WindowsJob | None = None
    clean_exit = False
    terminated = False
    reader: threading.Thread | None = None
    parser = _ProgressParser()
    throttle = _ProgressThrottle()
    warnings: list[str] = []
    launch = subprocess.Popen if popen is None else popen
    merged_env = _merged_env(env)
    child_env = _browser_child_env(
        merged_env,
        playwright_path=_effective_playwright_path(merged_env),
    )
    started = time.monotonic()
    try:
        opencode_install.clear_download_cancel(state_dir)
        opencode_install.write_download_progress("browser", "downloading", None, None)
        kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "bufsize": 0,
            "env": child_env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        else:
            kwargs["start_new_session"] = True
        try:
            process = launch(_playwright_install_command(), **kwargs)
        except (OSError, ValueError) as exc:
            opencode_install.write_download_progress("browser", "failed", None, None, quiet=True)
            raise opencode_install.OpenCodeInstallError(
                "browser_download_failed",
                f"cannot start the Playwright browser installer ({type(exc).__name__}).",
                "Check that Playwright is installed in this Python environment.",
            ) from None
        if os.name == "nt":
            job = _WindowsJob.attach(process)
        lines: queue.Queue[str] = queue.Queue(maxsize=MAX_OUTPUT_QUEUE)
        done = threading.Event()
        stream = getattr(process, "stdout", None)
        output_done = stream is None
        if stream is not None:
            reader = threading.Thread(
                target=_pump_output,
                args=(stream, lines, done),
                name="freeproxy-browser-download",
                daemon=True,
            )
            reader.start()
        returncode: int | None = None
        while True:
            if opencode_install.cancel_requested(state_dir):
                opencode_install.write_download_progress(
                    "browser",
                    "cancelled",
                    parser.downloaded_bytes,
                    parser.total_bytes,
                )
                raise opencode_install.OpenCodeInstallError(
                    "download_cancelled",
                    "Chromium download was cancelled.",
                    "Run `freeproxy-ctl browser download` again when ready.",
                )
            if time.monotonic() - started > DOWNLOAD_TIMEOUT_SECONDS:
                opencode_install.write_download_progress(
                    "browser",
                    "failed",
                    parser.downloaded_bytes,
                    parser.total_bytes,
                )
                raise opencode_install.OpenCodeInstallError(
                    "browser_download_failed",
                    "Playwright browser install timed out.",
                    "Check network access and retry.",
                )
            if not output_done:
                try:
                    payload = lines.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    if done.is_set():
                        output_done = True
                else:
                    if payload and parser.feed(payload) and throttle.should_write():
                        opencode_install.write_download_progress(
                            "browser",
                            "downloading",
                            parser.downloaded_bytes,
                            parser.total_bytes,
                        )
            else:
                time.sleep(POLL_SECONDS)
            returncode = _poll_process(process)
            if returncode is not None:
                # A failed wrapper can leave descendants holding stdout open;
                # do not wait for their EOF before cleaning up the tree.
                if reader is not None:
                    done.wait(timeout=0.2)
                while True:
                    try:
                        payload = lines.get_nowait()
                    except queue.Empty:
                        break
                    if payload and parser.feed(payload) and throttle.should_write():
                        opencode_install.write_download_progress(
                            "browser",
                            "downloading",
                            parser.downloaded_bytes,
                            parser.total_bytes,
                        )
                clean_exit = returncode == 0
                break
        if returncode != 0:
            opencode_install.write_download_progress(
                "browser",
                "failed",
                parser.downloaded_bytes,
                parser.total_bytes,
            )
            raise opencode_install.OpenCodeInstallError(
                "browser_download_failed",
                f"Playwright browser install exited with code {returncode}.",
                "Check network access and the Playwright output, then retry.",
            )
        opencode_install.write_download_progress(
            "browser",
            "done",
            parser.downloaded_bytes,
            parser.total_bytes,
        )
        readiness = _browser_status_for_env(merged_env) if status_func is None else status_func()
        available = bool(readiness.get("available"))
        channel = readiness.get("channel")
        if not available:
            warnings.append(
                "Chromium install exited successfully but browser readiness is still unavailable."
            )
        return {
            "installed": True,
            "available": available,
            "channel": channel if isinstance(channel, str) else None,
        }, warnings
    except opencode_install.OpenCodeInstallError as exc:
        if exc.code != "download_cancelled":
            opencode_install.write_download_progress(
                "browser",
                "failed",
                parser.downloaded_bytes,
                parser.total_bytes,
                quiet=True,
            )
        raise
    except KeyboardInterrupt:
        opencode_install.write_download_progress(
            "browser",
            "cancelled",
            parser.downloaded_bytes,
            parser.total_bytes,
            quiet=True,
        )
        if process is not None:
            # SIGTERM interrupts the ctl process; kill the detached session
            # promptly so cleanup stays inside the desktop stop grace period.
            with suppress(Exception):
                _terminate_process(process, force=True, job=job)
                terminated = True
        raise
    except Exception as exc:  # noqa: BLE001 - typed download failure, no secret text
        opencode_install.write_download_progress(
            "browser",
            "failed",
            parser.downloaded_bytes,
            parser.total_bytes,
            quiet=True,
        )
        raise opencode_install.OpenCodeInstallError(
            "browser_download_failed",
            f"Playwright browser install failed ({type(exc).__name__}).",
            "Check network access and retry.",
        ) from None
    except BaseException:
        opencode_install.write_download_progress(
            "browser",
            "failed",
            parser.downloaded_bytes,
            parser.total_bytes,
            quiet=True,
        )
        raise
    finally:
        try:
            if process is not None and not clean_exit and not terminated:
                with suppress(Exception):
                    _terminate_process(process, job=job)
            if process is not None:
                stream = getattr(process, "stdout", None)
                if stream is not None:
                    with suppress(OSError, AttributeError):
                        stream.close()
            if reader is not None:
                reader.join(timeout=1.0)
            with suppress(opencode_install.OpenCodeInstallError, OSError):
                opencode_install.clear_download_cancel(state_dir)
        finally:
            if job is not None:
                job.close()
            lock.release()


def _parse_os_release_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip().upper()] = value.strip().strip('"').strip("'")
    return values


def _read_os_release(path: Path | None = None) -> dict[str, str]:
    if path is not None or OS_RELEASE_PATH != _DEFAULT_OS_RELEASE_PATH:
        source = OS_RELEASE_PATH if path is None else path
        try:
            return _parse_os_release_text(source.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return {}
    try:
        release = platform.freedesktop_os_release()
    except (AttributeError, OSError):
        release = {}
    if isinstance(release, Mapping) and release:
        return {str(key).upper(): str(value) for key, value in release.items()}
    try:
        return _parse_os_release_text(OS_RELEASE_PATH.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def distro_is_debian_like(values: Mapping[str, str]) -> bool:
    identity = values.get("ID", "").strip().lower()
    like = {part.strip().lower() for part in values.get("ID_LIKE", "").split()}
    return identity in {"ubuntu", "debian"} or bool(like & {"debian", "ubuntu"})


def _manual_apt_command(packages: list[str]) -> str | None:
    if not packages:
        return None
    return shlex.join(["sudo", "apt-get", "install", "-y", "--no-install-recommends", *packages])


def _manual_playwright_deps_command() -> str:
    return shlex.join([sys.executable, "-I", "-m", "playwright", "install-deps", "chromium"])


def _root_owned_tool(path_text: str) -> Path | None:
    """Return an absolute root-owned regular tool path, else ``None``."""
    try:
        path = Path(path_text)
    except (TypeError, ValueError):
        return None
    if not path.is_absolute():
        return None
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_uid != 0:
        return None
    if os.name != "nt" and not info.st_mode & 0o111:
        return None
    return path


def _deps_install_env() -> dict[str, str]:
    """Minimal environment for the root-owned pkexec/apt-get invocation."""
    env = {
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "DEBIAN_FRONTEND": "noninteractive",
    }
    for name in (
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "TERM",
    ):
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def _validated_packages(packages: list[str]) -> list[str]:
    if len(packages) > MAX_DEPS_PACKAGES:
        raise opencode_install.OpenCodeInstallError(
            "browser_deps_failed",
            "Playwright reported too many missing browser system packages.",
            "Install the browser dependencies manually and retry.",
        )
    validated: list[str] = []
    for package in packages:
        if not isinstance(package, str) or not _SAFE_PACKAGE_RE.fullmatch(package):
            raise opencode_install.OpenCodeInstallError(
                "browser_deps_failed",
                "Playwright reported an unsafe browser system package name.",
                "Install the browser dependencies manually and retry.",
            )
        validated.append(package)
    return validated


def parse_dependency_packages(output: str) -> list[str]:
    """Parse package names from Playwright ``install-deps --dry-run`` output."""
    packages: set[str] = set()
    in_header = False
    for line in output.splitlines():
        stripped = line.strip()
        if _DEPENDENCY_HEADER_RE.match(stripped):
            in_header = True
            continue
        if in_header:
            if not stripped:
                in_header = False
                continue
            if line[:1] in {" ", "\t"}:
                token = stripped.split()[0]
                if _SAFE_PACKAGE_RE.fullmatch(token):
                    packages.add(token)
                continue
            in_header = False
        match = _INSTALLED_PACKAGE_RE.match(stripped)
        if match is not None and _SAFE_PACKAGE_RE.fullmatch(match.group(1)):
            packages.add(match.group(1))
    return sorted(packages)


def _run_command(
    command: list[str],
    *,
    timeout: float,
    runner: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> Any:
    run = subprocess.run if runner is None else runner
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
        "stdin": subprocess.DEVNULL,
    }
    if env is not None:
        kwargs["env"] = dict(env)
    try:
        return run(command, **kwargs)
    except subprocess.TimeoutExpired:
        raise opencode_install.OpenCodeInstallError(
            "browser_deps_failed",
            "System dependency command timed out.",
            "Check the system package manager and retry.",
        ) from None
    except (OSError, ValueError) as exc:
        raise opencode_install.OpenCodeInstallError(
            "browser_deps_failed",
            f"cannot run Playwright system dependency command ({type(exc).__name__}).",
            "Check that Python and Playwright are installed correctly.",
        ) from None


def _collect_missing_packages(runner: Callable[..., Any] | None) -> list[str]:
    command = [sys.executable, "-I", "-m", "playwright", "install-deps", "--dry-run", "chromium"]
    merged = _merged_env()
    env = _browser_child_env(
        merged,
        playwright_path=_effective_playwright_path(merged),
    )
    result = _run_command(
        command,
        timeout=DEPS_CHECK_TIMEOUT_SECONDS,
        runner=runner,
        env=env,
    )
    stdout = getattr(result, "stdout", "") or ""
    stderr = getattr(result, "stderr", "") or ""
    returncode = getattr(result, "returncode", 1)
    output = f"{stdout}\n{stderr}"
    if "All system dependencies are installed." in output:
        return []
    packages = parse_dependency_packages(output)
    if returncode != 0 and not packages:
        raise opencode_install.OpenCodeInstallError(
            "browser_deps_failed",
            "cannot determine missing browser system dependencies.",
            "Run `python -m playwright install-deps chromium` manually.",
        )
    return _validated_packages(packages)


def deps_check(
    *,
    platform_name: str | None = None,
    os_release_path: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Report missing Chromium system packages without installing anything."""
    platform_id = (platform_name if platform_name is not None else sys.platform).lower()
    if not platform_id.startswith("linux"):
        return {"supported": False, "packages": [], "manual_command": None}
    values = _read_os_release(os_release_path)
    if not values or not distro_is_debian_like(values):
        return {
            "supported": False,
            "packages": [],
            "manual_command": _manual_playwright_deps_command(),
        }
    find = shutil.which if which is None else which
    if find("apt-get") is None:
        return {
            "supported": False,
            "packages": [],
            "manual_command": _manual_playwright_deps_command(),
        }
    packages = _collect_missing_packages(runner)
    return {
        "supported": True,
        "packages": packages,
        "manual_command": _manual_apt_command(packages),
    }


def deps_install(
    *,
    platform_name: str | None = None,
    os_release_path: Path | None = None,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Install Chromium system dependencies via root-owned apt-get under pkexec."""
    del which
    platform_id = (platform_name if platform_name is not None else sys.platform).lower()
    manual_command = _manual_playwright_deps_command()
    if not platform_id.startswith("linux"):
        return {"supported": False, "manual_command": manual_command}
    values = _read_os_release(os_release_path)
    if not values or not distro_is_debian_like(values):
        return {"supported": False, "manual_command": manual_command}
    try:
        pkexec_tool = _root_owned_tool(PKEXEC_PATH)
        apt_tool = _root_owned_tool(APT_GET_PATH)
    except OSError:
        pkexec_tool = apt_tool = None
    if pkexec_tool is None or apt_tool is None:
        return {"supported": False, "manual_command": manual_command}
    packages = _collect_missing_packages(runner)
    if not packages:
        return {"installed": False, "supported": True}
    command = [
        PKEXEC_PATH,
        "--",
        APT_GET_PATH,
        "install",
        "-y",
        "--no-install-recommends",
        *packages,
    ]
    result = _run_command(
        command,
        timeout=DEPS_INSTALL_TIMEOUT_SECONDS,
        runner=runner,
        env=_deps_install_env(),
    )
    returncode = getattr(result, "returncode", 1)
    if returncode != 0:
        raise opencode_install.OpenCodeInstallError(
            "browser_deps_failed",
            f"installing browser system dependencies failed (exit {returncode}).",
            "The system authorization dialog may have been cancelled or apt-get failed; "
            "use the manual command from `freeproxy-ctl browser deps-check`.",
        )
    return {"installed": True, "supported": True}
