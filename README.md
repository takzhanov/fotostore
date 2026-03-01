# Archive Catalog

Утилита для канонического импорта фотоархива (Google Takeout и похожие источники)
в файловый `store/` и SQLite-каталог.

## Что входит в v1

- импорт из папки
- импорт из `.zip`
- аудит конкретного batch импорта
- генерация preview-кэша (pre-generate)
- простой browser UI с on-demand preview

Что пока **не** входит в v1:

- matching `media <-> sidecar`
- вычисление канонической даты
- построение представлений (`by-date` и т.п.)

Эти вещи задуманы как вычислимые и пересчитываемые, а не как источник истины.

## Основные файлы

- `fotostore` — удобная точка входа
- `scripts/archive_catalog.py` — реализация утилиты
- `fotostore.toml.example` — пример конфига
- `catalog.sqlite` — каталог (создается при запуске)
- `store/` — каноническое файловое хранилище (создается при запуске)

## Модель хранения

Источник истины:

- `catalog.sqlite`
- `store/media/...`
- `store/sidecar/...`
- `store/other/...`

В БД сейчас есть таблицы:

- `import_batch` — один запуск импорта
- `blob` — уникальный blob по `sha256`
- `file_instance` — конкретное вхождение файла в конкретном импорте
- `sidecar_data` — распарсенный JSON для sidecar-файлов

## Как пользоваться

Импорт директории:

```bash
./fotostore import ./Takeout-1
```

Импорт zip-архива:

```bash
./fotostore import ./takeout.zip
```

Импорт с явными путями БД и store:

```bash
./fotostore \
  --db ./catalog.sqlite \
  --store-root ./store \
  import ./Takeout-1
```

Тестовый ограниченный импорт:

```bash
./fotostore \
  --db ./test_catalog.sqlite \
  --store-root ./test_store \
  import ./Takeout-1 \
  --limit 200 \
  --note "smoke test"
```

Аудит последнего batch:

```bash
./fotostore audit-import latest
```

Аудит конкретного batch:

```bash
./fotostore audit-import 3
```

Предгенерация превью:

```bash
./fotostore preview-generate latest
```

Предгенерация превью с лимитом:

```bash
./fotostore preview-generate latest --limit 100
```

Запуск простого web UI:

```bash
./fotostore serve --host 127.0.0.1 --port 8000
```

В UI сейчас есть:

- страница imports
- страница нового импорта с настройками
- список files с фильтрами `media`, `sidecar`, `other`, `ignored`
- timeline-галерея по файлам с осмысленной датой (пока sidecar-derived heuristic)
- страница problems с вычисляемыми диагностическими списками
- страница duplicate blob groups
- карточка файла с raw sidecar и preview

Особенности текущего UI:

- `New Import` запускает импорт в фоне и сразу возвращает управление UI
- в поле пути для импорта на macOS удобно вставлять путь через Finder `Option+Command+C`
- если превью не найдено, UI пытается сгенерировать его на лету; если это не удалось, для image media отдается исходный файл как fallback

## Конфиг

По умолчанию утилита использует:

- `catalog.sqlite`
- `store/`
- `ingest_mode = "copy"`
- `preview_root = "cache/previews"`
- `preview_size = 512`

Если рядом лежит `fotostore.toml`, значения берутся из него.
CLI-флаги `--db` и `--store-root` всегда имеют приоритет.

Пример:

```toml
db = "catalog.sqlite"
store_root = "store"
ingest_mode = "copy"
preview_root = "cache/previews"
preview_size = 512
```

Поддерживаемые режимы:

- `copy` — обычное копирование в `store/`
- `hardlink` — для импорта из директории новый blob создаётся жёсткой ссылкой на исходный файл

Ограничения `hardlink`:

- работает только для входа из папки
- для `.zip` автоматически используется копирование
- если hardlink не поддерживается, утилита откатывается к копированию

Импорт с hardlink-режимом:

```bash
./fotostore \
  --db ./catalog.sqlite \
  --store-root ./store \
  --ingest-mode hardlink \
  import ./Takeout-1
```

## Что делает import

Для каждого файла утилита:

- определяет тип: `media`, `sidecar`, `other`
- помечает macOS-мусор `._*` как ignored
- считает `sha256`
- сохраняет новый blob в `store/` (или повторно использует существующий)
- создает `file_instance`
- для `sidecar` сохраняет `json_raw` и извлекает:
  - `title`
  - `photoTakenTime`
  - `creationTime`
  - `geoData`
  - `geoDataExif`

## Preview-кэш

Preview-кэш не является каноном. Это вычислимый слой.

- `preview-generate` — предгенерация миниатюр
- `serve` — on-demand генерация, если превью ещё нет

Сейчас превью генерируются для image media (`jpg`, `jpeg`, `png`, `gif`, `heic`).
Видео в UI пока отдаются как исходный blob без постер-кадра.

## Как посмотреть результаты тестового прогона

Краткий аудит последнего smoke-test batch:

```bash
./fotostore \
  --db ./test_catalog_v2.sqlite \
  --store-root ./test_store_v2 \
  audit-import latest
```

Посмотреть список batch в SQLite:

```bash
sqlite3 ./test_catalog_v2.sqlite \
  "select id, status, source_kind, total_files, media_files, sidecar_files, ignored_files, new_blobs, existing_blobs from import_batch;"
```

Посмотреть первые записи файлов:

```bash
sqlite3 ./test_catalog_v2.sqlite \
  "select id, original_relpath, detected_kind, is_ignored from file_instance order by id limit 20;" | less -S
```

Посмотреть, что извлеклось из sidecar:

```bash
sqlite3 ./test_catalog_v2.sqlite \
  "select fi.original_relpath, sd.title, sd.photo_taken_ts, sd.creation_ts, sd.geo_lat, sd.geo_lon from sidecar_data sd join file_instance fi on fi.id = sd.file_instance_id limit 20;" | less -S
```

Посмотреть, что лежит в store:

```bash
find ./test_store_v2 -maxdepth 5 -type f | less
```

## Текущие тестовые артефакты

- `test_catalog_v2.sqlite`
- `test_store_v2/`
- `test_catalog_zip.sqlite`
- `test_store_zip/`
- `test_takeout_subset.zip`
