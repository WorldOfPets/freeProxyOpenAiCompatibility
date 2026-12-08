"""Safe, explicit removal of stored upstream credentials.

The cleanup flow is split in two steps so it stays testable:

* :func:`plan` inspects the filesystem and returns a :class:`CleanupPlan`
  without changing anything.
* :func:`execute` applies the plan (or only reports what it would do when the
  plan is a dry run).

The module never reads token values into output: only paths, provider names and
key names are printed. Backups of the token store and ``.env`` are written next
to the originals with ``0600`` permissions before the atomic rewrite.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from ..ca import PROTECTED_NAMES
from .fslinks import is_link_like as _is_link_like
from .paths import AuthPaths
from .store import AuthStoreError, TokenStore

PROVIDERS: tuple[str, ...] = ("glm", "qwen", "deepseek", "arena", "giga", "yandex")
ALL_PROVIDERS = "all"
STORE_PROVIDERS: tuple[str, ...] = ("glm", "qwen", "deepseek", "arena", "yandex")
GIGA_ENV_KEYS: tuple[str, ...] = (
    "GIGA_AUTH_KEY",
    "GIGA_CLIENT_ID",
    "GIGA_CLIENT_SECRET",
    "GIGA_CA_BUNDLE",
)
GIGA_ALL_ENV_KEYS: tuple[str, ...] = tuple(
    key for base in GIGA_ENV_KEYS for key in (base, f"FP_{base}")
)
VAULT_ENV_KEYS: tuple[str, ...] = ("FP_AUTH_PASSPHRASE",)
DEFAULT_ENV_FILE = Path(".env")

_EXPORT_KEY_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


class CleanupError(RuntimeError):
    """Raised when a cleanup plan cannot be built."""


@dataclass(frozen=True)
class CleanupPlan:
    """What a ``freeproxy-auth clear`` invocation wants to remove."""

    provider: str
    providers: tuple[str, ...]
    store: Path
    store_entries: tuple[str, ...]
    profiles: tuple[Path, ...]
    exports: tuple[Path, ...]
    profile_backups: tuple[Path, ...]
    export_backups: tuple[Path, ...]
    store_backups: tuple[Path, ...]
    env_backups: tuple[Path, ...]
    vaults: tuple[Path, ...]
    staging_dirs: tuple[Path, ...]
    env_file: Path
    env_keys: tuple[str, ...]
    ca_bundle: Path | None
    include_ca: bool
    dry_run: bool
    browser_root: Path
    export_root: Path
    browser_parents: tuple[Path, ...]
    export_parents: tuple[Path, ...]
    notes: tuple[str, ...] = ()
    env_read_error: str | None = None

    @property
    def confirmation_phrase(self) -> str:
        return "clear all" if self.provider == ALL_PROVIDERS else "yes"


@dataclass
class CleanupOutcome:
    """Result of :func:`execute`; paths only, never secret values."""

    dry_run: bool = False
    removed: list[Path] = field(default_factory=list)
    would_remove: list[Path] = field(default_factory=list)
    missing: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    backups: list[Path] = field(default_factory=list)
    store_entries: tuple[str, ...] = ()
    env_keys: tuple[str, ...] = ()
    ca_removed: Path | None = None

    @property
    def changed(self) -> bool:
        return bool(self.removed)


def _normalize_provider(provider: str) -> tuple[str, tuple[str, ...]]:
    if provider == ALL_PROVIDERS:
        return ALL_PROVIDERS, PROVIDERS
    if provider not in PROVIDERS:
        raise CleanupError(
            f"unknown provider '{provider}'; choose one of: {', '.join((*PROVIDERS, ALL_PROVIDERS))}"
        )
    return provider, (provider,)


def _parse_env_value(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    quote = value[0]
    if quote in {'"', "'"}:
        end = value.find(quote, 1)
        if end != -1:
            return value[1:end]
        return value
    comment = re.search(r"\s+#", value)
    if comment is not None:
        value = value[: comment.start()].rstrip()
    return value


def _match_env_line(line: str) -> tuple[str, str] | None:
    match = _EXPORT_KEY_LINE.match(line)
    if not match:
        return None
    return match.group(1).upper(), line[match.end() :]


def _parse_env_line(line: str) -> tuple[str, str] | None:
    matched = _match_env_line(line)
    if matched is None:
        return None
    key, raw = matched
    return key, _parse_env_value(raw)


def _has_unterminated_quote(raw: str) -> bool:
    value = raw.strip()
    if not value or value[0] not in {'"', "'"}:
        return False
    return value.find(value[0], 1) == -1


def _env_read_error(path: Path, exc: BaseException) -> str:
    if isinstance(exc, OSError):
        reason = exc.strerror or exc.__class__.__name__
    else:
        reason = f"{exc.__class__.__name__}: {exc}"
    return f"cannot read {path}: {reason}"


def _load_env_file(path: Path) -> tuple[dict[str, str], str | None]:
    values: dict[str, str] = {}
    try:
        path.stat()
    except FileNotFoundError:
        return values, None
    except OSError as exc:
        return values, _env_read_error(path, exc)
    if not path.is_file():
        return values, f"cannot read {path}: not a regular file"
    try:
        # ``utf-8-sig`` drops a leading BOM so it cannot hide the first key.
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        return values, _env_read_error(path, exc)
    for line in text.splitlines():
        parsed = _parse_env_line(line)
        if parsed is not None:
            values[parsed[0]] = parsed[1]
    return values, None


def _read_env_file(path: Path) -> dict[str, str]:
    values, _ = _load_env_file(path)
    return values


def _resolve_ca_bundle(
    env_file: Path,
    environment: Mapping[str, str],
    file_values: Mapping[str, str],
) -> Path | None:
    raw = (
        file_values.get("GIGA_CA_BUNDLE")
        or file_values.get("FP_GIGA_CA_BUNDLE")
        or environment.get("GIGA_CA_BUNDLE")
        or environment.get("FP_GIGA_CA_BUNDLE")
    )
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = env_file.parent / candidate
    return candidate


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _safe_browser_root(browser_dir: Path) -> tuple[Path, str | None]:
    """Return a profile root that is never the working directory.

    A blank ``FP_AUTH_BROWSER_DIR`` is ``Path("")``, which resolves to the
    current working directory. Using that as a removal root would let ``clear``
    delete ``./<provider>`` from the checkout, so fall back to the default
    ``secrets/browser`` instead.
    """
    default = Path("secrets/browser")
    try:
        resolved = browser_dir.resolve()
        cwd = Path.cwd().resolve()
    except (OSError, RuntimeError, ValueError):
        return default, _browser_root_note(browser_dir, default)
    blocked = {cwd}
    if resolved.anchor:
        with suppress(OSError, RuntimeError, ValueError):
            blocked.add(Path(resolved.anchor).resolve())
    # ``..`` (or any ancestor of CWD) must not become a profile root: the
    # provider directory could then resolve back to the checkout itself.
    if resolved in blocked or cwd.is_relative_to(resolved):
        return default, _browser_root_note(browser_dir, default)
    return browser_dir, None


def _browser_root_note(browser_dir: Path, default: Path) -> str:
    return (
        "refusing to use the working directory as the browser profile root; "
        f"using {default} instead of {browser_dir}"
    )


def _blocked_removal_root(root: Path) -> bool:
    """Return True when *root* must never authorise a removal (CWD/root)."""
    try:
        resolved = root.resolve()
        cwd = Path.cwd().resolve()
    except (OSError, RuntimeError, ValueError):
        return True
    if resolved == cwd or cwd.is_relative_to(resolved):
        return True
    if resolved.anchor:
        with suppress(OSError, RuntimeError, ValueError):
            return resolved == Path(resolved.anchor).resolve()
    return False


def _unique_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        try:
            key = path.resolve()
        except (OSError, RuntimeError, ValueError):
            key = path
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return tuple(unique)


def _backup_candidates(
    parent: Path, pattern: str, allowed_roots: Iterable[Path]
) -> tuple[Path, ...]:
    """Find credential backups only inside known secrets roots."""
    if not parent.is_dir() or not any(_inside(parent, root) for root in allowed_roots):
        return ()
    return tuple(sorted(parent.glob(pattern)))


def _staging_dirs(root: Path) -> tuple[Path, ...]:
    if not root.is_dir():
        return ()
    found: list[Path] = []
    for prefix in (".vault-export-", ".vault-import-"):
        found.extend(path for path in root.glob(f"{prefix}*") if path.is_dir())
    return tuple(sorted(found))


def _vault_archives(root: Path) -> tuple[Path, ...]:
    if not root.is_dir():
        return ()
    return tuple(
        sorted(path for path in root.glob("*.vault") if path.is_file() or path.is_symlink())
    )


def plan(
    *,
    paths: AuthPaths,
    provider: str,
    env_file: Path | str | None = None,
    include_ca: bool = False,
    dry_run: bool = False,
    environment: Mapping[str, str] | None = None,
) -> CleanupPlan:
    """Build a cleanup plan without touching the filesystem."""
    provider, selected = _normalize_provider(provider)
    env_path = (Path(env_file) if env_file is not None else DEFAULT_ENV_FILE).expanduser().resolve()
    env_values = environment if environment is not None else os.environ

    store_entries = tuple(item for item in selected if item in STORE_PROVIDERS)
    browser_root, browser_root_note = _safe_browser_root(paths.browser_dir)
    profiles = tuple(browser_root / item for item in selected if item in STORE_PROVIDERS)

    exports: list[Path] = []
    for item in selected:
        if item in STORE_PROVIDERS:
            exports.append(paths.export_dir_for(item))
    if "glm" in selected:
        # ``freeproxy-auth export`` writes GLM's ZAI_TOKEN here.
        exports.append(paths.upstream_env_path)

    allowed_roots = _unique_paths([paths.secrets_dir, Path("secrets")])
    browser_parents = _unique_paths(
        [browser_root, paths.secrets_dir / "browser", Path("secrets/browser")]
    )
    export_parents = _unique_paths([paths.export_dir, Path("secrets/exports")])

    profile_backups: list[Path] = []
    export_backups: list[Path] = []
    for item in store_entries:
        for parent in browser_parents:
            profile_backups.extend(_backup_candidates(parent, f"{item}.bak-*", allowed_roots))
        for parent in export_parents:
            export_backups.extend(_backup_candidates(parent, f"{item}.bak-*", allowed_roots))

    store_backups: list[Path] = []
    env_backups: list[Path] = []
    vaults: tuple[Path, ...] = ()
    staging_dirs: tuple[Path, ...] = ()
    if provider == ALL_PROVIDERS:
        store_backups.extend(
            _backup_candidates(
                paths.store.parent, f"{paths.store.name}.bak-*", [paths.store.parent]
            )
        )
        env_backups.extend(
            _backup_candidates(env_path.parent, f"{env_path.name}.bak-*", [env_path.parent])
        )
        vault_roots = _unique_paths([paths.secrets_dir, Path("secrets")])
        vaults = _unique_paths(path for root in vault_roots for path in _vault_archives(root))
        staging_roots = _unique_paths([paths.store.parent, Path("secrets")])
        staging_dirs = _unique_paths(path for root in staging_roots for path in _staging_dirs(root))

    profile_backups = list(_unique_paths(profile_backups))
    export_backups = list(_unique_paths(export_backups))
    store_backups = list(_unique_paths(store_backups))
    env_backups = list(_unique_paths(env_backups))

    wants_giga = "giga" in selected
    env_keys = GIGA_ALL_ENV_KEYS if wants_giga else ()
    if provider == ALL_PROVIDERS:
        env_keys = (*env_keys, *VAULT_ENV_KEYS)
    env_read_error: str | None = None
    file_values: dict[str, str] = {}
    if wants_giga:
        file_values, env_read_error = _load_env_file(env_path)
    notes: list[str] = []
    if browser_root_note is not None:
        notes.append(browser_root_note)
    if "yandex" in selected:
        notes.append(
            "YANDEX_API_KEY and YANDEX_FOLDER_ID in .env take precedence over the "
            "token store and are not removed by this command; edit .env manually"
        )
    if include_ca and not wants_giga:
        notes.append("--include-ca only applies to --provider giga or all; ignored")

    ca_bundle = (
        _resolve_ca_bundle(env_path, env_values, file_values) if wants_giga and include_ca else None
    )
    if wants_giga:
        notes.append(
            "FP_GLM_TOKENS_DB is a separately harvested pool and is not removed by this command"
        )
    return CleanupPlan(
        provider=provider,
        providers=selected,
        store=paths.store,
        store_entries=store_entries,
        profiles=profiles,
        exports=tuple(exports),
        profile_backups=tuple(profile_backups),
        export_backups=tuple(export_backups),
        store_backups=tuple(store_backups),
        env_backups=tuple(env_backups),
        vaults=vaults,
        staging_dirs=staging_dirs,
        env_file=env_path,
        env_keys=env_keys,
        ca_bundle=ca_bundle,
        include_ca=include_ca and wants_giga,
        dry_run=dry_run,
        browser_root=browser_root,
        export_root=paths.export_dir,
        browser_parents=browser_parents,
        export_parents=export_parents,
        notes=tuple(notes),
        env_read_error=env_read_error,
    )


def _store_entries_present(cleanup_plan: CleanupPlan) -> tuple[str, ...]:
    if not cleanup_plan.store_entries or not cleanup_plan.store.is_file():
        return ()
    try:
        data = TokenStore(cleanup_plan.store).load()
    except AuthStoreError:
        return ()
    providers = data.get("providers", {})
    return tuple(item for item in cleanup_plan.store_entries if item in providers)


def _env_keys_present(cleanup_plan: CleanupPlan) -> tuple[str, ...]:
    if not cleanup_plan.env_keys or not cleanup_plan.env_file.is_file():
        return ()
    values = _read_env_file(cleanup_plan.env_file)
    return tuple(key for key in cleanup_plan.env_keys if key in values)


def has_changes(cleanup_plan: CleanupPlan) -> bool:
    """Return True when the plan has at least one existing target."""
    if cleanup_plan.env_read_error is not None:
        return True
    if _store_entries_present(cleanup_plan):
        return True
    if any(path.exists() for path in cleanup_plan.profiles):
        return True
    if any(path.exists() for path in cleanup_plan.exports):
        return True
    if any(path.exists() or path.is_symlink() for path in cleanup_plan.profile_backups):
        return True
    if any(path.exists() or path.is_symlink() for path in cleanup_plan.export_backups):
        return True
    if any(path.exists() or path.is_symlink() for path in cleanup_plan.store_backups):
        return True
    if any(path.exists() or path.is_symlink() for path in cleanup_plan.env_backups):
        return True
    if any(path.is_file() or path.is_symlink() for path in cleanup_plan.vaults):
        return True
    if any(path.exists() or path.is_symlink() for path in cleanup_plan.staging_dirs):
        return True
    if _env_keys_present(cleanup_plan):
        return True
    bundle = cleanup_plan.ca_bundle
    return bool(cleanup_plan.include_ca and bundle is not None and bundle.is_file())


def is_confirmed(answer: str, cleanup_plan: CleanupPlan) -> bool:
    return answer.strip().lower() == cleanup_plan.confirmation_phrase


def render_plan(cleanup_plan: CleanupPlan) -> str:
    mode = "dry-run" if cleanup_plan.dry_run else "clear"
    lines = [f"Credential cleanup ({mode}) for: {', '.join(cleanup_plan.providers)}"]
    if cleanup_plan.store_entries:
        present = _store_entries_present(cleanup_plan)
        shown = ", ".join(present) if present else "none (entries absent)"
        lines.append(f"Token store {cleanup_plan.store}: remove {shown}")
    for path in cleanup_plan.profiles:
        lines.append(f"Browser profile {path}: {'exists' if path.exists() else 'not found'}")
    for path in cleanup_plan.exports:
        lines.append(f"Export {path}: {'exists' if path.exists() else 'not found'}")
    for path in cleanup_plan.profile_backups:
        lines.append(f"Profile backup {path}: exists")
    for path in cleanup_plan.export_backups:
        lines.append(f"Export backup {path}: exists")
    for path in cleanup_plan.store_backups:
        lines.append(f"Token store backup {path}: exists")
    for path in cleanup_plan.env_backups:
        lines.append(f"Env backup {path}: exists")
    for path in cleanup_plan.vaults:
        lines.append(f"Encrypted archive {path}: exists")
    for path in cleanup_plan.staging_dirs:
        lines.append(f"Temporary vault staging {path}: exists")
    if cleanup_plan.env_keys:
        if cleanup_plan.env_read_error is not None:
            lines.append(f"Env file {cleanup_plan.env_file}: ERROR: {cleanup_plan.env_read_error}")
        else:
            present = _env_keys_present(cleanup_plan)
            shown = ", ".join(present) if present else "none"
            lines.append(f"Env file {cleanup_plan.env_file}: remove {shown}")
    if cleanup_plan.include_ca and cleanup_plan.ca_bundle is not None:
        state = "exists" if cleanup_plan.ca_bundle.is_file() else "not found"
        lines.append(f"CA bundle {cleanup_plan.ca_bundle}: {state}")
    lines.extend(f"Note: {note}" for note in cleanup_plan.notes)
    return "\n".join(lines)


def _backup_path(path: Path) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.bak-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
        counter += 1
    return candidate


def _backup(path: Path) -> Path:
    """Copy *path* to a ``0600`` sibling backup and return the backup path."""
    data = path.read_bytes()
    target = _backup_path(path)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    with suppress(OSError):
        os.chmod(target, 0o600)
    return target


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically replace *path* without changing its parent permissions."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)


def _strip_env_keys(text: str, keys: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    wanted = {key.upper() for key in keys}
    kept: list[str] = []
    removed: list[str] = []
    for line in text.splitlines(keepends=True):
        matched = _match_env_line(line)
        if matched is not None and matched[0] in wanted:
            if _has_unterminated_quote(matched[1]):
                raise CleanupError(
                    "multiline .env values are not supported for "
                    f"{matched[0]}; edit the file manually"
                )
            removed.append(matched[0])
        else:
            kept.append(line)
    return "".join(kept), tuple(removed)


def _within_unresolved(path: Path, root: Path) -> bool:
    """Return True when *path* is under *root* without resolving either path."""
    try:
        Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(root)))
    except (OSError, ValueError):
        return False
    return True


def _removal_refusal(path: Path, roots: Iterable[Path]) -> tuple[str, bool] | None:
    """Return why *path* must not be removed through *roots*, or None when safe.

    The boolean is True for a link-like refusal, which is a security error, and
    False for a path that is merely outside the configured roots.
    """
    if _is_link_like(path):
        return "path is a symlink or junction", True
    try:
        target = path.resolve()
        cwd = Path.cwd().resolve()
    except (OSError, RuntimeError, ValueError):
        return "cannot resolve path", True
    # Defense in depth: even if a root slipped through (or a symlink changed
    # after validation), never remove CWD or one of its ancestors.
    if target == cwd or cwd.is_relative_to(target):
        return "path resolves to the working directory or its ancestor", True
    for root in roots:
        if _is_link_like(root) and _within_unresolved(path, root):
            return "configured auth directory is a symlink or junction", True
    safe_roots = [root for root in roots if not _blocked_removal_root(root)]
    if any(_inside(path, root) for root in safe_roots):
        return None
    return "path is outside the configured root", False


def _remove_target(
    path: Path,
    cleanup_plan: CleanupPlan,
    outcome: CleanupOutcome,
    label: str,
    *,
    roots: Iterable[Path] | None = None,
) -> None:
    if roots is not None:
        refusal = _removal_refusal(path, roots)
        if refusal is not None:
            reason, link_like = refusal
            message = f"{label} refused, {reason}: {path}"
            if link_like:
                outcome.errors.append(message)
            else:
                outcome.warnings.append(f"{label} skipped, {reason}: {path}")
            return
    if not path.exists() and not path.is_symlink():
        outcome.missing.append(path)
        return
    if cleanup_plan.dry_run:
        outcome.would_remove.append(path)
        return
    try:
        if path.is_dir() and not _is_link_like(path):
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        outcome.warnings.append(f"{label} could not be removed (locked or busy): {path} ({reason})")
        return
    outcome.removed.append(path)


def _execute_store(cleanup_plan: CleanupPlan, outcome: CleanupOutcome) -> None:
    if not cleanup_plan.store_entries:
        return
    if not cleanup_plan.store.is_file():
        outcome.missing.append(cleanup_plan.store)
        return
    store = TokenStore(cleanup_plan.store)
    try:
        data = store.load()
    except AuthStoreError as exc:
        outcome.errors.append(str(exc))
        return
    present = tuple(item for item in cleanup_plan.store_entries if item in data["providers"])
    if not present:
        # The store exists, but the selected entries are already gone; do not
        # report the file itself as missing.
        return
    if cleanup_plan.dry_run:
        outcome.would_remove.append(cleanup_plan.store)
        outcome.store_entries = present
        return
    try:
        outcome.backups.append(_backup(cleanup_plan.store))
        for item in present:
            data["providers"].pop(item, None)
        store.save(data)
    except OSError as exc:
        outcome.errors.append(f"cannot rewrite {cleanup_plan.store}: {exc.strerror or exc}")
        return
    outcome.removed.append(cleanup_plan.store)
    outcome.store_entries = present


def _execute_env(cleanup_plan: CleanupPlan, outcome: CleanupOutcome) -> None:
    if not cleanup_plan.env_keys:
        return
    path = cleanup_plan.env_file
    if not path.is_file():
        outcome.missing.append(path)
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        outcome.errors.append(f"cannot read {path}: {exc}")
        return
    try:
        kept, removed = _strip_env_keys(text, cleanup_plan.env_keys)
    except CleanupError as exc:
        outcome.errors.append(f"cannot rewrite {path}: {exc}")
        return
    if not removed:
        # The .env exists, but it has no selected keys left; do not report the
        # file itself as missing.
        return
    if cleanup_plan.dry_run:
        outcome.would_remove.append(path)
        outcome.env_keys = removed
        return
    try:
        outcome.backups.append(_backup(path))
        _atomic_write_text(path, kept)
    except OSError as exc:
        outcome.errors.append(f"cannot rewrite {path}: {exc.strerror or exc}")
        return
    outcome.removed.append(path)
    outcome.env_keys = removed


def _is_protected_ca_target(path: Path, cleanup_plan: CleanupPlan) -> bool:
    names = {path.name.lower()}
    with suppress(OSError):
        names.add(path.resolve(strict=False).name.lower())
    if any(name in PROTECTED_NAMES for name in names):
        return True
    if any(name.endswith("-auth.json") for name in names):
        return True
    if any(name.endswith(".sqlite") and "token" in name for name in names):
        return True
    with suppress(OSError):
        sensitive = {cleanup_plan.store.resolve(), cleanup_plan.env_file.resolve()}
        if path.resolve() in sensitive:
            return True
    return False


def _execute_ca(cleanup_plan: CleanupPlan, outcome: CleanupOutcome) -> None:
    if not cleanup_plan.include_ca or cleanup_plan.ca_bundle is None:
        return
    path = cleanup_plan.ca_bundle
    if not path.exists():
        outcome.missing.append(path)
        return
    if path.is_dir():
        outcome.warnings.append(f"refusing to remove directory from GIGA_CA_BUNDLE: {path}")
        return
    if _is_protected_ca_target(path, cleanup_plan):
        outcome.warnings.append(
            f"refusing to remove protected credential file via GIGA_CA_BUNDLE: {path}"
        )
        return
    if cleanup_plan.dry_run:
        outcome.would_remove.append(path)
        return
    try:
        path.unlink()
    except OSError as exc:
        outcome.warnings.append(f"CA bundle could not be removed: {path} ({exc.strerror or exc})")
        return
    outcome.removed.append(path)
    outcome.ca_removed = path


def _drop_success_backups(cleanup_plan: CleanupPlan, outcome: CleanupOutcome) -> None:
    if (
        cleanup_plan.provider != ALL_PROVIDERS
        or cleanup_plan.dry_run
        or outcome.errors
        or outcome.warnings
    ):
        return
    kept: list[Path] = []
    for backup in outcome.backups:
        try:
            backup.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            kept.append(backup)
            outcome.warnings.append(
                f"could not remove backup {backup}: {exc.strerror or exc.__class__.__name__}"
            )
    outcome.backups = kept


def execute(cleanup_plan: CleanupPlan) -> CleanupOutcome:
    """Apply *cleanup_plan* (or only describe it when it is a dry run)."""
    outcome = CleanupOutcome(dry_run=cleanup_plan.dry_run)
    if cleanup_plan.env_read_error is not None:
        # Fail closed: never remove anything when the target .env is unreadable.
        outcome.errors.append(cleanup_plan.env_read_error)
        return outcome
    _execute_store(cleanup_plan, outcome)
    for path in cleanup_plan.profiles:
        _remove_target(
            path,
            cleanup_plan,
            outcome,
            "browser profile",
            roots=(cleanup_plan.browser_root, cleanup_plan.store.parent),
        )
    for path in cleanup_plan.exports:
        _remove_target(
            path,
            cleanup_plan,
            outcome,
            "export",
            roots=(cleanup_plan.export_root, cleanup_plan.store.parent),
        )
    for path in cleanup_plan.profile_backups:
        _remove_target(
            path,
            cleanup_plan,
            outcome,
            "profile backup",
            roots=(*cleanup_plan.browser_parents, cleanup_plan.store.parent),
        )
    for path in cleanup_plan.export_backups:
        _remove_target(
            path,
            cleanup_plan,
            outcome,
            "export backup",
            roots=(*cleanup_plan.export_parents, cleanup_plan.store.parent),
        )
    for path in cleanup_plan.store_backups:
        _remove_target(
            path,
            cleanup_plan,
            outcome,
            "token store backup",
            roots=(cleanup_plan.store.parent,),
        )
    for path in cleanup_plan.env_backups:
        _remove_target(path, cleanup_plan, outcome, "env backup")
    for path in cleanup_plan.vaults:
        _remove_target(path, cleanup_plan, outcome, "encrypted archive")
    for path in cleanup_plan.staging_dirs:
        _remove_target(path, cleanup_plan, outcome, "temporary vault staging")
    _execute_env(cleanup_plan, outcome)
    _execute_ca(cleanup_plan, outcome)
    _drop_success_backups(cleanup_plan, outcome)
    return outcome


def render_outcome(outcome: CleanupOutcome) -> str:
    lines: list[str] = []
    verb = "Would remove" if outcome.dry_run else "Removed"
    for path in outcome.would_remove or outcome.removed:
        lines.append(f"{verb}: {path}")
    for path in outcome.missing:
        lines.append(f"Not found (skipped): {path}")
    for backup in outcome.backups:
        lines.append(f"Backup (0600): {backup}")
    if outcome.store_entries:
        lines.append(f"Token store entries: {', '.join(outcome.store_entries)}")
    if outcome.env_keys:
        lines.append(f"Env keys: {', '.join(outcome.env_keys)}")
    if outcome.ca_removed is not None:
        lines.append(f"CA bundle removed: {outcome.ca_removed}")
    for warning in outcome.warnings:
        lines.append(f"WARNING: {warning}")
    for error in outcome.errors:
        lines.append(f"ERROR: {error}")
    if not lines:
        lines.append("Nothing to remove.")
    return "\n".join(lines)
