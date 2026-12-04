# OpenCode

Статус: проверено с OpenCode 2.3.2 2026-11-28 (chat, streaming и alias'ы
`auto`, `fast`, `coding`, `reasoning`, `vision`).

## Предварительные требования

- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- У вас есть клиентский ключ из `FP_API_KEYS` (не токен провайдера).
- Установлен OpenCode V2, который читает `opencode.jsonc`.

## 1. Настройка

```bash
uv run freeproxy-setup --agent opencode --dry-run
uv run freeproxy-setup --agent opencode
```

CLI записывает `$XDG_CONFIG_HOME/opencode/opencode.jsonc` (запасной путь —
`~/.config/opencode/opencode.jsonc`). Существующий файл не трогается без
`--force`; `--force` делает backup и заменяет файл целиком, включая
комментарии. Чтобы выбрать другой файл, используйте `--path`.

Значения для ручной настройки (CLI также добавляет `fast`, `coding`,
`reasoning`, `vision`, `arena-ai` и их возможности (`capabilities`)):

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
          "name": "Auto (GLM → Qwen → DeepSeek → Arena)",
          "modelID": "auto",
          "capabilities": {
            "tools": true,
            "input": ["text"],
            "output": ["text"],
            "freeform": []
          },
          "limit": { "context": 128000, "output": 8192 }
        },
        "arena-ai": {
          "name": "Arena AI (opt-in; enable Arena in providers.local.json)",
          "modelID": "arena-ai",
          "capabilities": {
            "tools": false,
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

Записи моделей, которые генерирует CLI:

| Ключ | `modelID` | Дополнительные поля |
| --- | --- | --- |
| `auto` | `auto` | текстовый ввод |
| `fast` | `fast` | текстовый ввод |
| `coding` | `coding` | текстовый ввод; `reasoningField` |
| `reasoning` | `reasoning` | возможность reasoning; `reasoningField`, `requireReasoning` |
| `vision` | `vision` | `input: ["text", "image"]` |
| `arena-ai` | `arena-ai` | `tools: false` (Arena experimental, opt-in, ToS risk) |

Чтобы увидеть полный блок до записи, выполните
`uv run freeproxy-setup --agent opencode --print`.

## 2. Установка ключа API

OpenCode читает ключ из переменной окружения, указанной в `env`; значение
никогда не записывается в конфиг.

```bash
export FREEPROXY_API_KEY="<client key>"
opencode
```

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
opencode
```

## 3. Проверка

```bash
opencode run --model freeproxy/reasoning \
  "Reply with exactly: opencode-ok"
```

Ожидаемый вывод содержит `opencode-ok`. Интерактивный чат также проверяет
streaming; переключайте модели через `/models` → `FreeProxyAPI`.

## Модели

- `auto` — GLM Flash → Qwen Max → DeepSeek Chat → Arena.
- `fast` — GLM Flash → Qwen Plus → DeepSeek Chat → Arena.
- `coding` — Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena.
- `reasoning` — DeepSeek Reasoner → GLM 5.3 → Qwen Max.
- `vision` — Qwen 3.8 Max → GLM-5v.
- `arena-ai` — Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat.
  Arena experimental (ToS/аккаунт risk), `tools: false`.

Arena в цепочках `auto`/`fast`/`coding` — local opt-in. Пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Модели провайдеров напрямую доступны через шлюз, но сгенерированный конфиг их
не перечисляет. Добавьте запись, у которой `modelID` — namespaced ID, например:

```jsonc
"glm-4.7": {
  "name": "GLM 4.7",
  "modelID": "glm/glm-4.7",
  "capabilities": {
    "tools": true,
    "input": ["text"],
    "output": ["text"],
    "freeform": []
  },
  "limit": { "context": 128000, "output": 8192 }
}
```

Выполните `curl -H "Authorization: Bearer $FREEPROXY_API_KEY" \
http://127.0.0.1:8080/v1/models`, чтобы получить актуальные namespaced ID.
Прямая модель обходит alias-fallback.

## Мульти-агентная схема

Готовый пример — `examples/opencode-multi-agent.jsonc`. Скопируйте его в корень
проекта как `opencode.jsonc` вместо базового `examples/opencode.jsonc`; ключ
по-прежнему читается из `FREEPROXY_API_KEY` и в файл не попадает.

Primary-агент (встроенный `build`) работает на `freeproxy/auto`, а субагенты
получают собственные модели через блок `agents`:

| Агент | Модель | Первый upstream | Режим |
| --- | --- | --- | --- |
| `build` (primary) | `freeproxy/auto` | GLM 5.3 Flash → Qwen 3.7 Max → DeepSeek Chat | primary |
| `explore` | `freeproxy/fast` | GLM 5.3 Flash → Qwen 3.7 Plus → DeepSeek Chat | `subagent`, read-only |
| `review` | `freeproxy/reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen 3.7 Max | `subagent`, read-only |
| `docs` | `freeproxy/glm-flash` | GLM 5.3 Flash (напрямую) | `subagent`, только `docs/**` |

Arena не входит в `auto`/`fast`/`coding`, пока она выключена; после локального
opt-in она становится последним кандидатом этих alias'ов (для `reasoning`/
`vision` — нет), но `build`/`explore` по-прежнему начинают с GLM.

`model` у субагента обязателен: без него OpenCode наследует модель родительской
сессии, и вся схема снова упирается в один лимит. `explore` — встроенный
субагент, переопределение по тому же ID допустимо; `review` и `docs` — новые.
Поле верхнего уровня `model` задаёт модель для **новой** сессии: если сессия
уже сохранила выбранную модель, выбор primary-агента её не перебивает —
переключитесь через `/models`.

Права в примере минимальны: `explore` и `review` не пишут файлы и не
выполняют команды; `review` и `docs` не могут вызывать других субагентов — иначе
через встроенного `general` можно было бы обойти запрет `edit`/`shell`; `docs`
редактирует только `docs/**`. У `explore` запрет на вызов субагентов уже есть во
встроенном определении OpenCode, поэтому его правила не дублируются.

Каталог `models` в примере содержит только записи, нужные этой схеме. Тест
сверяет с `examples/opencode.jsonc` лишь настройки подключения (`package`,
`env`, `settings`, `compatibility`), а не весь список моделей: после добавления
моделей GigaChat в PR #24 пример остаётся рабочим без дублирования каталога.

### Как это сочетается с fallback

- Alias (`auto`, `fast`, `reasoning`) перебирает провайдеров только **до первого
  байта** ответа; после начала streaming fallback невозможен.
- `glm-flash` — namespaced ID `glm/glm-5.3-flash`, он идёт напрямую в GLM и
  обходит alias-fallback. Это детерминированный путь для `docs`, но при
  недоступности GLM запрос не переедет на Qwen.
- Каждая попытка alias'а считается отдельным запросом провайдера, при этом
  клиентский лимит считает один клиентский запрос один раз
  (см. `docs/rate-limiting.md`).

### Лимиты, задержки и стоимость

Все агенты идут через один шлюз и **делят клиентские лимиты**:
`FP_CLIENT_RPM=30`, `FP_CLIENT_MAX_CONCURRENCY=2`,
`FP_CLIENT_DAILY_REQUESTS=1000`. Циклы агента умножают запросы, поэтому
одновременные `explore` + `review` + `docs` легко упираются в `429` с
`Retry-After` и заголовками `X-RateLimit-*`.

| Модель | Лимит провайдера из `config/providers.json` | Задержка |
| --- | --- | --- |
| `auto` / `fast` | GLM: 6 RPM, 300/сутки, concurrency 1 | минимальная (flash) |
| `reasoning` | DeepSeek: 10 RPM, 400/сутки, concurrency 2 | выше: PoW и рассуждения |
| `glm-flash` | GLM: 6 RPM, 300/сутки, concurrency 1 | минимальная, без очереди alias'а |

Денежная стоимость запроса нулевая (бесплатные веб-чаты), ценой являются квоты
и риск блокировки аккаунта. Значения в `config/providers.json` —
консервативная стартовая точка, а не официальные лимиты провайдеров; не
отключайте лимиты в расчёте «обойти» их. Подробнее: `docs/rate-limiting.md`.

### Проверка

```bash
cp examples/opencode-multi-agent.jsonc ./opencode.jsonc
opencode run --model freeproxy/reasoning "Reply with exactly: opencode-ok"
```

PowerShell: `$env:FREEPROXY_API_KEY = "<client key>"` (значение не попадает ни
в конфиг, ни в логи). В интерактивной сессии попросите primary вызвать
субагентов: `Use the explore subagent to ...`, `Use the review subagent to
...`. Плагин, выбирающий провайдера по имени агента/задачи, в пример **не
входит** — это отдельная опциональная задача из issue #6.

## Ограничения

- Нативные провайдеры не загружают изображения; части с изображениями
  заменяются на `[image]`. Alias `vision` выбирает модели с поддержкой
  изображений, но не восстанавливает пиксели.
- Tool calling шлюз пересылает; нативные провайдеры используют prompt shim,
  кроме Arena: с непустым `tools` она не выбирается, а демо-провайдер вычищает tools.
  Вызовы инструментов не входили в живую проверку OpenCode, поэтому если
  модель ломает JSON tool calls, начните с `coding`.
- `reasoning_content` появляется, только когда upstream-модель его возвращает
  и в записи модели задан `compatibility.reasoningField`.
- `streamUsage` равен `false`; не ожидайте usage-чанков OpenAI во время
  streaming.
- OpenCode V1 с этим провайдером не тестировался. Используйте формат
  `opencode.jsonc` из V2.
- Если upstream-стрим прерывается, шлюз отправляет терминальное событие
  `stream_interrupted` вместо усечённого успешного ответа.

## Устранение неполадок

- **401 `invalid_api_key`** — в окружении OpenCode нет `FREEPROXY_API_KEY` или
  значения нет в `FP_API_KEYS`. Проверьте, не печатая значение:
  `test -n "$FREEPROXY_API_KEY" && echo set`, затем повторите `/v1/models` с
  тем же ключом.
- **404 `model_not_found`** — выбранный ключ не определён в `models`, в
  `settings.baseURL` нет `/v1` или прямой `modelID` указан с ошибкой. Проверьте
  `/v1/models`.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`.
  Циклы агента умножают запросы; клиентская concurrency по умолчанию — 2
  (`FP_CLIENT_MAX_CONCURRENCY`).
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz`, `/admin/status` и лог шлюза.
- **Streaming останавливается** — ищите терминальное событие
  `stream_interrupted`, затем повторите. Fallback возможен только до первого
  байта.
