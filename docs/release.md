# Релиз, версия и CHANGELOG

Документ фиксирует, где живёт версия, как ведётся CHANGELOG и когда
пересобирается portable snapshot. Перед релизом также обновите
[матрицу агентов](agents.md#чек-лист-перед-релизом) и проверьте
[portable-сборку](portable.md#ci-и-релизы).

## Источник версии

Каноническая версия для сборки — `project.version` в `pyproject.toml`. При
подготовке релиза синхронно обновите:

1. `pyproject.toml` — `[project].version` (используется `packaging/build_portable.py`
   для имён архивов);
2. `src/freeproxy/__init__.py` — `__version__` (CLI `--version`, demo, init и
   vault metadata);
3. `src/freeproxy/config.py` — `Settings.version` (ответы `/health`,
   `/admin/status` и UI payloads);
4. `uv.lock` — версия пакета `freeproxyapi` (после изменения `pyproject.toml`
   выполните `uv lock` и закоммитьте lock вместе с релизом).

`tests/test_release_metadata.py` падает, если версия в этих файлах расходится
или `description`/`keywords` в `pyproject.toml` не перечисляют поддерживаемых
провайдеров.

## Версионирование

Используется SemVer `MAJOR.MINOR.PATCH`:

- `MAJOR` — несовместимое изменение публичного API или поведения;
- `MINOR` — новая функциональность или провайдер без breaking changes;
- `PATCH` — исправления, документация и внутренние изменения.

До `1.0.0` допустимы breaking changes в `MINOR`, но они всё равно должны быть
явно описаны в CHANGELOG. Тег релиза — `vX.Y.Z` (например, `v0.1.0`).

## CHANGELOG

[CHANGELOG.md](../CHANGELOG.md) ведётся в формате Keep a Changelog. Каждый
пользовательский PR добавляет запись в `[Unreleased]`; при релизе записи
переносятся в секцию `[X.Y.Z] - YYYY-MM-DD`. Внутренние рефакторинги без
пользовательского эффекта можно не указывать.

## Чек-лист релиза

1. Убедиться, что `master` зелёный в CI.
2. Обновить версию в четырёх местах из раздела «Источник версии»; после
   изменения `pyproject.toml` выполнить `uv lock` и закоммитить `uv.lock`.
3. Перенести записи `[Unreleased]` в `[X.Y.Z] - YYYY-MM-DD` и добавить ссылки
   на сравнение версий. Для первого релиза, пока тега ещё нет, ссылки можно
   добавить сразу после публикации тега.
4. Пройти [чек-лист матрицы агентов](agents.md#чек-лист-перед-релизом):
   версии CLI, режимы `auto`/`manual`/`incompatible`, owner и дата сверки.
5. Проверить, что примеры в документации не закрепляют старую версию
   (`/health`, OpenAPI, установка).
6. Прогнать `uv lock --check`, `uv run ruff check .`,
   `uv run ruff format --check .`, `uv run python scripts/check_docs_links.py` и
   `uv run pytest -q`.
7. Закоммитить `release: vX.Y.Z` вместе с `uv.lock`, поставить тег `vX.Y.Z` и
   запушить тег.
8. Дождаться `.github/workflows/release.yml`: он собирает core/browser-архивы,
   smoke-тестирует core, генерирует `SHA256SUMS` и CycloneDX SBOM и публикует
   GitHub Release.
9. Проверить ассеты релиза и `SHA256SUMS`; после публикации открыть новый
   `[Unreleased]` для следующего цикла.

## Portable snapshot

Portable snapshot — это набор core/browser-архивов, `SHA256SUMS` и SBOM,
прикреплённых к GitHub Release. Он собирается только из тега релиза
(`vX.Y.Z`) workflow `release.yml`; архивы из обычного CI — smoke-артефакты, а
не релизный snapshot.

Snapshot пересобирается при выпуске нового тега, если изменения затрагивают
код, зависимости, встроенные ассеты, версию или упаковку. Для docs-only
изменений, которые не входят в архив, новый snapshot не нужен. Не
перезаписывайте ассеты существующего релиза: для исправления выпустите новый
`PATCH`-тег с обновлённым CHANGELOG и версией.
