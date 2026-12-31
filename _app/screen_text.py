"""Search in Video: read the text shown in videos once, keep a searchable
index per video, search every video at once, and save full-size screenshots of
what was found, plus files that Claude or ChatGPT can read.

Reading runs in separate worker processes ("python screen_text.py --worker").
Each worker decodes ten-minute pieces of a video with FFmpeg, looks at a picture
every 0.25-1 s and reads its text with RapidOCR (PP-OCR models on ONNX Runtime;
text finding runs on the graphics card through DirectML when that is faster).
Pictures that have not changed are not read again, and text that stays in place
is not recognised again. Every finished piece is saved at once, so a stopped or
interrupted run continues where it left off.

The GUI process only needs the standard library to search; reading needs numpy,
opencv-python-headless, onnxruntime(-directml) and rapidocr, and "similar
spellings" uses rapidfuzz.
"""

from __future__ import annotations

import hashlib
import json
import math
import os

# Opt out before the reader or its subprocesses initialize ONNX Runtime.
os.environ["ORT_DISABLE_TELEMETRY"] = "1"
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from array import array
from pathlib import Path

ENGINE_VERSION = 1
FOLDER = "Search in Video"
INDEX_FOLDER = "Index"
RESULTS_FOLDER = "Results"
TEXT_FOLDER = "Text for AI"
CHUNK_SECONDS = 600.0
INTERVAL_CHOICES = (
    ("Every 0.25 s (catches the briefest moments)", 0.25),
    ("Every 0.5 s (recommended)", 0.5),
    ("Every 1 s (fastest)", 1.0),
)
DEFAULT_INTERVAL = 0.5
MAX_LONG_SIDE = 1920        # pictures are read at up to 1920 px on the long side
DET_SIDE = 960              # text is found on a half-size copy, then read at full size
CELL_DIFF = 6.0             # a 64 px square "changed" when its average differs this much
GLOBAL_FRACTION = 0.5       # more than half the squares changed: the whole picture is moving
GLOBAL_GAP = 1.5            # ...then text is looked for at most every 1.5 s until it settles
TEXT_CHANGE = 12.0          # a line read before counts as changed above this local difference
MIN_SCORE = 0.5
MERGE_GAP = 2.5             # the same text seen again within 2.5 s is one moment
TEXT_PART_CHARS = 350_000   # one "Text for AI" file stays readable in one chat
PDF_RESULTS_PER_FILE = 90   # Claude reads pictures in PDFs of up to 100 pages
MAX_RESULTS_PER_SEARCH = 3000
WORKER_READY_TIMEOUT = 300
WORKER_SILENCE_TIMEOUT = 900
OCR_PACKAGE = "rapidocr==3.10.0"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


FIND_DEFAULTS = {"interval": DEFAULT_INTERVAL, "gpu": True, "fuzzy": False, "combine": True, "auto": False}


def normalize_options(raw=None) -> dict:
    options = dict(FIND_DEFAULTS)
    if isinstance(raw, dict):
        try:
            interval = float(raw.get("interval"))
            if any(abs(interval - value) < 1e-9 for _label, value in INTERVAL_CHOICES):
                options["interval"] = interval
        except (TypeError, ValueError):
            pass
        for key in ("gpu", "fuzzy", "combine", "auto"):
            if isinstance(raw.get(key), bool):
                options[key] = raw[key]
    return options


def interval_label(value: float) -> str:
    for label, interval in INTERVAL_CHOICES:
        if abs(interval - float(value)) < 1e-9:
            return label
    return INTERVAL_CHOICES[1][0]


def interval_value(label: str) -> float:
    for text, interval in INTERVAL_CHOICES:
        if text == label:
            return interval
    return DEFAULT_INTERVAL


# --------------------------------------------------------------------------- small helpers

def clock(seconds, hours: bool = False) -> str:
    try:
        total = max(0, int(math.floor(float(seconds) + 1e-6)))
    except (TypeError, ValueError, OverflowError):
        total = 0
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    if hours or h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def file_stamp(seconds) -> str:
    total = max(0, int(math.floor(float(seconds or 0) + 1e-6)))
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h{m:02d}m{s:02d}s"


def human_eta(seconds) -> str:
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError, OverflowError):
        return "unknown"
    if total < 60:
        return f"{total} s"
    h, rest = divmod(total, 3600)
    m = rest // 60
    return f"{h} h {m:02d} min" if h else f"{m} min"


def plural(count: int, word: str, many: str | None = None) -> str:
    return f"{count:,} {word if count == 1 else (many or word + 's')}"


def safe_name(value: str, fallback: str = "video", max_len: int = 72) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or ""))
    value = re.sub(r"\s+", " ", value).strip(" .")[:max_len].rstrip(" .")
    value = value or fallback
    if value.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{x}" for x in range(1, 10)),
                                          *(f"LPT{x}" for x in range(1, 10))}:
        value = "_" + value
    return value


def youtube_id(url: str | None) -> str | None:
    if not url:
        return None
    match = re.search(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
                      str(url))
    return match.group(1) if match else None


def time_link(url: str | None, seconds: float) -> str:
    vid = youtube_id(url)
    if vid:
        return f"https://www.youtube.com/watch?v={vid}&t={max(0, int(seconds))}s"
    return str(url or "")


def video_key(path) -> str:
    """Same file name and size = same video, wherever the file is kept."""
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError:
        size = 0
    return hashlib.sha1(f"{path.name.casefold()}|{size}".encode("utf-8", "replace")).hexdigest()[:10]


def missing_modules() -> list[str]:
    import importlib
    import importlib.util
    importlib.invalidate_caches()
    return [name for name in ("numpy", "cv2", "onnxruntime", "rapidocr")
            if importlib.util.find_spec(name) is None]


def fuzzy_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("rapidfuzz") is not None


# --------------------------------------------------------------------------- processes

_PROCS: set = set()
_PROCS_LOCK = threading.Lock()


def _popen(cmd, group: set | None = None, **kwargs) -> subprocess.Popen:
    """Start a process. group: a set the process is also listed in while it runs,
    so one piece of work (a reading run) can stop just its own processes."""
    kwargs.setdefault("creationflags", CREATE_NO_WINDOW)
    if os.name != "nt":
        kwargs.setdefault("start_new_session", True)
    proc = subprocess.Popen([str(part) for part in cmd], **kwargs)
    with _PROCS_LOCK:
        _PROCS.add(proc)
        if group is not None:
            group.add(proc)
            proc._vsc_group = group
    return proc


def _forget(proc) -> None:
    with _PROCS_LOCK:
        _PROCS.discard(proc)
        group = getattr(proc, "_vsc_group", None)
        if group is not None:
            group.discard(proc)


def kill_group(group: set) -> None:
    with _PROCS_LOCK:
        procs = list(group)
    for proc in procs:
        kill_tree(proc)


def kill_tree(proc) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW, check=False)
        except Exception:
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
    try:
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def stop_all() -> None:
    with _PROCS_LOCK:
        procs = list(_PROCS)
    for proc in procs:
        kill_tree(proc)


def run_cmd(cmd, timeout: float = 120, binary: bool = False, group: set | None = None) -> subprocess.CompletedProcess:
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if not binary:
        kwargs.update(text=True, encoding="utf-8", errors="replace")
    proc = _popen(cmd, group=group, **kwargs)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        out, err = proc.communicate()
        raise RuntimeError(f"{Path(str(cmd[0])).name} did not finish within {timeout:.0f} s.")
    finally:
        _forget(proc)
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


# --------------------------------------------------------------------------- videos and index folders

def _seconds(value) -> float:
    """A duration from ffprobe: seconds ("123.4") or a Matroska tag ("01:02:03.456")."""
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        parts = [float(p) for p in str(value).strip().split(":")]
    except (TypeError, ValueError):
        return 0.0
    total = 0.0
    for part in parts:
        total = total * 60 + part
    return max(0.0, total) if len(parts) > 1 else 0.0


def probe_video(ffprobe: str, path, group: set | None = None) -> dict:
    result = run_cmd([ffprobe, "-v", "error", "-select_streams", "V:0", "-show_entries",
                      "stream=codec_name,width,height,avg_frame_rate,duration:stream_side_data=rotation"
                      ":stream_tags=rotate,duration:format=duration:format_tags=title,comment", "-of", "json",
                      str(path)], timeout=180, group=group)
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError:
        data = {}
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    rotation = 0
    for side in stream.get("side_data_list") or []:
        try:
            rotation = int(float(side.get("rotation") or 0))
        except (TypeError, ValueError):
            rotation = 0
        if rotation:
            break  # other side data (HDR, stereo 3D...) carries no rotation
    tags = {str(k).lower(): v for k, v in (stream.get("tags") or {}).items()}
    if not rotation:
        try:
            rotation = int(float(tags.get("rotate") or 0))
        except (TypeError, ValueError):
            rotation = 0
    if abs(rotation) % 180 == 90:
        width, height = height, width
    # The file's length; files without one (e.g. a recording saved after a crash)
    # often still state the picture's own length, or the last pictures tell it.
    duration = _seconds(fmt.get("duration")) or _seconds(stream.get("duration")) or _seconds(tags.get("duration"))
    if not duration and width and height:
        try:
            tail = run_cmd([ffprobe, "-v", "error", "-select_streams", "V:0", "-read_intervals", "999999999%+#50",
                            "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)], timeout=300, group=group)
            times = [_seconds(line.strip().strip(",")) for line in (tail.stdout or "").splitlines()]
            duration = max(times or [0.0])
        except Exception:
            duration = 0.0
    if not width or not height:
        detail = (result.stderr or "").strip().splitlines()
        raise RuntimeError("no video picture could be read from this file"
                           + (f" ({detail[-1][:160]})" if detail else "."))
    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    return {"width": width, "height": height, "duration": duration, "codec": str(stream.get("codec_name") or ""),
            "title": tags.get("title", ""), "comment": tags.get("comment", "")}


def ocr_size(width: int, height: int) -> tuple[int, int]:
    scale = min(1.0, MAX_LONG_SIDE / float(max(width, height)))
    return max(2, int(round(width * scale / 2)) * 2), max(2, int(round(height * scale / 2)) * 2)


def find_root(out_root) -> Path:
    current = Path(out_root) / FOLDER
    # Reuse old projects in place so indexes and saved paths keep working.
    previous = Path(out_root) / "Find on Screen"
    return previous if previous.is_dir() and not current.exists() else current


def index_root(out_root) -> Path:
    return find_root(out_root) / INDEX_FOLDER


_LOOKUP_LOCK = threading.Lock()
_INDEX_DIRS: dict = {}     # index folder -> (its modified time, {key: video folder})
_STATUS_CACHE: dict = {}   # video folder -> (when, signature, status)
STATUS_CACHE_SECONDS = 10.0


def find_index_dir(out_root, key: str, fresh: bool = False) -> Path | None:
    """The index folder of a video ("<title> [key]"). The list of folders is kept
    until the Index folder changes, because the window asks for every row often."""
    root = index_root(out_root)
    try:
        stamp = root.stat().st_mtime_ns
    except OSError:
        return None
    with _LOOKUP_LOCK:
        cached = _INDEX_DIRS.get(str(root))
    if fresh or cached is None or cached[0] != stamp:
        found: dict = {}
        try:
            for child in root.iterdir():
                name = child.name
                if name.endswith("]") and "[" in name:
                    found.setdefault(name[name.rindex("[") + 1:-1], child)
        except OSError:
            pass
        cached = (stamp, found)
        with _LOOKUP_LOCK:
            _INDEX_DIRS[str(root)] = cached
    folder = cached[1].get(key)
    return folder if folder is not None and (not fresh or folder.is_dir()) else None


def clear_lookup_cache() -> None:
    with _LOOKUP_LOCK:
        _INDEX_DIRS.clear()
        _STATUS_CACHE.clear()


def read_meta(folder: Path) -> dict:
    try:
        data = json.loads((Path(folder) / "meta.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_meta(folder: Path, meta: dict) -> None:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / f"meta.json.{os.getpid()}-{threading.get_ident()}.tmp"
    temp.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(temp, folder / "meta.json")
            return
        except PermissionError:  # Windows: someone is reading it right now
            if attempt == 19:
                try:
                    temp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.05)


def note_video_place(folder: Path, path) -> None:
    """A read video was moved: when the file it was read from is gone and the
    same video (same name and size) is listed from a new place, use the new
    place for pictures and screenshots. Nothing is read again."""
    try:
        path = Path(path).expanduser().resolve()
        meta = read_meta(folder)
        old = str(meta.get("video") or "")
        if not meta or old == str(path) or not path.is_file() or (old and Path(old).is_file()):
            return
        meta.update({"video": str(path), "file_name": path.name})
        write_meta(Path(folder), meta)
    except OSError:
        pass


_CHUNK_NAME = re.compile(r"^c(\d{5})_i(\d{4})\.jsonl$")


def chunk_name(index: int, interval: float) -> str:
    return f"c{index:05d}_i{int(round(interval * 1000)):04d}.jsonl"


def finished_chunks(folder: Path) -> dict[int, tuple[float, Path]]:
    """For each finished 10-minute piece, the most detailed reading of it."""
    found: dict[int, tuple[float, Path]] = {}
    try:
        files = list((Path(folder) / "chunks").iterdir())
    except OSError:
        return found
    for path in files:
        match = _CHUNK_NAME.match(path.name)
        if not match:
            continue
        index, interval = int(match.group(1)), int(match.group(2)) / 1000.0
        if index not in found or interval < found[index][0]:
            found[index] = (interval, path)
    return found


def chunk_count(duration: float) -> int:
    return max(1, int(math.ceil(max(0.0, float(duration)) / CHUNK_SECONDS - 1e-9)))


def piece_indexes(duration: float) -> list[int]:
    """The 10-minute pieces a video is read in. A sliver of 0.05 s or less at the
    very end holds no picture worth reading and is left out."""
    duration = max(0.0, float(duration or 0))
    pieces = [i for i in range(chunk_count(duration)) if duration - i * CHUNK_SECONDS > 0.05]
    return pieces or [0]


def index_status(folder: Path, meta: dict | None = None) -> dict:
    meta = meta if meta is not None else read_meta(folder)
    duration = float(meta.get("duration") or 0)
    needed = piece_indexes(duration)
    done = finished_chunks(folder)
    covered = 0.0
    for index in done:
        if index in needed:
            covered += min(CHUNK_SECONDS, max(0.0, duration - index * CHUNK_SECONDS))
    intervals = sorted({interval for interval, _path in done.values()})
    return {"total": len(needed), "done": len([i for i in done if i in needed]), "covered": min(covered, duration),
            "duration": duration, "complete": all(i in done for i in needed), "intervals": intervals}


def index_status_cached(folder: Path) -> dict:
    """index_status for the window's lists: kept for a few seconds unless the
    video's index changed."""
    folder = Path(folder)
    try:
        signature = ((folder / "meta.json").stat().st_mtime_ns, (folder / "chunks").stat().st_mtime_ns)
    except OSError:
        signature = None
    now = time.monotonic()
    with _LOOKUP_LOCK:
        hit = _STATUS_CACHE.get(str(folder))
    if signature is not None and hit is not None and hit[1] == signature and now - hit[0] < STATUS_CACHE_SECONDS:
        return hit[2]
    status = index_status(folder)
    if signature is not None:
        with _LOOKUP_LOCK:
            _STATUS_CACHE[str(folder)] = (now, signature, status)
    return status


def describe_status(status: dict) -> str:
    if not status["done"]:
        return "Not read yet"
    every = ", ".join(f"{i:g} s" for i in status["intervals"])
    if status["complete"]:
        return f"Read (every {every})"
    pct = 100.0 * status["covered"] / max(1.0, status["duration"])
    return f"Partly read ({pct:.0f}%) — Read again to finish"


# --------------------------------------------------------------------------- worker process

def _first_line(exc) -> str:
    """A short description of an error (the last line of a traceback-style message)."""
    lines = [line.strip() for line in str(exc).strip().splitlines() if line.strip()]
    if not lines:
        return type(exc).__name__
    return lines[-1] if lines[0].startswith("Traceback") else lines[0]


def _emit(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _det_model_path() -> Path | None:
    import rapidocr
    models = Path(rapidocr.__file__).resolve().parent / "models"
    preferred = models / "PP-OCRv6_det_small.onnx"
    if preferred.is_file():
        return preferred
    found = sorted(models.glob("*det*.onnx"))
    return found[0] if found else None


def _calibration_image():
    import cv2
    import numpy as np
    image = np.full((1080, 1920, 3), 118, np.uint8)
    rng = np.random.default_rng(3)
    image = np.clip(image.astype(np.int16) + rng.integers(-12, 12, image.shape), 0, 255).astype(np.uint8)
    cv2.rectangle(image, (120, 640), (1800, 980), (235, 228, 210), -1)
    lines = [("Status  Lv 12  HP 34/40", 1.6, (240, 240, 240), (140, 140)), ("Swift Guard", 2.2, (40, 30, 20), (180, 720)),
             ("When this unit is attacked, Def +4 during combat.", 1.2, (30, 30, 30), (180, 820)),
             ("Triggers once per turn.", 1.2, (30, 30, 30), (180, 900))]
    for text, size, colour, origin in lines:
        cv2.putText(image, text, origin, cv2.FONT_HERSHEY_SIMPLEX, size, colour, 3, cv2.LINE_AA)
    return image


class _Ocr:
    def __init__(self, threads: int, gpu: bool):
        import cv2
        import onnxruntime as ort
        ort.disable_telemetry_events()
        from rapidocr import RapidOCR
        from rapidocr.ch_ppocr_rec.typings import TextRecInput
        from rapidocr.utils.process_img import get_rotate_crop_image
        try:
            cv2.setNumThreads(1)
        except Exception:
            pass
        self._TextRecInput = TextRecInput
        self.crop = get_rotate_crop_image
        params = {"Global.use_cls": False, "Global.log_level": "error", "Det.limit_side_len": DET_SIDE,
                  "Det.limit_type": "max", "EngineConfig.onnxruntime.intra_op_num_threads": max(1, int(threads)),
                  "EngineConfig.onnxruntime.inter_op_num_threads": 1}
        self.engine = RapidOCR(params=params)
        self.det = self.engine._load_det_model()
        self.rec = self.engine._load_rec_model()
        self.device = "processor"
        self.note = ""
        if gpu:
            self._try_gpu()

    def _timed(self, image, runs: int):
        best, boxes = None, None
        for index in range(runs):
            started = time.perf_counter()
            boxes = self.detect(image)
            elapsed = time.perf_counter() - started
            if index and (best is None or elapsed < best):
                best = elapsed
        return boxes, (best if best is not None else elapsed)

    def _try_gpu(self) -> None:
        """Use the graphics card for finding text, but only when it gives the
        same boxes as the processor and is clearly faster."""
        try:
            import onnxruntime as ort
            if "DmlExecutionProvider" not in ort.get_available_providers():
                self.note = "graphics card support (DirectML) is not installed"
                return
            model = _det_model_path()
            if model is None:
                return
            options = ort.SessionOptions()
            options.enable_mem_pattern = False
            options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            options.log_severity_level = 3
            session = ort.InferenceSession(str(model), options,
                                           providers=["DmlExecutionProvider", "CPUExecutionProvider"])
            if "DmlExecutionProvider" not in session.get_providers():
                self.note = "the graphics card could not be used"
                return
            image = _calibration_image()
            cpu_session = self.det.session.session
            cpu_boxes, cpu_time = self._timed(image, 3)
            self.det.session.session = session
            try:
                gpu_boxes, gpu_time = self._timed(image, 4)
            except Exception:
                self.det.session.session = cpu_session
                raise
            if not _same_boxes(cpu_boxes, gpu_boxes):
                self.det.session.session = cpu_session
                self.note = "the graphics card gave different results, so the processor is used"
                return
            if gpu_time > cpu_time * 0.85:
                self.det.session.session = cpu_session
                self.note = (f"the processor is as fast as the graphics card here "
                             f"({cpu_time * 1000:.0f} vs {gpu_time * 1000:.0f} ms)")
                return
            self.device = "graphics card"
            self._cpu_session = cpu_session
            self.note = f"finding text: {gpu_time * 1000:.0f} ms on the graphics card vs {cpu_time * 1000:.0f} ms"
        except Exception as exc:
            self.note = f"graphics card not used: {_first_line(exc)[:160]}"

    def detect(self, frame):
        try:
            result = self.det(frame)
        except Exception as exc:
            cpu_session = getattr(self, "_cpu_session", None)
            if self.device != "graphics card" or cpu_session is None:
                raise
            # The graphics card stopped working (a driver reset, for example):
            # carry on with the processor for the rest of this reader's work.
            self.det.session.session = cpu_session
            self.device = "processor"
            self.note = f"the graphics card stopped working, so the processor is used ({_first_line(exc)[:120]})"
            _emit({"type": "device", "device": self.device, "note": self.note})
            result = self.det(frame)
        boxes = getattr(result, "boxes", None)
        return [] if boxes is None else boxes

    def recognize(self, crops) -> list[tuple[str, float]]:
        if not crops:
            return []
        result = self.rec(self._TextRecInput(img=crops))
        txts = list(result.txts or [])
        scores = list(result.scores or [])
        out = []
        for index in range(len(crops)):
            text = txts[index] if index < len(txts) else ""
            score = float(scores[index]) if index < len(scores) else 0.0
            out.append((text, score))
        return out


def _same_boxes(a, b) -> bool:
    if a is None or b is None:
        return False
    if abs(len(a) - len(b)) > 1 or not len(a):
        return False
    centres_a = sorted((float(box[:, 0].mean()), float(box[:, 1].mean())) for box in a)
    centres_b = sorted((float(box[:, 0].mean()), float(box[:, 1].mean())) for box in b)
    matched = 0
    for xa, ya in centres_a:
        if any(abs(xa - xb) < 8 and abs(ya - yb) < 8 for xb, yb in centres_b):
            matched += 1
    return matched >= len(centres_a) - 1


_CLEAN_SPACE = re.compile(r"\s+")


def _clean(text: str) -> str:
    return _CLEAN_SPACE.sub(" ", str(text or "")).strip()


def _has_word(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


def _in_blocks(entries: list[dict]) -> list[dict]:
    """Group text lines into blocks (a help box, a list, a dialogue box...) and
    put them in reading order: block by block, each top to bottom, left to right.
    Each entry gets a "block" number."""
    items = sorted(entries, key=lambda e: (e["box"][1], e["box"][0]))
    blocks: list[dict] = []
    for entry in items:
        x0, y0, x1, y1 = entry["box"]
        h = max(1.0, y1 - y0)
        best, best_gap = None, None
        for block in blocks:
            bh = max(h, block["h"])
            same_row = abs((y0 + y1) / 2 - block["row_mid"]) < 0.5 * bh
            if same_row:
                gap = max(x0 - block["x1"], block["x0"] - x1)
                if gap > 2.5 * bh:
                    continue
                distance = max(0.0, gap)
            else:
                gap = y0 - block["y1"]
                if gap > 1.6 * bh or gap < -0.5 * bh:
                    continue
                overlap = min(x1, block["x1"]) - max(x0, block["x0"])
                if overlap <= 0 and abs(x0 - block["x0"]) > 1.5 * bh:
                    continue
                distance = max(0.0, gap)
            if best is None or distance < best_gap:
                best, best_gap = block, distance
        if best is None:
            best = {"x0": x0, "x1": x1, "y0": y0, "y1": y1, "h": h, "row_mid": (y0 + y1) / 2, "items": []}
            blocks.append(best)
        else:
            best["x0"], best["x1"] = min(best["x0"], x0), max(best["x1"], x1)
            if y1 > best["y1"]:
                best["row_mid"] = (y0 + y1) / 2
            best["y1"] = max(best["y1"], y1)
            best["h"] = max(best["h"], h) if len(best["items"]) < 2 else (best["h"] * 2 + h) / 3
        best["items"].append(entry)
    blocks.sort(key=lambda b: (round(b["y0"] / 24), b["x0"]))
    ordered = []
    for number, block in enumerate(blocks):
        rows: list[list[dict]] = []
        for entry in sorted(block["items"], key=lambda e: ((e["box"][1] + e["box"][3]) / 2, e["box"][0])):
            mid = (entry["box"][1] + entry["box"][3]) / 2
            h = max(1.0, entry["box"][3] - entry["box"][1])
            if rows and abs(mid - (rows[-1][0]["box"][1] + rows[-1][0]["box"][3]) / 2) < 0.5 * h:
                rows[-1].append(entry)
            else:
                rows.append([entry])
        for row in rows:
            for entry in sorted(row, key=lambda e: e["box"][0]):
                entry["block"] = number
                ordered.append(entry)
    return ordered


def _read_exact(stream, view) -> int:
    got = 0
    total = len(view)
    while got < total:
        count = stream.readinto(view[got:])
        if not count:
            break
        got += count
    return got


def _read_chunk(job: dict, ocr: _Ocr) -> dict:
    import cv2
    import numpy as np

    width, height = int(job["width"]), int(job["height"])
    interval = float(job["interval"])
    start, duration = float(job["start"]), float(job["duration"])
    last_piece = bool(job.get("last"))
    out = Path(job["out"])
    part = out.with_name(out.name + ".part")
    # The last piece is read to the very end of the file, in case the file's
    # stated length is a little short. start_time=0 keeps every picture's time
    # right even when the first picture of a piece comes late (a gap in the video).
    length = [] if last_piece else ["-t", f"{duration:.3f}"]
    cmd = [job["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "error",
           "-threads", str(max(1, int(job.get("decode_threads") or 2))), *job.get("decode_args", []),
           "-ss", f"{start:.3f}", *length, "-i", job["video"],
           "-map", "0:V:0", "-an", "-sn", "-dn",
           "-vf", f"fps=fps={1.0 / interval:.6f}:start_time=0,scale={width}:{height}:flags=area",
           "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
    errors_path = out.with_name(out.name + ".log")
    errors = errors_path.open("wb")
    proc = _popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, bufsize=0)
    frame_bytes = width * height * 3
    buffer = bytearray(frame_bytes)
    view = memoryview(buffer)
    # Change detection: a grey copy at 1/8 size in 8x8 squares (64x64 px each) that
    # cover the whole picture, plus a half-size copy to check the text read last time.
    tw, th = 8 * max(1, -(-width // 64)), 8 * max(1, -(-height // 64))
    cw, ch = tw // 8, th // 8
    hw, hh = max(2, width // 2), max(2, height // 2)
    moving_gap = max(interval, min(GLOBAL_GAP, 3 * interval))
    stats = {"frames": 0, "looked": 0, "recognised": 0, "kept": 0}
    screens: list = []
    current = None
    last_det_gray = None
    last_det_half = None
    prev_gray = None
    last_det_t = -1e9
    cache: list = []
    last_report = time.monotonic()

    def changed_fraction(a, b) -> float:
        diff = cv2.absdiff(a, b)
        cells = diff.reshape(ch, 8, cw, 8).mean(axis=(1, 3))
        return float((cells > CELL_DIFF).mean())

    def half_gray(frame):
        return cv2.cvtColor(cv2.resize(frame, (hw, hh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)

    def local_change(a, b, height_px: int) -> float:
        """The biggest change in any strip about one letter wide (5 px) and as tall
        as the text: a single changed digit or letter stands out."""
        diff = cv2.absdiff(a, b).astype(np.float32)
        return float(cv2.blur(diff, (5, max(1, height_px))).max())

    def text_changed(half) -> bool:
        """Has any line read last time changed in place (e.g. "Uses 3" -> "Uses 2"),
        even though too little changed for the coarse check above?"""
        for old in cache:
            x0, y0, x1, y1 = (int(v) // 2 for v in old["box"])
            y0, x0 = max(0, y0), max(0, x0)
            a = half[y0:y1 + 1, x0:x1 + 1]
            b = last_det_half[y0:y1 + 1, x0:x1 + 1]
            if a.size and a.shape == b.shape and local_change(a, b, a.shape[0]) > TEXT_CHANGE:
                return True
        return False

    def fingerprint(crop):
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape[:2]
        fw = max(8, min(512, int(round(32 * w / max(1, h)))))
        return cv2.resize(gray, (fw, 32), interpolation=cv2.INTER_AREA)

    def close_current():
        nonlocal current
        if current is not None and current["lines"]:
            screens.append(current)
        current = None

    try:
        index = 0
        while True:
            got = _read_exact(proc.stdout, view)
            if got < frame_bytes:
                break
            t = start + index * interval
            index += 1
            stats["frames"] += 1
            now = time.monotonic()
            if now - last_report >= 1.0:  # also while nothing changes, so a quiet stretch never looks stuck
                last_report = now
                _emit({"type": "progress", "id": job["id"], "pos": round(t - start + interval, 2)})
            frame = np.frombuffer(buffer, np.uint8).reshape(height, width, 3)
            small = cv2.resize(frame, (tw, th), interpolation=cv2.INTER_AREA)
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            half = None
            look = True
            if last_det_gray is not None:
                if changed_fraction(gray, last_det_gray) == 0.0:
                    half = half_gray(frame)
                    look = text_changed(half)
                elif (prev_gray is not None and changed_fraction(gray, prev_gray) > GLOBAL_FRACTION
                      and t - last_det_t < moving_gap - 1e-6):
                    look = False  # the whole picture is moving: look again once it settles, or a little later
            prev_gray = gray
            if not look:
                if current is not None:
                    current["end"] = t + interval
                continue
            last_det_gray, last_det_t = gray, t
            last_det_half = half if half is not None else half_gray(frame)
            stats["looked"] += 1
            boxes = ocr.detect(frame)
            entries, todo = [], []
            for box in boxes:
                x0, y0 = float(box[:, 0].min()), float(box[:, 1].min())
                x1, y1 = float(box[:, 0].max()), float(box[:, 1].max())
                if y1 - y0 < 6 or x1 - x0 < 6:
                    continue
                crop = ocr.crop(frame, box.astype(np.float32).copy())
                if crop is None or not crop.size:
                    continue
                fp = fingerprint(crop)
                entry = {"box": (x0, y0, x1, y1), "fp": fp, "text": None, "score": 0.0}
                for old in cache:
                    ox0, oy0, ox1, oy1 = old["box"]
                    if (old["fp"].shape == fp.shape and abs(ox0 - x0) < 12 and abs(oy0 - y0) < 8
                            and abs(ox1 - x1) < 12 and abs(oy1 - y1) < 8
                            and local_change(old["fp"], fp, 32) < TEXT_CHANGE):
                        entry["text"], entry["score"] = old["text"], old["score"]  # the same text, unchanged
                        break
                if entry["text"] is None:
                    todo.append((entry, crop))
                entries.append(entry)
            if todo:
                stats["recognised"] += len(todo)
                for (entry, _crop), (text, score) in zip(todo, ocr.recognize([crop for _entry, crop in todo])):
                    entry["text"], entry["score"] = _clean(text), score
            cache = entries
            lines = _in_blocks([e for e in entries if e["score"] >= MIN_SCORE and e["text"] and _has_word(e["text"])])
            key = "".join(ch for ch in "".join(e["text"] for e in lines).casefold() if ch.isalnum())
            if current is not None and current["key"] == key:
                current["end"] = t + interval
            else:
                close_current()
                if lines:
                    current = {"start": t, "end": t + interval, "key": key,
                               "lines": [[e["text"], round(float(e["score"]), 3), *[int(round(v)) for v in e["box"]],
                                          e["block"]] for e in lines]}
        close_current()
        code = proc.wait()
    finally:
        if proc.poll() is None:
            kill_tree(proc)
        _forget(proc)
        errors.close()
    detail = ""
    try:
        detail = errors_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    expected = max(1, int(math.floor(float(job.get("expected") or duration) / interval)))
    if code != 0 and stats["frames"] < 0.9 * expected:
        raise RuntimeError(f"FFmpeg could not read this part of the video (exit {code}): "
                           + (detail.splitlines()[-1][:300] if detail else "no pictures"))
    # FFmpeg finished without error: a piece without any picture (e.g. the sound
    # runs on after the picture ends) is simply an empty piece.
    with part.open("w", encoding="utf-8") as handle:
        header = {"v": ENGINE_VERSION, "chunk": job["chunk"], "start": start,
                  "end": max(start + duration, start + stats["frames"] * interval) if last_piece else start + duration,
                  "interval": interval, "w": width, "h": height, "frames": stats["frames"],
                  "looked": stats["looked"], "recognised": stats["recognised"], "device": ocr.device}
        handle.write(json.dumps(header) + "\n")
        for screen in screens:
            handle.write(json.dumps({"s": round(screen["start"], 3), "e": round(screen["end"], 3),
                                     "l": screen["lines"]}, ensure_ascii=False) + "\n")
    os.replace(part, out)
    try:
        errors_path.unlink()
    except OSError:
        pass
    stats["kept"] = len(screens)
    return stats


def worker_main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    except Exception:
        pass
    config = json.loads(sys.stdin.readline() or "{}")
    try:
        ocr = _Ocr(int(config.get("threads") or 2), bool(config.get("gpu")))
    except Exception as exc:
        _emit({"type": "fatal", "error": f"{type(exc).__name__}: {exc}"[:600]})
        return 2
    _emit({"type": "ready", "device": ocr.device, "note": ocr.note})
    while True:
        line = sys.stdin.readline()
        if not line:
            return 0
        try:
            job = json.loads(line)
        except ValueError:
            continue
        if job.get("type") == "quit":
            return 0
        try:
            stats = _read_chunk(job, ocr)
            _emit({"type": "done", "id": job["id"], "stats": stats})
        except Exception as exc:
            _emit({"type": "failed", "id": job["id"], "error": f"{type(exc).__name__}: {exc}"[:700]})


# --------------------------------------------------------------------------- reading run (GUI side)

def _decode_sample(ffmpeg: str, video: str, start: float, seconds: float, interval: float, threads: int,
                   args: list[str], group: set | None = None):
    """(seconds taken, small grey pictures) for decoding a short stretch."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-threads", str(threads), *args,
           "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", str(video), "-map", "0:V:0", "-an", "-sn", "-dn",
           "-vf", f"fps=fps={1.0 / interval:.6f},scale=160:90:flags=area,format=gray", "-f", "rawvideo", "pipe:1"]
    started = time.monotonic()
    result = run_cmd(cmd, timeout=240, binary=True, group=group)
    took = time.monotonic() - started
    data = result.stdout or b""
    if result.returncode != 0 or len(data) < 160 * 90:
        return None, None
    return took, data


def choose_decoding(ffmpeg: str, video: str, duration: float, interval: float, threads: int, log=None,
                    group: set | None = None) -> list[str]:
    """Decode with the graphics card when that is clearly faster here and gives
    the same pictures; otherwise on the processor (skipping pictures nothing
    else depends on, which saves time on AV1 and H.264)."""
    software = ["-skip_frame", "noref"]
    if duration < 60:
        return software
    start, seconds = max(0.0, duration / 2 - 10), min(20.0, duration / 3)
    try:
        cpu_time, cpu_data = _decode_sample(ffmpeg, video, start, seconds, interval, threads, software, group)
        if cpu_time is None:
            return software
        gpu_time, gpu_data = _decode_sample(ffmpeg, video, start, seconds, interval, threads, ["-hwaccel", "auto"],
                                            group)
    except Exception as exc:
        if log:
            log(f"Decoding test failed: {exc}")
        return software
    if gpu_time is None or len(gpu_data) != len(cpu_data):
        return software
    frame = 160 * 90
    diffs = []
    for offset in range(0, len(cpu_data) - frame + 1, frame):
        a, b = cpu_data[offset:offset + frame], gpu_data[offset:offset + frame]
        diffs.append(sum(abs(x - y) for x, y in zip(a[::7], b[::7])) / len(a[::7]))
    same = bool(diffs) and sorted(diffs)[len(diffs) // 2] < 6.0
    if log:
        log(f"Decoding test for {Path(video).name}: processor {cpu_time:.1f} s, graphics card {gpu_time:.1f} s, "
            f"pictures {'match' if same else 'differ'}")
    if same and gpu_time < cpu_time * 0.75:
        return ["-hwaccel", "auto"]
    return software


def default_workers() -> tuple[int, int]:
    cores = max(1, os.cpu_count() or 2)
    workers = max(1, min(6, cores // 4))
    return workers, max(2, cores // workers)


class ReadRun:
    """Read the on-screen text of several videos with a few worker processes.

    videos: dicts with item_id, path, title, url. emit(kind, payload) receives
    ("status", text), ("video", {"item_id", "state"}), ("progress", {...}),
    ("device", text) and ("finished", text); it is called from this thread.
    stop() (from any thread) stops this run and only this run's processes.
    """

    def __init__(self, videos, out_root, interval, ffmpeg, ffprobe, emit, stop_event,
                 use_gpu: bool = True, python: str | None = None, script: str | None = None, workers=None):
        self.videos = list(videos)
        self.out_root = Path(out_root).expanduser().resolve()
        self.interval = float(interval)
        self.ffmpeg, self.ffprobe = ffmpeg, ffprobe
        self.emit = emit
        self.stop_event = stop_event
        self.use_gpu = bool(use_gpu)
        self.python = python or sys.executable
        self.script = script or str(Path(__file__).resolve())
        count, threads = default_workers()
        self.worker_count = int(workers or count)
        self.threads = threads
        self.log_path = find_root(self.out_root) / "reading log.txt"
        self.log_lock = threading.Lock()
        self.messages: queue.Queue = queue.Queue()
        self.workers: dict = {}
        self.procs: set = set()          # every process this run started (probes, tests, readers)
        self.restarts = 0
        self.gpu_failed = False
        self.decoding: dict = {}
        self.decoders: set = set()
        self.video_info: dict = {}
        self.failed_videos = 0

    def stop(self) -> None:
        self.stop_event.set()
        kill_group(self.procs)

    # .................................................................. logging
    def log(self, text: str) -> None:
        with self.log_lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                if self.log_path.is_file() and self.log_path.stat().st_size > 5_000_000:
                    os.replace(self.log_path, self.log_path.with_name("reading log (old).txt"))
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text.rstrip() + "\n")
            except OSError:
                pass

    def _state(self, info: dict, state: str) -> None:
        for item_id in info["item_ids"]:
            self.emit("video", {"item_id": item_id, "state": state})

    # .................................................................. planning
    def plan(self) -> list[dict]:
        jobs: list[dict] = []
        for video in self.videos:
            if self.stop_event.is_set():
                break
            item_id = video.get("item_id")
            path = Path(video["path"]).expanduser().resolve()
            try:
                info = probe_video(self.ffprobe, path, group=self.procs)
            except Exception as exc:
                if self.stop_event.is_set():
                    break  # stopped while the video was being checked: not a problem with the video
                self.emit("video", {"item_id": item_id, "state": f"Failed: {str(exc)[:160]}"})
                self.log(f"Could not read {path}: {exc}")
                self.failed_videos += 1
                continue
            key = video_key(path)
            if key in self.video_info:  # the same video listed twice: read it once
                self.video_info[key]["item_ids"].append(item_id)
                continue
            folder = find_index_dir(self.out_root, key, fresh=True)
            title = str(video.get("title") or info.get("title") or path.stem)
            if folder is None:  # (the name leaves room for its files under the path limit)
                room = PATH_LIMIT - _win_len(str(index_root(self.out_root))) - 1 - len(f" [{key}]") - 40
                folder = index_root(self.out_root) / f"{_cut(safe_name(title, max_len=50), max(8, min(50, room)))} [{key}]"
            meta = read_meta(folder)
            ow, oh = ocr_size(info["width"], info["height"])
            url = str(video.get("url") or meta.get("url") or "")
            if not url and info.get("comment", "").startswith(("http://", "https://")):
                url = info["comment"]
            duration = float(info["duration"] or meta.get("duration") or 0)
            if duration <= 0:
                self.emit("video", {"item_id": item_id, "state": "Failed: the video's length is unknown"})
                self.log(f"Could not read {path}: its length is unknown")
                self.failed_videos += 1
                continue
            meta.update({"version": ENGINE_VERSION, "key": key, "title": title, "video": str(path),
                         "file_name": path.name, "duration": duration, "width": info["width"],
                         "height": info["height"], "ocr_width": ow, "ocr_height": oh, "codec": info["codec"],
                         "url": url, "updated": time.time()})
            write_meta(folder, meta)
            chunks_dir = folder / "chunks"
            chunks_dir.mkdir(parents=True, exist_ok=True)
            for leftover in list(chunks_dir.glob("*.part")) + list(chunks_dir.glob("*.log")):
                try:
                    leftover.unlink()
                except OSError:
                    pass
            done = finished_chunks(folder)
            pieces = piece_indexes(duration)
            needed = [i for i in pieces if not (i in done and done[i][0] <= self.interval + 1e-9)]
            decode_args = ["-skip_frame", "noref"]
            if needed and self.use_gpu:
                profile = (info["codec"], info["width"], info["height"])
                if profile not in self.decoding:
                    self.emit("status", f"Testing the fastest way to decode {title}…")
                    self.decoding[profile] = choose_decoding(self.ffmpeg, str(path), duration, self.interval,
                                                             self.threads, self.log, group=self.procs)
                decode_args = self.decoding[profile]
            if needed:
                self.decoders.add("graphics card" if "-hwaccel" in decode_args else "processor")
            pending = []
            for index in needed:
                start = index * CHUNK_SECONDS
                length = max(0.05, min(CHUNK_SECONDS, duration - start))
                pending.append({"type": "chunk", "id": f"{key}:{index}", "item_id": item_id, "key": key,
                                "chunk": index, "video": str(path), "start": start, "duration": length,
                                "expected": length, "last": index == pieces[-1], "interval": self.interval,
                                "width": ow, "height": oh, "ffmpeg": self.ffmpeg, "decode_args": list(decode_args),
                                "out": str(chunks_dir / chunk_name(index, self.interval)), "attempts": 0})
            self.video_info[key] = {"item_ids": [item_id], "folder": folder, "meta": meta, "total": len(pieces),
                                    "pending": len(pending), "failed": 0, "title": title}
            if pending:
                self._state(self.video_info[key], "Waiting to read")
            else:
                self._state(self.video_info[key], describe_status(index_status(folder, meta)))
            jobs.extend(pending)
        return jobs

    # .................................................................. workers
    def start_worker(self, slot: int) -> None:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        proc = _popen([self.python, "-u", self.script, "--worker"], group=self.procs, stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=str(Path(self.script).parent))
        worker = {"slot": slot, "proc": proc, "ready": False, "job": None, "started": time.monotonic(),
                  "heard": time.monotonic(), "device": ""}
        self.workers[slot] = worker
        threading.Thread(target=self._reader, args=(slot, proc), daemon=True, name=f"vsc-find-reader-{slot}").start()
        threading.Thread(target=self._errors, args=(slot, proc), daemon=True, name=f"vsc-find-errors-{slot}").start()
        self._send(worker, {"threads": self.threads, "gpu": self.use_gpu and not self.gpu_failed})

    def _reader(self, slot: int, proc) -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                try:
                    message = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                self.messages.put((slot, proc, message))
        except Exception:
            pass
        finally:
            self.messages.put((slot, proc, {"type": "exit"}))

    def _errors(self, slot: int, proc) -> None:
        """A reader's error output goes into the reading log (through this run, so
        lines never overwrite each other)."""
        shown = 0
        try:
            for raw in iter(proc.stderr.readline, b""):
                text = raw.decode("utf-8", "replace").rstrip()
                if not text.strip():
                    continue
                shown += 1
                if shown <= 400:
                    self.log(f"Reader {slot}: {text[:1000]}")
                elif shown == 401:
                    self.log(f"Reader {slot}: (more error output not shown)")
        except Exception:
            pass

    def _send(self, worker: dict, message: dict) -> bool:
        try:
            worker["proc"].stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            worker["proc"].stdin.flush()
            return True
        except Exception:
            return False

    def stop_workers(self) -> None:
        for worker in list(self.workers.values()):
            kill_tree(worker["proc"])
            _forget(worker["proc"])
        self.workers.clear()

    def _device_text(self, notes: set) -> str:
        devices = sorted({w["device"] for w in self.workers.values() if w.get("device")}) or ["processor"]
        text = "Finding text on: " + " / ".join(devices)
        if self.decoders:
            text += " · decoding on: " + " / ".join(sorted(self.decoders))
        if notes:
            text += f" ({'; '.join(sorted(notes))})"
        return text

    # .................................................................. main loop
    def run(self) -> None:
        started_at = time.monotonic()
        self.log(f"Reading {len(self.videos)} video(s), every {self.interval:g} s")
        jobs = self.plan()
        if self.stop_event.is_set():
            self.emit("finished", "Stopped. Everything read so far is kept; Read again continues where it stopped.")
            return
        if not jobs:
            if self.failed_videos:
                self.emit("finished", f"{plural(self.failed_videos, 'video')} could not be read; the list shows why. "
                                      "Anything else selected was already read.")
            else:
                self.emit("progress", {"fraction": 1.0, "eta": 0, "rate": 0, "done": 0, "total": 0})
                self.emit("finished", "Everything selected has already been read. You can search it below.")
            return
        total_work = sum(job["duration"] for job in jobs)
        done_work = 0.0
        partial: dict[str, float] = {}
        pending = list(jobs)
        failed_chunks = 0
        count = max(1, min(self.worker_count, len(pending)))
        self.emit("status", f"Starting {plural(count, 'reader')}…")
        for slot in range(count):
            self.start_worker(slot)
        work_started = None
        last_emit = 0.0
        notes: set = set()
        try:
            while True:
                if self.stop_event.is_set():
                    break
                busy = [w for w in self.workers.values() if w["job"] is not None]
                if not pending and not busy:
                    break
                if not self.workers:
                    raise RuntimeError("The text reader could not be started, or kept stopping. See 'reading log.txt' "
                                       "in the Search in Video folder.")
                try:
                    slot, proc, message = self.messages.get(timeout=0.5)
                except queue.Empty:
                    slot, proc, message = None, None, None
                now = time.monotonic()
                if message is not None:
                    worker = self.workers.get(slot)
                    if worker is None or worker["proc"] is not proc:
                        continue
                    worker["heard"] = now
                    kind = message.get("type")
                    if kind in {"ready", "device"}:
                        worker["ready"] = True
                        worker["device"] = message.get("device") or ""
                        if message.get("note"):
                            notes.add(message["note"])
                            self.log(f"Reader {slot}: {message['note']}")
                        if kind == "device":
                            self.gpu_failed = True  # readers started from now on use the processor
                        self.emit("device", self._device_text(notes))
                        if work_started is None:
                            work_started = now
                    elif kind == "progress":
                        partial[message.get("id")] = float(message.get("pos") or 0)
                    elif kind == "done":
                        job = worker["job"]
                        worker["job"] = None
                        self.restarts = 0  # readers that stopped earlier were a passing problem
                        if job is not None:
                            partial.pop(job["id"], None)
                            done_work += job["duration"]
                            info = self.video_info[job["key"]]
                            info["pending"] -= 1
                            if not (message.get("stats") or {}).get("frames"):
                                self.log(f"{Path(job['video']).name} from {clock(job['start'], True)}: no pictures in "
                                         "this part (the file's length may count sound that runs on after the picture)")
                            status = index_status(info["folder"], info["meta"])
                            state = describe_status(status) if info["pending"] <= 0 else \
                                f"Reading {100.0 * status['covered'] / max(1.0, status['duration']):.0f}%"
                            if info["pending"] <= 0 and info["failed"]:
                                state = f"Partly read — {plural(info['failed'], 'piece')} could not be read (see log)"
                            self._state(info, state)
                    elif kind == "failed":
                        job = worker["job"]
                        worker["job"] = None
                        self.log(f"Reader {slot}: {message.get('error')}")
                        if job is not None:
                            partial.pop(job["id"], None)
                            job["attempts"] += 1
                            if job["attempts"] < 2:
                                job["decode_args"] = []  # second try: plain decoding of every picture
                                pending.insert(0, job)
                            else:
                                failed_chunks += 1
                                done_work += job["duration"]
                                info = self.video_info[job["key"]]
                                info["pending"] -= 1
                                info["failed"] += 1
                    elif kind in {"exit", "fatal"}:
                        if kind == "fatal":
                            self.log(f"Reader {slot} could not start: {message.get('error')}")
                            if "DLL" in str(message.get("error")) or "onnxruntime" in str(message.get("error")):
                                self.gpu_failed = True
                        elif not worker.get("killed") and not self.stop_event.is_set():
                            where = ""
                            if worker["job"] is not None:
                                where = f" while reading {Path(worker['job']['video']).name} from {clock(worker['job']['start'], True)}"
                            self.log(f"Reader {slot} stopped unexpectedly{where}.")
                        job = worker["job"]
                        if not worker["ready"] and self.use_gpu and not self.gpu_failed:
                            self.gpu_failed = True  # a reader that dies while starting: try without the graphics card
                            self.log("A reader stopped while starting; trying again without the graphics card.")
                        kill_tree(worker["proc"])
                        _forget(worker["proc"])
                        del self.workers[slot]
                        if job is not None:
                            partial.pop(job["id"], None)
                            job["attempts"] += 1
                            if job["attempts"] < 3:
                                pending.insert(0, job)
                            else:
                                failed_chunks += 1
                                done_work += job["duration"]
                                info = self.video_info[job["key"]]
                                info["pending"] -= 1
                                info["failed"] += 1
                        if (pending or job is not None) and not self.stop_event.is_set():
                            if self.restarts < 6:
                                self.restarts += 1
                                self.start_worker(slot)
                            elif not self.workers:
                                self.log("Readers stopped too many times in a row; giving up on this run.")
                        continue
                # time-outs
                for slot_id, worker in list(self.workers.items()):
                    limit = WORKER_READY_TIMEOUT if not worker["ready"] else WORKER_SILENCE_TIMEOUT
                    if now - worker["heard"] > limit:
                        self.log(f"Reader {slot_id} stopped responding; restarting it.")
                        if not worker["ready"]:
                            self.gpu_failed = True
                        worker["killed"] = True
                        kill_tree(worker["proc"])  # its reader thread reports "exit", which requeues the job
                        worker["heard"] = now
                # hand out work
                for worker in self.workers.values():
                    if worker["ready"] and worker["job"] is None and pending:
                        job = pending.pop(0)
                        worker["job"] = job
                        payload = {k: v for k, v in job.items() if k not in {"attempts", "item_id", "key", "type"}}
                        payload["decode_threads"] = self.threads
                        if not self._send(worker, payload):
                            worker["job"] = None
                            pending.insert(0, job)
                        else:
                            self._state(self.video_info[job["key"]], "Reading…")
                if now - last_emit >= 0.5:
                    last_emit = now
                    progress_work = done_work + sum(partial.values())
                    elapsed = max(0.001, now - (work_started or started_at))
                    rate = progress_work / elapsed if work_started else 0.0
                    eta = (total_work - progress_work) / rate if rate > 0.01 else None
                    self.emit("progress", {"fraction": min(1.0, progress_work / max(1.0, total_work)), "eta": eta,
                                           "rate": rate, "done": progress_work, "total": total_work})
        finally:
            for worker in list(self.workers.values()):
                if not self.stop_event.is_set():
                    self._send(worker, {"type": "quit"})
            deadline = time.monotonic() + 3
            for worker in list(self.workers.values()):
                try:
                    worker["proc"].wait(timeout=max(0.1, deadline - time.monotonic()))
                except Exception:
                    pass
            self.stop_workers()
            for info in self.video_info.values():
                chunks_dir = Path(info["folder"]) / "chunks"
                for leftover in list(chunks_dir.glob("*.part")) + list(chunks_dir.glob("*.log")):
                    try:
                        leftover.unlink()
                    except OSError:
                        pass
            for info in self.video_info.values():
                status = index_status(info["folder"], info["meta"])
                state = describe_status(status)
                if info["failed"]:
                    state = f"Partly read — {plural(info['failed'], 'piece')} could not be read (see log)"
                self._state(info, state)
        took = human_eta(time.monotonic() - started_at)
        if not self.stop_event.is_set():
            self.emit("progress", {"fraction": 1.0, "eta": 0, "rate": 0, "done": total_work, "total": total_work})
        if self.stop_event.is_set():
            self.emit("finished", "Stopped. Everything read so far is kept; Read again continues where it stopped.")
        elif failed_chunks or self.failed_videos:
            problems = []
            if failed_chunks:
                problems.append(f"{plural(failed_chunks, 'piece')} could not be read")
            if self.failed_videos:
                problems.append(f"{plural(self.failed_videos, 'video')} could not be read at all")
            self.emit("finished", f"Finished in {took}, but {' and '.join(problems)}. "
                                  "See the list and 'reading log.txt' in the Search in Video folder.")
        else:
            self.emit("finished", f"Finished in {took}. You can search below.")
        self.log("Finished" if not self.stop_event.is_set() else "Stopped by user")


# --------------------------------------------------------------------------- index loading and search

_WORD = re.compile(r"[^\W_]+")
_ACCENTS = re.compile("[\u0300-\u036f]")


def fold(text: str) -> str:
    """Text for matching: capitals, widths and accents don't matter ("Céline"
    matches "celine"). Only Latin-style accents are dropped, so Japanese
    voicing marks and the like are kept."""
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    if not text.isascii():
        text = unicodedata.normalize("NFC", _ACCENTS.sub("", unicodedata.normalize("NFD", text)))
    return text


def tokens(text: str) -> list[str]:
    return _WORD.findall(fold(text))


def _is_cjk(text: str) -> bool:
    return any(0x2E80 <= ord(ch) <= 0x9FFF or 0xAC00 <= ord(ch) <= 0xD7AF or 0xF900 <= ord(ch) <= 0xFAFF
               or 0x3040 <= ord(ch) <= 0x30FF for ch in text)


class VideoIndex:
    """One video's on-screen text. Screen i was on screen from starts[i] to
    ends[i]; texts[i] holds its lines (in reading order, joined by newlines) and
    boxes[i] five numbers per line: x0, y0, x1, y1 and the line's block."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.meta = read_meta(self.folder)
        self.title = str(self.meta.get("title") or self.folder.name)
        self.video = str(self.meta.get("video") or "")
        self.url = str(self.meta.get("url") or "")
        self.duration = float(self.meta.get("duration") or 0)
        self.ocr_w = int(self.meta.get("ocr_width") or 0)
        self.ocr_h = int(self.meta.get("ocr_height") or 0)
        self.starts: array = array("d")
        self.ends: array = array("d")
        self.texts: list[str] = []
        self.boxes: list = []
        self.intervals: set = set()
        self.signature = None
        self._nospace: list[str] | None = None

    def chunk_signature(self):
        sig = []
        try:
            sig.append(("meta", (self.folder / "meta.json").stat().st_mtime_ns))  # e.g. a moved video's new place
        except OSError:
            pass
        for index, (interval, path) in sorted(finished_chunks(self.folder).items()):
            try:
                sig.append((index, interval, path.stat().st_mtime_ns))
            except OSError:
                pass
        return tuple(sig)

    def load(self) -> "VideoIndex":
        self.signature = self.chunk_signature()
        rows = []
        for index, (interval, path) in sorted(finished_chunks(self.folder).items()):
            try:
                with path.open("r", encoding="utf-8") as handle:
                    header = json.loads(handle.readline() or "{}")
                    if int(header.get("v") or 0) > ENGINE_VERSION:
                        continue
                    if header.get("w"):
                        self.ocr_w, self.ocr_h = int(header["w"]), int(header["h"])
                    self.intervals.add(float(header.get("interval") or interval))
                    for line in handle:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        lines = row.get("l") or []
                        if lines:
                            rows.append((float(row["s"]), float(row["e"]), lines))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        rows.sort(key=lambda r: r[0])
        for start, end, lines in rows:
            self.starts.append(start)
            self.ends.append(end)
            self.texts.append("\n".join(str(line[0]).replace("\n", " ") for line in lines))
            flat = array("i")
            for line in lines:
                flat.extend([int(line[2]), int(line[3]), int(line[4]), int(line[5]),
                             int(line[6]) if len(line) > 6 else 0])
            self.boxes.append(flat)
        return self

    @property
    def interval(self) -> float:
        return min(self.intervals) if self.intervals else DEFAULT_INTERVAL

    def spaced(self, screen: int) -> str:
        """A screen's words, folded and separated by single spaces (made when needed,
        to keep memory low for long videos)."""
        return " " + " ".join(tokens(self.texts[screen])) + " "

    def nospace(self) -> list[str]:
        if self._nospace is None:
            self._nospace = ["".join(tokens(text)) for text in self.texts]
        return self._nospace

    def lines(self, screen: int) -> list[str]:
        return self.texts[screen].split("\n")

    def line_boxes(self, screen: int) -> list[tuple[int, int, int, int]]:
        flat = self.boxes[screen]
        return [tuple(flat[i:i + 4]) for i in range(0, len(flat), 5)]

    def line_blocks(self, screen: int) -> list[int]:
        flat = self.boxes[screen]
        return [flat[i + 4] for i in range(0, len(flat), 5)]

    def blocks(self, screen: int) -> list[list[int]]:
        """Line numbers of each block of a screen, in reading order."""
        groups: list[list[int]] = []
        last = None
        for number, block in enumerate(self.line_blocks(screen)):
            if block != last:
                groups.append([])
                last = block
            groups[-1].append(number)
        return groups


class IndexStore:
    """Every video read so far under an output folder; a video is loaded again
    only when its pieces changed."""

    def __init__(self):
        self.cache: dict[str, VideoIndex] = {}
        self.lock = threading.Lock()

    def load_all(self, out_root) -> list[VideoIndex]:
        root = index_root(out_root)
        found = []
        try:
            folders = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name.casefold())
        except OSError:
            folders = []
        with self.lock:
            for folder in folders:
                key = str(folder.resolve())
                cached = self.cache.get(key)
                if cached is not None and cached.signature == cached.chunk_signature():
                    found.append(cached)
                    continue
                index = VideoIndex(folder).load()
                if index.intervals:  # at least one finished piece
                    self.cache[key] = index
                    found.append(index)
        return found


def _term_pattern(term: str):
    words = tokens(term)
    chars = "".join(words)
    if not chars:
        return None, ""
    body = r" ?".join(re.escape(ch) for ch in chars)
    if chars[-1].isdigit():
        body += r"(?! ?[0-9])"   # a number ends there: "Lv 1" is not found in "Lv 12"
    if _is_cjk(chars):
        return re.compile(body), chars
    return re.compile(" " + body), chars   # starts at a word: "Vantage" is not found inside "Advantage"


def _fuzzy_cutoff(length: int) -> float:
    if length <= 5:
        return 100.0
    if length <= 8:
        return 88.0
    if length <= 14:
        return 85.0
    return 82.0


def _block_hits(index: VideoIndex, screen: int, pattern, chars: str, fuzzy: bool) -> list[tuple[list[int], list[int]]]:
    """(lines of the block, matched lines) for every block of a screen that holds the words."""
    lines = index.lines(screen)
    hits = []
    for block in index.blocks(screen):
        spaced_lines = [" " + " ".join(tokens(lines[n])) + " " for n in block]
        owners: list[int] = []
        spaced = ""
        for n, text in zip(block, spaced_lines):
            piece = text if not spaced else text[1:]
            spaced += piece
            owners.extend([n] * len(piece))
        match = pattern.search(spaced) if pattern is not None else None
        if match is not None:
            first, last = match.start() + (1 if spaced[match.start()] == " " else 0), max(match.start(), match.end() - 1)
            matched = sorted({owners[i] for i in range(first, min(last + 1, len(owners)))})
            hits.append((block, matched))
            continue
        if fuzzy:
            joined = spaced.replace(" ", "")
            if len(joined) < len(chars) * 0.6:
                continue
            try:
                from rapidfuzz import fuzz
                alignment = fuzz.partial_ratio_alignment(chars, joined, score_cutoff=_fuzzy_cutoff(len(chars)))
            except Exception:
                alignment = None
            if alignment is not None:
                nospace_owners = [owners[i] for i, ch in enumerate(spaced) if ch != " "]
                span = range(alignment.dest_start, min(max(alignment.dest_end, alignment.dest_start + 1),
                                                       len(nospace_owners)))
                hits.append((block, sorted({nospace_owners[i] for i in span}) or [block[0]]))
    return hits


class Result:
    """One search result: a block of text holding the words, and every moment
    (in any video) where that same block was on screen."""

    def __init__(self, term: str, index: VideoIndex, moment: tuple, block: list[int], matched: list[int],
                 context: str, score: float):
        self.term = term
        self.index = index
        self.moments = [(moment[0], moment[1], moment[2], index)]   # (start, end, screen, video)
        self.best = moment                                           # (start, end, screen)
        self.block = block
        self.matched = matched
        self.context = context
        self.score = score

    @property
    def time(self) -> float:
        start, end, _screen = self.best
        return start + max(0.0, end - start - self.index.interval) / 2.0

    @property
    def seen(self) -> int:
        return len(self.moments)

    @property
    def lines(self) -> list[str]:
        return self.index.lines(self.best[2])

    def boxes(self) -> list[tuple[int, int, int, int]]:
        all_boxes = self.index.line_boxes(self.best[2])
        return [all_boxes[i] for i in self.matched if i < len(all_boxes)]

    def block_box(self) -> tuple[int, int, int, int] | None:
        all_boxes = self.index.line_boxes(self.best[2])
        chosen = [all_boxes[i] for i in self.block if i < len(all_boxes)]
        if not chosen:
            return None
        return (min(b[0] for b in chosen), min(b[1] for b in chosen), max(b[2] for b in chosen),
                max(b[3] for b in chosen))

    def other_times(self) -> list[tuple[float, VideoIndex]]:
        return sorted(((m[0], m[3]) for m in self.moments), key=lambda x: (x[1].title.casefold(), x[0]))


def join_block(texts: list[str]) -> str:
    """A block's lines as one piece of text: wrapped sentences joined with
    spaces, lists of short names with dots."""
    texts = [t for t in texts if t]
    if not texts:
        return ""
    per_line = sum(len(tokens(t)) for t in texts) / len(texts)
    return (" " if per_line > 3 else "  ·  ").join(texts)


def _window(block: list[int], matched: list[int]) -> list[int]:
    """The lines that tell what was found: from the words to three lines after
    them, within the same block (a help box's description, a list's next items)."""
    if not matched:
        return block[:4]
    first, last = block.index(matched[0]) if matched[0] in block else 0, matched[-1]
    end = (block.index(last) if last in block else first) + 4
    return block[first:end]


def _relevance(lines: list[str], window: list[int], matched: list[int], block: list[int]) -> float:
    """Help boxes and descriptions first: the words start a box and text
    follows them; lists of short names last."""
    after = [n for n in window if n > (matched[-1] if matched else -1)]
    score = min(4.0, sum(len(tokens(lines[n])) for n in after) / 4.0)
    if matched and matched[0] == block[0]:
        score += 3.0
    per_line = sum(len(tokens(lines[n])) for n in window) / max(1, len(window))
    if len(window) >= 3 and per_line <= 2.5:
        score -= 2.0
    return score


def search(indexes: list[VideoIndex], terms: list[str], fuzzy: bool = False, combine: bool = True,
           stop_event=None) -> tuple[list[Result], list[str]]:
    results: list[Result] = []
    notes: list[str] = []
    use_fuzzy = fuzzy and fuzzy_available()
    if fuzzy and not use_fuzzy:
        notes.append("Similar spellings need rapidfuzz, which is not installed yet; exact matches are shown.")
    seen_terms = set()
    for term in terms:
        term = term.strip()
        if not term or term.casefold() in seen_terms:
            continue
        seen_terms.add(term.casefold())
        pattern, chars = _term_pattern(term)
        if not chars:
            continue
        term_fuzzy = use_fuzzy and len(chars) > 5
        term_results: list[Result] = []
        for index in indexes:
            if stop_event is not None and stop_event.is_set():
                return results, notes
            nospace = index.nospace()
            if term_fuzzy:
                from rapidfuzz import fuzz, process
                candidates = sorted(number for _c, _s, number in process.extract(
                    chars, nospace, scorer=fuzz.partial_ratio, score_cutoff=_fuzzy_cutoff(len(chars)), limit=None))
            else:
                candidates = [n for n, text in enumerate(nospace) if chars in text and pattern.search(index.spaced(n))]
            # One moment per piece of text; the same text in the same place again within a
            # few seconds (or the same text still being written out) continues that moment.
            open_moments: list = []
            for number in candidates:
                lines = index.lines(number)
                boxes = index.line_boxes(number)
                start, end = index.starts[number], index.ends[number]
                open_moments = [m for m in open_moments if start - m["result"].moments[-1][1] <= MERGE_GAP]
                for block, matched in _block_hits(index, number, pattern, chars, term_fuzzy):
                    window = _window(block, matched)
                    text = [lines[n] for n in window]
                    signature = "".join(tokens(" ".join(text)))
                    if not signature:
                        continue
                    x0, y0, _x1, y1 = boxes[window[0]] if window[0] < len(boxes) else (0, 0, 0, 1)
                    height = max(4, y1 - y0)
                    joined = None
                    for moment in open_moments:
                        same_place = abs(moment["x"] - x0) < 3 * height and abs(moment["y"] - y0) < 1.5 * height
                        same_text = (moment["sig"] == signature or signature.startswith(moment["sig"])
                                     or moment["sig"].startswith(signature))
                        if same_place and same_text:
                            joined = moment
                            break
                    if joined is not None:
                        result = joined["result"]
                        m_start, m_end, m_screen, m_index = result.moments[-1]
                        result.moments[-1] = (m_start, max(m_end, end), m_screen, m_index)
                        if len(signature) > len(joined["sig"]) or (len(signature) == len(joined["sig"])
                                                                    and end - start > result.best[1] - result.best[0]):
                            result.best = (start, end, number)
                            result.block, result.matched = window, matched
                            result.context = join_block(text)
                            result.score = _relevance(lines, window, matched, block)
                            joined["sig"] = signature
                        continue
                    result = Result(term, index, (start, end, number), window, matched, join_block(text),
                                    _relevance(lines, window, matched, block))
                    open_moments.append({"sig": signature, "x": x0, "y": y0, "result": result})
                    term_results.append(result)
        if combine:
            groups: dict = {}
            order = []
            for result in term_results:
                signature = "".join(tokens(result.context))
                keep = groups.get(signature)
                if keep is None:
                    groups[signature] = result
                    order.append(signature)
                    continue
                keep.moments.extend(result.moments)
                if result.best[1] - result.best[0] > keep.best[1] - keep.best[0]:
                    keep.best, keep.index, keep.block, keep.matched = result.best, result.index, result.block, result.matched
            term_results = [groups[s] for s in order]
        term_results.sort(key=lambda r: (-r.score, r.index.title.casefold(), r.moments[0][0]))
        if len(term_results) > MAX_RESULTS_PER_SEARCH:
            notes.append(f"'{term}' was found in {len(term_results):,} places; the best {MAX_RESULTS_PER_SEARCH:,} "
                         "are listed. Add more words to narrow it down.")
            term_results = term_results[:MAX_RESULTS_PER_SEARCH]
        if not term_results:
            notes.append(f"Nothing found for '{term}'.")
        results.extend(term_results)
    return results, notes


# --------------------------------------------------------------------------- pictures

def grab_frame(ffmpeg: str, video: str, seconds: float, max_side: int | None = None, timeout: float = 180) -> bytes:
    """One picture from the video as PNG bytes (exact time, full size unless max_side)."""
    vf = []
    if max_side:
        vf = ["-vf", f"scale='if(gte(iw,ih),min({max_side},iw),-2)':'if(gte(iw,ih),-2,min({max_side},ih))'"]
    result = run_cmd([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{max(0.0, seconds):.3f}",
                      "-i", str(video), "-map", "0:V:0", "-frames:v", "1", *vf, "-f", "image2pipe", "-c:v", "png",
                      "pipe:1"], timeout=timeout, binary=True)
    if result.returncode != 0 or len(result.stdout or b"") < 100:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError("could not take the picture" + (f": {detail.splitlines()[-1][:200]}" if detail else "."))
    return result.stdout


# --------------------------------------------------------------------------- saving results

PATH_LIMIT = 250            # file paths stay under Windows' classic 260-character limit
PDF_MAX_BYTES = 24_000_000  # one "for Claude" PDF stays under Claude's 30 MB upload limit
PDF_IMAGE_SIDE = 1280       # pictures in the PDF (the PNG screenshots stay full size)


def _win_len(text: str) -> int:
    return len(str(text).encode("utf-16-le")) // 2  # Windows counts UTF-16 units


def _cut(text: str, room: int) -> str:
    """text shortened to at most room characters (as Windows counts them)."""
    text = str(text)
    room = max(1, int(room))
    while text and _win_len(text) > room:
        text = text[:-1]
    return text.rstrip(" .-_") or text[:1]


def _results_label(terms: list[str], room: int = 40) -> str:
    more = f" (+{len(terms) - 1} more)" if len(terms) > 1 else ""
    first = safe_name(terms[0], fallback="search", max_len=40) if terms else "search"
    return _cut(first, max(6, room - len(more))) + more


def _shot_name(position: int, result: "Result", room: int) -> str:
    """'001 - search - video - 1h02m03s.png', shortened (video title first) to fit."""
    head, tail = f"{position + 1:03d} - ", f" - {file_stamp(result.time)}.png"
    term = safe_name(result.term, max_len=30)
    title = safe_name(result.index.title, max_len=40)
    middle_room = room - len(head) - len(tail)
    middle = f"{term} - {title}"
    if _win_len(middle) > middle_room:
        title_room = middle_room - _win_len(term) - 3
        middle = f"{term} - {_cut(title, title_room)}" if title_room >= 6 else _cut(term, max(4, middle_room))
    return head + middle + tail


def save_results(results: list[Result], terms: list[str], out_root, ffmpeg: str, emit=None,
                 stop_event=None) -> tuple[Path, dict]:
    """Full-size screenshots, results.txt and a PDF for Claude. Returns the folder
    and {"saved", "total", "failed", "stopped"}. Stopping keeps the screenshots
    taken so far and still writes results.txt and the PDF for them."""
    from concurrent.futures import ThreadPoolExecutor
    emit = emit or (lambda *_a: None)
    folder_base = find_root(out_root) / RESULTS_FOLDER
    folder_base.mkdir(parents=True, exist_ok=True)
    stamp = " - " + time.strftime("%Y-%m-%d %H-%M")
    # Leave about 70 characters for "screenshots\<picture name>" below the limit.
    label_room = PATH_LIMIT - _win_len(str(folder_base)) - 1 - len(stamp) - len(" (99)") - len("\\screenshots\\") - 70
    label = _results_label(terms, min(40, max(10, label_room))) + stamp
    folder = folder_base / label
    number = 2
    while folder.exists():
        folder = folder_base / f"{label} ({number})"
        number += 1
    shots = folder / "screenshots"
    shots.mkdir(parents=True)
    name_room = max(30, PATH_LIMIT - _win_len(str(shots)) - 1)
    names: list[str | None] = [None] * len(results)
    problems: list[str] = []
    done = [0]
    errors = [0]
    lock = threading.Lock()
    usable = [i for i, r in enumerate(results) if Path(r.index.video).is_file()]

    def one(position: int) -> None:
        if stop_event is not None and stop_event.is_set():
            return
        result = results[position]
        name = _shot_name(position, result, name_room)
        try:
            data = grab_frame(ffmpeg, result.index.video, result.time)
            (shots / name).write_bytes(data)
            names[position] = name
        except Exception as exc:
            with lock:
                errors[0] += 1
                problems.append(f"{result.term} at {clock(result.time, True)} in {result.index.title}: {exc}")
        with lock:
            done[0] += 1
            emit("progress", 80.0 * done[0] / max(1, len(usable)))
            emit("status", f"Saving screenshots: {done[0]:,} of {len(usable):,}…")

    missing = sorted({r.index.title for r in results if not Path(r.index.video).is_file()})
    missing_results = len(results) - len(usable)
    if missing:
        problems.append("Video file not found (moved or renamed?): " + ", ".join(missing)
                        + ". Add it again from its new place in Download or Search in Video; it is not read again.")
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="vsc-find-shot") as pool:
        list(pool.map(one, usable))
    stopped = stop_event is not None and stop_event.is_set()
    asked = len(results)
    if stopped:
        kept = [i for i, name in enumerate(names) if name]
        problems.insert(0, f"Saving was stopped: {len(kept):,} of {len(results):,} results were saved.")
        results, names = [results[i] for i in kept], [names[i] for i in kept]
    emit("status", "Writing results.txt…")
    _write_results_txt(folder / "results.txt", results, names, terms, problems)
    emit("progress", 85.0)
    try:
        emit("status", "Making the PDF for Claude…")
        _write_results_pdf(folder, results, names, terms, emit)
    except ImportError:
        problems.append("The PDF needs fpdf2 and Pillow (installed by the launcher).")
    if problems:
        (folder / "problems.txt").write_text("\n".join(problems) + "\n", encoding="utf-8")
    emit("progress", 100.0)
    saved = sum(1 for name in names if name)
    return folder, {"saved": saved, "total": asked, "failed": errors[0] + missing_results, "stopped": stopped}


def _times_text(result: Result, limit: int = 40) -> str:
    by_video: dict = {}
    for when, index in result.other_times():
        by_video.setdefault(index, []).append(when)
    parts = []
    shown = 0
    for index, times in by_video.items():
        long_video = index.duration >= 3600
        stamps = []
        for when in times:
            if shown >= limit:
                break
            stamps.append(clock(when, long_video))
            shown += 1
        if stamps:
            parts.append((f"{index.title}: " if len(by_video) > 1 else "") + ", ".join(stamps))
    more = result.seen - shown
    return "; ".join(parts) + (f" and {more} more" if more > 0 else "")


def _screen_blocks(result: Result) -> list[list[str]]:
    lines = result.lines
    return [[lines[n] for n in block if n < len(lines)] for block in result.index.blocks(result.best[2])]


def _write_results_txt(path: Path, results: list[Result], names: list, terms: list[str], problems: list[str]) -> None:
    lines = ["ON-SCREEN SEARCH RESULTS", "",
             "Searched for: " + "; ".join(terms), f"Results: {len(results):,}", "",
             "How to use this file: each result is a piece of text that holds the searched words, as it was "
             "shown in a video: the time, a link to that moment when the video is on YouTube, its screenshot in "
             "the 'screenshots' folder, the text that holds the words, every other time the same text was shown, "
             "and all the other text on that screen. The text was read from the pictures automatically, so check "
             "unusual words against the screenshot.", ""]
    for number, (result, name) in enumerate(zip(results, names), 1):
        long_video = result.index.duration >= 3600
        lines.append(f"=== {number}. {result.term} — {result.index.title} — {clock(result.time, long_video)}")
        link = time_link(result.index.url, result.time)
        if link:
            lines.append(f"Link: {link}")
        lines.append(f"Screenshot: screenshots/{name}" if name else "Screenshot: (could not be saved)")
        if result.seen > 1:
            lines.append(f"Shown {result.seen} times: {_times_text(result)}")
        lines.append("Text with the searched words:")
        lines.append("    " + result.context)
        others = [join_block(block) for block in _screen_blocks(result)]
        others = [text for text in others if text and text != result.context]
        if others:
            lines.append("Other text on this screen:")
            lines += ["    " + text for text in others]
        lines.append("")
    if problems:
        lines += ["PROBLEMS", *problems]
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _write_results_pdf(folder: Path, results: list[Result], names: list, terms: list[str], emit) -> None:
    """One page per result: the screenshot (as a smaller JPEG, so the PDF can be
    uploaded) beside the text read from it. Split into parts of at most 90 pages
    and about 24 MB."""
    import ai_pack
    from io import BytesIO
    from PIL import Image
    usable = [(r, n) for r, n in zip(results, names) if n]
    if not usable:
        return
    label = _results_label(terms)
    page_w, page_h, margin = 960.0, 540.0, 18.0
    characters = set(" ".join(terms))
    for result, _name in usable:
        characters.update(result.index.title)
        for line in result.lines:
            characters.update(line)
    sample = "".join(sorted(characters))  # every character used, so the right fonts are chosen
    parts: list[Path] = []
    state = {"doc": None, "bytes": 0, "pages": 0}

    def finish() -> None:
        if state["doc"] is not None and state["pages"]:
            temp = folder / f"part {len(parts) + 1}.pdf.tmp"
            state["doc"].pdf.output(str(temp))
            parts.append(temp)
        state.update(doc=None, bytes=0, pages=0)

    for number, (result, name) in enumerate(usable, 1):
        with Image.open(folder / "screenshots" / name) as image:
            picture = image.convert("RGB")
        picture.thumbnail((PDF_IMAGE_SIDE, PDF_IMAGE_SIDE))
        data = BytesIO()
        picture.save(data, "JPEG", quality=85, optimize=True)
        jpeg = data.getvalue()
        if state["doc"] is not None and (state["pages"] >= PDF_RESULTS_PER_FILE
                                         or state["bytes"] + len(jpeg) + 30_000 > PDF_MAX_BYTES):
            finish()
        if state["doc"] is None:
            state["doc"] = ai_pack._PDF(sample, f"Search results: {label}")
        doc = state["doc"]
        pdf = doc.pdf
        pdf.add_page()
        long_video = result.index.duration >= 3600
        head = f"{number}. {result.term}  ·  {result.index.title}  ·  {clock(result.time, long_video)}"
        if result.seen > 1:
            head += f"  ·  seen {result.seen} times"
        doc.write_lines(margin, margin - 4, page_w - 2 * margin, doc.lines(page_w - 2 * margin, head, 11, True)[:2],
                        11, bold=True)
        iw, ih = picture.size
        text_w = 250.0
        area_w, area_h = page_w - 3 * margin - text_w, page_h - margin - 46
        scale = min(area_w / iw, area_h / ih)
        w, h = iw * scale, ih * scale
        link = time_link(result.index.url, result.time) or ""
        pdf.image(BytesIO(jpeg), x=margin, y=40, w=w, h=h, link=link)
        tx = margin * 2 + w
        y = 40.0
        column = page_w - tx - margin
        y = doc.write_lines(tx, y, column, ["Text with the searched words"], 9, bold=True)
        y = doc.write_lines(tx, y + 1, column, doc.lines(column, result.context, 8.5, True)[:14], 8.5, bold=True) + 6
        if result.seen > 1:
            y = doc.write_lines(tx, y, column, doc.lines(column, f"Shown {result.seen} times: "
                                                         + _times_text(result, 12), 7.5)[:5], 7.5) + 6
        others = [join_block(block) for block in _screen_blocks(result)]
        others = [text for text in others if text and text != result.context]
        if others:
            y = doc.write_lines(tx, y, column, ["Other text on this screen"], 8, bold=True)
            body = []
            for text in others:
                body += doc.lines(column, text, 7)
            room = int((page_h - margin - y) // (7 * 1.22))
            if len(body) > room:
                body = body[:max(1, room - 1)] + ["…"]
            doc.write_lines(tx, y + 1, column, body, 7, color=(70, 70, 70))
        state["bytes"] += len(jpeg) + 30_000
        state["pages"] += 1
        emit("progress", 85.0 + 14.0 * number / len(usable))
    finish()
    room = PATH_LIMIT - _win_len(str(folder)) - 1
    for number, temp in enumerate(parts, 1):
        suffix = " - for Claude.pdf" if len(parts) == 1 else f" - for Claude - part {number} of {len(parts)}.pdf"
        os.replace(temp, folder / (_cut(label, max(8, room - len(suffix))) + suffix))


def export_text_for_ai(indexes: list[VideoIndex], out_root) -> list[Path]:
    """Every video's on-screen text as plain text files an AI can read, in a new
    dated folder each time (so an export never mixes with an older, shorter one)."""
    base_folder = find_root(out_root) / TEXT_FOLDER
    label = time.strftime("%Y-%m-%d %H-%M") + " - " + plural(len(indexes), "video")
    folder = base_folder / label
    number = 2
    while folder.exists():
        folder = base_folder / f"{label} ({number})"
        number += 1
    folder.mkdir(parents=True)
    written: list[Path] = []
    used: set = set()
    for index in indexes:
        long_video = index.duration >= 3600
        header = [f"ON-SCREEN TEXT — {index.title}",
                  f"Video: {index.url or index.video}",
                  f"Length: {clock(index.duration, long_video)} · read every {index.interval:g} s · "
                  f"{plural(len(index.texts), 'screen')} with text",
                  "Each line is one screen: [time on screen] then its text, with ' | ' between separate pieces of "
                  "text (a menu, a help box, a dialogue box...). Read automatically from the pictures, so check "
                  "unusual words against a screenshot.", ""]
        body = []
        for number, text in enumerate(index.texts):
            if len(tokens(text)) < 2:
                continue
            start, end = index.starts[number], index.ends[number]
            lines = text.split("\n")
            pieces = [join_block([lines[n] for n in block if n < len(lines)]) for block in index.blocks(number)]
            body.append(f"[{clock(start, long_video)}–{clock(end, long_video)}] " + " | ".join(p for p in pieces if p))
        parts: list[list[str]] = [[]]
        size = 0
        for line in body:
            if size + len(line) > TEXT_PART_CHARS and parts[-1]:
                parts.append([])
                size = 0
            parts[-1].append(line)
            size += len(line) + 1
        base = safe_name(index.title, max_len=60)
        if base.casefold() in used:  # two videos with the same title
            base = safe_name(f"{index.title[:46]} [{index.meta.get('key') or len(used)}]", max_len=60)
        used.add(base.casefold())
        for number, part in enumerate(parts, 1):
            suffix = (" - on-screen text" + ("" if len(parts) == 1 else f" - part {number} of {len(parts)}")
                      + ".txt")
            room = PATH_LIMIT - _win_len(str(folder)) - 1 - len(suffix)
            path = folder / (_cut(base, max(8, room)) + suffix)
            note = [] if len(parts) == 1 else [f"Part {number} of {len(parts)}.", ""]
            path.write_text("\n".join(header + note + part) + "\n", encoding="utf-8")
            written.append(path)
    return written


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--worker":
        raise SystemExit(worker_main())
    print("This file is part of Video Screenshot Compiler; start the program with its launcher.")
