# Continue

Continue CLI 1.5.47 проверен (2026-11-28): headless-вызов вернул `continue-ok`. Расширение VS Code/JetBrains читает тот же `~/.continue/config.yaml`, но отдельно не проверялось. Общие требования и модели — в [гайде](../agents.md).

## Настройка Continue

CLI пишет `~/.continue/config.yaml`. YAML-мержа нет: существующий файл отклоняется без `--force`, а `--force` делает backup и заменяет его одним блоком. С другими моделями используйте `--print` и добавьте запись вручную. `apiKey` — ссылка на секрет из окружения; `apiBase` содержит `/v1` (Continue сам дописывает `/chat/completions`).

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
    roles: [chat, edit, apply]
```

## Проверка Continue

```bash
export FREEPROXY_API_KEY="<client key>"
cn --config ~/.continue/config.yaml -p "Reply with exactly: continue-ok" --readonly
```

Ожидаемый вывод: `continue-ok`. Для нового файла `--dry-run` показывает `would-create`, для существующего без `--force` — `would-refuse`.
