"""Encrypted export/import of saved browser auth data.

The archive is a single versioned binary file:

* 7 magic bytes ``FPVAULT`` plus one version byte;
* a 4-byte big-endian header length and the cleartext header (scrypt
  parameters, random salt, AES-GCM nonce — no provider data);
* AES-256-GCM ciphertext of a ZIP payload;
* the 16-byte GCM authentication tag.

The ZIP payload contains ``vault.json`` (authenticated metadata: creation
time, app version, providers, entry paths and sizes) plus ``tokens/<provider>
.json``, ``browser/<provider>/...`` and ``exports/<provider>/...`` entries.
Provider data therefore only exists inside the ciphertext. Encryption and
decryption stream through temporary files so a large Chrome profile is never
loaded into memory.
"""

from __future__ import annotations

import base64
import errno
import json
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import time
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from getpass import getpass
from pathlib import Path
from typing import Any, BinaryIO

from Crypto.Cipher import AES
from Crypto.Protocol.KDF import scrypt

from .. import __version__
from .fslinks import chmod_no_follow, ensure_private_dir
from .fslinks import is_link_like as _is_link_like
from .paths import AuthPaths, is_secrets_root
from .store import AuthStoreError, TokenStore, secure_write

ARCHIVE_MAGIC = b"FPVAULT"
ARCHIVE_VERSION = 1
MANIFEST_NAME = "vault.json"
MANIFEST_FORMAT = "freeproxy-auth-vault"
EXPORTABLE_PROVIDERS: tuple[str, ...] = ("deepseek", "qwen", "glm", "yandex")
PROFILE_PROVIDER_CHOICES: tuple[str, ...] = (*EXPORTABLE_PROVIDERS, "giga", "all")
PASSPHRASE_ENV = "FP_AUTH_PASSPHRASE"
MIN_PASSPHRASE_LENGTH = 12

SCRYPT_N = 2**17
SCRYPT_R = 8
SCRYPT_P = 1
KEY_LEN = 32
SALT_BYTES = 16
NONCE_BYTES = 12
TAG_BYTES = 16
CHUNK_SIZE = 64 * 1024
MAX_HEADER_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 100_000
MAX_TOTAL_UNCOMPRESSED_BYTES = 4 * 1024**3
EXPORT_STAGING_PREFIX = ".vault-export-"
IMPORT_STAGING_PREFIX = ".vault-import-"

SKIP_NAMES: frozenset[str] = frozenset(
    {
        "Cache",
        "Code Cache",
        "GPUCache",
        "ShaderCache",
        "GrShaderCache",
        "DawnCache",
        "GraphiteDawnCache",
        "Media Cache",
        "SingletonLock",
        "lockfile",
        "DevToolsActivePort",
    }
)

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
)

GIGA_MESSAGE = (
    "giga has no exportable browser profile: GigaChat credentials live in .env, "
    "not in secrets/tokens.json"
)

_PROTECTED_OUTPUT_NAMES: frozenset[str] = frozenset(
    {
        ".env",
        "tokens.json",
        "tokens.sqlite",
        "upstream.env",
        "deepseek-auth.json",
        "providers.local.json",
        "auth_token.txt",
        "token.txt",
        "cookies.json",
        "baxia.json",
    }
)
_BACKUP_SUFFIX_RE = re.compile(r"\.bak-.*$", re.IGNORECASE)


class VaultError(RuntimeError):
    """An archive cannot be created, validated or restored."""


class VaultAuthError(VaultError):
    """Wrong passphrase or a tampered/corrupted archive."""


@dataclass(frozen=True)
class ArchiveEntry:
    path: str
    size: int
    kind: str


@dataclass(frozen=True)
class ExportResult:
    archive: Path
    providers: tuple[str, ...]
    entries: int
    skipped: int = 0


@dataclass
class ImportResult:
    providers: tuple[str, ...] = ()
    profiles: list[Path] = field(default_factory=list)
    exports: list[Path] = field(default_factory=list)
    token_providers: tuple[str, ...] = ()
    backups: list[Path] = field(default_factory=list)


def resolve_passphrase(
    *,
    confirm: bool,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Read the passphrase from ``FP_AUTH_PASSPHRASE`` or a hidden prompt."""
    env = os.environ if environ is None else environ
    value = env.get(PASSPHRASE_ENV) or ""
    if value:
        if len(value) < MIN_PASSPHRASE_LENGTH:
            raise VaultError(
                f"{PASSPHRASE_ENV} must be at least {MIN_PASSPHRASE_LENGTH} characters"
            )
        return value

    try:
        first = getpass(f"Vault passphrase (min {MIN_PASSPHRASE_LENGTH} chars): ")
    except (EOFError, OSError) as exc:
        raise VaultError(
            f"cannot read passphrase; set {PASSPHRASE_ENV} for non-interactive use"
        ) from exc
    if len(first) < MIN_PASSPHRASE_LENGTH:
        raise VaultError(f"Passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters")
    if not confirm:
        return first
    try:
        second = getpass("Confirm vault passphrase: ")
    except (EOFError, OSError) as exc:
        raise VaultError(
            f"cannot read passphrase; set {PASSPHRASE_ENV} for non-interactive use"
        ) from exc
    if first != second:
        raise VaultError("Passphrases do not match")
    return first


def _check_passphrase(passphrase: str) -> None:
    if len(passphrase) < MIN_PASSPHRASE_LENGTH:
        raise VaultError(f"Passphrase must be at least {MIN_PASSPHRASE_LENGTH} characters")


def _ensure_private_dir(path: Path) -> None:
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True)
    if not existed or is_secrets_root(path):
        chmod_no_follow(path, 0o700)


def _chmod_private_file(path: Path) -> None:
    with suppress(OSError):
        os.chmod(path, 0o600)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _provider_message(provider: str) -> str:
    return f"unknown provider '{provider}'; choose one of: {', '.join(PROFILE_PROVIDER_CHOICES)}"


def _normalize_provider_name(provider: str) -> str:
    if provider == "giga":
        raise VaultError(GIGA_MESSAGE)
    if provider not in EXPORTABLE_PROVIDERS:
        raise VaultError(_provider_message(provider))
    return provider


def _is_real_directory(path: Path) -> bool:
    return path.is_dir() and not _is_link_like(path)


def _is_safe_provider_dir(target: Path, root: Path) -> bool:
    return _is_real_directory(target) and _is_within(target, root)


def _ensure_configured_roots(paths: AuthPaths) -> None:
    """Refuse to export/import through a symlinked or junctioned root."""
    for root, label in (
        (paths.browser_dir, "browser directory"),
        (paths.export_dir, "export directory"),
        (paths.store.parent, "auth directory"),
    ):
        if _is_link_like(root):
            raise VaultError(
                f"configured {label} is a symlink or junction: {root}; "
                "replace it with a real directory"
            )


def _provider_has_data(paths: AuthPaths, store: TokenStore, provider: str) -> bool:
    if store.provider(provider):
        return True
    return _is_safe_provider_dir(
        paths.browser_profile(provider), paths.browser_dir
    ) or _is_safe_provider_dir(paths.export_dir_for(provider), paths.export_dir)


def _selected_for_export(
    paths: AuthPaths,
    store: TokenStore,
    providers: str | Iterable[str],
) -> tuple[str, ...]:
    _ensure_configured_roots(paths)
    if isinstance(providers, str):
        if providers == "all":
            selected = tuple(
                item for item in EXPORTABLE_PROVIDERS if _provider_has_data(paths, store, item)
            )
            if not selected:
                raise VaultError(
                    "no exportable auth data found; run `freeproxy-auth login ...` first"
                )
            return selected
        provider = _normalize_provider_name(providers)
        if not _provider_has_data(paths, store, provider):
            raise VaultError(
                f"no exportable auth data for '{provider}'; run `freeproxy-auth login {provider}` first"
            )
        return (provider,)

    requested = tuple(providers)
    if not requested:
        raise VaultError("no providers selected")
    for item in requested:
        _normalize_provider_name(item)
        if not _provider_has_data(paths, store, item):
            raise VaultError(
                f"no exportable auth data for '{item}'; run `freeproxy-auth login {item}` first"
            )
    return tuple(dict.fromkeys(requested))


def _iter_profile_files(root: Path, prefix: str) -> Iterable[tuple[str, Path]]:
    if not _is_real_directory(root):
        return
    for current, dirs, files in os.walk(root):
        current_path = Path(current)
        dirs[:] = sorted(
            item
            for item in dirs
            if item not in SKIP_NAMES and not _is_link_like(current_path / item)
        )
        for name in sorted(files):
            if name in SKIP_NAMES:
                continue
            file_path = current_path / name
            if _is_link_like(file_path) or not file_path.is_file():
                continue
            try:
                relative = file_path.relative_to(root).as_posix()
            except ValueError:
                continue
            yield f"{prefix}/{relative}", file_path


def _accept_export_name(name: str, seen: set[str]) -> bool:
    folded = name.casefold()
    if folded in seen:
        return False
    try:
        _validate_member_path(name)
    except VaultError:
        return False
    seen.add(folded)
    return True


def _write_zip(
    zip_path: Path,
    paths: AuthPaths,
    store: TokenStore,
    providers: tuple[str, ...],
) -> tuple[list[ArchiveEntry], int]:
    provider_data = store.load()["providers"]
    entries: list[ArchiveEntry] = []
    skipped = 0
    seen: set[str] = set()
    total_size = 0

    def _append(entry: ArchiveEntry) -> None:
        nonlocal total_size
        if len(entries) >= MAX_ENTRIES:
            raise VaultError(f"export contains too many entries (limit {MAX_ENTRIES})")
        total_size += entry.size
        if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise VaultError(
                "export payload exceeds the uncompressed size limit "
                f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
            )
        entries.append(entry)

    with zipfile.ZipFile(
        zip_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
    ) as archive:
        for provider in providers:
            token_entry = provider_data.get(provider)
            if isinstance(token_entry, dict) and token_entry:
                name = f"tokens/{provider}.json"
                if _accept_export_name(name, seen):
                    try:
                        payload = (
                            json.dumps(
                                token_entry,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                sort_keys=True,
                            )
                            + "\n"
                        )
                    except (TypeError, ValueError, RecursionError) as exc:
                        raise VaultError(
                            f"cannot serialize token entry for '{provider}': "
                            f"{exc.__class__.__name__}"
                        ) from exc
                    try:
                        archive.writestr(name, payload)
                    except (OSError, ValueError, RuntimeError) as exc:
                        raise VaultError(f"cannot add archive entry: {name}") from exc
                    _append(ArchiveEntry(name, archive.getinfo(name).file_size, "tokens"))
                else:
                    skipped += 1

            profile = paths.browser_profile(provider)
            if _is_safe_provider_dir(profile, paths.browser_dir):
                for name, source in _iter_profile_files(profile, f"browser/{provider}"):
                    if not _accept_export_name(name, seen):
                        skipped += 1
                        continue
                    try:
                        archive.write(source, name)
                    except (OSError, ValueError, RuntimeError) as exc:
                        raise VaultError(
                            f"cannot add archive entry: {name} ({exc.__class__.__name__})"
                        ) from exc
                    _append(ArchiveEntry(name, archive.getinfo(name).file_size, "browser"))
            elif _is_link_like(profile):
                print(
                    f"WARNING: skipping browser profile that is a symlink or junction: {profile}",
                    file=sys.stderr,
                )

            exports = paths.export_dir_for(provider)
            if _is_safe_provider_dir(exports, paths.export_dir):
                for name, source in _iter_profile_files(exports, f"exports/{provider}"):
                    if not _accept_export_name(name, seen):
                        skipped += 1
                        continue
                    try:
                        archive.write(source, name)
                    except (OSError, ValueError, RuntimeError) as exc:
                        raise VaultError(
                            f"cannot add archive entry: {name} ({exc.__class__.__name__})"
                        ) from exc
                    _append(ArchiveEntry(name, archive.getinfo(name).file_size, "exports"))
            elif _is_link_like(exports):
                print(
                    f"WARNING: skipping export directory that is a symlink or junction: {exports}",
                    file=sys.stderr,
                )

        manifest = {
            "format": MANIFEST_FORMAT,
            "version": ARCHIVE_VERSION,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "app_version": __version__,
            "providers": list(providers),
            "entries": [
                {"path": entry.path, "size": entry.size, "kind": entry.kind} for entry in entries
            ],
        }
        try:
            manifest_bytes = json.dumps(
                manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            raise VaultError(
                f"cannot serialize archive manifest: {exc.__class__.__name__}"
            ) from exc
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise VaultError(
                f"archive manifest exceeds the size limit ({MAX_MANIFEST_BYTES} bytes)"
            )
        try:
            archive.writestr(MANIFEST_NAME, manifest_bytes)
        except (OSError, ValueError, RuntimeError) as exc:
            raise VaultError("cannot add archive manifest") from exc
    return entries, skipped


def _encode_header(
    salt: bytes,
    nonce: bytes,
    *,
    n: int,
    r: int,
    p: int,
    dklen: int,
) -> bytes:
    header = {
        "format": MANIFEST_FORMAT,
        "version": ARCHIVE_VERSION,
        "kdf": {
            "name": "scrypt",
            "n": n,
            "r": r,
            "p": p,
            "dklen": dklen,
            "salt": base64.b64encode(salt).decode("ascii"),
        },
        "cipher": {
            "name": "AES-256-GCM",
            "nonce": base64.b64encode(nonce).decode("ascii"),
        },
    }
    return json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _derive_key(passphrase: str, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
    return scrypt(passphrase.encode("utf-8"), salt, dklen, n, r, p)


def _encrypt_zip(
    zip_path: Path,
    out_path: Path,
    passphrase: str,
    *,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
    dklen: int = KEY_LEN,
) -> None:
    _check_passphrase(passphrase)
    salt = os.urandom(SALT_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    header = _encode_header(salt, nonce, n=n, r=r, p=p, dklen=dklen)
    key = _derive_key(passphrase, salt, n, r, p, dklen)
    prefix = (
        ARCHIVE_MAGIC + struct.pack(">B", ARCHIVE_VERSION) + struct.pack(">I", len(header)) + header
    )

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".vault", dir=out_path.parent
    )
    try:
        with os.fdopen(fd, "wb") as dst, zip_path.open("rb") as src:
            dst.write(prefix)
            cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
            cipher.update(prefix)
            while chunk := src.read(CHUNK_SIZE):
                dst.write(cipher.encrypt(chunk))
            dst.write(cipher.digest())
        _chmod_private_file(Path(tmp_name))
        os.replace(tmp_name, out_path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        except OSError as exc:
            reason = exc.strerror or exc.__class__.__name__
            print(
                f"WARNING: cannot remove encrypted temporary file {tmp_name}: {reason}",
                file=sys.stderr,
            )


def _unique_roots(roots: Iterable[Path]) -> tuple[Path, ...]:
    seen: set[Path] = set()
    unique: list[Path] = []
    for root in roots:
        try:
            key = root.resolve()
        except (OSError, RuntimeError, ValueError):
            key = root
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return tuple(unique)


def _normalized(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except (OSError, RuntimeError, ValueError) as exc:
        raise VaultError(f"cannot resolve path {path}: {exc.__class__.__name__}") from exc


def _check_output_target(paths: AuthPaths, target: Path) -> None:
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise VaultError(f"cannot resolve output path {target}: {exc.__class__.__name__}") from exc
    normalized = os.path.normcase(str(resolved))
    protected = {
        _normalized(paths.store),
        _normalized(paths.audit_log),
        _normalized(paths.upstream_env_path),
        _normalized(Path(".env")),
        _normalized(Path("config/providers.local.json")),
        _normalized(Path("deepseek-auth.json")),
    }
    if normalized in protected:
        raise VaultError(f"refusing to overwrite auth state with the archive: {target}")

    if ":" in resolved.name:
        raise VaultError(f"refusing to use an unsafe output file name: {target}")
    normalised_name = resolved.name.rstrip(" .")
    base_name = _BACKUP_SUFFIX_RE.sub("", normalised_name).casefold()
    if (
        base_name in _PROTECTED_OUTPUT_NAMES
        or base_name.startswith(".env.")
        or base_name.endswith("-auth.json")
        or base_name.endswith((".sqlite", ".sqlite3"))
    ):
        raise VaultError(f"refusing to overwrite a credential file: {target}")

    for repo in (paths.deepseek_repo, paths.qwen_repo, paths.glm_repo):
        if _is_within(resolved, repo):
            raise VaultError(
                f"output archive must be outside the provider checkout directories: {target}"
            )

    store_name = os.path.normcase(paths.store.name) + ".bak-"
    if os.path.normcase(str(resolved.parent)) == _normalized(
        paths.store.parent
    ) and os.path.normcase(resolved.name).startswith(store_name):
        raise VaultError(f"refusing to overwrite a token store backup: {target}")

    secrets_roots = _unique_roots([paths.secrets_dir, Path("secrets")])
    if any(_is_within(resolved, root) for root in secrets_roots):
        name = os.path.normcase(resolved.name)
        if name == "deepseek-auth.json" or name.endswith((".sqlite", ".sqlite3")):
            raise VaultError(f"refusing to overwrite a credential file: {target}")

    protected_dirs = _unique_roots(
        [
            paths.browser_dir,
            paths.export_dir,
            Path("secrets/browser"),
            Path("secrets/exports"),
        ]
    )
    for source in protected_dirs:
        if _is_within(resolved, source):
            raise VaultError(
                f"output archive must be outside the auth profile/export directories: {target}"
            )


def _cleanup_staging(path: Path) -> None:
    if _is_link_like(path):
        print(
            "WARNING: refusing to remove temporary vault directory that is a "
            f"symlink or junction: {path}",
            file=sys.stderr,
        )
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        print(
            f"WARNING: cannot remove temporary vault directory {path}: {reason}",
            file=sys.stderr,
        )


def _sweep_stale_staging(paths: AuthPaths) -> None:
    """Remove leftover plaintext staging directories from interrupted runs."""
    parent = paths.store.parent
    if not _is_real_directory(parent):
        return
    try:
        with os.scandir(parent) as iterator:
            names = [entry.name for entry in iterator]
    except OSError:
        return
    prefixes = (EXPORT_STAGING_PREFIX, IMPORT_STAGING_PREFIX)
    for name in names:
        if not name.startswith(prefixes):
            continue
        candidate = parent / name
        try:
            metadata = os.lstat(candidate)
        except OSError:
            continue
        if not stat.S_ISDIR(metadata.st_mode):
            continue
        if _is_link_like(candidate):
            continue
        _cleanup_staging(candidate)


def _new_staging(paths: AuthPaths, prefix: str) -> Path:
    parent = paths.store.parent
    _ensure_private_dir(parent)
    staging = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    ensure_private_dir(staging)
    return staging


def preflight_export(
    paths: AuthPaths,
    providers: str | Iterable[str],
    out: str | Path | None = None,
) -> tuple[str, ...]:
    """Validate export inputs before asking for a passphrase."""
    store = TokenStore(paths.store)
    try:
        selected = _selected_for_export(paths, store, providers)
    except AuthStoreError as exc:
        raise VaultError(str(exc)) from exc
    if out is not None:
        _check_output_target(paths, Path(out).expanduser())
    _sweep_stale_staging(paths)
    return selected


def preflight_import(
    paths: AuthPaths,
    source: str | Path,
    providers: str | Iterable[str] | None = None,
) -> None:
    """Validate archive existence and provider names before prompting."""
    archive_path = Path(source).expanduser()
    if not archive_path.is_file():
        raise VaultError(f"archive not found: {archive_path}")
    _ensure_configured_roots(paths)
    if providers is not None:
        items = (providers,) if isinstance(providers, str) else tuple(providers)
        for item in items:
            if item != "all":
                _normalize_provider_name(item)
    _sweep_stale_staging(paths)


def export_archive(
    paths: AuthPaths,
    providers: str | Iterable[str],
    out: str | Path,
    passphrase: str,
) -> ExportResult:
    """Write an encrypted archive for *providers* to *out*."""
    _check_passphrase(passphrase)
    store = TokenStore(paths.store)
    try:
        selected = _selected_for_export(paths, store, providers)
    except AuthStoreError as exc:
        raise VaultError(str(exc)) from exc
    target = Path(out).expanduser()
    _check_output_target(paths, target)
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)

    _sweep_stale_staging(paths)
    staging = _new_staging(paths, EXPORT_STAGING_PREFIX)
    zip_path = staging / "payload.zip"
    try:
        try:
            entries, skipped = _write_zip(zip_path, paths, store, selected)
        except AuthStoreError as exc:
            raise VaultError(str(exc)) from exc
        _encrypt_zip(zip_path, target, passphrase)
    finally:
        _cleanup_staging(staging)
    return ExportResult(
        archive=target,
        providers=selected,
        entries=len(entries),
        skipped=skipped,
    )


def _read_exact(handle: BinaryIO, length: int) -> bytes:
    data = handle.read(length)
    if len(data) != length:
        raise VaultError("archive is truncated or corrupted")
    return data


def _decode_header(raw: bytes) -> tuple[bytes, bytes, int, int, int]:
    try:
        header = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise VaultError("archive header is not valid JSON") from exc
    if not isinstance(header, dict) or header.get("format") != MANIFEST_FORMAT:
        raise VaultError("not a FreeProxyAPI auth archive")
    if header.get("version") != ARCHIVE_VERSION:
        raise VaultError(f"unsupported archive version: {header.get('version')!r}")
    kdf = header.get("kdf")
    cipher = header.get("cipher")
    if not isinstance(kdf, dict) or not isinstance(cipher, dict):
        raise VaultError("archive header is missing KDF or cipher parameters")
    try:
        if kdf.get("name") != "scrypt" or cipher.get("name") != "AES-256-GCM":
            raise VaultError("unsupported archive encryption")
        n = int(kdf["n"])
        r = int(kdf["r"])
        p = int(kdf["p"])
        dklen = int(kdf["dklen"])
        salt = base64.b64decode(str(kdf["salt"]), validate=True)
        nonce = base64.b64decode(str(cipher["nonce"]), validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise VaultError("archive header parameters are invalid") from exc
    if not (2**10 <= n <= 2**18 and 1 <= r <= 32 and 1 <= p <= 16 and 16 <= dklen <= 64):
        raise VaultError("archive KDF parameters are out of range")
    if n & (n - 1):
        raise VaultError("archive scrypt N must be a power of two")
    if dklen != KEY_LEN:
        raise VaultError("archive key length is invalid for AES-256-GCM")
    if 128 * n * r > 512 * 1024 * 1024:
        raise VaultError("archive KDF parameters require too much memory")
    if not (8 <= len(salt) <= 64):
        raise VaultError("archive salt has an invalid length")
    if len(nonce) != NONCE_BYTES:
        raise VaultError("archive nonce has an invalid length")
    return salt, nonce, n, r, p


def _decrypt_archive(source: Path, out_zip: Path, passphrase: str) -> None:
    _check_passphrase(passphrase)
    if not source.is_file():
        raise VaultError(f"archive not found: {source}")
    try:
        size = source.stat().st_size
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise VaultError(f"cannot read archive {source}: {reason}") from exc
    try:
        with source.open("rb") as src:
            magic = _read_exact(src, len(ARCHIVE_MAGIC))
            if magic != ARCHIVE_MAGIC:
                raise VaultError("not a FreeProxyAPI auth archive (bad magic bytes)")
            version_bytes = _read_exact(src, 1)
            if version_bytes[0] != ARCHIVE_VERSION:
                raise VaultError(f"unsupported archive version: {version_bytes[0]}")
            header_length_bytes = _read_exact(src, 4)
            header_length = struct.unpack(">I", header_length_bytes)[0]
            if header_length > MAX_HEADER_BYTES:
                raise VaultError("archive header is too large")
            header_raw = _read_exact(src, header_length)
            salt, nonce, n, r, p = _decode_header(header_raw)
            aad = magic + version_bytes + header_length_bytes + header_raw
            ciphertext_start = 7 + 1 + 4 + header_length
            ciphertext_length = size - ciphertext_start - TAG_BYTES
            if ciphertext_length <= 0:
                raise VaultError("archive is truncated or corrupted")
            key = _derive_key(passphrase, salt, n, r, p, KEY_LEN)
            cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
            cipher.update(aad)
            remaining = ciphertext_length
            with out_zip.open("wb") as dst:
                while remaining:
                    chunk = src.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise VaultError("archive is truncated or corrupted")
                    dst.write(cipher.decrypt(chunk))
                    remaining -= len(chunk)
                tag = _read_exact(src, TAG_BYTES)
            try:
                cipher.verify(tag)
            except ValueError as exc:
                raise VaultAuthError(
                    "cannot decrypt archive: wrong passphrase or the archive was modified"
                ) from exc
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise VaultError(f"cannot read or decrypt archive {source}: {reason}") from exc
    except (struct.error, OverflowError) as exc:
        raise VaultError("archive is truncated or corrupted") from exc


def _validate_member_path(name: str) -> tuple[str, ...]:
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise VaultError(f"unsafe archive entry: {name!r}")
    if len(name) >= 2 and name[1] == ":":
        raise VaultError(f"unsafe archive entry: {name!r}")
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise VaultError(f"unsafe archive entry: {name!r}")
    if any(
        ":" in part
        or any(ord(character) < 32 for character in part)
        or part.endswith((" ", "."))
        or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
        for part in parts
    ):
        raise VaultError(f"unsafe archive entry: {name!r}")
    if parts[0] not in {"tokens", "browser", "exports"}:
        raise VaultError(f"unexpected archive entry: {name!r}")
    if parts[0] == "tokens":
        if len(parts) != 2 or not parts[1].endswith(".json"):
            raise VaultError(f"unsafe archive entry: {name!r}")
        provider = parts[1][:-5]
        if provider not in EXPORTABLE_PROVIDERS:
            raise VaultError(f"unexpected provider in archive entry: {name!r}")
        return tuple(parts)
    if len(parts) < 3 or parts[1] not in EXPORTABLE_PROVIDERS:
        raise VaultError(f"unexpected provider in archive entry: {name!r}")
    return tuple(parts)


def _member_provider(parts: tuple[str, ...]) -> str:
    return parts[1][:-5] if parts[0] == "tokens" else parts[1]


def _validate_manifest(manifest: Any) -> dict[str, Any]:
    if not isinstance(manifest, dict):
        raise VaultError("archive manifest is not an object")
    if manifest.get("format") != MANIFEST_FORMAT:
        raise VaultError("archive manifest has an unexpected format")
    if manifest.get("version") != ARCHIVE_VERSION:
        raise VaultError(f"unsupported archive version: {manifest.get('version')!r}")
    providers = manifest.get("providers")
    if not isinstance(providers, list) or not providers:
        raise VaultError("archive manifest lists no providers")
    if any(item not in EXPORTABLE_PROVIDERS for item in providers):
        raise VaultError("archive manifest lists an unsupported provider")
    if len(set(providers)) != len(providers):
        raise VaultError("archive manifest lists a provider twice")
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise VaultError("archive manifest has no entry list")
    if len(entries) > MAX_ENTRIES:
        raise VaultError(f"archive manifest has too many entries (limit {MAX_ENTRIES})")

    seen: set[str] = set()
    seen_folded: dict[str, str] = {}
    total_size = 0
    for item in entries:
        if not isinstance(item, dict):
            raise VaultError("archive manifest entry is not an object")
        path = item.get("path")
        size = item.get("size")
        kind = item.get("kind")
        if not isinstance(path, str) or not isinstance(size, int) or size < 0:
            raise VaultError("archive manifest entry has an invalid path or size")
        if kind not in {"tokens", "browser", "exports"}:
            raise VaultError("archive manifest entry has an invalid kind")
        parts = _validate_member_path(path)
        if parts[0] != kind:
            raise VaultError("archive manifest entry kind does not match its path")
        if _member_provider(parts) not in providers:
            raise VaultError("archive manifest entry belongs to an unlisted provider")
        if path in seen:
            raise VaultError(f"archive manifest lists a duplicate entry: {path}")
        folded = path.casefold()
        if folded in seen_folded:
            raise VaultError(
                "archive manifest lists entries that collide case-insensitively: "
                f"{seen_folded[folded]!r} and {path!r}"
            )
        seen.add(path)
        seen_folded[folded] = path
        total_size += size
        if total_size > MAX_TOTAL_UNCOMPRESSED_BYTES:
            raise VaultError(
                "archive payload exceeds the uncompressed size limit "
                f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
            )
    return manifest


def _inspect_archive(
    zip_path: Path,
    requested: str | Iterable[str] | None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    try:
        archive = zipfile.ZipFile(zip_path)
    except (
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
    ) as exc:
        raise VaultError("archive payload is not a valid ZIP file") from exc
    try:
        with archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES + 1:
                raise VaultError(f"archive contains too many entries (limit {MAX_ENTRIES})")
            names = [info.filename for info in infos]
            if names.count(MANIFEST_NAME) != 1:
                raise VaultError("archive must contain exactly one vault manifest")
            manifest_info = archive.getinfo(MANIFEST_NAME)
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                raise VaultError("archive manifest is too large")
            with archive.open(MANIFEST_NAME) as manifest_stream:
                manifest_raw = manifest_stream.read(MAX_MANIFEST_BYTES + 1)
            if len(manifest_raw) > MAX_MANIFEST_BYTES:
                raise VaultError("archive manifest is too large")
            manifest = _validate_manifest(json.loads(manifest_raw))

            entries = {item["path"]: item for item in manifest["entries"]}
            seen: set[str] = set()
            for info in infos:
                if info.is_dir():
                    raise VaultError(f"directory entries are not allowed: {info.filename!r}")
                if info.filename == MANIFEST_NAME:
                    continue
                if info.filename not in entries:
                    raise VaultError(f"archive contains an undeclared entry: {info.filename!r}")
                if info.filename in seen:
                    raise VaultError(f"archive contains a duplicate entry: {info.filename!r}")
                seen.add(info.filename)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise VaultError(f"archive entry is a symlink: {info.filename!r}")
                if info.file_size != entries[info.filename]["size"]:
                    raise VaultError(
                        f"archive entry size does not match the manifest: {info.filename!r}"
                    )
            if seen != set(entries):
                raise VaultError(
                    "archive manifest declares entries that are missing from the payload"
                )

            providers = tuple(manifest["providers"])
            selected = _select_import_providers(providers, requested)
    except VaultError:
        raise
    except (
        KeyError,
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as exc:
        raise VaultError(f"archive payload is invalid: {exc.__class__.__name__}") from exc
    return manifest, selected


def _select_import_providers(
    available: tuple[str, ...],
    requested: str | Iterable[str] | None,
) -> tuple[str, ...]:
    if requested is None or requested == "all" or requested == ("all",):
        return available
    items = (requested,) if isinstance(requested, str) else tuple(requested)
    if not items:
        raise VaultError("no providers selected")
    if items == ("all",):
        return available
    for item in items:
        _normalize_provider_name(item)
        if item not in available:
            raise VaultError(
                f"provider '{item}' is not present in the archive "
                f"(contains: {', '.join(available)})"
            )
    return tuple(dict.fromkeys(items))


def _extract_archive(zip_path: Path, payload_root: Path, manifest: dict[str, Any]) -> None:
    _ensure_private_dir(payload_root)
    written_total = 0
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for item in manifest["entries"]:
                path = item["path"]
                parts = _validate_member_path(path)
                destination = payload_root.joinpath(*parts)
                if not _is_within(destination, payload_root):
                    raise VaultError(f"refusing to extract outside the staging directory: {path!r}")
                _ensure_private_dir(destination.parent)
                with archive.open(path) as src, destination.open("wb") as dst:
                    while chunk := src.read(CHUNK_SIZE):
                        written_total += len(chunk)
                        if written_total > MAX_TOTAL_UNCOMPRESSED_BYTES:
                            raise VaultError(
                                "archive payload exceeds the uncompressed size limit "
                                f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)"
                            )
                        dst.write(chunk)
                _chmod_private_file(destination)
                if destination.stat().st_size != item["size"]:
                    raise VaultError(f"archive entry size changed during extraction: {path!r}")
    except VaultError:
        raise
    except (
        OSError,
        RuntimeError,
        zipfile.BadZipFile,
        zlib.error,
        UnicodeDecodeError,
    ) as exc:
        raise VaultError(f"cannot extract archive payload: {exc.__class__.__name__}") from exc


def _load_token_entries(payload_root: Path, selected: tuple[str, ...]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    for provider in selected:
        path = payload_root / "tokens" / f"{provider}.json"
        if not path.is_file():
            continue
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise VaultError(f"token entry for '{provider}' is not valid JSON") from exc
        if not isinstance(value, dict):
            raise VaultError(f"token entry for '{provider}' is not a JSON object")
        updates[provider] = value
    return updates


def _backup_profile_path(target: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    candidate = target.with_name(f"{target.name}.bak-{stamp}")
    counter = 1
    while _path_exists(candidate):
        candidate = target.with_name(f"{target.name}.bak-{stamp}-{counter}")
        counter += 1
    return candidate


def _path_exists(path: Path) -> bool:
    return path.exists() or _is_link_like(path)


def _remove_path(path: Path) -> None:
    if path.is_dir() and not _is_link_like(path):
        shutil.rmtree(path)
    elif _path_exists(path):
        path.unlink()


def _rollback_targets(
    placed: list[Path],
    backups: list[tuple[Path, Path]],
) -> list[str]:
    warnings: list[str] = []
    for target in reversed(placed):
        try:
            _remove_path(target)
        except OSError as exc:
            reason = exc.strerror or exc.__class__.__name__
            warnings.append(f"could not remove partially restored {target}: {reason}")
    for target, backup in reversed(backups):
        try:
            _remove_path(target)
        except OSError as exc:
            reason = exc.strerror or exc.__class__.__name__
            warnings.append(f"could not remove failed restore {target}: {reason}")
        try:
            if _path_exists(backup):
                os.replace(backup, target)
        except OSError as exc:
            reason = exc.strerror or exc.__class__.__name__
            warnings.append(f"could not restore {target} from backup {backup}: {reason}")
    return warnings


def _chmod_private_tree(root: Path) -> None:
    _ensure_private_dir(root)
    try:
        resolved_root = root.resolve()
    except (OSError, RuntimeError, ValueError):
        return
    for current, dirs, files in os.walk(root):
        current_path = Path(current)
        dirs[:] = [name for name in dirs if not _is_link_like(current_path / name)]
        for name in dirs:
            item = current_path / name
            if not _is_within(item, resolved_root):
                continue
            chmod_no_follow(item, 0o700)
        for name in files:
            item = current_path / name
            if _is_link_like(item) or not _is_within(item, resolved_root):
                continue
            chmod_no_follow(item, 0o600)


def _apply_exports(
    payload_root: Path,
    paths: AuthPaths,
    selected: tuple[str, ...],
    placed: list[Path],
    backups: list[tuple[Path, Path]],
) -> list[Path]:
    restored: list[Path] = []
    for provider in selected:
        staged = payload_root / "exports" / provider
        if not staged.is_dir():
            continue
        target = paths.export_dir_for(provider)
        _ensure_private_dir(target.parent)
        if _path_exists(target):
            backup = _backup_profile_path(target)
            try:
                os.replace(target, backup)
            except OSError as exc:
                reason = exc.strerror or exc.__class__.__name__
                raise VaultError(
                    f"exports directory is locked or busy: {target} ({reason}); "
                    "close any process using it and retry"
                ) from exc
            backups.append((target, backup))
        try:
            shutil.copytree(staged, target, dirs_exist_ok=True)
        except OSError as exc:
            reason = exc.strerror or exc.__class__.__name__
            raise VaultError(f"cannot restore exports directory {target}: {reason}") from exc
        _chmod_private_tree(target)
        placed.append(target)
        restored.append(target)
    return restored


def import_archive(
    paths: AuthPaths,
    source: str | Path,
    passphrase: str,
    *,
    providers: str | Iterable[str] | None = None,
    force: bool = False,
) -> ImportResult:
    """Decrypt *source* and restore the selected providers under their configured paths."""
    _check_passphrase(passphrase)
    _ensure_configured_roots(paths)
    archive_path = Path(source).expanduser()
    _ensure_private_dir(paths.store.parent)

    _sweep_stale_staging(paths)
    staging = _new_staging(paths, IMPORT_STAGING_PREFIX)
    try:
        zip_path = staging / "archive.zip"
        _decrypt_archive(archive_path, zip_path, passphrase)
        manifest, selected = _inspect_archive(zip_path, providers)
        payload_root = staging / "payload"
        _extract_archive(zip_path, payload_root, manifest)
        return _restore_payload(paths, payload_root, selected, force=force)
    finally:
        _cleanup_staging(staging)


def _move_staged_profile(staged: Path, target: Path) -> None:
    try:
        os.replace(staged, target)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            reason = exc.strerror or exc.__class__.__name__
            raise VaultError(
                f"cannot replace browser profile: {target} ({reason}); close Chrome/Edge and retry"
            ) from exc
    try:
        shutil.move(str(staged), str(target))
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        raise VaultError(
            f"cannot move browser profile across devices: {target} ({reason}); "
            "check free space and retry"
        ) from exc


def _restore_payload(
    paths: AuthPaths,
    payload_root: Path,
    selected: tuple[str, ...],
    *,
    force: bool,
) -> ImportResult:
    result = ImportResult(providers=selected)
    _ensure_configured_roots(paths)

    staged_profiles = {
        provider: payload_root / "browser" / provider
        for provider in selected
        if (payload_root / "browser" / provider).is_dir()
    }
    for provider in staged_profiles:
        target = paths.browser_profile(provider)
        if not _is_within(target, paths.browser_dir):
            raise VaultError(
                f"refusing to write outside the configured browser directory: {target}"
            )
    for provider in selected:
        target = paths.export_dir_for(provider)
        if not _is_within(target, paths.export_dir):
            raise VaultError(f"refusing to write outside the configured export directory: {target}")
    if paths.store.is_dir():
        raise VaultError(f"token store path is a directory, not a file: {paths.store}")

    existing = [
        paths.browser_profile(provider)
        for provider in staged_profiles
        if _path_exists(paths.browser_profile(provider))
    ]
    if existing and not force:
        shown = ", ".join(str(item) for item in existing)
        raise VaultError(
            f"browser profile already exists: {shown}; pass --force to back it up and replace it"
        )

    token_updates = _load_token_entries(payload_root, selected)
    store = TokenStore(paths.store)
    store_data: dict[str, Any] | None = None
    original_store: bytes | None = None
    if token_updates:
        try:
            store_data = store.load()
        except AuthStoreError as exc:
            raise VaultError(str(exc)) from exc
        store_data["providers"].update(token_updates)
        if paths.store.is_file():
            original_store = paths.store.read_bytes()

    backups: list[tuple[Path, Path]] = []
    placed: list[Path] = []
    try:
        for provider in staged_profiles:
            target = paths.browser_profile(provider)
            if _path_exists(target):
                backup = _backup_profile_path(target)
                try:
                    os.replace(target, backup)
                except OSError as exc:
                    reason = exc.strerror or exc.__class__.__name__
                    raise VaultError(
                        f"browser profile is locked or busy: {target} ({reason}); "
                        "close Chrome/Edge and retry"
                    ) from exc
                backups.append((target, backup))
        for provider, staged in staged_profiles.items():
            target = paths.browser_profile(provider)
            _ensure_private_dir(target.parent)
            _move_staged_profile(staged, target)
            placed.append(target)
            result.profiles.append(target)

        result.exports = _apply_exports(payload_root, paths, selected, placed, backups)

        if store_data is not None:
            try:
                store.save(store_data)
            except OSError as exc:
                reason = exc.strerror or exc.__class__.__name__
                raise VaultError(f"cannot rewrite {paths.store}: {reason}") from exc
            result.token_providers = tuple(token_updates)
    except BaseException:
        rollback_warnings = _rollback_targets(placed, backups)
        for message in rollback_warnings:
            print(f"WARNING: {message}", file=sys.stderr)
        if store_data is not None and original_store is not None:
            with suppress(OSError, UnicodeDecodeError):
                secure_write(paths.store, original_store.decode("utf-8"))
        raise

    result.backups = [backup for _, backup in backups]
    return result
