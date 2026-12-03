# Codex CLI

Статус: проверено с Codex CLI 0.80.0 2026-11-28 (один `exec`-промпт:
`codex-ok`). Текущий Codex 0.172.0 несовместим без моста.

## Предварительные требования

- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- У вас есть клиентский ключ из `FP_API_KEYS`.
- Node.js/npm для закреплённого запуска через `npx` или локально установленный
  Codex CLI 0.80.x.
- `~/.codex/config.toml` доступен для записи.

## 1. Настройка

```bash
uv run freeproxy-setup --agent codex --dry-run
uv run freeproxy-setup --agent codex
```

CLI записывает `~/.codex/config.toml`. Если файл уже существует, слияние идёт
по таблицам: отсутствующие таблицы `[model_providers.freeproxy]` и
`[profiles.freeproxy]` добавляются, существующие не дублируются, остальной
файл сохраняется. Существующие таблицы `freeproxy` не заменяются без
`--force`; `--force` переписывает только эти две таблицы и по-прежнему
отказывается от inline-определений и dotted keys. Невалидный TOML не трогается
даже с `--force`.

Точные значения для ручной настройки:

```toml
model = "coding"
model_provider = "freeproxy"

[model_providers.freeproxy]
name = "FreeProxyAPI"
base_url = "http://127.0.0.1:8080/v1"
env_key = "FREEPROXY_API_KEY"
wire_api = "chat"

[profiles.freeproxy]
model = "coding"
model_provider = "freeproxy"
```

`env_key` — это имя, а не значение: Codex читает ключ из окружения. Профиль
`freeproxy` полезен, когда не хочется менять глобальные
`model`/`model_provider`; выбирайте его опцией профиля вашей версии Codex.

## 2. Установка ключа API

```bash
export FREEPROXY_API_KEY="<client key>"
```

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

Ключ должен присутствовать в окружении процесса Codex. Не вставляйте его в
`config.toml`.

## 3. Проверка

Закрепите 0.80.0, чтобы более новый Codex в `PATH` не изменил wire-протокол:

```bash
npx -y @openai/codex@0.80.0 exec --skip-git-repo-check \
  "Reply with exactly: codex-ok"
```

Ожидаемый вывод содержит `codex-ok`. Если Codex 0.80.0 уже является `codex` в
вашем `PATH`, `codex exec --skip-git-repo-check ...` эквивалентен.
`--skip-git-repo-check` позволяет команде работать вне Git-репозитория.

## Модели

Сгенерированный файл по умолчанию использует `coding`. Замените `model` (и
`model` профиля) на любой alias шлюза:

- `auto` — GLM Flash → Qwen Max → DeepSeek Chat → Arena.
- `fast` — GLM Flash → Qwen Plus → DeepSeek Chat → Arena.
- `coding` — Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena.
- `reasoning` — DeepSeek Reasoner → GLM 5.3 → Qwen Max.
- `vision` — Qwen 3.8 Max → GLM-5v.
- `arena-ai` — Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat.
  Arena experimental (ToS/аккаунт risk), `tools: false`.

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Namespaced ID, например `glm/glm-4.7`, `qwen/qwen3.7-plus` и
`deepseek/deepseek-chat`, шлюз тоже принимает. Они обходят alias-fallback.

## Версии Codex и мосты

`wire_api = "chat"` работает в Codex до 0.80.x включительно. В 0.81–0.83 он
устарел, а в 0.84+ удалён: там Codex использует только Responses API. Шлюз
предоставляет `POST /v1/chat/completions`, а не `/v1/responses`, поэтому
текущие релизы Codex, например 0.172.0, не могут использовать этот конфиг
напрямую. Ожидайте ошибку конфигурации или запрос Responses, который шлюз не
может обслужить.

Два варианта:

1. **Закрепить 0.80.x** (проверено):

   ```bash
   npx -y @openai/codex@0.80.0
   ```

2. **Запустить мост Responses → Chat** перед шлюзом. Среди вариантов от
   сообщества — [LiteLLM](https://docs.litellm.ai/),
   [cliproxy-rs](https://github.com/search?q=cliproxy-rs&type=repositories)
   и
   [codex-proxy](https://github.com/search?q=codex-proxy&type=repositories).
   Эти мосты **не проверялись с этим шлюзом**; следуйте их собственной
   документации и держите мост на loopback.

`freeproxy-setup` проверяет `codex`, найденный в `PATH`, и печатает
предупреждение для 0.81–0.83 (устарел) и 0.84+ (не заработает). Предупреждение
не меняет код выхода. Если вы запускаете закреплённую старую версию через
`npx`, а в `PATH` стоит более новый `codex`, предупреждение может появиться,
хотя запуск через `npx` корректен; считайте его консервативным.

## Ограничения

- Проверен только один неинтерактивный `exec`-промпт. Интерактивный TUI,
  поведение streaming, вызовы инструментов и показ reasoning в эту проверку не
  входили.
- Tool calling шлюз пересылает, но вызовы инструментов в Codex 0.80.0 не
  проверялись.
- Нативные провайдеры понижают изображения до `[image]`.
- Обновление Codex может незаметно перейти границу 0.84; сохраняйте закрепление
  или используйте мост.
- Codex может кэшировать или показывать reasoning иначе, чем модели OpenAI;
  шлюз по-прежнему пересылает `reasoning_content`, только когда провайдер его
  присылает.

## Устранение неполадок

- **401 `invalid_api_key`** — Codex не видит `FREEPROXY_API_KEY` или значения
  нет в `FP_API_KEYS`. Убедитесь, что имя переменной в `env_key` совпадает с
  экспортированным именем.
- **404 `model_not_found`** — значение `model` не alias и не namespaced ID из
  `/v1/models`, либо в `base_url` нет `/v1`.
- **Codex отклоняет `wire_api`** — у вас 0.81+ (устарел) или 0.84+ (удалён).
  Закрепите 0.80.0 или используйте мост.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`;
  повторы Codex и циклы инструментов расходуют клиентские лимиты.
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz`, `/admin/status` и лог шлюза.
- **Streaming останавливается** — шлюз отправляет терминальное событие
  `stream_interrupted`; повторите или выберите прямую модель. Fallback возможен
  только до первого байта.
