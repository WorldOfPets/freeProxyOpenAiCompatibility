"""Start FreeProxyAPI in demo mode from a FreeProxyAPI checkout.

The launcher reads the checkout's ``.env`` exactly like the gateway
(python-dotenv, real environment wins), refuses when demo mode is explicitly
not enabled, forces a loopback-only anonymous configuration for the child
gateway, installs the demo OpenCode config and then runs
``python -m freeproxy`` from the checkout root.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType

from . import __version__, paths
from .cli_io import make_output_robust
from .config import _load_env, env_flag, env_value
from .errors import ConfigurationError
from .opencode import CONFIG_NAME
from .setup.backup import atomic_write_bytes

DEMO_RELATIVE = Path("examples") / "opencode.demo.jsonc"

# Forced only for the gateway process started by this launcher. Values loaded
# from `.env` by the child process still apply everywhere else.
FORCED_ENV: Mapping[str, str] = MappingProxyType(
    {
        "FP_HOST": "127.0.0.1",
        "FP_DEMO_PROVIDER": "true",
        "FP_ALLOW_ANONYMOUS": "true",
        "FP_ANONYMOUS_DAILY_REQUESTS": "5",
        "FP_API_KEYS": "",
        "FP_DEMO_ONLY": "1",
        "FP_CORS_ORIGINS": "",
    }
)
MISSING_TEMPLATE_HINT = (
    "Run this launcher from the FreeProxyAPI checkout (the folder that contains "
    "examples/opencode.demo.jsonc), or use `uv run freeproxy-demo` there."
)
IO_HINT = "Check the file permissions and that .env is UTF-8 text."


class DemoError(Exception):
    """A launcher problem with a user-facing message and optional hint."""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def _candidate_roots() -> list[Path]:
    """Checkout candidates above the current directory, then above the package."""
    roots: list[Path] = []
    seen: set[Path] = set()
    runtime_root = paths.runtime_root()
    runtime_resolved = runtime_root.resolve() if runtime_root is not None else None

    def inside_runtime(path: Path) -> bool:
        return runtime_resolved is not None and (
            path == runtime_resolved or runtime_resolved in path.parents
        )

    starts = (Path.cwd().resolve(), Path(__file__).resolve().parent)
    for start in starts:
        if inside_runtime(start):
            continue
        for parent in (start, *start.parents):
            if inside_runtime(parent) or parent in seen:
                continue
            seen.add(parent)
            roots.append(parent)
    return roots


def _runtime_template() -> Path | None:
    return paths.runtime_asset(*DEMO_RELATIVE.parts)


def _checkout_root() -> Path:
    """Find the checkout that contains the demo template, or the writable runtime root."""
    for root in _candidate_roots():
        if (root / DEMO_RELATIVE).is_file():
            return root
    if _runtime_template() is not None:
        return paths.working_dir()
    raise DemoError(
        f"Demo OpenCode config not found in {Path.cwd()} or its parents or in the bundled runtime.",
        MISSING_TEMPLATE_HINT,
    )


def _read_regular_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise DemoError(
            f"Refusing to use {path}: it is not a regular file.",
            "Move it away and run the demo launcher again.",
        )
    return path.read_bytes()


def _free_backup_path(target: Path) -> Path:
    index = 1
    while True:
        candidate = target.with_name(f"{target.name}.normal-backup-{index}")
        if not os.path.lexists(candidate):
            return candidate
        index += 1


def _write_exclusive(path: Path, payload: bytes) -> None:
    """Create ``path`` exclusively with mode 0600 (never follow a symlink)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        with suppress(OSError):
            path.unlink()
        raise


def install_demo_config(root: Path | None = None) -> None:
    """Install the demo OpenCode config, keeping numbered backups of user files."""
    base = root if root is not None else _checkout_root()
    demo_config = base / DEMO_RELATIVE
    if not demo_config.exists() and not demo_config.is_symlink():
        runtime_template = _runtime_template()
        if runtime_template is not None:
            demo_config = runtime_template
    root_config = base / CONFIG_NAME

    if not demo_config.exists() and not demo_config.is_symlink():
        raise DemoError(f"Demo OpenCode config not found: {demo_config}", MISSING_TEMPLATE_HINT)

    template = _read_regular_bytes(demo_config)
    if root_config.is_symlink() or (root_config.exists() and not root_config.is_file()):
        raise DemoError(
            f"Refusing to replace {root_config}: it is not a regular file.",
            "Move it away and run the demo launcher again.",
        )

    backup: Path | None = None
    if root_config.is_file():
        current = _read_regular_bytes(root_config)
        if current == template:
            return
        try:
            current.decode("utf-8")
        except UnicodeDecodeError:
            raise DemoError(
                f"cannot read {root_config}: it is not UTF-8 text.",
                "Fix the file encoding or move it away, then try again.",
            ) from None
        while True:
            backup = _free_backup_path(root_config)
            try:
                _write_exclusive(backup, current)
            except FileExistsError:
                continue
            break
        print(f"Backed up the current OpenCode config to {backup}")

    try:
        atomic_write_bytes(root_config, template)
    except BaseException:
        if backup is not None and backup.is_file() and not backup.is_symlink():
            with suppress(OSError):
                backup.unlink()
        raise
    print(f"Installed the demo OpenCode config as {root_config}")


def _demo_is_disabled(env_values: Mapping[str, str]) -> bool:
    value = env_value(env_values, "FP_DEMO_PROVIDER")
    return value is not None and not env_flag(env_values, "FP_DEMO_PROVIDER")


def _print_restore_hint(root: Path) -> None:
    """Point at the newest normal OpenCode config backup, if one exists."""
    if os.environ.get("FP_DEMO_WRAPPED"):
        return
    backups: list[tuple[float, Path]] = []
    for path in root.glob(f"{CONFIG_NAME}.normal-backup-*"):
        try:
            backups.append((path.stat().st_mtime, path))
        except OSError:
            continue
    if not backups:
        return
    _, newest = max(backups, key=lambda item: item[0])
    print("To restore your normal OpenCode config, copy the newest backup:", file=sys.stderr)
    print(f"  {os.fspath(newest)}", file=sys.stderr)
    print(f"over {os.fspath(root / CONFIG_NAME)} (pick by modification time).", file=sys.stderr)


def _print_notice() -> None:
    print("Starting FreeProxyAPI in demo mode (loopback only):")
    print("  - the gateway listens on 127.0.0.1")
    print("  - anonymous clients get 5 requests per UTC day")
    print("  - client API keys are cleared for this process")
    print("  - only the demo provider is reachable")
    print("  - prompts go to a public third-party service and may be logged")
    print("Overridden for this process only: " + ", ".join(FORCED_ENV))


def build_parser() -> argparse.ArgumentParser:
    """Describe the launcher for ``freeproxy-help`` without starting anything."""
    parser = argparse.ArgumentParser(
        prog="freeproxy-demo",
        description=(
            "Start FreeProxyAPI in demo mode: loopback only, anonymous clients, "
            "5 requests per UTC day, only the demo provider."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"freeproxy-demo {__version__}",
    )
    return parser


def _run() -> int:
    """Prepare the checkout and start the demo gateway; return an exit code."""
    make_output_robust()
    root: Path | None = None
    try:
        root = _checkout_root()
        env_path = root / ".env"
        if os.path.lexists(env_path) and not env_path.is_file():
            raise DemoError(
                "Cannot read .env: it is not a regular file.",
                "Move it away or replace it with a normal .env file.",
            )
        env_values = _load_env(root / ".env")
        if _demo_is_disabled(env_values):
            print(
                "Demo mode is disabled in .env: FP_DEMO_PROVIDER is set to something "
                "other than 1/true/yes/on/t/y. Change or remove FP_DEMO_PROVIDER to "
                "use this launcher.",
                file=sys.stderr,
            )
            return 1

        install_demo_config(root)
        _print_notice()

        child_env = dict(os.environ)
        child_env.update(FORCED_ENV)
        child_env.pop("FP_DEMO_WRAPPED", None)
        exit_code = subprocess.call([sys.executable, "-m", "freeproxy"], env=child_env, cwd=root)
        if exit_code != 0:
            _print_restore_hint(root)
        return exit_code
    except KeyboardInterrupt:
        print("demo interrupted.", file=sys.stderr)
        if root is not None:
            _print_restore_hint(root)
        return 130
    except DemoError as exc:
        print(exc.message, file=sys.stderr)
        if exc.hint:
            print(f"hint: {exc.hint}", file=sys.stderr)
        return 1
    except ConfigurationError as exc:
        print(f"cannot load .env: {exc}", file=sys.stderr)
        print(f"hint: {IO_HINT}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        print(f"cannot prepare the demo ({type(exc).__name__}: {exc}).", file=sys.stderr)
        print(f"hint: {IO_HINT}", file=sys.stderr)
        return 1


def main() -> int:
    """Legacy entry point kept for callers/tests that invoke it directly."""
    return _run()


def cli(argv: Sequence[str] | None = None) -> None:
    """Console entry point: parse argv, then run the demo launcher.

    ``--help``/``--version`` exit inside argparse before the checkout lookup,
    config install or child process can run.
    """
    make_output_robust()
    build_parser().parse_args(argv)
    raise SystemExit(_run())


if __name__ == "__main__":
    cli()
