# OpenCode V2: подключение FreeProxyAPI

Подключение шлюза к OpenCode V2: запуск, конфиг, модели, мульти-агентность, проверка и ошибки. Демо без входа и ключа — [отдельный рецепт](#демо-без-входа-и-ключа-десктопный-opencode).

## Быстрый запуск

```bash
uv run freeproxy-up
uv run freeproxy-up --opencode
```

`freeproxy-up` готовит `.env` и поднимает шлюз; OpenCode стартует только с `--opencode`. Если шлюз уже запущен и задан `FP_API_KEYS`:

```bash
uv run freeproxy-opencode
uv run freeproxy-opencode --dry-run
uv run freeproxy-opencode --model freeproxy/giga-ultra
```

Лаунчер проверяет `/health` и `/v1/models`, создаёт `opencode.jsonc` из
[`examples/opencode.jsonc`](../examples/opencode.jsonc) (если файла нет), выставляет
`FREEPROXY_API_KEY` дочернему процессу (не печатая) и запускает `opencode --standalone`;
шлюз не запускает (подскажет `uv run freeproxy`). Флаги: `--model`, `--base-url`,
`--dry-run`, `--force`, `--no-standalone`; после `--` — аргументы OpenCode.
`--dry-run` показывает команду/адрес/переменную, не трогая конфиг (`--force`
игнорируется). Без `--force` существующий `opencode.jsonc` (включая symlink) не
перезаписывается; с `--force` — замена с бэкапом `.bak-YYYYmmdd-HHMMSS` (`-1`, `-2`,
… при занятом имени), symlink/не-файлы — ошибка, read-only сохраняет режим (сбой
удаляет временный файл и бэкап). Exit code: `0` — запуск/`--dry-run`, `1` —
ошибка/не-TTY, `2` — неверные аргументы; TUI требует TTY (в CI/pipe — `--dry-run`).

Полная генерация — `freeproxy-setup --agent opencode`. Демо-лаунчеры
`Запустить_демо.cmd`/`./start-demo.sh` — см. [Демо без входа и ключа](#демо-без-входа-и-ключа-десктопный-opencode) (loopback, анонимно, квота 5/сутки, `FP_DEMO_ONLY=1`, без `FP_API_KEYS`/CORS).

Инструкция для **OpenCode V2** (`opencode.jsonc`, `providers`, `models`); для V1 — [гайд миграции](https://opencode.ai/docs/migrate-v1).

## 1. Что должно работать

1. Авторизованы browser store-провайдеры (`uv run freeproxy-auth login all`; Arena — только при opt-in, `--headless` её пропускает; Yandex — `login yandex`), шлюз запущен на `http://127.0.0.1:8080`, есть ключ из `FP_API_KEYS`.

```bash
uv run freeproxy-auth login all
uv run freeproxy
curl http://127.0.0.1:8080/health
curl -H "Authorization: Bearer <ключ>" http://127.0.0.1:8080/v1/models
```

Bridge-процессы не нужны ([auth.md](auth.md)). `401` на `/v1/models` — ключ не совпадает с `FP_API_KEYS`; `503` на `/readyz` — `uv run freeproxy-auth status`.

## 2. Конфигурация OpenCode

```bash
cp examples/opencode.jsonc ./opencode.jsonc
```

Минимальный `opencode.jsonc` (полный список моделей — в [`examples/opencode.jsonc`](../examples/opencode.jsonc)):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "freeproxy/auto",
  "providers": {
    "freeproxy": {
      "name": "FreeProxyAPI", "env": ["FREEPROXY_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "http://127.0.0.1:8080/v1", "headerTimeout": 660000, "chunkTimeout": 660000 },
      "compatibility": { "maxTokensField": "max_tokens", "streamUsage": false },
      "models": {
        "auto": {
          "name": "Auto (GLM → Qwen → DeepSeek → Arena)", "modelID": "auto",
          "capabilities": { "tools": true, "input": ["text"], "output": ["text"], "freeform": [] },
          "limit": { "context": 128000, "output": 8192 }
        }
      }
    }
  }
}
```

Модели: `auto`, `fast`, `coding`, `reasoning`, `vision`, `arena-ai`, `glm-flash`, `glm`,
`qwen-max`, `qwen-plus`, `deepseek-chat`, `deepseek-reasoner`, `giga-ultra`, `giga-3-pro`,
`giga-3-lightning`, `giga-2-max`, `giga-2-pro`, `giga-2`. Для удалённого шлюза замените
`127.0.0.1:8080` на доступный адрес (нужен reverse proxy).

| Поле | Значение |
|---|---|
| `settings.baseURL` | `http://127.0.0.1:8080/v1` (с `/v1`) |
| `env` | переменная с ключом (`FREEPROXY_API_KEY`) |
| `modelID` | ID для шлюза (`auto` или `glm/glm-4.7`; `glm/...` без fallback) |
| `capabilities` | `tools: true`; `freeform: []`; у `arena-ai` — `tools: false` |
| `compatibility` | `maxTokensField: max_tokens`, `reasoningField: reasoning_content` |

`limit.context`/`limit.output` — приблизительные для UI OpenCode.

## 3. Переменная с ключом

OpenCode не читает `.env` шлюза — передайте ключ в окружении процесса:

```powershell
$env:FREEPROXY_API_KEY = "<ключ из FP_API_KEYS>"; opencode
```
```bash
export FREEPROXY_API_KEY="<ключ из FP_API_KEYS>"; opencode
```

При анонимном шлюзе (`FP_API_KEYS` пуст, `FP_ALLOW_ANONYMOUS=true`) подойдёт `"local"`, но для работы задавайте настоящий ключ.

## 4. Выбор модели

`/models` → `FreeProxyAPI` → `auto` или другая модель. CLI:

```bash
opencode run --model freeproxy/auto "Что делает этот репозиторий?"
opencode run --model freeproxy/coding "Напиши тест для rate limiter"
```

Селектор использует `providerID/modelID` (`freeproxy/auto`), а не ID шлюза; `glm/glm-4.7` в `modelID` идёт в GLM без fallback.

## 5. Какие модели выбирать

| Задача | Модель OpenCode | Что внутри |
|---|---|---|
| Обычный чат | `freeproxy/auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| Быстрые ответы | `freeproxy/fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| Код, tool calling | `freeproxy/coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| Сложные рассуждения | `freeproxy/reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| Картинки | `freeproxy/vision` | Qwen 3.8 Max → GLM-5v |
| Arena (opt-in) | `freeproxy/arena-ai` | Arena → Qwen Max → DeepSeek Chat; tools нет |
| GigaChat (Сбер) | `freeproxy/giga-ultra` | GigaChat 3 Ultra (также `giga-3-pro`, `giga-2`) |
| Конкретный провайдер | `freeproxy/glm` и т.п. | без fallback |
| Демо без входа | `freeproxy-demo/pollinations-demo` | Pollinations Classic при `FP_DEMO_PROVIDER=true` |

Для агентной работы начинайте с `coding`; для принудительного провайдера — `glm` и т.п. (`X-FreeProxy-Provider` в примере не задан). Демо без входа и ключа — [Демо без входа и ключа](#демо-без-входа-и-ключа-десктопный-opencode).

## Мульти-агентная схема

[`examples/opencode-multi-agent.jsonc`](../examples/opencode-multi-agent.jsonc) копируется в корень
как `opencode.jsonc`: primary `build` на `freeproxy/auto`, `explore`/`review`/`docs` — свои модели
через `agents`. Подробнее — [agents/opencode.md](agents/opencode.md#мульти-агентная-схема). `model`
субагента обязателен (иначе модель родителя); `review`/`docs` не вызывают субагентов (обход
`edit`/`shell` через `general`), `docs` правит только `docs/**`, использует `glm-flash` напрямую.
Верхнеуровневый `model` — для новой сессии; плагина выбора провайдера по агенту нет (issue #6).

## 6. Tool calling

GLM (`glm.py`), Qwen (`qwen.py`), DeepSeek (`deepseek.py`) отдают tool-calls нативно; Arena —
`supports_tools: false`, демо-Pollinations вычищает `tools`/`tool_choice`. В OpenCode
`capabilities.tools: true`, кроме `arena-ai: false`. Arena выключена по умолчанию (opt-in —
`config/providers.local.json`, [arena-experimental.md](providers/arena-experimental.md#локальный-opt-in));
без неё `arena-ai` уходит в Qwen Max → DeepSeek Chat. Для агентных задач — `coding`; при сломанном
JSON tool call — `coding` или `qwen-plus`/`deepseek-chat`; без tool-capable провайдеров —
`503 provider_unavailable`.

## 7. Streaming и reasoning

- `stream: true` — SSE без переупаковки; обрыв даёт `stream_interrupted`; `reasoning_content` — при `compatibility.reasoningField`.
- По умолчанию stateless; при `chat_reuse` `x-agent-session` — ключ диалога (хэш с identity клиента). Передавайте `X-Agent-Session` и возвращайте assistant-ответ ([sticky-chat.md](providers/sticky-chat.md)).

## 8. Лимиты и 429

Запросы агента считаются в лимитах; по умолчанию на API-ключ 2 одновременных (`FP_CLIENT_MAX_CONCURRENCY`).
При `429`: `Retry-After`/`X-RateLimit-Scope`, `/admin/limits`, уменьшите `FP_CLIENT_RPM`/`FP_GLOBAL_RPM`
или выберите конкретную модель (`glm`/`qwen-max`/`deepseek-chat`). `503` — cooldown/недоступность:
`/readyz` и логи шлюза/upstream.

## 9. Где лежит конфиг

| Сценарий | Файл |
|---|---|
| Только этот проект | `<проект>/opencode.jsonc` |
| Все проекты пользователя | `~/.config/opencode/opencode.jsonc` |
| Проект с несколькими пакетами | `opencode.jsonc` или `.opencode/opencode.jsonc` |

Конфиг перезагружается горячо; после смены `FREEPROXY_API_KEY` перезапустите OpenCode.

## 10. Проверка без OpenCode

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="<ключ>")
for model in ("auto", "coding", "reasoning"):
    r = client.chat.completions.create(model=model, max_tokens=16,
        messages=[{"role": "user", "content": "Ответь одним словом: ok"}])
    print(model, r.choices[0].message.content)
```

SDK работает, а OpenCode — нет: смотрите `opencode.jsonc`, `FREEPROXY_API_KEY` и версию OpenCode; SDK не работает: `/readyz`, `/admin/status`, логи upstream.

## 11. Частые ошибки

| Симптом | Причина / решение |
|---|---|
| `401 invalid_api_key` | `FREEPROXY_API_KEY` не совпадает с `FP_API_KEYS`. |
| `404 model_not_found` | Неизвестный namespace/модель в `modelID`; сверьтесь с `/v1/models`. |
| `429` | Лимит клиента/шлюза/провайдера; смотрите `Retry-After`. |
| `503 provider_unavailable` | Upstream не отвечает/cooldown; `/readyz`, логи upstream. |

### После `freeproxy-up` терминал заполняется буквами/символами

`freeproxy-up` по умолчанию OpenCode не запускает. С `--opencode` без настоящего TTY
(захваченный вывод, запуск из OpenCode) запуск пропускается с подсказкой; стартуйте
`opencode` отдельно в терминале (`--no-opencode` — синоним пропуска).

### Провайдер не появился

- `opencode.jsonc` в проекте или `~/.config/opencode/`; V2-поле `providers`, а не
  `provider`; `package` — `@opencode/ai/providers/openai-compatible`;
  `settings.baseURL` заканчивается на `/v1`.
- После изменения env перезапустите OpenCode (конфиг перечитывается сам, env —
  нет).

### `Model unavailable: freeproxy/auto`

В `models` нет ключа `auto` или ошибка в `modelID`; скопируйте
[`examples/opencode.jsonc`](../examples/opencode.jsonc) целиком.

### `Cannot initialize provider ... baseURL`

Пустая/битая переменная в `baseURL` или OpenCode не видит `FREEPROXY_API_KEY`
(в PowerShell: `$env:FREEPROXY_API_KEY`).

### Модель отвечает, но tools не работают

- Нативные провайдеры используют prompt-shim: сломанный JSON даёт
  `malformed_tool_call`, а не текст; Arena при непустом `tools` не выбирается,
  демо-провайдер вычищает `tools`. Пробуйте `coding`/`qwen-coder`/`deepseek-chat`.
- DeepSeek DSML разбирается в `tool_calls`; повторный `malformed_tool_call` —
  сломанная разметка, повторите запрос. У модели должно быть `"tools": true`.

### `OpenAI Chat stream ended without finish_reason`

Upstream не прислал финальный chunk с `finish_reason`; обновите upstream.
Временная мера в `opencode.jsonc` у модели (только если обрыв не теряет ответ):

```jsonc
"compatibility": { "requireFinishReason": false }
```

### Долгий первый ответ / обрыв

DeepSeek «думает» долго; в примере `headerTimeout`/`chunkTimeout` увеличены.
Проверьте `timeout_seconds` провайдера в `providers.json`; без SSE keep-alive от
upstream увеличьте `chunkTimeout`.

### Пустой ответ

Истекла web-сессия провайдера или лимит. Проверьте `/readyz` и
`freeproxy-auth status`, переавторизуйте аккаунт.

## 12. Ограничения

- Chat Completions; есть stateless `/v1/responses` (Codex), Anthropic `/v1/messages` нет; медиа Qwen (`images`, `videos`) не объединены.
- Провайдеры неофициальные: OpenCode ретраит запросы, upstream меняет лимиты — следите за логами и не ставьте агрессивный concurrency.

## Демо без входа и ключа (десктопный OpenCode)

Короткий рецепт для проверки свежей установки: без команд в Windows, `.env`, входа в аккаунт и API-ключа.

Демо-лаунчеры в корне репозитория включают демо-режим, слушают только `127.0.0.1`, очищают клиентские ключи для своего процесса и ставят лимит 5 анонимных запросов в сутки:

- Windows: `Запустить_демо.cmd` — двойной клик;
- Linux/macOS: `./start-demo.sh` или `sh start-demo.sh`.

Лаунчеры читают `.env` из корня чекаута (даже при запуске из подкаталога) так же, как шлюз (`python-dotenv`: `export`, BOM, табы); относительные пути из `.env` разрешаются от корня. Для своего процесса принудительно ставятся `FP_HOST=127.0.0.1`, `FP_ALLOW_ANONYMOUS=true`, `FP_ANONYMOUS_DAILY_REQUESTS=5`, пустые `FP_API_KEYS` и `FP_CORS_ORIGINS`, а также `FP_DEMO_ONLY=1` — доступен только демо-провайдер. `FP_PORT` и `FP_PROVIDERS_FILE` не переопределяются. Любое значение `FP_DEMO_PROVIDER`, кроме `1`/`true`/`yes`/`on`/`t`/`y`, — отказ: лаунчер завершится, ничего не устанавливая.

[`examples/opencode.demo.jsonc`](../examples/opencode.demo.jsonc) добавляет `freeproxy-demo` (`FreeProxyAPI Demo (no auth)` → `pollinations-demo`) при `FP_DEMO_PROVIDER=true`: без входа/ключа, без SLA (промпты могут логироваться). Лаунчеры копируют конфиг как `opencode.jsonc` (обычный — в `opencode.jsonc.normal-backup-N`), ставят `FP_ANONYMOUS_DAILY_REQUESTS=5` (обычно `1000`); агент `demo` отключает инструменты/компактацию.

### Что реально подключено

| Сеть | Нужен вход в её сервис | Что выбрать в демо |
|---|---|---|
| GLM / Z.AI | Да, токен входа | `demo-glm` |
| Qwen Chat | Да, токен входа | `demo-qwen` |
| DeepSeek Web | Да, токен входа | `demo-deepseek` |
| GigaChat (Sber) | Да, `GIGA_AUTH_KEY` | `demo-giga` |
| Pollinations Classic | Нет, единственный no-auth | `pollinations-demo` |

`demo-glm`, `demo-qwen`, `demo-deepseek` и `demo-giga` — **не настоящие модели** этих сетей, а демо-пункты; все четыре отвечают через публичный Pollinations. Настоящим моделям нужна авторизация в своих сервисах. `freeproxy/auto` и обычные модели отключены через `FP_DEMO_ONLY=1`; для них нужны настоящие токены/ключи.

### Проверка с нуля в Windows

Нужен `uv`; если его нет, лаунчер попробует `python`, иначе покажет ссылку на установку `uv`. Python 3.12 `uv` подтянет сам.

1. В папке репозитория дважды кликните `Запустить_демо.cmd`. Откроется чёрное окно с английскими строками — не закрывайте его, пока пользуетесь OpenCode. Проверка шлюза: `http://127.0.0.1:8080/health` → `{"status":"ok",...}`.
2. Откройте десктопный OpenCode → **Open Project / Открыть папку** → папку репозитория. Лаунчер уже установил демо-конфиг как корневой `opencode.jsonc`, обычный сохранил в `opencode.jsonc.normal-backup-N`. Если моделей нет, переоткройте папку; затем полностью закройте OpenCode (включая трей) и запустите снова.
3. `/models` → провайдер **FreeProxyAPI Demo (no auth)** → модели `pollinations-demo`, `demo-glm`, `demo-qwen`, `demo-deepseek`, `demo-giga`. По умолчанию выбрана `pollinations-demo`.
4. Отправьте короткое сообщение, например `привет`. Первый ответ обычно ~3 с, следующий подряд — до 45 с (лимит бесплатного Pollinations, не ошибка). При `Prompt too long ... 16,000 characters max` выберите модель из **FreeProxyAPI Demo (no auth)**, а не `freeproxy/auto`, и наберите `/new`: шлюз сам обрезает такие запросы, но свежая сессия без тяжёлого промпта и инструментов быстрее.
5. После пятого запроса шлюз ответит `429`. Чтобы продолжить сразу, закройте окно шлюза и снова запустите `Запустить_демо.cmd` — счётчик обнулится. Либо дождитесь следующего дня.

### Linux / macOS

```sh
./start-demo.sh
```

Если бит исполнения не сохранился: `sh start-demo.sh`. Скрипт перейдёт в корень репозитория и запустит `uv run freeproxy-demo`; без `uv` — `python3 -m freeproxy.demo` (в `src/`-раскладке только с установленным пакетом: `uv sync`, `pip install -e .` или активный venv). Дальше откройте папку репозитория в десктопном OpenCode, `/models`, выберите демо-модель и отправьте запрос.

### Важно

- Все демо-запросы уходят в публичный Pollinations и могут логироваться третьей стороной. **Не отправляйте секреты, пароли, ключи и персональные данные.**
- Демо-переменные действуют только в процессе лаунчера; обычный запуск через `uv run freeproxy` не меняется.
- Демо-конфиг ставится только при включённом демо. Вернуть обычный: скопируйте нужный `opencode.jsonc.normal-backup-N` обратно в `opencode.jsonc` (самый свежий — по времени изменения). Чтобы демо не запускалось, укажите `FP_DEMO_PROVIDER=false` в `.env`: лаунчер завершится и конфиг не тронет.
