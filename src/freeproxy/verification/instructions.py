from __future__ import annotations

from .models import VerificationAction, VerificationReason

_REASON_LABELS = {
    VerificationReason.CAPTCHA: "Aliyun captcha",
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

    if action_value is VerificationAction.ENV_CONFIG:
        if provider == "giga":
            return (
                "GigaChat использует официальный OAuth и не имеет браузерного профиля. "
                "Обновите GIGA_AUTH_KEY или GIGA_CLIENT_ID/GIGA_CLIENT_SECRET (и "
                "GIGA_CA_BUNDLE при необходимости), затем перезапустите шлюз."
            )
        if provider == "glm" and reason_value is VerificationReason.CAPTCHA:
            return (
                "GLM: автоматический captcha solver не готов. Задайте "
                "FP_GLM_CAPTCHA_SOLVER=1 (legacy, по умолчанию выключен) и настройте "
                "FP_ALIYUN_CAPTCHA_ACCESS_KEY/FP_ALIYUN_CAPTCHA_SECRET_KEY (или "
                "FP_GLM_TOKENS_DB), затем перезапустите шлюз. HITL-путь не выдаёт "
                "captcha_verify_param."
            )
        return f"{name}: обновите переменные окружения провайдера в .env и перезапустите шлюз."
    if reason_value is VerificationReason.WAF_IP:
        return (
            f"{name} заблокировал IP на уровне WAF. Браузер и повторный вход не помогут: "
            "подождите, смените сеть/прокси или обратитесь в поддержку провайдера."
        )
    if action_value is VerificationAction.WAIT:
        return f"{name}: дождитесь снятия ограничения upstream и повторите запрос позже."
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
    if action_value is VerificationAction.ENV_CONFIG:
        if provider == "giga":
            return (
                "Update GIGA_AUTH_KEY or GIGA_CLIENT_ID/GIGA_CLIENT_SECRET in .env, "
                "then restart the gateway."
            )
        if provider == "glm" and reason_value is VerificationReason.CAPTCHA:
            return (
                "GLM automatic captcha solver is not ready. Set "
                "FP_GLM_CAPTCHA_SOLVER=1 (legacy, off by default) and configure "
                "FP_ALIYUN_CAPTCHA_ACCESS_KEY/FP_ALIYUN_CAPTCHA_SECRET_KEY (or "
                "FP_GLM_TOKENS_DB). HITL cannot mint captcha_verify_param; remove "
                "GLM from the route if it cannot be enabled."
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
