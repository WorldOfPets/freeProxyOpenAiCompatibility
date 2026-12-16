# OpenCode V2: подключение FreeProxyAPI

Как подключить локальный шлюз FreeProxyAPI к OpenCode V2: быстрый запуск,
конфиг, выбор модели, мульти-агентная схема, проверка и разбор ошибок. Для
демо без входа и ключа есть [отдельный рецепт](opencode-demo-desktop.md).

## Быстрый запуск

Самый простой путь — одна команда: она готовит `.env` и поднимает шлюз.
OpenCode по умолчанию не запускается — добавьте `--opencode` или запустите его
отдельно.

```bash
uv run freeproxy-up
uv run freeproxy-up --opencode
```

Если шлюз уже запущен и в `.env` задан `FP_API_KEYS`:

```bash
uv run freeproxy-opencode
uv run freeproxy-opencode --dry-run
uv run freeproxy-opencode --model freeproxy/giga-ultra
```

При обычном запуске лаунчер `freeproxy-opencode`:

- проверяет `/health` и `/v1/models`;
- создаёт `opencode.jsonc` из [`examples/opencode.jsonc`](../examples/opencode.jsonc),
  если файла ещё нет;
- выставляет `FREEPROXY_API_KEY` для дочернего процесса (значение не печатается);
- запускает `opencode --standalone`.

`--dry-run` показывает команду, адрес шлюза и имя переменной, но не запускает
OpenCode и не трогает конфиг: файл не создаётся, не перезаписывается и не
бэкапится. `--dry-run --force` работает так же — `--force` игнорируется.

Обычный запуск и существующий `opencode.jsonc`:

- без `--force` файл не перезаписывается;
- с `--force` он заменяется с бэкапом `.bak-YYYYmmdd-HHMMSS` (занятое имя
  бэкапа — файл или даже висячая ссылка — пропускается в пользу `-1`, `-2`, …);
- с `--force` символические ссылки и любые не-файлы на месте `opencode.jsonc`
  не перезаписываются: лаунчер завершится ошибкой и попросит убрать их из
  проекта;
- без `--force` существующий `opencode.jsonc`, включая валидную символическую
  ссылку, считается готовым конфигом и пропускается; битая ссылка даёт ошибку,
  потому что файла фактически нет;
- read-only `opencode.jsonc` при `--force` заменяется (прежний режим
  сохраняется); если запись не удалась, временный файл и бэкап этой попытки
  удаляются.

Полная генерация конфига остаётся за `freeproxy-setup --agent opencode`. Ниже —
ручная настройка и объяснение полей.

> TUI OpenCode требует интерактивный терминал: `freeproxy-opencode` запускает
> его, только если stdin и stdout — TTY. В неинтерактивном окружении (CI, pipe,
> захваченный вывод) команда завершится с кодом `1` — используйте `--dry-run`,
> он печатает команду и не запускает OpenCode.

Полезные флаги: `--model freeproxy/giga-ultra`,
`--base-url http://127.0.0.1:8080/v1`, `--dry-run`, `--force`. Шлюз лаунчер не
запускает: если `/health` недоступен, он подскажет `uv run freeproxy`. Аргументы
после `--` передаются OpenCode как есть. Exit code: `0` — запуск или
`--dry-run`, `1` — ошибка конфигурации/шлюза/бинарника или неинтерактивный
терминал, `2` — неверные аргументы.

Для демо без ключа есть отдельные лаунчеры: `Запустить_демо.cmd` на Windows и
`./start-demo.sh` на Linux/macOS. Они читают `.env` так же, как шлюз, но для
своего процесса принудительно включают демо-режим, loopback и анонимный доступ,
ставят квоту `5`/сутки, очищают `FP_API_KEYS` и CORS и включают
`FP_DEMO_ONLY=1` — доступен только демо-провайдер. Остальные значения `.env`
сохраняются. Если `FP_DEMO_PROVIDER` задан не-true (например, `false`), лаунчер
откажется запускаться. Обычный запуск — `uv run freeproxy`. Подробнее:
[opencode-demo-desktop.md](opencode-demo-desktop.md).

Инструкция рассчитана на **OpenCode V2** (конфигурация `opencode.jsonc`,
провайдеры в `providers`, модели в `models`). Для V1 используйте
[гайд миграции](https://opencode.ai/docs/migrate-v1); этот провайдер в V1 не
тестировался.

## 1. Что должно работать

1. Все четыре browser store-провайдера авторизованы:
   `uv run freeproxy-auth login all` (Arena — только при локальном opt-in;
   `login all --headless` её пропускает). Yandex при необходимости добавляется
   через `uv run freeproxy-auth login yandex` (API key + folder ID).
2. Запущен FreeProxyAPI на `http://127.0.0.1:8080`.
3. Есть клиентский ключ из `FP_API_KEYS`.

Если токены ещё не захвачены:

```bash
uv run freeproxy-auth login all
uv run freeproxy
```

Отдельные bridge-процессы не нужны. Подробно — [auth.md](auth.md).

Проверка:

```bash
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

Если `/v1/models` вернул `401`, ключ не совпадает с `FP_API_KEYS`. Если
`/readyz` вернул `503` — проверьте `uv run freeproxy-auth status` и логи
провайдера.

## 2. Конфигурация OpenCode

Скопируйте готовый пример в проект, из которого запускаете OpenCode:

```bash
cp examples/opencode.jsonc ./opencode.jsonc
```

Или создайте `opencode.jsonc` вручную:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "freeproxy/auto",
  "providers": {
    "freeproxy": {
      "name": "FreeProxyAPI",
      "env": ["FREEPROXY_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:8080/v1",
        "headerTimeout": 660000,
        "chunkTimeout": 660000
      },
      "compatibility": {
        "maxTokensField": "max_tokens",
        "streamUsage": false
      },
      "models": {
        "auto": {
          "name": "Auto (GLM → Qwen → DeepSeek)",
          "modelID": "auto",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"],
            "freeform": []
          },
          "limit": { "context": 128000, "output": 8192 }
        },
        "coding": {
          "name": "Coding (Qwen 3.7 Plus → GLM → DeepSeek)",
          "modelID": "coding",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"],
            "freeform": []
          },
          "limit": { "context": 128000, "output": 8192 }
        }
      }
    }
  }
}
```

Полный список моделей (`auto`, `fast`, `coding`, `reasoning`, `vision`,
`arena-ai`, `glm-flash`, `glm`, `qwen-max`, `qwen-plus`, `deepseek-chat`,
`deepseek-reasoner`, `giga-ultra`, `giga-3-pro`, `giga-3-lightning`,
`giga-2-max`, `giga-2-pro`, `giga-2`) — в
[`examples/opencode.jsonc`](../examples/opencode.jsonc).

Если OpenCode запускается не на той же машине, где шлюз, замените
`http://127.0.0.1:8080/v1` на доступный адрес (например,
`http://gateway.local:8080/v1`). Порт шлюза по умолчанию слушает только
loopback; для удалённого доступа нужен reverse proxy.

Важные поля:

| Поле | Значение |
|---|---|
| `providers.freeproxy.package` | `@opencode/ai/providers/openai-compatible` |
| `settings.baseURL` | `http://127.0.0.1:8080/v1` (обязательно с `/v1`) |
| `env` | имя переменной, из которой OpenCode берёт API-ключ |
| `modelID` | ID, который уйдёт в шлюз (`auto` или `glm/glm-4.7`) |
| `capabilities.tools` | `true` для tool calling |
| `capabilities.freeform` | `[]`, чтобы не отправлять lark/freeform tools |
| `compatibility.maxTokensField` | `max_tokens` для GLM/DeepSeek |
| `compatibility.reasoningField` | `reasoning_content` для reasoning-моделей |

`limit.context` и `limit.output` — приблизительные значения для UI OpenCode.
Реальный контекст зависит от upstream-модели; шлюз не увеличивает его.

## 3. Переменная с ключом

OpenCode не читает `.env` шлюза. Передайте ключ в окружении процесса OpenCode.

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<ключ из FP_API_KEYS>"
opencode
```

bash:

```bash
export FREEPROXY_API_KEY="<ключ из FP_API_KEYS>"
opencode
```

Если шлюз запущен в анонимном режиме (`FP_API_KEYS` пуст,
`FP_ALLOW_ANONYMOUS=true`), можно указать любое непустое значение:

```powershell
$env:FREEPROXY_API_KEY = "local"
```

Но для постоянной работы лучше всегда задавать настоящий ключ.

## 4. Выбор модели

В OpenCode:

```text
/models
```

Выберите `FreeProxyAPI` → `auto` или другую модель.

Через CLI:

```bash
opencode run --model freeproxy/auto "Объясни, что делает этот репозиторий"
opencode run --model freeproxy/coding "Напиши тест для rate limiter"
```

Важно: селектор использует `providerID/modelID` из конфига OpenCode
(`freeproxy/auto`), а не внутренний ID шлюза. Внутри `modelID` можно указать
`glm/glm-4.7`; тогда запрос пойдёт напрямую в GLM без alias-fallback.

## 5. Какие модели выбирать

| Задача | Модель OpenCode | Что внутри |
|---|---|---|
| Обычный чат | `freeproxy/auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| Быстрые ответы | `freeproxy/fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| Код, tool calling | `freeproxy/coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| Сложные рассуждения | `freeproxy/reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| Картинки | `freeproxy/vision` | Qwen 3.8 Max → GLM-5v |
| Arena (эксперим., local opt-in) | `freeproxy/arena-ai` | Arena → Qwen Max → DeepSeek Chat; tools не поддерживаются, Arena выключена по умолчанию |
| GigaChat (Сбер) | `freeproxy/giga-ultra` | GigaChat 3 Ultra (есть также `giga-3-pro`, `giga-2`) |
| Конкретный провайдер | `freeproxy/glm` и т.п. | без fallback |
| Демо без входа | `freeproxy-demo/pollinations-demo` | Pollinations Classic, только при `FP_DEMO_PROVIDER=true` |

Для агентной работы (Build) начните с `coding`. Если Qwen 3.7 Plus перегружен,
alias автоматически уйдёт в GLM 4.7 или DeepSeek Chat. В примере заголовок
`X-FreeProxy-Provider` не задан; для принудительного провайдера выбирайте
конкретную модель, например `glm`.

### Демо без авторизации

В [`examples/opencode.demo.jsonc`](../examples/opencode.demo.jsonc) есть отдельный
провайдер `freeproxy-demo`. Он появляется в `/models` как
`FreeProxyAPI Demo (no auth)` → `pollinations-demo` и работает, только если шлюз
запущен с `FP_DEMO_PROVIDER=true`. Браузерный вход и ключ upstream не нужны:
шлюз пропускает такие запросы анонимно. Это публичный best-effort сервис без
SLA: промпты могут логироваться третьей стороной, поэтому модель предназначена
только для короткой проверки установки.

Для самого быстрого старта демо-лаунчеры (`Запустить_демо.cmd` /
`./start-demo.sh`) сами скопируют
[`examples/opencode.demo.jsonc`](../examples/opencode.demo.jsonc) в корень
репозитория как `opencode.jsonc`, сохранив обычный конфиг как
`opencode.jsonc.normal-backup-N`. При ручном запуске скопируйте конфиг сами.
В этом конфиге демо-модель уже выбрана по умолчанию, а агент `demo` отключает
инструменты, заголовки и автоматическую компактацию — запрос остаётся
маленьким и не упирается в лимит upstream на размер промпта. Обычный
`examples/opencode.jsonc` сохраняет штатного агента `build` для реальной работы
с кодом. Ни корневой `opencode.jsonc`, ни `examples/opencode.jsonc` не содержат
демо-провайдера: он остаётся только в демо-конфиге.

Демо-лаунчеры ставят `FP_ANONYMOUS_DAILY_REQUESTS=5`, поэтому анонимный клиент
без ключа получает 5 запросов в сутки. Это отдельная настройка, её обычное
значение по умолчанию — `1000`; клиенты с ключом сохраняют
`FP_CLIENT_DAILY_REQUESTS`. Помимо `pollinations-demo`, в демо-конфиге есть
`demo-glm`, `demo-qwen`, `demo-deepseek` и `demo-giga` — это **не настоящие
модели этих сетей**, а демо-пункты, которые все отвечают через Pollinations.
Настоящие GLM/Qwen/DeepSeek/GigaChat требуют авторизации upstream: без токенов
или ключей шлюз не может получить от них ответ, поэтому для реальной работы
нужны `freeproxy-auth login ...` или `GIGA_AUTH_KEY`.

## Мульти-агентная схема

Готовый пример — [`examples/opencode-multi-agent.jsonc`](../examples/opencode-multi-agent.jsonc).
Скопируйте его в корень проекта как `opencode.jsonc`: primary `build` работает
на `freeproxy/auto`, а `explore`, `review` и `docs` получают собственные модели
через блок `agents`. Подробнее — в
[agents/opencode.md](agents/opencode.md#мульти-агентная-схема).

- `model` у субагента обязателен, иначе он наследует модель родителя и вся
  схема упирается в один лимит.
- `review` и `docs` не вызывают других субагентов, иначе через встроенного
  `general` можно обойти запрет `edit`/`shell`; `docs` редактирует только
  `docs/**`.
- `docs` использует `glm-flash` напрямую и не переезжает на Qwen при
  недоступности GLM.
- Поле верхнего уровня `model` задаёт модель для новой сессии; если сессия уже
  сохранила модель, переключитесь через `/models`.
- Плагин, выбирающий провайдера по имени агента/задачи, в пример не входит
  (issue #6).

## 6. Tool calling

Все провайдеры нативные, но tools эмулируются prompt-shim'ом, кроме Arena:

- **GLM**: нативный `glm.py` разбирает tool-call JSON и отдаёт `tool_calls`.
- **Qwen**: нативный `qwen.py` делает то же через встроенный browser-page.
- **DeepSeek**: нативный `deepseek.py` использует prompt-shim и защиту от
  утечки сломанной разметки.
- **Arena**: `supports_tools: false`; при непустом `tools` шлюз её не выбирает,
  поэтому prompt-shim ей не нужен. Демо-провайдер Pollinations, наоборот,
  допускается к tools-запросам и сам вычищает `tools`/`tool_choice` из payload.

В OpenCode у моделей выставлено `capabilities.tools: true`, кроме `arena-ai`:
у неё `tools: false`, потому что Arena не поддерживает нативный tool calling и
не маршрутизируется для запросов с непустым `tools`.
Arena выключена по умолчанию; чтобы использовать `arena-ai`, включите её
локально через `config/providers.local.json` (см.
[providers/arena-experimental.md](providers/arena-experimental.md#локальный-opt-in)).
Пока Arena выключена, `arena-ai` уходит в Qwen Max → DeepSeek Chat.
Для агентных задач используйте `coding`, а не `arena-ai`. Если модель начинает
«ломать» JSON tool call, попробуйте `coding` или конкретный
`qwen-plus`/`deepseek-chat`, а не `auto`.

При запросах с непустым `tools` шлюз пропускает провайдеров с
`supports_tools: false` (Arena), поэтому `auto`/`fast`/`coding` не уходят в
Arena и tool calling не деградирует на последнем кандидате. Если
tool-capable провайдеров нет, шлюз возвращает `503 provider_unavailable`.

## 7. Streaming и reasoning

- `stream: true` проходит через шлюз как SSE без переупаковки.
- Если провайдер оборвёт уже начатый стрим, шлюз пришлёт SSE-событие ошибки
  (`stream_interrupted`); OpenCode увидит незавершённый ответ, а не «успех».
- OpenCode получает `reasoning_content`, если провайдер его отдаёт и в модели
  задан `compatibility.reasoningField`.
- Нативные провайдеры по умолчанию работают stateless: создают upstream-сессию
  на каждый запрос, а история передаётся через `messages`. При включённом
  `chat_reuse` заголовок `x-agent-session` становится ключом диалога (хэшируется
  с identity клиента); для агентов рекомендуется передавать стабильный
  `X-Agent-Session` и возвращать assistant-ответ предыдущего хода. Подробно:
  [providers/sticky-chat.md](providers/sticky-chat.md).

## 8. Лимиты и 429

OpenCode — агент, он может делать несколько запросов подряд (tool loop,
subagents). Все они считаются в лимитах шлюза. По умолчанию на один API-ключ
разрешено 2 одновременных запроса (`FP_CLIENT_MAX_CONCURRENCY`).

Если пришёл `429`:

1. Посмотрите `Retry-After` и `X-RateLimit-Scope` в ответе.
2. Проверьте `/admin/limits` (нужен admin-ключ).
3. Уменьшите `FP_CLIENT_RPM`/`FP_GLOBAL_RPM` или увеличьте лимиты провайдеров,
   если upstream это позволяет.
4. Для срочной работы выберите конкретную модель со свободным провайдером:
   `/models` → `FreeProxyAPI` → `glm`/`qwen-max`/`deepseek-chat`.

`503` означает, что провайдер в cooldown, перегружен или upstream недоступен.
Проверьте `/readyz` и `docker compose logs`/лог шлюза.

## 9. Где лежит конфиг

| Сценарий | Файл |
|---|---|
| Только этот проект | `<проект>/opencode.jsonc` |
| Все проекты пользователя | `~/.config/opencode/opencode.jsonc` |
| Проект с несколькими пакетами | `opencode.jsonc` или `.opencode/opencode.jsonc` |

OpenCode читает конфиг и горячо перезагружает его. Переменные окружения
подхватываются при запуске процесса; после изменения `FREEPROXY_API_KEY`
перезапустите OpenCode/сервис.

## 10. Проверка без OpenCode

Сначала убедитесь, что сам провайдер работает через OpenAI SDK:

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="<ключ>")
for model in ("auto", "coding", "reasoning"):
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Ответь одним словом: ok"}],
        max_tokens=16,
    )
    print(model, response.choices[0].message.content)
```

Если SDK работает, а OpenCode — нет, проблема в `opencode.jsonc`,
`FREEPROXY_API_KEY` или версии OpenCode. Если не работает SDK, смотрите
`/readyz`, `/admin/status` и логи upstream'ов.

## 11. Частые ошибки

| Симптом | Причина / решение |
|---|---|
| `Model unavailable: freeproxy/auto` | В `models` нет ключа `auto` или провайдер не загрузился. Скопируйте полный пример. |
| `Cannot initialize provider ... baseURL` | В `settings.baseURL` пусто/опечатка; нужен `http://127.0.0.1:8080/v1`. |
| `401 invalid_api_key` | `FREEPROXY_API_KEY` не совпадает с `FP_API_KEYS`. |
| `404 model_not_found` | В `modelID` указан неизвестный namespace/модель. Сверьтесь с `/v1/models`. |
| `429` | Лимит клиента/шлюза/провайдера; смотрите `Retry-After`. |
| `503 provider_unavailable` | Upstream не отвечает или в cooldown; `/readyz`, затем логи upstream. |
| Пустой ответ / обрыв | Истекла сессия upstream'а или сработал его лимит. Переавторизуйте upstream, проверьте `/health`. |
| Tool call не приходит | Для GLM не включён `--agent-mode`; либо модель не поддерживает tools. |
| `OpenAI Chat stream ended without finish_reason` | Upstream не прислал `finish_reason`. Обновите upstream; как временная мера задайте модели `compatibility.requireFinishReason: false`. |
| Долгий первый ответ | DeepSeek/GLM «думают»; `headerTimeout` в примере увеличен. Проверьте `timeout_seconds` провайдера. |

## 12. Ограничения

- OpenCode использует OpenAI Chat Completions. Шлюз также предоставляет
  stateless-подмножество OpenAI Responses API на `/v1/responses` (для Codex и
  подобных клиентов); Anthropic `/v1/messages` не предоставляется.
- Медиа-эндпоинты Qwen (`images`, `videos`) не объединены; для них используйте
  исходный Qwen-прокси напрямую.
- Провайдеры неофициальные. OpenCode может ретраить запросы, а upstream — менять
  лимиты; следите за логами и не ставьте агрессивные значения concurrency.
