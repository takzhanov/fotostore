#!/usr/bin/env python3
"""Build a chronological photo archive from a Google Photos Takeout export.

The script never mutates the source export. In dry-run mode (default) it only
scans the tree and writes reports. With --copy it copies media into a target
library organized by date.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import datetime as dt
import hashlib
import json
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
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

KNOWN_SIDECAR_SUFFIXES = (
    ".supplemental-metadata.json",
    ".supplemental-metada.json",
    ".supplemental-metadat.json",
    ".supplemental-met.json",
    ".supplemental-.json",
)

FILENAME_DATE_PATTERNS = (
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[_-]?(\d{2})(\d{2})(\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
)


@dataclass
class TimestampInfo:
    value: dt.datetime
    source: str


@dataclass
class PlannedMedia:
    source_rel: str
    sidecar_rel: str | None
    timestamp: TimestampInfo | None
    target_rel: str | None
    status: str
    note: str


@dataclass
class ScanResult:
    media_paths: dict[str, Path]
    direct_sidecars: dict[str, Path]
    sidecars_by_name: dict[str, list[Path]]
    unresolved_json: list[str]
    mac_junk: list[str]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Organize Google Takeout media into a chronological archive."
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=Path("."),
        help="Source Takeout root. Default: current directory.",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=Path("library"),
        help="Target library root. Default: ./library",
    )
    parser.add_argument(
        "--reports-dir",
        type=Path,
        default=None,
        help="Report directory. Default: <output-root>/reports",
    )
    parser.add_argument(
        "--copy",
        action="store_true",
        help="Copy files into the target archive. Dry-run is the default.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Process at most N media files. Useful for validation runs.",
    )
    return parser.parse_args()


def iter_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*"):
        if path.is_file():
            yield path


def is_mac_junk(path: Path) -> bool:
    return path.name.startswith("._")


def is_media(path: Path) -> bool:
    return path.suffix.lower() in MEDIA_EXTENSIONS


def implied_media_rel_for_json(path: Path, root: Path) -> str | None:
    rel = path.relative_to(root)
    rel_str = rel.as_posix()
    for suffix in KNOWN_SIDECAR_SUFFIXES:
        if rel_str.endswith(suffix):
            return rel_str[: -len(suffix)]
    marker = ".supplemental-"
    if marker in rel_str and rel_str.endswith(".json"):
        return rel_str.split(marker, 1)[0]
    if rel_str.endswith(".json"):
        candidate = rel_str[:-5]
        if Path(candidate).suffix.lower() in MEDIA_EXTENSIONS:
            return candidate
    return None


def implied_media_name_for_json(path: Path, root: Path) -> str | None:
    rel = implied_media_rel_for_json(path, root)
    if rel:
        return Path(rel).name
    return None


def load_json(path: Path) -> dict | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None


def load_json_title(path: Path) -> str | None:
    data = load_json(path)
    if not data:
        return None
    title = data.get("title")
    if not isinstance(title, str):
        return None
    title = Path(title).name
    if Path(title).suffix.lower() not in MEDIA_EXTENSIONS:
        return None
    return title


def parse_unix_timestamp(raw: object) -> dt.datetime | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return dt.datetime.fromtimestamp(int(text), tz=dt.timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def parse_date_from_filename(name: str) -> dt.datetime | None:
    for pattern in FILENAME_DATE_PATTERNS:
        match = pattern.search(name)
        if not match:
            continue
        groups = [int(item) for item in match.groups()]
        try:
            if len(groups) == 6:
                return dt.datetime(
                    groups[0],
                    groups[1],
                    groups[2],
                    groups[3],
                    groups[4],
                    groups[5],
                    tzinfo=dt.timezone.utc,
                )
            return dt.datetime(groups[0], groups[1], groups[2], tzinfo=dt.timezone.utc)
        except ValueError:
            continue
    return None


def choose_timestamp(media_name: str, sidecar_data: dict | None) -> TimestampInfo | None:
    if sidecar_data:
        photo_taken = parse_unix_timestamp(
            ((sidecar_data.get("photoTakenTime") or {}).get("timestamp"))
        )
        if photo_taken:
            return TimestampInfo(photo_taken, "json.photoTakenTime")

    from_name = parse_date_from_filename(media_name)
    if from_name:
        return TimestampInfo(from_name, "filename")

    if sidecar_data:
        created = parse_unix_timestamp(
            ((sidecar_data.get("creationTime") or {}).get("timestamp"))
        )
        if created:
            return TimestampInfo(created, "json.creationTime")

    return None


def parse_year_from_parent(media_path: Path) -> TimestampInfo | None:
    for part in reversed(media_path.parts[:-1]):
        match = re.search(r"(19|20)\d{2}", part)
        if match:
            year = int(match.group(0))
            return TimestampInfo(
                dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc),
                "folder.year",
            )
    return None


def edited_original_candidates(media_name: str) -> list[str]:
    name_path = Path(media_name)
    stem = name_path.stem
    suffix = name_path.suffix
    marker = "-отредактировано"
    if marker not in stem:
        return []

    prefix = stem.split(marker, 1)[0]
    candidates = [f"{prefix}{suffix}"]

    trimmed = re.sub(r"-\d+$", "", prefix)
    if trimmed != prefix:
        candidates.append(f"{trimmed}{suffix}")

    deduped: list[str] = []
    for item in candidates:
        if item != media_name and item not in deduped:
            deduped.append(item)
    return deduped


def choose_sidecar_for_media(
    media_rel: str,
    media_path: Path,
    direct_sidecars: dict[str, Path],
    sidecars_by_name: dict[str, list[Path]],
) -> tuple[Path | None, str]:
    direct = direct_sidecars.get(media_rel)
    if direct:
        return direct, "direct"

    candidates = sidecars_by_name.get(media_path.name, [])
    if not candidates:
        return None, "none"
    if len(candidates) == 1:
        return candidates[0], "name"

    media_dir_name = media_path.parent.name
    same_album = [item for item in candidates if item.parent.name == media_dir_name]
    if len(same_album) == 1:
        return same_album[0], "name+album"

    return None, "ambiguous"


def scan_source(source: Path) -> ScanResult:
    media_paths: dict[str, Path] = {}
    direct_sidecars: dict[str, Path] = {}
    sidecars_by_name: dict[str, list[Path]] = defaultdict(list)
    mac_junk: list[str] = []
    unresolved_json: list[str] = []

    for path in iter_files(source):
        rel = path.relative_to(source).as_posix()
        if is_mac_junk(path):
            mac_junk.append(rel)
            continue
        if is_media(path):
            media_paths[rel] = path
            continue
        if path.suffix.lower() != ".json":
            continue

        implied_rel = implied_media_rel_for_json(path, source)
        if implied_rel:
            direct_sidecars.setdefault(implied_rel, path)
            implied_name = implied_media_name_for_json(path, source)
            if implied_name:
                sidecars_by_name[implied_name].append(path)
            continue

        title_name = load_json_title(path)
        if title_name:
            sidecars_by_name[title_name].append(path)
        else:
            unresolved_json.append(rel)

    return ScanResult(
        media_paths=media_paths,
        direct_sidecars=direct_sidecars,
        sidecars_by_name=sidecars_by_name,
        unresolved_json=unresolved_json,
        mac_junk=mac_junk,
    )


def build_target_rel(timestamp: TimestampInfo, source_name: str) -> str:
    year = timestamp.value.strftime("%Y")
    month = timestamp.value.strftime("%m")
    day = timestamp.value.strftime("%d")
    return f"by-date/{year}/{year}-{month}/{year}-{month}-{day}/{source_name}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_unique_target(target_path: Path, source_path: Path) -> tuple[Path, str]:
    if not target_path.exists():
        return target_path, "new"

    if target_path.is_file() and sha256_file(target_path) == sha256_file(source_path):
        return target_path, "exact-duplicate"

    stem = target_path.stem
    suffix = target_path.suffix
    counter = 2
    while True:
        candidate = target_path.with_name(f"{stem}__dup{counter}{suffix}")
        if not candidate.exists():
            return candidate, "name-conflict"
        if sha256_file(candidate) == sha256_file(source_path):
            return candidate, "exact-duplicate"
        counter += 1


def write_csv(path: Path, header: list[str], rows: Iterable[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def main() -> int:
    args = parse_args()
    source = args.source.resolve()
    output_root = args.output_root.resolve()
    reports_dir = (args.reports_dir or (output_root / "reports")).resolve()
    scan = scan_source(source)
    media_paths = scan.media_paths
    sidecar_paths = scan.direct_sidecars
    sidecars_by_name = scan.sidecars_by_name
    mac_junk = scan.mac_junk
    unknown_json = scan.unresolved_json

    planned: list[PlannedMedia] = []
    unmatched_sidecars: list[str] = []
    used_sidecars: set[str] = set()
    media_by_name: dict[str, list[str]] = defaultdict(list)
    indexed_sidecars = {
        item.relative_to(source).as_posix()
        for item in sidecar_paths.values()
    }
    for items in sidecars_by_name.values():
        for item in items:
            indexed_sidecars.add(item.relative_to(source).as_posix())

    for media_rel, media_path in media_paths.items():
        media_by_name[media_path.name].append(media_rel)

    for media_rel in sorted(media_paths):
        if args.limit is not None and len(planned) >= args.limit:
            break
        media_path = media_paths[media_rel]
        sidecar_path, sidecar_match = choose_sidecar_for_media(
            media_rel, media_path, sidecar_paths, sidecars_by_name
        )
        if sidecar_path:
            used_sidecars.add(sidecar_path.relative_to(source).as_posix())
        sidecar_data = load_json(sidecar_path) if sidecar_path else None
        timestamp = choose_timestamp(media_path.name, sidecar_data)
        note_parts: list[str] = []

        if sidecar_match not in {"direct", "none"}:
            note_parts.append(f"Sidecar match: {sidecar_match}.")

        if timestamp is None:
            for candidate_name in edited_original_candidates(media_path.name):
                candidate_rels = [
                    rel for rel in media_by_name.get(candidate_name, []) if rel != media_rel
                ]
                if len(candidate_rels) != 1:
                    continue
                candidate_rel = candidate_rels[0]
                candidate_path = media_paths[candidate_rel]
                candidate_sidecar, _ = choose_sidecar_for_media(
                    candidate_rel, candidate_path, sidecar_paths, sidecars_by_name
                )
                candidate_data = load_json(candidate_sidecar) if candidate_sidecar else None
                inherited = choose_timestamp(candidate_path.name, candidate_data)
                if inherited is None:
                    inherited = parse_year_from_parent(candidate_path)
                if inherited:
                    timestamp = TimestampInfo(inherited.value, "edited.original")
                    note_parts.append(f"Placed by original file: {candidate_name}.")
                    break

        if timestamp is None:
            folder_year = parse_year_from_parent(media_path)
            if folder_year:
                timestamp = folder_year
                note_parts.append("Date fallback from folder year.")

        target_rel = build_target_rel(timestamp, media_path.name) if timestamp else None

        if timestamp:
            planned.append(
                PlannedMedia(
                    source_rel=media_rel,
                    sidecar_rel=sidecar_path.relative_to(source).as_posix()
                    if sidecar_path
                    else None,
                    timestamp=timestamp,
                    target_rel=target_rel,
                    status="planned",
                    note=" ".join(note_parts),
                )
            )
        else:
            planned.append(
                PlannedMedia(
                    source_rel=media_rel,
                    sidecar_rel=sidecar_path.relative_to(source).as_posix()
                    if sidecar_path
                    else None,
                    timestamp=None,
                    target_rel=None,
                    status="missing-date",
                    note=" ".join(
                        note_parts
                        + [
                            (
                                "Multiple sidecar candidates matched by name."
                                if sidecar_match == "ambiguous"
                                else "No usable timestamp in filename, sidecar, original pair, or folder."
                            )
                        ]
                    ),
                )
            )

    all_indexed_paths = {
        source / rel for rel in indexed_sidecars
    }
    for sidecar_path in sorted(all_indexed_paths, key=lambda item: item.as_posix()):
        sidecar_rel = sidecar_path.relative_to(source).as_posix()
        implied_rel = implied_media_rel_for_json(sidecar_path, source)
        if implied_rel not in media_paths and sidecar_rel not in used_sidecars:
            unmatched_sidecars.append(sidecar_rel)
        elif implied_rel in media_paths and sidecar_rel not in used_sidecars:
            unmatched_sidecars.append(sidecar_path.relative_to(source).as_posix())

    copied_count = 0
    duplicate_count = 0
    conflict_count = 0

    by_date_root = output_root / "by-date"
    sidecars_root = output_root / "sidecars"
    rejects_root = output_root / "rejects"

    if args.copy:
        by_date_root.mkdir(parents=True, exist_ok=True)
        sidecars_root.mkdir(parents=True, exist_ok=True)
        rejects_root.mkdir(parents=True, exist_ok=True)

    manifest_rows: list[list[str]] = []
    missing_date_rows: list[list[str]] = []

    for item in planned:
        final_target = ""
        copy_status = item.status
        note = item.note
        source_path = media_paths[item.source_rel]

        if item.timestamp and item.target_rel:
            target_path = output_root / item.target_rel
            final_target_path, target_status = ensure_unique_target(target_path, source_path)
            final_target = final_target_path.relative_to(output_root).as_posix()

            if args.copy:
                final_target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_status == "new":
                    shutil.copy2(source_path, final_target_path)
                    copied_count += 1
                elif target_status == "name-conflict":
                    shutil.copy2(source_path, final_target_path)
                    copied_count += 1
                    conflict_count += 1
                else:
                    duplicate_count += 1

                if item.sidecar_rel:
                    source_sidecar = source / item.sidecar_rel
                    sidecar_target = sidecars_root / item.sidecar_rel
                    sidecar_target.parent.mkdir(parents=True, exist_ok=True)
                    if not sidecar_target.exists():
                        shutil.copy2(source_sidecar, sidecar_target)

            if target_status == "exact-duplicate":
                copy_status = "duplicate"
                note = "Target already contains identical file."
            elif target_status == "name-conflict":
                copy_status = "renamed"
                note = "Name collision, copied with __dupN suffix."
            else:
                copy_status = "copied" if args.copy else "planned"
        else:
            if args.copy:
                reject_target = rejects_root / item.source_rel
                reject_target.parent.mkdir(parents=True, exist_ok=True)
                if not reject_target.exists():
                    shutil.copy2(source_path, reject_target)
                if item.sidecar_rel:
                    source_sidecar = source / item.sidecar_rel
                    reject_sidecar = rejects_root / item.sidecar_rel
                    reject_sidecar.parent.mkdir(parents=True, exist_ok=True)
                    if not reject_sidecar.exists():
                        shutil.copy2(source_sidecar, reject_sidecar)

            missing_date_rows.append([item.source_rel, item.sidecar_rel or "", item.note])

        manifest_rows.append(
            [
                item.source_rel,
                item.sidecar_rel or "",
                item.timestamp.value.isoformat() if item.timestamp else "",
                item.timestamp.source if item.timestamp else "",
                final_target,
                copy_status,
                note,
            ]
        )

    write_csv(
        reports_dir / "manifest.csv",
        [
            "source_rel",
            "sidecar_rel",
            "timestamp_iso",
            "timestamp_source",
            "target_rel",
            "status",
            "note",
        ],
        manifest_rows,
    )

    write_csv(
        reports_dir / "missing_dates.csv",
        ["source_rel", "sidecar_rel", "note"],
        missing_date_rows,
    )

    write_csv(
        reports_dir / "unmatched_sidecars.csv",
        ["sidecar_rel"],
        [[row] for row in sorted(unmatched_sidecars)],
    )

    write_csv(
        reports_dir / "unknown_json.csv",
        ["json_rel"],
        [[row] for row in sorted(unknown_json)],
    )

    write_csv(
        reports_dir / "mac_junk.csv",
        ["junk_rel"],
        [[row] for row in sorted(mac_junk)],
    )

    total_planned = len(planned)
    missing_dates = sum(1 for item in planned if item.timestamp is None)

    print(f"Source root: {source}")
    print(f"Output root: {output_root}")
    print(f"Reports: {reports_dir}")
    print(f"Media scanned: {len(media_paths)}")
    print(f"Sidecars indexed: {len(indexed_sidecars)}")
    print(f"Media processed: {total_planned}")
    print(f"Missing dates: {missing_dates}")
    print(f"Unmatched sidecars: {len(unmatched_sidecars)}")
    print(f"Unknown JSON: {len(unknown_json)}")
    print(f"macOS junk files: {len(mac_junk)}")
    if args.copy:
        print(f"Copied: {copied_count}")
        print(f"Exact duplicates skipped: {duplicate_count}")
        print(f"Name conflicts renamed: {conflict_count}")
    else:
        print("Dry run: no files copied.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
