# Continue

Статус: проверено с Continue CLI 1.5.47 2026-11-28 (headless-вызов вернул
`continue-ok`). Расширение VS Code/JetBrains использует тот же
`~/.continue/config.yaml`, но отдельно не проверялось. Общие требования, ключ,
модели и ошибки — в [гайде](../agents.md).

## Конфиг

CLI пишет `~/.continue/config.yaml`. YAML-мерж не поддерживается: существующий
файл отклоняется без `--force`, а `--force` делает backup и заменяет его одним
сгенерированным блоком. Если в конфиге уже есть другие модели, выполните
`--print` и добавьте запись вручную.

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

`apiKey` — ссылка на секрет из окружения. `apiBase` должен содержать `/v1`;
Continue сам дописывает `/chat/completions`.

## Проверка

```bash
export FREEPROXY_API_KEY="<client key>"
cn --config ~/.continue/config.yaml -p "Reply with exactly: continue-ok" --readonly
```

Ожидаемый вывод: `continue-ok`. Для нового файла `--dry-run` показывает
`would-create`, а существующий файл без `--force` — `would-refuse`.

## Лимиты и особенности

- Проверен только Continue CLI в headless-режиме; расширение VS Code/JetBrains
  отдельно не проверялось.
- Edit, apply и цикл агента/инструментов не проверялись.
- Переменную должен унаследовать **процесс расширения**: IDE, запущенная из
  GUI, может не видеть `export` только из терминала.

## Ошибки

- **401 `invalid_api_key`** — расширение не видит `FREEPROXY_API_KEY` или
  значения нет в `FP_API_KEYS`. Перезапустите IDE из shell с этой переменной.
- **404 `model_not_found`** — `model` не алиас и не namespaced ID из
  `/v1/models`, либо в `apiBase` нет `/v1`.
- **Существующий конфиг не обновился** — YAML-мержа нет; используйте `--force`
  после backup или добавьте сгенерированный блок вручную.
