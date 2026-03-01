# Archive Catalog V1

V1 фиксирует только канонический импорт:

- `import` — ingest из папки или `.zip`
- `audit-import` — проверить качество конкретного batch

Что считается источником истины:

- `catalog.sqlite`
- `store/media/...`
- `store/sidecar/...`
- `store/other/...`

Что пока не является источником истины и должно считаться повторно:

- matching media <-> sidecar
- вычисление канонической даты
- materialized views (`by-date` и т.п.)

## Команды

Импорт директории:

```bash
python3 scripts/archive_catalog.py import ./Takeout-1
```

Импорт zip:

```bash
python3 scripts/archive_catalog.py import ./takeout.zip
```

Переопределить пути каталога и store:

```bash
python3 scripts/archive_catalog.py \
  --db ./catalog.sqlite \
  --store-root ./store \
  import ./Takeout-1
```

Проверить последний batch:

```bash
python3 scripts/archive_catalog.py audit-import latest
```

## Что пишет импорт

Для каждого файла:

- сохраняет blob по `sha256`
- создаёт `file_instance` с `original_relpath`
- для JSON пытается распарсить Google sidecar и индексирует:
  `title`, `photoTakenTime`, `creationTime`, `geoData`, `geoDataExif`

Импорт не выполняет:

- сопоставление sidecar и media
- вычисление итоговой даты
- раскладку по представлениям
