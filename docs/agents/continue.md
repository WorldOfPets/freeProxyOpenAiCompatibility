# Continue

Статус: проверено с Continue CLI 1.5.47 2026-11-28 (headless-вызов
`cn --config ... -p "Reply with exactly: continue-ok"` вернул
`continue-ok`). Расширение для VS Code/JetBrains использует тот же
`~/.continue/config.yaml`, но отдельно не проверялось.

## Предварительные требования

- FreeProxyAPI запущен на `http://127.0.0.1:8080`.
- Авторизован хотя бы один нативный провайдер: `uv run freeproxy-auth status`.
- У вас есть клиентский ключ из `FP_API_KEYS`.
- Установлено расширение Continue (VS Code или JetBrains).
- IDE видит переменную окружения `FREEPROXY_API_KEY`.

## 1. Настройка

```bash
uv run freeproxy-setup --agent continue --dry-run
uv run freeproxy-setup --agent continue
```

CLI записывает `~/.continue/config.yaml`. Слияние YAML не поддерживается:
существующий файл отклоняется без `--force`, а `--force` делает backup и
заменяет его одним сгенерированным блоком модели. Если у вас уже есть конфиг
Continue с другими моделями, выполните `--print` и вручную добавьте
сгенерированную запись модели вместо замены файла.

Точные сгенерированные значения:

```yaml
name: FreeProxyAPI
version: 0.0.1
schema: v1
models:
  - name: FreeProxyAPI Auto
    provider: openai
    model: auto
    apiBase: http://127.0.0.1:8080/v1
    apiKey: ${{ secrets.FREEPROXY_API_KEY }}
    roles:
      - chat
      - edit
      - apply
```

`apiKey` — ссылка на секрет из окружения, а не сам ключ. `apiBase` должен
содержать `/v1`; Continue дописывает `/chat/completions`.

## 2. Установка ключа API

```bash
export FREEPROXY_API_KEY="<client key>"
```

PowerShell:

```powershell
$env:FREEPROXY_API_KEY = "<client key>"
```

Переменную должен унаследовать **процесс расширения**. Если вы запускаете IDE с
ярлыка на рабочем столе, `export` из shell может до него не дойти; запускайте
IDE из терминала с этой переменной или задайте её в пользовательском окружении
ОС. Не вставляйте ключ в `config.yaml` и не коммитьте конфиг.

## 3. Проверка

Сначала проверьте, что сделает CLI:

```bash
uv run freeproxy-setup --agent continue --dry-run
```

Ожидается `action: would-create` для нового файла или `would-refuse`, если файл
существует и `--force` не передан. После записи проверьте headless-режимом
через Continue CLI (1.5.47, проверено 2026-11-28):

```bash
export FREEPROXY_API_KEY="<client key>"
cn --config ~/.continue/config.yaml -p "Reply with exactly: continue-ok" --readonly
```

Ожидаемый вывод: `continue-ok`.

В расширении VS Code/JetBrains откройте чат Continue, выберите
`FreeProxyAPI Auto` и отправьте:

```text
Reply with exactly: continue-ok
```

Ожидаемый ответ: `continue-ok`. Расширение использует тот же `config.yaml`, но
в этой среде отдельно не проверялось.

## Модели

Сгенерированная запись использует `auto`. Чтобы добавить другой alias,
скопируйте запись и измените `name` и `model`:

| `model` | Маршрут |
| --- | --- |
| `auto` | GLM Flash → Qwen Max → DeepSeek Chat → Arena |
| `fast` | GLM Flash → Qwen Plus → DeepSeek Chat → Arena |
| `coding` | Qwen 3.7 Plus → GLM 4.7 → DeepSeek Chat → Arena |
| `reasoning` | DeepSeek Reasoner → GLM 5.3 → Qwen Max |
| `vision` | Qwen 3.8 Max → GLM-5v |
| `arena-ai` | Arena Gemini 3.8 Flash → Qwen Max → DeepSeek Chat |

`arena-ai` — experimental Arena (ToS/аккаунт risk), `tools: false`.
Arena в цепочках `auto`/`fast`/`coding` — local opt-in: пока она выключена,
эти alias'ы идут в GLM/Qwen/DeepSeek, а `arena-ai` начинается с Qwen.

Namespaced ID, например `glm/glm-4.7` и `deepseek/deepseek-chat`, шлюз
принимает, и они обходят alias-fallback.

## Ограничения

- Проверено через Continue CLI в headless-режиме (`-p`) 2026-11-28; расширение
  VS Code/JetBrains отдельно не проверялось.
- Edit, apply и цикл агента/инструментов не проверялись.
- Tool calling шлюз пересылает; нативные провайдеры используют prompt shim,
  кроме Arena: с непустым `tools` она не выбирается, а демо-провайдер вычищает tools.
  Цикл инструментов/агента Continue не тестировался.
- Нативные провайдеры понижают изображения до `[image]`.
- CLI пишет один полный YAML-файл; он не умеет объединяться с существующим
  конфигом, где уже есть несколько моделей. Используйте `--print` и ручное
  редактирование.
- Continue разрешает `${{ secrets.… }}` из своего окружения; IDE, запущенная
  из GUI, может не видеть `export` только из терминала.

## Устранение неполадок

- **401 `invalid_api_key`** — расширение не видит `FREEPROXY_API_KEY` или
  значения нет в `FP_API_KEYS`. Перезапустите IDE из shell с этой переменной,
  затем перезагрузите расширение Continue.
- **404 `model_not_found`** — `model` не alias и не namespaced ID из
  `/v1/models`, либо в `apiBase` нет `/v1`.
- **429 `rate_limit_exceeded`** — смотрите `Retry-After` и `X-RateLimit-*`.
  Уменьшите число одновременных chat/edit-запросов; клиентская concurrency по
  умолчанию — 2.
- **503 `provider_unavailable`** — все кандидаты alias'а недоступны или в
  cooldown. Проверьте `/readyz`, `/admin/status` и лог шлюза.
- **Streaming останавливается** — шлюз отправляет терминальное событие
  `stream_interrupted`; повторите или используйте прямую модель. Fallback
  возможен только до первого байта.
