"""Queue projects and shared screenshot projects (standard library only)."""

from __future__ import annotations

import csv
import hashlib
import html
import json
import math
import os
import re
import shutil
import uuid
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from capture_schedules import normalize_schedules, schedules_label
from zip_parts import normalize_split, package_folder


PROJECT_FORMAT = "video-screenshot-compiler-project"
PROJECT_VERSION = 1
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
OPTION_DEFAULTS = {
    "unit": "seconds", "value": 30.0, "offset": 0.0, "end_offset": 0.0,
    "worker_setting": "Auto",
    "keep_source": True, "include_source": False,
}


def safe_name(value: str, fallback: str = "video", max_len: int = 72) -> str:
    """Make portable filenames, including Windows reserved device names."""
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or ""))
    value = re.sub(r"\s+", " ", value).strip(" .")[:max_len].rstrip(" .")
    value = value or fallback
    if value.split(".", 1)[0].upper() in {
        "CON", "PRN", "AUX", "NUL", *(f"COM{x}" for x in range(1, 10)),
        *(f"LPT{x}" for x in range(1, 10)),
    }:
        value = "_" + value
    return value


def _clean_url_token(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {'"', "'", "`"}:
        token = token[1:-1]
    # Prose wrapping and Markdown leave unmatched closing delimiters; balanced
    # parentheses and commas inside signed query strings must remain intact.
    if token.startswith("<") and token.endswith(">"):
        token = token[1:-1]
    while token and token[-1] in ")]}":
        pairs = {")": "(", "]": "[", "}": "{"}
        closing = token[-1]
        if token.count(closing) <= token.count(pairs[closing]):
            break
        token = token[:-1]
    # Sentence dots/commas/semicolons are unambiguous for host/path URLs, but
    # query values can legitimately end with punctuation: preserve those.
    if "?" not in token and "#" not in token:
        token = token.rstrip(".,;")
    return token


def _valid_url(token: str) -> bool:
    if not token or any(ch.isspace() or ord(ch) < 32 for ch in token):
        return False
    try:
        parts = urlsplit(token)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            return False
        if any(ch in parts.netloc for ch in '<>"\\'):
            return False
        _ = parts.port  # Invalid ports should be reported before downloading.
        return True
    except ValueError:
        return False


def parse_urls(text: str) -> tuple[list[str], list[str]]:
    """Extract URLs in paste order; return valid URLs and rejected entries.

    Supports one URL per line, whitespace lists, Markdown links and <links>.
    Duplicates are removed without changing timestamp/query strings. Rejected
    tokens are returned once each, so valid URLs can still be added immediately.
    """
    urls, invalid = [], []
    seen, rejected = set(), set()
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # A Markdown label is presentation, not a rejected download entry.
        line = re.sub(r"!?\[[^\]\n]*\]\((https?://[^\s]+)\)", r"\1", line,
                      flags=re.IGNORECASE)
        line = re.sub(r"<([^<>\s]+)>", r"\1", line)
        tokens = re.split(r"\s+", line)
        for token in tokens:
            if token in {"-", "*", "+"} or re.fullmatch(r"\d+[.)]", token):
                continue
            cleaned = _clean_url_token(token)
            if _valid_url(cleaned):
                if cleaned not in seen:
                    seen.add(cleaned)
                    urls.append(cleaned)
            elif token not in rejected:
                rejected.add(token)
                invalid.append(token)
    return urls, invalid


# Titles yt-dlp gives playlist entries that can't be watched.
UNAVAILABLE_PLAYLIST_TITLES = {"[Private video]", "[Deleted video]", "[Unavailable video]"}


def is_playlist_url(url) -> bool:
    """True for a YouTube playlist link (.../playlist?list=...). A link to one
    video inside a playlist (watch?v=...&list=...) stays a single video."""
    try:
        parts = urlsplit(str(url).strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if host != "youtube.com" and not host.endswith(".youtube.com"):
        return False
    query = parse_qs(parts.query)
    if not query.get("list"):
        return False
    path = parts.path.rstrip("/").lower()
    return path == "/playlist" or (path == "/watch" and not query.get("v"))


def playlist_entry_url(entry):
    """The video link for one yt-dlp --flat-playlist entry, or None."""
    if not isinstance(entry, dict):
        return None
    video_id = str(entry.get("id") or "").strip()
    key = str(entry.get("ie_key") or entry.get("extractor_key") or "").lower()
    if key == "youtube" and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    url = str(entry.get("url") or entry.get("webpage_url") or "").strip()
    return url if url.startswith(("http://", "https://")) else None


def validate_options(unit, value, worker_setting="Auto", schedules=None, offset=0, end_offset=0) -> dict:
    """Validate capture settings, upgrading legacy spacing to one schedule.

    The top-level spacing fields mirror the first row for older project readers.
    New capture code should use ``schedules``, which also preserves reference rows
    describing screenshots already captured in an earlier pass.
    """
    rows = normalize_schedules(schedules=schedules, unit=unit, value=value, offset=offset,
                               end_offset=end_offset)
    if not any(row["capture"] for row in rows):
        raise ValueError("Select at least one schedule to capture new screenshots.")
    worker_text = str(worker_setting).strip()
    if worker_text.lower() == "auto":
        workers = "Auto"
    else:
        try:
            workers_number = int(worker_text)
        except (TypeError, ValueError):
            raise ValueError("Parallel workers must be Auto or a whole number from 1 to 8.") from None
        if not 1 <= workers_number <= 8:
            raise ValueError("Parallel workers must be Auto or a whole number from 1 to 8.")
        workers = str(workers_number)
    first = rows[0]
    return {"unit": first["unit"], "value": first["value"], "offset": first["offset"],
            "end_offset": first["end_offset"], "schedules": rows, "worker_setting": workers}


def new_queue_item(source, title="", options=None, **overrides) -> dict:
    settings = dict(OPTION_DEFAULTS)
    settings.update(options or {})
    settings.update(overrides)
    validated = validate_options(settings["unit"], settings["value"], settings["worker_setting"],
                                 schedules=settings.get("schedules"), offset=settings.get("offset", 0),
                                 end_offset=settings.get("end_offset", 0))
    return {
        "id": uuid.uuid4().hex, "source": str(source).strip(), "title": str(title or ""),
        "status": "Queued", **validated,
        "keep_source": bool(settings.get("keep_source", True)),
        "include_source": bool(settings.get("include_source", False)),
        "session": None, "result": None, "error": "",
    }


def _json_value(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(val) for key, val in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(val) for val in value]
    return value


def _write_json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        partial.write_text(json.dumps(_json_value(value), ensure_ascii=False,
                                      indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def save_queue_project(path, items, defaults=None) -> None:
    _write_json_atomic(Path(path), {
        "format": PROJECT_FORMAT, "version": PROJECT_VERSION,
        "defaults": defaults or {}, "items": list(items),
    })


def _usable_session(session, project_path: Path):
    """A saved session must be safe for both queue display and capture use."""
    if not isinstance(session, dict):
        return None
    required = ("source", "root", "title", "id", "url")
    if any(not isinstance(session.get(key), str) or not session[key].strip() for key in required):
        return None
    details = session.get("details")
    if not isinstance(details, dict) or not {"duration", "fps"}.issubset(details):
        return None
    details = dict(details)
    for key in ("duration", "fps", "width", "height", "size", "frame_count"):
        value = details.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            numeric = float(value)
        except (ValueError, OverflowError):
            return None
        if not math.isfinite(numeric) or numeric < 0:
            return None
        if key in {"width", "height", "size", "frame_count"} and float(value).is_integer() is False:
            return None
        details[key] = int(value) if key in {"width", "height", "size", "frame_count"} else float(value)
    for key in ("downloaded_now", "local_source"):
        if key in session and not isinstance(session[key], bool):
            return None
    cleaned = dict(session, details=details)
    for key in ("source", "root"):
        original = Path(cleaned[key]).expanduser()
        if not original.is_absolute():
            original = project_path.parent / original
        cleaned[key] = str(original)
    if not Path(cleaned["source"]).is_file():
        return None
    return cleaned


def _load_result(result, project_path: Path):
    if not isinstance(result, dict) or not isinstance(result.get("capture_dir"), str):
        return None
    directory = Path(result["capture_dir"]).expanduser()
    if not directory.is_absolute():
        directory = project_path.parent / directory
    if not directory.is_dir():
        return None
    cleaned = dict(result, capture_dir=str(directory))
    archive = cleaned.get("zip_path")
    if archive is not None:
        if not isinstance(archive, str):
            cleaned["zip_path"] = None
        else:
            archive = Path(archive).expanduser()
            if not archive.is_absolute():
                archive = project_path.parent / archive
            cleaned["zip_path"] = str(archive) if archive.is_file() else None
    return cleaned


def load_queue_project(path) -> dict:
    """Restore settings and usable media; interrupted tasks never auto-resume."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError(f"Could not read queue project: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != PROJECT_FORMAT:
        raise ValueError("This file is not a Video Screenshot Compiler queue project.")
    if data.get("version") != PROJECT_VERSION:
        raise ValueError("This queue project uses an unsupported format version.")
    if not isinstance(data.get("items"), list) or not isinstance(data.get("defaults", {}), dict):
        raise ValueError("The queue project does not contain a valid item list and settings.")
    defaults = dict(data.get("defaults", {}))
    if defaults.get("output_mode") == "shared":
        defaults["output_mode"] = "project"
    for key in ("output", "output_mode", "project_name", "reuse_policy"):
        if key in defaults and not isinstance(defaults[key], str):
            raise ValueError(f"The saved {key.replace('_', ' ')} setting must be text.")
    if any(key in defaults for key in ("unit", "value", "worker_setting", "offset", "end_offset", "schedules")):
        defaults.update(validate_options(defaults.get("unit", "seconds"), defaults.get("value", 30),
                                         defaults.get("worker_setting", "Auto"),
                                         schedules=defaults.get("schedules"), offset=defaults.get("offset", 0),
                                         end_offset=defaults.get("end_offset", 0)))
    for key in ("keep_source", "include_source"):
        if key in defaults and not isinstance(defaults[key], bool):
            raise ValueError(f"The saved {key.replace('_', ' ')} setting must be true or false.")
    items, seen_ids = [], set()
    for saved in data["items"]:
        if not isinstance(saved, dict) or not isinstance(saved.get("source"), str) or not saved["source"].strip():
            raise ValueError("A queue item is missing its video URL or file path.")
        item = dict(saved)
        item.update(validate_options(item.get("unit", "seconds"), item.get("value", 30),
                                     item.get("worker_setting", "Auto"),
                                     schedules=item.get("schedules"), offset=item.get("offset", 0),
                                     end_offset=item.get("end_offset", 0)))
        item.setdefault("keep_source", True)
        item.setdefault("include_source", False)
        item.setdefault("title", "")
        item.setdefault("error", "")
        item.setdefault("result", None)
        item.setdefault("session", None)
        for key in ("keep_source", "include_source"):
            if not isinstance(item[key], bool):
                raise ValueError(f"A queue item's {key.replace('_', ' ')} option must be true or false.")
        for key in ("title", "error", "status"):
            if key in item and not isinstance(item[key], str):
                raise ValueError(f"A queue item's {key} must be text.")
        if (not isinstance(item.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", item["id"])
                or safe_name(item["id"], max_len=80) != item["id"] or item["id"] in seen_ids):
            item["id"] = uuid.uuid4().hex
        seen_ids.add(item["id"])
        saved_session = item.get("session")
        session = _usable_session(saved_session, path)
        item["session"] = session
        prepared = Path(session["source"]) if session else None
        item["result"] = _load_result(item.get("result"), path)
        source_is_url = _valid_url(item["source"])
        local = Path(item["source"]) if not source_is_url else None
        if local is not None and not local.is_absolute():
            local = path.parent / local
            item["source"] = str(local)
        missing_media = (saved_session is not None and session is None) or (
            prepared is None and local is not None and not local.is_file())
        if missing_media:
            completed_output = item["result"] is not None and item.get("status", "").lower() in {"done", "completed"}
            item.update(status="Done" if completed_output else "Queued", session=None,
                        result=item["result"] if completed_output else None, error="")
        elif item.get("status", "Queued").lower() in {
            "preparing", "downloading", "capturing", "running", "packaging", "in progress",
        }:
            item["status"] = "Ready" if prepared is not None else "Queued"
            item["error"] = ""
            item["result"] = None
        else:
            item.setdefault("status", "Queued")
        items.append(item)
    return dict(data, items=items, defaults=defaults)


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    index = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def _portable_path(parent: Path, stem: str, suffix: str) -> Path:
    """Reserve room under common Windows path limits without losing identity."""
    max_name = max(24, min(180, 245 - len(str(parent.resolve())) - 1))
    stem = safe_name(stem, max_len=180)
    if len(stem) + len(suffix) > max_name:
        digest = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:8]
        stem = stem[:max(1, max_name - len(suffix) - 9)].rstrip(" .") + "-" + digest
    return parent / (stem + suffix)


def _timestamp(seconds) -> str:
    try:
        total = max(0, int(round(float(seconds))))
    except (ValueError, TypeError, OverflowError):
        total = 0
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _zip_file(archive: zipfile.ZipFile, source: Path, name: str, stored=False) -> None:
    info = zipfile.ZipInfo.from_file(source, name, strict_timestamps=False)
    info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
    if not stored:
        info._compresslevel = 3
    with source.open("rb") as incoming, archive.open(info, "w", force_zip64=True) as outgoing:
        shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)


def assemble_shared_project(items, project_dir, progress=None, stop_event=None, zip_split=None) -> dict:
    """Merge staged captures into a portable project and atomically build its ZIP.

    ``progress(kind, value)`` uses the application's normal event signature.
    The caller owns staging and may remove it only after this function succeeds.
    Existing output files are never replaced; project_dir may contain .staging.
    With ``zip_split`` enabled the project is saved only as checked ZIP parts:
    its assembled files are deleted afterwards and the caller removes staging
    and the emptied project folder.
    """
    items = list(items)
    project_dir = Path(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    output_names = ["screenshots", "source", "source_references", "index.html",
                    "timestamps.csv", "project.json", "sources.txt"]
    if any((project_dir / name).exists() for name in output_names):
        raise FileExistsError("This project folder already contains output. Choose a new project folder.")
    zip_path = _unique_path(project_dir.with_name(project_dir.name + " - screenshots.zip"))
    split = normalize_split(zip_split)
    emit = progress or (lambda *_args: None)

    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")

    check_stop()
    shots_dir = project_dir / "screenshots"
    shots_dir.mkdir()
    refs_dir = project_dir / "source_references"
    refs_dir.mkdir()
    csv_rows, manifest_items, groups = [], [], []
    total = sum(sum(1 for image in (Path(item["result"]["capture_dir"]) / "screenshots").glob("*")
                    if image.is_file() and image.suffix.lower() in IMAGE_SUFFIXES)
                for item in items if isinstance(item.get("result"), dict)
                and item["result"].get("capture_dir"))
    copied = 0
    successful = 0
    item_outputs = {}
    emit("status", f"Combining 0 of {total} screenshots…")
    for number, item in enumerate(items, 1):
        check_stop()
        result = item.get("result")
        saved = _json_value(dict(item))
        saved["project_output"] = None
        manifest_items.append(saved)
        if not isinstance(result, dict) or not result.get("capture_dir"):
            continue
        capture_dir = Path(result["capture_dir"])
        source_shots = capture_dir / "screenshots"
        if not source_shots.is_dir():
            raise FileNotFoundError(f"Captured screenshots are missing for {item.get('title') or item['source']}.")
        session = result.get("session") or item.get("session") or {}
        title = str(session.get("title") or item.get("title") or Path(item["source"]).name or "Video")
        video_id = str(session.get("id") or "video")
        item_id = str(item.get("id") or uuid.uuid4().hex)
        prefix = " - ".join([safe_name(title, max_len=32), safe_name(video_id, max_len=12),
                               f"{number:03d}-{safe_name(item_id, max_len=8)}"])
        source_ref = session.get("url") or item["source"]
        reference_path = _unique_path(_portable_path(refs_dir, prefix, ".txt"))
        reference_path.write_text(str(source_ref) + "\n", encoding="utf-8")
        metadata = {}
        settings_path = capture_dir / "capture_settings.json"
        if settings_path.is_file():
            metadata = json.loads(settings_path.read_text(encoding="utf-8-sig"))
        mapping = {}
        timestamps_path = capture_dir / "timestamps.csv"
        if timestamps_path.is_file():
            with timestamps_path.open(newline="", encoding="utf-8-sig") as stream:
                mapping = {row.get("frame", ""): row for row in csv.DictReader(stream)}
        frames = sorted(p for p in source_shots.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES)
        capture_rows = [row for row in normalize_schedules(
            schedules=item.get("schedules"), unit=item.get("unit", "seconds"),
            value=item.get("value", 30), offset=item.get("offset", 0),
            end_offset=item.get("end_offset", 0)) if row["capture"]]
        fallback_times = result.get("timestamps") or []
        actual_times = result.get("actual_timestamps") or []
        fallback_frames = result.get("source_frames") or []
        group_rows = []
        for index, source_image in enumerate(frames):
            check_stop()
            output_stem = prefix + " - " + safe_name(source_image.stem, max_len=48)
            destination = _unique_path(_portable_path(shots_dir, output_stem, source_image.suffix.lower()))
            shutil.copy2(source_image, destination)
            old_row = mapping.get(source_image.name, {})
            timestamp_seconds = old_row.get("timestamp_seconds", fallback_times[index] if index < len(fallback_times) else "")
            source_frame = old_row.get("source_frame", "")
            if source_frame == "":
                if index < len(fallback_frames):
                    source_frame = fallback_frames[index]
                elif len(capture_rows) == 1 and capture_rows[0]["unit"] == "frames":
                    source_frame = capture_rows[0]["offset"] + index * capture_rows[0]["value"]
            row = {
                "item_id": item_id, "video_title": title, "source": str(source_ref), "video_id": video_id,
                "frame": destination.name, "source_frame": source_frame,
                "timestamp_seconds": timestamp_seconds,
                "actual_timestamp_seconds": old_row.get(
                    "actual_timestamp_seconds", actual_times[index] if index < len(actual_times) else ""),
                "timestamp": old_row.get("timestamp") or _timestamp(timestamp_seconds),
                "original_frame": source_image.name,
            }
            csv_rows.append(row)
            group_rows.append(row)
            copied += 1
            if copied == total or copied % max(5, math.ceil(total / 100)) == 0:
                emit("status", f"Combining {copied} of {total} screenshots…")
                emit("progress", 84 + (5 * copied / max(1, total)))
        included_sources = []
        if item.get("include_source"):
            staged = capture_dir / "source"
            candidates = sorted(p for p in staged.iterdir() if p.is_file()) if staged.is_dir() else []
            if not candidates and session.get("source") and Path(session["source"]).is_file():
                candidates = [Path(session["source"])]
            if not candidates:
                raise FileNotFoundError(f"Source video requested for {title} is missing from staging.")
            final_sources = project_dir / "source"
            final_sources.mkdir(exist_ok=True)
            for source in candidates:
                check_stop()
                target = _unique_path(_portable_path(final_sources, prefix + " - " + safe_name(source.stem, max_len=48), source.suffix))
                shutil.copy2(source, target)
                included_sources.append(target.relative_to(project_dir).as_posix())
        saved["project_output"] = {
            "images": len(group_rows), "source_reference": reference_path.relative_to(project_dir).as_posix(),
            "included_sources": included_sources, "capture_settings": metadata,
            "frames": [f"screenshots/{row['frame']}" for row in group_rows],
        }
        saved["status"] = "Done"
        saved["error"] = ""
        saved["result"] = dict(saved["result"], capture_dir=str(project_dir),
                               zip_path=None if split["enabled"] else str(zip_path))
        saved["result"].pop("frames", None)
        saved["result"].pop("timestamps", None)
        saved["result"].pop("actual_timestamps", None)
        saved["result"].pop("source_frames", None)
        successful += 1
        groups.append((title, item, group_rows))
        item_outputs[item_id] = str(project_dir)
    fields = ["item_id", "video_title", "source", "video_id", "frame", "source_frame",
              "timestamp_seconds", "actual_timestamp_seconds", "timestamp", "original_frame"]
    check_stop()
    with (project_dir / "timestamps.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(csv_rows)
    check_stop()
    with (project_dir / "sources.txt").open("w", encoding="utf-8") as stream:
        for item in items:
            stream.write(f"{item.get('title') or 'Video'}\n{item['source']}\n\n")
    failed = sum(1 for item in manifest_items if item["project_output"] is None
                 and (item.get("error") or item.get("status", "").lower() in {"failed", "error", "packaging failed"}))
    unattempted = len(items) - successful - failed
    check_stop()
    _write_json_atomic(project_dir / "project.json", {
        "format": PROJECT_FORMAT, "version": PROJECT_VERSION,
        "defaults": {"output_mode": "project", "project_name": project_dir.name,
                     "output": str(project_dir.parent)},
        "images": copied, "successful_items": successful, "failed_items": failed,
        "unattempted_items": unattempted,
        "items": manifest_items,
    })
    check_stop()
    with (project_dir / "index.html").open("w", encoding="utf-8") as stream:
        stream.write('''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Screenshot project</title><style>body{font-family:Segoe UI,Arial,sans-serif;background:#11151b;color:#eee;margin:0;padding:24px}h1{font-size:24px}h2{font-size:20px;margin-top:30px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}.card{color:#ddd;text-decoration:none;background:#1a2029;border:1px solid #343e4d;border-radius:9px;overflow:hidden}.card img{display:block;width:100%;height:auto}.card span{display:block;padding:8px 10px;font-variant-numeric:tabular-nums}.failure{background:#342026;padding:12px;border-radius:8px}a{color:#acd2ff}</style></head><body>''')
        stream.write(f"<h1>{html.escape(project_dir.name)}</h1><p>{copied} screenshots from {successful} videos</p><p><a href=\"timestamps.csv\">Timestamps</a> · <a href=\"project.json\">Project details</a> · <a href=\"sources.txt\">Sources</a></p>")
        for title, item, rows in groups:
            spacing = schedules_label(normalize_schedules(
                schedules=item.get("schedules"), unit=item.get("unit", "seconds"),
                value=item.get("value", 30), offset=item.get("offset", 0),
                end_offset=item.get("end_offset", 0)))
            stream.write(f"<h2>{html.escape(title)}</h2><p>{len(rows)} screenshots · {html.escape(spacing)}</p><div class=\"grid\">")
            for row in rows:
                relative = "screenshots/" + quote(row["frame"])
                label = row["timestamp"]
                if row["source_frame"] != "":
                    label += f" · source frame {row['source_frame']}"
                stream.write(f'<a class="card" href="{html.escape(relative, quote=True)}"><img loading="lazy" alt="{html.escape(title, quote=True)} screenshot" src="{html.escape(relative, quote=True)}"><span>{html.escape(label)}</span></a>')
            stream.write("</div>")
        for item in manifest_items:
            if item["project_output"] is None:
                stream.write(f'<p class="failure">{html.escape(item.get("title") or item["source"])} — {html.escape(item.get("error") or item.get("status") or "No screenshots")}</p>')
        stream.write("</body></html>")
    if split["enabled"]:
        parts, _problems = package_folder(
            project_dir, project_dir.name + " - screenshots", split, emit=emit, stop_event=stop_event,
            progress_range=(89.0, 99.0), lead=["index.html", "timestamps.csv", "project.json", "sources.txt"],
            folder_order=["source_references", "screenshots"], skip={".staging"},
        )
        emit("progress", 100)
        emit("status", f"Done — {copied} screenshots in one project, saved as {len(parts)} ZIP part(s)")
        return {"capture_dir": str(project_dir), "zip_path": str(parts[0]),
                "zip_parts": [str(path) for path in parts], "images": copied,
                "session": None, "successful_items": successful, "failed_items": failed,
                "unattempted_items": unattempted,
                "item_outputs": item_outputs}
    partial = zip_path.with_name(zip_path.name + "." + uuid.uuid4().hex + ".partial")
    package_files = [project_dir / name for name in ["index.html", "timestamps.csv", "project.json", "sources.txt"]]
    for name in ["screenshots", "source", "source_references"]:
        directory = project_dir / name
        if directory.is_dir():
            package_files.extend(sorted(p for p in directory.iterdir() if p.is_file()))
    emit("status", f"Packaging 0 of {copied} screenshots…")
    packaged = 0
    try:
        with zipfile.ZipFile(partial, "w", allowZip64=True) as archive:
            for source in package_files:
                check_stop()
                relative = source.relative_to(project_dir).as_posix()
                stored = source.parent.name in {"screenshots", "source"}
                _zip_file(archive, source, relative, stored=stored)
                if source.parent == shots_dir:
                    packaged += 1
                    if packaged == copied or packaged % max(5, math.ceil(copied / 100)) == 0:
                        emit("status", f"Packaging {packaged} of {copied} screenshots…")
                        emit("progress", 89 + (10 * packaged / max(1, copied)))
        check_stop()
        os.replace(partial, zip_path)
    finally:
        partial.unlink(missing_ok=True)
    emit("progress", 100)
    emit("status", f"Done — {copied} screenshots in one project")
    return {"capture_dir": str(project_dir), "zip_path": str(zip_path), "zip_parts": [], "images": copied,
            "session": None, "successful_items": successful, "failed_items": failed,
            "unattempted_items": unattempted,
            "item_outputs": item_outputs}
