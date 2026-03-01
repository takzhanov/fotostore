# Личный фотоархив из Google Takeout

Исходный экспорт `Takeout-*` лучше оставить как есть и не менять.

## Что делает скрипт

`scripts/organize_google_takeout.py`:

- игнорирует macOS-мусор `._*`
- распознает фото и видео
- связывает медиа с Google Photos sidecar JSON, включая `*.jpg.json` и криво названные варианты
- умеет подбирать sidecar по имени файла, если пара оказалась в другом `Takeout-*`
- если точной даты нет, использует год из имени папки
- для `-отредактировано` пытается взять дату у исходного файла, чтобы положить рядом
- выбирает дату в порядке:
  `photoTakenTime` из JSON -> дата из имени файла -> `creationTime` из JSON
- строит архив в виде `by-date/YYYY/YYYY-MM/YYYY-MM-DD/filename`
- пишет CSV-отчеты в `library/reports`
- при `--copy` копирует неподдатированные файлы в `library/rejects`

## Безопасная проверка

```bash
python3 scripts/organize_google_takeout.py --source . --output-root ./library_plan --limit 200
```

Это ничего не копирует. Скрипт только создаст отчеты в `./library_plan/reports`.

## Полный dry-run

```bash
python3 scripts/organize_google_takeout.py --source . --output-root ./library_plan
```

После этого проверьте:

- `library_plan/reports/manifest.csv`
- `library_plan/reports/missing_dates.csv`
- `library_plan/reports/unmatched_sidecars.csv`
- `library_plan/reports/unknown_json.csv`

## Реальное построение архива

```bash
python3 scripts/organize_google_takeout.py --source . --output-root ./library --copy
```

Результат:

- `library/by-date` — основная фототека
- `library/sidecars` — сохраненные JSON
- `library/rejects` — файлы без надежной даты
- `library/reports` — отчеты по обработке

## Практический порядок

1. Сначала прогоните `--limit 200`.
2. Затем полный dry-run.
3. Проверьте отчеты.
4. Только потом запускайте `--copy`.
