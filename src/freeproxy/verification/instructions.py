from __future__ import annotations

from .models import VerificationAction, VerificationReason

_REASON_LABELS = {
    VerificationReason.CAPTCHA: "captcha challenge",
    VerificationReason.WAF: "WAF challenge",
    VerificationReason.AUTH: "expired authorization",
    VerificationReason.WAF_IP: "IP-level WAF block",
}

_PROVIDER_NAMES = {
    "glm": "GLM / Z.AI",
    "qwen": "Qwen Chat",
    "deepseek": "DeepSeek Web",
    "arena": "Arena.ai",
    "giga": "GigaChat",
}


def reason_label(reason: VerificationReason | str) -> str:
    value = VerificationReason(reason)
    return _REASON_LABELS[value]


def provider_name(provider: str) -> str:
    return _PROVIDER_NAMES.get(provider, provider)


def error_code_for(reason: VerificationReason | str) -> str:
    value = VerificationReason(reason)
    if value is VerificationReason.AUTH:
        return "auth_required"
    if value is VerificationReason.CAPTCHA:
        return "captcha_required"
    # Both a browser WAF challenge and an IP-level block are surfaced as
    # waf_challenge; only the latter lacks a browser command.
    return "waf_challenge"


def instruction_for(
    provider: str,
    reason: VerificationReason | str,
    action: VerificationAction | str,
) -> str:
    reason_value = VerificationReason(reason)
    action_value = VerificationAction(action)
    name = provider_name(provider)

    if (
        provider == "glm"
        and reason_value is VerificationReason.AUTH
        and action_value is VerificationAction.NONE
    ):
        return (
            "GLM: native-провайдер не станет chat-capable после удаления legacy "
            "solver, поэтому вход в аккаунт сам по себе не поможет: gateway никогда "
            "не передаёт captcha_verify_param. Используйте DeepSeek, Qwen или "
            "другого провайдера; HITL-сессия для GLM не создаётся."
        )
    if provider == "glm" and reason_value is VerificationReason.WAF:
        return (
            "GLM: WAF-проверка не решается браузерным профилем без "
            "captcha_verify_param — native GLM не станет chat-capable, HITL-сессия "
            "не создаётся. Используйте DeepSeek, Qwen или другого провайдера."
        )
    if provider == "glm" and reason_value is VerificationReason.CAPTCHA:
        return (
            "GLM: автоматическое решение captcha не поддерживается. FreeProxyAPI не "
            "выдаёт captcha_verify_param, а HITL не может его получить. Используйте "
            "DeepSeek, Qwen или другого провайдера и уберите GLM из маршрута."
        )
    if action_value is VerificationAction.ENV_CONFIG:
        if provider == "giga":
            return (
                "GigaChat использует официальный OAuth и не имеет браузерного профиля. "
                "Обновите GIGA_AUTH_KEY или GIGA_CLIENT_ID/GIGA_CLIENT_SECRET (и "
                "GIGA_CA_BUNDLE при необходимости), затем перезапустите шлюз."
            )
        return f"{name}: обновите переменные окружения провайдера в .env и перезапустите шлюз."
    if reason_value is VerificationReason.WAF_IP:
        return (
            f"{name} заблокировал IP на уровне WAF. Браузер и повторный вход не помогут: "
            "подождите, смените сеть/прокси или обратитесь в поддержку провайдера."
        )
    if action_value is VerificationAction.WAIT:
        return f"{name}: дождитесь снятия ограничения upstream и повторите запрос позже."
    if action_value is VerificationAction.NONE:
        return (
            f"{name}: нет ручного действия, которое решит проблему; используйте "
            "другого провайдера или повторите запрос позже."
        )
    if action_value is VerificationAction.BROWSER_LOGIN:
        return (
            f"Откройте профиль {name} в обычном Chrome, войдите в аккаунт, "
            "отправьте тестовое сообщение и вернитесь в терминал для подтверждения. "
            "Пароль и капчу проходите вручную."
        )
    return (
        f"Откройте профиль {name} в обычном Chrome и пройдите проверку вручную "
        "(слайдер/captcha/Cloudflare). Ничего не обходится автоматически. "
        "После успешной проверки вернитесь в терминал и подтвердите действие."
    )


def hint_for(
    provider: str,
    reason: VerificationReason | str,
    action: VerificationAction | str,
) -> str:
    reason_value = VerificationReason(reason)
    action_value = VerificationAction(action)
    name = provider_name(provider)
    if (
        provider == "glm"
        and reason_value is VerificationReason.AUTH
        and action_value is VerificationAction.NONE
    ):
        return (
            "Native GLM is not chat-capable after the legacy solver removal: a login "
            "alone does not make requests succeed and the gateway never sends "
            "captcha_verify_param. Use DeepSeek, Qwen or another provider; no HITL "
            "session is created for GLM."
        )
    if provider == "glm" and reason_value is VerificationReason.WAF:
        return (
            "GLM WAF challenges cannot be solved with a browser profile without "
            "captcha_verify_param: native GLM is not chat-capable and no HITL "
            "session is created. Use DeepSeek, Qwen or another provider."
        )
    if provider == "glm" and reason_value is VerificationReason.CAPTCHA:
        return (
            "GLM automatic captcha solving is not supported: FreeProxyAPI does not "
            "mint captcha_verify_param. Use DeepSeek, Qwen or another provider."
        )
    if action_value is VerificationAction.ENV_CONFIG:
        if provider == "giga":
            return (
                "Update GIGA_AUTH_KEY or GIGA_CLIENT_ID/GIGA_CLIENT_SECRET in .env, "
                "then restart the gateway."
            )
        return (
            f"Update the {name} credentials in .env, then restart the gateway. "
            "No browser action can fix this."
        )
    if action_value is VerificationAction.WAIT or reason_value is VerificationReason.WAF_IP:
        return (
            f"{name} blocked or throttled this request at the network/WAF level. "
            "Wait, change the network, or contact the provider; a browser profile "
            "cannot resolve it."
        )
    if action_value is VerificationAction.NONE:
        return f"{name} has no actionable manual step; retry later."
    if reason_value is VerificationReason.AUTH:
        return (
            f"Run `uv run freeproxy-verify --provider {provider}` to refresh the "
            f"{name} browser session."
        )
    return (
        f"Run `uv run freeproxy-verify --provider {provider}` and complete the "
        "challenge manually in the opened browser profile."
    )


def provider_not_configured_instruction(
    provider: str,
    action: VerificationAction | str | None = None,
) -> str:
    """Instruction for a missing credential store (no HITL session is created)."""
    action_value = VerificationAction(action) if action is not None else None
    name = provider_name(provider)
    if provider == "glm":
        return (
            "GLM: native-провайдер не станет chat-capable после удаления legacy "
            "solver, поэтому вход в аккаунт сам по себе не поможет: gateway никогда "
            "не передаёт captcha_verify_param. Используйте DeepSeek, Qwen или "
            "другого провайдера; HITL-сессия для GLM не создаётся."
        )
    if provider == "giga":
        return (
            "GigaChat использует официальный OAuth и не имеет браузерного профиля. "
            "Обновите GIGA_AUTH_KEY или GIGA_CLIENT_ID/GIGA_CLIENT_SECRET в .env (и "
            "GIGA_CA_BUNDLE при необходимости), затем перезапустите шлюз."
        )
    if provider == "yandex" or action_value is VerificationAction.ENV_CONFIG:
        return (
            f"{name}: обновите ключи/переменные окружения провайдера в .env и перезапустите шлюз."
        )
    return (
        f"{name}: нет доступных учётных данных. Выполните "
        f"`uv run freeproxy-auth login {provider}`, затем проверьте статус "
        "командой `uv run freeproxy-auth status`."
    )


def provider_not_configured_hint(
    provider: str,
    action: VerificationAction | str | None = None,
) -> str:
    """Hint for a missing credential store (no HITL session or verify command)."""
    action_value = VerificationAction(action) if action is not None else None
    name = provider_name(provider)
    if provider == "glm":
        return (
            "Native GLM is not chat-capable after the legacy solver removal: a login "
            "alone does not make requests succeed and the gateway never sends "
            "captcha_verify_param. Use DeepSeek, Qwen or another provider; no HITL "
            "session is created for GLM."
        )
    if provider == "giga":
        return (
            "Update GIGA_AUTH_KEY or GIGA_CLIENT_ID/GIGA_CLIENT_SECRET in .env, "
            "then restart the gateway."
        )
    if provider == "yandex" or action_value is VerificationAction.ENV_CONFIG:
        return (
            f"Update the {name} credentials in .env, then restart the gateway. "
            "No browser action can fix this."
        )
    return (
        f"Run `uv run freeproxy-auth login {provider}`, then check "
        f"`uv run freeproxy-auth status` to confirm the {name} credentials."
    )
