#!/usr/bin/env python3
"""Ingest Google Takeout-like archives into a canonical file store + SQLite catalog.

V1 scope:
- import from directory or zip
- audit a finished import batch
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import mimetypes
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Iterable


TOOL_VERSION = "0.1"
SCHEMA_VERSION = 1
MEDIA_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".heic",
    ".dng",
    ".mp4",
    ".mov",
}
IGNORED_PREFIXES = ("._",)


@dataclass
class SourceEntry:
    relpath: str
    size_bytes: int
    is_dir: bool


@dataclass
class ParsedSidecar:
    json_raw: str
    parse_ok: bool
    parse_error: str | None
    title: str | None
    photo_taken_ts: str | None
    creation_ts: str | None
    geo_lat: float | None
    geo_lon: float | None
    geo_exif_lat: float | None
    geo_exif_lon: float | None


@dataclass
class FilePayload:
    sha256: str
    size_bytes: int
    raw_bytes: bytes | None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Canonical archive ingest/catalog utility.")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional TOML config path. Default: ./fotostore.toml when present.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="SQLite catalog path. Default: from config or ./catalog.sqlite",
    )
    parser.add_argument(
        "--store-root",
        type=Path,
        default=None,
        help="Canonical blob storage root. Default: from config or ./store",
    )
    parser.add_argument(
        "--ingest-mode",
        choices=("copy", "hardlink"),
        default=None,
        help="Blob ingest mode. Default: from config or copy",
    )
    parser.add_argument(
        "--preview-root",
        type=Path,
        default=None,
        help="Preview cache root. Default: from config or ./cache/previews",
    )
    parser.add_argument(
        "--preview-size",
        type=int,
        default=None,
        help="Preview max size in pixels. Default: from config or 512",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    import_parser = subparsers.add_parser("import", help="Import a directory or zip archive.")
    import_parser.add_argument("source", type=Path, help="Input directory or .zip archive.")
    import_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Import at most N file entries (ignores directories). Useful for tests.",
    )
    import_parser.add_argument(
        "--note",
        default=None,
        help="Optional note stored on the batch.",
    )

    audit_parser = subparsers.add_parser("audit-import", help="Audit a completed import batch.")
    audit_parser.add_argument(
        "batch",
        nargs="?",
        default="latest",
        help="Batch id or 'latest'. Default: latest",
    )

    preview_parser = subparsers.add_parser("preview-generate", help="Pre-generate image previews.")
    preview_parser.add_argument(
        "batch",
        nargs="?",
        default="latest",
        help="Batch id, 'latest', or 'all'. Default: latest",
    )
    preview_parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Generate at most N previews.",
    )

    serve_parser = subparsers.add_parser("serve", help="Run a simple browser UI.")
    serve_parser.add_argument("--host", default="127.0.0.1", help="Bind host. Default: 127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8000, help="Bind port. Default: 8000")

    return parser.parse_args()


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def load_config(config_arg: Path | None) -> dict[str, str]:
    implicit_path = Path("fotostore.toml")
    config_path = config_arg if config_arg is not None else implicit_path

    if config_arg is None and not config_path.exists():
        return {}
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    with config_path.open("rb") as handle:
        data = tomllib.load(handle)

    if not isinstance(data, dict):
        raise ValueError("Config root must be a TOML table.")
    return data


def resolve_runtime_paths(args: argparse.Namespace) -> tuple[Path, Path, str, Path, int]:
    config = load_config(args.config)
    db_value = args.db or Path(config.get("db", "catalog.sqlite"))
    store_value = args.store_root or Path(config.get("store_root", "store"))
    ingest_mode = args.ingest_mode or str(config.get("ingest_mode", "copy"))
    if ingest_mode not in {"copy", "hardlink"}:
        raise ValueError(f"Unsupported ingest_mode: {ingest_mode}")
    preview_root = args.preview_root or Path(config.get("preview_root", "cache/previews"))
    preview_size = args.preview_size or int(config.get("preview_size", 512))
    return db_value, store_value, ingest_mode, preview_root, preview_size


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS import_batch (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            imported_at TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            source_ref TEXT NOT NULL,
            root_label TEXT NOT NULL,
            tool_version TEXT NOT NULL,
            note TEXT,
            status TEXT NOT NULL,
            total_entries INTEGER NOT NULL DEFAULT 0,
            total_dirs INTEGER NOT NULL DEFAULT 0,
            total_files INTEGER NOT NULL DEFAULT 0,
            ignored_files INTEGER NOT NULL DEFAULT 0,
            media_files INTEGER NOT NULL DEFAULT 0,
            sidecar_files INTEGER NOT NULL DEFAULT 0,
            other_files INTEGER NOT NULL DEFAULT 0,
            new_blobs INTEGER NOT NULL DEFAULT 0,
            existing_blobs INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS blob (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sha256 TEXT NOT NULL UNIQUE,
            size_bytes INTEGER NOT NULL,
            kind TEXT NOT NULL,
            storage_relpath TEXT NOT NULL,
            original_extension TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS file_instance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_batch_id INTEGER NOT NULL REFERENCES import_batch(id) ON DELETE CASCADE,
            blob_id INTEGER NOT NULL REFERENCES blob(id) ON DELETE RESTRICT,
            original_relpath TEXT NOT NULL,
            basename TEXT NOT NULL,
            extension TEXT NOT NULL,
            detected_kind TEXT NOT NULL,
            is_ignored INTEGER NOT NULL DEFAULT 0,
            ignore_reason TEXT,
            source_size_bytes INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sidecar_data (
            file_instance_id INTEGER PRIMARY KEY REFERENCES file_instance(id) ON DELETE CASCADE,
            json_raw TEXT NOT NULL,
            parse_ok INTEGER NOT NULL,
            parse_error TEXT,
            title TEXT,
            photo_taken_ts TEXT,
            creation_ts TEXT,
            geo_lat REAL,
            geo_lon REAL,
            geo_exif_lat REAL,
            geo_exif_lon REAL
        );

        CREATE TABLE IF NOT EXISTS preview_cache (
            blob_id INTEGER PRIMARY KEY REFERENCES blob(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            preview_relpath TEXT,
            generated_at TEXT,
            error TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_file_instance_batch ON file_instance(import_batch_id);
        CREATE INDEX IF NOT EXISTS idx_file_instance_blob ON file_instance(blob_id);
        CREATE INDEX IF NOT EXISTS idx_sidecar_title ON sidecar_data(title);
        """
    )
    conn.execute(
        """
        INSERT INTO schema_meta(key, value)
        VALUES ('schema_version', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def detect_source_kind(path: Path) -> str:
    if path.is_dir():
        return "directory"
    if path.is_file() and path.suffix.lower() == ".zip":
        return "zip"
    raise ValueError(f"Unsupported source: {path}")


def iter_directory_entries(root: Path) -> Iterable[SourceEntry]:
    for path in root.rglob("*"):
        relpath = path.relative_to(root).as_posix()
        stat = path.stat()
        yield SourceEntry(relpath=relpath, size_bytes=stat.st_size, is_dir=path.is_dir())


def iter_zip_entries(zip_path: Path) -> Iterable[SourceEntry]:
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            yield SourceEntry(
                relpath=PurePosixPath(info.filename).as_posix(),
                size_bytes=info.file_size,
                is_dir=info.is_dir(),
            )


def ignored_reason(relpath: str) -> str | None:
    for part in PurePosixPath(relpath).parts:
        if any(part.startswith(prefix) for prefix in IGNORED_PREFIXES):
            return "macos-sidecar"
    return None


def detect_kind(relpath: str) -> str:
    suffix = Path(relpath).suffix.lower()
    if suffix in MEDIA_EXTENSIONS:
        return "media"
    if suffix == ".json":
        return "sidecar"
    return "other"


def normalize_extension(relpath: str) -> str:
    return Path(relpath).suffix.lower()


def blob_storage_relpath(kind: str, sha256: str, extension: str) -> str:
    ext = extension if extension else ""
    return f"{kind}/sha256/{sha256[:2]}/{sha256[2:4]}/{sha256}{ext}"


def parse_timestamp_from_json_section(data: dict, key: str) -> str | None:
    section = data.get(key)
    if not isinstance(section, dict):
        return None
    raw = section.get("timestamp")
    if raw is None:
        return None
    try:
        value = dt.datetime.fromtimestamp(int(str(raw).strip()), tz=dt.timezone.utc)
    except (TypeError, ValueError, OSError):
        return None
    return value.replace(microsecond=0).isoformat()


def extract_lat_lon(data: dict, key: str) -> tuple[float | None, float | None]:
    section = data.get(key)
    if not isinstance(section, dict):
        return None, None
    lat = section.get("latitude")
    lon = section.get("longitude")
    try:
        return (
            float(lat) if lat is not None else None,
            float(lon) if lon is not None else None,
        )
    except (TypeError, ValueError):
        return None, None


def parse_sidecar_json(raw_bytes: bytes) -> ParsedSidecar:
    text = raw_bytes.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return ParsedSidecar(
            json_raw=text,
            parse_ok=False,
            parse_error=str(exc),
            title=None,
            photo_taken_ts=None,
            creation_ts=None,
            geo_lat=None,
            geo_lon=None,
            geo_exif_lat=None,
            geo_exif_lon=None,
        )

    title = data.get("title") if isinstance(data.get("title"), str) else None
    geo_lat, geo_lon = extract_lat_lon(data, "geoData")
    geo_exif_lat, geo_exif_lon = extract_lat_lon(data, "geoDataExif")
    return ParsedSidecar(
        json_raw=text,
        parse_ok=True,
        parse_error=None,
        title=title,
        photo_taken_ts=parse_timestamp_from_json_section(data, "photoTakenTime"),
        creation_ts=parse_timestamp_from_json_section(data, "creationTime"),
        geo_lat=geo_lat,
        geo_lon=geo_lon,
        geo_exif_lat=geo_exif_lat,
        geo_exif_lon=geo_exif_lon,
    )


def sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Importer:
    def __init__(self, conn: sqlite3.Connection, store_root: Path, ingest_mode: str):
        self.conn = conn
        self.store_root = store_root.resolve()
        self.ingest_mode = ingest_mode
        self.store_root.mkdir(parents=True, exist_ok=True)
        (self.store_root / ".tmp").mkdir(parents=True, exist_ok=True)

    def run_import(self, source: Path, limit: int | None, note: str | None) -> int:
        source = source.resolve()
        source_kind = detect_source_kind(source)
        batch_id = self._create_batch(source_kind, source, source.name, note)
        stats = {
            "total_entries": 0,
            "total_dirs": 0,
            "total_files": 0,
            "ignored_files": 0,
            "media_files": 0,
            "sidecar_files": 0,
            "other_files": 0,
            "new_blobs": 0,
            "existing_blobs": 0,
        }
        entry_iter = iter_directory_entries(source) if source_kind == "directory" else iter_zip_entries(source)

        try:
            processed_files = 0
            for entry in entry_iter:
                stats["total_entries"] += 1
                if entry.is_dir:
                    stats["total_dirs"] += 1
                    continue

                if limit is not None and processed_files >= limit:
                    break
                processed_files += 1
                stats["total_files"] += 1

                ignore_reason = ignored_reason(entry.relpath)
                detected_kind = detect_kind(entry.relpath)
                if ignore_reason:
                    stats["ignored_files"] += 1
                else:
                    stats[f"{detected_kind}_files"] += 1

                source_file_path = (source / entry.relpath) if source_kind == "directory" else None
                payload = self._load_payload(source_kind, source, entry.relpath, detected_kind)
                blob_id, is_new = self._ensure_blob(
                    source_kind, detected_kind, entry.relpath, source_file_path, payload
                )
                if is_new:
                    stats["new_blobs"] += 1
                else:
                    stats["existing_blobs"] += 1

                file_instance_id = self._insert_file_instance(
                    batch_id, blob_id, entry, detected_kind, ignore_reason
                )
                if detected_kind == "sidecar" and not ignore_reason:
                    if payload.raw_bytes is None:
                        raise ValueError("Sidecar payload must have bytes available.")
                    self._insert_sidecar_data(file_instance_id, payload.raw_bytes)

            self._finish_batch(batch_id, stats, "completed")
        except Exception:
            self._finish_batch(batch_id, stats, "failed")
            self.conn.commit()
            raise

        self.conn.commit()
        return batch_id

    def _create_batch(self, source_kind: str, source: Path, root_label: str, note: str | None) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO import_batch (
                imported_at, source_kind, source_ref, root_label, tool_version, note, status
            ) VALUES (?, ?, ?, ?, ?, ?, 'running')
            """,
            (utc_now_iso(), source_kind, str(source), root_label, TOOL_VERSION, note),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def _finish_batch(self, batch_id: int, stats: dict[str, int], status: str) -> None:
        self.conn.execute(
            """
            UPDATE import_batch
            SET status = ?,
                total_entries = ?,
                total_dirs = ?,
                total_files = ?,
                ignored_files = ?,
                media_files = ?,
                sidecar_files = ?,
                other_files = ?,
                new_blobs = ?,
                existing_blobs = ?
            WHERE id = ?
            """,
            (
                status,
                stats["total_entries"],
                stats["total_dirs"],
                stats["total_files"],
                stats["ignored_files"],
                stats["media_files"],
                stats["sidecar_files"],
                stats["other_files"],
                stats["new_blobs"],
                stats["existing_blobs"],
                batch_id,
            ),
        )

    def _load_payload(
        self, source_kind: str, source: Path, relpath: str, detected_kind: str
    ) -> FilePayload:
        if source_kind == "directory":
            file_path = source / relpath
            raw_bytes = file_path.read_bytes() if detected_kind == "sidecar" else None
            return FilePayload(
                sha256=sha256_path(file_path),
                size_bytes=file_path.stat().st_size,
                raw_bytes=raw_bytes,
            )

        with zipfile.ZipFile(source) as archive:
            with archive.open(relpath) as handle:
                raw_bytes = handle.read()
        return FilePayload(
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            size_bytes=len(raw_bytes),
            raw_bytes=raw_bytes,
        )

    def _ensure_blob(
        self,
        source_kind: str,
        kind: str,
        relpath: str,
        source_file_path: Path | None,
        payload: FilePayload,
    ) -> tuple[int, bool]:
        row = self.conn.execute("SELECT id FROM blob WHERE sha256 = ?", (payload.sha256,)).fetchone()
        if row:
            return int(row["id"]), False

        extension = normalize_extension(relpath)
        storage_rel = blob_storage_relpath(kind, payload.sha256, extension)
        target_path = self.store_root / storage_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)
        self._materialize_blob(source_kind, source_file_path, target_path, payload)

        cur = self.conn.execute(
            """
            INSERT INTO blob (sha256, size_bytes, kind, storage_relpath, original_extension, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (payload.sha256, payload.size_bytes, kind, storage_rel, extension, utc_now_iso()),
        )
        return int(cur.lastrowid), True

    def _materialize_blob(
        self,
        source_kind: str,
        source_file_path: Path | None,
        target_path: Path,
        payload: FilePayload,
    ) -> None:
        if (
            self.ingest_mode == "hardlink"
            and source_kind == "directory"
            and source_file_path is not None
        ):
            try:
                os.link(source_file_path, target_path)
                return
            except OSError:
                # Cross-device or FS limitations: fall back to copy semantics.
                pass

        if payload.raw_bytes is None and source_file_path is not None:
            tmp_fd, tmp_path = tempfile.mkstemp(prefix="blob-", dir=self.store_root / ".tmp")
            try:
                os.close(tmp_fd)
                shutil.copy2(source_file_path, tmp_path)
                shutil.move(tmp_path, target_path)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            return

        if payload.raw_bytes is None:
            raise ValueError("No bytes available to materialize blob.")

        tmp_fd, tmp_path = tempfile.mkstemp(prefix="blob-", dir=self.store_root / ".tmp")
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(payload.raw_bytes)
            shutil.move(tmp_path, target_path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _insert_file_instance(
        self,
        batch_id: int,
        blob_id: int,
        entry: SourceEntry,
        detected_kind: str,
        ignore_reason: str | None,
    ) -> int:
        name = PurePosixPath(entry.relpath).name
        cur = self.conn.execute(
            """
            INSERT INTO file_instance (
                import_batch_id, blob_id, original_relpath, basename, extension, detected_kind,
                is_ignored, ignore_reason, source_size_bytes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                blob_id,
                entry.relpath,
                name,
                Path(name).suffix.lower(),
                detected_kind,
                1 if ignore_reason else 0,
                ignore_reason,
                entry.size_bytes,
                utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)

    def _insert_sidecar_data(self, file_instance_id: int, raw_bytes: bytes) -> None:
        parsed = parse_sidecar_json(raw_bytes)
        self.conn.execute(
            """
            INSERT INTO sidecar_data (
                file_instance_id, json_raw, parse_ok, parse_error, title, photo_taken_ts, creation_ts,
                geo_lat, geo_lon, geo_exif_lat, geo_exif_lon
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_instance_id,
                parsed.json_raw,
                1 if parsed.parse_ok else 0,
                parsed.parse_error,
                parsed.title,
                parsed.photo_taken_ts,
                parsed.creation_ts,
                parsed.geo_lat,
                parsed.geo_lon,
                parsed.geo_exif_lat,
                parsed.geo_exif_lon,
            ),
        )


def blob_abs_path(store_root: Path, storage_relpath: str) -> Path:
    return store_root / storage_relpath


def is_previewable_image(blob_row: sqlite3.Row) -> bool:
    return blob_row["kind"] == "media" and blob_row["original_extension"].lower() in {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".heic",
    }


def preview_storage_relpath(sha256: str) -> str:
    return f"{sha256[:2]}/{sha256[2:4]}/{sha256}.jpg"


class PreviewManager:
    def __init__(self, conn: sqlite3.Connection, store_root: Path, preview_root: Path, preview_size: int):
        self.conn = conn
        self.store_root = store_root.resolve()
        self.preview_root = preview_root.resolve()
        self.preview_size = preview_size
        self.preview_root.mkdir(parents=True, exist_ok=True)
        (self.preview_root / ".tmp").mkdir(parents=True, exist_ok=True)

    def ensure_preview(self, blob_id: int) -> Path | None:
        blob_row = self.conn.execute(
            "SELECT id, sha256, storage_relpath, original_extension, kind FROM blob WHERE id = ?",
            (blob_id,),
        ).fetchone()
        if not blob_row or not is_previewable_image(blob_row):
            return None

        cached = self.conn.execute(
            "SELECT status, preview_relpath FROM preview_cache WHERE blob_id = ?",
            (blob_id,),
        ).fetchone()
        if cached and cached["status"] == "ready" and cached["preview_relpath"]:
            candidate = self.preview_root / cached["preview_relpath"]
            if candidate.exists():
                return candidate

        source_path = blob_abs_path(self.store_root, blob_row["storage_relpath"])
        preview_rel = preview_storage_relpath(blob_row["sha256"])
        target_path = self.preview_root / preview_rel
        target_path.parent.mkdir(parents=True, exist_ok=True)

        tmp_fd, tmp_path = tempfile.mkstemp(prefix="preview-", suffix=".jpg", dir=self.preview_root / ".tmp")
        os.close(tmp_fd)
        try:
            result = subprocess.run(
                [
                    "sips",
                    "-s",
                    "format",
                    "jpeg",
                    "-Z",
                    str(self.preview_size),
                    str(source_path),
                    "--out",
                    tmp_path,
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode != 0:
                self._upsert_preview(blob_id, "failed", None, result.stderr.strip() or result.stdout.strip())
                return None
            shutil.move(tmp_path, target_path)
            self._upsert_preview(blob_id, "ready", preview_rel, None)
            return target_path
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _upsert_preview(
        self, blob_id: int, status: str, preview_relpath: str | None, error: str | None
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO preview_cache (blob_id, status, preview_relpath, generated_at, error)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(blob_id) DO UPDATE SET
                status = excluded.status,
                preview_relpath = excluded.preview_relpath,
                generated_at = excluded.generated_at,
                error = excluded.error
            """,
            (blob_id, status, preview_relpath, utc_now_iso(), error),
        )
        self.conn.commit()

    def generate_for_batch(self, batch_value: str, limit: int | None) -> dict[str, int]:
        if batch_value == "all":
            sql = """
                SELECT DISTINCT b.id
                FROM blob b
                WHERE b.kind = 'media'
                  AND b.original_extension IN ('.jpg', '.jpeg', '.png', '.gif', '.heic')
                ORDER BY b.id
            """
            rows = self.conn.execute(sql).fetchall()
        else:
            batch_id = resolve_batch_id(self.conn, batch_value)
            rows = self.conn.execute(
                """
                SELECT DISTINCT b.id
                FROM file_instance fi
                JOIN blob b ON b.id = fi.blob_id
                WHERE fi.import_batch_id = ?
                  AND fi.detected_kind = 'media'
                  AND fi.is_ignored = 0
                  AND b.original_extension IN ('.jpg', '.jpeg', '.png', '.gif', '.heic')
                ORDER BY b.id
                """,
                (batch_id,),
            ).fetchall()

        stats = {"generated": 0, "existing": 0, "failed": 0, "skipped": 0}
        processed = 0
        for row in rows:
            if limit is not None and processed >= limit:
                break
            processed += 1
            cached = self.conn.execute(
                "SELECT status, preview_relpath FROM preview_cache WHERE blob_id = ?",
                (row["id"],),
            ).fetchone()
            if cached and cached["status"] == "ready" and cached["preview_relpath"]:
                candidate = self.preview_root / cached["preview_relpath"]
                if candidate.exists():
                    stats["existing"] += 1
                    continue

            result = self.ensure_preview(int(row["id"]))
            if result is None:
                stats["failed"] += 1
            else:
                stats["generated"] += 1

        return stats


def resolve_batch_id(conn: sqlite3.Connection, batch_value: str) -> int:
    if batch_value == "latest":
        row = conn.execute("SELECT id FROM import_batch ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            raise ValueError("No import batches found.")
        return int(row["id"])

    try:
        batch_id = int(batch_value)
    except ValueError as exc:
        raise ValueError(f"Invalid batch id: {batch_value}") from exc

    row = conn.execute("SELECT id FROM import_batch WHERE id = ?", (batch_id,)).fetchone()
    if not row:
        raise ValueError(f"Batch not found: {batch_id}")
    return batch_id


def audit_batch(conn: sqlite3.Connection, batch_id: int) -> str:
    batch = conn.execute("SELECT * FROM import_batch WHERE id = ?", (batch_id,)).fetchone()
    if not batch:
        raise ValueError(f"Batch not found: {batch_id}")

    counts = conn.execute(
        """
        SELECT
            SUM(CASE WHEN detected_kind = 'media' AND is_ignored = 0 THEN 1 ELSE 0 END) AS media_instances,
            SUM(CASE WHEN detected_kind = 'sidecar' AND is_ignored = 0 THEN 1 ELSE 0 END) AS sidecar_instances,
            SUM(CASE WHEN detected_kind = 'other' AND is_ignored = 0 THEN 1 ELSE 0 END) AS other_instances,
            SUM(CASE WHEN is_ignored = 1 THEN 1 ELSE 0 END) AS ignored_instances
        FROM file_instance
        WHERE import_batch_id = ?
        """,
        (batch_id,),
    ).fetchone()

    duplicate_groups = conn.execute(
        """
        SELECT COUNT(*) AS groups, COALESCE(SUM(instance_count - 1), 0) AS extra_instances
        FROM (
            SELECT blob_id, COUNT(*) AS instance_count
            FROM file_instance
            WHERE import_batch_id = ?
            GROUP BY blob_id
            HAVING COUNT(*) > 1
        )
        """,
        (batch_id,),
    ).fetchone()

    sidecar_stats = conn.execute(
        """
        SELECT
            COUNT(*) AS total_sidecars,
            SUM(CASE WHEN parse_ok = 1 THEN 1 ELSE 0 END) AS parsed_ok,
            SUM(CASE WHEN parse_ok = 0 THEN 1 ELSE 0 END) AS parsed_failed,
            SUM(CASE WHEN title IS NULL OR title = '' THEN 1 ELSE 0 END) AS missing_title,
            SUM(CASE WHEN photo_taken_ts IS NULL THEN 1 ELSE 0 END) AS missing_photo_taken,
            SUM(CASE WHEN creation_ts IS NULL THEN 1 ELSE 0 END) AS missing_creation,
            SUM(CASE WHEN geo_lat IS NULL OR geo_lon IS NULL THEN 1 ELSE 0 END) AS missing_geo,
            SUM(CASE WHEN geo_exif_lat IS NULL OR geo_exif_lon IS NULL THEN 1 ELSE 0 END) AS missing_geo_exif
        FROM sidecar_data sd
        JOIN file_instance fi ON fi.id = sd.file_instance_id
        WHERE fi.import_batch_id = ?
        """,
        (batch_id,),
    ).fetchone()

    missing_blob_refs = conn.execute(
        """
        SELECT SUM(CASE WHEN b.id IS NULL THEN 1 ELSE 0 END) AS value
        FROM file_instance fi
        LEFT JOIN blob b ON b.id = fi.blob_id
        WHERE fi.import_batch_id = ?
        """,
        (batch_id,),
    ).fetchone()

    lines = [
        f"Batch: {batch['id']}",
        f"Status: {batch['status']}",
        f"Imported at: {batch['imported_at']}",
        f"Source: {batch['source_kind']} {batch['source_ref']}",
        f"Root label: {batch['root_label']}",
        f"Tool version: {batch['tool_version']}",
        "",
        "Entry counts:",
        f"  total_entries: {batch['total_entries']}",
        f"  total_dirs: {batch['total_dirs']}",
        f"  total_files: {batch['total_files']}",
        f"  ignored_files: {batch['ignored_files']}",
        f"  media_files: {batch['media_files']}",
        f"  sidecar_files: {batch['sidecar_files']}",
        f"  other_files: {batch['other_files']}",
        "",
        "Blob storage:",
        f"  new_blobs: {batch['new_blobs']}",
        f"  existing_blobs: {batch['existing_blobs']}",
        f"  missing_blob_refs: {missing_blob_refs['value'] or 0}",
        "",
        "Instances:",
        f"  media_instances: {counts['media_instances'] or 0}",
        f"  sidecar_instances: {counts['sidecar_instances'] or 0}",
        f"  other_instances: {counts['other_instances'] or 0}",
        f"  ignored_instances: {counts['ignored_instances'] or 0}",
        "",
        "Duplicates within batch:",
        f"  duplicate_blob_groups: {duplicate_groups['groups'] or 0}",
        f"  duplicate_extra_instances: {duplicate_groups['extra_instances'] or 0}",
        "",
        "Sidecar parse:",
        f"  total_sidecars: {sidecar_stats['total_sidecars'] or 0}",
        f"  parsed_ok: {sidecar_stats['parsed_ok'] or 0}",
        f"  parsed_failed: {sidecar_stats['parsed_failed'] or 0}",
        f"  missing_title: {sidecar_stats['missing_title'] or 0}",
        f"  missing_photo_taken: {sidecar_stats['missing_photo_taken'] or 0}",
        f"  missing_creation: {sidecar_stats['missing_creation'] or 0}",
        f"  missing_geo: {sidecar_stats['missing_geo'] or 0}",
        f"  missing_geo_exif: {sidecar_stats['missing_geo_exif'] or 0}",
    ]
    return "\n".join(lines)


def html_page(title: str, body: str) -> bytes:
    doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>{html.escape(title)}</title>
  <style>
    body {{ font-family: sans-serif; margin: 24px; line-height: 1.4; }}
    table {{ border-collapse: collapse; width: 100%; }}
    th, td {{ border: 1px solid #ccc; padding: 6px 8px; text-align: left; vertical-align: top; }}
    th {{ background: #f5f5f5; }}
    code {{ background: #f3f3f3; padding: 1px 4px; }}
    nav a {{ margin-right: 12px; }}
    .muted {{ color: #666; }}
    img.thumb {{ max-width: 256px; max-height: 256px; }}
  </style>
</head>
<body>
{body}
</body>
</html>"""
    return doc.encode("utf-8")


def make_handler(
    db_path: Path, store_root: Path, preview_root: Path, preview_size: int, default_ingest_mode: str
):
    class FotostoreHandler(BaseHTTPRequestHandler):
        def _connect(self) -> sqlite3.Connection:
            conn = connect_db(db_path)
            return conn

        def _send_html(self, title: str, body: str, status: int = 200) -> None:
            payload = html_page(title, body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _send_file(self, path: Path, content_type: str | None = None) -> None:
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_svg_placeholder(self, label: str, status: int = 200) -> None:
            safe = html.escape(label)
            svg = (
                "<svg xmlns='http://www.w3.org/2000/svg' width='320' height='240' viewBox='0 0 320 240'>"
                "<rect width='320' height='240' fill='#efefef'/>"
                "<rect x='8' y='8' width='304' height='224' fill='none' stroke='#c9c9c9'/>"
                "<text x='160' y='120' text-anchor='middle' dominant-baseline='middle' "
                "font-family='sans-serif' font-size='16' fill='#666'>"
                f"{safe}</text></svg>"
            ).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(svg)))
            self.end_headers()
            self.wfile.write(svg)

        def _redirect(self, location: str) -> None:
            self.send_response(303)
            self.send_header("Location", location)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path
            query = urllib.parse.parse_qs(parsed.query)
            try:
                if route == "/":
                    return self._handle_index()
                if route == "/import":
                    return self._handle_import_form(query)
                if route == "/files":
                    return self._handle_files(query)
                if route == "/problems":
                    return self._handle_problems(query)
                if route == "/timeline":
                    return self._handle_timeline(query)
                if route == "/duplicates":
                    return self._handle_duplicates(query)
                if route.startswith("/file/"):
                    return self._handle_file_detail(route)
                if route.startswith("/blob/"):
                    return self._handle_blob(route)
                if route.startswith("/preview/"):
                    return self._handle_preview(route)
                self._send_html("Not Found", "<h1>Not Found</h1>", status=404)
            except Exception as exc:
                self._send_html("Error", f"<h1>Error</h1><pre>{html.escape(str(exc))}</pre>", status=500)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            route = parsed.path
            try:
                if route == "/import":
                    return self._handle_import_submit()
                self._send_html("Not Found", "<h1>Not Found</h1>", status=404)
            except Exception as exc:
                self._send_html("Error", f"<h1>Error</h1><pre>{html.escape(str(exc))}</pre>", status=500)

        def _handle_index(self) -> None:
            conn = self._connect()
            try:
                batches = conn.execute(
                    "SELECT id, status, root_label, source_kind, total_files, media_files, sidecar_files, new_blobs, existing_blobs FROM import_batch ORDER BY id DESC"
                ).fetchall()
                global_counts = conn.execute(
                    """
                    SELECT
                        SUM(CASE WHEN detected_kind = 'media' AND is_ignored = 0 THEN 1 ELSE 0 END) AS media_count,
                        SUM(CASE WHEN detected_kind = 'sidecar' AND is_ignored = 0 THEN 1 ELSE 0 END) AS sidecar_count,
                        SUM(CASE WHEN detected_kind = 'other' AND is_ignored = 0 THEN 1 ELSE 0 END) AS other_count,
                        SUM(CASE WHEN is_ignored = 1 THEN 1 ELSE 0 END) AS ignored_count
                    FROM file_instance
                    """
                ).fetchone()
                duplicate_groups = conn.execute(
                    """
                    SELECT COUNT(*) AS groups
                    FROM (
                        SELECT blob_id
                        FROM file_instance
                        GROUP BY blob_id
                        HAVING COUNT(*) > 1
                    )
                    """
                ).fetchone()
            finally:
                conn.close()

            rows = "".join(
                f"<tr><td>{row['id']}</td><td>{html.escape(row['status'])}</td><td>{html.escape(row['root_label'])}</td>"
                f"<td>{html.escape(row['source_kind'])}</td><td>{row['total_files']}</td><td>{row['media_files']}</td>"
                f"<td>{row['sidecar_files']}</td><td>{row['new_blobs']}</td><td>{row['existing_blobs']}</td>"
                f"<td><a href='/files?batch={row['id']}'>Open Files</a></td></tr>"
                for row in batches
            )
            body = (
                "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
                "<h1>Imports</h1>"
                f"<p class='muted'>Media: {global_counts['media_count'] or 0} | "
                f"Sidecar: {global_counts['sidecar_count'] or 0} | "
                f"Other: {global_counts['other_count'] or 0} | "
                f"Ignored: {global_counts['ignored_count'] or 0} | "
                f"Duplicate groups: {duplicate_groups['groups'] or 0}</p>"
                "<table><tr><th>ID</th><th>Status</th><th>Root</th><th>Kind</th><th>Files</th><th>Media</th>"
                "<th>Sidecar</th><th>New Blobs</th><th>Existing Blobs</th><th>View</th></tr>"
                f"{rows}</table>"
            )
            self._send_html("Imports", body)

        def _handle_import_form(self, query: dict[str, list[str]]) -> None:
            source = html.escape(query.get("source", [""])[0])
            note = html.escape(query.get("note", [""])[0])
            limit = html.escape(query.get("limit", [""])[0])
            ingest_mode = html.escape(query.get("ingest_mode", [default_ingest_mode])[0] or default_ingest_mode)
            body = (
                "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
                "<h1>New Import</h1>"
                "<form method='post' action='/import'>"
                "<p><label>Source path<br><input type='text' name='source' size='100' value='" + source + "'></label></p>"
                "<p><label>Note<br><input type='text' name='note' size='100' value='" + note + "'></label></p>"
                "<p><label>Limit (optional)<br><input type='text' name='limit' value='" + limit + "'></label></p>"
                "<p><label>Ingest mode<br><select name='ingest_mode'>"
                + (
                    f"<option value='copy' {'selected' if ingest_mode == 'copy' else ''}>copy</option>"
                    f"<option value='hardlink' {'selected' if ingest_mode == 'hardlink' else ''}>hardlink</option>"
                )
                + "</select></label></p>"
                "<p class='muted'>Source can be a directory or a .zip path visible on this machine.</p>"
                "<p class='muted'>macOS tip: in Finder select a file or folder and press <code>Option+Command+C</code> to copy the full path.</p>"
                "<p class='muted'>Import runs in the background, so the page returns immediately and batch status updates on the Imports page.</p>"
                "<p><button type='submit'>Start Import</button></p>"
                "</form>"
            )
            self._send_html("New Import", body)

        def _handle_import_submit(self) -> None:
            content_length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_length).decode("utf-8", errors="replace")
            form = urllib.parse.parse_qs(raw)
            source_value = (form.get("source", [""])[0]).strip()
            note = (form.get("note", [""])[0]).strip() or None
            limit_value = (form.get("limit", [""])[0]).strip()
            ingest_mode = (form.get("ingest_mode", [default_ingest_mode])[0]).strip() or default_ingest_mode

            if not source_value:
                self._redirect("/import?note=missing-source")
                return
            if not Path(source_value).exists():
                self._send_html(
                    "Import Error",
                    "<nav><a href='/'>Imports</a><a href='/import'>New Import</a></nav>"
                    f"<h1>Import Error</h1><p>Path not found: <code>{html.escape(source_value)}</code></p>",
                    status=400,
                )
                return

            limit = int(limit_value) if limit_value else None
            script_path = Path(__file__).resolve()
            cmd = [
                sys.executable,
                str(script_path),
                "--db",
                str(db_path),
                "--store-root",
                str(store_root),
                "--preview-root",
                str(preview_root),
                "--preview-size",
                str(preview_size),
                "--ingest-mode",
                ingest_mode,
                "import",
                source_value,
            ]
            if note:
                cmd.extend(["--note", note])
            if limit is not None:
                cmd.extend(["--limit", str(limit)])
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self._redirect("/")

        def _handle_files(self, query: dict[str, list[str]]) -> None:
            batch = query.get("batch", [None])[0]
            kind = query.get("kind", [None])[0]
            ignored = query.get("ignored", [None])[0]
            blob_id = query.get("blob_id", [None])[0]
            page = max(1, int(query.get("page", ["1"])[0]))
            page_size = 100
            offset = (page - 1) * page_size

            where = []
            params: list[object] = []
            if batch:
                where.append("fi.import_batch_id = ?")
                params.append(int(batch))
            if kind:
                where.append("fi.detected_kind = ?")
                params.append(kind)
            if blob_id:
                where.append("fi.blob_id = ?")
                params.append(int(blob_id))
            if ignored == "1":
                where.append("fi.is_ignored = 1")
            elif ignored == "0":
                where.append("fi.is_ignored = 0")
            clause = f"WHERE {' AND '.join(where)}" if where else ""

            conn = self._connect()
            try:
                totals = conn.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_rows,
                        SUM(CASE WHEN fi.detected_kind = 'media' AND fi.is_ignored = 0 THEN 1 ELSE 0 END) AS media_rows,
                        SUM(CASE WHEN fi.detected_kind = 'sidecar' AND fi.is_ignored = 0 THEN 1 ELSE 0 END) AS sidecar_rows,
                        SUM(CASE WHEN fi.detected_kind = 'other' AND fi.is_ignored = 0 THEN 1 ELSE 0 END) AS other_rows,
                        SUM(CASE WHEN fi.is_ignored = 1 THEN 1 ELSE 0 END) AS ignored_rows
                    FROM file_instance fi
                    {clause}
                    """,
                    params,
                ).fetchone()
                rows = conn.execute(
                    f"""
                    SELECT fi.id, fi.import_batch_id, fi.original_relpath, fi.detected_kind, fi.is_ignored,
                           b.id AS blob_id, b.storage_relpath, b.original_extension
                    FROM file_instance fi
                    JOIN blob b ON b.id = fi.blob_id
                    {clause}
                    ORDER BY fi.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (*params, page_size, offset),
                ).fetchall()
            finally:
                conn.close()

            table_rows = []
            for row in rows:
                preview_html = ""
                if row["detected_kind"] == "media" and row["original_extension"].lower() in {".jpg", ".jpeg", ".png", ".gif", ".heic"}:
                    preview_html = f"<img class='thumb' src='/preview/{row['blob_id']}' alt='preview'>"
                table_rows.append(
                    "<tr>"
                    f"<td>{row['id']}</td>"
                    f"<td>{row['import_batch_id']}</td>"
                    f"<td>{html.escape(row['detected_kind'])}</td>"
                    f"<td>{row['is_ignored']}</td>"
                    f"<td><a href='/file/{row['id']}'>{html.escape(row['original_relpath'])}</a></td>"
                    f"<td>{preview_html}</td>"
                    "</tr>"
                )

            base_nav = "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
            nav_parts = [base_nav]
            quick_links = [
                ("All", {"batch": batch or "", "page": 1}),
                ("Media", {"batch": batch or "", "kind": "media", "ignored": 0, "page": 1}),
                ("Sidecar", {"batch": batch or "", "kind": "sidecar", "ignored": 0, "page": 1}),
                ("Other", {"batch": batch or "", "kind": "other", "ignored": 0, "page": 1}),
                ("Ignored", {"batch": batch or "", "ignored": 1, "page": 1}),
            ]
            nav_parts.append(
                "<p>"
                + " | ".join(
                    f"<a href='/files?{urllib.parse.urlencode(link_q)}'>{label}</a>"
                    for label, link_q in quick_links
                )
                + "</p>"
            )
            nav_parts.append(
                f"<p class='muted'>Page {page} | Rows: {totals['total_rows'] or 0} | "
                f"Media: {totals['media_rows'] or 0} | Sidecar: {totals['sidecar_rows'] or 0} | "
                f"Other: {totals['other_rows'] or 0} | Ignored: {totals['ignored_rows'] or 0}</p>"
            )
            if page > 1:
                prev_q = urllib.parse.urlencode(
                    {
                        "batch": batch or "",
                        "kind": kind or "",
                        "ignored": ignored or "",
                        "blob_id": blob_id or "",
                        "page": page - 1,
                    }
                )
                nav_parts.append(f"<a href='/files?{prev_q}'>Previous</a>")
            next_q = urllib.parse.urlencode(
                {
                    "batch": batch or "",
                    "kind": kind or "",
                    "ignored": ignored or "",
                    "blob_id": blob_id or "",
                    "page": page + 1,
                }
            )
            nav_parts.append(f"<a href='/files?{next_q}'>Next</a>")

            body = (
                "".join(nav_parts)
                + "<h1>Files</h1>"
                + "<table><tr><th>ID</th><th>Batch</th><th>Kind</th><th>Ignored</th><th>Original Path</th><th>Preview</th></tr>"
                + "".join(table_rows)
                + "</table>"
            )
            self._send_html("Files", body)

        def _handle_duplicates(self, query: dict[str, list[str]]) -> None:
            page = max(1, int(query.get("page", ["1"])[0]))
            page_size = 50
            offset = (page - 1) * page_size
            conn = self._connect()
            try:
                groups = conn.execute(
                    """
                    SELECT b.id AS blob_id, b.sha256, b.storage_relpath, COUNT(*) AS instance_count
                    FROM file_instance fi
                    JOIN blob b ON b.id = fi.blob_id
                    GROUP BY fi.blob_id
                    HAVING COUNT(*) > 1
                    ORDER BY instance_count DESC, b.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (page_size, offset),
                ).fetchall()
            finally:
                conn.close()

            rows = []
            for group in groups:
                detail_q = urllib.parse.urlencode({"blob_id": group["blob_id"]})
                rows.append(
                    "<tr>"
                    f"<td>{group['blob_id']}</td>"
                    f"<td>{group['instance_count']}</td>"
                    f"<td><code>{html.escape(group['sha256'])}</code></td>"
                    f"<td><code>{html.escape(group['storage_relpath'])}</code></td>"
                    f"<td><a href='/files?{detail_q}'>Open via Files Filter (manual)</a></td>"
                    "</tr>"
                )

            nav = ["<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"]
            nav.append(f"<p class='muted'>Page {page}</p>")
            if page > 1:
                nav.append(f"<a href='/duplicates?page={page - 1}'>Previous</a>")
            nav.append(f"<a href='/duplicates?page={page + 1}'>Next</a>")
            body = (
                "".join(nav)
                + "<h1>Duplicate Blob Groups</h1>"
                + "<table><tr><th>Blob ID</th><th>Instances</th><th>SHA256</th><th>Storage Path</th><th>Action</th></tr>"
                + "".join(rows)
                + "</table>"
            )
            self._send_html("Duplicates", body)

        def _handle_problems(self, query: dict[str, list[str]]) -> None:
            problem = query.get("type", ["media-no-sidecar"])[0]
            batch = query.get("batch", [None])[0]
            page = max(1, int(query.get("page", ["1"])[0]))
            page_size = 100
            offset = (page - 1) * page_size

            params: list[object] = []
            batch_clause = ""
            if batch:
                batch_clause = " AND fi.import_batch_id = ?"
                params.append(int(batch))

            conn = self._connect()
            try:
                if problem == "media-no-sidecar":
                    sql = f"""
                        SELECT fi.id, fi.import_batch_id, fi.original_relpath, fi.basename
                        FROM file_instance fi
                        WHERE fi.detected_kind = 'media'
                          AND fi.is_ignored = 0
                          {batch_clause}
                          AND NOT EXISTS (
                              SELECT 1
                              FROM file_instance s
                              JOIN sidecar_data sd ON sd.file_instance_id = s.id
                              WHERE s.import_batch_id = fi.import_batch_id
                                AND s.detected_kind = 'sidecar'
                                AND s.is_ignored = 0
                                AND sd.title = fi.basename
                          )
                        ORDER BY fi.id DESC
                        LIMIT ? OFFSET ?
                    """
                    title = "Media Without Sidecar"
                    rows = conn.execute(sql, (*params, page_size, offset)).fetchall()
                    table_rows = "".join(
                        f"<tr><td>{row['id']}</td><td>{row['import_batch_id']}</td>"
                        f"<td><a href='/file/{row['id']}'>{html.escape(row['original_relpath'])}</a></td></tr>"
                        for row in rows
                    )
                    table = "<table><tr><th>File ID</th><th>Batch</th><th>Media</th></tr>" + table_rows + "</table>"
                elif problem == "sidecar-no-media":
                    sql = f"""
                        SELECT fi.id, fi.import_batch_id, fi.original_relpath, sd.title
                        FROM file_instance fi
                        JOIN sidecar_data sd ON sd.file_instance_id = fi.id
                        WHERE fi.detected_kind = 'sidecar'
                          AND fi.is_ignored = 0
                          {batch_clause}
                          AND NOT EXISTS (
                              SELECT 1
                              FROM file_instance m
                              WHERE m.import_batch_id = fi.import_batch_id
                                AND m.detected_kind = 'media'
                                AND m.is_ignored = 0
                                AND m.basename = sd.title
                          )
                        ORDER BY fi.id DESC
                        LIMIT ? OFFSET ?
                    """
                    title = "Sidecar Without Media"
                    rows = conn.execute(sql, (*params, page_size, offset)).fetchall()
                    table_rows = "".join(
                        f"<tr><td>{row['id']}</td><td>{row['import_batch_id']}</td>"
                        f"<td><a href='/file/{row['id']}'>{html.escape(row['original_relpath'])}</a></td>"
                        f"<td>{html.escape(str(row['title']))}</td></tr>"
                        for row in rows
                    )
                    table = "<table><tr><th>File ID</th><th>Batch</th><th>Sidecar</th><th>Title</th></tr>" + table_rows + "</table>"
                else:
                    sql = f"""
                        SELECT m.id, m.import_batch_id, m.original_relpath, sd.geo_lat, sd.geo_lon
                        FROM file_instance m
                        JOIN file_instance s ON s.import_batch_id = m.import_batch_id
                        JOIN sidecar_data sd ON sd.file_instance_id = s.id
                        WHERE m.detected_kind = 'media'
                          AND m.is_ignored = 0
                          AND s.detected_kind = 'sidecar'
                          AND s.is_ignored = 0
                          AND sd.title = m.basename
                          AND sd.geo_lat IS NOT NULL
                          AND sd.geo_lon IS NOT NULL
                          {batch_clause.replace('fi.', 'm.')}
                        ORDER BY m.id DESC
                        LIMIT ? OFFSET ?
                    """
                    title = "Media With Sidecar GPS"
                    rows = conn.execute(sql, (*params, page_size, offset)).fetchall()
                    table_rows = "".join(
                        f"<tr><td>{row['id']}</td><td>{row['import_batch_id']}</td>"
                        f"<td><a href='/file/{row['id']}'>{html.escape(row['original_relpath'])}</a></td>"
                        f"<td>{row['geo_lat']}, {row['geo_lon']}</td></tr>"
                        for row in rows
                    )
                    table = "<table><tr><th>File ID</th><th>Batch</th><th>Media</th><th>GPS From Sidecar</th></tr>" + table_rows + "</table>"
            finally:
                conn.close()

            links = [
                ("Media Without Sidecar", "media-no-sidecar"),
                ("Sidecar Without Media", "sidecar-no-media"),
                ("Media With Sidecar GPS", "media-with-sidecar-gps"),
            ]
            nav = (
                "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
                + "<p>"
                + " | ".join(
                    f"<a href='/problems?{urllib.parse.urlencode({'type': slug, 'batch': batch or ''})}'>{label}</a>"
                    for label, slug in links
                )
                + "</p>"
            )
            if page > 1:
                nav += f"<a href='/problems?{urllib.parse.urlencode({'type': problem, 'batch': batch or '', 'page': page - 1})}'>Previous</a> "
            nav += f"<a href='/problems?{urllib.parse.urlencode({'type': problem, 'batch': batch or '', 'page': page + 1})}'>Next</a>"
            body = nav + f"<h1>{html.escape(title)}</h1>" + table
            if problem == "media-with-sidecar-gps":
                body += "<p class='muted'>This is a heuristic: current DB does not yet store embedded GPS, so this means the matched sidecar has GPS, not necessarily that the file lacks it.</p>"
            self._send_html(title, body)

        def _handle_timeline(self, query: dict[str, list[str]]) -> None:
            batch = query.get("batch", [None])[0]
            page = max(1, int(query.get("page", ["1"])[0]))
            page_size = 80
            offset = (page - 1) * page_size

            params: list[object] = []
            batch_clause = ""
            if batch:
                batch_clause = " AND fi.import_batch_id = ?"
                params.append(int(batch))

            timeline_expr = """
                (
                    SELECT COALESCE(sd.photo_taken_ts, sd.creation_ts)
                    FROM file_instance s
                    JOIN sidecar_data sd ON sd.file_instance_id = s.id
                    WHERE s.import_batch_id = fi.import_batch_id
                      AND s.detected_kind = 'sidecar'
                      AND s.is_ignored = 0
                      AND sd.title = fi.basename
                    ORDER BY sd.photo_taken_ts DESC, sd.creation_ts DESC
                    LIMIT 1
                )
            """

            conn = self._connect()
            try:
                rows = conn.execute(
                    f"""
                    SELECT
                        fi.id,
                        fi.import_batch_id,
                        fi.original_relpath,
                        b.id AS blob_id,
                        b.original_extension,
                        {timeline_expr} AS timeline_ts
                    FROM file_instance fi
                    JOIN blob b ON b.id = fi.blob_id
                    WHERE fi.detected_kind = 'media'
                      AND fi.is_ignored = 0
                      {batch_clause}
                      AND {timeline_expr} IS NOT NULL
                    ORDER BY timeline_ts DESC, fi.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (*params, page_size, offset),
                ).fetchall()
            finally:
                conn.close()

            cards = []
            for row in rows:
                media_html = ""
                ext = row["original_extension"].lower()
                if ext in {".jpg", ".jpeg", ".png", ".gif", ".heic"}:
                    media_html = f"<img class='thumb' src='/preview/{row['blob_id']}' alt='preview'>"
                elif ext in {".mp4", ".mov"}:
                    media_html = (
                        "<div style='width:320px; height:240px; background:#efefef; border:1px solid #c9c9c9; "
                        "display:flex; align-items:center; justify-content:center; color:#666'>Video</div>"
                    )

                cards.append(
                    "<div style='display:inline-block; width:320px; margin:8px; vertical-align:top'>"
                    f"<p><strong>{html.escape(str(row['timeline_ts']))}</strong></p>"
                    f"<p>{media_html}</p>"
                    f"<p><a href='/file/{row['id']}'>{html.escape(row['original_relpath'])}</a></p>"
                    f"<p class='muted'>batch {row['import_batch_id']}</p>"
                    "</div>"
                )

            nav = "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
            if page > 1:
                nav += f"<a href='/timeline?{urllib.parse.urlencode({'batch': batch or '', 'page': page - 1})}'>Previous</a> "
            nav += f"<a href='/timeline?{urllib.parse.urlencode({'batch': batch or '', 'page': page + 1})}'>Next</a>"
            body = nav + "<h1>Timeline</h1>" + "<p class='muted'>Continuous paged gallery ordered by sidecar-derived date (heuristic).</p>" + "".join(cards)
            self._send_html("Timeline", body)

        def _handle_file_detail(self, route: str) -> None:
            file_id = int(route.rsplit("/", 1)[-1])
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT fi.*, b.storage_relpath, b.kind AS blob_kind, b.original_extension, b.sha256
                    FROM file_instance fi
                    JOIN blob b ON b.id = fi.blob_id
                    WHERE fi.id = ?
                    """,
                    (file_id,),
                ).fetchone()
                sidecar = conn.execute(
                    "SELECT * FROM sidecar_data WHERE file_instance_id = ?",
                    (file_id,),
                ).fetchone()
            finally:
                conn.close()

            if not row:
                self._send_html("Not Found", "<h1>File not found</h1>", status=404)
                return

            preview_html = ""
            if row["detected_kind"] == "media":
                if row["original_extension"].lower() in {".jpg", ".jpeg", ".png", ".gif", ".heic"}:
                    preview_html = f"<p><img class='thumb' src='/preview/{row['blob_id']}' alt='preview'></p>"
                elif row["original_extension"].lower() in {".mp4", ".mov"}:
                    preview_html = f"<video controls style='max-width:640px' src='/blob/{row['blob_id']}'></video>"

            sidecar_html = ""
            if sidecar:
                sidecar_html = (
                    "<h2>Sidecar Data</h2>"
                    f"<p><strong>title</strong>: {html.escape(str(sidecar['title']))}</p>"
                    f"<p><strong>photo_taken_ts</strong>: {html.escape(str(sidecar['photo_taken_ts']))}</p>"
                    f"<p><strong>creation_ts</strong>: {html.escape(str(sidecar['creation_ts']))}</p>"
                    f"<p><strong>geo</strong>: {sidecar['geo_lat']}, {sidecar['geo_lon']}</p>"
                    f"<p><strong>geo_exif</strong>: {sidecar['geo_exif_lat']}, {sidecar['geo_exif_lon']}</p>"
                    f"<details><summary>Raw JSON</summary><pre>{html.escape(sidecar['json_raw'])}</pre></details>"
                )

            body = (
                "<nav><a href='/'>Imports</a><a href='/import'>New Import</a><a href='/files'>All Files</a><a href='/timeline'>Timeline</a><a href='/problems'>Problems</a><a href='/duplicates'>Duplicates</a></nav>"
                f"<h1>File {row['id']}</h1>"
                f"<p><strong>original_relpath</strong>: <code>{html.escape(row['original_relpath'])}</code></p>"
                f"<p><strong>detected_kind</strong>: {html.escape(row['detected_kind'])}</p>"
                f"<p><strong>blob</strong>: <code>{html.escape(row['storage_relpath'])}</code></p>"
                f"<p><strong>sha256</strong>: <code>{html.escape(row['sha256'])}</code></p>"
                f"<p><a href='/blob/{row['blob_id']}'>Open Blob</a></p>"
                f"{preview_html}"
                f"{sidecar_html}"
            )
            self._send_html(f"File {file_id}", body)

        def _handle_blob(self, route: str) -> None:
            blob_id = int(route.rsplit("/", 1)[-1])
            conn = self._connect()
            try:
                row = conn.execute("SELECT storage_relpath FROM blob WHERE id = ?", (blob_id,)).fetchone()
            finally:
                conn.close()
            if not row:
                self.send_error(404)
                return
            self._send_file(blob_abs_path(store_root, row["storage_relpath"]))

        def _handle_preview(self, route: str) -> None:
            blob_id = int(route.rsplit("/", 1)[-1])
            conn = self._connect()
            try:
                blob_row = conn.execute(
                    "SELECT storage_relpath, original_extension FROM blob WHERE id = ?",
                    (blob_id,),
                ).fetchone()
                manager = PreviewManager(conn, store_root, preview_root, preview_size)
                path = manager.ensure_preview(blob_id)
            finally:
                conn.close()
            if path:
                self._send_file(path, "image/jpeg")
                return
            if blob_row and blob_row["original_extension"].lower() in {".jpg", ".jpeg", ".png", ".gif", ".heic"}:
                self._send_svg_placeholder("Preview unavailable")
                return
            self._send_svg_placeholder("No preview", status=404)

    return FotostoreHandler


def main() -> int:
    args = parse_args()
    db_path, store_root, ingest_mode, preview_root, preview_size = resolve_runtime_paths(args)
    conn = connect_db(db_path.resolve())
    init_db(conn)

    try:
        if args.command == "import":
            importer = Importer(conn, store_root.resolve(), ingest_mode)
            batch_id = importer.run_import(args.source, args.limit, args.note)
            print(f"Imported batch {batch_id}")
            print(audit_batch(conn, batch_id))
            return 0

        if args.command == "audit-import":
            batch_id = resolve_batch_id(conn, args.batch)
            print(audit_batch(conn, batch_id))
            return 0
        if args.command == "preview-generate":
            manager = PreviewManager(conn, store_root.resolve(), preview_root.resolve(), preview_size)
            stats = manager.generate_for_batch(args.batch, args.limit)
            print(
                "Preview generation: "
                f"generated={stats['generated']} existing={stats['existing']} "
                f"failed={stats['failed']} skipped={stats['skipped']}"
            )
            return 0
        if args.command == "serve":
            conn.close()
            handler = make_handler(
                db_path.resolve(),
                store_root.resolve(),
                preview_root.resolve(),
                preview_size,
                ingest_mode,
            )
            server = ThreadingHTTPServer((args.host, args.port), handler)
            print(f"Serving on http://{args.host}:{args.port}")
            server.serve_forever()
            return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return 1


if __name__ == "__main__":
    sys.exit(main())
