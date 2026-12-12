from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from ..cli_io import make_output_robust
from ..config import ConfigurationError, env_value, load_proxy_config
from .audit import append_audit
from .capture import AuthCaptureError, capture
from .cleanup import (
    ALL_PROVIDERS,
    PROVIDERS,
    CleanupError,
    CleanupPlan,
    execute,
    has_changes,
    is_confirmed,
    plan,
    render_outcome,
    render_plan,
)
from .egress_notice import auth_direct_notice
from .exporters import export_all
from .manual import MANUAL_LOGIN_SPECS, manual_login
from .paths import AuthPaths, auth_env
from .store import AuthStoreError, TokenStore
from .vault import (
    EXPORTABLE_PROVIDERS,
    GIGA_MESSAGE,
    PROFILE_PROVIDER_CHOICES,
    VaultAuthError,
    VaultError,
    export_archive,
    import_archive,
    preflight_export,
    preflight_import,
    resolve_passphrase,
)
from .yandex_state import yandex_auth_state


def _paths(args: argparse.Namespace) -> AuthPaths:
    return AuthPaths.from_env(
        store=args.store,
        deepseek_repo=args.deepseek_repo,
        qwen_repo=args.qwen_repo,
        glm_repo=args.glm_repo,
        browser_channel=args.browser,
        timeout_seconds=args.timeout,
    )


def _login_providers(provider: str, *, headless: bool = False) -> tuple[str, ...]:
    """Return providers for `login <provider>`.

    ``all`` includes every store provider. Arena is skipped in headless mode
    because it needs a visible Chrome for the Cloudflare/reCAPTCHA challenge;
    Yandex is manual API-key input only, so headless still includes it.
    """
    if provider != "all":
        return (provider,)
    providers = AuthPaths.providers()
    if headless:
        return tuple(item for item in providers if item != "arena")
    return providers


def _audit(
    paths: AuthPaths,
    *,
    action: str,
    providers: tuple[str, ...],
    outcome: str,
    affected: list[Path],
    dry_run: bool = False,
) -> None:
    append_audit(
        paths.audit_log,
        action=action,
        providers=providers,
        dry_run=dry_run,
        outcome=outcome,
        affected_paths=affected,
    )


def _planned_targets(cleanup_plan: CleanupPlan) -> list[Path]:
    targets = [cleanup_plan.store, *cleanup_plan.profiles, *cleanup_plan.exports]
    targets.extend(cleanup_plan.profile_backups)
    targets.extend(cleanup_plan.export_backups)
    targets.extend(cleanup_plan.store_backups)
    targets.extend(cleanup_plan.env_backups)
    targets.extend(cleanup_plan.vaults)
    targets.extend(cleanup_plan.staging_dirs)
    if cleanup_plan.env_keys:
        targets.append(cleanup_plan.env_file)
    if cleanup_plan.ca_bundle is not None:
        targets.append(cleanup_plan.ca_bundle)
    return targets


def _requested_profile_providers(provider: str) -> tuple[str, ...]:
    return EXPORTABLE_PROVIDERS if provider == "all" else (provider,)


def _prompt_passphrase(confirm: bool) -> str:
    return resolve_passphrase(confirm=confirm, environ=auth_env())


def _run_profile(args: argparse.Namespace, paths: AuthPaths) -> int:
    action = f"profile {args.profile_command}"
    requested = _requested_profile_providers(args.provider)
    try:
        if args.provider == "giga":
            raise VaultError(GIGA_MESSAGE)
        if args.profile_command == "export":
            preflight_export(paths, args.provider, args.out)
            target = Path(args.out).expanduser()
            if target.exists():
                print(f"Overwriting existing archive: {target}")
            passphrase = _prompt_passphrase(True)
            result = export_archive(paths, args.provider, args.out, passphrase)
            print(f"Encrypted archive: {result.archive}")
            print(f"Providers: {', '.join(result.providers)}; files: {result.entries}")
            if result.skipped:
                print(
                    f"WARNING: skipped {result.skipped} archive entries the importer would reject",
                    file=sys.stderr,
                )
            affected = [result.archive, paths.store]
            for provider in result.providers:
                affected.append(paths.browser_profile(provider))
                affected.append(paths.export_dir_for(provider))
            _audit(
                paths,
                action=action,
                providers=result.providers,
                outcome="ok",
                affected=affected,
            )
            return 0

        selected = None if args.provider == "all" else (args.provider,)
        preflight_import(paths, args.infile, selected)
        passphrase = _prompt_passphrase(False)
        result = import_archive(
            paths,
            args.infile,
            passphrase,
            providers=selected,
            force=args.force,
        )
        print(f"Restored providers: {', '.join(result.providers)}")
        if result.token_providers:
            print(f"Token store entries: {', '.join(result.token_providers)}")
        for path in result.profiles:
            print(f"Browser profile: {path}")
        for path in result.exports:
            print(f"Exports: {path}")
        for path in result.backups:
            print(f"Previous state backup: {path}")
        _audit(
            paths,
            action=action,
            providers=result.providers,
            outcome="ok",
            affected=[paths.store, *result.profiles, *result.exports, *result.backups],
        )
        return 0
    except KeyboardInterrupt:
        _audit(paths, action=action, providers=requested, outcome="interrupted", affected=[])
        raise
    except VaultAuthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        _audit(paths, action=action, providers=requested, outcome="auth-failed", affected=[])
        return 3
    except (VaultError, OSError, AuthStoreError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        _audit(paths, action=action, providers=requested, outcome="error", affected=[])
        return 1


def _describe_read_error(exc: OSError | UnicodeDecodeError) -> str:
    if isinstance(exc, OSError):
        return exc.strerror or exc.__class__.__name__
    return f"{exc.__class__.__name__}: {exc}"


def _read_line() -> str:
    return input("> ")


def _yandex_status_state(
    store: TokenStore,
    paths: AuthPaths,
    env: dict[str, str],
) -> dict[str, object]:
    config = None
    providers_file = Path(env_value(env, "FP_PROVIDERS_FILE") or "config/providers.json")
    try:
        config = load_proxy_config(
            providers_file,
            env=env,
            auth_store=paths.store,
        )
    except (ConfigurationError, OSError, UnicodeError):
        config = None
    provider = config.provider_map.get("yandex") if config is not None else None
    store_entry = store.provider("yandex") or {}
    return yandex_auth_state(
        env_api_key=env_value(env, "YANDEX_API_KEY"),
        env_folder_id=env_value(env, "YANDEX_FOLDER_ID"),
        config_api_key=provider.api_key.get_secret_value() if provider is not None else "",
        config_folder_id=provider.folder_id if provider is not None else "",
        store_api_key=store_entry.get("api_key"),
        store_folder_id=store_entry.get("folder_id"),
    )


def _print_status(
    store: TokenStore,
    paths: AuthPaths | None = None,
    env: dict[str, str] | None = None,
) -> None:
    print(f"Auth store: {store.path}")
    resolved_paths = paths or AuthPaths(store=store.path)
    resolved_env = env if env is not None else auth_env()
    status = store.status()
    for provider in AuthPaths.providers():
        item = status.get(provider, {})
        if provider == "yandex":
            yandex = _yandex_status_state(store, resolved_paths, resolved_env)
            if yandex["configured"]:
                print(
                    f"  {provider:9} : api_key=yes, folder=yes, "
                    f"source={yandex.get('source') or 'unknown'}"
                )
            else:
                print(
                    f"  {provider:9} : api_key={'yes' if yandex.get('has_api_key') else 'no'}, "
                    f"folder={'yes' if yandex.get('has_folder_id') else 'no'}, "
                    f"source={yandex.get('source') or 'none'}"
                )
            continue
        if not item.get("configured"):
            print(f"  {provider:9} : not configured")
            continue
        expiry = item.get("expires_at")
        expiry_text = "unknown"
        if expiry and isinstance(expiry, (int, float)) and not isinstance(expiry, bool):
            try:
                expiry_text = datetime.fromtimestamp(int(expiry), tz=UTC).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
            except (OverflowError, OSError, ValueError):
                expiry_text = "unknown"
        state = "EXPIRED" if item.get("expired") else "ok"
        if provider == "arena":
            print(f"  {provider:9} : {state}, session cookies={item.get('has_cookies')}")
            continue
        print(
            f"  {provider:9} : {state}, token={item.get('token_length')} chars, "
            f"expires={expiry_text}, cookies={item.get('has_cookies')}"
        )


async def _terminal_confirm(provider: str) -> None:
    print(
        f"\n[{provider}] Подтвердите, что вы уже вошли и отправили тестовое сообщение. "
        "Нажмите Enter в терминале..."
    )
    try:
        await asyncio.to_thread(input, "> ")
    except EOFError:
        print(f"[{provider}] stdin закрыт; продолжаю в автоматическом режиме.")


async def _login_one(
    provider: str,
    paths: AuthPaths,
    store: TokenStore,
    headless: bool,
    *,
    export_files: bool,
    require_confirmation: bool,
    cdp_url: str | None = None,
    allow_skip: bool = False,
) -> None:
    if provider in MANUAL_LOGIN_SPECS:
        if cdp_url:
            print(f"[{provider}] --cdp-url не применяется: ключ вводится вручную.")
        await manual_login(
            provider,
            paths=paths,
            store=store,
            headless=headless,
            allow_skip=allow_skip,
        )
        return

    from ..verification.browser import capture_provider

    confirm = (lambda: _terminal_confirm(provider)) if require_confirmation else None
    outcome = await capture_provider(
        provider,
        paths,
        confirm=confirm,
        headless=headless,
        cdp_url=cdp_url,
        store=store,
        export_files=export_files,
        capture_func=capture,
    )
    if outcome.exported:
        print(f"[{provider}] export:")
        for file in outcome.exported:
            print(f"  {file}")
    if provider == "glm":
        print(
            "[glm] Captcha: автоматическое решение не поддерживается. После логина "
            "native GLM всё равно отвечает fail-closed (503 captcha_failed), а "
            "gateway никогда не передаёт captcha_verify_param. Используйте "
            "DeepSeek/Qwen или другого провайдера."
        )


def _positive_timeout(value: str) -> int:
    try:
        timeout = int(value, 10)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be an integer") from None
    if timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be greater than zero")
    return timeout


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="freeproxy-auth",
        description=(
            "Authorize providers: capture a browser token into secrets/tokens.json, "
            "or enter a service-account API key manually (Yandex)."
        ),
    )
    parser.add_argument("--store", help="Path to secrets/tokens.json")
    parser.add_argument("--deepseek-repo", help="Path to FreeDeepseekAPI checkout")
    parser.add_argument("--qwen-repo", help="Path to FreeQwenApi checkout")
    parser.add_argument("--glm-repo", help="Path to GLM-Free-API checkout")
    parser.add_argument(
        "--browser",
        choices=("chrome", "chromium"),
        help="Playwright browser channel: chrome (default) or chromium",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_timeout,
        help="Login timeout in seconds, greater than zero (default 600)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="Authorize one provider")
    login.add_argument("provider", choices=(*AuthPaths.providers(), "all"))
    login.add_argument(
        "--headless",
        action="store_true",
        help="Do not open a visible window (only works with an already logged-in profile)",
    )
    login.add_argument(
        "--no-confirm",
        action="store_true",
        help="Do not wait for the terminal confirmation; auto-detect the token",
    )
    login.add_argument(
        "--cdp-url",
        help=("Connect to an already running Chrome over CDP, for example http://127.0.0.1:9222"),
    )
    login.add_argument(
        "--no-export",
        action="store_true",
        help="Save the token store but do not write upstream files",
    )

    sub.add_parser("status", help="Show captured token status")
    export = sub.add_parser("export", help="Write provider-specific files from the token store")
    export.add_argument(
        "provider", nargs="?", choices=("deepseek", "qwen", "glm", "all"), default="all"
    )

    profile = sub.add_parser(
        "profile",
        help="Encrypted export/import of saved auth data (separate from legacy `export`)",
    )
    profile_sub = profile.add_subparsers(dest="profile_command", required=True)
    profile_export = profile_sub.add_parser(
        "export", help="Write an encrypted archive of browser profiles and tokens"
    )
    profile_export.add_argument(
        "--provider", choices=PROFILE_PROVIDER_CHOICES, default="all", help="Providers to include"
    )
    profile_export.add_argument("--out", required=True, help="Destination archive file")
    profile_import = profile_sub.add_parser(
        "import", help="Restore providers from an encrypted archive"
    )
    profile_import.add_argument(
        "--in", dest="infile", required=True, help="Archive file to restore"
    )
    profile_import.add_argument(
        "--provider", choices=PROFILE_PROVIDER_CHOICES, default="all", help="Providers to restore"
    )
    profile_import.add_argument(
        "--force",
        action="store_true",
        help="Back up and replace existing browser profiles instead of refusing",
    )

    clear = sub.add_parser(
        "clear",
        help="Remove stored credentials for a provider (tokens, browser profile, exports, env)",
    )
    clear.add_argument("--provider", required=True, choices=(*PROVIDERS, ALL_PROVIDERS))
    clear.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be removed without changing anything",
    )
    clear.add_argument(
        "--yes",
        action="store_true",
        help="Do not ask for interactive confirmation",
    )
    clear.add_argument(
        "--include-ca",
        action="store_true",
        help="Also delete the file referenced by GIGA_CA_BUNDLE",
    )
    clear.add_argument(
        "--env-file",
        help="Path to the .env file to clean (default: .env in the current directory)",
    )
    return parser


async def _run_login(args: argparse.Namespace, paths: AuthPaths, store: TokenStore) -> int:
    providers = _login_providers(args.provider, headless=args.headless)
    if args.provider == "all" and args.headless and "arena" not in providers:
        print(
            "[arena] Пропущено в headless-режиме: требуется видимый Chrome "
            "для Cloudflare/reCAPTCHA."
        )
    failures = 0
    for provider in providers:
        cdp_url = (args.cdp_url or "").strip() or None
        notice = auth_direct_notice(provider, auth_env()) if cdp_url is None else None
        if notice:
            print(f"[{provider}] WARNING: {notice}", file=sys.stderr)
        try:
            await _login_one(
                provider,
                paths,
                store,
                args.headless,
                export_files=not args.no_export,
                require_confirmation=not args.no_confirm,
                cdp_url=cdp_url,
                allow_skip=args.provider == "all",
            )
        except AuthCaptureError as exc:
            failures += 1
            print(f"[{provider}] ERROR: {exc}", file=sys.stderr)
    _print_status(store, paths)
    return 1 if failures else 0


def _run(args: argparse.Namespace) -> int:
    try:
        paths = _paths(args)
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        if isinstance(exc, (OSError, UnicodeDecodeError)):
            print(f"ERROR: cannot read .env: {_describe_read_error(exc)}", file=sys.stderr)
        else:
            print(f"ERROR: cannot resolve auth paths: {exc}", file=sys.stderr)
        return 1
    store = TokenStore(paths.store)

    if args.command == "login":
        return asyncio.run(_run_login(args, paths, store))

    if args.command == "profile":
        return _run_profile(args, paths)

    if args.command == "status":
        _print_status(store, paths)
        return 0

    if args.command == "export":
        try:
            if args.provider == "all":
                result = export_all(store, paths)
            else:
                from .exporters import export_provider

                files = export_provider(store, paths, args.provider)
                result = {args.provider: [str(path) for path in files]} if files else {}
        except (OSError, UnicodeError, AuthStoreError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if not result:
            print("Nothing to export: run `freeproxy-auth login ...` first.")
            return 1
        for provider, files in result.items():
            print(f"[{provider}]")
            for file in files:
                print(f"  {file}")
        return 0

    if args.command == "clear":
        try:
            cleanup_plan = plan(
                paths=paths,
                provider=args.provider,
                env_file=args.env_file,
                include_ca=args.include_ca,
                dry_run=args.dry_run,
            )
        except CleanupError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        print(render_plan(cleanup_plan))
        if cleanup_plan.env_read_error is not None:
            outcome = execute(cleanup_plan)
            print(render_outcome(outcome))
            _audit(
                paths,
                action="clear",
                providers=cleanup_plan.providers,
                outcome="errors",
                affected=outcome.removed,
                dry_run=cleanup_plan.dry_run,
            )
            return 1
        if cleanup_plan.dry_run:
            try:
                dry_outcome = execute(cleanup_plan)
            except KeyboardInterrupt:
                _audit(
                    paths,
                    action="clear",
                    providers=cleanup_plan.providers,
                    outcome="interrupted",
                    affected=_planned_targets(cleanup_plan),
                    dry_run=True,
                )
                raise
            print(render_outcome(dry_outcome))
            _audit(
                paths,
                action="clear",
                providers=cleanup_plan.providers,
                outcome="dry-run",
                affected=dry_outcome.would_remove,
                dry_run=True,
            )
            return 1 if dry_outcome.errors else 0
        if not has_changes(cleanup_plan):
            print("Nothing to remove.")
            _audit(
                paths,
                action="clear",
                providers=cleanup_plan.providers,
                outcome="nothing",
                affected=_planned_targets(cleanup_plan),
            )
            return 0
        if not args.yes:
            phrase = cleanup_plan.confirmation_phrase
            print(f"\nType '{phrase}' to remove these credentials, or anything else to abort:")
            try:
                answer = _read_line()
            except KeyboardInterrupt:
                _audit(
                    paths,
                    action="clear",
                    providers=cleanup_plan.providers,
                    outcome="interrupted",
                    affected=_planned_targets(cleanup_plan),
                )
                raise
            except (EOFError, OSError):
                answer = ""
            if not is_confirmed(answer, cleanup_plan):
                print("Aborted: no changes made.")
                _audit(
                    paths,
                    action="clear",
                    providers=cleanup_plan.providers,
                    outcome="cancelled",
                    affected=_planned_targets(cleanup_plan),
                )
                return 0
        try:
            outcome = execute(cleanup_plan)
        except KeyboardInterrupt:
            _audit(
                paths,
                action="clear",
                providers=cleanup_plan.providers,
                outcome="interrupted",
                affected=_planned_targets(cleanup_plan),
            )
            raise
        print(render_outcome(outcome))
        clear_outcome = "errors" if outcome.errors else ("partial" if outcome.warnings else "ok")
        _audit(
            paths,
            action="clear",
            providers=cleanup_plan.providers,
            outcome=clear_outcome,
            affected=outcome.removed,
        )
        return 1 if outcome.errors else 0

    return 1


def main(argv: list[str] | None = None) -> None:
    make_output_robust()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        raise SystemExit(_run(args))
    except KeyboardInterrupt:
        print("\nCancelled.")
        raise SystemExit(130) from None
    except VaultAuthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3) from None
    except (AuthCaptureError, AuthStoreError, CleanupError, VaultError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
