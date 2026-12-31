"""ZIP parts for screenshot output (standard library only).

When "Save only as ZIP parts" is on, a finished screenshot folder is saved only
as ZIP parts. Each part holds at most N files or at most N MB/GB, filled in
ascending name order (the order File Explorer shows, so 2 comes before 10).
Extracting every part into one folder recreates the original folder.

Safety: each part is written under a short temporary name, read back with every
file's CRC-32 checked, and only then given its final name. If anything fails or
Stop is pressed, every part from that run is removed and the folder is left as
it was. The packaged files are deleted only after every part has been checked.
"""

from __future__ import annotations

import functools
import hashlib
import math
import os
import re
import stat
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

SPLIT_UNITS = ("MB", "GB", "files")
DEFAULT_SPLIT = {"enabled": False, "limit": 500, "unit": "MB"}
# Decimal units: "500 MB" is 500,000,000 bytes, which also fits a limit that
# really means 500 MiB.
UNIT_BYTES = {"MB": 10**6, "GB": 10**9}
PART_WORKERS = 4          # parts written at the same time
READ_BUFFER = 4 << 20     # how much of a file is read at once
WRITE_BUFFER = 1 << 20
# Stored ZIP bookkeeping (exact apart from room for ZIP64 fields). Per file: a
# 30-byte local header + 46-byte central header + the name twice, plus ZIP64
# room (20 + 28). Per ZIP: a 22-byte end record plus ZIP64 end records (56 + 20).
FILE_OVERHEAD = 30 + 46 + 20 + 28
ZIP_OVERHEAD = 22 + 56 + 20
STORED_FOLDERS = {"screenshots", "source"}  # already-compressed images and videos
WIN_MAX_PATH = 259
_DIGITS = re.compile(r"(\d+)")


class _Stopped(Exception):
    """A part stopped early because Stop was pressed or another part failed."""


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def _parse_limit(value, unit: str):
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    if unit == "files":
        return int(number) if number.is_integer() else None
    if number * UNIT_BYTES[unit] < 1:
        return None
    return int(number) if number.is_integer() else number


def normalize_split(raw=None, *, strict: bool = False) -> dict:
    """Return {"enabled", "limit", "unit"}.

    strict=True is for the screen: an enabled setting with an unusable limit
    raises ValueError. Otherwise (settings.json, older queue items) unusable
    values fall back to the defaults, which keep splitting off.
    """
    if not isinstance(raw, dict):
        return dict(DEFAULT_SPLIT)
    enabled = raw.get("enabled") is True
    unit = raw.get("unit") if raw.get("unit") in SPLIT_UNITS else None
    limit = _parse_limit(raw.get("limit"), unit) if unit else None
    if limit is None:
        if strict and enabled:
            if unit == "files":
                raise ValueError("ZIP parts: enter a whole number of files greater than 0.")
            raise ValueError("ZIP parts: enter a size greater than 0.")
        return dict(DEFAULT_SPLIT)
    return {"enabled": enabled, "limit": limit, "unit": unit}


def split_limit(split: dict) -> tuple[str, int]:
    """("count", files) or ("size", bytes)."""
    if split["unit"] == "files":
        return "count", int(split["limit"])
    return "size", int(split["limit"] * UNIT_BYTES[split["unit"]])


def split_label(split: dict) -> str:
    if split["unit"] == "files":
        count = int(split["limit"])
        return "1 file" if count == 1 else f"{count:,} files"
    return f"{format(float(split['limit']), ',.10g')} {split['unit']}"


def limit_text(limit) -> str:
    """The limit as it should appear in the entry box."""
    return format(float(limit), ".10g")


# --------------------------------------------------------------------------
# Choosing names
# --------------------------------------------------------------------------

def unused_output_name(parent: Path, name: str) -> Path:
    """parent/name, or name (2), name (3)... so that neither a folder nor any
    "<name> - screenshots..." ZIP already uses it. ZIP-only runs remove their
    folder, so checking the folder alone could reuse a name whose ZIPs exist."""
    parent = Path(parent)
    try:
        existing = [p.name.casefold() for p in parent.iterdir()]
    except OSError:
        existing = []

    def taken(candidate: str) -> bool:
        if (parent / candidate).exists():
            return True
        prefix = (candidate + " - screenshots").casefold()
        return any(other.startswith(prefix) for other in existing)

    if not taken(name):
        return parent / name
    number = 2
    while taken(f"{name} ({number})"):
        number += 1
    return parent / f"{name} ({number})"


def _win_len(text: str) -> int:  # Windows measures paths in UTF-16 units
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def part_paths(dest_dir: Path, base: str, count: int) -> list[Path]:
    """'<base> - Part 01.zip' ... in dest_dir. The base is shortened (with a
    short hash to keep it unique) when the names would be too long."""
    dest_dir = Path(dest_dir)
    width = max(2, len(str(count)))
    suffix = f" - Part {'9' * width}.zip"
    room = 250 - _win_len(suffix)  # longest file name most file systems allow
    if os.name == "nt":
        room = min(room, WIN_MAX_PATH - _win_len(str(dest_dir)) - 1 - _win_len(suffix))
    if _win_len(base) > room:
        digest = hashlib.sha1(base.encode("utf-8", "surrogatepass")).hexdigest()[:6]
        base = base[:max(8, room - 7)].rstrip(" .") + "-" + digest
    return [dest_dir / f"{base} - Part {number:0{width}d}.zip" for number in range(1, count + 1)]


# --------------------------------------------------------------------------
# Files and planning
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    path: Path        # file to read
    arcname: str      # its name inside the ZIP
    size: int
    mtime: float
    mode: int
    compress: bool = False

    def budget(self) -> int:
        """The most bytes this file can add to a ZIP."""
        name = len(self.arcname.encode("utf-8", "surrogatepass"))
        data = self.size + self.size // 2048 + 64 if self.compress else self.size
        return data + FILE_OVERHEAD + 2 * name


def _natural_key(entry: Entry):
    chunks = _DIGITS.split(entry.arcname)
    return [int(c) if i % 2 else c.casefold() for i, c in enumerate(chunks)], entry.arcname


def sort_by_name(entries) -> list[Entry]:
    """Ascending name order the way File Explorer shows it (2 before 10)."""
    ordered = sorted(entries, key=_natural_key)
    if sys.platform == "win32":
        try:
            # Explorer's own comparison. The list is already almost in this
            # order, so this pass takes about one comparison per file.
            import ctypes
            compare = ctypes.windll.shlwapi.StrCmpLogicalW
            compare.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            compare.restype = ctypes.c_int

            def explorer(a: Entry, b: Entry) -> int:
                x, y = a.arcname, b.arcname
                return compare(x, y) or (x > y) - (x < y)

            ordered.sort(key=functools.cmp_to_key(explorer))
        except Exception:
            ordered.sort(key=_natural_key)
    return ordered


def collect_folder(folder: Path, *, lead=(), folder_order=(), skip=()) -> list[Entry]:
    """Every file under folder, named relative to it, in packing order: files
    directly in the folder first (names in `lead` first, in that order), then
    each subfolder (those in `folder_order` first), each in ascending name order.
    Screenshots and source videos are stored as they are; other files are
    compressed. Top-level subfolders named in `skip` are left out."""
    folder = Path(folder)
    top: list[Entry] = []
    groups: dict[str, list[Entry]] = {}

    def walk(directory: str, parts: tuple[str, ...]) -> None:
        with os.scandir(directory) as found:
            for item in found:
                if item.is_dir(follow_symlinks=False):
                    if not parts and item.name in skip:
                        continue
                    walk(item.path, parts + (item.name,))
                elif item.is_file():
                    info = item.stat()  # comes with the folder listing on Windows
                    entry = Entry(Path(item.path), "/".join(parts + (item.name,)), info.st_size,
                                  info.st_mtime, info.st_mode,
                                  compress=not parts or parts[0] not in STORED_FOLDERS)
                    if parts:
                        groups.setdefault(parts[0], []).append(entry)
                    else:
                        top.append(entry)

    walk(str(folder), ())
    rank = {name: index for index, name in enumerate(lead)}
    ordered = sorted(sort_by_name(top), key=lambda e: rank.get(e.arcname, len(rank)))
    order = list(folder_order)
    for name in sorted(groups, key=lambda n: (order.index(n) if n in order else len(order), n.casefold())):
        ordered.extend(sort_by_name(groups[name]))
    return ordered


def plan_parts(entries: list[Entry], split: dict) -> list[list[Entry]]:
    """Fill each part, in order, until the next file would go over the limit."""
    mode, limit = split_limit(split)
    if mode == "count":
        return [entries[i:i + limit] for i in range(0, len(entries), limit)]
    parts, current, total = [], [], ZIP_OVERHEAD
    for entry in entries:
        cost = entry.budget()
        if current and total + cost > limit:
            parts.append(current)
            current, total = [], ZIP_OVERHEAD
        current.append(entry)
        total += cost
    if current:
        parts.append(current)
    return parts


def oversized(entries: list[Entry], split: dict) -> list[Entry]:
    """Files too big for the size limit on their own (each gets its own part)."""
    mode, limit = split_limit(split)
    if mode == "count":
        return []
    return [entry for entry in entries if ZIP_OVERHEAD + entry.budget() > limit]


# --------------------------------------------------------------------------
# Writing and checking
# --------------------------------------------------------------------------

def _zip_time(mtime: float) -> tuple:
    try:
        stamp = time.localtime(mtime)[:6]
    except (OverflowError, OSError, ValueError):
        stamp = (1980, 1, 1, 0, 0, 0)
    return min(max(stamp, (1980, 1, 1, 0, 0, 0)), (2107, 12, 31, 23, 59, 59))  # what ZIPs allow


def _set_level(info: zipfile.ZipInfo, level: int) -> None:
    if hasattr(info, "compress_level"):
        info.compress_level = level
    else:  # Python 3.10-3.12 name
        info._compresslevel = level


def _write_part(part, tmp: Path, buf, view, written, slot, stopped) -> None:
    with open(tmp, "xb", buffering=WRITE_BUFFER) as out, zipfile.ZipFile(out, "w") as archive:
        for entry in part:
            info = zipfile.ZipInfo(entry.arcname, _zip_time(entry.mtime))
            info.external_attr = (entry.mode & 0xFFFF) << 16
            info.file_size = entry.size
            if entry.compress:
                info.compress_type = zipfile.ZIP_DEFLATED
                _set_level(info, 3)
            with open(entry.path, "rb", buffering=0) as source, archive.open(info, "w") as target:
                while True:
                    if stopped():
                        raise _Stopped
                    count = source.readinto(buf)
                    if not count:
                        break
                    target.write(view[:count])
                    written[slot] += count


def _check_part(part, tmp: Path, checked, slot, stopped) -> None:
    """Read the part back: same files, same sizes, and every CRC-32 correct."""
    with zipfile.ZipFile(tmp) as archive:
        infos = archive.infolist()
        if [info.filename for info in infos] != [entry.arcname for entry in part]:
            raise zipfile.BadZipFile("a ZIP part did not contain the expected files")
        for info, entry in zip(infos, part):
            if info.file_size != entry.size:
                raise zipfile.BadZipFile(f"{entry.arcname} changed size while it was being zipped")
            with archive.open(info) as data:  # reading to the end checks the CRC-32
                while True:
                    if stopped():
                        raise _Stopped
                    chunk = data.read(READ_BUFFER)
                    if not chunk:
                        break
                    checked[slot] += len(chunk)


def _rename_new(source: Path, target: Path) -> None:
    # Antivirus can hold a brand-new file for a moment; wait instead of failing.
    for attempt in range(40):
        if os.path.lexists(target):
            raise FileExistsError(f"A ZIP part with this name already exists: {target}")
        try:
            os.rename(source, target)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 39:
                raise
            time.sleep(0.25)


def write_parts(parts, paths, *, stop_event=None, report=None, workers: int = PART_WORKERS) -> None:
    """Write, check and name every part, several at a time.

    On failure or Stop, every part from this run is removed and the error (or
    InterruptedError) is raised. report(state) is called about twice a second
    with: written, checked, total (bytes), parts_done, parts, elapsed (seconds).
    """
    parts, paths = list(parts), [Path(p) for p in paths]
    if len(parts) != len(paths):
        raise ValueError("Each ZIP part needs exactly one file name.")
    for path in paths:
        if os.path.lexists(path):
            raise FileExistsError(f"A ZIP part with this name already exists: {path}")
    workers = max(1, min(int(workers), len(parts)))
    total = sum(entry.size for part in parts for entry in part)
    written, checked, done = [0] * workers, [0] * workers, [0]
    created: list[Path] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    abort = threading.Event()
    pending = iter(range(len(parts)))
    start = time.monotonic()

    def stopped() -> bool:
        return abort.is_set() or (stop_event is not None and stop_event.is_set())

    def state() -> dict:
        return {"written": sum(written), "checked": sum(checked), "total": total,
                "parts_done": done[0], "parts": len(parts), "elapsed": time.monotonic() - start}

    def worker(slot: int) -> None:
        buf = bytearray(READ_BUFFER)
        view = memoryview(buf)
        while not stopped():
            with lock:
                index = next(pending, None)
            if index is None:
                return
            final = paths[index]
            tmp = final.with_name(f"~vsc-{uuid.uuid4().hex[:10]}.zip.partial")  # short on purpose
            with lock:
                created.append(tmp)
            try:
                _write_part(parts[index], tmp, buf, view, written, slot, stopped)
                _check_part(parts[index], tmp, checked, slot, stopped)
                _rename_new(tmp, final)
                with lock:
                    created.append(final)  # only once it is ours
                    done[0] += 1
            except _Stopped:
                return
            except BaseException as exc:  # noqa: BLE001 - reported after cleanup
                errors.append(exc)
                abort.set()
                return

    threads = [threading.Thread(target=worker, args=(slot,), daemon=True) for slot in range(workers)]
    for thread in threads:
        thread.start()
    try:
        while True:
            for thread in threads:
                thread.join(0.5 / len(threads))
            if not any(thread.is_alive() for thread in threads):
                break
            if report:
                report(state())
    except BaseException:
        abort.set()
        for thread in threads:
            thread.join()
        _remove_quietly(created)
        raise
    complete = not errors and done[0] == len(parts)
    if report and complete:
        report(state())
    if not complete:
        _remove_quietly(created)
        if errors:
            raise RuntimeError(f"Could not save the ZIP parts: {errors[0]}") from errors[0]
        raise InterruptedError("Screenshot generation stopped by user.")


def _remove_quietly(paths) -> None:
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Removing what was packaged
# --------------------------------------------------------------------------

def remove_packaged(folder: Path, entries, report=None) -> list[str]:
    """Delete the packaged files inside folder, then every folder left empty
    (folder included). Files outside folder, and anything that was not
    packaged, are never touched. Returns what could not be removed.
    report(done, total) is called about twice a second."""
    folder = Path(folder)
    problems: list[str] = []
    directories = {folder}
    entries = list(entries)
    last = time.monotonic()
    for number, entry in enumerate(entries, 1):
        if report and time.monotonic() - last >= 0.5:
            report(number, len(entries))
            last = time.monotonic()
        try:
            entry.path.relative_to(folder)
        except ValueError:
            continue  # e.g. a source video that stays where it is
        parent = entry.path.parent
        while parent != folder and parent not in directories:
            directories.add(parent)
            parent = parent.parent
        try:
            os.remove(entry.path)
        except FileNotFoundError:
            pass
        except OSError as first_error:
            try:  # read-only files: clear the flag and try once more
                os.chmod(entry.path, stat.S_IWRITE | stat.S_IREAD)
                os.remove(entry.path)
            except OSError:
                problems.append(f"{entry.arcname}: {first_error}")
    for directory in sorted(directories, key=lambda path: len(path.parts), reverse=True):
        try:
            os.rmdir(directory)  # only succeeds when nothing else is left in it
        except OSError:
            pass
    return problems


# --------------------------------------------------------------------------
# All together
# --------------------------------------------------------------------------

def human_bytes(count: float) -> str:
    """Decimal units, like the limit (500 MB = 500,000,000 bytes)."""
    if count < 1000:
        return f"{count:.0f} bytes"
    for unit in ("KB", "MB", "GB", "TB"):
        count /= 1000
        if count < 1000 or unit == "TB":
            return f"{count:.1f}".rstrip("0").rstrip(".") + " " + unit
    return f"{count:.1f} TB"


def clock(seconds: float) -> str:
    minutes, secs = divmod(int(max(seconds, 0)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def package_folder(folder: Path, base: str, split: dict, *, emit=None, stop_event=None,
                   progress_range=(86.0, 99.0), lead=(), folder_order=(), skip=(),
                   extra=(), log=print) -> tuple[list[Path], list[str]]:
    """Save folder (plus any `extra` entries) as checked ZIP parts next to it,
    then delete the packaged files and the emptied folders.

    Returns (part paths, problems) where problems lists anything that could not
    be deleted afterwards. If saving fails or Stop is pressed, the parts are
    removed, the folder is untouched, and the error is raised.
    """
    folder = Path(folder)
    emit = emit or (lambda *_args: None)
    entries = collect_folder(folder, lead=lead, folder_order=folder_order, skip=skip) + list(extra)
    if not entries:
        raise RuntimeError(f"There are no files to save as ZIP parts in {folder}.")
    parts = plan_parts(entries, split)
    paths = part_paths(folder.parent, base, len(parts))
    log(f"Saving {len(entries):,} files as {len(parts):,} ZIP part(s) of at most {split_label(split)} each…")
    big = oversized(entries, split)
    if big:
        names = ", ".join(entry.arcname for entry in big[:5]) + (" …" if len(big) > 5 else "")
        log(f"Note: {len(big):,} file(s) are bigger than {split_label(split)} on their own, "
            f"so each has a part to itself: {names}")
    low, high = progress_range

    def report(state: dict) -> None:
        if state["total"]:
            fraction = (state["written"] + state["checked"]) / (2 * state["total"])
        else:
            fraction = state["parts_done"] / max(1, state["parts"])
        text = (f"Saving ZIP parts: {state['parts_done']} of {state['parts']} done · "
                f"{human_bytes(state['written'])} of {human_bytes(state['total'])} written")
        if state["elapsed"] >= 1 and state["written"]:
            text += f" · {human_bytes(state['written'] / state['elapsed'])}/s"
        text += f" · {clock(state['elapsed'])}"
        emit("status", text)
        emit("progress", low + (high - low) * min(1.0, fraction))

    emit("status", f"Saving ZIP parts: 0 of {len(parts)} done…")
    try:
        write_parts(parts, paths, stop_event=stop_event, report=report)
    except InterruptedError:
        log(f"ZIP parts were removed; the unzipped folder was kept: {folder}")
        raise
    except Exception as exc:
        log(f"ZIP parts were removed; the unzipped folder was kept: {folder}")
        raise RuntimeError(f"{exc} The unzipped files were kept in {folder}.") from exc
    for path in paths:
        log(f"ZIP part: {path}")
    emit("status", "All ZIP parts checked; removing the unzipped copy…")
    problems = remove_packaged(
        folder, entries,
        report=lambda done, total: emit("status", f"All ZIP parts checked; removing the unzipped copy: {done:,} of {total:,} files…"))
    if problems:
        log("Warning: these could not be deleted after zipping (the ZIP parts are complete):")
        for problem in problems[:10]:
            log(f"  {problem}")
    return paths, problems
