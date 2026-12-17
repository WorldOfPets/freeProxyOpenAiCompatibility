"""Interactive Smart Setup flow.

The wizard orchestrates the six stages and the recovery menu. It performs no
real work itself: each stage delegates to the existing CLIs through the small
helper modules in this package. It is written so the whole flow can be driven
without a real terminal (``interactive=False`` / ``assume_yes=True``) and with
an injected ``httpx`` transport for network-free tests.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx

from ..check import render as render_report
from ..config import env_value, is_placeholder_key
from ..doctor import ERROR, WARN, Finding, summarize
from ..doctor import render as render_findings
from ..up import merged_env, parse_port, read_dotenv
from . import clients, providers, recovery
from .checks import run_preflight
from .clients import DEFAULT_API_KEY_ENV
from .envfile import ensure_environment, inspect_env
from .errors import InitializerError, WizardCancelled
from .launch import gateway_origin, start_or_reuse_gateway
from .ui import Console, banner, is_interactive
from .verify import VerifyOutcome, verify_gateway

TOTAL_STAGES = 6

# Used by automatic checks: chat runs only when /readyz reports a ready gateway.
READYZ_CHAT_SKIP_REASON = "readyz не готов"

STAGE_TITLES = (
    "Проверка окружения",
    "Подготовка конфигурации (.env)",
    "Выбор и авторизация провайдеров",
    "Настройка AI-клиента",
    "Первый запуск шлюза",
    "Проверка работоспособности",
)


def _print_findings(
    console: Console, findings: Sequence[Finding], *, only_problems: bool = False
) -> None:
    for item in findings:
        if only_problems and item.level not in {WARN, ERROR}:
            continue
        text = f"{item.check}: {item.message}"
        if item.level == ERROR:
            console.error(text, item.hint)
        elif item.level == WARN:
            console.warn(text, item.hint)
        else:
            console.ok(text)


def _is_repairable_placeholder(item: Finding) -> bool:
    """A public key that stage 2 will replace with a generated one.

    The doctor is strict about placeholders, but the first-run wizard repairs
    them in the next stage. The finding carries a structural ``repairable``
    marker so stage 1 never has to parse message text.
    """
    return item.level == ERROR and item.repairable


class Wizard:
    """Drives the six-stage setup and the recovery menu."""

    def __init__(
        self,
        *,
        cwd: Path | None = None,
        console: Console | None = None,
        interactive: bool | None = None,
        assume_yes: bool = False,
        dry_run: bool = False,
        input_fn: Callable[[str], str] | None = None,
        transport: httpx.BaseTransport | None = None,
        allow_insecure_http: bool = False,
    ) -> None:
        self.cwd = (cwd if cwd is not None else Path.cwd()).resolve()
        self.console = console if console is not None else Console()
        self.interactive = is_interactive() if interactive is None else interactive
        self.assume_yes = assume_yes
        self.dry_run = dry_run
        self._input = input_fn if input_fn is not None else input
        self.transport = transport
        self.allow_insecure_http = allow_insecure_http

    def _env_sources(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return ``(process env, .env values)`` without merging them.

        GigaChat resolution needs both sources separately: a blank process
        value is an explicit empty value, while a blank ``.env`` value means
        "unset" and falls through to its alias.
        """
        return dict(os.environ), read_dotenv(self.cwd)

    def _process_placeholder_names(self) -> list[str]:
        """Names of placeholder client/admin variables in the process env.

        Stage 2 repairs only ``.env``; a placeholder exported in the shell keeps
        winning over the repaired file, so the wizard must not promise a repair
        or tell the user to delete ``.env``.
        """
        process_env, _ = self._env_sources()
        names: list[str] = []
        for name in ("FP_API_KEYS", "FP_ADMIN_API_KEY"):
            raw = env_value(process_env, name) or ""
            items = raw.split(",") if name == "FP_API_KEYS" else [raw]
            if any(is_placeholder_key(item.strip()) for item in items if item.strip()):
                names.append(name)
        return names

    # -- input helpers ---------------------------------------------------
    def _prompt(self, text: str) -> str:
        try:
            return self._input(text).strip()
        except EOFError:
            self.console.line()
            raise WizardCancelled() from None

    def _confirm(self, text: str, *, default: bool = False) -> bool:
        """Resolve a yes/no question without prompting when non-interactive.

        ``--yes`` means "use safe defaults", never "approve everything": a
        destructive action must be gated by its own explicit opt-in (for
        example ``--force``), not by this helper.
        """
        if self.assume_yes or not self.interactive:
            return default
        answer = self._prompt(f"{text} [{'Y/n' if default else 'y/N'}] ")
        if not answer:
            return default
        return answer.lower() in {"y", "yes", "д", "да"}

    def _warn_verify(self, outcome: VerifyOutcome) -> None:
        if outcome.warning:
            self.console.warn(outcome.warning)

    # -- public entry points --------------------------------------------
    def run(self) -> int:
        for line in banner():
            self.console.line(line)

        process_env, env_file = self._env_sources()
        state = recovery.detect_installation(
            self.cwd,
            process_env,
            include_network=not self.dry_run,
            env_file=env_file,
        )
        if state.is_first_run:
            return self._run_first_time()
        return self._run_recovery(state, merged_env(self.cwd))

    def run_check(self, *, include_chat: bool = False, probe_writes: bool = False) -> int:
        """``--check``: проверка без изменения файлов и без запроса в чат по умолчанию."""
        self.console.heading("Проверка FreeProxyAPI")
        raw = merged_env(self.cwd)
        preflight = run_preflight(
            self.cwd,
            include_network=True,
            probe_writes=probe_writes,
        )
        _print_findings(self.console, preflight.findings)
        counts = preflight.counts()
        self.console.line()
        self.console.info(
            f"Итог проверки: {counts['ok']} OK, {counts['warn']} предупр., "
            f"{counts['error']} ошибок."
        )

        process_env, env_file = self._env_sources()
        env_state = inspect_env(self.cwd, process_env, env_file)
        verify_ok = True
        if not env_state.has_client_key and not env_state.allow_anonymous:
            self.console.line()
            self.console.error(
                "Клиентский ключ не задан или является публичной заглушкой.",
                "Установка с публичным ключом не считается рабочей. Запустите "
                "`uv run freeproxy-init` (ключ будет заменён с бэкапом) или задайте "
                "FP_API_KEYS в .env.",
            )
            self.console.skip("Сквозной тест пропущен: в .env нет надёжного клиентского ключа.")
            verify_ok = False
        else:
            if not env_state.has_client_key:
                self.console.info(
                    "Анонимный режим: клиентский ключ не требуется (FP_ALLOW_ANONYMOUS=true)."
                )
            outcome = verify_gateway(
                self.cwd,
                raw,
                gateway_origin(raw),
                include_chat=include_chat,
                chat_skip_reason=(None if include_chat else "freeproxy-init --check без --chat"),
                allow_insecure_http=self.allow_insecure_http,
                transport=self.transport,
            )
            self._warn_verify(outcome)
            self.console.line()
            self.console.line(render_report(outcome.report))
            verify_ok = outcome.ok

        healthy = counts["error"] == 0 and verify_ok
        self.console.line()
        if healthy:
            self.console.ok("Проверка пройдена: критичных проблем не найдено.")
            return 0
        self.console.error("Есть проблемы — см. строки выше.")
        return 1

    # -- first-time flow -------------------------------------------------
    def _run_first_time(self) -> int:
        self.console.heading("Похоже, это первая установка. Запускаю мастер.")

        # Stage 1 ------------------------------------------------------
        self.console.stage(1, TOTAL_STAGES, STAGE_TITLES[0])
        self.console.progress(1, TOTAL_STAGES)
        try:
            effective_port = parse_port(env_value(merged_env(self.cwd), "FP_PORT"))
        except ValueError as exc:
            self.console.error(
                f"некорректный FP_PORT: {exc}.",
                "Исправьте FP_PORT в .env или окружении (целое число 1..65535) "
                "и запустите мастер снова. .env не изменялся.",
            )
            return 1
        process_placeholders = self._process_placeholder_names()
        if process_placeholders:
            self.console.error(
                f"{', '.join(process_placeholders)} в process environment содержит "
                "публичную заглушку.",
                "Удалите переменную из окружения (unset) или задайте реальный ключ, "
                "затем запустите мастер снова. Этап 2 исправляет только .env.",
            )
            return 1
        preflight = run_preflight(
            self.cwd,
            include_network=True,
            probe_writes=not self.dry_run,
        )
        repairable = [item for item in preflight.findings if _is_repairable_placeholder(item)]
        displayed = [item for item in preflight.findings if item not in repairable]
        _print_findings(self.console, displayed)
        for _item in repairable:
            self.console.warn("Публичный ключ-заглушка будет заменён на этапе 2 (с бэкапом .env).")
        blocking = [item for item in preflight.errors if item not in repairable]
        if blocking:
            self.console.line()
            self.console.error(
                "Найдены блокирующие проблемы. Исправьте их и запустите мастер снова."
            )
            return 1
        self.console.ok("Окружение в порядке (предупреждения не блокируют установку).")

        # Stage 2 ------------------------------------------------------
        self.console.stage(2, TOTAL_STAGES, STAGE_TITLES[1])
        self.console.progress(2, TOTAL_STAGES)
        if self.dry_run:
            plan = ensure_environment(self.cwd, port=effective_port, dry_run=True)
            self.console.info(f"[dry-run] .env: {plan.path} ({plan.action}); ключи не печатаются.")
        else:
            self.console.line(
                "Создаю или проверяю .env (ключи генерируются безопасно, не печатаются)..."
            )
            try:
                plan = ensure_environment(self.cwd, port=effective_port)
            except Exception as exc:  # UpError and friends
                return self._fail(exc)
            process_env, env_file = self._env_sources()
            env_state = inspect_env(self.cwd, process_env, env_file)
            action_text = {
                "create": "создан новый .env",
                "existing": "использован существующий .env",
                "repaired": "ключи в существующем .env исправлены (бэкап рядом)",
                "overwrite": "перезаписан .env (с бэкапом)",
            }.get(plan.action, plan.action)
            self.console.ok(f".env: {action_text}.")
            self.console.info(env_state.summary())
            if not env_state.has_client_key:
                if env_state.allow_anonymous:
                    self.console.warn(
                        "Анонимный режим (FP_ALLOW_ANONYMOUS=true): ключ не генерируется."
                    )
                else:
                    self.console.line()
                    self.console.error(
                        "В .env нет надёжного клиентского ключа: значение пустое или "
                        "похоже на публичную заглушку.",
                        "Мастер не запускает шлюз с публичным ключом. Удалите .env и "
                        "запустите мастер снова либо задайте FP_API_KEYS вручную.",
                    )
                    return 1

        # Stage 3 ------------------------------------------------------
        self.console.stage(3, TOTAL_STAGES, STAGE_TITLES[2])
        self.console.progress(3, TOTAL_STAGES)
        self._stage_providers()

        # Stage 4 ------------------------------------------------------
        self.console.stage(4, TOTAL_STAGES, STAGE_TITLES[3])
        self.console.progress(4, TOTAL_STAGES)
        self._stage_clients(dry_run=self.dry_run)

        # Stage 5 ------------------------------------------------------
        self.console.stage(5, TOTAL_STAGES, STAGE_TITLES[4])
        self.console.progress(5, TOTAL_STAGES)
        launch_result = self._stage_launch()
        if launch_result is None:
            # dry-run or declined/failed: stop gracefully.
            self.console.line()
            self.console.warn("Запуск шлюза не выполнен. Установка не завершена.")
            return 0 if self.dry_run else 1

        # Stage 6 ------------------------------------------------------
        self.console.stage(6, TOTAL_STAGES, STAGE_TITLES[5])
        self.console.progress(6, TOTAL_STAGES)
        return self._stage_verify()

    # -- stage helpers ---------------------------------------------------
    def _stage_providers(self) -> bool:
        process_env, env_file = self._env_sources()
        overview = recovery.provider_overview(self.cwd, process_env, env_file)
        self.console.line("Провайдеры:")
        for index, (_name, label, configured, detail) in enumerate(overview, start=1):
            mark = "настроен" if configured else "не настроен"
            self.console.line(f"  {index}. {label}: {mark} — {detail}")

        pending = [name for name, _label, configured, _detail in overview if not configured]
        pending_auth = [name for name in pending if name in providers.AUTH_PROVIDERS]
        if not pending_auth:
            self.console.ok("Все браузерные провайдеры уже авторизованы (или не требуются).")
            return True

        if self.dry_run:
            self.console.info(
                "[dry-run] при выборе выполнится вход в браузере: " + ", ".join(pending_auth)
            )
            return False

        if self.assume_yes:
            self.console.skip(
                "Режим --yes: вход в браузере пропущен — он требует ручного входа. "
                "Выполните `uv run freeproxy-auth login <provider>` позже."
            )
            return False

        if not self.interactive:
            self.console.skip(
                "Не-интерактивный режим: вход в браузере пропущен. "
                "Выполните `uv run freeproxy-auth login <provider>` позже."
            )
            return False

        self.console.line()
        self.console.line(
            "Вход в браузере доступен для DeepSeek, Qwen, GLM. "
            "GigaChat настраивается через GIGA_* в .env."
        )
        choice = self._prompt(
            "Введите номера провайдеров для входа через запятую (Enter — пропустить): "
        )
        if not choice:
            self.console.skip("Вход в провайдеры пропущен.")
            return False

        selected: list[str] = []
        for token in choice.replace(" ", "").split(","):
            if not token or not token.isdigit():
                continue
            index = int(token)
            if 1 <= index <= len(overview):
                name = overview[index - 1][0]
                if name in providers.AUTH_PROVIDERS:
                    selected.append(name)
        if not selected:
            self.console.warn("Не выбран ни один провайдер с поддержкой входа.")
            return False

        any_ok = False
        for name in selected:
            self.console.line()
            self.console.info(f"Вход для {providers.PROVIDER_LABELS[name]}...")
            code = self._auth_login(name)
            if code == 0:
                self.console.ok(f"{providers.PROVIDER_LABELS[name]}: вход выполнен.")
                any_ok = True
            else:
                self.console.error(
                    f"{providers.PROVIDER_LABELS[name]}: вход не удался (код {code}).",
                    "Можно продолжить и повторить позже или выбрать другого провайдера.",
                )
        return any_ok

    def _auth_login(self, name: str) -> int:
        try:
            raw = merged_env(self.cwd)
            return providers.run_auth_login(name, store=providers.store_path(self.cwd, raw))
        except WizardCancelled:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            self.console.error(f"Ошибка входа: {exc}")
            return 1

    def _stage_clients(self, *, dry_run: bool) -> bool:
        choices = clients.client_choices()
        configured = [c for c in choices if c.configured]
        self.console.line("AI-клиенты:")
        for client in choices:
            mark = "настроен" if client.configured else "не настроен"
            self.console.line(f"  {client.name} ({client.display_name}): {mark}")

        if dry_run:
            self.console.info("[dry-run] при выборе выполнится `freeproxy-setup --agent <name>`.")
            return False

        if self.assume_yes:
            self.console.skip(
                "Режим --yes: настройка AI-клиентов пропущена. "
                "Выполните `uv run freeproxy-setup --agent <name>` позже."
            )
            return False

        if not self.interactive:
            if configured:
                self.console.skip(
                    "Не-интерактивный режим: настройка клиентов пропущена "
                    "(уже настроены: " + ", ".join(c.name for c in configured) + ")."
                )
            else:
                self.console.skip(
                    "Не-интерактивный режим: настройка клиентов пропущена. "
                    "Выполните `uv run freeproxy-setup --agent <name>` позже."
                )
            return False

        process_env, env_file = self._env_sources()
        env_state = inspect_env(self.cwd, process_env, env_file)
        if not env_state.has_client_key and env_state.allow_anonymous:
            self.console.skip(
                "Анонимный режим: настройка AI-клиентов пропущена — клиенту нужен ключ. "
                "Настройте FP_API_KEYS или клиент вручную."
            )
            return False

        self.console.line()
        choice = self._prompt(
            "Каких клиентов настроить? Имена через запятую (например codex; Enter — пропустить): "
        )
        if not choice:
            self.console.skip("Настройка AI-клиентов пропущена.")
            return False

        names = [token.strip() for token in choice.replace(" ", ",").split(",") if token.strip()]
        known = [name for name in dict.fromkeys(names) if clients.is_known_client(name)]
        unknown = [name for name in names if not clients.is_known_client(name)]
        for name in unknown:
            self.console.warn(f"Неизвестный клиент «{name}» — пропускаю.")

        if not known:
            return False
        if not self._confirm("Настроить: " + ", ".join(known) + "?", default=True):
            self.console.skip("Настройка клиентов отменена.")
            return False

        base_url = gateway_origin(merged_env(self.cwd)) + "/v1"
        configured_names = {client.name for client in configured}
        any_ok = False
        for name in known:
            if name in configured_names:
                self.console.info(f"{name}: уже настроен — обновляю с бэкапом.")
            code = clients.configure_client(
                name,
                base_url=base_url,
                api_key_env=DEFAULT_API_KEY_ENV,
                yes=True,
                force=name in configured_names,
            )
            if code == 0:
                self.console.ok(f"{name}: настроен.")
                any_ok = True
            else:
                self.console.error(f"{name}: настройка не удалась (код {code}).")
        return any_ok

    def _stage_launch(self):
        raw = merged_env(self.cwd)
        origin = gateway_origin(raw)
        if self.dry_run:
            self.console.info(f"[dry-run] шлюз будет запущен на {origin} (если ещё не запущен).")
            return None
        self.console.line(f"Проверяю шлюз на {origin}...")
        try:
            result = start_or_reuse_gateway(cwd=self.cwd, raw=raw)
        except InitializerError as exc:
            self.console.error(exc.message, exc.hint)
            return None
        if result.already_running:
            self.console.ok(f"Шлюз уже работает на {origin} — переиспользую.")
        else:
            self.console.ok(f"Шлюз запущен на {origin}. Лог: {result.log_path}")
        return result

    def _stage_verify(self) -> int:
        raw = merged_env(self.cwd)
        origin = gateway_origin(raw)
        include_chat, skip_reason = self._chat_plan()
        if include_chat:
            # The real decision is made against /readyz inside run_checks.
            skip_reason = READYZ_CHAT_SKIP_REASON
        if self.dry_run:
            self.console.info(f"[dry-run] проверка health/readyz/models на {origin}.")
            if include_chat:
                self.console.info(
                    "[dry-run] chat будет отправлен только если /readyz покажет "
                    "готового провайдера."
                )
            else:
                self.console.skip(f"Chat-проверка не будет отправлена: {skip_reason}.")
            self.console.line()
            self.console.ok("План установки готов. Изменения не вносились (--dry-run).")
            return 0
        if include_chat:
            self.console.line(
                "Отправляю запросы health/readyz/models; chat — только если /readyz "
                "покажет готового провайдера..."
            )
        else:
            self.console.line("Отправляю реальные запросы (health, readyz, models)...")
            self.console.skip(f"Chat-проверка пропущена: {skip_reason}.")
        outcome = verify_gateway(
            self.cwd,
            raw,
            origin,
            include_chat=include_chat,
            chat_skip_reason=skip_reason,
            skip_chat_when_unready=True,
            allow_insecure_http=self.allow_insecure_http,
            transport=self.transport,
        )
        self._warn_verify(outcome)
        self.console.line()
        self.console.line(render_report(outcome.report))
        self.console.line()
        chat_skipped = any(
            check.name == "chat" and check.skipped for check in outcome.report.checks
        )
        if outcome.ok:
            if chat_skipped:
                self.console.heading("Готово: шлюз запущен.")
                self.console.ok(
                    "Шлюз отвечает на проверенные эндпоинты; chat-проверка "
                    f"пропущена ({skip_reason})."
                )
                self.console.info(
                    "Полная end-to-end проверка с реальным chat-запросом: `uv run freeproxy-check`."
                )
            else:
                self.console.heading("Готово: FreeProxyAPI работает.")
                self.console.ok("Шлюз отвечает на все проверенные эндпоинты.")
            return 0
        self.console.error(
            "Проверка не пройдена: " + ", ".join(outcome.failed_checks()) + ".",
            "Проверьте строки выше и журнал `uv run freeproxy-logs`.",
        )
        return 1

    def _chat_plan(self) -> tuple[bool, str | None]:
        """Whether the wizard may attempt a real chat request at all.

        ``--yes`` never sends chat. Otherwise the decision belongs to
        :func:`freeproxy.check.run_checks`: with ``skip_chat_when_unready`` it
        skips chat unless ``/readyz`` reports a ready provider. That covers
        providers outside the local status list (Yandex, Arena, demo) and a
        configured-but-broken upstream. An explicit
        ``freeproxy-init --check --chat`` is the user's own request and does not
        go through this helper.
        """
        if self.assume_yes:
            return False, "режим --yes: chat-запрос не отправляется"
        return True, None

    # -- recovery flow ---------------------------------------------------
    def _run_recovery(self, state: recovery.InstallationState, raw: dict[str, str]) -> int:
        self.console.heading("Найдена существующая установка.")
        for line in state.summary_lines():
            self.console.line(f"  {line}")
        if state.issues:
            self.console.line()
            for issue in state.issues:
                self.console.warn(issue)

        if self.dry_run:
            self.console.line()
            self.console.info(
                "[dry-run] Меню восстановления не запускается: любые изменения "
                "отключены. Запустите без --dry-run для выбора действий."
            )
            self.console.ok("План проверен. Изменения не вносились (--dry-run).")
            return 0

        if self.assume_yes:
            self.console.line()
            self.console.skip(
                "Режим --yes: меню восстановления пропущено. Запустите "
                "`freeproxy-init` без --yes, чтобы выбрать действие."
            )
            return 0

        if not self.interactive:
            self.console.line()
            self.console.skip(
                "Не-интерактивный режим: меню недоступно. "
                "Используйте `freeproxy-init --check` или отдельные команды."
            )
            return 0

        while True:
            self.console.line()
            self.console.line("Что сделать?")
            for index, (_key, label, description) in enumerate(recovery.MENU_ITEMS, start=1):
                self.console.line(f"  {index}. {label} — {description}")
            answer = self._prompt("Введите номер пункта (Enter — выход): ")
            if not answer:
                return 0
            key = self._menu_key(answer)
            if key is None:
                self.console.warn("Неизвестный пункт меню.")
                continue
            if key == "quit":
                self.console.ok("Выход без изменений.")
                return 0
            self._run_menu_action(key)

    @staticmethod
    def _menu_key(answer: str) -> str | None:
        text = answer.strip().lower()
        for index, (key, _label, _description) in enumerate(recovery.MENU_ITEMS, start=1):
            if text == str(index) or text == key:
                return key
        return None

    def _run_menu_action(self, key: str) -> None:
        try:
            if key == "check":
                self._menu_check()
            elif key == "fix":
                self._menu_fix()
            elif key == "provider":
                self._stage_providers()
            elif key == "client":
                self._stage_clients(dry_run=False)
            elif key == "models":
                self._menu_models()
            elif key == "api":
                self._menu_api()
            elif key == "diagnostics":
                self._menu_diagnostics()
        except WizardCancelled:
            raise
        except InitializerError as exc:
            self.console.error(exc.message, exc.hint)
        except Exception as exc:  # pragma: no cover - defensive
            self.console.error(f"Действие завершилось ошибкой: {exc}")

    def _menu_check(self) -> None:
        raw = merged_env(self.cwd)
        process_env, env_file = self._env_sources()
        preflight = run_preflight(self.cwd, include_network=True)
        _print_findings(self.console, preflight.findings)
        if inspect_env(self.cwd, process_env, env_file).has_client_key:
            include_chat, skip_reason = self._chat_plan()
            chat_skip_reason = skip_reason if not include_chat else READYZ_CHAT_SKIP_REASON
            outcome = verify_gateway(
                self.cwd,
                raw,
                gateway_origin(raw),
                include_chat=include_chat,
                chat_skip_reason=chat_skip_reason,
                skip_chat_when_unready=True,
                allow_insecure_http=self.allow_insecure_http,
                transport=self.transport,
            )
            self._warn_verify(outcome)
            self.console.line()
            self.console.line(render_report(outcome.report))

    def _menu_fix(self) -> None:
        raw = merged_env(self.cwd)
        done = recovery.safe_repairs(self.cwd, raw)
        for item in done:
            self.console.ok(item)

    def _menu_models(self) -> None:
        try:
            from ..models import main as models_main
        except Exception as exc:  # pragma: no cover
            self.console.error(f"Модуль моделей недоступен: {exc}")
            return
        models_main([])

    def _menu_api(self) -> None:
        raw = merged_env(self.cwd)
        process_env, env_file = self._env_sources()
        env_state = inspect_env(self.cwd, process_env, env_file)
        if not env_state.has_client_key and not env_state.allow_anonymous:
            self.console.warn("В .env нет клиентского ключа — проверка API невозможна.")
            return
        include_chat, skip_reason = self._chat_plan()
        chat_skip_reason = skip_reason if not include_chat else READYZ_CHAT_SKIP_REASON
        outcome = verify_gateway(
            self.cwd,
            raw,
            gateway_origin(raw),
            include_chat=include_chat,
            chat_skip_reason=chat_skip_reason,
            skip_chat_when_unready=True,
            allow_insecure_http=self.allow_insecure_http,
            transport=self.transport,
        )
        self._warn_verify(outcome)
        self.console.line(render_report(outcome.report))

    def _menu_diagnostics(self) -> None:
        from ..doctor import run_checks

        findings = run_checks(
            include_network=True,
            cwd=self.cwd,
            allow_insecure_http=self.allow_insecure_http,
        )
        self.console.line(render_findings(findings))
        counts = summarize(findings)
        self.console.info(
            f"Диагностика: {counts['ok']} OK, {counts['warn']} предупр., {counts['error']} ошибок."
        )

    def _fail(self, exc: Exception) -> int:
        message = getattr(exc, "message", str(exc))
        hint = getattr(exc, "hint", None)
        self.console.error(message, hint)
        return 1


def run_setup(
    *,
    cwd: Path | None = None,
    console: Console | None = None,
    interactive: bool | None = None,
    assume_yes: bool = False,
    dry_run: bool = False,
    input_fn: Callable[[str], str] | None = None,
    transport: httpx.BaseTransport | None = None,
    allow_insecure_http: bool = False,
) -> int:
    wizard = Wizard(
        cwd=cwd,
        console=console,
        interactive=interactive,
        assume_yes=assume_yes,
        dry_run=dry_run,
        input_fn=input_fn,
        transport=transport,
        allow_insecure_http=allow_insecure_http,
    )
    try:
        return wizard.run()
    except WizardCancelled as exc:
        wizard.console.line()
        wizard.console.warn(str(exc))
        return 130
    except KeyboardInterrupt:
        wizard.console.line()
        wizard.console.warn("Прервано пользователем (Ctrl+C).")
        return 130


def run_check(
    *,
    cwd: Path | None = None,
    console: Console | None = None,
    transport: httpx.BaseTransport | None = None,
    include_chat: bool = False,
    allow_insecure_http: bool = False,
) -> int:
    wizard = Wizard(
        cwd=cwd,
        console=console,
        interactive=False,
        transport=transport,
        allow_insecure_http=allow_insecure_http,
    )
    try:
        return wizard.run_check(include_chat=include_chat)
    except WizardCancelled as exc:
        wizard.console.warn(str(exc))
        return 130
    except KeyboardInterrupt:
        wizard.console.warn("Прервано пользователем (Ctrl+C).")
        return 130
