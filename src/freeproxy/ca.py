"""Download and validate the Russian Trusted CA chain used by GigaChat.

GigaChat serves TLS with the Russian Trusted Root CA and Sub CA, which are not
part of the default Python trust store. This command downloads both public
certificates, validates them with :mod:`ssl`, writes an atomic PEM bundle and
prints the ``GIGA_CA_BUNDLE`` line for the environment.

The landing site at ``gu-st.ru`` presents the very chain that is missing from
the default store, so the bootstrap download may need one unverified retry.
That fallback is limited to certificate-verification failures on these two
URLs; every other request and the whole rest of the project keep verification
enabled. The downloaded files are then validated locally before they are used.
"""

from __future__ import annotations

import argparse
import math
import os
import ssl
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from .cli_io import (
    JsonErrorArgumentParser,
    emit_json_error,
    json_dumps,
    make_output_robust,
)
from .config import resolve_giga_env

ROOT_URL = "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt"
SUB_URL = "https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt"

ROOT_NAME = "russian_trusted_root_ca.pem"
SUB_NAME = "russian_trusted_sub_ca.pem"
BUNDLE_NAME = "giga-ca-bundle.pem"

DEFAULT_DIR = Path("secrets") / "certs"
DEFAULT_TIMEOUT = 20.0

DOTENV_NAME = ".env"
# Never delete credential stores or environment/auth files through this command.
PROTECTED_NAMES = frozenset(
    {
        DOTENV_NAME,
        "tokens.json",
        "tokens.sqlite",
        "upstream.env",
        "deepseek-auth.json",
    }
)

ClientFactory = Callable[[float, bool], httpx.Client]
Warn = Callable[[str], None]


class CAError(Exception):
    """A user-facing CA install/check failure."""


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    path: Path
    size: int | None = None
    error: str | None = None

    def as_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "path": str(self.path),
            "size": self.size,
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass
class InstallResult:
    root: Path
    sub: Path
    bundle: Path
    backups: list[tuple[Path, Path]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class RemoveResult:
    """Outcome of a CA removal; paths only, never certificate contents."""

    dry_run: bool
    bundle: Path
    removed: list[Path] = field(default_factory=list)
    missing: list[Path] = field(default_factory=list)
    root: Path | None = None
    sub: Path | None = None
    # Planned targets for a dry run. ``as_json`` includes them as
    # ``would_remove`` only when ``dry_run`` is true, keeping the removal JSON
    # shape {ok, dry_run, bundle, removed, missing, root, sub} unchanged.
    would_remove: list[Path] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "dry_run": self.dry_run,
            "bundle": str(self.bundle),
            "removed": [str(path) for path in self.removed],
            "missing": [str(path) for path in self.missing],
            "root": str(self.root) if self.root is not None else None,
            "sub": str(self.sub) if self.sub is not None else None,
        }
        if self.dry_run:
            payload["would_remove"] = [str(path) for path in self.would_remove]
        return payload


def _warn(message: str) -> None:
    print(f"freeproxy-ca: warning: {message}", file=sys.stderr)


def _describe(exc: BaseException, limit: int = 200) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _is_certificate_error(exc: BaseException) -> bool:
    """Return True only for TLS certificate-verification failures."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        lowered = str(current).lower()
        if "certificate_verify_failed" in lowered or "certificate verify failed" in lowered:
            return True
        current = current.__cause__ or current.__context__
    return False


def _new_client(timeout: float, verify: bool = True) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        trust_env=False,
        verify=verify,
    )


def _fetch(
    url: str,
    *,
    timeout: float,
    verify: bool,
    client_factory: ClientFactory,
) -> bytes:
    with client_factory(timeout, verify) as client:
        response = client.get(url)
    if not 200 <= response.status_code < 300:
        raise CAError(f"GET {url} -> HTTP {response.status_code}.")
    if not response.content:
        raise CAError(f"GET {url} returned an empty body.")
    return response.content


def download_certificate(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    client_factory: ClientFactory | None = None,
    warn: Warn | None = None,
) -> bytes:
    """Download one certificate, retrying unverified only on a TLS trust error."""
    factory = client_factory or _new_client
    try:
        return _fetch(url, timeout=timeout, verify=True, client_factory=factory)
    except CAError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        if not _is_certificate_error(exc):
            raise CAError(f"cannot download {url}: {_describe(exc)}") from None

    (warn or _warn)(
        f"certificate verification failed for {url}; retrying the download with "
        "an UNVERIFIED connection because gu-st.ru presents the chain that is "
        "missing from the default trust store. The downloaded PEM is validated "
        "locally before it is written."
    )
    try:
        return _fetch(url, timeout=timeout, verify=False, client_factory=factory)
    except CAError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise CAError(
            f"cannot download {url} even without certificate verification: {_describe(exc)}"
        ) from None


def _normalise_pem(data: bytes, label: str) -> bytes:
    try:
        data.decode("ascii")
    except UnicodeDecodeError:
        raise CAError(f"{label} download is not PEM text (binary DER is not supported).") from None
    text = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").strip()
    if not text:
        raise CAError(f"{label} download is empty.")
    if b"-----BEGIN CERTIFICATE-----" not in text:
        raise CAError(f"{label} download is not a PEM certificate.")
    return text + b"\n"


def _validate_pems(entries: Mapping[str, bytes]) -> None:
    """Load every PEM with ssl before anything is written to the target dir."""
    with tempfile.TemporaryDirectory(prefix="freeproxy-ca-validate-") as tmp:
        for label, data in entries.items():
            candidate = Path(tmp) / f"{label}.pem"
            candidate.write_bytes(data)
            try:
                ssl.create_default_context(cafile=str(candidate))
            except (OSError, ssl.SSLError, ValueError) as exc:
                raise CAError(f"{label} is not a valid PEM certificate: {_describe(exc)}") from None


def _backup(path: Path) -> Path:
    """Back up ``path`` without following a symlink or an existing ``.bak-*`` link.

    Delegating to :func:`freeproxy.setup.backup.backup_file` keeps the same
    ``<name>.bak-YYYYmmdd-HHMMSS[-N]`` naming while storing a symlink as a link
    (including dangling links) and creating backups exclusively.
    """
    from .setup.backup import backup_file

    backup = backup_file(path)
    if backup is None:
        raise CAError(f"cannot back up {path}: it no longer exists.")
    return backup


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()
        raise


def _gigachat_bundle(env: Mapping[str, str], env_file: Mapping[str, str] | None = None) -> str:
    """Canonical GIGA_CA_BUNDLE or its FP_GIGA_CA_BUNDLE alias."""
    return resolve_giga_env(env, "GIGA_CA_BUNDLE", env_file) or ""


def resolve_install_dir(
    *,
    directory: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    env_file: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Pick the target directory: --dir, then GIGA_CA_BUNDLE parent, then CWD.

    ``FP_GIGA_CA_BUNDLE`` is accepted as an alias for ``GIGA_CA_BUNDLE``.
    Process environment wins over *env_file*.
    """
    if directory is not None:
        return Path(directory).expanduser()
    values = env if env is not None else os.environ
    bundle = _gigachat_bundle(values, env_file)
    if bundle:
        return Path(bundle).expanduser().parent
    return (cwd if cwd is not None else Path.cwd()) / DEFAULT_DIR


def resolve_bundle_path(
    *,
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    env_file: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Pick the bundle to check: --path, then GIGA_CA_BUNDLE, then the default dir."""
    if path is not None:
        return Path(path).expanduser()
    values = env if env is not None else os.environ
    configured = _gigachat_bundle(values, env_file)
    if configured:
        return Path(configured).expanduser()
    return resolve_install_dir(env=values, env_file=env_file, cwd=cwd) / BUNDLE_NAME


def _dotenv_bundle(directory: Path) -> str:
    """Return ``GIGA_CA_BUNDLE`` (or its alias) from ``directory/.env``."""
    env_path = directory / DOTENV_NAME
    if not env_path.is_file():
        return ""
    try:
        values = dotenv_values(env_path)
    except (OSError, UnicodeDecodeError):
        return ""
    env_values = {str(key): str(value) for key, value in values.items() if value is not None}
    # ``env_values`` is a dotenv source: a blank canonical line must not hide
    # its populated FP_GIGA_CA_BUNDLE alias.
    return resolve_giga_env({}, "GIGA_CA_BUNDLE", env_values) or ""


def _env_with_dotenv(
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> tuple[Path, dict[str, str]]:
    """Return ``(base, merged env)`` with ``GIGA_CA_BUNDLE`` from ``base/.env``.

    Only that one key is read from ``.env``. A relative value resolves against
    ``base`` (the process CWD by default) and wins over the process environment,
    unlike ``_load_env``.
    """
    base = (cwd if cwd is not None else Path.cwd()).expanduser()
    values = dict(env if env is not None else os.environ)
    configured = _dotenv_bundle(base)
    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        values["GIGA_CA_BUNDLE"] = str(candidate)
    return base, values


def resolve_remove_path(
    *,
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> Path:
    """Pick the bundle to remove: --path, then .env, then process env, then default."""
    if path is not None:
        return resolve_bundle_path(path=path)
    base, values = _env_with_dotenv(env=env, cwd=cwd)
    return resolve_bundle_path(env=values, cwd=base)


def _is_protected_file(path: Path) -> bool:
    names = {path.name.lower()}
    with suppress(OSError):
        names.add(path.resolve(strict=False).name.lower())
    for name in names:
        if name in PROTECTED_NAMES:
            return True
        if name.endswith("-auth.json") or name == "tokens.sqlite":
            return True
        if name.endswith(".sqlite") and "token" in name:
            return True
    return False


def _ensure_removable(path: Path) -> None:
    if path.is_dir():
        raise CAError(f"refusing to remove a directory: {path}")
    if _is_protected_file(path):
        raise CAError(f"refusing to remove a protected credential file: {path}")


def _removal_targets(bundle: Path, include_ca: bool) -> list[Path]:
    targets = [bundle]
    if include_ca:
        targets.append(bundle.parent / ROOT_NAME)
        targets.append(bundle.parent / SUB_NAME)
    return targets


def remove_ca(
    path: str | Path,
    *,
    include_ca: bool = False,
    dry_run: bool = False,
) -> RemoveResult:
    """Remove the CA bundle (and optionally root/sub) after safety checks.

    Directories, credential stores and auth files are always refused. Missing
    targets are reported, not treated as errors, so the command is idempotent.
    """
    bundle = Path(path).expanduser()
    targets = _removal_targets(bundle, include_ca)
    # Validate every target before deleting anything so --all is all-or-nothing.
    for target in targets:
        _ensure_removable(target)

    result = RemoveResult(
        dry_run=dry_run,
        bundle=bundle,
        root=bundle.parent / ROOT_NAME if include_ca else None,
        sub=bundle.parent / SUB_NAME if include_ca else None,
    )
    for target in targets:
        if not (target.is_symlink() or target.is_file()):
            result.missing.append(target)
            continue
        if dry_run:
            result.would_remove.append(target)
            continue
        try:
            target.unlink()
        except OSError as exc:
            raise CAError(f"cannot remove {target}: {_describe(exc)}") from None
        result.removed.append(target)
    return result


def install(
    target_dir: Path,
    *,
    force: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    client_factory: ClientFactory | None = None,
    warn: Warn | None = None,
) -> InstallResult:
    """Download, validate and write root/sub/bundle; never partially overwrite."""
    target_dir = target_dir.expanduser()
    root_path = target_dir / ROOT_NAME
    sub_path = target_dir / SUB_NAME
    bundle_path = target_dir / BUNDLE_NAME
    targets = (root_path, sub_path, bundle_path)

    # ``lexists`` treats a dangling symlink as an existing target, so it is
    # refused without ``--force`` and backed up as a link under ``--force``.
    existing = [path for path in targets if os.path.lexists(path)]
    if existing and not force:
        listed = "\n".join(f"  {path}" for path in existing)
        raise CAError(
            "CA file(s) already exist; refusing to overwrite without --force:\n"
            f"{listed}\nRe-run with --force to back them up and replace them."
        )

    warnings: list[str] = []

    def record(message: str) -> None:
        warnings.append(message)
        (warn or _warn)(message)

    root_pem = _normalise_pem(
        download_certificate(
            ROOT_URL,
            timeout=timeout,
            client_factory=client_factory,
            warn=record,
        ),
        "root CA",
    )
    sub_pem = _normalise_pem(
        download_certificate(
            SUB_URL,
            timeout=timeout,
            client_factory=client_factory,
            warn=record,
        ),
        "sub CA",
    )
    bundle_pem = root_pem.rstrip(b"\n") + b"\n" + sub_pem.rstrip(b"\n") + b"\n"

    # Validate all three before touching the target directory.
    _validate_pems({"root CA": root_pem, "sub CA": sub_pem, "CA bundle": bundle_pem})

    backups: list[tuple[Path, Path]] = []
    for path in existing:
        backups.append((path, _backup(path)))

    _atomic_write(root_path, root_pem)
    _atomic_write(sub_path, sub_pem)
    _atomic_write(bundle_path, bundle_pem)
    return InstallResult(
        root=root_path,
        sub=sub_path,
        bundle=bundle_path,
        backups=backups,
        warnings=warnings,
    )


def check_bundle(path: Path) -> CheckResult:
    if not path.is_file():
        return CheckResult(False, path, None, f"CA bundle not found: {path}")
    try:
        size = path.stat().st_size
    except OSError as exc:
        return CheckResult(False, path, None, f"cannot stat {path}: {_describe(exc)}")
    if size == 0:
        return CheckResult(False, path, size, f"CA bundle is empty: {path}")
    try:
        ssl.create_default_context(cafile=str(path))
    except (OSError, ssl.SSLError, ValueError) as exc:
        return CheckResult(
            False,
            path,
            size,
            f"CA bundle is not loadable: {path} ({_describe(exc)})",
        )
    return CheckResult(True, path, size, None)


def _positive_timeout(value: str) -> float:
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a number of seconds") from None
    if not math.isfinite(timeout):
        raise argparse.ArgumentTypeError("timeout must be a finite number")
    if timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return timeout


def _install_command(args: argparse.Namespace) -> int:
    _, values = _env_with_dotenv()
    target_dir = resolve_install_dir(directory=args.dir, env=values)
    try:
        result = install(target_dir, force=args.force, timeout=args.timeout)
    except CAError as exc:
        if getattr(args, "json", False):
            return emit_json_error(str(exc), code=1)
        print(f"freeproxy-ca: error: {exc}", file=sys.stderr)
        return 1
    except (OSError, UnicodeError) as exc:
        message = f"cannot write to {target_dir}: {_describe(exc)}"
        if getattr(args, "json", False):
            return emit_json_error(message, code=1)
        print(f"freeproxy-ca: error: {message}", file=sys.stderr)
        return 1

    root = result.root.resolve()
    sub = result.sub.resolve()
    bundle = result.bundle.resolve()
    lines = [
        "FreeProxyAPI CA bundle",
        f"  root    {root}",
        f"  sub     {sub}",
        f"  bundle  {bundle}",
    ]
    for original, backup in result.backups:
        lines.append(f"  backup  {original} -> {backup}")
    lines.append(f"GIGA_CA_BUNDLE={bundle}")
    print("\n".join(lines))
    return 0


def _check_command(args: argparse.Namespace) -> int:
    _, values = _env_with_dotenv()
    path = resolve_bundle_path(path=args.path, env=values)
    result = check_bundle(path)
    if args.json:
        if result.ok:
            print(json_dumps(result.as_json()))
        else:
            return emit_json_error(result.error or "CA bundle check failed", code=1)
    elif result.ok:
        print(f"CA bundle OK: {result.path} ({result.size} bytes)")
    else:
        print(f"CA bundle ERROR: {result.error}", file=sys.stderr)
    return 0 if result.ok else 1


def _render_remove(result: RemoveResult, *, preview: bool = False) -> str:
    if preview:
        heading = "FreeProxyAPI CA removal (plan)"
    elif result.dry_run:
        heading = "FreeProxyAPI CA removal (dry-run)"
    else:
        heading = "FreeProxyAPI CA removal"
    lines = [heading]
    entries: list[tuple[str, Path]] = [("bundle", result.bundle)]
    if result.root is not None:
        entries.append(("root", result.root))
    if result.sub is not None:
        entries.append(("sub", result.sub))
    planned = result.dry_run or preview
    removed = result.would_remove if planned else result.removed
    for label, path in entries:
        if path in removed:
            status = "would remove" if planned else "removed"
        elif path in result.missing:
            status = "not found"
        else:
            status = "not removed"
        lines.append(f"  {label:<6}  {path}  {status}")
    return "\n".join(lines)


def _confirm_removal() -> bool:
    if sys.stdin is None:
        return False
    print("Remove the listed CA file(s)? [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        answer = sys.stdin.readline()
    except (OSError, KeyboardInterrupt):
        return False
    return answer.strip().lower() in {"y", "yes"}


def _remove_command(args: argparse.Namespace) -> int:
    bundle = resolve_remove_path(path=args.path)
    try:
        plan = remove_ca(bundle, include_ca=args.all, dry_run=True)
    except CAError as exc:
        if args.json:
            return emit_json_error(str(exc), code=1)
        print(f"freeproxy-ca: error: {exc}", file=sys.stderr)
        return 1

    if not args.json and (args.dry_run or not args.yes):
        print(_render_remove(plan, preview=not args.dry_run))
    if args.dry_run:
        if args.json:
            print(json_dumps(plan.as_json()))
        return 0

    if not args.yes and plan.would_remove and not _confirm_removal():
        print("freeproxy-ca: aborted; nothing changed", file=sys.stderr)
        return 0

    try:
        result = remove_ca(bundle, include_ca=args.all, dry_run=False)
    except CAError as exc:
        if args.json:
            return emit_json_error(str(exc), code=1)
        print(f"freeproxy-ca: error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json_dumps(result.as_json()))
    elif args.yes:
        print(_render_remove(result))
    else:
        print(f"freeproxy-ca: removed {len(result.removed)} CA file(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = JsonErrorArgumentParser(
        prog="freeproxy-ca",
        description="Install and validate the Russian Trusted CA bundle for GigaChat.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    install_parser = subparsers.add_parser(
        "install",
        help="download the Russian Trusted CA chain and build a PEM bundle",
    )
    install_parser.add_argument(
        "--dir",
        help=f"target directory (default: {DEFAULT_DIR.as_posix()} or GIGA_CA_BUNDLE parent)",
    )
    install_parser.add_argument(
        "--force",
        action="store_true",
        help="back up and replace existing CA files",
    )
    install_parser.add_argument(
        "--timeout",
        type=_positive_timeout,
        default=DEFAULT_TIMEOUT,
        help=f"per-request download timeout in seconds (default: {DEFAULT_TIMEOUT:g})",
    )

    check_parser = subparsers.add_parser("check", help="validate an existing CA bundle")
    check_parser.add_argument(
        "--path",
        help="bundle path (default: .env GIGA_CA_BUNDLE, then env, "
        "then secrets/certs/giga-ca-bundle.pem)",
    )
    check_parser.add_argument("--json", action="store_true", help="machine-readable output")

    remove_parser = subparsers.add_parser(
        "remove", help="remove CA files after explicit confirmation"
    )
    remove_parser.add_argument(
        "--path",
        help="bundle path (default: .env GIGA_CA_BUNDLE, then env, "
        "then secrets/certs/giga-ca-bundle.pem)",
    )
    remove_parser.add_argument(
        "--all",
        action="store_true",
        help=f"also remove {ROOT_NAME} and {SUB_NAME} in the bundle directory",
    )
    remove_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be removed and change nothing",
    )
    remove_parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    remove_parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "remove" and args.json and not (args.yes or args.dry_run):
        parser.error("--json requires --yes or --dry-run for remove")
    if args.command == "install":
        return _install_command(args)
    if args.command == "remove":
        return _remove_command(args)
    return _check_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
