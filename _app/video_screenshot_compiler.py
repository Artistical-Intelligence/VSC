from __future__ import annotations

import copy
import csv
import hashlib
import html
import json
import math
import os
import platform
import queue
import re
import shutil
import subprocess
import tempfile
import signal
import sys
import threading
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlparse

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from batch_support import (parse_urls, validate_options, new_queue_item, save_queue_project,
                           load_queue_project, assemble_shared_project, is_playlist_url,
                           playlist_entry_url, UNAVAILABLE_PLAYLIST_TITLES)
from capture_schedules import (normalize_schedules, count_captures, schedules_label,
                               optimize_schedule)
from zip_parts import (DEFAULT_SPLIT, SPLIT_UNITS, Entry as ZipEntry, limit_text as zip_limit_text, human_bytes,
                       normalize_split, package_folder, split_label, unused_output_name)

from download_benchmark import (
    CONNECTION_COUNTS as BENCHMARK_CONNECTION_COUNTS,
    METHOD_LABELS as BENCHMARK_METHOD_LABELS,
    connection_count as validate_connection_count, benchmark_plan,
    format_identity as benchmark_format_identity, locked_metadata,
    sha256_file, assess_benchmark, rate_text as benchmark_rate,
    row_values as benchmark_row_values, write_report as write_benchmark_report,
)
import ai_pack
import screen_text

APP_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = Path(__file__).resolve().parent
APP_BUILD = "2026.12.31.1"
DEFAULT_OUTPUT = APP_ROOT / "Local output"
VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts"}
SETTINGS_FILE = APP_DIR / "settings.json"
PERFORMANCE_FILE = APP_DIR / "performance_history.json"
PERFORMANCE_LOCK = threading.RLock()
WORKER_OPTIONS = ("Auto", "1", "2", "3", "4", "5", "6", "7", "8")
AUTO_WORKER_FALLBACK = 5
ZIP_COPY_BUFFER = 1024 * 1024
LOG_LOCK = threading.Lock()
CAPTURE_PROCESS_LOCK = threading.RLock()
ACTIVE_CAPTURE_PROCESSES = set()


def _register_capture_process(proc: subprocess.Popen) -> None:
    with CAPTURE_PROCESS_LOCK:
        ACTIVE_CAPTURE_PROCESSES.add(proc)


def _unregister_capture_process(proc: subprocess.Popen) -> None:
    with CAPTURE_PROCESS_LOCK:
        ACTIVE_CAPTURE_PROCESSES.discard(proc)


def _stop_active_capture_processes() -> None:
    with CAPTURE_PROCESS_LOCK:
        processes = list(ACTIVE_CAPTURE_PROCESSES)
    for proc in processes:
        _stop_process_tree(proc)


# Download acceleration. yt-dlp normally downloads one DASH/HLS fragment at a
# time. A moderately high fragment count is a large win on fast connections,
# while YouTube HTTP chunking can also work around per-connection throttling.
# Both are native yt-dlp features, so no external downloader is required and
# normal yt-dlp progress/ETA reporting remains available to the UI.
DOWNLOAD_CONCURRENT_FRAGMENTS = 32
DOWNLOAD_HTTP_CHUNK_SIZE = "10M"
ARIA2_CONNECTIONS = 16
ARIA2_MIN_SPLIT_SIZE = "1M"
ARIA2_DISK_CACHE = "64M"
BATCH_SCAN_WORKERS = 4
BENCHMARK_HEIGHT = 720
DOWNLOAD_METHOD_VSC = "vsc_aria2"
DOWNLOAD_METHOD_OMM = "omm_style"

# Keep the program's private yt-dlp runtime deterministic. yt-dlp otherwise
# imports every plugin found in user/system plugin folders, including stale
# BGUtil installs that probe localhost:4416. The bundled yt-dlp-ejs package and
# private Deno runtime are normal dependencies, not yt-dlp plugins, so modern
# YouTube challenge solving remains enabled.
os.environ["YTDLP_NO_PLUGINS"] = "1"


def normalize_worker_setting(value: object) -> str:
    text = str(value or "Auto").strip()
    if text.lower() == "auto":
        return "Auto"
    if text in WORKER_OPTIONS[1:]:
        return text
    return "Auto"


def schedule_entry_value(value: object) -> str:
    number = float(value)
    return str(int(number)) if number.is_integer() else str(number)


def load_settings() -> dict:
    settings = {"parallel_workers": "Auto", "auto_optimize_schedules": True,
                "optimize_mode": "Best spacing + interval", "zip_split": dict(DEFAULT_SPLIT),
                "ai_pack": ai_pack.normalize_options(), "find": screen_text.normalize_options()}
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            settings["parallel_workers"] = normalize_worker_setting(raw.get("parallel_workers"))
            if isinstance(raw.get("auto_optimize_schedules"), bool):
                settings["auto_optimize_schedules"] = raw["auto_optimize_schedules"]
            if raw.get("optimize_mode") in {"Best spacing + interval", "Keep interval, adjust offset"}:
                settings["optimize_mode"] = raw["optimize_mode"]
            if raw.get("schedules"):
                settings["schedules"] = normalize_schedules(raw["schedules"])
            settings["zip_split"] = normalize_split(raw.get("zip_split"))
            if raw.get("download_quality") in DOWNLOAD_QUALITIES:
                settings["download_quality"] = raw["download_quality"]
            settings["ai_pack"] = ai_pack.normalize_options(raw.get("ai_pack"))
            settings["find"] = screen_text.normalize_options(raw.get("find"))
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"Warning: could not read settings: {exc}")
    return settings


def save_settings(settings: dict) -> None:
    payload = {
        "parallel_workers": normalize_worker_setting(settings.get("parallel_workers")),
        "auto_optimize_schedules": bool(settings.get("auto_optimize_schedules", True)),
        "optimize_mode": settings.get("optimize_mode", "Best spacing + interval"),
        "zip_split": normalize_split(settings.get("zip_split")),
        "download_quality": settings.get("download_quality", "Highest available"),
        "ai_pack": ai_pack.normalize_options(settings.get("ai_pack")),
        "find": screen_text.normalize_options(settings.get("find")),
    }
    if settings.get("schedules"):
        payload["schedules"] = settings["schedules"]
    try:
        tmp = SETTINGS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(SETTINGS_FILE)
    except Exception as exc:
        log(f"Warning: could not save settings: {exc}")

def log(msg=""):
    with LOG_LOCK:
        print(msg, flush=True)


def safe_name(value: str, fallback="video", max_len: int = 72) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        return fallback
    value = value[:max_len].rstrip(" .") or fallback
    if value.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        value = "_" + value
    return value


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    base = path
    n = 2
    while True:
        candidate = base.with_name(f"{base.name} ({n})")
        if not candidate.exists():
            return candidate
        n += 1


def format_time(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}-{m:02d}-{s:02d}"


def human_size(num_bytes: int | float) -> str:
    size = float(num_bytes or 0)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def detected_cpu_count() -> tuple[int, bool]:
    try:
        value = int(os.cpu_count() or 0)
    except Exception:
        value = 0
    if value > 0:
        return value, True
    return AUTO_WORKER_FALLBACK, False


def auto_worker_count(cpu_count: int | None = None) -> int:
    if cpu_count is None:
        cpu_count, _ = detected_cpu_count()
    cpu_count = max(1, int(cpu_count))
    if cpu_count == 1:
        return 1
    if cpu_count == 2:
        return 2
    if cpu_count == 3:
        return 3
    if cpu_count == 4:
        return 4
    if cpu_count <= 8:
        return 5
    if cpu_count <= 12:
        return 6
    return 8


def resolve_worker_count(setting: str, task_count: int, cpu_count: int | None = None) -> int:
    setting = normalize_worker_setting(setting)
    if setting == "Auto":
        requested = auto_worker_count(cpu_count)
    else:
        requested = int(setting)
    return max(1, min(max(1, int(task_count)), requested))


def parallel_thread_plan(workers: int, cpu_count: int | None = None) -> tuple[int, int]:
    """Divide FFmpeg's decode/encode threads across parallel processes.

    Each process always gets one JPEG encoder thread. Decoder threads share the
    remaining logical CPU budget instead of every FFmpeg process independently
    auto-spawning a full decoder pool.
    """
    if cpu_count is None:
        cpu_count, _ = detected_cpu_count()
    workers = max(1, int(workers))
    cpu_count = max(1, int(cpu_count))
    decoder_threads = max(1, min(8, (cpu_count // workers) - 1))
    encoder_threads = 1
    return decoder_threads, encoder_threads


def sequential_thread_plan(cpu_count: int | None = None) -> tuple[int, int]:
    if cpu_count is None:
        cpu_count, _ = detected_cpu_count()
    # A single pass benefits from giving the video decoder the available CPU
    # pool while keeping the relatively light JPEG encoder at one thread.
    return max(1, min(16, int(cpu_count))), 1


def zip_write_file_fast(
    archive: zipfile.ZipFile,
    source: Path,
    arcname: str,
    compress_type: int,
    compresslevel: int | None = None,
) -> None:
    """Write a ZIP member using a much larger copy buffer than zipfile.write."""
    info = zipfile.ZipInfo.from_file(source, arcname, strict_timestamps=True)
    info.compress_type = compress_type
    if compresslevel is not None:
        if hasattr(info, "compress_level"):
            info.compress_level = compresslevel
        else:
            # Python 3.10-3.12 expose the same value under its older private
            # name. The launcher can legitimately use those Python versions.
            info._compresslevel = compresslevel
    force_zip64 = source.stat().st_size >= 2**31
    with source.open("rb") as src, archive.open(info, "w", force_zip64=force_zip64) as dst:
        shutil.copyfileobj(src, dst, ZIP_COPY_BUFFER)



def is_youtube_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com"} or host.endswith(".youtube.com")


def find_ffmpeg() -> str:
    bundled = APP_DIR / "tools" / "ffmpeg.exe"
    if os.name == "nt" and bundled.is_file():
        return str(bundled)
    env_ff = os.environ.get("FFMPEG_EXE")
    if env_ff and Path(env_ff).is_file():
        return env_ff
    p = shutil.which("ffmpeg")
    if p:
        return p
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if local.exists():
        matches = sorted(local.glob("Gyan.FFmpeg_*/*/bin/ffmpeg.exe"), key=lambda x: x.stat().st_mtime, reverse=True)
        if matches:
            return str(matches[0])
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    raise RuntimeError("FFmpeg was not found. Re-run the launcher so its private dependencies can be repaired.")


def find_ffprobe(ffmpeg: str | None = None) -> str:
    bundled = APP_DIR / "tools" / "ffprobe.exe"
    if os.name == "nt" and bundled.is_file():
        return str(bundled)
    env_fp = os.environ.get("FFPROBE_EXE")
    if env_fp and Path(env_fp).is_file():
        return env_fp
    p = shutil.which("ffprobe")
    if p:
        return p
    if ffmpeg:
        sibling = Path(ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.is_file():
            return str(sibling)
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
    if local.exists():
        matches = sorted(local.glob("Gyan.FFmpeg_*/*/bin/ffprobe.exe"), key=lambda x: x.stat().st_mtime, reverse=True)
        if matches:
            return str(matches[0])
    raise RuntimeError("ffprobe was not found. Re-run the launcher so its private dependencies can be repaired.")


def ytdlp_cmd() -> list[str]:
    exe = APP_DIR / ".venv" / "Scripts" / "yt-dlp.exe"
    if exe.is_file() and not os.getenv("VSC_PORTABLE"):
        return [str(exe)]
    return [sys.executable, "-m", "yt_dlp"]


def find_deno() -> str | None:
    private = APP_DIR / "tools" / ("deno.exe" if os.name == "nt" else "deno")
    if private.is_file():
        return str(private)
    return shutil.which("deno")


def browser_candidates() -> list[str]:
    result = []
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    roaming = Path(os.environ.get("APPDATA", ""))
    if (roaming / "Mozilla/Firefox/Profiles").exists():
        result.append("firefox")
    if (local / "Google/Chrome/User Data").exists():
        result.append("chrome")
    if (local / "Microsoft/Edge/User Data").exists():
        result.append("edge")
    if (local / "BraveSoftware/Brave-Browser/User Data").exists():
        result.append("brave")
    return result


def run_capture(cmd: list[str], label: str | None = None, *, stop_event=None) -> subprocess.CompletedProcess:
    if label:
        log(label)
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                  encoding="utf-8", errors="replace",
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if stop_event is None:
        return subprocess.run(cmd, **kwargs)
    if stop_event.is_set():
        raise InterruptedError("Download stopped by user.")
    proc = subprocess.Popen(cmd, start_new_session=os.name != "nt", **kwargs)
    try:
        while True:
            if stop_event.is_set():
                raise InterruptedError("Download stopped by user.")
            try:
                stdout, stderr = proc.communicate(timeout=0.20)
                if stop_event.is_set():
                    raise InterruptedError("Download stopped by user.")
                return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if proc.poll() is None:
            _stop_process_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def ensure_ai_libraries(emit=None) -> None:
    """Pillow and fpdf2 make the AI pack's pictures and PDFs. The launcher
    installs them; if they are still missing, install them once here."""
    import importlib

    def available() -> bool:
        try:
            for name in ("PIL", "fpdf", "fontTools"):
                importlib.import_module(name)
            return True
        except ImportError:
            return False

    if available():
        return
    if emit is not None:
        emit("status", "Installing picture and PDF support for AI packs (one time)…")
    log("Installing Pillow and fpdf2 into the private runtime for AI packs…")
    result = run_capture([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet",
                          "--upgrade", "Pillow", "fpdf2"])
    run_capture([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet",
                 "uharfbuzz"])  # optional text shaping; packs work without it
    importlib.invalidate_caches()
    if not available():
        detail = (result.stderr or result.stdout or "").strip()[-300:]
        raise RuntimeError("Could not install Pillow and fpdf2 for AI packs. Close the program and run the "
                           "launcher again." + (f" pip: {detail}" if detail else ""))


_FIND_LIBRARIES_OK = False
FIND_SAVE_BEST = 3  # "Find and save" keeps this many results per search line


def ensure_find_libraries(emit=None) -> None:
    """The text reader for Step 4 (RapidOCR on ONNX Runtime; the DirectML build on
    Windows so the graphics card can help). The launcher installs it; if it is
    still missing, or present but broken (an install that was cut short), it is
    installed or repaired here, once."""
    global _FIND_LIBRARIES_OK
    import importlib
    import importlib.metadata
    import importlib.util

    if _FIND_LIBRARIES_OK:
        return

    def works() -> tuple[bool, str]:
        result = run_capture([sys.executable, "-c", "import onnxruntime as ort; ort.disable_telemetry_events(); import numpy, cv2, rapidocr"])
        return result.returncode == 0, (result.stderr or result.stdout or "").strip()[-300:]

    def installed(name: str) -> bool:
        try:
            importlib.metadata.distribution(name)
            return True
        except Exception:
            return False

    runtime_note = ("The text reader needs Microsoft's Visual C++ Redistributable (x64), which most PCs already "
                    "have. Install it from Microsoft (search for \"vc_redist.x64.exe\"), then click Read again.")
    missing = screen_text.missing_modules()
    if not missing:
        ok, problem = works()
        if ok:
            _FIND_LIBRARIES_OK = True
            return
        if "DLL load failed" in problem:
            raise RuntimeError(f"{runtime_note} ({problem.splitlines()[-1][:160]})")
    repair = not missing
    if emit is not None:
        emit("status", "Repairing the text reader for Find on Screen (one time, about 120 MB)…" if repair else
             "Installing the text reader for Find on Screen (one time, about 120 MB)…")
    log(("Repairing" if repair else "Installing") + " the Step 4 text reader (RapidOCR, ONNX Runtime) in the private runtime…")

    def pip(*packages):
        return run_capture([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--quiet",
                            "--only-binary=:all:", "--retries", "2", "--timeout", "30",
                            *(["--force-reinstall"] if repair else []), *packages])

    detail = ""
    importlib.invalidate_caches()
    directml = os.name == "nt" and (installed("onnxruntime-directml") or not installed("onnxruntime"))
    if repair or importlib.util.find_spec("onnxruntime") is None:
        result = pip("onnxruntime-directml" if directml else "onnxruntime")
        importlib.invalidate_caches()
        if result.returncode != 0 and directml and not repair and importlib.util.find_spec("onnxruntime") is None:
            result = pip("onnxruntime")  # no DirectML build for this PC: the processor-only build
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[-300:]
    result = pip(screen_text.OCR_PACKAGE, "rapidfuzz")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-300:]
    importlib.invalidate_caches()
    ok, problem = works()
    if ok:
        _FIND_LIBRARIES_OK = True
        return
    if "DLL load failed" in problem:
        raise RuntimeError(f"{runtime_note} ({problem.splitlines()[-1][:160]})")
    if "No matching distribution" in detail or "from versions: none" in detail:
        raise RuntimeError(f"The text reader is not available for this PC's Python ({platform.python_version()}, "
                           f"{platform.machine() or 'unknown'}). Find on Screen needs 64-bit Windows on an Intel or "
                           "AMD processor (x64) with Python 3.10 to 3.14.")
    raise RuntimeError("Could not install the text reader. Check the internet connection, then click Read again."
                       + (f" pip: {detail}" if detail else (f" Python: {problem}" if problem else "")))


def base_ytdlp_args() -> list[str]:
    args = [
        *ytdlp_cmd(),
        "--ignore-config",
        "--no-playlist",
        "--no-check-certificates",
        "--retries", "5",
        "--fragment-retries", "5",
        "--retry-sleep", "1:3",
        "--extractor-retries", "3",
    ]
    deno = find_deno()
    if deno:
        args += ["--js-runtimes", f"deno:{deno}"]
    return args


def find_aria2c() -> str | None:
    """Find the private or system aria2c binary used for fast ranged HTTP downloads."""
    private = APP_DIR / "tools" / ("aria2c.exe" if os.name == "nt" else "aria2c")
    if private.is_file():
        return str(private)
    return shutil.which("aria2c")


def download_acceleration_args(url: str, force_native: bool = False, *, connection_count: int | None = None) -> list[str]:
    """Return aggressive but reversible yt-dlp download acceleration settings.

    YouTube's high-resolution VOD formats are often a single HTTPS object. In
    that case yt-dlp's ``--concurrent-fragments`` does not help because there are
    no DASH/HLS fragments to parallelize. When aria2c is available, use the learned
    or explicitly requested connection count (16 by default) for ranged
    HTTP connections for those ordinary HTTP(S) objects while keeping yt-dlp's
    native downloader for DASH/HLS, where 32 fragment workers are faster and
    integrate cleanly with yt-dlp. If aria2c is unavailable (or a retry forces
    native mode), retain yt-dlp's HTTP chunking fallback.
    """
    connections = validate_connection_count(connection_count, ARIA2_CONNECTIONS)
    args = ["--concurrent-fragments", str(DOWNLOAD_CONCURRENT_FRAGMENTS)]
    if not is_youtube_url(url):
        return args

    aria2c = None if force_native else find_aria2c()
    if aria2c:
        aria2_args = (
            f"-x {connections} -s {connections} "
            f"-k {ARIA2_MIN_SPLIT_SIZE} --file-allocation=none "
            f"--disk-cache={ARIA2_DISK_CACHE} --summary-interval=1 "
            f"--show-console-readout=true --enable-color=false"
        )
        args += [
            "--downloader", aria2c,
            "--downloader", "dash,m3u8:native",
            "--downloader-args", f"aria2c:{aria2_args}",
        ]
    else:
        args += ["--http-chunk-size", DOWNLOAD_HTTP_CHUNK_SIZE]
    return args


def playable_video_formats(info: dict) -> list[dict]:
    out = []
    for f in info.get("formats") or []:
        vcodec = str(f.get("vcodec") or "none")
        if vcodec == "none":
            continue
        if str(f.get("protocol") or "").startswith("mhtml"):
            continue
        if (f.get("ext") or "").lower() in {"jpg", "jpeg", "png", "webp"}:
            continue
        if f.get("format_note") and "storyboard" in str(f.get("format_note")).lower():
            continue
        out.append(f)
    return out


DOWNLOAD_QUALITIES = ("Highest available", "1080p", "720p", "480p")


def quality_height(label) -> int:
    """0 means the highest available; otherwise the preferred maximum height."""
    text = str(label or "").strip().lower()
    return int(text[:-1]) if text.endswith("p") and text[:-1].isdigit() else 0


def preferred_height(heights, max_height: int = 0) -> int:
    """The tallest height not above max_height, or the smallest one above it if
    nothing smaller exists. With no limit, simply the tallest."""
    heights = [h for h in heights if h > 0]
    if not heights:
        return 0
    if not max_height:
        return max(heights)
    within = [h for h in heights if h <= max_height]
    return max(within) if within else min(heights)


def best_available_height(info: dict, max_height: int = 0) -> int:
    vals = [int(f.get("height") or 0) for f in playable_video_formats(info)]
    return preferred_height(vals, max_height) or int(info.get("height") or 0)


def download_format_args(format_selector: str = "bestvideo/best", max_height: int = 0) -> list[str]:
    selector = str(format_selector or "bestvideo/best")
    args = ["--format", selector]
    if selector == "bestvideo/best":
        # res:N picks the largest video not above N, or the smallest above it.
        args += ["--format-sort", f"res:{max_height},fps,vbr" if max_height else "res,fps,vbr"]
    return args


def codec_family(value: object) -> str:
    text = str(value or "").lower()
    if "av01" in text or text.startswith("av1"):
        return "av1"
    if "vp09" in text or "vp9" in text:
        return "vp9"
    if "avc1" in text or "h264" in text:
        return "h264"
    if "hev1" in text or "hvc1" in text or "hevc" in text or "h265" in text:
        return "hevc"
    return re.sub(r"[^a-z0-9]+", "", text.split(".", 1)[0])[:16] or "unknown"


def is_direct_http_format(fmt: dict) -> bool:
    url = str(fmt.get("url") or "")
    protocol = str(fmt.get("protocol") or "").lower()
    return (
        url.startswith(("https://", "http://"))
        and protocol in {"", "http", "https"}
        and not fmt.get("fragments")
        and str(fmt.get("vcodec") or "none") != "none"
    )


def format_quality_sort_key(fmt: dict) -> tuple:
    return (
        int(fmt.get("height") or 0),
        float(fmt.get("fps") or 0),
        float(fmt.get("vbr") or fmt.get("tbr") or 0),
        int(fmt.get("filesize") or fmt.get("filesize_approx") or 0),
    )


def benchmark_format_720p(info: dict) -> dict | None:
    candidates = [f for f in playable_video_formats(info) if int(f.get("height") or 0) == BENCHMARK_HEIGHT and is_direct_http_format(f)]
    if not candidates:
        return None
    # Prefer a video-only representation, which matches VSC's normal screenshot
    # workflow and avoids benchmarking audio/merge overhead instead of transport.
    video_only = [f for f in candidates if str(f.get("acodec") or "none") == "none"]
    pool = video_only or candidates
    return max(pool, key=format_quality_sort_key)


def format_by_id(info: dict, format_id: str) -> dict | None:
    for fmt in playable_video_formats(info):
        if str(fmt.get("format_id") or "") == str(format_id):
            return fmt
    return None


def normal_direct_format(info: dict, max_height: int = 0) -> dict | None:
    candidates = [f for f in playable_video_formats(info) if is_direct_http_format(f)]
    if not candidates:
        return None
    best_height = preferred_height([int(f.get("height") or 0) for f in candidates], max_height)
    top = [f for f in candidates if int(f.get("height") or 0) == best_height]
    video_only = [f for f in top if str(f.get("acodec") or "none") == "none"]
    return max(video_only or top, key=format_quality_sort_key)


def download_profile_keys(fmt: dict) -> list[str]:
    height = int(fmt.get("height") or 0)
    codec = codec_family(fmt.get("vcodec"))
    ext = str(fmt.get("ext") or "unknown").lower()
    protocol = str(fmt.get("protocol") or "https").lower() or "https"
    return [
        f"youtube|{height}|{codec}|{ext}|{protocol}",
        f"youtube|any|{codec}|{ext}|{protocol}",
    ]


def selected_download_configuration(fmt: dict | None) -> tuple[str, int | None, str | None]:
    """Read the learned transport AND count, while accepting old method-only history."""
    if not fmt:
        return DOWNLOAD_METHOD_VSC, None, None
    try:
        with PERFORMANCE_LOCK:
            history = load_performance_history()
        profiles = history.get("download_profiles") or {}
        for key in download_profile_keys(fmt):
            entry = profiles.get(key)
            if isinstance(entry, dict) and entry.get("preferred_method") in {DOWNLOAD_METHOD_VSC, DOWNLOAD_METHOD_OMM}:
                try:
                    count = validate_connection_count(entry.get("preferred_connections"))
                except ValueError:
                    count = None
                return str(entry["preferred_method"]), count, key
    except Exception as exc:
        log(f"Warning: could not read learned download configuration: {exc}")
    return DOWNLOAD_METHOD_VSC, None, None


def selected_download_method(fmt: dict | None) -> tuple[str, str | None]:
    method, _connections, profile = selected_download_configuration(fmt)
    return method, profile


def parse_speed_bytes_per_second(value: object) -> float:
    text = str(value or "").strip().replace("/s", "")
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGTPE]?i?B)?", text, re.I)
    if not match:
        return 0.0
    amount = float(match.group(1))
    unit = (match.group(2) or "B").upper()
    binary = "I" in unit
    prefix = unit[0] if len(unit) > 1 else ""
    power = {"": 0, "K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6}.get(prefix, 0)
    base = 1024.0 if binary else 1000.0
    return amount * (base ** power)


def human_rate(bytes_per_second: float) -> str:
    return human_size(max(0.0, bytes_per_second)) + "/s"


def _curl_get(session, url: str, **kwargs):
    try:
        return session.get(url, impersonate="chrome", **kwargs)
    except TypeError:
        return session.get(url, **kwargs)


def _direct_headers(info: dict, fmt: dict, range_value: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {}
    for source in (info.get("http_headers") or {}, fmt.get("http_headers") or {}):
        for key, value in source.items():
            if value is not None:
                headers[str(key)] = str(value)
    for key in list(headers):
        if key.lower() in {"range", "content-length", "accept-encoding"}:
            headers.pop(key, None)
    headers["Accept-Encoding"] = "identity"
    if range_value:
        headers["Range"] = range_value
    return headers


def _direct_probe(info: dict, fmt: dict) -> tuple[int, bool]:
    from curl_cffi import requests as curl_requests
    session = curl_requests.Session()
    response = None
    try:
        response = _curl_get(
            session, str(fmt["url"]), headers=_direct_headers(info, fmt, "bytes=0-0"),
            timeout=30, allow_redirects=True, stream=True,
        )
        status = int(response.status_code)
        if status not in {200, 206}:
            raise RuntimeError(f"HTTP {status} while probing the direct YouTube format")
        content_range = str(response.headers.get("Content-Range") or response.headers.get("content-range") or "")
        match = re.fullmatch(r"bytes\s+0-0/(\d+)", content_range.strip(), flags=re.I)
        if match:
            return int(match.group(1)), status == 206
        length = int(response.headers.get("Content-Length") or response.headers.get("content-length") or 0)
        if status == 200 and length > 0:
            return length, False
        expected = int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)
        if expected > 0:
            return expected, False
        raise RuntimeError("The direct format did not report its byte size")
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        try:
            session.close()
        except Exception:
            pass


def omm_style_connection_count(total_bytes: int, supports_ranges: bool) -> int:
    if not supports_ranges or total_bytes < 8 * 1024 * 1024:
        return 1
    if total_bytes < 64 * 1024 * 1024:
        return 2
    if total_bytes < 512 * 1024 * 1024:
        return 4
    return 8


def omm_style_direct_download(
    info: dict,
    fmt: dict,
    destination: Path,
    *,
    progress_cb=None,
    stop_event: threading.Event | None = None,
    connection_count: int | None = None,
    probe_result: tuple[int, bool] | None = None,
    strict_connections: bool = False,
) -> dict:
    """Download one resolved direct format with explicit or size-adaptive ranges.

    This intentionally benchmarks/acquires the exact format URL that yt-dlp resolved.
    It borrows OMM's adaptive 1/2/4/8 range strategy while remaining self-contained in VSC.
    """
    from curl_cffi import requests as curl_requests

    requested = validate_connection_count(connection_count)
    total, supports_ranges = probe_result if probe_result is not None else _direct_probe(info, fmt)
    total = int(total)
    if total <= 0:
        raise RuntimeError("The direct format did not report a positive byte size.")
    if requested and requested > 1 and (not supports_ranges or total < requested):
        if strict_connections:
            raise RuntimeError(f"Cannot run a {requested}-connection test: this response does not support that many byte ranges.")
        connections = 1
    else:
        connections = requested or omm_style_connection_count(total, supports_ranges)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_suffix(destination.suffix + ".part")
    try:
        part.unlink(missing_ok=True)
    except Exception:
        pass

    started = time.monotonic()
    progress_lock = threading.Lock()
    downloaded = 0
    peak_bps = 0.0
    last_emit = started
    last_bytes = 0

    def emit_progress(delta: int):
        nonlocal downloaded, peak_bps, last_emit, last_bytes
        with progress_lock:
            downloaded += delta
            now = time.monotonic()
            interval = max(0.001, now - last_emit)
            if now - last_emit >= 0.20 or downloaded >= total:
                recent = max(0.0, (downloaded - last_bytes) / interval)
                average = max(0.0, downloaded / max(0.001, now - started))
                peak_bps = max(peak_bps, recent, average)
                remaining = max(0, total - downloaded)
                eta = remaining / max(1.0, recent or average)
                if progress_cb is not None:
                    progress_cb(
                        (downloaded / max(1, total)) * 100.0,
                        human_duration(eta),
                        human_rate(recent or average),
                    )
                last_emit = now
                last_bytes = downloaded

    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Download stopped by user.")

    def single_download():
        nonlocal downloaded
        session = curl_requests.Session()
        response = None
        try:
            response = _curl_get(
                session, str(fmt["url"]), headers=_direct_headers(info, fmt),
                timeout=45, allow_redirects=True, stream=True,
            )
            if int(response.status_code) != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            with part.open("wb", buffering=1024 * 1024) as handle:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    check_stop()
                    if chunk:
                        handle.write(chunk)
                        emit_progress(len(chunk))
        finally:
            if response is not None:
                try: response.close()
                except Exception: pass
            try: session.close()
            except Exception: pass

    def ranged_download():
        segment_size = (total + connections - 1) // connections
        ranges = []
        for index in range(connections):
            start = index * segment_size
            if start >= total:
                break
            end = min(total - 1, start + segment_size - 1)
            ranges.append((index, start, end))
        with part.open("wb") as handle:
            handle.truncate(total)

        def transfer(row):
            nonlocal downloaded, last_bytes
            index, start, end = row
            last_error = None
            for attempt in range(3):
                check_stop()
                session = curl_requests.Session()
                response = None
                written = 0
                try:
                    response = _curl_get(
                        session, str(fmt["url"]),
                        headers=_direct_headers(info, fmt, f"bytes={start}-{end}"),
                        timeout=45, allow_redirects=True, stream=True,
                    )
                    if int(response.status_code) != 206:
                        raise RuntimeError(f"range {index} returned HTTP {response.status_code}")
                    actual = str(response.headers.get("Content-Range") or response.headers.get("content-range") or "")
                    expected = f"bytes {start}-{end}/{total}"
                    if actual.lower() != expected.lower():
                        raise RuntimeError(f"range {index} returned unexpected Content-Range: {actual or 'missing'}")
                    with part.open("r+b", buffering=1024 * 1024) as handle:
                        handle.seek(start)
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            check_stop()
                            if not chunk:
                                continue
                            remaining = end - start + 1 - written
                            if len(chunk) > remaining:
                                raise RuntimeError(f"range {index} exceeded its declared range")
                            handle.write(chunk)
                            written += len(chunk)
                            emit_progress(len(chunk))
                    expected_bytes = end - start + 1
                    if written != expected_bytes:
                        raise RuntimeError(f"range {index} short read ({written} != {expected_bytes})")
                    return
                except InterruptedError:
                    raise
                except Exception as exc:
                    last_error = exc
                    # Roll back this attempt's progress before retrying the same range.
                    if written:
                        with progress_lock:
                            downloaded = max(0, downloaded - written)
                            last_bytes = min(last_bytes, downloaded)
                    if attempt + 1 < 3:
                        time.sleep(0.35 * (2 ** attempt))
                finally:
                    if response is not None:
                        try: response.close()
                        except Exception: pass
                    try: session.close()
                    except Exception: pass
            raise RuntimeError(str(last_error or f"range {index} failed"))

        # The transfer function above writes only disjoint ranges. If a range
        # fails after partially writing, its bytes are overwritten on retry; for
        # UI progress we keep monotonic progress rather than jumping backwards.
        with ThreadPoolExecutor(max_workers=len(ranges), thread_name_prefix="vsc-omm-range") as pool:
            futures = [pool.submit(transfer, row) for row in ranges]
            for future in as_completed(futures):
                future.result()

    try:
        if connections > 1:
            ranged_download()
        else:
            single_download()
        check_stop()
        actual_size = part.stat().st_size
        if actual_size != total:
            raise RuntimeError(f"download size mismatch ({actual_size} != {total})")
        part.replace(destination)
        elapsed = max(0.001, time.monotonic() - started)
        average_bps = actual_size / elapsed
        peak_bps = max(peak_bps, average_bps)
        if progress_cb is not None:
            progress_cb(100.0, "00:00", human_rate(average_bps))
        return {
            "path": destination,
            "bytes": actual_size,
            "elapsed_seconds": elapsed,
            "avg_bps": average_bps,
            "peak_bps": peak_bps,
            "connections": connections,
        }
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def output_id(info: dict, url: str) -> str:
    ident = str(info.get("id") or "").strip()
    if ident:
        return safe_name(ident, "media", 24)
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


def resolve_metadata(url: str, *, stop_event=None) -> tuple[dict, list[str], str]:
    youtube = is_youtube_url(url)
    attempts: list[tuple[str, list[str]]] = [("normal", [])]
    if youtube:
        attempts += [
            ("YouTube Kids-safe web_safari + default", ["--extractor-args", "youtube:player_client=web_safari,default"]),
            ("YouTube Kids-safe mweb + default", ["--extractor-args", "youtube:player_client=mweb,default"]),
            ("YouTube Kids-safe web_embedded + mweb + default", ["--extractor-args", "youtube:player_client=web_embedded,mweb,default"]),
            ("YouTube Kids-safe tv + mweb + default", ["--extractor-args", "youtube:player_client=tv,mweb,default"]),
            ("YouTube mweb + remote EJS fallback", ["--extractor-args", "youtube:player_client=mweb,default", "--remote-components", "ejs:github"]),
        ]

    errors: list[str] = []
    successes: list[tuple[int, dict, list[str], str]] = []

    def try_one(label: str, extra: list[str]):
        log(f"Resolve attempt: {label}")
        cmd = base_ytdlp_args() + extra + ["--dump-single-json", "--skip-download", url]
        r = run_capture(cmd, stop_event=stop_event)
        if r.returncode == 0 and r.stdout.strip():
            try:
                data = json.loads(r.stdout)
                height = best_available_height(data)
                if height <= 0 and not playable_video_formats(data):
                    msg = "metadata returned no playable video formats"
                    log(f"  failed: {msg}")
                    errors.append(f"{label}: {msg}")
                    return None
                log(f"  success: best playable height {height or 'unknown'}")
                successes.append((height, data, extra, label))
                return height
            except Exception as exc:
                msg = f"invalid metadata JSON ({exc})"
                log(f"  failed: {msg}")
                errors.append(f"{label}: {msg}")
                return None
        msg = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        last = "\n".join(msg.splitlines()[-6:])
        if youtube and ("This video is not available" in msg or "playability status: UNPLAYABLE" in msg):
            log("  YouTube reported this client as unavailable/UNPLAYABLE; trying a Kids-safe client next.")
        else:
            log(f"  failed: {last}")
        errors.append(f"{label}: {last}")
        return None

    first_height = try_one(*attempts[0])
    if first_height and first_height >= 720:
        _, data, extra, label = max(successes, key=lambda x: x[0])
        return data, extra, label

    for label, extra in attempts[1:]:
        h = try_one(label, extra)
        if h and h >= 1080:
            break

    if not successes:
        for browser in browser_candidates():
            cookie_extra = ["--cookies-from-browser", browser]
            if youtube:
                cookie_extra += ["--extractor-args", "youtube:player_client=web_safari,mweb,default"]
            try_one(f"{browser} cookies", cookie_extra)
            if successes:
                break

    if successes:
        height, data, extra, label = max(successes, key=lambda x: (x[0], len(playable_video_formats(x[1]))))
        log(f"Selected resolve mode: {label} ({height or 'unknown'}p best playable)")
        return data, extra, label

    hint = ""
    if youtube and not find_deno():
        hint = "\nThe private Deno JS runtime is missing; rerun the launcher so runtime repair can install it."
    raise RuntimeError("yt-dlp could not resolve a playable video. Last attempts:\n" + "\n".join(errors[-5:]) + hint)


def expand_playlist(url: str, *, progress=None, stop_event=None) -> dict:
    """List a YouTube playlist's videos (titles and links only; nothing is
    downloaded). Returns {"title", "videos": [(link, title)], "skipped"}, where
    skipped counts private/deleted entries that were left out."""
    cmd = [*ytdlp_cmd(), "--ignore-config", "--yes-playlist", "--flat-playlist", "--dump-json",
           "--extractor-retries", "3", "--retries", "5"]
    deno = find_deno()
    if deno:
        cmd += ["--js-runtimes", f"deno:{deno}"]
    cmd.append(url)
    log(f"\nReading playlist: {url}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            start_new_session=os.name != "nt")
    title, videos, seen, skipped, messages = "", [], set(), 0, []
    for line in _iter_process_lines(proc, stop_event):
        line = line.strip()
        if not line.startswith("{"):
            if line:
                messages = (messages + [line])[-6:]
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        title = title or str(entry.get("playlist_title") or entry.get("playlist") or "")
        name = str(entry.get("title") or "")
        link = playlist_entry_url(entry)
        if not link or name in UNAVAILABLE_PLAYLIST_TITLES:
            skipped += 1
            continue
        if link not in seen:
            seen.add(link)
            videos.append((link, name))
            if progress:
                progress(len(videos))
    code = proc.wait()
    if code != 0:
        detail = next((m for m in reversed(messages) if m.startswith("ERROR")),
                      messages[-1] if messages else f"exit code {code}")
        raise RuntimeError(f"yt-dlp could not read this playlist: {detail}")
    log(f"Playlist {title or url}: {len(videos)} video(s)"
        + (f"; left out {skipped} private/deleted" if skipped else ""))
    return {"title": title, "videos": videos, "skipped": skipped}


def inspect_video(ffmpeg: str, media: Path) -> tuple[bool, str]:
    if not media.is_file() or media.stat().st_size < 1024:
        return False, "file is missing or too small"
    cmd = [ffmpeg, "-hide_banner", "-v", "error", "-ss", "0", "-i", str(media), "-map", "0:v:0", "-frames:v", "1", "-f", "null", "-"]
    r = run_capture(cmd)
    if r.returncode == 0:
        return True, "valid video stream"
    return False, (r.stderr or r.stdout or f"ffmpeg exit {r.returncode}").strip()


def wait_until_stable(path: Path, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    last = None
    stable = 0
    while time.time() < deadline:
        if not path.exists():
            time.sleep(0.5)
            continue
        try:
            size = path.stat().st_size
        except OSError:
            time.sleep(0.5)
            continue
        if size == last and size > 0:
            stable += 1
            if stable >= 3:
                return
        else:
            stable = 0
            last = size
        time.sleep(0.75)


def probe_source_details(ffprobe: str, media: Path) -> dict:
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,duration,nb_frames:format=duration,size",
        "-of", "json", str(media),
    ]
    r = run_capture(cmd)
    width = height = 0
    frame_count = 0
    fps = duration = 0.0
    size = media.stat().st_size if media.exists() else 0
    if r.returncode == 0:
        try:
            data = json.loads(r.stdout or "{}")
            st = (data.get("streams") or [{}])[0]
            width = int(st.get("width") or 0)
            height = int(st.get("height") or 0)
            rate = st.get("avg_frame_rate") or st.get("r_frame_rate") or "0/0"
            try:
                fps = float(Fraction(rate)) if rate not in {"0/0", "N/A", None, ""} else 0.0
            except Exception:
                fps = 0.0
            try:
                raw_frames = st.get("nb_frames")
                if raw_frames not in (None, "", "N/A"):
                    frame_count = max(0, int(raw_frames))
            except Exception:
                frame_count = 0
            for raw in (st.get("duration"), (data.get("format") or {}).get("duration")):
                try:
                    if raw not in (None, "", "N/A"):
                        duration = float(raw)
                        if duration > 0:
                            break
                except Exception:
                    pass
            try:
                size = int((data.get("format") or {}).get("size") or size or 0)
            except Exception:
                pass
        except Exception:
            pass
    return {
        "width": width,
        "height": height,
        "fps": fps,
        "duration": duration,
        "size": size,
        "frame_count": frame_count,
    }


def source_file_stem(title: str) -> str:
    """Downloaded videos are named after their title (Windows-safe, and short
    enough for long output folders)."""
    return safe_name(title, fallback="video", max_len=58)


def _named_files(video_root: Path, stem: str | None) -> list[Path]:
    """Files directly in video_root named '<stem>.*' or, from older builds, 'source.*'."""
    prefixes = tuple(dict.fromkeys(["source."] + ([f"{stem}."] if stem else [])))
    try:
        return [p for p in video_root.iterdir() if p.is_file() and p.name.startswith(prefixes)]
    except OSError:
        return []


def name_after_title(path: Path, stem: str, in_use=()) -> Path:
    """Rename a video an older build saved as 'source.<ext>' after its title."""
    if path.stem != "source" or stem == "source" or str(path) in set(in_use):
        return path
    target = path.with_name(stem + path.suffix)
    if target.exists():
        return path
    try:
        path.rename(target)
    except OSError as exc:
        log(f"Kept the old file name {path.name}: {exc}")
        return path
    log(f"Renamed {path.name} to {target.name}")
    return target


def vsc_download_info(source: Path) -> dict | None:
    """download.json of the VSC download folder ('<title> [id]') this file is in, if any."""
    folder = Path(source).parent
    try:
        meta = json.loads((folder / "download.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict) or meta.get("source_type") == "local_file":
        return None
    title, media_id = meta.get("title"), meta.get("id")
    if not (isinstance(title, str) and title.strip() and isinstance(media_id, str) and media_id.strip()):
        return None
    if folder.name != f"{safe_name(title, max_len=58)} [{media_id}]":
        return None
    return meta


def local_video_title(source: Path) -> str:
    """A local file's name, except a video in a VSC download folder or saved as
    'source.<ext>' by older builds, which takes the title recorded next to it."""
    source = Path(source)
    meta = vsc_download_info(source)
    if meta:
        return meta["title"].strip()
    if source.stem.lower() == "source":
        try:
            title = json.loads((source.parent / "download.json").read_text(encoding="utf-8")).get("title")
            if isinstance(title, str) and title.strip():
                return title.strip()
        except Exception:
            pass
    return source.stem


METADATA_CONTAINERS = {".mp4", ".m4v", ".mov", ".mkv", ".webm"}


def video_metadata(info: dict, url: str) -> dict:
    """The video's details to write into the downloaded file."""
    def text(*keys):
        for key in keys:
            value = info.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    date = text("upload_date", "release_date")
    if re.fullmatch(r"\d{8}", date):
        date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    fields = (("title", text("title")), ("artist", text("channel", "uploader", "creator")),
              ("date", date), ("description", text("description")),
              ("comment", text("webpage_url", "original_url") or str(url)))
    return {key: value for key, value in fields if value}


def _format_tags(ffprobe: str, path: Path) -> dict:
    result = run_capture([ffprobe, "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)])
    try:
        tags = (json.loads(result.stdout or "{}").get("format") or {}).get("tags") or {}
    except Exception:
        return {}
    return {str(key).lower(): str(value) for key, value in tags.items()}


def has_video_metadata(ffprobe: str, path: Path, metadata: dict) -> bool:
    tags = _format_tags(ffprobe, path)
    return all(tags.get(key) == metadata.get(key) for key in ("title", "comment") if metadata.get(key))


def embed_video_metadata(ffmpeg: str, ffprobe: str, path: Path, metadata: dict) -> bool:
    """Write the details into the video file. The streams are copied, not
    re-encoded, and the original is replaced only after the copy checks out."""
    path = Path(path)
    if not metadata or path.suffix.lower() not in METADATA_CONTAINERS:
        return False
    tags = dict(metadata)
    if path.suffix.lower() in {".mp4", ".m4v", ".mov"} and "description" in tags:
        tags["synopsis"] = tags["description"]  # the long-description field
    temporary = path.with_name(f"{path.stem}.vsc-details{path.suffix}")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(path),
           "-map", "0", "-c", "copy", "-map_metadata", "0"]
    for key, value in tags.items():
        cmd += ["-metadata", f"{key}={value}"]
    cmd.append(str(temporary))
    try:
        result = run_capture(cmd)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "FFmpeg failed").strip()[-300:])
        before, after = probe_source_details(ffprobe, path), probe_source_details(ffprobe, temporary)
        ok, detail = inspect_video(ffmpeg, temporary)
        if not ok:
            raise RuntimeError(detail)
        if abs(float(before.get("duration") or 0) - float(after.get("duration") or 0)) > 1.0:
            raise RuntimeError("the copy's length did not match")
        os.replace(temporary, path)
        return True
    except Exception as exc:
        log(f"Kept the video without embedded details: {exc}")
        try:
            temporary.unlink()  # only the copy made here
        except OSError:
            pass
        return False


SCREENSHOT_SAMPLES = 6
FALLBACK_JPEG_BYTES_PER_PIXEL = 0.3  # rough size of a quality-2 JPEG when sampling fails


def sample_screenshot_bytes(ffmpeg: str, source: Path, duration: float) -> float | None:
    """Average size of one screenshot of this video: frames from across the video,
    encoded exactly like real screenshots (MJPEG at quality 2)."""
    sizes = []
    for index in range(SCREENSHOT_SAMPLES):
        at = max(0.0, float(duration or 0)) * (index + 0.5) / SCREENSHOT_SAMPLES
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{at:.3f}", "-i", str(source),
               "-map", "0:v:0", "-frames:v", "1", "-c:v", "mjpeg", "-q:v", "2", "-f", "image2pipe", "-"]
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0 and len(result.stdout) > 100:
            sizes.append(len(result.stdout))
    return sum(sizes) / len(sizes) if sizes else None


def existing_source(video_root: Path, ffmpeg: str, target_height: int, stem: str | None = None) -> Path | None:
    meta_file = video_root / "download.json"
    candidates = [p for p in _named_files(video_root, stem) if p.suffix.lower() in VIDEO_EXTS]
    if not candidates:
        return None
    recorded_height = 0
    try:
        recorded_height = int(json.loads(meta_file.read_text(encoding="utf-8")).get("height") or 0)
    except Exception:
        pass
    if target_height and recorded_height and recorded_height < target_height:
        log(f"Existing source is {recorded_height}p, but current metadata offers {target_height}p.")
        return None
    for p in sorted(candidates, key=lambda x: x.stat().st_mtime, reverse=True):
        ok, detail = inspect_video(ffmpeg, p)
        if ok:
            log(f"Found reusable source: {p.name}")
            return p
        log(f"Existing source is invalid and will not be reused: {p.name} — {detail}")
    return None


def _remove_partial_sources(video_root: Path, stem: str | None = None) -> None:
    for old in _named_files(video_root, stem):
        if old.is_file() and old.suffix.lower() in VIDEO_EXTS | {".part", ".ytdl", ".aria2"}:
            try:
                old.unlink()
            except Exception:
                pass


def _stop_process_tree(proc: subprocess.Popen) -> None:
    """Stop yt-dlp and any external downloader child process."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return
        except Exception:
            pass
    try:
        if os.name != "nt" and os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _iter_process_lines(proc: subprocess.Popen, stop_event=None):
    """Read output without making Stop depend on the next line from the child."""
    events = queue.Queue()

    def reader():
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    events.put(("line", line))
        except Exception as exc:
            events.put(("error", exc))
        finally:
            events.put(("eof", None))

    thread = threading.Thread(target=reader, daemon=True, name="vsc-download-output")
    thread.start()
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Download stopped by user.")
            try:
                kind, value = events.get(timeout=0.10)
            except queue.Empty:
                continue
            if kind == "eof":
                break
            if kind == "error":
                raise RuntimeError(f"Could not read downloader output: {value}")
            yield value
        while proc.poll() is None:
            if stop_event is not None and stop_event.wait(0.10):
                raise InterruptedError("Download stopped by user.")
            if stop_event is None:
                time.sleep(0.05)
    finally:
        if proc.poll() is None:
            _stop_process_tree(proc)
        thread.join(timeout=1)
        if proc.stdout is not None:
            proc.stdout.close()


def _direct_worker_main(payload_path: str, result_path: str) -> int:
    """Child process boundary lets Stop terminate even a stalled curl request."""
    target = Path(result_path)
    try:
        payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
        info, fmt = payload["info"], payload["format"]
        if payload.get("operation") == "probe":
            size, ranges = _direct_probe(info, fmt)
            result = {"bytes": size, "supports_ranges": ranges}
        else:
            def progress(percent, eta, speed):
                print("VSC_DIRECT_PROGRESS|" + json.dumps([percent, eta, speed]), flush=True)

            result = omm_style_direct_download(
                info, fmt, Path(payload["destination"]), progress_cb=progress,
                connection_count=payload.get("connections"),
                probe_result=tuple(payload["probe_result"]) if payload.get("probe_result") else None,
                strict_connections=bool(payload.get("strict_connections")),
            )
        target.write_text(json.dumps({"success": True, "result": result}, default=str), encoding="utf-8")
        return 0
    except Exception as exc:
        target.write_text(json.dumps({"success": False, "error": str(exc)}), encoding="utf-8")
        return 1


def _run_direct_worker(payload: dict, work_dir: Path, *, progress_cb=None, stop_event=None) -> dict:
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Download stopped by user.")
    with tempfile.TemporaryDirectory(prefix=".vsc-transport-", dir=work_dir) as temporary:
        root = Path(temporary)
        payload_path = root / "input.json"
        result_path = root / "result.json"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        started = time.monotonic()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--direct-download-worker", str(payload_path), str(result_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            errors="replace", bufsize=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=os.name != "nt",
        )
        try:
            for line in _iter_process_lines(proc, stop_event):
                if line.startswith("VSC_DIRECT_PROGRESS|"):
                    if progress_cb is not None:
                        try:
                            progress_cb(*json.loads(line.split("|", 1)[1]))
                        except (TypeError, ValueError):
                            pass
                else:
                    log("OMM-style: " + line.rstrip())
            elapsed = max(0.001, time.monotonic() - started)
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Download stopped by user.")
            if not result_path.is_file():
                raise RuntimeError(f"OMM-style worker exited without a result (exit {proc.returncode}).")
            response = json.loads(result_path.read_text(encoding="utf-8"))
            if proc.returncode != 0 or not response.get("success"):
                raise RuntimeError(str(response.get("error") or f"OMM-style worker failed (exit {proc.returncode})."))
            result = response["result"]
            if payload.get("operation") != "probe":
                result["transport_elapsed_seconds"] = result.get("elapsed_seconds")
                result["elapsed_seconds"] = elapsed
                result["avg_bps"] = int(result["bytes"]) / elapsed
            return result
        finally:
            if proc.poll() is None:
                _stop_process_tree(proc)
            if payload.get("destination"):
                dest = Path(payload["destination"])
                dest.with_suffix(dest.suffix + ".part").unlink(missing_ok=True)


def probe_direct_isolated(info: dict, fmt: dict, work_dir: Path, *, stop_event=None) -> tuple[int, bool]:
    result = _run_direct_worker(
        {"operation": "probe", "info": {"http_headers": info.get("http_headers") or {}}, "format": fmt},
        work_dir, stop_event=stop_event,
    )
    return int(result["bytes"]), bool(result["supports_ranges"])


def omm_style_download_isolated(info: dict, fmt: dict, destination: Path, *, progress_cb=None,
                                stop_event=None, connection_count=None, probe_result=None,
                                strict_connections=False) -> dict:
    return _run_direct_worker({
        "operation": "download", "info": {"http_headers": info.get("http_headers") or {}},
        "format": fmt, "destination": str(destination),
        "connections": validate_connection_count(connection_count),
        "probe_result": probe_result, "strict_connections": strict_connections,
    }, Path(destination).parent, progress_cb=progress_cb, stop_event=stop_event)


def _run_video_download_once(
    url: str,
    video_root: Path,
    extra: list[str],
    *,
    force_native: bool,
    progress_cb=None,
    stop_event=None,
    format_selector: str = "bestvideo/best",
    max_height: int = 0,
    connection_count: int | None = None,
    resolved_info: dict | None = None,
    wait_for_stability: bool = True,
    metrics: dict | None = None,
    file_stem: str = "source",
) -> Path:
    _remove_partial_sources(video_root, file_stem)
    # '%' is special in yt-dlp output templates.
    outtmpl = str(video_root / (file_stem.replace("%", "%%") + ".%(ext)s"))
    connections = validate_connection_count(connection_count, ARIA2_CONNECTIONS)
    acceleration = download_acceleration_args(url, force_native=force_native, connection_count=connections)
    format_args = download_format_args(format_selector, max_height)
    input_args = [url]
    info_path = None
    if resolved_info is not None:
        info_path = video_root / "benchmark-input.info.json"
        info_path.write_text(json.dumps(resolved_info), encoding="utf-8")
        if os.name != "nt": info_path.chmod(0o600)
        input_args = ["--load-info-json", str(info_path), "--no-continue", "--force-overwrites"]
    cmd = base_ytdlp_args() + extra + acceleration + format_args + [
        "--output", outtmpl,
        "--newline",
        "--no-colors",
        "--progress-template", "download:VSC_PROGRESS|%(progress._percent_str)s|%(progress._eta_str)s|%(progress._speed_str)s",
        "--print", "after_move:filepath",
    ] + input_args

    aria2c = None if force_native else (find_aria2c() if is_youtube_url(url) else None)
    if aria2c:
        accel_text = f"aria2c {connections}-way ranged HTTP + {DOWNLOAD_CONCURRENT_FRAGMENTS} native DASH/HLS fragments"
    elif is_youtube_url(url):
        accel_text = f"{DOWNLOAD_CONCURRENT_FRAGMENTS} concurrent fragments + {DOWNLOAD_HTTP_CHUNK_SIZE} HTTP chunks"
    else:
        accel_text = f"{DOWNLOAD_CONCURRENT_FRAGMENTS} concurrent fragments"
    stream_label = f"resolved video format {format_selector}" if resolved_info is not None else (f"best video stream up to {max_height}p (audio skipped)" if max_height else "highest-quality playable video stream (audio skipped)")
    log(f"Downloading {stream_label} (acceleration: {accel_text})…")

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if stop_event is not None and stop_event.is_set():
        if info_path is not None: info_path.unlink(missing_ok=True)
        raise InterruptedError("Download stopped by user.")
    try:
        started = time.monotonic()
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1, creationflags=creationflags,
            start_new_session=os.name != "nt",
        )
        printed_paths: list[str] = []
        for line in _iter_process_lines(proc, stop_event):
            if stop_event is not None and stop_event.is_set():
                _stop_process_tree(proc)
                raise InterruptedError("Download stopped by user.")
            line = line.rstrip()
            if metrics is not None:
                cn = re.search(r"\bCN:(\d+)", line)
                if cn:
                    metrics["sampled_peak_connections"] = max(int(metrics.get("sampled_peak_connections") or 0), int(cn.group(1)))
            if not line:
                continue
            if line.startswith("VSC_PROGRESS|"):
                parts = line.split("|", 3)
                pct = None
                if len(parts) > 1:
                    match = re.search(r"([0-9]+(?:\.[0-9]+)?)", parts[1])
                    if match:
                        try:
                            pct = float(match.group(1))
                        except Exception:
                            pct = None
                eta_text = parts[2] if len(parts) > 2 else ""
                speed_text = parts[3] if len(parts) > 3 else ""
                if progress_cb is not None:
                    try:
                        progress_cb(pct, eta_text, speed_text)
                    except Exception:
                        pass
                continue

            # yt-dlp cannot currently convert aria2c's native progress into its own
            # progress-template values. Parse aria2c's one-line readout so the GUI
            # still gets a live percentage, transfer rate and ETA.
            aria = re.search(
                r"\((?P<pct>[0-9]+(?:\.[0-9]+)?)%\).*?\bDL:(?P<speed>[^\s\]]+)(?:.*?\bETA:(?P<eta>[^\s\]]+))?",
                line, re.IGNORECASE,
            )
            if aria and progress_cb is not None:
                try:
                    progress_cb(float(aria.group("pct")), aria.group("eta") or "", aria.group("speed") or "")
                except Exception:
                    pass
                continue

            log(f"yt-dlp: {line}")
            if Path(line).suffix.lower() in VIDEO_EXTS:
                printed_paths.append(line)


        rc = proc.wait()
        if metrics is not None:
            metrics["elapsed_seconds"] = max(0.001, time.monotonic() - started)
    finally:
        if info_path is not None:
            info_path.unlink(missing_ok=True)
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Download stopped by user.")
    if rc != 0:
        raise RuntimeError(f"yt-dlp download failed with exit code {rc}.")
    candidates = []
    for value in printed_paths:
        p = Path(value)
        if p.is_file():
            candidates.append(p)
    candidates += [p for p in _named_files(video_root, file_stem) if p.suffix.lower() in VIDEO_EXTS]
    if not candidates:
        raise RuntimeError("yt-dlp reported success, but no downloaded video file was found.")
    source = max(set(candidates), key=lambda p: p.stat().st_mtime)
    if wait_for_stability:
        wait_until_stable(source)
    return source


def download_best_video(
    url: str,
    video_root: Path,
    extra: list[str],
    *,
    info: dict | None = None,
    scanned_at: float | None = None,
    progress_cb=None,
    stop_event=None,
    max_height: int = 0,
    file_stem: str = "source",
) -> Path:
    learned_fmt = normal_direct_format(info or {}, max_height) if is_youtube_url(url) else None
    preferred_method, preferred_connections, profile_key = selected_download_configuration(learned_fmt)

    if preferred_method == DOWNLOAD_METHOD_OMM and learned_fmt is not None:
        try:
            direct_info = info or {}
            direct_fmt = learned_fmt
            # Signed googlevideo URLs can expire while a long earlier item is
            # downloading. Re-resolve only when the scan is no longer fresh.
            if not scanned_at or time.time() - float(scanned_at) > 300:
                direct_info, refreshed_extra, _mode = resolve_metadata(url)
                extra[:] = refreshed_extra
                direct_fmt = normal_direct_format(direct_info, max_height)
                if direct_fmt is None:
                    raise RuntimeError("The refreshed YouTube metadata did not expose a direct video format")
            ext = str(direct_fmt.get("ext") or "mp4").lower()
            destination = video_root / f"{file_stem}.{ext}"
            _remove_partial_sources(video_root, file_stem)
            log(
                "Using learned OMM-style direct downloader"
                + (f" with {preferred_connections} configured connections" if preferred_connections else " (size-adaptive connections)")
                + (f" ({profile_key})" if profile_key else "")
                + "."
            )
            result = omm_style_download_isolated(
                direct_info, direct_fmt, destination,
                progress_cb=progress_cb, stop_event=stop_event,
                connection_count=preferred_connections,
            )
            return Path(result["path"])
        except InterruptedError:
            raise
        except Exception as exc:
            log(f"Learned OMM-style path failed ({exc}); falling back to VSC's yt-dlp/aria2 path.")

    vsc_connections = preferred_connections if preferred_method == DOWNLOAD_METHOD_VSC else None
    if profile_key and preferred_method == DOWNLOAD_METHOD_VSC:
        log(f"Using learned VSC configuration: {vsc_connections or ARIA2_CONNECTIONS} configured connections ({profile_key}).")
    use_aria2 = bool(is_youtube_url(url) and find_aria2c())
    # Reuse metadata and the selected video-only representation across desktop
    # and MCP callers. A stale URL is re-extracted on the bounded retry below.
    pinned = None
    if learned_fmt and scanned_at and time.time()-float(scanned_at)<300:
        pinned=locked_metadata(info,learned_fmt)
    try:
        return _run_video_download_once(
            url, video_root, extra, force_native=not use_aria2,
            progress_cb=progress_cb, stop_event=stop_event,
            connection_count=vsc_connections, max_height=max_height, file_stem=file_stem,
            resolved_info=pinned,format_selector=str(learned_fmt["format_id"]) if pinned else "bestvideo/best",
        )
    except InterruptedError:
        raise
    except Exception as exc:
        if not use_aria2 and pinned is None:
            raise
        log(f"Video transfer failed ({exc}); refreshing source details for one native retry.")
        if progress_cb is not None:
            try:
                progress_cb(0.0, "retrying", "native fallback")
            except Exception:
                pass
        return _run_video_download_once(
            url, video_root, extra, force_native=True,
            progress_cb=progress_cb, stop_event=stop_event, max_height=max_height, file_stem=file_stem,
        )


def capture_label(unit: str, value: float) -> str:
    if unit == "frames":
        v = int(value)
        return f"1 image every {v} frame" + ("" if v == 1 else "s")
    if unit == "minutes":
        v = float(value)
        text = (str(int(v)) if v.is_integer() else f"{v:g}")
        return f"1 image every {text} minute" + ("" if v == 1 else "s")
    v = float(value)
    text = (str(int(v)) if v.is_integer() else f"{v:g}")
    return f"1 image every {text} second" + ("" if v == 1 else "s")


def capture_interval_seconds(unit: str, value: float) -> float:
    if unit == "minutes":
        return float(value) * 60.0
    if unit == "seconds":
        return float(value)
    return 0.0


def timed_capture_count(details: dict, interval_seconds: float) -> int:
    duration = float(details.get("duration") or 0)
    if duration <= 0 or interval_seconds <= 0:
        return 0

    # A video whose duration is exactly 90 seconds normally has no frame at
    # timestamp 90.000. Keep the final request just inside the usable range so
    # the estimate and the actual capture agree at exact interval boundaries.
    fps = float(details.get("fps") or 0)
    end_epsilon = min(0.05, 0.5 / fps) if fps > 0 else 0.001
    last_usable_time = max(0.0, duration - max(end_epsilon, 0.000001))
    return max(1, int(math.floor((last_usable_time + 1e-9) / interval_seconds)) + 1)


def timed_capture_timestamps(details: dict, unit: str, value: float) -> list[float]:
    interval_seconds = capture_interval_seconds(unit, value)
    count = timed_capture_count(details, interval_seconds)
    return [idx * interval_seconds for idx in range(count)]


def estimate_count(details: dict, unit: str, value: float) -> int:
    duration = float(details.get("duration") or 0)
    fps = float(details.get("fps") or 0)
    if unit == "frames":
        total_frames = int(details.get("frame_count") or 0)
        if total_frames <= 0 and fps > 0 and duration > 0:
            total_frames = max(1, int(round(duration * fps)))
        if total_frames <= 0:
            return 0
        interval = max(1, int(value))
        return max(1, (total_frames + interval - 1) // interval)
    return timed_capture_count(details, capture_interval_seconds(unit, value))


def screenshot_progress_batch(total: int) -> int:
    if total <= 25:
        return 1
    if total <= 100:
        return 2
    if total <= 2000:
        return 5
    if total <= 10000:
        return 10
    return 25


class ScreenshotProgress:
    def __init__(self, emit, total: int, start_percent: float = 3.0, end_percent: float = 82.0):
        self.emit = emit
        self.total = max(0, int(total))
        self.start_percent = float(start_percent)
        self.end_percent = float(end_percent)
        self.batch = screenshot_progress_batch(self.total)
        self.last_reported = -1
        self.lock = threading.RLock()

    def reset(self, lead: str | None = None) -> None:
        with self.lock:
            self.last_reported = -1
            self.emit("progress", self.start_percent)
            if lead:
                if self.total:
                    self.emit("status", f"{lead} — 0 of {self.total} screenshots generated...")
                else:
                    self.emit("status", f"{lead} — 0 screenshots generated...")
                self.last_reported = 0
                self.emit("count", (0, self.total))
            else:
                self.update(0, force=True)

    def update(self, count: int, force: bool = False) -> None:
        with self.lock:
            count = max(0, int(count))
            if not force and self.last_reported >= 0:
                if count < self.last_reported + self.batch and not (self.total and count >= self.total):
                    return

            if self.total and count > self.total:
                self.total = count
                self.batch = screenshot_progress_batch(self.total)

            if self.total:
                shown = min(count, self.total)
                self.emit("status", f"{shown} of {self.total} screenshots generated...")
                self.emit("count", (shown, self.total))
                fraction = min(1.0, shown / self.total)
                self.emit("progress", self.start_percent + fraction * (self.end_percent - self.start_percent))
            else:
                self.emit("status", f"{count} screenshots generated...")
                self.emit("count", (count, 0))
            self.last_reported = count

    def finish(self, actual_count: int) -> None:
        with self.lock:
            actual_count = max(0, int(actual_count))
            total_changed = bool(actual_count and actual_count != self.total)
            if total_changed:
                self.total = actual_count
                self.batch = screenshot_progress_batch(self.total)
            if not total_changed and actual_count == self.last_reported:
                return
            self.update(actual_count, force=True)


def should_use_sparse_capture(details: dict, unit: str, value: float, estimated: int) -> bool:
    if unit == "frames" or estimated < 2:
        return False
    interval_seconds = capture_interval_seconds(unit, value)
    duration = float(details.get("duration") or 0)
    # Seeking directly to each requested timestamp avoids decoding an entire
    # long video for sparse captures. At shorter intervals a single sequential
    # FFmpeg pass remains faster and gentler on slower disks.
    return duration > 0 and interval_seconds >= 8.0 and estimated <= 10000


def should_use_segmented_capture(
    details: dict,
    unit: str,
    value: float,
    estimated: int,
    workers: int,
) -> bool:
    if unit == "frames" or workers < 2:
        return False
    interval_seconds = capture_interval_seconds(unit, value)
    duration = float(details.get("duration") or 0)
    # Individual seeks are inefficient for dense captures, but one long pass
    # can underuse a multi-core processor. Split only substantial time-based
    # jobs into a few contiguous passes. Very dense runs remain sequential so
    # several FFmpeg processes do not fight over thousands of file creations.
    return (
        duration >= 60.0
        and 0.5 <= interval_seconds < 8.0
        and 40 <= estimated <= 20000
    )


def balanced_ranges(total: int, parts: int) -> list[tuple[int, int]]:
    total = max(0, int(total))
    parts = max(1, min(total or 1, int(parts)))
    base, extra = divmod(total, parts)
    ranges: list[tuple[int, int]] = []
    start = 0
    for idx in range(parts):
        count = base + (1 if idx < extra else 0)
        if count:
            ranges.append((start, count))
        start += count
    return ranges


FFMPEG_PROGRESS_KEYS = {
    "frame", "fps", "stream_0_0_q", "bitrate", "total_size", "out_time_us",
    "out_time_ms", "out_time", "dup_frames", "drop_frames", "speed", "progress",
}


def run_sequential_screenshot_capture(
    ffmpeg: str,
    source: Path,
    shots_dir: Path,
    unit: str,
    value: float,
    progress: ScreenshotProgress,
    decoder_threads: int | None = None,
    encoder_threads: int = 1,
    stop_event: threading.Event | None = None,
) -> list[Path]:
    if decoder_threads is None:
        decoder_threads, encoder_threads = sequential_thread_plan()
    decoder_threads = max(1, int(decoder_threads))
    encoder_threads = max(1, int(encoder_threads))
    pattern = shots_dir / "frame_%05d.jpg"
    if unit == "frames":
        frame_interval = max(1, int(value))
        vf = f"select='not(mod(n\\,{frame_interval}))'"
    else:
        interval_seconds = capture_interval_seconds(unit, value)
        # Anchor the output timeline at zero and round upward so each image is
        # the first real frame at or after 0, N, 2N... seconds. FFmpeg's default
        # nearest rounding can choose midpoint frames that do not match the
        # timestamps written into the filenames.
        vf = f"fps=fps=1/{interval_seconds:.12g}:start_time=0:round=up"

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "warning",
        "-stats_period", "0.10",
        "-progress", "pipe:1",
        "-nostats",
        "-y",
        "-threads", str(decoder_threads),
        "-i", str(source),
        "-map", "0:v:0",
        "-an", "-sn", "-dn",
        "-vf", vf,
        "-vsync", "vfr",
        "-c:v", "mjpeg",
        "-q:v", "2",
        "-threads", str(encoder_threads),
        str(pattern),
    ]
    log(
        f"Capture engine: one sequential FFmpeg pass "
        f"(decoder threads={decoder_threads}, JPEG threads={encoder_threads})."
    )
    log("FFmpeg command:")
    log(subprocess.list2cmdline(cmd))
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _register_capture_process(proc)
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if stop_event is not None and stop_event.is_set():
                _stop_process_tree(proc)
                raise InterruptedError("Screenshot generation stopped by user.")
            line = raw_line.strip()
            if not line:
                continue
            key, sep, raw_value = line.partition("=")
            if sep and key in FFMPEG_PROGRESS_KEYS:
                if key == "frame":
                    try:
                        progress.update(int(raw_value.strip()))
                    except Exception:
                        pass
                continue
            log("FFmpeg: " + line)
        rc = proc.wait()
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if rc != 0:
            raise RuntimeError(f"FFmpeg exited with code {rc}.")
    finally:
        _unregister_capture_process(proc)

    frames = sorted(shots_dir.glob("frame_*.jpg"))
    if not frames:
        raise RuntimeError("FFmpeg completed but created no screenshots.")
    progress.finish(len(frames))
    return frames


def extract_sparse_screenshot(
    ffmpeg: str,
    source: Path,
    output: Path,
    timestamp: float,
    decoder_threads: int,
    encoder_threads: int,
    stop_event: threading.Event | None = None,
) -> Path:
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-ss", f"{timestamp:.6f}",
        "-threads", str(max(1, int(decoder_threads))),
        "-i", str(source),
        "-map", "0:v:0",
        "-frames:v", "1",
        "-an", "-sn", "-dn",
        "-c:v", "mjpeg",
        "-q:v", "2",
        "-threads", str(max(1, int(encoder_threads))),
        str(output),
    ]
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _register_capture_process(proc)
    try:
        _stdout, stderr = proc.communicate()
        rc = proc.returncode
        if stop_event is not None and stop_event.is_set():
            try:
                output.unlink()
            except Exception:
                pass
            raise InterruptedError("Screenshot generation stopped by user.")
    finally:
        _unregister_capture_process(proc)
    if rc != 0 or not output.is_file() or output.stat().st_size <= 0:
        try:
            output.unlink()
        except Exception:
            pass
        detail = (stderr or f"FFmpeg exit {rc}").strip()
        raise RuntimeError(f"Could not capture {timestamp:.3f}s: {detail[-1200:]}")
    return output


def run_sparse_screenshot_capture(
    ffmpeg: str,
    source: Path,
    shots_dir: Path,
    details: dict,
    unit: str,
    value: float,
    progress: ScreenshotProgress,
    worker_setting: str = "Auto",
    stop_event: threading.Event | None = None,
) -> tuple[list[Path], list[float], int, int, int]:
    timestamps = timed_capture_timestamps(details, unit, value)
    if not timestamps:
        raise RuntimeError("The video duration is unavailable, so sparse capture cannot be used.")

    workers = resolve_worker_count(worker_setting, len(timestamps))
    decoder_threads, encoder_threads = parallel_thread_plan(workers)
    outputs = [
        shots_dir / f"frame_{idx + 1:05d}_{format_time(timestamp)}.jpg"
        for idx, timestamp in enumerate(timestamps)
    ]
    log(
        f"Capture engine: sparse timestamp seeking with {workers} parallel FFmpeg worker(s) "
        f"[{normalize_worker_setting(worker_setting)}]; decoder threads={decoder_threads}, "
        f"JPEG threads={encoder_threads} per worker."
    )

    futures = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screenshot") as executor:
        for idx, (timestamp, output) in enumerate(zip(timestamps, outputs)):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Screenshot generation stopped by user.")
            future = executor.submit(
                extract_sparse_screenshot,
                ffmpeg,
                source,
                output,
                timestamp,
                decoder_threads,
                encoder_threads,
                stop_event,
            )
            futures[future] = idx

        completed = 0
        try:
            for future in as_completed(futures):
                if stop_event is not None and stop_event.is_set():
                    for pending in futures:
                        pending.cancel()
                    raise InterruptedError("Screenshot generation stopped by user.")
                future.result()
                completed += 1
                progress.update(completed)
        except Exception:
            for pending in futures:
                pending.cancel()
            raise

    progress.finish(len(outputs))
    return outputs, timestamps, workers, decoder_threads, encoder_threads


def extract_dense_segment(
    ffmpeg: str,
    source: Path,
    segment_dir: Path,
    start_index: int,
    count: int,
    interval_seconds: float,
    decoder_threads: int,
    encoder_threads: int,
    report_progress,
    stop_event: threading.Event,
    user_stop_event: threading.Event | None = None,
) -> list[Path]:
    segment_dir.mkdir(parents=True, exist_ok=True)
    pattern = segment_dir / "frame_%05d.jpg"
    start_timestamp = start_index * interval_seconds
    vf = f"fps=fps=1/{interval_seconds:.12g}:start_time=0:round=up"
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel", "warning",
        "-stats_period", "0.20",
        "-progress", "pipe:1",
        "-nostats",
        "-y",
        "-ss", f"{start_timestamp:.6f}",
        "-threads", str(max(1, int(decoder_threads))),
        "-i", str(source),
        "-map", "0:v:0",
        "-an", "-sn", "-dn",
        "-vf", vf,
        "-frames:v", str(count),
        "-vsync", "vfr",
        "-c:v", "mjpeg",
        "-q:v", "2",
        "-threads", str(max(1, int(encoder_threads))),
        str(pattern),
    ]
    log("FFmpeg segment command:\n" + subprocess.list2cmdline(cmd))
    if user_stop_event is not None and user_stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _register_capture_process(proc)
    messages: list[str] = []
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if user_stop_event is not None and user_stop_event.is_set():
                _stop_process_tree(proc)
                raise InterruptedError("Screenshot generation stopped by user.")
            if stop_event.is_set():
                _stop_process_tree(proc)
                break
            line = raw_line.strip()
            if not line:
                continue
            key, sep, raw_value = line.partition("=")
            if sep and key in FFMPEG_PROGRESS_KEYS:
                if key == "frame":
                    try:
                        report_progress(min(count, int(raw_value.strip())))
                    except Exception:
                        pass
                continue
            messages.append(line)
            if len(messages) > 20:
                messages.pop(0)
        rc = proc.wait()
        if user_stop_event is not None and user_stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if stop_event.is_set() and rc != 0:
            raise RuntimeError("Parallel segment was cancelled after another segment failed.")
    finally:
        _unregister_capture_process(proc)
    if rc != 0:
        detail = "\n".join(messages[-8:]) or f"FFmpeg exit {rc}"
        raise RuntimeError(f"FFmpeg segment at {start_timestamp:.3f}s failed: {detail}")

    files = sorted(segment_dir.glob("frame_*.jpg"))
    if len(files) != count:
        raise RuntimeError(
            f"FFmpeg segment at {start_timestamp:.3f}s created {len(files)} of {count} screenshots."
        )
    report_progress(count)
    return files


def run_segmented_screenshot_capture(
    ffmpeg: str,
    source: Path,
    shots_dir: Path,
    details: dict,
    unit: str,
    value: float,
    progress: ScreenshotProgress,
    worker_setting: str = "Auto",
    user_stop_event: threading.Event | None = None,
) -> tuple[list[Path], list[float], int, int, int]:
    timestamps = timed_capture_timestamps(details, unit, value)
    if not timestamps:
        raise RuntimeError("The video duration is unavailable, so segmented capture cannot be used.")
    interval_seconds = capture_interval_seconds(unit, value)
    requested_workers = resolve_worker_count(worker_setting, len(timestamps))
    # Keep enough work in each process to repay FFmpeg startup and seek costs.
    workers = max(1, min(requested_workers, max(1, len(timestamps) // 12)))
    if workers < 2:
        raise RuntimeError("This capture is too small to benefit from segmented processing.")
    decoder_threads, encoder_threads = parallel_thread_plan(workers)
    ranges = balanced_ranges(len(timestamps), workers)
    workers = len(ranges)
    temp_root = shots_dir / ".parallel_chunks"
    shutil.rmtree(temp_root, ignore_errors=True)
    temp_root.mkdir(parents=True, exist_ok=True)
    log(
        f"Capture engine: {workers} coordinated contiguous FFmpeg pass(es) "
        f"[{normalize_worker_setting(worker_setting)}]; decoder threads={decoder_threads}, "
        f"JPEG threads={encoder_threads} per worker."
    )

    completed_by_segment = [0] * len(ranges)
    progress_lock = threading.Lock()
    segment_stop_event = threading.Event()

    def report(segment_index: int, count: int) -> None:
        with progress_lock:
            completed_by_segment[segment_index] = max(completed_by_segment[segment_index], int(count))
            progress.update(sum(completed_by_segment))

    segment_files: list[list[Path] | None] = [None] * len(ranges)
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screenshot-segment")
    futures = {}
    try:
        try:
            for segment_index, (start_index, count) in enumerate(ranges):
                segment_dir = temp_root / f"segment_{segment_index + 1:02d}"
                future = executor.submit(
                    extract_dense_segment,
                    ffmpeg,
                    source,
                    segment_dir,
                    start_index,
                    count,
                    interval_seconds,
                    decoder_threads,
                    encoder_threads,
                    lambda done, idx=segment_index: report(idx, done),
                    segment_stop_event,
                    user_stop_event,
                )
                futures[future] = segment_index

            try:
                for future in as_completed(futures):
                    if user_stop_event is not None and user_stop_event.is_set():
                        segment_stop_event.set()
                        for pending in futures:
                            pending.cancel()
                        raise InterruptedError("Screenshot generation stopped by user.")
                    segment_index = futures[future]
                    segment_files[segment_index] = future.result()
            except Exception:
                segment_stop_event.set()
                for pending in futures:
                    pending.cancel()
                raise
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
    except Exception:
        shutil.rmtree(temp_root, ignore_errors=True)
        raise

    if user_stop_event is not None and user_stop_event.is_set():
        shutil.rmtree(temp_root, ignore_errors=True)
        raise InterruptedError("Screenshot generation stopped by user.")

    frames: list[Path] = []
    try:
        for segment_index, (start_index, count) in enumerate(ranges):
            if user_stop_event is not None and user_stop_event.is_set():
                raise InterruptedError("Screenshot generation stopped by user.")
            files = segment_files[segment_index]
            if files is None or len(files) != count:
                raise RuntimeError("A parallel capture segment did not return all expected screenshots.")
            for local_index, old in enumerate(files):
                global_index = start_index + local_index
                timestamp = timestamps[global_index]
                new = shots_dir / f"frame_{global_index + 1:05d}_{format_time(timestamp)}.jpg"
                old.replace(new)
                frames.append(new)
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)

    frames.sort()
    progress.finish(len(frames))
    return frames, timestamps, workers, decoder_threads, encoder_threads


def precise_capture_time(seconds: float) -> str:
    """Keep fractional offsets visible rather than rounding them to a second."""
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    whole_seconds, fraction = divmod(milliseconds, 1000)
    hours, remainder = divmod(whole_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    result = f"{hours:02d}-{minutes:02d}-{seconds:02d}"
    return result + (f".{fraction:03d}" if fraction else "")


def schedule_select_expression(details: dict, schedules: list[dict]) -> str:
    """Select the union of schedule crossings with constant work per row.

    Comparing input timestamps, rather than converting seconds to frame
    numbers, also selects the correct first available frame in VFR videos.
    Reference-only rows are removed against the exact plan after decoding.
    """
    from capture_schedules import build_frame_plan, capture_plan_view

    branches = []
    for row in schedules:
        if not row["capture"]:
            continue
        unit = row["unit"]
        if unit == "frames":
            targets = build_frame_plan(details, [row])
            if not targets:
                continue
            offset, interval = int(row["offset"]), int(row["value"])
            branches.append(
                f"gte(n,{offset})*lte(n,{targets[-1]})*not(mod(n-{offset},{interval}))"
            )
        else:
            targets = capture_plan_view(details, [row], exact=False)
            if not targets:
                continue
            scale = 60.0 if unit == "minutes" else 1.0
            interval = float(row["value"]) * scale
            offset = float(row["offset"]) * scale
            last_index = len(targets) - 1
            cutoff = float(details.get("duration") or 0) - float(row["end_offset"]) * scale
            current = f"min({last_index},floor((t-{offset:.17g}+0.0000001)/{interval:.17g}))"
            previous = f"min({last_index},floor((prev_pts*TB-{offset:.17g}+0.0000001)/{interval:.17g}))"
            branches.append(
                f"gte(t,{offset:.17g}-0.0000001)*lt(t,{cutoff:.17g})*if(isnan(prev_pts),1,gt({current},{previous}))"
            )
    if not branches:
        raise ValueError("These schedules do not add any screenshots within this video.")
    return "+".join(f"({branch})" for branch in branches)


def count_source_frames(
    ffprobe: str, source: Path, stop_event: threading.Event | None = None,
) -> int:
    """Count native frames when a container omits its frame-count metadata."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    proc = subprocess.Popen(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-count_frames",
         "-show_entries", "stream=nb_read_frames", "-of", "json", str(source)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _register_capture_process(proc)
    try:
        stdout, stderr = proc.communicate()
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if proc.returncode != 0:
            raise RuntimeError(f"Could not count source frames: {stderr.strip()[-600:]}")
        streams = json.loads(stdout).get("streams") or []
        count = int(streams[0].get("nb_read_frames") or 0) if streams else 0
        if count <= 0:
            raise RuntimeError("The source video's native frame count is unavailable.")
        return count
    finally:
        _unregister_capture_process(proc)


def scheduled_time_windows(details: dict, schedules: list[dict]) -> list[tuple[Fraction, Fraction, Fraction]]:
    windows = []
    for row in schedules:
        if row["capture"]:
            scale = 60 if row["unit"] == "minutes" else 1
            windows.append((Fraction(str(row["offset"])) * scale,
                            Fraction(str(row["value"])) * scale,
                            Fraction(str(details["duration"])) - Fraction(str(row["end_offset"])) * scale))
    return windows


def valid_scheduled_time(target: Fraction, actual: Fraction, windows) -> bool:
    return any(start <= target and (target - start) % interval == 0 and actual < cutoff
               for start, interval, cutoff in windows)


def probe_timestamp_origin(ffprobe: str, source: Path, stop_event=None) -> tuple[Fraction, Fraction]:
    """Read the first native video PTS and the container's seek origin."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#32",
           "-show_entries", "frame=pts,best_effort_timestamp:stream=time_base:format=start_time",
           "-of", "json", str(source)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _register_capture_process(proc)
    try:
        stdout, stderr = proc.communicate()
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if proc.returncode:
            raise RuntimeError(f"Could not read the video's timestamp origin: {stderr[-500:]}")
        data = json.loads(stdout)
        stream = (data.get("streams") or [{}])[0]
        first = (data.get("frames") or [{}])[0]
        pts = first.get("pts", first.get("best_effort_timestamp"))
        if pts is None or not stream.get("time_base"):
            raise RuntimeError("The first native video timestamp is unavailable for parallel capture.")
        origin = int(pts) * Fraction(stream["time_base"])
        container = Fraction(str((data.get("format") or {}).get("start_time") or 0))
        return origin, container
    finally:
        _unregister_capture_process(proc)


class ShowinfoTimestampParser:
    """Read frame fields independently of FFmpeg's logger context name."""

    def __init__(self, time_base: Fraction | None = None):
        self.time_base = time_base
        self.records: list[Fraction] = []
        self.generation_start = 0
        self.reset_pending = False
        self.pending = ""

    def feed(self, line: str) -> tuple[int, Fraction] | None:
        config = re.search(r"config in time_base:\s*(-?\d+)\s*/\s*(\d+)", line)
        if config:
            self.time_base = Fraction(int(config.group(1)), int(config.group(2)))
            self.reset_pending = bool(self.records)
        if self.pending and re.search(r"\bn:\s*\d+\b", line):
            self.pending = ""
        if self.pending:
            line = self.pending + " " + line
        number = re.search(r"\bn:\s*(\d+)\b", line)
        pts = re.search(r"\bpts:\s*(-?\d+)\b", line)
        shown_time = re.search(r"\bpts_time:\s*([^\s]+)", line)
        if number is None:
            return None
        if pts is None and shown_time is None and "showinfo" not in line.lower():
            return None
        if pts is None or (self.time_base is None and shown_time is None):
            self.pending = line[-2048:]
            return None
        self.pending = ""
        raw_index = int(number.group(1))
        if self.reset_pending and raw_index == 0:
            self.generation_start = len(self.records)
        self.reset_pending = False
        index = self.generation_start + raw_index
        timestamp = (int(pts.group(1)) * self.time_base if self.time_base is not None
                     else Fraction(shown_time.group(1)))
        if index < len(self.records):
            if self.records[index] != timestamp:
                raise ValueError(f"Conflicting screenshot timestamp for frame {index}.")
            return None
        if index != len(self.records):
            raise ValueError(f"Screenshot timestamp sequence skipped frame {len(self.records)} (received {index}).")
        if self.records and timestamp < self.records[-1]:
            raise ValueError("Screenshot timestamps moved backward after a filter restart.")
        self.records.append(timestamp)
        return index, timestamp


def capture_stream_time_base(ffmpeg: str, source: Path, stop_event=None) -> Fraction | None:
    """Get the native stream clock without decoding the video."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    try:
        ffprobe = find_ffprobe(ffmpeg)
        proc = subprocess.Popen(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=time_base", "-of", "json", str(source.resolve())],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _register_capture_process(proc)
        try:
            stdout, _stderr = proc.communicate()
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Screenshot generation stopped by user.")
            if proc.returncode == 0:
                stream = (json.loads(stdout).get("streams") or [{}])[0]
                result = Fraction(stream.get("time_base") or "0")
                if result > 0:
                    return result
        finally:
            _unregister_capture_process(proc)
    except InterruptedError:
        raise
    except Exception:
        pass
    return None


def capture_timestamp_filter(time_base: Fraction | None) -> str:
    # A plain relative filename avoids FFmpeg filter escaping problems with
    # Windows drives, backslashes, spaces and Unicode output folder names.
    if time_base is None:
        return "showinfo"
    return (f"settb=expr={time_base.numerator}/{time_base.denominator},showinfo,"
            "metadata=mode=add:key=vsc_capture:value=1,"
            "metadata=mode=print:key=vsc_capture:file=capture_timestamps.txt")


def validate_capture_timestamps(output_dir: Path, files: list[Path], parser: ShowinfoTimestampParser,
                                time_base: Fraction | None, parse_error: str | None,
                                diagnostics: list[str], command: list[str]) -> list[Fraction]:
    """Validate a complete ledger before associating any JPEG with a time."""
    sidecar = output_dir / "capture_timestamps.txt"
    recovered = None
    recovery_error = None
    file_sequence_valid = all(path.name == f"raw_{index + 1:07d}.jpg" for index, path in enumerate(files))
    if sidecar.is_file() and time_base is not None:
        recovery = ShowinfoTimestampParser(time_base)
        try:
            with sidecar.open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    if re.search(r"\bframe:\s*0\b", line) and recovery.records:
                        # Metadata's frame counter restarts when FFmpeg rebuilds
                        # a filter graph. File order is retained and clocks must
                        # remain monotonic; true gaps still fail validation.
                        recovery.reset_pending = True
                    recovery.feed(re.sub(r"\bframe:", "n:", line, count=1))
            if len(recovery.records) == len(files):
                recovered = recovery.records
            else:
                recovery_error = f"sidecar has {len(recovery.records)} timestamp records"
        except (ValueError, ZeroDivisionError) as exc:
            recovery_error = str(exc)
    if not file_sequence_valid:
        parse_error = "JPEG filename sequence is not contiguous from image 1"
        recovery_error = parse_error
        recovered = None
    log_complete = parse_error is None and len(parser.records) == len(files)
    if recovered is not None:
        if log_complete and recovered != parser.records:
            recovery_error = "native sidecar and log timestamps disagree"
        else:
            if not log_complete:
                log(f"Recovered {len(files)} native screenshot timestamps from the capture sidecar; no second decode needed.")
            sidecar.unlink(missing_ok=True)
            return recovered
    if log_complete and recovered is None and recovery_error is None:
        sidecar.unlink(missing_ok=True)
        return parser.records

    capture_root = next((parent.parent for parent in (output_dir, *output_dir.parents)
                         if parent.name == "screenshots"), output_dir)
    capture_root.mkdir(parents=True, exist_ok=True)
    diagnostic_path = capture_root / f"capture_timestamp_error_{output_dir.name}.txt"
    reason = (f"Created JPEGs: {len(files)}; log timestamp records: {len(parser.records)}. "
              f"{parse_error or ''} {recovery_error or ''}").strip()
    diagnostic_path.write_text(reason + "\n\nCommand:\n" + subprocess.list2cmdline(command)
                               + "\n\nFFmpeg diagnostic samples:\n" + "\n".join(diagnostics),
                               encoding="utf-8")
    if sidecar.is_file():
        shutil.copy2(sidecar, capture_root / f"capture_timestamp_sidecar_{output_dir.name}.txt")
    raise RuntimeError(f"Screenshot timestamps could not be verified. {reason} Details saved to {diagnostic_path}.")


def capture_scheduled_range(
    ffmpeg: str, source: Path, segment_dir: Path, expression: str,
    start: float, end: float, origin: Fraction, container: Fraction,
    decoder_threads: int, encoder_threads: int, local_targets: list[Fraction],
    windows, report, cancel_event: threading.Event, user_stop_event=None,
) -> list[tuple[Path, Fraction]]:
    from bisect import bisect_right

    segment_dir.mkdir(parents=True, exist_ok=True)
    # Seek a millisecond before the boundary to avoid microsecond rounding
    # discarding a frame exactly on a fractional segment boundary.
    seek = max(0.0, start + float(origin - container) - 0.001)
    span = end + float(origin - container) - seek
    shift = f"round(({origin.numerator}/{origin.denominator})/TB)"
    time_base = capture_stream_time_base(ffmpeg, source, user_stop_event)
    vf = f"setpts=PTS-{shift},select='({expression})*gte(t,{start:.17g}-0.0000001)*lt(t,{end:.17g})'," + capture_timestamp_filter(time_base)
    ffmpeg_command = str(Path(ffmpeg).resolve()) if Path(ffmpeg).is_file() else ffmpeg
    cmd = [ffmpeg_command, "-hide_banner", "-loglevel", "info",
           "-nostats", "-y", "-copyts", "-ss", f"{seek:.9f}",
           "-t", f"{max(span, 0.000001):.9f}", "-threads", str(decoder_threads), "-i", str(source),
           "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf, "-vsync", "0",
           "-c:v", "mjpeg", "-q:v", "2", "-threads", str(encoder_threads),
           str((segment_dir / "raw_%07d.jpg").resolve())]
    cmd[cmd.index("-i") + 1] = str(source.resolve())

    def check_stop():
        if user_stop_event is not None and user_stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if cancel_event.is_set():
            raise RuntimeError("A parallel screenshot segment was cancelled.")

    check_stop()
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                            cwd=str(segment_dir.resolve()),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _register_capture_process(proc)
    parser = ShowinfoTimestampParser(time_base)
    parse_error = None
    messages = []
    cursor = done = 0
    local_floats = [float(value) for value in local_targets]
    try:
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            check_stop()
            line = raw_line.strip()
            messages.append(line)
            if len(messages) > 96:
                messages.pop(32)
            parsed = None
            if parse_error is None:
                try:
                    parsed = parser.feed(line)
                except (ValueError, ZeroDivisionError) as exc:
                    parse_error = str(exc)
            if parsed is not None:
                _index, timestamp = parsed
                next_cursor = bisect_right(local_floats, float(timestamp) + 0.0000001)
                if any(valid_scheduled_time(local_targets[index], timestamp, windows)
                       for index in range(cursor, next_cursor)):
                    done += 1
                    report(done)
                cursor = next_cursor
                continue
            key, sep, _value = line.partition("=")
            if sep and key in FFMPEG_PROGRESS_KEYS:
                continue
        rc = proc.wait()
        check_stop()
        if rc:
            raise RuntimeError("Parallel screenshot capture failed: " + "\n".join(messages[-8:]))
    except Exception:
        _stop_process_tree(proc)
        raise
    finally:
        _unregister_capture_process(proc)
        if proc.stderr is not None:
            proc.stderr.close()
    files = sorted(segment_dir.glob("raw_*.jpg"))
    actual = validate_capture_timestamps(segment_dir, files, parser, time_base, parse_error, messages, cmd)
    return list(zip(files, actual))


def run_parallel_scheduled_capture(
    ffmpeg: str, ffprobe: str, source: Path, shots_dir: Path, details: dict,
    schedules: list[dict], progress: ScreenshotProgress, worker_setting: str,
    stop_event=None,
) -> tuple[list[Path], list[float], list[float], None, int, int, int]:
    from bisect import bisect_right
    from capture_schedules import build_capture_plan_exact

    targets = build_capture_plan_exact(details, schedules)
    workers = min(resolve_worker_count(worker_setting, len(targets)), max(1, len(targets) // 12))
    if workers < 2:
        raise RuntimeError("This screenshot plan is too small for parallel processing.")
    origin, container = probe_timestamp_origin(ffprobe, source, stop_event)
    decoder_threads, encoder_threads = parallel_thread_plan(workers)
    expression = schedule_select_expression(details, schedules)
    windows = scheduled_time_windows(details, schedules)
    last_time = max(float(cutoff) for _start, _interval, cutoff in windows)
    ranges = balanced_ranges(len(targets), workers)
    temp_root = shots_dir / ".parallel_chunks"
    cancel_event = threading.Event()
    counts = [0] * workers
    lock = threading.RLock()

    def report(index, done):
        with lock:
            counts[index] = done
            progress.update(sum(counts))

    log(f"Capture engine: {workers} contiguous FFmpeg ranges; every range combines all schedules.")
    collected = []
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="schedule-range")
    futures = []
    try:
        for index, (start_index, count) in enumerate(ranges):
            start = float(targets[start_index])
            end = float(targets[ranges[index + 1][0]]) if index + 1 < len(ranges) else last_time
            futures.append(executor.submit(
                capture_scheduled_range, ffmpeg, source, temp_root / f"segment_{index + 1:02d}",
                expression, start, end, origin, container, decoder_threads, encoder_threads,
                targets[start_index:start_index + count], windows,
                lambda done, idx=index: report(idx, done), cancel_event, stop_event,
            ))
        for future in as_completed(futures):
            collected.extend(future.result())
    except Exception:
        cancel_event.set()
        for future in futures:
            future.cancel()
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    collected.sort(key=lambda item: item[1])
    floats = [float(target) for target in targets]
    cursor = 0
    previous_actual = None
    frames, timestamps, actual_timestamps = [], [], []
    try:
        for raw, actual in collected:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Screenshot generation stopped by user.")
            if actual == previous_actual:
                continue
            previous_actual = actual
            end_cursor = bisect_right(floats, float(actual) + 0.0000001)
            requested = next((targets[index] for index in range(cursor, end_cursor)
                              if valid_scheduled_time(targets[index], actual, windows)), None)
            cursor = end_cursor
            if requested is None:
                continue
            destination = shots_dir / f"frame_{len(frames) + 1:05d}_{precise_capture_time(float(requested))}.jpg"
            raw.replace(destination)
            frames.append(destination)
            timestamps.append(float(requested))
            actual_timestamps.append(float(actual))
        if not frames:
            raise RuntimeError("No native video frames were available inside the requested capture windows.")
        progress.finish(len(frames))
        return frames, timestamps, actual_timestamps, None, workers, decoder_threads, encoder_threads
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def run_scheduled_screenshot_capture(
    ffmpeg: str,
    source: Path,
    shots_dir: Path,
    details: dict,
    schedules: list[dict],
    progress: ScreenshotProgress,
    decoder_threads: int,
    encoder_threads: int,
    stop_event: threading.Event | None = None,
) -> tuple[list[Path], list[float], list[float], list[int] | None]:
    """Decode once for all schedules; retain each native video frame once."""
    from bisect import bisect_right
    from capture_schedules import build_frame_plan, capture_plan_view

    frame_mode = schedules[0]["unit"] == "frames"
    desired = build_frame_plan(details, schedules) if frame_mode else capture_plan_view(details, schedules, exact=False)
    desired_exact = None if frame_mode else capture_plan_view(details, schedules, exact=True)
    time_windows = scheduled_time_windows(details, schedules) if not frame_mode else []
    if not desired:
        raise ValueError("These schedules do not add any screenshots within this video. Change the spacing or offsets.")
    broad_frame_plan = (
        build_frame_plan(details, [row for row in schedules if row["capture"]])
        if frame_mode else None
    )
    desired_frames = set(desired) if frame_mode else None
    selection = schedule_select_expression(details, schedules)
    # showinfo is applied after selection, so its work and output scale with
    # the screenshots rather than with every decoded source frame.
    time_base = capture_stream_time_base(ffmpeg, source, stop_event)
    vf = f"setpts=PTS-STARTPTS,select='{selection}'," + capture_timestamp_filter(time_base)
    pattern = (shots_dir / "raw_%07d.jpg").resolve()
    input_limit = [] if frame_mode else ["-t", f"{max(float(window[2]) for window in time_windows):.9f}"]
    cmd = [
        str(Path(ffmpeg).resolve()) if Path(ffmpeg).is_file() else ffmpeg,
        "-hide_banner", "-loglevel", "info", "-nostats", "-y", *input_limit,
        "-threads", str(max(1, decoder_threads)),
        "-i", str(source.resolve()), "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
        "-vsync", "0", "-c:v", "mjpeg", "-q:v", "2",
        "-threads", str(max(1, encoder_threads)), str(pattern),
    ]
    log("Capture engine: one FFmpeg decode for all screenshot schedules; exact overlaps are saved once.")
    log("FFmpeg command:\n" + subprocess.list2cmdline(cmd))
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError("Screenshot generation stopped by user.")
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", bufsize=1,
        cwd=str(shots_dir.resolve()),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    _register_capture_process(proc)
    actual_times: list[float] = []
    retained: list[tuple[int, float, float, int | None]] = []
    next_desired = 0
    parser = ShowinfoTimestampParser(time_base)
    parse_error = None
    messages = []
    try:
        assert proc.stderr is not None
        for raw_line in proc.stderr:
            if stop_event is not None and stop_event.is_set():
                _stop_process_tree(proc)
                raise InterruptedError("Screenshot generation stopped by user.")
            line = raw_line.strip()
            messages.append(line)
            if len(messages) > 96:
                messages.pop(32)
            parsed = None
            if parse_error is None:
                try:
                    parsed = parser.feed(line)
                except (ValueError, ZeroDivisionError) as exc:
                    parse_error = str(exc)
            if parsed is not None:
                raw_index, actual_exact = parsed
                actual = float(actual_exact)
                actual_times.append(actual)
                if frame_mode:
                    if broad_frame_plan is None or raw_index >= len(broad_frame_plan):
                        raise RuntimeError("Source-frame metadata does not match the screenshot plan.")
                    source_frame = broad_frame_plan[raw_index]
                    if source_frame in desired_frames:
                        retained.append((raw_index, actual, actual, source_frame))
                        progress.update(len(retained))
                else:
                    stop = bisect_right(desired, actual + 0.0000001)
                    if stop > next_desired:
                        # Several requested times can map to the same real
                        # frame in a very low-rate/VFR video. Save it once.
                        candidate = next((desired_exact[index] for index in range(next_desired, stop)
                                          if valid_scheduled_time(desired_exact[index], actual_exact, time_windows)), None)
                        next_desired = stop
                        if candidate is not None:
                            retained.append((raw_index, float(candidate), actual, None))
                            progress.update(len(retained))
                continue
            key, sep, _value = line.partition("=")
            if sep and key in FFMPEG_PROGRESS_KEYS:
                continue
        rc = proc.wait()
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        if rc != 0:
            raise RuntimeError("FFmpeg could not capture these schedules: " + "\n".join(messages[-8:]))
    except Exception:
        _stop_process_tree(proc)
        raise
    finally:
        _unregister_capture_process(proc)
        if proc.stderr is not None:
            proc.stderr.close()

    raw_frames = sorted(shots_dir.glob("raw_*.jpg"))
    verified = validate_capture_timestamps(shots_dir, raw_frames, parser, time_base, parse_error, messages, cmd)
    if len(verified) != len(actual_times) or parse_error is not None:
        retained = []
        next_desired = 0
        actual_times = [float(value) for value in verified]
        for raw_index, actual_exact in enumerate(verified):
            actual = float(actual_exact)
            if frame_mode:
                if broad_frame_plan is None or raw_index >= len(broad_frame_plan):
                    raise RuntimeError("Source-frame metadata does not match the verified screenshot plan.")
                source_frame = broad_frame_plan[raw_index]
                if source_frame in desired_frames:
                    retained.append((raw_index, actual, actual, source_frame))
            else:
                stop = bisect_right(desired, actual + 0.0000001)
                candidate = next((desired_exact[index] for index in range(next_desired, stop)
                                  if valid_scheduled_time(desired_exact[index], actual_exact, time_windows)), None)
                next_desired = stop
                if candidate is not None:
                    retained.append((raw_index, float(candidate), actual, None))
    if not retained:
        raise RuntimeError("No video frames were available at the requested screenshot times.")
    kept_indices = {item[0] for item in retained}
    for index, path in enumerate(raw_frames):
        if index not in kept_indices:
            path.unlink()
    frames, timestamps, actual_timestamps = [], [], []
    source_frames = [] if frame_mode else None
    for output_index, (raw_index, requested, actual, source_frame) in enumerate(retained, start=1):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Screenshot generation stopped by user.")
        frame_suffix = f"_src{source_frame:07d}" if source_frame is not None else ""
        destination = shots_dir / f"frame_{output_index:05d}{frame_suffix}_{precise_capture_time(requested)}.jpg"
        raw_frames[raw_index].replace(destination)
        frames.append(destination)
        timestamps.append(requested)
        actual_timestamps.append(actual)
        if source_frames is not None:
            source_frames.append(source_frame)
    if len(retained) < len(desired):
        log(f"{len(desired)} requested times map to {len(retained)} distinct available video frames.")
    progress.finish(len(frames))
    return frames, timestamps, actual_timestamps, source_frames


def create_index(capture_dir: Path, title: str, frames: list[Path], timestamps: list[float], unit: str, value: float, source_fps: float = 0.0, description: str | None = None, actual_timestamps: list[float] | None = None, source_frames: list[int] | None = None) -> None:
    desc = description or capture_label(unit, value)
    if unit == "frames" and source_fps > 0:
        desc += f" · source ≈ {source_fps:.3f} fps"
    index_path = capture_dir / "index.html"
    with index_path.open("w", encoding="utf-8", newline="") as out:
        out.write(f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)} screenshots</title><style>
body{{font-family:Segoe UI,Arial,sans-serif;background:#11151b;color:#eee;margin:0;padding:24px}}h1{{font-size:22px}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}}.card{{color:#ddd;text-decoration:none;background:#1a2029;border:1px solid #343e4d;border-radius:9px;overflow:hidden}}.card img{{display:block;width:100%;height:auto}}.card span{{display:block;padding:8px 10px;font-variant-numeric:tabular-nums}}</style></head><body><h1>{html.escape(title)}</h1><p>{len(frames)} screenshots · {html.escape(desc)}</p><div class="grid">''')
        for idx, p in enumerate(frames):
            ts = timestamps[idx] if idx < len(timestamps) else 0.0
            label = precise_capture_time(ts).replace("-", ":")
            rel = f"screenshots/{p.name}"
            extra = ""
            if unit == "frames":
                source_frame = source_frames[idx] if source_frames is not None else idx * int(value)
                extra = f" · source frame {source_frame}"
            elif actual_timestamps is not None and abs(actual_timestamps[idx] - ts) > 0.001:
                extra = f" · video frame {precise_capture_time(actual_timestamps[idx]).replace('-', ':')}"
            out.write(
                f'<a class="card" href="{html.escape(rel)}"><img loading="lazy" '
                f'src="{html.escape(rel)}"><span>{label}{html.escape(extra)}</span></a>'
            )
        out.write("</div></body></html>")




def plural_text(count: int, word: str) -> str:
    return f"{count:,} {word}" + ("" if count == 1 else ("es" if word.endswith(("s", "ch")) else "s"))


def human_duration(seconds: float | int | None) -> str:
    try:
        total = max(0, int(round(float(seconds or 0))))
    except Exception:
        total = 0
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h:d}:{m:02d}:{sec:02d}"
    return f"{m:d}:{sec:02d}"


def human_eta(seconds: float | int | None) -> str:
    try:
        total = max(0, int(round(float(seconds or 0))))
    except Exception:
        return "unknown"
    if total < 60:
        return f"{total}s"
    h, rem = divmod(total, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    return f"{m}m {sec:02d}s"


def scan_details_from_info(info: dict) -> dict:
    formats = playable_video_formats(info)
    best = max(
        formats or [{}],
        key=lambda f: (int(f.get("height") or 0), float(f.get("fps") or 0), float(f.get("tbr") or 0)),
    )
    duration = float(info.get("duration") or best.get("duration") or 0)
    fps = float(best.get("fps") or info.get("fps") or 0)
    frame_count = 0
    if fps > 0 and duration > 0:
        frame_count = max(1, int(round(fps * duration)))
    return {
        "width": int(best.get("width") or info.get("width") or 0),
        "height": int(best.get("height") or info.get("height") or 0),
        "fps": fps,
        "duration": duration,
        "size": 0,
        "frame_count": frame_count,
    }


def performance_profile_keys(details: dict, unit: str, value: float, worker_setting: str, schedules=None) -> list[str]:
    from capture_schedules import normalize_schedules

    height = int(details.get("height") or 0)
    if height >= 2160:
        bucket = "2160+"
    elif height >= 1440:
        bucket = "1440"
    elif height >= 1080:
        bucket = "1080"
    elif height >= 720:
        bucket = "720"
    elif height > 0:
        bucket = "sd"
    else:
        bucket = "unknown"
    value_text = f"{float(value):g}"
    workers = normalize_worker_setting(worker_setting)
    rows = normalize_schedules(schedules, unit, value)
    if not (len(rows) == 1 and rows[0]["capture"]
            and rows[0]["offset"] == 0 and rows[0]["end_offset"] == 0):
        fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        domain = "frames" if rows[0]["unit"] == "frames" else "time"
        return [f"schedules|{fingerprint}|{workers}|{bucket}",
                f"schedules|{fingerprint}|{workers}", f"schedules-family|{domain}|{workers}|{bucket}"]
    unit, value = rows[0]["unit"], rows[0]["value"]
    value_text = f"{float(value):g}"
    return [
        f"exact|{unit}|{value_text}|{workers}|{bucket}",
        f"family|{unit}|{workers}|{bucket}",
        f"broad|{unit}|{workers}",
        "global",
    ]


def performance_workload(details: dict, unit: str, value: float, worker_setting: str,
                         images: int, schedules=None) -> dict:
    """Describe decoder work separately from the number of JPEG outputs."""
    from capture_schedules import normalize_schedules

    rows = normalize_schedules(schedules, unit, value)
    active = [row for row in rows if row["capture"]]
    frames = rows[0]["unit"] == "frames"
    duration = max(0.0, float(details.get("duration") or 0))
    fps = max(0.0, float(details.get("fps") or 0))
    frame_total = int(details.get("frame_count") or round(duration * fps))
    bounds = []
    intervals = []
    for row in active:
        scale = 60.0 if row["unit"] == "minutes" else 1.0
        interval = float(row["value"]) * scale
        start = float(row["offset"]) * scale
        end = (frame_total if frames else duration) - float(row["end_offset"]) * scale
        if end > start:
            bounds.append((start, end))
            intervals.append(interval)
    first = min((start for start, _end in bounds), default=0.0)
    last = max((end for _start, end in bounds), default=0.0)
    span = max(0.0, last - first)
    interval = min(intervals, default=float(value) * (60 if unit == "minutes" else 1))
    legacy = (len(rows) == 1 and rows[0]["capture"] and
              rows[0]["offset"] == 0 and rows[0]["end_offset"] == 0)
    workers = resolve_worker_count(worker_setting, max(1, images))
    sparse = legacy and should_use_sparse_capture(details, rows[0]["unit"], rows[0]["value"], images)
    segmented = ((not frames) and (
        should_use_segmented_capture(details, rows[0]["unit"], rows[0]["value"], images, workers)
        if legacy else workers >= 2 and images >= 40 and duration >= 60 and duration / max(1, images) >= 0.5
    ))
    # A sequential decoder still reads the intro even if screenshots begin
    # later. Parallel ranges seek to the first requested screenshot instead.
    decoded = span if segmented else last
    if frames:
        decoded = decoded / fps if fps > 0 else duration
    return {
        "domain": "frames" if frames else "time",
        "engine": "sparse_seek" if sparse else "dense_decode",
        "images": float(images),
        "duration_seconds": decoded,
        "sampling_span": span,
        "interval": interval,
        "effective_interval": span / max(1, images) if span > 0 else interval,
        "height": float(details.get("height") or 0),
    }


def performance_entry_rate(entry: dict) -> float:
    try:
        rate = float(entry.get("ema_images_per_second") or 0)
        return rate if math.isfinite(rate) and rate > 0 else 0.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def performance_entry_workload(key: str, entry: dict) -> dict | None:
    """Read newer descriptors, or recover an old exact interval measurement."""
    stored = entry.get("ema_workload")
    if isinstance(stored, dict) and stored.get("domain") in {"time", "frames"}:
        try:
            result = dict(stored)
            for name in ("images", "duration_seconds", "sampling_span", "interval", "effective_interval", "height"):
                result[name] = float(result.get(name) or 0)
            if result["images"] > 0 and result["effective_interval"] > 0:
                return result
        except (ValueError, TypeError, OverflowError):
            pass
    parts = key.split("|")
    if len(parts) != 5 or parts[0] != "exact" or parts[1] not in {"seconds", "minutes", "frames"}:
        return None
    try:
        interval = float(parts[2]) * (60.0 if parts[1] == "minutes" else 1.0)
        samples = max(1, int(entry.get("samples") or 1))
        images = float(entry.get("images") or 0) / samples
        if interval <= 0 or images <= 0:
            return None
        domain = "frames" if parts[1] == "frames" else "time"
        span = interval * images
        height = {"sd": 480, "720": 720, "1080": 1080, "1440": 1440, "2160+": 2160}.get(parts[4], 0)
        return {
            "domain": domain,
            "engine": "sparse_seek" if domain == "time" and interval >= 8 and images <= 10000 else "dense_decode",
            "images": images, "duration_seconds": span if domain == "time" else 0.0,
            "sampling_span": span, "interval": interval,
            "effective_interval": interval, "height": float(height),
        }
    except (ValueError, TypeError, OverflowError):
        return None


def estimate_from_performance(entry: dict, current: dict, reference: dict | None = None) -> float | None:
    rate = performance_entry_rate(entry)
    if rate <= 0:
        return None
    estimate = current["images"] / rate
    if reference and reference["domain"] == current["domain"]:
        if (reference.get("engine") == "dense_decode" and current["engine"] == "dense_decode"
                and reference["duration_seconds"] > 0 and current["duration_seconds"] > 0):
            reference_seconds = float(entry.get("ema_elapsed_seconds") or reference["images"] / rate)
            # Decode the covered video once, then write the unique JPEGs. The
            # weighting is an inference until the new settings are measured.
            estimate = reference_seconds * (
                0.75 * current["duration_seconds"] / reference["duration_seconds"]
                + 0.25 * current["images"] / reference["images"]
            )
        if reference["height"] > 0 and current["height"] > 0:
            estimate *= min(8.0, max(0.25, (current["height"] / reference["height"]) ** 1.5))
    return max(0.0, estimate) if math.isfinite(estimate) else None


def load_performance_history() -> dict:
    try:
        data = json.loads(PERFORMANCE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("profiles"), dict):
            return data
    except FileNotFoundError:
        pass
    except Exception as exc:
        log(f"Warning: could not read performance history: {exc}")
    return {"version": 2, "profiles": {}, "download_profiles": {}, "download_benchmarks": []}


def save_performance_history(data: dict) -> bool:
    try:
        tmp = PERFORMANCE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        tmp.replace(PERFORMANCE_FILE)
        return True
    except Exception as exc:
        log(f"Warning: could not save performance history: {exc}")
        return False


def record_performance(details: dict, unit: str, value: float, worker_setting: str, images: int, elapsed_seconds: float, schedules=None) -> None:
    images = max(0, int(images or 0))
    elapsed_seconds = float(elapsed_seconds or 0)
    if images <= 0 or not math.isfinite(elapsed_seconds) or elapsed_seconds <= 0:
        return
    rate = images / elapsed_seconds
    workload = performance_workload(details, unit, value, worker_setting, images, schedules)
    with PERFORMANCE_LOCK:
        history = load_performance_history()
        profiles = history.setdefault("profiles", {})
        for key in performance_profile_keys(details, unit, value, worker_setting, schedules):
            entry = profiles.setdefault(key, {"samples": 0, "images": 0, "seconds": 0.0, "ema_images_per_second": rate})
            samples = int(entry.get("samples") or 0)
            old_ema = float(entry.get("ema_images_per_second") or rate)
            alpha = 0.30 if samples else 1.0
            prior_work = performance_entry_workload(key, entry) or {}
            prior_elapsed = float(entry.get("ema_elapsed_seconds") or
                                  (prior_work.get("images", 0) / old_ema if old_ema > 0 else 0) or elapsed_seconds)
            entry["ema_images_per_second"] = (alpha * rate) + ((1.0 - alpha) * old_ema)
            entry["samples"] = samples + 1
            entry["images"] = int(entry.get("images") or 0) + images
            entry["seconds"] = float(entry.get("seconds") or 0) + elapsed_seconds
            entry["ema_elapsed_seconds"] = alpha * elapsed_seconds + (1.0 - alpha) * prior_elapsed
            mixed = {"domain": workload["domain"], "engine": workload["engine"]}
            for field, current in workload.items():
                if isinstance(current, (float, int)):
                    previous = float(prior_work.get(field) or current)
                    mixed[field] = alpha * current + (1.0 - alpha) * previous
            entry["ema_workload"] = mixed
            entry["updated_at"] = time.time()
        history["updated_at"] = time.time()
        save_performance_history(history)


def predict_capture_seconds(details: dict, unit: str, value: float, worker_setting: str, images: int, schedules=None) -> tuple[float | None, str | None]:
    images = max(0, int(images or 0))
    if images <= 0:
        return 0.0, "no screenshots"
    with PERFORMANCE_LOCK:
        history = load_performance_history()
    profiles = history.get("profiles") or {}
    current = performance_workload(details, unit, value, worker_setting, images, schedules)
    keys = performance_profile_keys(details, unit, value, worker_setting, schedules)
    # Exact settings take priority, including offset-specific measurements.
    exact_keys = keys[:2] if keys[0].startswith("schedules|") else keys[:1]
    for key in exact_keys:
        entry = profiles.get(key)
        if not isinstance(entry, dict):
            continue
        estimate = estimate_from_performance(entry, current, performance_entry_workload(key, entry))
        if estimate is not None:
            return estimate, "matching settings"

    # Reuse measured intervals even when the offset, units or worker setting
    # changed. Never assume that twice as many workers makes it twice as fast.
    workers = normalize_worker_setting(worker_setting)
    candidates = []
    for key, entry in profiles.items():
        if not isinstance(entry, dict) or performance_entry_rate(entry) <= 0:
            continue
        reference = performance_entry_workload(key, entry)
        if reference is None or reference["domain"] != current["domain"]:
            continue
        parts = key.split("|")
        if parts[0] == "exact":
            entry_workers = parts[3]
            specificity = 0.0
        elif parts[0] == "schedules":
            entry_workers = parts[2]
            specificity = 0.02
        elif parts[0] in {"family", "broad", "schedules-family"}:
            entry_workers = parts[2]
            specificity = 0.1
        else:
            continue
        target_interval = max(0.000001, current["effective_interval"])
        reference_interval = max(0.000001, reference["effective_interval"])
        score = abs(math.log2(target_interval / reference_interval)) + specificity
        score += 0.20 if entry_workers != workers else 0.0
        score += 0.75 if reference.get("engine") != current["engine"] else 0.0
        if reference["height"] > 0 and current["height"] > 0:
            score += abs(math.log2(current["height"] / reference["height"])) * 0.5
        estimate = estimate_from_performance(entry, current, reference)
        if estimate is not None:
            candidates.append((score, -int(entry.get("samples") or 0), estimate, reference))
    if candidates:
        candidates.sort(key=lambda row: row[:2])
        _score, _samples, estimate, reference = candidates[0]
        interval = reference["interval"]
        suffix = "frame" if current["domain"] == "frames" else "second"
        return estimate, f"{interval:g}-{suffix} history (inferred)"

    # Older family/global aggregates lack interval metadata. They remain a
    # useful final fallback rather than forcing an unnecessary calibration.
    fallback = list(dict.fromkeys(keys[len(exact_keys):] + [
        f"family|{unit}|{workers}|{keys[0].split('|')[-1]}",
        f"broad|{unit}|{workers}", "global",
    ]))
    for key in fallback:
        entry = profiles.get(key)
        if isinstance(entry, dict):
            estimate = estimate_from_performance(entry, current)
            if estimate is not None:
                return estimate, "overall history" if key == "global" else "similar settings (inferred)"
    return None, None


def record_download_benchmark(report: dict) -> dict:
    """Retain old history and learn configurations separately for each count."""
    assessment = assess_benchmark(report)
    report["assessment"] = assessment
    winner = assessment["winner"]
    report["preference_saved"] = bool(winner)
    report["history_saved"] = True
    fmt = report.get("format") or {}
    with PERFORMANCE_LOCK:
        history = load_performance_history()
        history["version"] = max(3, int(history.get("version") or 1))
        now = time.time()
        if fmt.get("format_id"):
            for key in download_profile_keys(fmt):
                entry = history.setdefault("download_profiles", {}).setdefault(key, {"benchmarks": 0, "methods": {}})
                if report.get("state") == "completed":
                    # A complete six-test sweep is ONE benchmark, not six samples
                    # of the same setting. Each configuration has its own history.
                    entry["benchmarks"] = int(entry.get("benchmarks") or 0) + 1
                    entry["matrix_runs"] = int(entry.get("matrix_runs") or 0) + 1
                if winner:
                    configs = entry.setdefault("configurations", {})
                    for result in report["results"]:
                        if not result.get("success") or not result.get("verified"):
                            continue
                        rate = float(result["avg_bps"])
                        row = configs.setdefault(result["test_id"], {"samples": 0, "bytes": 0, "seconds": 0.0, "ema_bps": rate})
                        samples = int(row.get("samples") or 0)
                        alpha = 0.35 if samples else 1.0
                        row.update({
                            "method": result["method"], "connections": int(result["connections"]),
                            "ema_bps": alpha * rate + (1.0 - alpha) * float(row.get("ema_bps") or rate),
                            "samples": samples + 1,
                            "bytes": int(row.get("bytes") or 0) + int(result["bytes"]),
                            "seconds": float(row.get("seconds") or 0) + float(result["elapsed_seconds"]),
                            "last_avg_bps": rate, "last_peak_bps": float(result["peak_bps"]),
                            "updated_at": now,
                        })
                    entry.update({
                        "preferred_method": winner["method"],
                        "preferred_connections": winner["connections"],
                        "preferred_configuration": winner["test_id"],
                        "selection_source": "connection_matrix",
                        "last_bytes_match": assessment["bytes_match"],
                        "last_hashes_match": assessment["hashes_match"],
                        "format": dict(fmt), "updated_at": now,
                    })
                    pair = next((row for row in assessment["comparisons"] if row["connections"] == winner["connections"]), None)
                    entry["last_speed_ratio"] = pair["speed_ratio"] if pair else None
        rows = history.setdefault("download_benchmarks", [])
        rows.append(copy.deepcopy(report))
        if len(rows) > 100:
            del rows[:-100]
        history["updated_at"] = now
        saved = save_performance_history(history)
        report["history_saved"] = bool(saved)
        report["preference_saved"] = bool(winner and saved)
    return assessment


def prior_download_benchmark_count(fmt: dict) -> int:
    try:
        with PERFORMANCE_LOCK:
            history = load_performance_history()
        profiles = history.get("download_profiles") or {}
        exact = profiles.get(download_profile_keys(fmt)[0]) or {}
        return int(exact.get("benchmarks") or 0)
    except Exception:
        return 0


class ToolTip:
    def __init__(self, widget, text: str, delay: int = 550):
        self.widget = widget
        self.text = text
        self.delay = delay
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._enter, add="+")
        widget.bind("<Leave>", self._leave, add="+")
        widget.bind("<ButtonPress>", self._leave, add="+")

    def _enter(self, _event=None):
        self._cancel()
        self._after = self.widget.after(self.delay, self._show)

    def _leave(self, _event=None):
        self._cancel()
        self._hide()

    def _cancel(self):
        if self._after is not None:
            try:
                self.widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self):
        self._after = None
        if self._tip is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x}+{y}")
            ttk.Label(tip, text=self.text, padding=(7, 4), relief="solid", borderwidth=1, wraplength=360).pack()
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self):
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None

class ScrollablePage(ttk.Frame):
    def __init__(self, master):
        super().__init__(master)
        self.canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.content = ttk.Frame(self.canvas, padding=14)
        self.window = self.canvas.create_window((0, 0), window=self.content, anchor="nw")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scrollbar.pack(side="right", fill="y")
        self.content.bind("<Configure>", self._sync_region)
        self.canvas.bind("<Configure>", self._sync_width)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _sync_region(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _sync_width(self, event):
        self.canvas.itemconfigure(self.window, width=event.width)

    def _bind_wheel(self, _event=None):
        self.canvas.bind_all("<MouseWheel>", self._wheel)

    def _unbind_wheel(self, _event=None):
        self.canvas.unbind_all("<MouseWheel>")

    def _wheel(self, event):
        if isinstance(event.widget, tk.Listbox):
            return
        delta = int(-1 * (event.delta / 120)) if event.delta else 0
        if delta:
            self.canvas.yview_scroll(delta, "units")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Video Screenshot Compiler — {APP_BUILD}")
        self.resizable(True, True)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(1280, max(840, int(sw * .88)))}x{min(920, max(620, int(sh * .88)))}")
        self.minsize(840, 620)

        self.q = queue.Queue()
        self.items: list[dict] = []
        self.settings = load_settings()
        self.download_running = False
        self.benchmark_running = False
        self.benchmark_report_folder = None
        self.capture_running = False
        self.download_stop_requested = threading.Event()
        self.capture_stop_requested = threading.Event()
        self.capture_requests: queue.Queue = queue.Queue()
        self.capture_pending_ids: set[str] = set()
        self._auto_project_dir: Path | None = None
        self._auto_project_active = False
        self._auto_group_expected_finalize = False
        self._shared_groups: dict[str, list[dict]] = {}
        self._playlist_jobs: dict[str, dict] = {}  # placeholder row id -> reading state
        self._preparing: set[str] = set()          # local videos being checked
        self._select_when_ready: set[str] = set()  # loaded in Step 2; select once ready
        self._shot_bytes: dict[tuple, float] = {}   # (file, size, mtime) -> average screenshot bytes; 0 = unknown
        self._shot_bytes_pending: set[tuple] = set()
        self._shot_sampler_queue: queue.Queue = queue.Queue()
        self._shot_sampler_started = False
        self._loading_options = False
        self._paste_open = False
        self._main_controls: list[tk.Widget] = []
        self._screenshot_controls: list[tk.Widget] = []
        self.ai_requests: queue.Queue = queue.Queue()
        self.ai_pending_ids: set[str] = set()
        self.ai_running = False
        self.ai_stop_requested = threading.Event()
        self._ai_after_download: set[str] = set()  # make a pack once Step 1 has downloaded these
        self._ai_seen_ids: set[str] = set()
        self.find_stop_requested = threading.Event()
        self.find_running = False
        self.find_saving = False
        self.find_searching = False
        self._find_after_download: set[str] = set()  # read once Step 1 has downloaded these
        self._find_queue: list[str] = []              # ready videos waiting for the next reading run
        self._find_seen_ids: set[str] = set()
        self._find_states: dict[str, str] = {}        # item id -> live reading state
        self._find_keys: dict[tuple, str] = {}         # (file, size) -> index key
        self._find_run_ids: set[str] = set()          # videos in the reading run now going
        self._find_run_stop = threading.Event()        # stops only the reading run now going
        self._find_run_obj = None                      # that run (screen_text.ReadRun), once it has started
        self._find_save_stop = threading.Event()
        self._find_placed: set = set()                 # (index folder, file) pairs already checked for a move
        self._find_preview_job = None
        self._find_then_save = None                    # "Find and save": the searches, once reading is done
        self.find_store = screen_text.IndexStore()
        self.find_results: list = []
        self.find_terms_used: list[str] = []
        self.find_last_folder = None
        self._find_preview_token = 0
        self._find_preview_photo = None
        self._find_sort = ("", False)

        nav = ttk.Frame(self)
        nav.pack(fill="x", padx=10, pady=(10, 0))
        self.navbar = nav
        self.step1_nav = ttk.Button(nav, text="Step 1 - Video Download", command=lambda: self.show_step(1))
        self.step1_nav.pack(side="left")
        self.add_tooltip(self.step1_nav, "Show video input, scanning, download, and output controls.")
        self.step2_nav = ttk.Button(nav, text="Step 2 - Generate", command=lambda: self.show_step(2))
        self.step2_nav.pack(side="left", padx=(6, 0))
        self.add_tooltip(self.step2_nav, "Generate screenshots, transcripts, or both.")
        self.step3_nav = ttk.Button(nav, text="AI Tasks", command=lambda: self.show_step(3))
        self.step3_nav.pack(side="left", padx=(6, 0))
        self.add_tooltip(self.step3_nav, "Watch packs, jobs and shared media.")
        self.step4_nav = ttk.Button(nav, text="Find on Screen", command=lambda: self.show_step(4))
        self.step4_nav.pack(side="left", padx=(6, 0))
        self.add_tooltip(self.step4_nav, "Read all the text shown in long videos once, then search every video at once for a skill, an item or any words and save full-size screenshots of the moments found.")

        # Keep Notebook page management internally, but remove the visible tab
        # strip. Navigation is intentionally handled only by the two step buttons
        # above so there is no second competing navigation system.
        style = ttk.Style(self)
        style.layout("HiddenTabs.TNotebook.Tab", [])
        notebook = ttk.Notebook(self, style="HiddenTabs.TNotebook")
        notebook.pack(fill="both", expand=True, padx=10, pady=(6, 5))
        self.notebook = notebook

        main_holder = ttk.Frame(notebook)
        shots_holder = ttk.Frame(notebook)
        ai_holder = ttk.Frame(notebook)
        find_holder = ttk.Frame(notebook)
        notebook.add(main_holder, text="Step 1")
        notebook.add(shots_holder, text="Step 2")
        notebook.add(ai_holder, text="Step 3")
        notebook.add(find_holder, text="Step 4")

        self.main_scroller = ScrollablePage(main_holder)
        self.main_scroller.pack(fill="both", expand=True)
        self.shot_scroller = ScrollablePage(shots_holder)
        self.shot_scroller.pack(fill="both", expand=True)
        self.ai_sections = ttk.Notebook(ai_holder)
        self.ai_sections.pack(fill="both", expand=True)
        self.ai_watch_holder = ttk.Frame(self.ai_sections)
        self.ai_sections.add(self.ai_watch_holder, text="Watch packs")
        self.ai_scroller = ScrollablePage(self.ai_watch_holder)
        self.ai_scroller.pack(fill="both", expand=True)
        self.find_scroller = ScrollablePage(find_holder)
        self.find_scroller.pack(fill="both", expand=True)
        self.main_tab = self.main_scroller.content
        self.screenshot_tab = self.shot_scroller.content
        self.ai_tab = self.ai_scroller.content
        self.find_tab = self.find_scroller.content

        self.build_main_tab()
        self.build_screenshot_tab()
        self.build_ai_tab()
        self.build_find_tab()
        self.show_step(1)

        self.after(100, self.pump)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        threading.Thread(target=self.capture_dispatch_loop, daemon=True).start()
        threading.Thread(target=self.ai_dispatch_loop, daemon=True, name="vsc-ai-pack").start()
        # Optional evidence service: never blocks or replaces the four GUI workflows.
        try:
            from vsc_mcp.gui import attach
            attach(self, ScrollablePage)
        except Exception as exc:
            log(f"AI connection page could not start: {exc}")
        try:
            from transcript_gui import attach as attach_transcripts
            attach_transcripts(self, ScrollablePage)
        except Exception as exc:
            log(f"Transcripts page could not start: {exc}")



    def show_step(self, step: int):
        index = {1: 0, 2: 1, 3: 2, 4: 3}.get(int(step), 0)
        self.notebook.select(index)
        # Disable only the active navigation button. This makes the current step
        # visually obvious while keeping the other steps one click away.
        self.step1_nav.configure(state="disabled" if index == 0 else "normal")
        self.step2_nav.configure(state="disabled" if index == 1 else "normal")
        self.step3_nav.configure(state="disabled" if index == 2 else "normal")
        self.step4_nav.configure(state="disabled" if index == 3 else "normal")
        if index == 2:
            self.refresh_ai_tree()
            if hasattr(self, "mcp_page"): self.mcp_page.refresh_local_jobs()
        if index == 3:
            self.refresh_find_tree()

    def add_tooltip(self, widget, text):
        ToolTip(widget, text)
        return widget

    def button(self, parent, text, command, tooltip, scope="main", **kwargs):
        btn = ttk.Button(parent, text=text, command=command, **kwargs)
        self.add_tooltip(btn, tooltip)
        if scope == "main":
            self._main_controls.append(btn)
        elif scope == "screenshots":
            self._screenshot_controls.append(btn)
        return btn

    def build_main_tab(self):
        root = self.main_tab
        section = ttk.LabelFrame(root, text="Step 1 — Video Download", padding=10)
        section.pack(fill="both", expand=True)

        ttk.Label(section, text="Paste or load URL(s), or load existing local video files.").pack(anchor="w")
        source_actions = ttk.Frame(section)
        source_actions.pack(fill="x", pady=(5, 0))
        self.paste_btn = self.button(
            source_actions, "Paste URL(s)", self.toggle_paste_urls,
            "Open an inline field for pasting one or more video URLs. Click the same button again to add them to the queue.",
        )
        self.paste_btn.pack(side="left")
        self.button(
            source_actions, "Load URL(s) (.txt)", self.load_urls_txt,
            "Load URL lists from one or more .txt files. Put one URL on each line.",
        ).pack(side="left", padx=6)
        self.button(
            source_actions, "Load Existing Video(s)", self.load_existing_videos,
            "Choose one or more video files that are already downloaded on this computer. They are used directly and are not downloaded again.",
        ).pack(side="left")

        self.paste_panel = ttk.Frame(section)
        ttk.Label(self.paste_panel, text="Paste URL(s) below. One per line is recommended; spaces and Markdown links are also accepted.").pack(anchor="w", pady=(6, 2))
        paste_row = ttk.Frame(self.paste_panel)
        paste_row.pack(fill="x")
        self.url_text = tk.Text(paste_row, height=4, wrap="word", undo=True)
        self.url_text.pack(side="left", fill="x", expand=True)
        paste_scroll = ttk.Scrollbar(paste_row, command=self.url_text.yview)
        paste_scroll.pack(side="right", fill="y")
        self.url_text.configure(yscrollcommand=paste_scroll.set)

        ttk.Separator(section).pack(fill="x", pady=9)
        ttk.Label(section, text="Click to select or deselect. Ctrl-click and Shift-click still work.").pack(anchor="w")
        table = ttk.Frame(section)
        table.pack(fill="both", expand=True, pady=5)
        columns = ("title", "status", "duration", "count", "source")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=10)
        for key, title, width, stretch in [
            ("title", "Video", 255, True),
            ("status", "Status", 125, False),
            ("duration", "Duration", 90, False),
            ("count", "Est. screenshots", 110, False),
            ("source", "URL / local file", 330, True),
        ]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=70, stretch=stretch)
        self.tree.pack(side="left", fill="both", expand=True)
        table_scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        table_scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=table_scroll.set)
        self.tree.bind("<Button-1>", lambda e: self.toggle_tree_row(self.tree, e), add="+")
        self.tree.bind("<<TreeviewSelect>>", self.on_main_selection_changed)
        horizontal = ttk.Scrollbar(section, orient="horizontal", command=self.tree.xview)
        horizontal.pack(fill="x")
        self.tree.configure(xscrollcommand=horizontal.set)

        manage = ttk.Frame(section)
        manage.pack(fill="x", pady=(5, 0))
        self.button(
            manage, "Select all / none", lambda: self.select_all_none(self.tree),
            "Select every queued video. If every video is already selected, clear the selection.",
        ).pack(side="left")
        self.button(
            manage, "Delete selected", self.delete_selected,
            "Remove the selected rows from the queue. This does not delete downloaded video files or screenshot output.",
        ).pack(side="left", padx=6)
        self.queue_summary = tk.StringVar(value="0 videos")
        ttk.Label(manage, textvariable=self.queue_summary).pack(side="right")

        self.video_info = tk.StringVar(value="Select a video to review its scan/download details.")
        ttk.Label(section, textvariable=self.video_info, foreground="#555", wraplength=1080).pack(anchor="w", pady=(6, 2))

        output = ttk.Frame(section)
        output.pack(fill="x", pady=(8, 0))
        output.columnconfigure(1, weight=1)
        ttk.Label(output, text="Local output").grid(row=0, column=0, sticky="w")
        self.output = tk.StringVar(value=str(DEFAULT_OUTPUT))
        self.output_entry = ttk.Entry(output, textvariable=self.output)
        self.output_entry.grid(row=0, column=1, sticky="ew", padx=6)
        self._main_controls.append(self.output_entry)
        self.button(output, "Browse…", self.browse_output, "Choose the root folder used for downloaded videos and screenshot projects.").grid(row=0, column=2)
        self.button(output, "Open folder", self.open_output, "Open the current output folder in your file manager.").grid(row=0, column=3, padx=(6, 0))

        modes = ttk.Frame(output)
        modes.grid(row=1, column=0, columnspan=4, sticky="w", pady=6)
        self.output_mode = tk.StringVar(value="separate")
        separate = ttk.Radiobutton(modes, text="Separate video folders", variable=self.output_mode, value="separate", command=self.update_output_hint)
        separate.pack(side="left", padx=(0, 16))
        self.add_tooltip(separate, "Create a separate screenshot folder and ZIP for each video.")
        shared = ttk.Radiobutton(modes, text="One shared project folder", variable=self.output_mode, value="project", command=self.update_output_hint)
        shared.pack(side="left")
        self.add_tooltip(shared, "Combine videos in each screenshot run into one project folder and one ZIP.")
        self._main_controls += [separate, shared]

        project_row = ttk.Frame(output)
        project_row.grid(row=2, column=0, columnspan=4, sticky="ew")
        ttk.Label(project_row, text="Project name").pack(side="left")
        self.project_name = tk.StringVar(value="Screenshot project")
        self.project_entry = ttk.Entry(project_row, textvariable=self.project_name, width=34)
        self.project_entry.pack(side="left", padx=6)
        self._main_controls.append(self.project_entry)
        self.reuse_policy = tk.StringVar(value="reuse")
        redownload = ttk.Checkbutton(project_row, text="Redownload existing sources", variable=self.reuse_policy, onvalue="redownload", offvalue="reuse")
        redownload.pack(side="left", padx=(10, 0))
        self.add_tooltip(redownload, "Download the source again instead of reusing an existing source file previously saved by this app.")
        self._main_controls.append(redownload)
        ttk.Label(project_row, text="Download quality").pack(side="left", padx=(14, 4))
        self.download_quality = tk.StringVar(value=self.settings.get("download_quality", "Highest available"))
        quality = ttk.Combobox(project_row, textvariable=self.download_quality, values=DOWNLOAD_QUALITIES,
                               state="readonly", width=17)
        quality.pack(side="left")
        self.add_tooltip(quality, "Preferred resolution for new downloads. If a video has nothing at or below your choice, the smallest version above it is used. An existing source at or above your choice is reused. Local files are not changed.")
        self.download_quality.trace_add("write", self.on_download_quality_changed)

        self.output_hint = tk.StringVar()
        ttk.Label(output, textvariable=self.output_hint, foreground="#555", wraplength=1080).grid(row=3, column=0, columnspan=4, sticky="w", pady=(5, 0))

        run = ttk.Frame(section)
        run.pack(fill="x", pady=(9, 0))
        self.download_selected_btn = self.button(
            run, "Download Selected", lambda: self.start_download(False),
            "Scan the selected videos first, then download or reuse their source videos. If all rows are selected, this processes all of them.",
        )
        self.download_selected_btn.pack(side="left")
        self.download_all_btn = self.button(
            run, "Scan and Download All", lambda: self.start_download(True),
            "First scan every queued video to collect duration and metadata for screenshot estimates, then download or reuse all source videos. Downloads use native yt-dlp acceleration when supported.",
        )
        self.download_all_btn.pack(side="left", padx=6)
        self.benchmark_download_btn = self.button(
            run, "Benchmark YouTube Download", self.start_download_benchmark,
            "One click runs six fresh downloads of the same 720p format: both VSC and OMM-style at 4, 8, and 16 configured connections. Tests run one after another, without reusing existing video files. Results appear below and are saved as JSON/CSV. The fastest verified method AND count become the learned default. Temporary video copies are deleted after each test.",
        )
        self.benchmark_download_btn.pack(side="left", padx=(0, 6))
        self.stop_download_btn = self.button(
            run, "Stop", self.request_download_stop,
            "Stop the active download or benchmark process and cancel the remaining tests, without waiting for another progress message. Completed benchmark results are retained.",
        )
        self.stop_download_btn.pack(side="left")
        self.stop_download_btn.configure(state="disabled")

        self.download_status = tk.StringVar(value="Ready.")
        ttk.Label(section, textvariable=self.download_status, wraplength=1080).pack(anchor="w", pady=(8, 0))
        self.download_progress = ttk.Progressbar(section, maximum=100)
        self.download_progress.pack(fill="x", pady=(4, 0))
        self.benchmark_results_box = ttk.LabelFrame(section, text="Benchmark results — both methods at 4 / 8 / 16", padding=6)
        results_area = ttk.Frame(self.benchmark_results_box)
        results_area.pack(fill="x")
        columns = ("method", "count", "status", "bytes", "elapsed", "avg", "peak")
        self.benchmark_tree = ttk.Treeview(results_area, columns=columns, show="headings", height=6)
        for key, title, width in (
            ("method", "Method", 150), ("count", "Configured", 85), ("status", "Status", 135),
            ("bytes", "Exact bytes", 115), ("elapsed", "Elapsed", 90),
            ("avg", "Average", 100), ("peak", "Reported peak", 115),
        ):
            self.benchmark_tree.heading(key, text=title)
            self.benchmark_tree.column(key, width=width, minwidth=60, stretch=key in {"method", "status"})
        self.benchmark_tree.pack(side="left", fill="x", expand=True)
        xscroll = ttk.Scrollbar(self.benchmark_results_box, orient="horizontal", command=self.benchmark_tree.xview)
        xscroll.pack(fill="x")
        self.benchmark_tree.configure(xscrollcommand=xscroll.set)
        self.add_tooltip(self.benchmark_tree, "Configured is the requested parallelism, not a measurement of open sockets. Reported peak uses each downloader's own progress samples; average throughput is the comparable ranking metric. Select a row to see a failure or verification detail.")
        self.benchmark_rows = {}
        self.benchmark_detail = tk.StringVar(value="")
        ttk.Label(self.benchmark_results_box, textvariable=self.benchmark_detail, wraplength=1040).pack(anchor="w", pady=(4, 0))
        self.benchmark_tree.bind("<<TreeviewSelect>>", self.show_benchmark_row_detail)
        self.benchmark_summary = tk.StringVar(value="")
        ttk.Label(self.benchmark_results_box, textvariable=self.benchmark_summary, wraplength=1040).pack(anchor="w", pady=(4, 0))
        self.benchmark_folder_btn = ttk.Button(self.benchmark_results_box, text="Open results folder", command=self.open_benchmark_results, state="disabled")
        self.benchmark_folder_btn.pack(anchor="w", pady=(4, 0))
        self.add_tooltip(self.benchmark_folder_btn, "Open this run's automatically saved results.json and results.csv. These remain after temporary test videos are deleted.")
        self.update_output_hint()

    def reveal_benchmark_results(self):
        # Wait for the newly packed table to change the canvas scroll region.
        # Scrolling in the same idle turn can use the old, shorter page height.
        self.update_idletasks()
        self.main_scroller._sync_region()
        self.main_scroller.canvas.yview_moveto(1.0)

    def show_benchmark_row_detail(self, _event=None):
        selected = self.benchmark_tree.selection()
        if not selected:
            return
        row = self.benchmark_rows.get(selected[0], {})
        if row.get("error"):
            self.benchmark_detail.set(str(row["error"]))
        elif row.get("sha256"):
            self.benchmark_detail.set("SHA-256 verified: " + str(row["sha256"]))
        else:
            self.benchmark_detail.set(str(row.get("status") or "Queued"))

    def open_benchmark_results(self):
        path = self.benchmark_report_folder
        if path is None or not Path(path).is_dir():
            return
        try:
            if os.name == "nt":
                os.startfile(str(path))
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
        except Exception as exc:
            self.benchmark_detail.set(f"Could not open results folder: {exc}")

    def build_screenshot_tab(self):
        root = self.screenshot_tab
        section = ttk.LabelFrame(root, text="Step 2 — Generate screenshots and transcripts", padding=10)
        section.pack(fill="both", expand=True)
        ttk.Label(section, text="Select videos, choose outputs, then Generate. Downloads can continue in Step 1.", wraplength=1080).pack(anchor="w")
        source_actions = ttk.Frame(section)
        source_actions.pack(fill="x", pady=(5, 0))
        self.button(
            source_actions, "Load Video(s)…", self.load_screenshot_videos,
            "Choose video files on this computer to make screenshots from. They are added to this list only, not to the Step 1 download list.", scope="screenshots",
        ).pack(side="left")

        table = ttk.Frame(section)
        table.pack(fill="both", expand=True, pady=(7, 4))
        columns = ("title", "status", "duration", "count", "source")
        self.screenshot_tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=7)
        for key, title, width, stretch in [
            ("title", "Video", 270, True),
            ("status", "Screenshot status", 145, False),
            ("duration", "Duration", 90, False),
            ("count", "Est. screenshots", 110, False),
            ("source", "Source video", 315, True),
        ]:
            self.screenshot_tree.heading(key, text=title)
            self.screenshot_tree.column(key, width=width, minwidth=70, stretch=stretch)
        self.screenshot_tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.screenshot_tree.yview)
        scroll.pack(side="right", fill="y")
        self.screenshot_tree.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(section, orient="horizontal", command=self.screenshot_tree.xview)
        horizontal.pack(fill="x")
        self.screenshot_tree.configure(xscrollcommand=horizontal.set)
        self.screenshot_tree.bind("<Button-1>", lambda e: self.toggle_tree_row(self.screenshot_tree, e), add="+")
        self.screenshot_tree.bind("<<TreeviewSelect>>", lambda _e: self.update_estimates())

        manage = ttk.Frame(section)
        manage.pack(fill="x", pady=(2, 8))
        self.button(
            manage, "Select all / none", lambda: self.select_all_none(self.screenshot_tree),
            "Select every video currently available for screenshots, or clear the selection if all are selected.", scope="screenshots",
        ).pack(side="left")
        self.button(
            manage, "Remove Loaded", self.remove_screenshot_videos,
            "Remove the selected videos that were loaded in this tab from this list. The video files are not deleted. Videos from Step 1 are removed in Step 1.", scope="screenshots",
        ).pack(side="left", padx=6)
        self.ready_summary = tk.StringVar(value="0 videos ready")
        ttk.Label(manage, textvariable=self.ready_summary).pack(side="right")

        outputs = ttk.LabelFrame(section, text="Outputs", padding=8)
        outputs.pack(fill="x", pady=(4, 0))
        self.generate_images = tk.BooleanVar(value=True)
        self.generate_transcripts = tk.BooleanVar(value=False)
        ttk.Checkbutton(outputs, text="Screenshots", variable=self.generate_images, command=self.toggle_screenshot_options).pack(side="left", padx=(0,16))
        ttk.Checkbutton(outputs, text="Transcript", variable=self.generate_transcripts,
                        command=self.toggle_transcript_options).pack(side="left")
        ttk.Label(outputs, text="Choose either or both.").pack(side="left", padx=14)
        self.transcript_host = ttk.Frame(section)
        # The transcript controller is attached after the rest of the application.
        self.transcript_host.pack(fill="x", pady=(4,0))
        screens = self.screenshot_options_host = ttk.Frame(section)
        screens.pack(fill="x")
        schedules_box = ttk.LabelFrame(screens, text="Screenshot schedules", padding=8)
        schedules_box.pack(fill="x", pady=(6, 0))
        ttk.Label(schedules_box, text="Combine schedules in one run. Start offset skips the beginning; end offset leaves the final part uncaptured.", wraplength=720).pack(anchor="w")
        self.schedule_rows = []
        self.schedule_rows_box = ttk.Frame(schedules_box)
        self.schedule_rows_box.pack(fill="x", pady=(4, 0))
        self.optimize_mode = tk.StringVar(value=self.settings.get("optimize_mode", "Best spacing + interval"))
        self.auto_optimize_schedules = tk.BooleanVar(value=self.settings.get("auto_optimize_schedules", True))
        self.schedule_feedback = tk.StringVar(value="")
        self._options_update_id = None
        self._loading_options = True
        for row in self.settings.get("schedules") or [{"unit": "seconds", "value": 30, "offset": 0, "end_offset": 0, "capture": True}]:
            self.add_schedule(row)
        self._loading_options = False
        schedule_actions = ttk.Frame(schedules_box)
        schedule_actions.pack(fill="x", pady=(6, 0))
        self.button(schedule_actions, "+ Add schedule", self.add_schedule,
                    "Add another interval and offsets. With Optimize new schedules enabled, its best offset is applied immediately. All schedules are combined; the same source frame is saved only once.", scope="screenshots").pack(side="left")
        ttk.Label(schedule_actions, text="Optimize:").pack(side="left", padx=(12, 4))
        modes = ttk.Combobox(schedule_actions, textvariable=self.optimize_mode,
                             values=("Best spacing + interval", "Keep interval, adjust offset"), state="readonly", width=28)
        modes.pack(side="left")
        self.add_tooltip(modes, "Best spacing chooses the shortest repeating interval greater than the first schedule's interval that maximizes separation from all earlier schedules. Keep interval changes only the new schedule's starting offset.")
        automatic = ttk.Checkbutton(schedules_box, text="Optimize new schedules automatically",
                                    variable=self.auto_optimize_schedules)
        automatic.pack(anchor="w", pady=(5, 0))
        self.add_tooltip(automatic, "When enabled, + Add schedule immediately chooses its offset using the optimization mode. With an existing 4-second schedule, Best spacing adds every 8 seconds starting at 2 seconds. Turn this off to enter all values yourself.")
        ttk.Label(schedules_box, textvariable=self.schedule_feedback, wraplength=720).pack(anchor="w", pady=(4, 0))
        ttk.Label(schedules_box, text="Already have a screenshot set? Mark its schedule ‘Already captured’, then click + Add schedule. Only new schedules generate images.", wraplength=720, foreground="#555").pack(anchor="w", pady=(4, 0))

        settings = ttk.Frame(screens)
        settings.pack(fill="x", pady=(8, 0))
        self.worker_setting = tk.StringVar(value=normalize_worker_setting(self.settings.get("parallel_workers")))
        ttk.Label(settings, text="FFmpeg workers").pack(side="left", padx=(0, 6))
        workers = ttk.Combobox(settings, textvariable=self.worker_setting, values=WORKER_OPTIONS, state="readonly", width=7)
        workers.pack(side="left")
        self._screenshot_controls.append(workers)

        zip_box = ttk.LabelFrame(screens, text="ZIP output", padding=8)
        zip_box.pack(fill="x", pady=(8, 0))
        zip_split = normalize_split(self.settings.get("zip_split"))
        zip_row = ttk.Frame(zip_box)
        zip_row.pack(fill="x")
        self.zip_split_enabled = tk.BooleanVar(value=zip_split["enabled"])
        zip_check = ttk.Checkbutton(zip_row, text="Save only as ZIP parts, each at most",
                                    variable=self.zip_split_enabled)
        zip_check.pack(side="left")
        self.add_tooltip(zip_check, "Instead of a screenshot folder plus one ZIP, save each screenshot run only as ZIP parts. Files fill the parts in name order, so extracting every part into one folder recreates the full set. Every part is read back and checked before the unzipped folder is deleted.")
        self.zip_split_limit = tk.StringVar(value=zip_limit_text(zip_split["limit"]))
        zip_limit = ttk.Entry(zip_row, textvariable=self.zip_split_limit, width=9)
        zip_limit.pack(side="left", padx=(6, 4))
        self.add_tooltip(zip_limit, "The most one ZIP part may hold: a size (1 MB = 1,000,000 bytes) or a number of files. A single file bigger than the size limit gets a part to itself.")
        self.zip_split_unit = tk.StringVar(value=zip_split["unit"])
        zip_unit = ttk.Combobox(zip_row, textvariable=self.zip_split_unit, values=SPLIT_UNITS, state="readonly", width=6)
        zip_unit.pack(side="left")
        self.add_tooltip(zip_unit, "MB or GB for a size limit per ZIP part, or files for a file-count limit.")
        self.zip_split_hint = tk.StringVar(value="")
        ttk.Label(zip_box, textvariable=self.zip_split_hint, foreground="#555", wraplength=1080).pack(anchor="w", pady=(4, 0))
        self.output_size_hint = tk.StringVar(value="")
        output_size = ttk.Label(zip_box, textvariable=self.output_size_hint, wraplength=1080)
        output_size.pack(anchor="w", pady=(4, 0))
        self.add_tooltip(output_size, "Worked out from the screenshot count and the size of a few sample screenshots from each selected video. Actual sizes vary with what is on screen.")

        self.queue_estimate_var = tk.StringVar(value="Queue estimate: scan videos to calculate screenshot totals.")
        ttk.Label(screens, textvariable=self.queue_estimate_var, wraplength=1080).pack(anchor="w", pady=(8, 0))
        self.ready_estimate_var = tk.StringVar(value="Ready selection: no videos selected.")
        ttk.Label(screens, textvariable=self.ready_estimate_var, wraplength=1080).pack(anchor="w", pady=(2, 0))

        actions = self.generation_actions = ttk.Frame(section)
        actions.pack(fill="x", pady=(8, 0))
        self.generate_btn = self.button(
            actions, "Generate selected", self.generate_outputs,
            "Generate the selected outputs. Source files are kept.", scope="screenshots",
        )
        self.generate_btn.pack(side="left")
        self.stop_capture_btn = self.button(
            actions, "Stop", self.stop_generation,
            "Stop screenshot and transcript generation. Finished files are kept.", scope="screenshots",
        )
        self.stop_capture_btn.pack(side="left", padx=6)
        self.stop_capture_btn.configure(state="disabled")

        self.auto_capture = tk.BooleanVar(value=False)
        auto = ttk.Checkbutton(
            section,
            text="Create screenshots with these settings for all completed videos",
            variable=self.auto_capture,
            command=self.on_auto_capture_changed,
        )
        auto.pack(anchor="w", pady=(8, 0))
        self.add_tooltip(auto, "When enabled, every newly downloaded/validated video is automatically queued for screenshots using the settings that are active when it becomes ready.")

        ttk.Label(section, text="Downloaded source videos are always kept. Source videos are not included in screenshot ZIPs.", foreground="#555").pack(anchor="w", pady=(5, 0))
        self.screenshot_status = tk.StringVar(value="Ready.")
        ttk.Label(section, textvariable=self.screenshot_status, wraplength=1080).pack(anchor="w", pady=(8, 0))
        self.screenshot_progress = ttk.Progressbar(section, maximum=100)
        self.screenshot_progress.pack(fill="x", pady=(4, 0))

        self.worker_setting.trace_add("write", self.on_screenshot_options_changed)
        self.auto_optimize_schedules.trace_add("write", self.on_screenshot_options_changed)
        self.optimize_mode.trace_add("write", self.on_screenshot_options_changed)
        for variable in (self.zip_split_enabled, self.zip_split_limit, self.zip_split_unit):
            variable.trace_add("write", self.on_screenshot_options_changed)
        self.update_schedule_previews()
        self.update_zip_hint()
        self.update_output_hint()

    # ----------------------------------------------------------------- Step 3: AI Watch Pack

    def build_ai_tab(self):
        root = self.ai_tab
        options = ai_pack.normalize_options(self.settings.get("ai_pack"))
        section = ttk.LabelFrame(root, text="Watch packs", padding=10)
        section.pack(fill="both", expand=True)
        ttk.Label(section, wraplength=1080, text=(
            "Create timestamped transcript and image packs for ChatGPT or Claude. Add videos in Step 1.")).pack(anchor="w")

        table = ttk.Frame(section)
        table.pack(fill="both", expand=True, pady=(7, 4))
        columns = ("title", "status", "duration", "source")
        self.ai_tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=8)
        for key, title, width, stretch in [
            ("title", "Video", 290, True),
            ("status", "AI pack", 360, False),
            ("duration", "Duration", 75, False),
            ("source", "URL / local file", 250, True),
        ]:
            self.ai_tree.heading(key, text=title)
            self.ai_tree.column(key, width=width, minwidth=70, stretch=stretch)
        self.ai_tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.ai_tree.yview)
        scroll.pack(side="right", fill="y")
        self.ai_tree.configure(yscrollcommand=scroll.set)
        horizontal = ttk.Scrollbar(section, orient="horizontal", command=self.ai_tree.xview)
        horizontal.pack(fill="x")
        self.ai_tree.configure(xscrollcommand=horizontal.set)
        self.ai_tree.bind("<Button-1>", lambda e: self.toggle_tree_row(self.ai_tree, e), add="+")
        self.ai_tree.bind("<<TreeviewSelect>>", lambda _e: self.update_ai_summary())
        self.ai_tree.bind("<Double-1>", self.open_ai_pack_row, add="+")
        self.add_tooltip(self.ai_tree, "Click rows to select them. Double-click a finished video to open its pack folder.")

        manage = ttk.Frame(section)
        manage.pack(fill="x", pady=(2, 8))
        self.button(manage, "Select all / none", lambda: self.select_all_none(self.ai_tree),
                    "Select every listed video, or clear the selection if all are selected.", scope="ai").pack(side="left")
        self.ai_summary = tk.StringVar(value="0 videos")
        ttk.Label(manage, textvariable=self.ai_summary).pack(side="right")

        settings = ttk.LabelFrame(section, text="Pack settings", padding=8)
        settings.pack(fill="x")
        row = ttk.Frame(settings)
        row.pack(fill="x")
        ttk.Label(row, text="Detail").pack(side="left")
        self.ai_detail = tk.StringVar(value=options["detail"])
        detail = ttk.Combobox(row, textvariable=self.ai_detail, values=ai_pack.DETAIL_LEVELS, state="readonly", width=16)
        detail.pack(side="left", padx=(6, 18))
        self.add_tooltip(detail, "How many frames each pack gets. Standard suits most videos. Transcript only needs no download at all. Detailed decodes every frame, so it is slower.")
        ttk.Label(row, text="Captions").pack(side="left")
        self.ai_captions = tk.StringVar(value=options["captions"])
        captions = ttk.Combobox(row, textvariable=self.ai_captions, values=ai_pack.CAPTION_CHOICES, state="readonly", width=18)
        captions.pack(side="left", padx=(6, 0))
        self.add_tooltip(captions, "Original language uses the video's own language (the creator's subtitles first, then YouTube's automatic captions). English uses English captions, machine-translated by YouTube when needed.")
        from vsc_mcp.common import config as mcp_config, save_config as mcp_save_config
        self.ai_local_speech = tk.BooleanVar(value=mcp_config()["watch_pack_speech"])
        speech_box = ttk.Checkbutton(settings,
            text="Use Whisper when captions are absent (already-downloaded files; original language)",
            variable=self.ai_local_speech,
            command=lambda: mcp_save_config({"watch_pack_speech": self.ai_local_speech.get()}))
        speech_box.pack(anchor="w", pady=(6, 0))
        self.add_tooltip(speech_box, "Choose a speech model in Step 2 → Transcript → Change…. This checkbox does not download missing source media.")
        self.ai_detail_hint = tk.StringVar(value="")
        ttk.Label(settings, textvariable=self.ai_detail_hint, foreground="#555", wraplength=1040).pack(anchor="w", pady=(4, 0))
        make = ttk.Frame(settings)
        make.pack(fill="x", pady=(6, 0))
        ttk.Label(make, text="Make:").pack(side="left")
        self.ai_claude_pdf = tk.BooleanVar(value=options["claude_pdf"])
        self.ai_chatgpt = tk.BooleanVar(value=options["chatgpt"])
        self.ai_frames = tk.BooleanVar(value=options["frames"])
        for variable, text, tip in (
            (self.ai_claude_pdf, "Claude PDF", "One PDF per video (long videos are split into parts): frames beside what is said, plus the video's details. Claude reads both the pictures and the text of a PDF."),
            (self.ai_chatgpt, "ChatGPT images + transcript", "A folder per video with a transcript text file and a few large frame sheets. ChatGPT ignores pictures inside PDFs on Plus/Pro, so it gets the frames as images. Up to 20 files per upload."),
            (self.ai_frames, "Full-size frames (for close-ups)", "Every chosen frame as its own full-size picture, named by its number and time, to drag into a chat when the AI needs a closer look."),
        ):
            box = ttk.Checkbutton(make, text=text, variable=variable)
            box.pack(side="left", padx=(10, 0))
            self.add_tooltip(box, tip)

        actions = ttk.Frame(section)
        actions.pack(fill="x", pady=(9, 0))
        self.ai_make_btn = self.button(actions, "Make AI packs for selected", self.make_ai_packs,
                                       "Make a pack for each selected video. Videos that are not downloaded yet are downloaded first with the Step 1 settings (not needed for Transcript only).", scope="ai")
        self.ai_make_btn.pack(side="left")
        self.ai_stop_btn = self.button(actions, "Stop", self.request_ai_stop,
                                       "Stop making packs now and cancel the queued ones. Finished packs are kept.", scope="ai")
        self.ai_stop_btn.pack(side="left", padx=6)
        self.ai_stop_btn.configure(state="disabled")
        self.button(actions, "Open AI Packs folder", self.open_ai_packs_folder,
                    "Open the AI Packs folder inside the output folder chosen in Step 1.", scope="ai").pack(side="left")
        self.ai_auto = tk.BooleanVar(value=options["auto"])
        auto = ttk.Checkbutton(section, text="Make packs automatically for every video that finishes downloading in Step 1",
                               variable=self.ai_auto, command=self.on_ai_auto_changed)
        auto.pack(anchor="w", pady=(8, 0))
        self.add_tooltip(auto, "With this on, every newly downloaded or loaded video gets a pack with the settings above.")
        self.ai_status = tk.StringVar(value="Ready.")
        ttk.Label(section, textvariable=self.ai_status, wraplength=1080).pack(anchor="w", pady=(8, 0))
        self.ai_progress = ttk.Progressbar(section, maximum=100)
        self.ai_progress.pack(fill="x", pady=(4, 0))

        guide = ttk.LabelFrame(section, text="Using a pack", padding=8)
        guide.pack(fill="x", pady=(10, 0))
        for line in (
            "Claude: drag the video's \"for Claude\" PDF into the chat and ask your question. A long video is split into parts; add the part you need, or all of them.",
            "ChatGPT: open the video's \"for ChatGPT\" folder, select every file in it and drag them into the chat. If there are several \"upload\" folders, send each one as its own message, in order.",
            "Close-ups: each frame is also saved full size in the video's \"frames\" folder, named by its number and time. Drag in the one the AI asks for.",
        ):
            ttk.Label(guide, text="• " + line, wraplength=1040).pack(anchor="w", pady=1)

        for variable in (self.ai_detail, self.ai_captions, self.ai_claude_pdf, self.ai_chatgpt, self.ai_frames):
            variable.trace_add("write", self.on_ai_options_changed)
        self.update_ai_detail_hint()

    def ai_options(self) -> dict:
        return ai_pack.normalize_options({
            "detail": self.ai_detail.get(), "captions": self.ai_captions.get(),
            "claude_pdf": bool(self.ai_claude_pdf.get()), "chatgpt": bool(self.ai_chatgpt.get()),
            "frames": bool(self.ai_frames.get()), "auto": bool(self.ai_auto.get()),
        })

    def update_ai_detail_hint(self):
        self.ai_detail_hint.set(ai_pack.DETAIL_HINTS.get(self.ai_detail.get(), ""))

    def on_ai_options_changed(self, *_args):
        self.update_ai_detail_hint()
        self.settings["ai_pack"] = self.ai_options()
        save_settings(self.settings)

    def on_ai_auto_changed(self):
        self.settings["ai_pack"] = self.ai_options()
        save_settings(self.settings)
        if self.ai_auto.get():
            self.ai_stop_requested.clear()
            self.ai_status.set("Automatic packs on: each video that finishes downloading in Step 1 gets a pack.")
        else:
            self.ai_status.set("Automatic packs off.")

    def ai_rows(self) -> list[dict]:
        return [item for item in self.items if not item.get("playlist")]

    def selected_ai_items(self) -> list[dict]:
        selected = set(self.ai_tree.selection())
        return [item for item in self.ai_rows() if item["id"] in selected]

    @staticmethod
    def ai_item_ready(item) -> bool:
        session = item.get("session")
        return bool(session and session.get("source") and Path(session["source"]).is_file())

    def ai_status_text(self, item) -> str:
        if item["id"] in self._ai_after_download:
            return f"Downloading first ({item.get('status') or 'waiting'})"
        if item.get("ai_status"):
            return item["ai_status"]
        if self.ai_item_ready(item):
            return "Ready"
        if urlparse(str(item.get("source") or "")).scheme.lower() in {"http", "https"}:
            return "Not downloaded yet"
        return item.get("status") or "—"

    def refresh_ai_tree(self):
        if not hasattr(self, "ai_tree"):
            return
        try:
            if self.notebook.index(self.notebook.select()) != 2:
                return  # refreshed when Step 3 is shown; row statuses still update live
        except Exception:
            pass
        selected = set(self.ai_tree.selection())
        existing = set(self.ai_tree.get_children())
        rows = self.ai_rows()
        ids = {item["id"] for item in rows}
        for old in existing - ids:
            self.ai_tree.delete(old)
        new_ids = []
        for index, item in enumerate(rows):
            session = item.get("session")
            details = (session or {}).get("details") or (item.get("scan") or {}).get("details") or {}
            duration = human_duration(details.get("duration")) if details.get("duration") else "—"
            values = (item.get("title") or item["source"], self.ai_status_text(item), duration, item["source"])
            if item["id"] in existing:
                self.ai_tree.item(item["id"], values=values)
            else:
                self.ai_tree.insert("", "end", iid=item["id"], values=values)
            self.ai_tree.move(item["id"], "", index)
            if item["id"] not in self._ai_seen_ids:
                new_ids.append(item["id"])
        self._ai_seen_ids = ids
        # Newly listed videos start selected, so one click makes all their packs.
        self.ai_tree.selection_set([x for x in selected if x in ids] + new_ids)
        self.update_ai_summary()

    def update_ai_summary(self):
        if not hasattr(self, "ai_tree"):
            return
        rows = self.ai_rows()
        done = sum(1 for item in rows if str(item.get("ai_status") or "").startswith("Done"))
        text = f"{len(rows)} videos · {len(self.ai_tree.selection())} selected"
        if done:
            text += f" · {done} packed"
        self.ai_summary.set(text)

    def local_output_root(self) -> Path:
        return Path(self.output.get().strip() or str(DEFAULT_OUTPUT)).expanduser()

    def ai_output_root(self) -> Path:
        from vsc_mcp.tasks import ai_output_root
        return ai_output_root()

    def open_ai_packs_folder(self):
        try:
            folder = self.ai_output_root() / "jobs"
            folder.mkdir(parents=True, exist_ok=True)
            self.open_path(folder)
        except Exception as exc:
            self.ai_status.set(f"Could not open the AI Packs folder: {exc}")

    def open_ai_pack_row(self, event=None):
        row = self.ai_tree.identify_row(event.y) if event is not None else ""
        item = next((x for x in self.items if x["id"] == row), None)
        folder = ((item or {}).get("ai_result") or {}).get("folder")
        if folder and Path(folder).is_dir():
            try:
                self.open_path(folder)
            except Exception as exc:
                self.ai_status.set(f"Could not open the pack folder: {exc}")
        return "break"

    def enqueue_ai_item(self, item: dict, options: dict) -> bool:
        if item["id"] in self.ai_pending_ids:
            return False
        snapshot = copy.deepcopy({key: item.get(key) for key in ("id", "source", "title", "session")})
        self.ai_pending_ids.add(item["id"])
        item["ai_status"] = "Queued"
        from vsc_mcp.tasks import LocalOperation
        op=LocalOperation('watch_pack', snapshot.get('title') or 'Watch pack',task_id=getattr(self,'_ai_task_id',None))
        snapshot['operation_id']=op.id
        self.ai_requests.put({"item": snapshot, "options": dict(options), "out_root": str(op.folder), 'operation_id':op.id})
        return True

    def make_ai_packs(self):
        if self.benchmark_running:
            self.ai_status.set("Wait for the download benchmark to finish, or stop it first.")
            return
        options = self.ai_options()
        if options["detail"] != "Transcript only" and not (options["claude_pdf"] or options["chatgpt"] or options["frames"]):
            self.ai_status.set("Tick at least one thing to make (Claude PDF, ChatGPT files or full-size frames), or choose Transcript only.")
            return
        selected = self.selected_ai_items()
        if not selected:
            self.ai_status.set("Select one or more videos first. Add videos in Step 1.")
            return
        try:
            self.ai_output_root().mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.ai_status.set(f"Could not use the output folder: {exc}")
            return
        from vsc_mcp.tasks import Tasks
        self._ai_task_id=Tasks().create('Watch packs')['task_id']
        self.ai_stop_requested.clear()
        queued, to_download, skipped, busy = 0, [], 0, 0
        for item in selected:
            if item["id"] in self.ai_pending_ids or item["id"] in self._ai_after_download:
                busy += 1
                continue
            is_url = urlparse(str(item.get("source") or "")).scheme.lower() in {"http", "https"}
            if self.ai_item_ready(item) or (options["detail"] == "Transcript only" and is_url):
                queued += int(self.enqueue_ai_item(item, options))
            elif is_url:
                to_download.append(item)
            else:
                skipped += 1
        parts = []
        if queued:
            parts.append(f"Making {queued} pack(s)")
        if to_download:
            for item in to_download:
                item["ai_status"] = ""
            self._ai_after_download.update(item["id"] for item in to_download)
            if self.download_running:
                parts.append(f"{len(to_download)} video(s) get a pack as soon as the current Step 1 run downloads them "
                             "(any not in that run: click again once it finishes)")
            else:
                self.start_download(targets=to_download)
                if self.download_running:
                    parts.append(f"downloading {len(to_download)} video(s) first with the Step 1 settings")
                else:
                    self._ai_after_download.difference_update(item["id"] for item in to_download)
                    parts.append(f"could not start downloading {len(to_download)} video(s): {self.download_status.get()}")
        if busy:
            parts.append(f"{busy} already queued")
        if skipped:
            parts.append(f"{skipped} local file(s) still being checked or not usable")
        text = " · ".join(parts) or "Nothing to do"
        self.ai_status.set(text[:1].upper() + text[1:] + ".")
        if queued or self._ai_after_download:
            self.ai_stop_btn.configure(state="normal")
        self.refresh_ai_tree()

    def maybe_auto_ai_pack(self, item: dict):
        wanted = item["id"] in self._ai_after_download
        self._ai_after_download.discard(item["id"])
        if wanted or self.ai_auto.get():
            if self.ai_auto.get() and not wanted and self.ai_stop_requested.is_set():
                return
            if wanted:
                self.ai_stop_requested.clear()
            if self.enqueue_ai_item(item, self.ai_options()):
                self.ai_stop_btn.configure(state="normal")

    def request_ai_stop(self):
        self.ai_stop_requested.set()
        if self.ai_auto.get():
            self.ai_auto.set(False)
            self.settings["ai_pack"] = self.ai_options()
            save_settings(self.settings)
        waiting = list(self._ai_after_download)
        self._ai_after_download.clear()
        for item in self.items:
            if item["id"] in waiting:
                item["ai_status"] = "Stopped (the Step 1 download continues; stop it there)"
        ai_pack.stop_all()
        self.ai_stop_btn.configure(state="disabled")
        self.ai_status.set("Stopping AI packs…")
        self.refresh_ai_tree()

    def resolve_for_ai(self, url: str, stop_event) -> tuple[dict, list[str]]:
        """The video page's details, including its caption tracks."""
        def dump(extra):
            result = run_capture(base_ytdlp_args() + extra + ["--dump-single-json", "--skip-download", url],
                                 stop_event=stop_event)
            if result.returncode == 0 and result.stdout.strip():
                try:
                    data = json.loads(result.stdout)
                    return data if isinstance(data, dict) else None
                except ValueError:
                    return None
            return None

        info, extra = dump([]), []
        if info is None:
            info, extra, _label = resolve_metadata(url, stop_event=stop_event)
        if is_youtube_url(url) and not (info.get("subtitles") or info.get("automatic_captions")):
            # Some YouTube clients hide caption tracks; one other client is worth a try.
            alternative = ["--extractor-args", "youtube:player_client=tv,mweb,web_safari"]
            other = dump(alternative)
            if other and (other.get("subtitles") or other.get("automatic_captions")):
                info, extra = other, alternative
        return info, extra

    def ai_job_for(self, item: dict, request: dict) -> dict:
        session = item.get("session") or {}
        source = session.get("source") if session.get("source") and Path(session["source"]).is_file() else None
        url = None
        session_url = str(session.get("url") or "")
        if session and not session.get("local_source") and session_url.startswith(("http://", "https://")):
            url = session_url
        elif str(item.get("source") or "").startswith(("http://", "https://")):
            url = str(item["source"])
        elif source:
            downloaded = vsc_download_info(Path(source))
            if downloaded and str(downloaded.get("url") or "").startswith(("http://", "https://")):
                url = str(downloaded["url"])
        video_id = session.get("id") or ai_pack.youtube_id(url) or hashlib.sha1(
            str(url or item.get("source") or "").encode("utf-8", errors="replace")).hexdigest()[:10]
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe(ffmpeg)
        from vsc_mcp.common import config as mcp_config
        from vsc_mcp.speech import pack_fallback
        return {
            "speech_fallback": pack_fallback if mcp_config()["watch_pack_speech"] else None,
            "title": session.get("title") or item.get("title") or Path(str(item.get("source") or "video")).stem,
            "video_id": video_id, "url": url, "source": source,
            "duration": float((session.get("details") or {}).get("duration") or 0),
            "packs_root": Path(request["out_root"]) / ai_pack.PACK_FOLDER, "options": request["options"],
            "ffmpeg": ffmpeg, "ffprobe": ffprobe, "resolve": self.resolve_for_ai,
            "ytdlp_args": lambda extra: base_ytdlp_args() + list(extra),
        }

    def ai_dispatch_loop(self):
        while True:
            request = self.ai_requests.get()
            item = request.get("item") or {}
            item_id = item.get("id")
            title = item.get("title") or (item.get("session") or {}).get("title") or item.get("source") or "Video"
            from vsc_mcp.tasks import Tasks
            task_store=Tasks();opid=request.get('operation_id')
            try:
                if opid:task_store.update(opid,'running','Preparing watch pack',phase='preparing')
                if self.ai_stop_requested.is_set():
                    if opid:task_store.update(opid,"cancelled","Stopped before starting");task_store.checkpoint(opid)
                    self.q.put(("ai_item", {"id": item_id, "ai_status": "Stopped"}))
                    continue
                self.q.put(("ai_busy", True))
                self.q.put(("ai_item", {"id": item_id, "ai_status": "Working…"}))
                job = self.ai_job_for(item, request)
                last = {"status": ""}

                def emitter(kind, value, *, _id=item_id, _title=title):
                    if kind == "status":
                        last["status"] = str(value)
                        if opid:task_store.update(opid,'running',str(value),phase='watch_pack')
                        self.q.put(("ai_status", f"{_title} — {value}"))
                        self.q.put(("ai_item", {"id": _id, "ai_status": str(value).rstrip("…")}))
                    elif kind == "progress":
                        if opid:task_store.update(opid,percent=float(value))
                        self.q.put(("ai_progress", float(value)))
                    elif kind == "frames":
                        if opid:task_store.update(opid,frames_ready=value['ready'],frames_total=value['total'],phase='extracting')

                log(f"\nAI pack: {title}")
                if ai_pack.normalize_options(request.get("options")).get("detail") != "Transcript only":
                    ensure_ai_libraries(emitter)
                result = ai_pack.build_pack(job, emit=emitter, stop_event=self.ai_stop_requested)
                log(f"AI pack saved: {result.get('folder')}")
                for warning in result.get("warnings") or []:
                    log(f"AI pack note: {warning}")
                if opid:
                    task_store.update(opid,'completed','Watch pack ready',phase='finished',frames_ready=result.get('frames',0),frames_total=result.get('frames',0))
                    task_store.checkpoint(opid,result)
                self.q.put(("ai_done_item", {"id": item_id, "result": result, "title": title}))
            except InterruptedError:
                if opid:task_store.update(opid,'cancelled','Stopped',phase='finished');task_store.checkpoint(opid)
                self.q.put(("ai_item", {"id": item_id, "ai_status": "Stopped"}))
            except Exception as exc:
                if opid:task_store.update(opid,'failed',str(exc),phase='finished');task_store.checkpoint(opid)
                log(f"AI pack failed for {title}: {exc}")
                traceback.print_exc()
                self.q.put(("ai_failed", {"id": item_id, "error": str(exc), "title": title}))
            finally:
                self.q.put(("ai_request_done", item_id))
                self.ai_requests.task_done()

    # ----------------------------------------------------------------- Step 4: Find on Screen

    def build_find_tab(self):
        root = self.find_tab
        options = screen_text.normalize_options(self.settings.get("find"))
        section = ttk.LabelFrame(root, text="Step 4 — Find on Screen (search everything shown in your videos)", padding=10)
        section.pack(fill="both", expand=True)
        ttk.Label(section, wraplength=1080, text=(
            "Reads all the text shown in your videos once, on this PC (free; no AI account or upload needed). Then you "
            "can search every video at once for a skill, an item or any words, and get the exact moments with "
            "full-size screenshots and the text, ready for Claude or ChatGPT. Reading a long walkthrough takes a while "
            "the first time; it runs by itself and continues where it stopped. Searching is instant.")).pack(anchor="w")

        videos = ttk.LabelFrame(section, text="1. Read the videos", padding=8)
        videos.pack(fill="both", expand=True, pady=(8, 0))
        ttk.Label(videos, wraplength=1040, foreground="#555", text=(
            "Videos added in Step 1 (links, playlists or files) are listed here; Load Video(s) adds video files "
            "from this PC directly.")).pack(anchor="w")
        table = ttk.Frame(videos)
        table.pack(fill="both", expand=True, pady=(5, 4))
        columns = ("title", "status", "duration", "source")
        self.find_tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="extended", height=7)
        for key, title, width, stretch in [
            ("title", "Video", 290, True),
            ("status", "On-screen text", 290, False),
            ("duration", "Duration", 75, False),
            ("source", "URL / local file", 300, True),
        ]:
            self.find_tree.heading(key, text=title)
            self.find_tree.column(key, width=width, minwidth=70, stretch=stretch)
        self.find_tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.find_tree.yview)
        scroll.pack(side="right", fill="y")
        self.find_tree.configure(yscrollcommand=scroll.set)
        self.find_tree.bind("<Button-1>", lambda e: self.toggle_tree_row(self.find_tree, e), add="+")
        self.find_tree.bind("<<TreeviewSelect>>", lambda _e: self.update_find_summary())

        manage = ttk.Frame(videos)
        manage.pack(fill="x")
        self.button(manage, "Load Video(s)…", self.load_find_videos,
                    "Add video files from this PC (for example walkthroughs you already have). They are checked, listed here and selected.",
                    scope="find").pack(side="left")
        self.button(manage, "Select all / none", lambda: self.select_all_none(self.find_tree),
                    "Select every listed video, or clear the selection if all are selected.", scope="find").pack(side="left", padx=6)
        self.button(manage, "Remove Loaded", self.remove_find_videos,
                    "Remove the selected videos that were added with Load Video(s) from the list. The video files and anything already read are kept. Videos from Step 1 are removed in Step 1.",
                    scope="find").pack(side="left")
        self.find_summary = tk.StringVar(value="0 videos")
        ttk.Label(manage, textvariable=self.find_summary).pack(side="right")

        settings = ttk.Frame(videos)
        settings.pack(fill="x", pady=(8, 0))
        ttk.Label(settings, text="Look at the picture").pack(side="left")
        self.find_interval = tk.StringVar(value=screen_text.interval_label(options["interval"]))
        interval = ttk.Combobox(settings, textvariable=self.find_interval, state="readonly", width=40,
                                values=[label for label, _value in screen_text.INTERVAL_CHOICES])
        interval.pack(side="left", padx=(6, 14))
        self.add_tooltip(interval, "How often a picture is checked for text. Every 0.5 s catches anything shown for half a second or more; every 0.25 s also catches very quick moments. Most of the time goes into decoding the video, so the choice changes the reading time less than you might expect.")
        self.find_gpu = tk.BooleanVar(value=options["gpu"])
        gpu = ttk.Checkbutton(settings, text="Use the graphics card when it is faster", variable=self.find_gpu)
        gpu.pack(side="left")
        self.add_tooltip(gpu, "Tests the graphics card for decoding and for finding text, and uses it only where it gives the same result and is clearly faster. Untick if you want it to stay free for other work.")
        self.find_auto = tk.BooleanVar(value=options["auto"])
        auto = ttk.Checkbutton(videos, text="Read automatically every video as soon as it is ready (from Step 1, or loaded here)",
                               variable=self.find_auto, command=self.on_find_options_changed)
        auto.pack(anchor="w", pady=(6, 0))
        self.add_tooltip(auto, "Paste a playlist in Step 1, click Scan and Download All, and each video is read as soon as it is downloaded. Videos loaded in Step 2 for screenshots are not read automatically.")

        actions = ttk.Frame(videos)
        actions.pack(fill="x", pady=(8, 0))
        self.find_read_btn = self.button(actions, "Read on-screen text for selected", self.read_find_selected,
                                         "Read the text shown in each selected video. Videos not downloaded yet are downloaded first with the Step 1 settings. Already-read parts are skipped, so this also continues a stopped run.",
                                         scope="find")
        self.find_read_btn.pack(side="left")
        self.find_stop_btn = self.button(actions, "Stop", self.request_find_stop,
                                         "Stop reading now. Everything read so far is kept; reading again continues where it stopped.",
                                         scope="find")
        self.find_stop_btn.pack(side="left", padx=6)
        self.find_stop_btn.configure(state="disabled")
        self.button(actions, "Open Find on Screen folder", self.open_find_folder,
                    "Open the Find on Screen folder inside the Step 1 output folder (results, text for AI, the reading log).",
                    scope="find").pack(side="left")
        self.find_status = tk.StringVar(value="Ready.")
        ttk.Label(videos, textvariable=self.find_status, wraplength=1040).pack(anchor="w", pady=(8, 0))
        self.find_progress = ttk.Progressbar(videos, maximum=100)
        self.find_progress.pack(fill="x", pady=(4, 0))
        self.find_device = tk.StringVar(value="")
        ttk.Label(videos, textvariable=self.find_device, foreground="#555", wraplength=1040).pack(anchor="w", pady=(3, 0))

        search = ttk.LabelFrame(section, text="2. Search", padding=8)
        search.pack(fill="both", expand=True, pady=(10, 0))
        ttk.Label(search, wraplength=1040, text=(
            "What to look for: one search per line, for example a skill or item name (paste a whole list to look "
            "for many at once). Every video read so far is searched, and capital letters, accents and punctuation "
            "don't matter. Find and save does it all in one click: it reads the selected videos that aren't read "
            "yet, then saves the best results.")).pack(anchor="w")
        box = ttk.Frame(search)
        box.pack(fill="x", pady=(5, 0))
        self.find_terms = tk.Text(box, height=4, wrap="none", undo=True)
        self.find_terms.pack(side="left", fill="x", expand=True)
        self.find_terms.bind("<Control-Return>", lambda _e: (self.run_find_search(), "break")[1])
        terms_scroll = ttk.Scrollbar(box, command=self.find_terms.yview)
        terms_scroll.pack(side="left", fill="y")
        self.find_terms.configure(yscrollcommand=terms_scroll.set)
        side = ttk.Frame(box)
        side.pack(side="left", padx=(10, 0), anchor="n")
        self.find_search_btn = self.button(side, "Search", self.run_find_search,
                                           "Search every video read so far (Ctrl+Enter in the box does the same).", scope="find")
        self.find_search_btn.pack(anchor="w")
        self.find_and_save_btn = self.button(
            side, "Find and save", self.find_and_save,
            f"One click: reads the selected videos that aren't read yet (downloading them first if needed), then searches "
            f"every video read so far and saves the best {FIND_SAVE_BEST} results for each line: full-size screenshots, "
            "results.txt and the PDF for Claude. All results still appear in the list below.", scope="find")
        self.find_and_save_btn.pack(anchor="w", pady=(4, 0))
        self.find_fuzzy = tk.BooleanVar(value=options["fuzzy"])
        fuzzy = ttk.Checkbutton(side, text="Also match similar spellings", variable=self.find_fuzzy,
                                command=self.on_find_options_changed)
        fuzzy.pack(anchor="w", pady=(6, 0))
        self.add_tooltip(fuzzy, "Also finds words the text reader got slightly wrong (one or two letters). Words of 5 letters or fewer are still matched exactly.")
        self.find_combine = tk.BooleanVar(value=options["combine"])
        combine = ttk.Checkbutton(side, text="One row per text (combine repeats)", variable=self.find_combine,
                                  command=self.on_find_options_changed)
        combine.pack(anchor="w")
        self.add_tooltip(combine, "The same help box shown 20 times becomes one row that lists every time it was shown. Untick to list every moment separately.")

        self.find_results_info = tk.StringVar(value="")
        ttk.Label(search, textvariable=self.find_results_info, wraplength=1040).pack(anchor="w", pady=(8, 2))
        results = ttk.Frame(search)
        results.pack(fill="both", expand=True)
        columns = ("term", "video", "time", "seen", "text")
        self.find_results_tree = ttk.Treeview(results, columns=columns, show="headings", selectmode="extended", height=10)
        for key, title, width, stretch in [
            ("term", "Search", 130, False),
            ("video", "Video", 200, False),
            ("time", "Time", 75, False),
            ("seen", "Shown", 60, False),
            ("text", "Text found (best matches first)", 520, True),
        ]:
            self.find_results_tree.heading(key, text=title, command=lambda k=key: self.sort_find_results(k))
            self.find_results_tree.column(key, width=width, minwidth=50, stretch=stretch)
        self.find_results_tree.pack(side="left", fill="both", expand=True)
        rscroll = ttk.Scrollbar(results, orient="vertical", command=self.find_results_tree.yview)
        rscroll.pack(side="right", fill="y")
        self.find_results_tree.configure(yscrollcommand=rscroll.set)
        self.find_results_tree.bind("<<TreeviewSelect>>", lambda _e: self.show_find_preview())
        self.add_tooltip(self.find_results_tree, "Click a row to see its picture below; Ctrl-click or Shift-click selects several. Click a column title to sort.")

        preview = ttk.Frame(search)
        preview.pack(fill="x", pady=(8, 0))
        self.find_preview_label = ttk.Label(preview, text="Select a result to see its picture.", anchor="center",
                                            width=60)
        self.find_preview_label.pack(side="left", anchor="n")
        text_frame = ttk.Frame(preview)
        text_frame.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.find_preview_text = tk.Text(text_frame, height=14, wrap="word")
        self.find_preview_text.pack(side="left", fill="both", expand=True)
        pscroll = ttk.Scrollbar(text_frame, command=self.find_preview_text.yview)
        pscroll.pack(side="right", fill="y")
        self.find_preview_text.configure(yscrollcommand=pscroll.set, state="disabled")

        save = ttk.Frame(search)
        save.pack(fill="x", pady=(8, 0))
        self.button(save, "Save selected results", lambda: self.save_find_results(True),
                    "Save full-size screenshots of the selected results, results.txt (times, links and all the text) and a PDF for Claude.",
                    scope="find").pack(side="left")
        self.button(save, "Save all results", lambda: self.save_find_results(False),
                    "The same for every result in the list.", scope="find").pack(side="left", padx=6)
        self.find_save_stop_btn = self.button(save, "Stop saving", self.request_find_save_stop,
                                              "Stop taking screenshots. The ones saved so far are kept, with results.txt and the PDF for them.",
                                              scope="find")
        self.find_save_stop_btn.pack(side="left", padx=(0, 6))
        self.find_save_stop_btn.configure(state="disabled")
        self.find_open_results_btn = self.button(save, "Open saved results", self.open_find_results,
                                                 "Open the folder that was saved last.", scope="find")
        self.find_open_results_btn.pack(side="left")
        self.find_open_results_btn.configure(state="disabled")
        self.button(save, "Save on-screen text for AI", self.export_find_text,
                    "Save everything read from the selected videos (or every video read, if none is selected) as text files that Claude or ChatGPT can search in plain language.",
                    scope="find").pack(side="left", padx=(16, 0))
        self.find_save_status = tk.StringVar(value="")
        ttk.Label(search, textvariable=self.find_save_status, wraplength=1040).pack(anchor="w", pady=(6, 0))
        self.find_save_progress = ttk.Progressbar(search, maximum=100)
        self.find_save_progress.pack(fill="x", pady=(4, 0))

        guide = ttk.LabelFrame(section, text="Using what you found", padding=8)
        guide.pack(fill="x", pady=(10, 0))
        for line in (
            "Claude: drag the results' \"for Claude\" PDF into the chat (each result is one page: the screenshot and the text read from it) and ask it to write it up.",
            "ChatGPT: drag results.txt and the screenshots you need (up to 20 files per message) into the chat.",
            "Questions you can't put into words to search: Save on-screen text for AI, then add those text files to a Claude Project (or a ChatGPT project) and ask in plain language, e.g. \"which skills raise Avoid?\". Every line has its time, so you can search for that text here to get the screenshot.",
        ):
            ttk.Label(guide, text="• " + line, wraplength=1040).pack(anchor="w", pady=1)

        for variable in (self.find_interval, self.find_gpu):
            variable.trace_add("write", lambda *_a: self.on_find_options_changed())
        self.update_find_summary()

    def find_options(self) -> dict:
        return screen_text.normalize_options({
            "interval": screen_text.interval_value(self.find_interval.get()), "gpu": bool(self.find_gpu.get()),
            "fuzzy": bool(self.find_fuzzy.get()), "combine": bool(self.find_combine.get()),
            "auto": bool(self.find_auto.get()),
        })

    def on_find_options_changed(self, *_args):
        self.settings["find"] = self.find_options()
        save_settings(self.settings)
        if self.find_auto.get():
            self.find_stop_requested.clear()

    def find_rows(self) -> list[dict]:
        return [item for item in self.items if not item.get("playlist")]

    def selected_find_items(self) -> list[dict]:
        selected = set(self.find_tree.selection())
        return [item for item in self.find_rows() if item["id"] in selected]

    @staticmethod
    def find_item_path(item):
        session = item.get("session") or {}
        source = session.get("source")
        if source and Path(source).is_file():
            return Path(source)
        raw = str(item.get("source") or "")
        if raw and not raw.startswith(("http://", "https://")) and Path(raw).is_file():
            return Path(raw)
        return None

    def find_key(self, path: Path) -> str:
        try:
            stat = path.stat()
        except OSError:
            return ""
        cache_key = (str(path), stat.st_size)
        if cache_key not in self._find_keys:
            self._find_keys[cache_key] = screen_text.video_key(path)
        return self._find_keys[cache_key]

    def find_status_text(self, item) -> str:
        if item["id"] in self._find_states:
            return self._find_states[item["id"]]
        if item["id"] in self._find_after_download:
            return f"Downloading first ({item.get('status') or 'waiting'})"
        if item["id"] in self._find_queue:
            return "Waiting to read"
        path = self.find_item_path(item)
        if path is None:
            if str(item.get("source") or "").startswith(("http://", "https://")):
                return "Not downloaded yet"
            return item.get("status") or "—"
        folder = screen_text.find_index_dir(self.local_output_root(), self.find_key(path))
        if folder is None:
            return "Not read yet"
        if (str(folder), str(path)) not in self._find_placed:
            self._find_placed.add((str(folder), str(path)))
            screen_text.note_video_place(folder, path)
        return screen_text.describe_status(screen_text.index_status_cached(folder))

    def refresh_find_tree(self):
        if not hasattr(self, "find_tree"):
            return
        try:
            if self.notebook.index(self.notebook.select()) != 3:
                return  # refreshed when Step 4 is shown; reading states still update live
        except Exception:
            pass
        selected = set(self.find_tree.selection())
        existing = set(self.find_tree.get_children())
        rows = self.find_rows()
        ids = {item["id"] for item in rows}
        for old in existing - ids:
            self.find_tree.delete(old)
        new_ids = []
        for index, item in enumerate(rows):
            session = item.get("session")
            details = (session or {}).get("details") or (item.get("scan") or {}).get("details") or {}
            duration = human_duration(details.get("duration")) if details.get("duration") else "—"
            values = (item.get("title") or item["source"], self.find_status_text(item), duration, item["source"])
            if item["id"] in existing:
                self.find_tree.item(item["id"], values=values)
            else:
                self.find_tree.insert("", "end", iid=item["id"], values=values)
            self.find_tree.move(item["id"], "", index)
            if item["id"] not in self._find_seen_ids:
                new_ids.append(item["id"])
        self._find_seen_ids = ids
        self.find_tree.selection_set([x for x in selected if x in ids] + new_ids)
        self.update_find_summary()

    def update_find_summary(self):
        if not hasattr(self, "find_tree"):
            return
        self.find_summary.set(f"{plural_text(len(self.find_rows()), 'video')} · {len(self.find_tree.selection())} selected")

    def set_find_state(self, item_id, state: str):
        self._find_states[item_id] = state
        if hasattr(self, "find_tree") and self.find_tree.exists(item_id):
            self.find_tree.set(item_id, "status", state)

    def open_find_folder(self):
        try:
            folder = screen_text.find_root(self.local_output_root())
            folder.mkdir(parents=True, exist_ok=True)
            self.open_path(folder)
        except Exception as exc:
            self.find_status.set(f"Could not open the Find on Screen folder: {exc}")

    def load_find_videos(self):
        """Step 4: add video files from this PC, like Load Video(s) in Step 2."""
        videos, unsupported = self.pick_video_files("Load Video(s) to Read")
        if not videos and not unsupported:
            return
        new_items, listed = [], []
        if videos:
            try:
                out_root = self.local_output_root()
                out_root.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                self.find_status.set(f"Could not use the output folder: {exc}")
                return
            by_source = {item["source"]: item for item in self.items}
            options = self.queue_item_options()
            for source in videos:
                item = by_source.get(source)
                if item is not None and item.get("error") and not item.get("session"):
                    item.update(status="Reading local video", error="")
                    new_items.append(item)
                    continue
                if item is not None:
                    listed.append(item)
                    continue
                item = new_queue_item(source, title=local_video_title(Path(source)), options=options)
                item.update(scan=None, capture_status="", auto_capture_token=None, screenshot_only=True,
                            find_loaded=True, status="Reading local video", error="")
                self.items.append(item)
                by_source[source] = item
                new_items.append(item)
        self._preparing.update(item["id"] for item in new_items)
        self.refresh_all()
        self.refresh_find_tree()
        shown = [item["id"] for item in listed + new_items if self.find_tree.exists(item["id"])]
        if shown:
            self.find_tree.selection_add(shown)
            self.find_tree.see(shown[0])
        if new_items:
            threading.Thread(
                target=self.prepare_loaded_local_videos,
                args=([(item["id"], item["source"]) for item in new_items], out_root, len(unsupported), "find_load_status"),
                daemon=True, name="vsc-find-import",
            ).start()
        parts = []
        if new_items:
            parts.append(f"Checking {len(new_items)} video(s)…")
        if listed:
            parts.append(f"{len(listed)} already in the list")
        if unsupported:
            parts.append(f"{len(unsupported)} unsupported file(s) ignored")
        text = " · ".join(parts)
        self.find_status.set(text if text.endswith("…") else text + ".")

    def remove_find_videos(self):
        selected = set(self.find_tree.selection())
        loaded = [item for item in self.items if item["id"] in selected and item.get("screenshot_only")]
        if not loaded:
            self.find_status.set("Select videos added with Load Video(s) to remove them. Videos from Step 1 are removed in Step 1.")
            return
        busy = {item["id"] for item in loaded if item["id"] in self.capture_pending_ids or item["id"] in self._find_run_ids
                or item["id"] in self._find_queue or item["id"] in self.ai_pending_ids}
        remove = {item["id"] for item in loaded} - busy
        self.items = [item for item in self.items if item["id"] not in remove]
        self._select_when_ready -= remove
        for item_id in remove:
            self._find_states.pop(item_id, None)
        self.refresh_all()
        self.refresh_find_tree()
        text = (f"Removed {plural_text(len(remove), 'video')} from the list; the files and anything already read were kept."
                if remove else "Nothing removed.")
        if busy:
            text += f" {plural_text(len(busy), 'video')} still being read, waiting or in use stayed; stop that work first."
        self.find_status.set(text)

    def read_find_selected(self, items=None):
        if self.benchmark_running:
            self.find_status.set("Wait for the download benchmark to finish, or stop it first.")
            return
        selected = items if items is not None else self.selected_find_items()
        if not selected:
            self.find_status.set("Select one or more videos first. Add them in Step 1, or with Load Video(s) here.")
            return
        self.find_stop_requested.clear()
        ready, to_download, waiting = [], [], 0
        for item in selected:
            if item["id"] in self._find_after_download or item["id"] in self._find_queue:
                waiting += 1
            elif self.find_item_path(item) is not None:
                ready.append(item)
            elif str(item.get("source") or "").startswith(("http://", "https://")):
                to_download.append(item)
        parts = []
        if ready:
            if self.find_running:
                for item in ready:
                    if item["id"] not in self._find_queue:
                        self._find_queue.append(item["id"])
                        self.set_find_state(item["id"], "Waiting to read")
                parts.append(f"{len(ready)} video(s) will be read when the current reading finishes")
            else:
                self.start_find_run(ready)
                parts.append(f"Reading {len(ready)} video(s)")
        if to_download:
            self._find_after_download.update(item["id"] for item in to_download)
            for item in to_download:
                self._find_states.pop(item["id"], None)
            if self.download_running:
                parts.append(f"{len(to_download)} video(s) are downloaded and read once the current Step 1 run "
                             "finishes (unless it is stopped)")
            else:
                self.start_download(targets=to_download)
                if self.download_running:
                    parts.append(f"downloading {len(to_download)} video(s) first with the Step 1 settings")
                else:
                    self._find_after_download.difference_update(item["id"] for item in to_download)
                    parts.append(f"could not start downloading {len(to_download)} video(s): {self.download_status.get()}")
        if waiting:
            parts.append(f"{waiting} already waiting")
        skipped = len(selected) - len(ready) - len(to_download) - waiting
        if skipped:
            parts.append(f"{skipped} local file(s) still being checked or not usable")
        text = " · ".join(parts) or "Nothing to do"
        self.find_status.set(text[:1].upper() + text[1:] + ".")
        if self.find_running or self._find_after_download:
            self.find_stop_btn.configure(state="normal")
        self.refresh_find_tree()

    def start_find_run(self, items: list[dict]):
        videos = []
        for item in items:
            path = self.find_item_path(item)
            if path is None:
                continue
            session = item.get("session") or {}
            url = str(session.get("url") or "") if not session.get("local_source") else ""
            if not url.startswith(("http://", "https://")):
                url = ""
                downloaded = vsc_download_info(path)
                if downloaded and str(downloaded.get("url") or "").startswith(("http://", "https://")):
                    url = str(downloaded["url"])
            videos.append({"item_id": item["id"], "path": str(path), "url": url,
                           "title": session.get("title") or item.get("title") or path.stem})
            self.set_find_state(item["id"], "Waiting to read")
        if not videos:
            return
        options = self.find_options()
        self._find_run_ids = {video["item_id"] for video in videos}
        self._find_run_stop = threading.Event()
        self._find_run_obj = None
        self.find_running = True
        self.find_stop_btn.configure(state="normal")
        self.find_progress["value"] = 0
        self.find_device.set("")
        threading.Thread(target=self.find_run_job, args=(videos, self.local_output_root(), options, self._find_run_stop),
                         daemon=True, name="vsc-find-run").start()

    def find_run_job(self, videos, out_root: Path, options: dict, stop: threading.Event):
        from vsc_mcp.tasks import LocalOperation
        op=LocalOperation('screen_text','Find on Screen')
        op.update('Reading screen text',phase='ocr')
        def emit(kind, payload):
            if kind=='progress' and isinstance(payload,dict):
                op.update('Reading screen text',phase='ocr',source_seconds=payload.get('done'),source_total_seconds=payload.get('total'))
            elif kind=='video' and isinstance(payload,dict):
                key=payload.get('item_id','video');entry=next((v for v in videos if v['item_id']==key),{})
                state=payload.get('state','')
                status='failed' if state.startswith('Failed') else 'completed' if state in ('Read','Done','Ready','Already read') else 'running'
                op.store.video(op.id,key,next((i for i,v in enumerate(videos) if v['item_id']==key),0),title=entry.get('title','Video'),phase=state,status=status)
            elif kind=='status':op.update(str(payload),phase='ocr')
            self.q.put(("find_" + kind, payload))

        try:
            ensure_find_libraries(emit)
            if stop.is_set():
                emit("finished", "Stopped.")
                return
            ffmpeg = find_ffmpeg()
            ffprobe = find_ffprobe(ffmpeg)
            run = screen_text.ReadRun(videos, out_root, options["interval"], ffmpeg, ffprobe, emit,
                                      stop, use_gpu=options["gpu"],
                                      script=str(Path(screen_text.__file__).resolve()))
            self._find_run_obj = run
            if stop.is_set():
                emit("finished", "Stopped.")
                return
            run.run()
            op.finish("cancelled" if stop.is_set() else "completed",{ "output_folder":str(out_root)},"Screen-text work finished")
        except Exception as exc:
            op.finish("failed",message=str(exc))
            log(f"Find on Screen reading failed: {exc}")
            traceback.print_exc()
            emit("finished", f"Reading failed: {exc}")
        finally:
            if op.store.get(op.id)["status"] in ("queued","running"):op.finish("cancelled" if stop.is_set() else "completed")
            self._find_run_obj = None
            self.q.put(("find_run_done", [video["item_id"] for video in videos]))

    def maybe_auto_find(self, item: dict):
        wanted = item["id"] in self._find_after_download
        self._find_after_download.discard(item["id"])
        if not self._find_states.get(item["id"], "").startswith(("Reading", "Waiting")):
            self._find_states.pop(item["id"], None)  # e.g. "Not downloaded": it is here now
        auto = (self.find_auto.get() and not self.find_stop_requested.is_set() and not self.benchmark_running
                and (not item.get("screenshot_only") or item.get("find_loaded")))
        if not wanted and not auto:
            return
        if self.find_item_path(item) is None or item["id"] in self._find_queue:
            return
        self._find_queue.append(item["id"])
        self.set_find_state(item["id"], "Waiting to read")
        self.find_stop_btn.configure(state="normal")
        self.after(1500, self.start_find_queue)

    def start_find_queue(self):
        if self.find_running or not self._find_queue or self.find_stop_requested.is_set():
            return
        ids = list(self._find_queue)
        self._find_queue.clear()
        items = [item for item in self.items if item["id"] in ids and self.find_item_path(item) is not None]
        for item_id in ids:
            if not any(item["id"] == item_id for item in items):
                self._find_states.pop(item_id, None)
        if items:
            self.find_status.set(f"Reading {len(items)} video(s)…")
            self.start_find_run(items)

    def request_find_stop(self):
        self.find_stop_requested.set()
        if self._find_then_save is not None:
            self._find_then_save = None
            self.find_results_info.set("Find and save was stopped before searching. Click it again to continue.")
        if self.find_auto.get():
            self.find_auto.set(False)
            self.on_find_options_changed()
            self.find_stop_requested.set()
        for item_id in list(self._find_after_download):
            self.set_find_state(item_id, "Stopped (the Step 1 download continues; stop it there)")
        self._find_after_download.clear()
        for item_id in list(self._find_queue):
            self._find_states.pop(item_id, None)
        self._find_queue.clear()
        self._find_run_stop.set()
        run = self._find_run_obj
        if run is not None:
            run.stop()  # this reading run's own processes only; saving and previews carry on
        self.find_stop_btn.configure(state="disabled")
        self.find_status.set("Stopping… everything read so far is kept." if self.find_running else "Stopped.")
        self.refresh_find_tree()

    # ......................................................................... search

    def find_terms_list(self) -> list[str]:
        return [line.strip() for line in self.find_terms.get("1.0", "end").splitlines() if line.strip()]

    def find_and_save(self):
        """One click: read what is selected and not read yet, then search and save the best results."""
        terms = self.find_terms_list()
        if not terms:
            self.find_results_info.set("Type what to look for in the box first (one search per line).")
            return
        if self.find_searching or self.find_saving:
            self.find_results_info.set("Still busy with the last search or save; click again once it has finished.")
            return
        if self.benchmark_running:
            self.find_results_info.set("Wait for the download benchmark to finish, or stop it first.")
            return
        needs = [item for item in self.selected_find_items() if not self.find_item_read(item)]
        self._find_then_save = {"terms": terms, "ids": {item["id"] for item in needs}}
        if needs:
            self.read_find_selected(needs)  # reads (downloading first if needed) whatever is not read yet
        if self.find_save_waiting():
            self.find_results_info.set(f"Find and save: reading first; then the best {FIND_SAVE_BEST} results for each "
                                       f"of {plural_text(len(terms), 'search')} are saved by themselves.")
        self.after(0, self.maybe_finish_find_and_save)

    def find_item_read(self, item) -> bool:
        """Read completely, at least as often as "Look at the picture" now asks?"""
        path = self.find_item_path(item)
        folder = screen_text.find_index_dir(self.local_output_root(), self.find_key(path)) if path else None
        if folder is None:
            return False
        status = screen_text.index_status(folder)
        return status["complete"] and min(status["intervals"] or [99.0]) <= self.find_options()["interval"] + 1e-9

    def find_save_waiting(self) -> bool:
        """Are videos of the waiting "Find and save" still being downloaded or read?"""
        plan = self._find_then_save
        if not plan:
            return False
        busy = set(self._find_after_download) | set(self._find_queue)
        if self.find_running:
            busy |= self._find_run_ids
        return bool(plan["ids"] & busy)

    def maybe_finish_find_and_save(self):
        plan = self._find_then_save
        if not plan or self.find_save_waiting():
            return
        if self.find_searching or self.find_saving:
            self.after(500, self.maybe_finish_find_and_save)
            return
        self._find_then_save = None
        self.run_find_search(terms=plan["terms"], then_save=True)

    def best_find_results(self) -> list:
        """The best few different texts of each search line (the list keeps each line's
        results best first; the same text shown again is not saved twice)."""
        chosen, counts, seen = [], {}, set()
        for result in self.find_results:
            signature = (result.term, "".join(screen_text.tokens(result.context)))
            if counts.get(result.term, 0) < FIND_SAVE_BEST and signature not in seen:
                seen.add(signature)
                counts[result.term] = counts.get(result.term, 0) + 1
                chosen.append(result)
        return chosen

    def run_find_search(self, terms=None, then_save: bool = False):
        terms = terms or self.find_terms_list()
        if not terms:
            self.find_results_info.set("Type what to look for in the box first (one search per line).")
            return
        if self.find_searching:
            return
        self.find_searching = True
        self.find_search_btn.configure(state="disabled")
        self.find_results_info.set("Searching…")
        options = self.find_options()
        out_root = self.local_output_root()

        def job():
            try:
                indexes = self.find_store.load_all(out_root)
                if not indexes:
                    self.q.put(("find_search_done", {"error": "Nothing has been read yet. Read some videos above first."}))
                    return
                results, notes = screen_text.search(indexes, terms, fuzzy=options["fuzzy"], combine=options["combine"])
                covered = sum(screen_text.index_status(index.folder, index.meta)["covered"] for index in indexes)
                self.q.put(("find_search_done", {"results": results, "notes": notes, "terms": terms,
                                                 "videos": len(indexes), "covered": covered, "then_save": then_save}))
            except Exception as exc:
                traceback.print_exc()
                self.q.put(("find_search_done", {"error": f"Search failed: {exc}"}))

        threading.Thread(target=job, daemon=True, name="vsc-find-search").start()

    def show_find_results(self, value: dict):
        self.find_searching = False
        self.find_search_btn.configure(state="normal")
        if value.get("error"):
            self.find_results_info.set(value["error"])
            return
        self.find_results = list(value["results"])
        self.find_terms_used = list(value["terms"])
        self._find_sort = ("", False)
        self.render_find_results()
        text = (f"{plural_text(len(self.find_results), 'result')} for {plural_text(len(self.find_terms_used), 'search')} "
                f"in {plural_text(value['videos'], 'video')} ({human_duration(value['covered'])} of video read so far).")
        if value["notes"]:
            text += " " + " ".join(value["notes"][:6])
            if len(value["notes"]) > 6:
                text += f" (+{len(value['notes']) - 6} more notes)"
        self.find_results_info.set(text)
        children = self.find_results_tree.get_children()
        if children:
            self.find_results_tree.selection_set(children[0])
            self.find_results_tree.see(children[0])
        if value.get("then_save"):
            best = self.best_find_results()
            if best:
                self.save_find_results(False, results=best, best=True)
            else:
                self.find_save_status.set("Find and save: nothing was found, so nothing was saved.")

    def render_find_results(self):
        tree = self.find_results_tree
        tree.delete(*tree.get_children())
        for number, result in enumerate(self.find_results):
            long_video = result.index.duration >= 3600
            context = result.context if len(result.context) <= 220 else result.context[:217] + "…"
            tree.insert("", "end", iid=str(number), values=(
                result.term, result.index.title, screen_text.clock(result.time, long_video),
                f"{result.seen}×", context))

    def sort_find_results(self, column: str):
        if not self.find_results:
            return
        reverse = self._find_sort == (column, False)
        keys = {
            "term": lambda r: r.term.casefold(),
            "video": lambda r: (r.index.title.casefold(), r.time),
            "time": lambda r: (r.index.title.casefold(), r.time),
            "seen": lambda r: r.seen,
            "text": lambda r: -r.score,
        }
        self.find_results.sort(key=keys.get(column, keys["text"]), reverse=reverse)
        self._find_sort = (column, reverse)
        self.render_find_results()

    def selected_find_results(self) -> list:
        chosen = []
        for iid in self.find_results_tree.selection():
            try:
                chosen.append(self.find_results[int(iid)])
            except (ValueError, IndexError):
                pass
        return chosen

    def show_find_preview(self):
        selected = self.selected_find_results()
        if not selected:
            return
        result = selected[0]
        long_video = result.index.duration >= 3600
        lines = [f"{result.term} — {result.index.title} — {screen_text.clock(result.time, long_video)}"]
        link = screen_text.time_link(result.index.url, result.time)
        if link:
            lines.append(link)
        if result.seen > 1:
            lines.append(f"Shown {result.seen} times: " + screen_text._times_text(result, 20))
        lines += ["", "Text with the searched words:", result.context, "", "All text read on this screen:"]
        for block in result.index.blocks(result.best[2]):
            texts = [result.lines[n] for n in block if n < len(result.lines)]
            lines.append(screen_text.join_block(texts))
        self.find_preview_text.configure(state="normal")
        self.find_preview_text.delete("1.0", "end")
        self.find_preview_text.insert("1.0", "\n".join(lines))
        self.find_preview_text.configure(state="disabled")
        self._find_preview_token += 1
        token = self._find_preview_token
        if not Path(result.index.video).is_file():
            self.find_preview_label.configure(image="", text=f"Video file not found:\n{result.index.video}")
            self._find_preview_photo = None
            return
        self.find_preview_label.configure(text="Loading picture…")
        # Wait until the selection settles (arrow keys held down), then take one picture at a time.
        if self._find_preview_job is not None:
            self.after_cancel(self._find_preview_job)
        self._find_preview_job = self.after(200, lambda: self.grab_find_preview(token, result))

    def grab_find_preview(self, token: int, result):
        self._find_preview_job = None
        if token != self._find_preview_token:
            return
        if getattr(self, "_find_preview_busy", False):
            self._find_preview_next = (token, result)  # taken once the picture being taken now is done
            return
        self._find_preview_busy = True

        def job():
            try:
                from io import BytesIO
                from PIL import Image, ImageDraw
                data = screen_text.grab_frame(find_ffmpeg(), result.index.video, result.time, max_side=1280)
                image = Image.open(BytesIO(data)).convert("RGB")
                draw = ImageDraw.Draw(image)
                if result.index.ocr_w and result.index.ocr_h:
                    sx, sy = image.width / result.index.ocr_w, image.height / result.index.ocr_h
                    block = result.block_box()
                    if block:
                        x0, y0, x1, y1 = block
                        draw.rectangle([x0 * sx - 6, y0 * sy - 6, x1 * sx + 6, y1 * sy + 6], outline=(255, 200, 0), width=3)
                    for x0, y0, x1, y1 in result.boxes():
                        draw.rectangle([x0 * sx - 3, y0 * sy - 3, x1 * sx + 3, y1 * sy + 3], outline=(255, 40, 40), width=3)
                image.thumbnail((560, 560))
                self.q.put(("find_preview", {"token": token, "image": image}))
            except Exception as exc:
                self.q.put(("find_preview", {"token": token, "error": str(exc)}))

        threading.Thread(target=job, daemon=True, name="vsc-find-preview").start()

    def set_find_preview(self, value: dict):
        self._find_preview_busy = False
        waiting = getattr(self, "_find_preview_next", None)
        self._find_preview_next = None
        if waiting is not None and waiting[0] == self._find_preview_token:
            self.grab_find_preview(*waiting)
        if value.get("token") != self._find_preview_token:
            return
        if value.get("error"):
            self.find_preview_label.configure(image="", text="Could not show the picture: " + value["error"][:200])
            self._find_preview_photo = None
            return
        try:
            from PIL import ImageTk
            self._find_preview_photo = ImageTk.PhotoImage(value["image"])
            self.find_preview_label.configure(image=self._find_preview_photo, text="")
        except Exception as exc:
            self.find_preview_label.configure(image="", text=f"Could not show the picture: {exc}")

    # ......................................................................... saving

    def save_find_results(self, selected_only: bool, results=None, best: bool = False):
        if results is None:
            results = self.selected_find_results() if selected_only else list(self.find_results)
        if not results:
            self.find_save_status.set("Select one or more results first." if selected_only else "Search first.")
            return
        if self.find_saving:
            self.find_save_status.set("Still saving the previous results…")
            return
        self.find_saving = True
        self._find_save_stop = threading.Event()
        stop = self._find_save_stop
        self.find_save_stop_btn.configure(state="normal")
        self.find_save_progress["value"] = 0
        terms = list(dict.fromkeys(result.term for result in results))
        out_root = self.local_output_root()

        def emit(kind, value):
            self.q.put(("find_save_" + kind, value))

        def job():
            try:
                ensure_ai_libraries(emit)
                folder, info = screen_text.save_results(results, terms, out_root, find_ffmpeg(), emit=emit,
                                                        stop_event=stop)
                self.q.put(("find_save_done", {"folder": str(folder), "best": best, **info}))
            except Exception as exc:
                traceback.print_exc()
                self.q.put(("find_save_done", {"error": str(exc)}))

        self.find_save_status.set(f"Saving {plural_text(len(results), 'result')}…")
        threading.Thread(target=job, daemon=True, name="vsc-find-save").start()

    def request_find_save_stop(self):
        self._find_save_stop.set()
        self.find_save_stop_btn.configure(state="disabled")
        self.find_save_status.set("Stopping… writing results.txt and the PDF for the screenshots saved so far.")

    def open_find_results(self):
        folder = self.find_last_folder
        if folder and Path(folder).is_dir():
            try:
                self.open_path(folder)
            except Exception as exc:
                self.find_save_status.set(f"Could not open the folder: {exc}")

    def export_find_text(self):
        if self.find_saving:
            self.find_save_status.set("Still saving the previous results…")
            return
        out_root = self.local_output_root()
        keys = set()
        selected = self.selected_find_items()
        for item in selected:
            path = self.find_item_path(item)
            if path is not None:
                keys.add(self.find_key(path))
        if selected and not keys:
            self.find_save_status.set("None of the selected videos has been read yet. Read them first, or clear the "
                                      "selection to save the text of every video read so far.")
            return
        self.find_saving = True
        self.find_save_status.set("Saving the on-screen text…")

        def job():
            try:
                indexes = self.find_store.load_all(out_root)
                chosen = [index for index in indexes if str(index.meta.get("key")) in keys] if keys else indexes
                if not chosen:
                    self.q.put(("find_save_done", {"error": "None of the selected videos has been read yet."
                                                   if keys else "Nothing has been read yet."}))
                    return
                files = screen_text.export_text_for_ai(chosen, out_root)
                folder = files[0].parent if files else screen_text.find_root(out_root) / screen_text.TEXT_FOLDER
                self.q.put(("find_save_done", {"folder": str(folder), "text_files": len(files), "videos": len(chosen)}))
            except Exception as exc:
                traceback.print_exc()
                self.q.put(("find_save_done", {"error": str(exc)}))

        threading.Thread(target=job, daemon=True, name="vsc-find-text").start()

    def editor_options(self):
        rows = self.schedule_values()
        if not any(row["capture"] for row in rows):
            raise ValueError("Add a new schedule, or clear ‘Already captured’ on a schedule to generate images.")
        first = rows[0]
        options = validate_options(first["unit"], first["value"], self.worker_setting.get(), schedules=rows)
        options["zip_split"] = self.zip_split_options()
        return options

    def zip_split_options(self) -> dict:
        return normalize_split({"enabled": self.zip_split_enabled.get(),
                                "limit": self.zip_split_limit.get(),
                                "unit": self.zip_split_unit.get()}, strict=True)

    def update_zip_hint(self):
        try:
            split = self.zip_split_options()
        except ValueError as exc:
            self.zip_split_hint.set(str(exc))
            return
        if split["enabled"]:
            self.zip_split_hint.set(
                f"On: each screenshot run is saved only as ZIP parts of at most {split_label(split)}, filled in name order. "
                "The unzipped folder is deleted once every part has been checked. If zipping fails or you press Stop, "
                "the folder is kept and that run's parts are removed.")
        else:
            self.zip_split_hint.set("Off: each screenshot run keeps its folder and also gets one ZIP.")

    def schedule_values(self):
        return [{"unit": row["unit"].get(), "value": row["value"].get(),
                 "offset": row["offset"].get(), "end_offset": row["end_offset"].get(),
                 "capture": not row["reference"].get()} for row in self.schedule_rows]

    def add_schedule(self, initial=None):
        recommendation = None
        if initial is None:
            try:
                prior = normalize_schedules(self.schedule_values())
                base = prior[-1]
                initial = {"unit": base["unit"], "value": float(Fraction(str(base["value"])) * 2),
                           "offset": 0, "end_offset": base.get("end_offset", 0), "capture": True}
                if self.auto_optimize_schedules.get():
                    mode = "keep_interval" if self.optimize_mode.get() == "Keep interval, adjust offset" else "best_spacing"
                    recommendation = optimize_schedule(prior, initial, mode=mode)
                    initial = recommendation["schedule"]
            except ValueError as exc:
                self.schedule_feedback.set("Could not add a schedule: " + str(exc))
                return
        frame = ttk.Frame(self.schedule_rows_box, padding=(0, 5))
        frame.pack(fill="x")
        row = {"frame": frame, "unit": tk.StringVar(value=initial.get("unit", "seconds")),
               "value": tk.StringVar(value=schedule_entry_value(initial.get('value', 30))),
               "offset": tk.StringVar(value=schedule_entry_value(initial.get('offset', 0))),
               "end_offset": tk.StringVar(value=schedule_entry_value(initial.get('end_offset', 0))),
               "reference": tk.BooleanVar(value=not initial.get("capture", True)),
               "preview": tk.StringVar(value="")}
        self.schedule_rows.append(row)
        header = ttk.Frame(frame)
        header.pack(fill="x")
        row["title"] = ttk.Label(header, text=f"Schedule {len(self.schedule_rows)}")
        row["title"].pack(side="left")
        reference = ttk.Checkbutton(header, text="Already captured", variable=row["reference"])
        reference.pack(side="left", padx=12)
        self.add_tooltip(reference, "Use this schedule as a reference for screenshots you already have. It creates no images, and exact overlaps with it are skipped. This uses the schedule you enter; it does not inspect old folders.")
        row["optimize_btn"] = self.button(header, "Optimize coverage", lambda r=row: self.optimize_schedule_row(r),
                                          "Space this schedule as far as possible from every earlier schedule, using the optimization mode below.", scope="screenshots")
        row["optimize_btn"].pack(side="left", padx=(0, 6))
        row["remove_btn"] = self.button(header, "Remove", lambda r=row: self.remove_schedule(r),
                                        "Remove this screenshot schedule. At least one schedule must remain.", scope="screenshots")
        row["remove_btn"].pack(side="left")
        fields = ttk.Frame(frame)
        fields.pack(fill="x", pady=(4, 0))
        ttk.Label(fields, text="Every").pack(side="left")
        value_entry = ttk.Entry(fields, textvariable=row["value"], width=8)
        value_entry.pack(side="left", padx=(4, 6))
        units = ttk.Combobox(fields, textvariable=row["unit"], values=("seconds", "minutes", "frames"), state="readonly", width=9)
        units.pack(side="left")
        for key, label, tooltip in (("offset", "Start offset", "First capture position, measured from the beginning. With every 8 seconds and start offset 2, captures are at 2, 10, 18, … seconds."),
                                     ("end_offset", "End offset", "Leave this many units at the end uncaptured. An end offset of 10 seconds stops captures before the final 10 seconds. Zero uses the full video.")):
            ttk.Label(fields, text=label).pack(side="left", padx=(14, 4))
            entry = ttk.Entry(fields, textvariable=row[key], width=8)
            entry.pack(side="left")
            self.add_tooltip(entry, tooltip)
        ttk.Label(frame, textvariable=row["preview"], foreground="#555", wraplength=720).pack(anchor="w", pady=(3, 0))
        for var in (row["unit"], row["value"], row["offset"], row["end_offset"], row["reference"]):
            var.trace_add("write", self.on_screenshot_options_changed)
        row["reference"].trace_add("write", lambda *_args: self.refresh_schedule_buttons())
        self.capture_unit, self.capture_value = self.schedule_rows[0]["unit"], self.schedule_rows[0]["value"]
        self.refresh_schedule_buttons()
        if not self._loading_options:
            self.on_screenshot_options_changed()
            self.update_schedule_previews()
            if recommendation:
                self.schedule_feedback.set(f"Added Schedule {len(self.schedule_rows)}: " + recommendation["message"])

    def remove_schedule(self, row):
        if len(self.schedule_rows) <= 1:
            return
        self.schedule_rows.remove(row)
        row["frame"].destroy()
        self.capture_unit, self.capture_value = self.schedule_rows[0]["unit"], self.schedule_rows[0]["value"]
        self.refresh_schedule_buttons()
        self.on_screenshot_options_changed()

    def refresh_schedule_buttons(self):
        for index, row in enumerate(self.schedule_rows):
            row["title"].configure(text=f"Schedule {index + 1}")
            row["optimize_btn"].configure(state="normal" if index and not row["reference"].get() else "disabled")
            row["remove_btn"].configure(state="normal" if len(self.schedule_rows) > 1 else "disabled")

    def update_schedule_previews(self):
        for row, values in zip(self.schedule_rows, self.schedule_values()):
            try:
                schedule = normalize_schedules([dict(values, capture=True)])[0]
                times = [schedule["offset"] + i * schedule["value"] for i in range(5)]
                points = ", ".join(f"{t:g}" for t in times)
                prefix = "Reference only" if row["reference"].get() else "Captures"
                text = f"{prefix}: {points}, … {schedule['unit']} from the beginning"
                if schedule.get("end_offset", 0):
                    text += f" · leaves final {schedule['end_offset']:g} {schedule['unit']} uncaptured"
                row["preview"].set(text)
            except ValueError as exc:
                row["preview"].set(str(exc))

    def optimize_schedule_row(self, row):
        index = self.schedule_rows.index(row)
        if index == 0:
            return
        if row["reference"].get():
            self.schedule_feedback.set("Optimize a new capture schedule. Keep already-captured timing unchanged so it matches your existing screenshots.")
            return
        try:
            raw = self.schedule_values()
            mode = "keep_interval" if self.optimize_mode.get() == "Keep interval, adjust offset" else "best_spacing"
            result = optimize_schedule(raw[:index], raw[index], mode=mode)
            schedule = result["schedule"]
            self._loading_options = True
            for key in ("unit", "value", "offset", "end_offset"):
                if key in schedule:
                    row[key].set(schedule[key] if key == "unit" else schedule_entry_value(schedule[key]))
            self._loading_options = False
            self.on_screenshot_options_changed()
            self.update_schedule_previews()
            self.schedule_feedback.set(result["message"] + " Temporal spacing helps avoid redundant timestamps; it does not measure visual changes.")
        except ValueError as exc:
            self._loading_options = False
            self.schedule_feedback.set(str(exc))

    def toggle_paste_urls(self):
        if not self._paste_open:
            self.paste_panel.pack(fill="x", after=self.paste_btn.master, pady=(0, 4))
            self._paste_open = True
            self.paste_btn.configure(text="Add URL(s)")
            self.url_text.focus_set()
            return
        urls, invalid = parse_urls(self.url_text.get("1.0", "end"))
        if urls:
            self.add_sources(urls)
            self.url_text.delete("1.0", "end")
        if invalid:
            self.download_status.set(f"Ignored {len(invalid)} invalid entry/entries; first: {str(invalid[0])[:120]}")
        if not self.url_text.get("1.0", "end").strip():
            self.paste_panel.pack_forget()
            self._paste_open = False
            self.paste_btn.configure(text="Paste URL(s)")

    def load_urls_txt(self):
        paths = filedialog.askopenfilenames(title="Load URL list(s)", filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not paths:
            return
        all_urls, invalid = [], []
        for path in paths:
            try:
                text_value = Path(path).read_text(encoding="utf-8-sig", errors="replace")
                urls, bad = parse_urls(text_value)
                all_urls.extend(urls)
                invalid.extend(bad)
            except Exception as exc:
                invalid.append(f"{path}: {exc}")
        self.add_sources(all_urls)
        if invalid:
            self.download_status.set(f"Loaded URL list(s), but ignored {len(invalid)} invalid entry/entries. First: {str(invalid[0])[:120]}")

    def pick_video_files(self, title: str) -> tuple[list[str], list[str]]:
        patterns = " ".join(f"*{ext}" for ext in sorted(VIDEO_EXTS))
        paths = filedialog.askopenfilenames(
            title=title,
            filetypes=[("Video files", patterns), ("All files", "*.*")],
        )
        videos, unsupported = [], []
        for raw in paths or ():
            candidate = Path(raw).expanduser().resolve()
            if candidate.is_file() and candidate.suffix.lower() in VIDEO_EXTS:
                videos.append(str(candidate))
            else:
                unsupported.append(str(candidate))
        return videos, unsupported

    def step1_items(self) -> list[dict]:
        """Queue rows shown in Step 1; videos loaded in Step 2 are kept out of it."""
        return [item for item in self.items if not item.get("screenshot_only")]

    def load_existing_videos(self):
        if self.download_running:
            self.download_status.set("Wait for the current scan/download run to finish before loading local videos.")
            return
        videos, unsupported = self.pick_video_files("Load Existing Video(s)")
        if not videos and not unsupported:
            return

        # Local files are already downloaded. Adding one should therefore complete
        # Step 1 immediately after a lightweight validation/probe; the user should
        # not have to click Download Selected merely to make it appear in Step 2.
        self.add_sources(videos)
        requested = set(videos)
        pending = [
            item for item in self.items
            if item.get("source") in requested and not item.get("session") and item["id"] not in self._preparing
        ]
        if pending:
            try:
                out_root = Path(self.output.get().strip() or str(DEFAULT_OUTPUT)).expanduser()
                out_root.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                self.download_status.set(f"Could not use output folder for local video metadata: {exc}")
                return
            for item in pending:
                item.update(status="Reading local video", error="")
            self._preparing.update(item["id"] for item in pending)
            self.refresh_all()
            self.download_status.set(f"Validating {len(pending)} existing video(s) for screenshots…")
            threading.Thread(
                target=self.prepare_loaded_local_videos,
                args=([(item["id"], item["source"]) for item in pending], out_root, len(unsupported)),
                daemon=True,
                name="vsc-local-import",
            ).start()
        elif videos:
            self.download_status.set("The selected local video(s) are already loaded and ready.")

        if unsupported and not pending:
            self.download_status.set(
                f"Loaded {len(videos)} existing video(s), but {len(unsupported)} file(s) were unsupported. "
                f"First: {unsupported[0][:120]}"
            )

    def prepare_loaded_local_videos(self, entries, out_root: Path, unsupported_count: int = 0, status_kind: str = "download_status"):
        ready = 0
        failed = 0
        first_error = None
        for item_id, source in entries:
            try:
                session = self.prepare_local_video_job(
                    Path(source), out_root, emit_func=lambda _kind, _value: None, item_id=item_id
                )
                self.q.put(("item_ready", {
                    "id": item_id,
                    "session": session,
                    "source": session["source"],  # the file may have been renamed after its title
                    "title": session["title"],
                    "status": "Ready",
                    "error": "",
                }))
                ready += 1
            except Exception as exc:
                failed += 1
                if first_error is None:
                    first_error = str(exc)
                self.q.put(("download_item", {
                    "id": item_id,
                    "status": "Failed",
                    "error": str(exc),
                }))

        message = f"{ready} existing video(s) ready for screenshot generation."
        if failed:
            message += f" {failed} failed validation."
            if first_error:
                message += f" First: {first_error[:160]}"
        if unsupported_count:
            message += f" {unsupported_count} unsupported file(s) ignored."
        self.q.put(("prepared", [item_id for item_id, _source in entries]))
        self.q.put((status_kind, message))

    def load_screenshot_videos(self):
        """Step 2: add local videos for screenshots only (not to the download list)."""
        videos, unsupported = self.pick_video_files("Load Video(s) for Screenshots")
        if not videos and not unsupported:
            return
        new_items, listed = [], []
        if videos:
            try:
                out_root = Path(self.output.get().strip() or str(DEFAULT_OUTPUT)).expanduser()
                out_root.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                self.screenshot_status.set(f"Could not use the output folder: {exc}")
                return
            by_source = {item["source"]: item for item in self.items}
            options = self.queue_item_options()
            for source in videos:
                item = by_source.get(source)
                if item is not None and item.get("screenshot_only") and item.get("error") and not item.get("session"):
                    # Loaded here before but not usable then: check it again.
                    item.update(status="Reading local video", error="", capture_status="")
                    new_items.append(item)
                    continue
                if item is not None:
                    listed.append(item)
                    continue
                item = new_queue_item(source, title=local_video_title(Path(source)), options=options)
                item.update(scan=None, capture_status="", auto_capture_token=None, screenshot_only=True,
                            status="Reading local video", error="")
                self.items.append(item)
                by_source[source] = item
                new_items.append(item)
        self._select_when_ready.update(item["id"] for item in new_items)
        self._preparing.update(item["id"] for item in new_items)
        self.refresh_all()
        shown = [item["id"] for item in listed if self.screenshot_tree.exists(item["id"])]
        if shown:
            self.screenshot_tree.selection_add(shown)
            self.screenshot_tree.see(shown[0])
            self.update_estimates()
        if new_items:
            threading.Thread(
                target=self.prepare_loaded_local_videos,
                args=([(item["id"], item["source"]) for item in new_items], out_root, len(unsupported), "capture_status"),
                daemon=True,
                name="vsc-screenshot-import",
            ).start()
        parts = []
        if new_items:
            parts.append(f"Checking {len(new_items)} video(s)…")
        if listed:
            parts.append(f"{len(listed)} already in the list")
        if unsupported:
            parts.append(f"{len(unsupported)} unsupported file(s) ignored")
        self.screenshot_status.set(" · ".join(parts) + ".")

    def remove_screenshot_videos(self):
        selected = set(self.screenshot_tree.selection())
        loaded = [item for item in self.items if item["id"] in selected and item.get("screenshot_only")]
        if not loaded:
            self.screenshot_status.set("Select videos you loaded in this tab to remove them. Videos from Step 1 are removed in Step 1.")
            return
        busy = {item["id"] for item in loaded if item["id"] in self.capture_pending_ids}
        remove = {item["id"] for item in loaded} - busy
        self.items = [item for item in self.items if item["id"] not in remove]
        self._select_when_ready -= remove
        self.refresh_all()
        text = f"Removed {len(remove)} video(s) from this list; the files were not touched."
        if busy:
            text += f" {len(busy)} queued for screenshots stayed; stop screenshot work first."
        self.screenshot_status.set(text)

    def on_download_quality_changed(self, *_args):
        if self.download_quality.get() in DOWNLOAD_QUALITIES:
            self.settings["download_quality"] = self.download_quality.get()
            save_settings(self.settings)

    def queue_item_options(self) -> dict:
        try:
            options = self.editor_options()
        except ValueError:
            options = {"unit": "seconds", "value": 30.0, "worker_setting": normalize_worker_setting(self.settings.get("parallel_workers"))}
        options.update(keep_source=True, include_source=False)
        return options

    def add_sources(self, sources):
        if self.download_running:
            self.download_status.set("Wait for the current scan/download run to finish before changing the queue.")
            return []
        # A playlist row that could not be read is retried when its link is added again.
        retry = {str(source).strip() for source in sources}
        self.items = [item for item in self.items
                      if not (item.get("playlist") and item.get("error") and item["source"] in retry)]
        known = {item["source"] for item in self.items}
        added, playlists = [], []
        for item in self.items:
            if item.get("screenshot_only") and item["source"] in retry:
                item["screenshot_only"] = False  # loaded in Step 2 before; now in the Step 1 list too
                added.append(item["id"])
        options = self.queue_item_options()
        for source in sources:
            source = str(source).strip()
            if not source or source in known:
                continue
            known.add(source)
            item = new_queue_item(source, options=options)
            item.update(scan=None, capture_status="", auto_capture_token=None)
            if is_playlist_url(source):
                # A placeholder row; it becomes one row per video once the playlist is read.
                item.update(playlist=True, status="Reading playlist", title="Playlist — reading…")
                playlists.append(item)
            self.items.append(item)
            added.append(item["id"])
        for item in playlists:
            stop = threading.Event()
            self._playlist_jobs[item["id"]] = {"start": time.monotonic(), "count": 0, "stop": stop}
            threading.Thread(target=self.playlist_job, args=(item["id"], item["source"], stop),
                             daemon=True, name="vsc-playlist").start()
        self.refresh_all()
        if added:
            self.tree.selection_set(added)
            self.tree.see(added[0])
        text = f"Added {len(added) - len(playlists)} video(s); skipped {len(sources) - len(added)} duplicate(s)."
        if playlists:
            text += f" Reading {len(playlists)} playlist(s)…"
        self.download_status.set(text)
        return added

    def playlist_job(self, item_id: str, url: str, stop: threading.Event):
        last = [0.0]

        def progress(count):
            now = time.monotonic()
            if now - last[0] >= 0.25:
                last[0] = now
                self.q.put(("playlist_progress", {"id": item_id, "count": count}))

        try:
            result = expand_playlist(url, progress=progress, stop_event=stop)
        except InterruptedError:
            return  # its row was deleted
        except Exception as exc:
            log(f"Playlist could not be read: {exc}")
            self.q.put(("playlist_failed", {"id": item_id, "error": str(exc)}))
            return
        self.q.put(("playlist_done", dict(result, id=item_id)))

    def finish_playlist(self, value: dict):
        self._playlist_jobs.pop(value["id"], None)
        index = next((i for i, item in enumerate(self.items) if item["id"] == value["id"]), None)
        if index is None:
            return  # the row was deleted while the playlist was being read
        placeholder = self.items[index]
        was_selected = placeholder["id"] in self.tree.selection()
        known = {item["source"] for item in self.items if item is not placeholder}
        options = self.queue_item_options()
        rows = []
        for link, title in value["videos"]:
            if link in known:
                continue
            known.add(link)
            item = new_queue_item(link, title=title, options=options)
            item.update(scan=None, capture_status="", auto_capture_token=None)
            rows.append(item)
        self.items[index:index + 1] = rows  # the videos take the playlist row's place
        self.refresh_all()
        if rows and was_selected:
            self.tree.selection_add([item["id"] for item in rows])
            self.refresh_main_tree()
        if rows:
            self.tree.see(rows[0]["id"])
        name = value.get("title") or "playlist"
        text = f"Playlist “{name}”: added {len(rows)} video(s)"
        duplicates = len(value["videos"]) - len(rows)
        if duplicates:
            text += f"; skipped {duplicates} already in the queue"
        if value.get("skipped"):
            text += f"; left out {value['skipped']} private/deleted"
        if not value["videos"] and not value.get("skipped"):
            text += " (the playlist is empty)"
        self.download_status.set(text + ".")

    def show_playlist_heartbeat(self):
        now = time.monotonic()
        for item_id, job in self._playlist_jobs.items():
            item = next((x for x in self.items if x["id"] == item_id), None)
            if item is None:
                continue
            seconds = int(now - job["start"])
            text = f"Playlist — reading… {job['count']:,} video(s) found · {seconds // 60}:{seconds % 60:02d}"
            if item.get("title") != text:
                item["title"] = text
                if self.tree.exists(item_id):
                    self.tree.set(item_id, "title", text)

    def toggle_tree_row(self, tree, event):
        # Preserve native Ctrl/Shift semantics. A plain click behaves like a checkbox toggle.
        if event.state & 0x0005:
            return None
        if tree.identify_region(event.x, event.y) not in {"cell", "tree"}:
            return None
        row = tree.identify_row(event.y)
        if not row:
            return None
        selected = set(tree.selection())
        if row in selected:
            tree.selection_remove(row)
        else:
            tree.selection_add(row)
        tree.focus(row)
        return "break"

    def select_all_none(self, tree):
        children = tree.get_children()
        if not children:
            return
        if len(tree.selection()) == len(children):
            tree.selection_remove(*children)
        else:
            tree.selection_set(children)

    def selected_main_items(self):
        selected = set(self.tree.selection())
        return [item for item in self.items if item["id"] in selected]

    def selected_ready_items(self):
        selected = set(self.screenshot_tree.selection())
        return [item for item in self.items if item["id"] in selected and item.get("session") and Path(item["session"]["source"]).is_file()]

    def delete_selected(self):
        if self.download_running:
            self.download_status.set("Stop the current scan/download run before deleting queue items.")
            return
        selected = set(self.tree.selection())
        if not selected:
            return
        if selected & self.capture_pending_ids:
            self.download_status.set("One or more selected videos are queued for screenshots. Stop screenshot work before deleting them.")
            return
        if selected & self.ai_pending_ids:
            self.download_status.set("One or more selected videos are queued for AI packs. Stop them under AI → Watch packs before deleting them.")
            return
        self._ai_after_download -= selected
        self._find_after_download -= selected
        self._find_queue = [item_id for item_id in self._find_queue if item_id not in selected]
        for item_id in selected & set(self._playlist_jobs):
            self._playlist_jobs.pop(item_id)["stop"].set()
        self.items = [item for item in self.items if item["id"] not in selected]
        self.refresh_all()

    def item_details_for_estimate(self, item):
        session = item.get("session")
        if session and isinstance(session.get("details"), dict):
            return session["details"]
        scan = item.get("scan")
        if scan and isinstance(scan.get("details"), dict):
            return scan["details"]
        return None

    def refresh_main_tree(self):
        selected = set(self.tree.selection())
        existing = set(self.tree.get_children())
        listed = self.step1_items()
        ids = {item["id"] for item in listed}
        for old in existing - ids:
            self.tree.delete(old)
        try:
            options = self.editor_options()
        except ValueError:
            options = None
        for index, item in enumerate(listed):
            details = self.item_details_for_estimate(item)
            count = count_captures(details, options["schedules"]) if details and options else 0
            duration = human_duration(details.get("duration")) if details and details.get("duration") else "—"
            values = (
                item.get("title") or item["source"],
                item.get("status") or "Queued",
                duration,
                f"{count:,}" if count else "—",
                item["source"],
            )
            if item["id"] in existing:
                self.tree.item(item["id"], values=values)
            else:
                self.tree.insert("", "end", iid=item["id"], values=values)
            self.tree.move(item["id"], "", index)
        self.tree.selection_set([x for x in selected if x in ids])
        failures = sum(bool(item.get("error")) for item in listed)
        self.queue_summary.set(f"{len(listed)} videos · {len(self.tree.selection())} selected" + (f" · {failures} failed" if failures else ""))

    def refresh_screenshot_tree(self):
        selected = set(self.screenshot_tree.selection())
        ready = [item for item in self.items if item.get("session") and Path(item["session"]["source"]).is_file()]
        ready_ids = {item["id"] for item in ready}
        rows = [item for item in self.items if item["id"] in ready_ids or item.get("screenshot_only")]
        row_ids = {item["id"] for item in rows}
        existing = set(self.screenshot_tree.get_children())
        for old in existing - row_ids:
            self.screenshot_tree.delete(old)
        try:
            options = self.editor_options()
        except ValueError:
            options = None
        for index, item in enumerate(rows):
            if item["id"] not in ready_ids:
                # Loaded in this tab and still being checked, or not a usable video.
                values = (
                    item.get("title") or Path(item["source"]).name,
                    "Not a usable video" if item.get("error") else "Checking video…",
                    "—", "—", item["source"],
                )
                if item["id"] in existing:
                    self.screenshot_tree.item(item["id"], values=values)
                else:
                    self.screenshot_tree.insert("", "end", iid=item["id"], values=values)
                self.screenshot_tree.move(item["id"], "", index)
                continue
            details = item["session"]["details"]
            count = count_captures(details, options["schedules"]) if options else 0
            values = (
                item.get("title") or item["session"].get("title") or item["source"],
                item.get("capture_status") or "Ready",
                human_duration(details.get("duration")),
                f"{count:,}" if count else "—",
                item["session"]["source"],
            )
            if item["id"] in existing:
                self.screenshot_tree.item(item["id"], values=values)
            else:
                self.screenshot_tree.insert("", "end", iid=item["id"], values=values)
            self.screenshot_tree.move(item["id"], "", index)
        kept = [x for x in selected if x in row_ids]
        if not any(x in ready_ids for x in kept) and ready:
            # Newly ready videos are selected by default so a single Generate click handles them.
            kept += [item["id"] for item in ready if item["id"] not in self.capture_pending_ids]
        # Videos loaded in this tab are selected as soon as they are ready.
        newly = [item["id"] for item in ready if item["id"] in self._select_when_ready]
        kept += [x for x in newly if x not in kept]
        self._select_when_ready &= {item["id"] for item in rows if item["id"] not in ready_ids and not item.get("error")}
        self.screenshot_tree.selection_set(kept)
        chosen = sum(x in ready_ids for x in self.screenshot_tree.selection())
        self.ready_summary.set(f"{len(ready)} videos ready · {chosen} selected")

    def refresh_all(self):
        self.refresh_main_tree()
        self.refresh_screenshot_tree()
        self.refresh_ai_tree()
        self.refresh_find_tree()
        self.on_main_selection_changed()
        self.update_estimates()

    def on_main_selection_changed(self, _event=None):
        selected = self.selected_main_items()
        self.queue_summary.set(f"{len(self.step1_items())} videos · {len(selected)} selected")
        if not selected:
            self.video_info.set("Select a video to review its scan/download details.")
            return
        item = selected[0]
        if item.get("error"):
            self.video_info.set("Error: " + item["error"])
            return
        details = self.item_details_for_estimate(item)
        if details:
            title = item.get("title") or item["source"]
            dimensions = ""
            if details.get("width") and details.get("height"):
                dimensions = f" · {details['width']} × {details['height']}"
            fps = f" · {float(details.get('fps') or 0):.3f} fps" if details.get("fps") else ""
            size = f" · {human_size(details.get('size', 0))}" if details.get("size") else ""
            phase = "downloaded" if item.get("session") else "scanned"
            self.video_info.set(f"{title} · {phase}{dimensions}{fps} · {human_duration(details.get('duration'))}{size}")
        else:
            self.video_info.set(item["source"] + " · Not scanned yet.")

    def on_screenshot_options_changed(self, *_args):
        if self._loading_options:
            return
        self.schedule_feedback.set("")
        if self._options_update_id is not None:
            self.after_cancel(self._options_update_id)
        self._options_update_id = self.after(250, self.apply_screenshot_options_changed)

    def apply_screenshot_options_changed(self):
        self._options_update_id = None
        self.refresh_schedule_buttons()
        self.update_schedule_previews()
        self.settings["parallel_workers"] = normalize_worker_setting(self.worker_setting.get())
        self.settings["auto_optimize_schedules"] = self.auto_optimize_schedules.get()
        self.settings["optimize_mode"] = self.optimize_mode.get()
        try:
            self.settings["schedules"] = normalize_schedules(self.schedule_values())
        except ValueError:
            pass
        try:
            self.settings["zip_split"] = self.zip_split_options()
        except ValueError:
            pass  # keep the last usable ZIP setting; the hint explains the problem
        self.update_zip_hint()
        self.update_output_hint()
        save_settings(self.settings)
        self.refresh_main_tree()
        self.refresh_screenshot_tree()
        self.update_estimates()

    def update_estimates(self):
        self.update_output_size_estimate()
        try:
            options = self.editor_options()
        except ValueError as exc:
            self.queue_estimate_var.set("Queue estimate: " + str(exc))
            self.ready_estimate_var.set("Ready selection: check the screenshot schedules.")
            return

        scanned = []
        unknown = 0
        total_duration = 0.0
        total_images = 0
        total_eta = 0.0
        eta_known = 0
        eta_sources = set()
        for item in self.step1_items():
            if item.get("playlist"):
                continue
            details = self.item_details_for_estimate(item)
            if not details:
                unknown += 1
                continue
            scanned.append(item)
            total_duration += float(details.get("duration") or 0)
            count = count_captures(details, options["schedules"])
            total_images += count
            predicted, source = predict_capture_seconds(details, options["unit"], options["value"], options["worker_setting"], count, options["schedules"])
            if predicted is not None:
                total_eta += predicted
                eta_known += 1
                if source:
                    eta_sources.add(source)
        if scanned:
            text = f"Queue estimate: {total_images:,} screenshots from {len(scanned)} scanned video(s) · {human_duration(total_duration)} total video"
            if unknown:
                text += f" · {unknown} unscanned"
            if eta_known == len(scanned) and scanned:
                label = next(iter(eta_sources)) if len(eta_sources) == 1 else "saved performance history"
                text += f" · ETA ~{human_eta(total_eta)} ({label})"
            elif eta_known:
                text += f" · ETA ~{human_eta(total_eta)} for {eta_known}/{len(scanned)} with history"
            else:
                text += " · ETA will calibrate from completed runs"
            self.queue_estimate_var.set(text)
        else:
            self.queue_estimate_var.set("Queue estimate: scan videos to calculate screenshot totals.")

        selected = self.selected_ready_items()
        if not selected:
            self.ready_estimate_var.set("Ready selection: no videos selected.")
        else:
            images = 0
            duration = 0.0
            eta = 0.0
            eta_count = 0
            for item in selected:
                details = item["session"]["details"]
                count = count_captures(details, options["schedules"])
                images += count
                duration += float(details.get("duration") or 0)
                pred, _src = predict_capture_seconds(details, options["unit"], options["value"], options["worker_setting"], count, options["schedules"])
                if pred is not None:
                    eta += pred
                    eta_count += 1
            text = f"Ready selection: {len(selected)} video(s) · {images:,} screenshots · {human_duration(duration)} source video"
            if eta_count == len(selected):
                text += f" · ETA ~{human_eta(eta)}"
            elif eta_count:
                text += f" · partial ETA ~{human_eta(eta)}"
            else:
                text += " · ETA will calibrate from completed runs"
            self.ready_estimate_var.set(text)

    def screenshot_size_key(self, item):
        try:
            source = Path(item["session"]["source"])
            info = source.stat()
        except (KeyError, TypeError, OSError):
            return None
        return (str(source), info.st_size, info.st_mtime_ns)

    def average_screenshot_bytes(self, item):
        """Average screenshot size for this video, or None while it is measured."""
        key = self.screenshot_size_key(item)
        if key is None:
            return 0.0
        if key in self._shot_bytes:
            return self._shot_bytes[key]
        if key not in self._shot_bytes_pending:
            self._shot_bytes_pending.add(key)
            details = item["session"].get("details") or {}
            self._shot_sampler_queue.put((key, float(details.get("duration") or 0),
                                          int(details.get("width") or 0), int(details.get("height") or 0)))
            if not self._shot_sampler_started:
                self._shot_sampler_started = True
                threading.Thread(target=self.screenshot_sampler_loop, daemon=True, name="vsc-shot-size").start()
        return None

    def screenshot_sampler_loop(self):
        ffmpeg = None
        while True:
            key, duration, width, height = self._shot_sampler_queue.get()
            try:
                ffmpeg = ffmpeg or find_ffmpeg()
                average = sample_screenshot_bytes(ffmpeg, Path(key[0]), duration)
            except Exception:
                average = None
            if not average and width and height:
                average = width * height * FALLBACK_JPEG_BYTES_PER_PIXEL
            self.q.put(("screenshot_size", {"key": key, "bytes": float(average or 0)}))

    def update_output_size_estimate(self):
        """Expected size of what Generate will save for the selected videos."""
        if not hasattr(self, "output_size_hint"):
            return
        try:
            options = self.editor_options()
            split = self.zip_split_options()
        except ValueError:
            self.output_size_hint.set("")
            return
        selected = self.selected_ready_items()
        if not selected:
            self.output_size_hint.set("Expected output size: select videos above to see it.")
            return
        videos, waiting, unknown = [], 0, 0
        for item in selected:
            average = self.average_screenshot_bytes(item)
            if average is None:
                waiting += 1
                continue
            if not average:
                unknown += 1
                continue
            count = count_captures(item["session"]["details"], options["schedules"])
            # index.html and timestamps.csv grow with the count; the rest is a few KB.
            videos.append((count, count * (average + 300) + 20_000))
        if waiting:
            self.output_size_hint.set(f"Expected output size: measuring screenshots for {waiting} of {len(selected)} selected video(s)…")
            return
        if not videos:
            self.output_size_hint.set("Expected output size: unknown for the selected video(s).")
            return

        def parts_for(count, size):
            if split["unit"] == "files":
                return max(1, math.ceil((count + 5) / int(split["limit"])))
            return max(1, math.ceil(size / (float(split["limit"]) * (1e6 if split["unit"] == "MB" else 1e9))))

        shots = sum(count for count, _size in videos)
        total = sum(size for _count, size in videos)
        label = "the selected video" if len(selected) == 1 else f"the {len(selected)} selected videos"
        if split["enabled"]:
            if self.output_mode.get() == "project":
                parts = parts_for(shots, total)
            else:
                parts = sum(parts_for(count, size) for count, size in videos)
            text = (f"Expected output size for {label}: ~{human_bytes(total)} "
                    f"({shots:,} screenshots in about {parts:,} ZIP part{'s' if parts != 1 else ''}).")
        else:
            text = (f"Expected output size for {label}: ~{human_bytes(2 * total)} "
                    f"({shots:,} screenshots: ~{human_bytes(total)} in folders plus ~{human_bytes(total)} in ZIPs).")
        if unknown:
            text += f" Not counted: {unknown} video(s) whose screenshot size couldn't be measured."
        self.output_size_hint.set(text)

    def update_output_hint(self):
        self.update_output_size_estimate()
        zip_only = False
        if hasattr(self, "zip_split_enabled"):
            try:
                zip_only = self.zip_split_options()["enabled"]
            except ValueError:
                zip_only = bool(self.zip_split_enabled.get())
        if self.output_mode.get() == "project":
            if zip_only:
                self.output_hint.set("Screenshot runs combine their selected videos into one project, saved only as ZIP parts (see ZIP output in Step 2). Downloaded source videos remain outside the ZIPs.")
            else:
                self.output_hint.set("Screenshot runs combine their selected videos into one project folder and one ZIP. Downloaded source videos remain outside the ZIP.")
        elif zip_only:
            self.output_hint.set("Each video keeps its own folder. Every screenshot run is saved only as ZIP parts in that video's Captures folder (see ZIP output in Step 2).")
        else:
            self.output_hint.set("Each video keeps its own folder. Every screenshot run gets a new capture folder and ZIP.")
        if hasattr(self, "project_entry"):
            self.project_entry.configure(state="normal" if self.output_mode.get() == "project" and not self.download_running else "disabled")

    def browse_output(self):
        path = filedialog.askdirectory(initialdir=self.output.get() or str(DEFAULT_OUTPUT))
        if path:
            self.output.set(path)

    def open_path(self, path):
        if os.name == "nt":
            os.startfile(str(path))
        else:
            subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])

    def open_output(self):
        try:
            path = Path(self.output.get().strip() or str(DEFAULT_OUTPUT)).expanduser()
            path.mkdir(parents=True, exist_ok=True)
            self.open_path(path)
        except Exception as exc:
            self.download_status.set(f"Could not open folder: {exc}")

    def set_download_busy(self, busy: bool):
        self.download_running = busy
        for widget in self._main_controls:
            try:
                if widget in {self.stop_download_btn}:
                    continue
                if isinstance(widget, ttk.Combobox):
                    widget.configure(state="disabled" if busy else "readonly")
                else:
                    widget.configure(state="disabled" if busy else "normal")
            except Exception:
                pass
        self.stop_download_btn.configure(state="normal" if busy else "disabled")
        self.update_output_hint()

    def scan_remote_source(self, url: str) -> dict:
        info, extra, resolve_mode = resolve_metadata(url)
        return {
            "title": str(info.get("title") or "video"),
            "id": output_id(info, url),
            "details": scan_details_from_info(info),
            "target_height": best_available_height(info),
            "resolve_mode": resolve_mode,
            "extra": list(extra),
            "info": info,
            "scanned_at": time.time(),
        }

    def scan_local_source(self, source: Path) -> dict:
        source = Path(source).expanduser().resolve()
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe(ffmpeg)
        ok, detail = inspect_video(ffmpeg, source)
        if not ok:
            raise RuntimeError(f"The selected file does not contain a usable video stream: {detail}")
        details = probe_source_details(ffprobe, source)
        downloaded = vsc_download_info(source)
        identity = downloaded["id"] if downloaded else hashlib.sha1(str(source).encode("utf-8", errors="replace")).hexdigest()[:10]
        return {"title": local_video_title(source), "id": identity, "details": details, "resolve_mode": "local file", "extra": [], "info": None, "target_height": int(details.get("height") or 0)}

    def start_download_benchmark(self):
        if self.download_running:
            return
        if self.capture_running or self.capture_pending_ids or not self.capture_requests.empty():
            self.download_status.set("Finish or stop screenshot generation first, so it does not compete with the benchmark for CPU or disk.")
            return
        if self._playlist_jobs:
            self.download_status.set("Still reading playlist(s). Try again once their videos appear in the queue.")
            return
        targets = self.selected_main_items()
        if len(targets) != 1 or targets[0].get("playlist"):
            self.download_status.set("Select exactly one YouTube video to benchmark.")
            return
        source = str(targets[0].get("source") or "").strip()
        if not is_youtube_url(source):
            self.download_status.set("The download benchmark is for one selected YouTube URL.")
            return
        if not self.output.get().strip():
            self.download_status.set("Choose an output folder first.")
            return
        out_root = Path(self.output.get()).expanduser()
        try:
            out_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.download_status.set(f"Could not use output folder: {exc}")
            return
        self.download_stop_requested.clear()
        self.download_progress["value"] = 0
        previous_status = str(targets[0].get("status") or "Queued")
        self.benchmark_running = True
        self.set_download_busy(True)
        self.benchmark_report_folder = None
        self.benchmark_folder_btn.configure(state="disabled")
        self.q.put(("benchmark_plan", benchmark_plan()))
        self.download_status.set("Benchmark: resolving one 720p format for six fresh downloads (4 / 8 / 16 connections)…")
        self.q.put(("download_item", {"id": targets[0]["id"], "status": "Benchmarking 0/6"}))
        threading.Thread(
            target=self.download_benchmark_job,
            args=(copy.deepcopy(targets[0]), out_root, previous_status),
            daemon=True, name="vsc-download-benchmark",
        ).start()

    def download_benchmark_job(self, item: dict, out_root: Path, previous_status: str):
        url = str(item.get("source") or "")
        bench_root = report_folder = None
        report = None
        active_row = None
        suite_started = time.monotonic()
        stop = self.download_stop_requested

        def check_stop():
            if stop.is_set():
                raise InterruptedError("Benchmark stopped by user.")

        def safe_error(exc):
            # Exceptions can include signed media URLs. Reports need the reason,
            # not temporary credentials/query strings from the underlying client.
            return re.sub(r"https?://[^\s<>\"']+", "<media URL>", str(exc))[:2000]

        def publish(row):
            self.q.put(("benchmark_row", dict(row)))

        def checkpoint():
            if report_folder is not None and report is not None:
                report["wall_elapsed_seconds"] = time.monotonic() - suite_started
                write_benchmark_report(report_folder, report)

        try:
            check_stop()
            info, extra, _mode = resolve_metadata(url, stop_event=stop)
            check_stop()
            fmt = benchmark_format_720p(info)
            if fmt is None or not fmt.get("format_id"):
                raise RuntimeError("No direct 720p format with a stable format ID was available for this benchmark.")
            format_id = str(fmt["format_id"])
            title = str(info.get("title") or item.get("title") or "YouTube video")
            media_id = output_id(info, url)
            plan = benchmark_plan(prior_download_benchmark_count(fmt))
            self.q.put(("benchmark_plan", plan))
            bench_root = unique_path(out_root / "_VSC Download Benchmark Temp" / media_id)
            bench_root.mkdir(parents=True, exist_ok=True)
            report_folder = unique_path(out_root / "Download Benchmarks" / f"{time.strftime('%Y-%m-%d %H-%M-%S')} - {media_id}")
            report = {
                "version": 3, "build": APP_BUILD, "timestamp": time.time(),
                "url": url, "title": title, "state": "running",
                "format": {key: fmt.get(key) for key in ("format_id", "height", "fps", "vcodec", "acodec", "ext", "protocol")},
                "connection_counts": list(BENCHMARK_CONNECTION_COUNTS), "results": plan,
                "preference_saved": False,
                "measurement_notes": [
                    "One full fresh download per configuration, sequentially, never reusing existing sources.",
                    "Same pinned 720p format; signed URL refresh and common range probing occur outside the measured transfer.",
                    "Elapsed includes downloader process startup and transfer through process exit, but excludes hashing and the file-stability delay.",
                    "connections means configured parallelism, not a measurement of simultaneously open sockets; sampled_peak_connections, when present, is only aria2's sampled readout.",
                    "Average is exact completed bytes divided by elapsed seconds; peak is downloader-reported with method-dependent sampling.",
                    "JSON/CSV throughput is bytes/second; the on-screen table uses MiB/second (1 MiB = 1,048,576 bytes).",
                    "SHA-256 verifies content as well as size. Failed tests do not silently fall back. A stopped or mismatched suite cannot replace the old default.",
                    "One sample per configuration is not a statistical guarantee; alternating method order and reversing counts on repeats reduce systematic order bias.",
                ],
            }
            checkpoint()
            self.q.put(("benchmark_folder", str(report_folder)))
            first_probe = probe_direct_isolated(info, fmt, bench_root, stop_event=stop)
            expected = first_probe[0]
            if expected <= 0:
                raise RuntimeError("The selected format did not report an exact positive byte size.")
            report["expected_bytes"] = expected
            report["planned_media_bytes"] = expected * len(plan)
            checkpoint()
            self.q.put(("benchmark_summary", f"Format {format_id} · 720p · {expected:,} bytes per test · about {human_size(expected * len(plan))} of video traffic for all six, plus retries/overhead. Temporary copies are removed after each test."))
            baseline_identity = benchmark_format_identity(fmt)
            for index, row in enumerate(plan):
                check_stop()
                active_row = row
                method = row["method"]
                connections = row["requested_connections"]
                label = f"{BENCHMARK_METHOD_LABELS[method]} · {connections} connections"
                base = index * (100.0 / len(plan))
                row["status"] = "Preparing"
                publish(row)
                self.q.put(("download_progress", base))
                self.q.put(("download_status", f"Test {index + 1}/6 — {label} — preparing a fresh download…"))
                self.q.put(("download_item", {"id": item.get("id"), "status": f"Benchmarking {index + 1}/6"}))
                method_dir = bench_root / f"{index + 1}-{method}-{connections}"
                method_dir.mkdir(parents=True, exist_ok=True)
                peak = {"bps": 0.0}

                def progress(percent, eta_text, speed_text, *, _row=row, _index=index, _label=label, _peak=peak):
                    pct = max(0.0, min(100.0, float(percent or 0.0)))
                    _peak["bps"] = max(_peak["bps"], parse_speed_bytes_per_second(speed_text))
                    _row["status"] = f"Downloading {pct:.0f}%"
                    publish(_row)
                    self.q.put(("download_progress", (_index + pct / 100.0) * 100.0 / len(plan)))
                    parts = [f"Test {_index + 1}/6 — {_label}", f"{pct:.1f}%"]
                    if speed_text:
                        parts.append(str(speed_text).strip())
                    if eta_text and str(eta_text).strip() not in {"Unknown", "--:--", "00:00"}:
                        parts.append(f"This test ETA {str(eta_text).strip()}")
                    self.q.put(("download_status", " · ".join(parts)))

                try:
                    # Each pass uses fresh metadata to avoid expired signed URLs.
                    # yt-dlp receives that metadata directly, so it cannot choose
                    # or resolve a different format inside the timed transfer.
                    if index == 0:
                        fresh_info, fresh_fmt, fresh_extra, probe = info, fmt, extra, first_probe
                    else:
                        fresh_info, fresh_extra, _ = resolve_metadata(url, stop_event=stop)
                        fresh_fmt = format_by_id(fresh_info, format_id)
                        if fresh_fmt is None or not is_direct_http_format(fresh_fmt) or benchmark_format_identity(fresh_fmt) != baseline_identity:
                            row["validation_error"] = True
                            raise RuntimeError(f"Format {format_id} changed or is unavailable after refresh; this pass is not comparable.")
                        probe = probe_direct_isolated(fresh_info, fresh_fmt, method_dir, stop_event=stop)
                    check_stop()
                    if probe[0] != expected:
                        row["validation_error"] = True
                        raise RuntimeError(f"The refreshed stream reports {probe[0]:,} bytes instead of {expected:,}.")
                    if not probe[1]:
                        raise RuntimeError("The server did not confirm byte-range support; no single-connection fallback is allowed in this matrix.")
                    row["status"] = "Downloading"
                    publish(row)
                    checkpoint()
                    if method == DOWNLOAD_METHOD_VSC:
                        if not find_aria2c():
                            raise RuntimeError("aria2c is unavailable. Run the normal launcher to repair it; this test will not be mislabeled using native fallback.")
                        metrics = {}
                        path = _run_video_download_once(
                            url, method_dir, fresh_extra, force_native=False,
                            progress_cb=progress, stop_event=stop, format_selector=format_id,
                            connection_count=connections, resolved_info=locked_metadata(fresh_info, fresh_fmt),
                            wait_for_stability=False, metrics=metrics,
                        )
                        size = int(path.stat().st_size)
                        elapsed = float(metrics["elapsed_seconds"])
                        average = size / max(0.001, elapsed)
                        row.update({"downloader": "yt-dlp + aria2c", "bytes": size,
                                    "elapsed_seconds": elapsed, "avg_bps": average,
                                    "peak_bps": max(peak["bps"], average),
                                    "sampled_peak_connections": metrics.get("sampled_peak_connections")})
                    else:
                        path = method_dir / f"source.{str(fresh_fmt.get('ext') or 'mp4').lower()}"
                        result = omm_style_download_isolated(
                            fresh_info, fresh_fmt, path, progress_cb=progress, stop_event=stop,
                            connection_count=connections, probe_result=probe, strict_connections=True,
                        )
                        row.update({key: result[key] for key in ("bytes", "elapsed_seconds", "avg_bps", "peak_bps", "connections")})
                        row["peak_bps"] = max(float(row["peak_bps"]), peak["bps"])
                        row["downloader"] = "VSC OMM-style fixed direct ranges"
                    check_stop()
                    if int(row.get("connections") or 0) != connections:
                        row["validation_error"] = True
                        raise RuntimeError("The transport did not honor the requested connection setting.")
                    if int(row["bytes"]) != expected or path.stat().st_size != expected:
                        row["validation_error"] = True
                        raise RuntimeError(f"Incomplete or different stream: expected {expected:,} bytes, got {int(row['bytes']):,}.")
                    row["status"] = "Verifying content"
                    publish(row)
                    self.q.put(("download_status", f"Test {index + 1}/6 — {label} — verifying SHA-256 (not counted in download time)…"))
                    row["sha256"] = sha256_file(path, stop)
                    if report.get("reference_sha256") and row["sha256"] != report["reference_sha256"]:
                        row["validation_error"] = True
                        raise RuntimeError("The byte count matches, but SHA-256 differs from the earlier download. The stream content is not identical; no new default will be learned.")
                    report.setdefault("reference_sha256", row["sha256"])
                    row.update({"success": True, "verified": True, "status": "Verified"})
                    log(f"Benchmark {index + 1}/6: {label} — {row['bytes']:,} bytes in {row['elapsed_seconds']:.3f}s, {benchmark_rate(row['avg_bps'])} average.")
                except InterruptedError:
                    raise
                except Exception as exc:
                    row.update({"success": False, "verified": False,
                                "status": "Invalid" if row.get("validation_error") else "Failed",
                                "error": safe_error(exc)})
                    log(f"Benchmark {index + 1}/6 failed: {row['error']}")
                finally:
                    # These are isolated test-only directories; normal downloaded
                    # sources and pre-existing screenshot folders are untouched.
                    shutil.rmtree(method_dir, ignore_errors=True)
                    publish(row)
                    checkpoint()
                self.q.put(("download_progress", (index + 1) * 100.0 / len(plan)))
            check_stop()
            active_row = None
            report["state"] = "completed"
        except InterruptedError:
            if report is not None:
                report["state"] = "stopped"
                if active_row is not None and not active_row.get("success"):
                    active_row.update({"status": "Stopped", "success": False, "error": "Stopped by user."})
            else:
                self.q.put(("download_status", "Benchmark stopped before any tests. Previous default unchanged."))
        except Exception as exc:
            reason = safe_error(exc)
            log(f"Download benchmark failed: {reason}")
            if report is not None:
                report["state"] = "error"
                report["error"] = reason
            else:
                self.q.put(("download_status", f"Download benchmark failed: {reason}"))
        finally:
            if report is not None:
                for row in report["results"]:
                    if row["status"] in {"Queued", "Preparing", "Downloading", "Verifying content"} or str(row["status"]).startswith("Downloading "):
                        row["status"] = "Not run" if row["status"] == "Queued" else "Stopped" if report["state"] == "stopped" else "Failed"
                    publish(row)
                report["wall_elapsed_seconds"] = time.monotonic() - suite_started
                try:
                    assessment = record_download_benchmark(report)
                    write_benchmark_report(report_folder, report)
                    winner = assessment["winner"]
                    verified = assessment["verified_tests"]
                    if winner and report["preference_saved"]:
                        final = f"Benchmark complete — {verified}/6 verified. Learned default: {BENCHMARK_METHOD_LABELS[winner['method']]} at {winner['connections']} connections ({benchmark_rate(winner['avg_bps'])} average)."
                    elif winner:
                        final = "Benchmark finished, but the winning preference could not be saved. See the results folder."
                    else:
                        state = "stopped" if report["state"] == "stopped" else "failed" if report["state"] == "error" else "finished"
                        final = f"Benchmark {state} — {verified}/6 verified. {assessment['reason']}"
                    if report.get("error"):
                        final += " " + str(report["error"])
                    comparisons = []
                    for pair in assessment["comparisons"]:
                        if pair["winner"]:
                            comparisons.append(f"{pair['connections']} connections: {BENCHMARK_METHOD_LABELS[pair['winner']]} {pair['speed_ratio']:.2f}× faster")
                    detail = " · ".join(comparisons)
                    detail += ("\n" if detail else "") + f"Results saved to: {report_folder}"
                    if verified < 6 and winner:
                        detail += "\nSome tests failed; the saved default is the fastest verified successful test."
                    if not report.get("history_saved"):
                        detail += "\nPerformance history could not be saved; the CSV/JSON report is still available here."
                    self.q.put(("benchmark_summary", detail))
                    self.q.put(("download_status", final))
                    if report["state"] == "completed":
                        self.q.put(("download_progress", 100.0))
                except Exception as exc:
                    self.q.put(("download_status", f"Benchmark ended, but saving the final report failed: {safe_error(exc)}. Earlier checkpoints may remain in {report_folder}."))
            if bench_root is not None:
                shutil.rmtree(bench_root, ignore_errors=True)
                try:
                    bench_root.parent.rmdir()
                except OSError:
                    pass
            self.q.put(("download_item", {"id": item.get("id"), "status": previous_status}))
            self.q.put(("benchmark_done", None))

    def start_download(self, all_items=False, targets=None):
        if self.download_running:
            return
        if self._playlist_jobs:
            self.download_status.set("Still reading playlist(s). Downloads can start once their videos appear in the queue.")
            return
        if targets is None:
            targets = self.step1_items() if all_items else self.selected_main_items()
        else:
            targets = list(targets)
        unreadable = [item for item in targets if item.get("playlist")]
        targets = [item for item in targets if not item.get("playlist")]
        if not targets:
            self.download_status.set(
                "A playlist that could not be read can't be downloaded; paste its link again to retry."
                if unreadable else "Add videos and select one or more rows first.")
            return
        if not self.output.get().strip():
            self.download_status.set("Choose an output folder.")
            return
        out_root = Path(self.output.get()).expanduser()
        try:
            out_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.download_status.set(f"Could not use output folder: {exc}")
            return
        self.download_stop_requested.clear()
        snapshots = [copy.deepcopy(item) for item in targets]
        self._download_run_ids = {item["id"] for item in targets}  # Step 3 waits on these
        for item in targets:
            item.update(status="Waiting to scan", error="")
        self.download_progress["value"] = 0
        self.set_download_busy(True)
        self.download_status.set(f"Scanning {len(snapshots)} video(s) before downloading…")
        self.refresh_main_tree()
        threading.Thread(
            target=self.download_batch_job,
            args=(snapshots, out_root, self.reuse_policy.get(), quality_height(self.download_quality.get())),
            daemon=True,
        ).start()

    def request_download_stop(self):
        self.download_stop_requested.set()
        self.stop_download_btn.configure(state="disabled")
        self.download_status.set("Stopping scan/download work…")

    def download_batch_job(self, items, out_root: Path, reuse_policy: str, max_height: int = 0):
        scanned: dict[str, dict] = {}
        total = max(1, len(items))
        try:
            # Phase 1: scan targets concurrently. Metadata resolution is mostly
            # network-bound; a small pool substantially shortens large batches
            # without creating an excessive number of YouTube requests.
            scan_workers = max(1, min(BATCH_SCAN_WORKERS, len(items)))
            self.q.put(("download_status", f"Scanning {len(items)} video(s) with up to {scan_workers} parallel metadata checks…"))

            def scan_one(item):
                item_id = item["id"]
                title = item.get("title") or item["source"]
                self.q.put(("download_item", {"id": item_id, "status": "Scanning", "error": ""}))
                source = item["source"]
                remote = urlparse(source).scheme.lower() in {"http", "https"}
                scan = self.scan_remote_source(source) if remote else self.scan_local_source(Path(source))
                return item_id, title, scan

            completed_scans = 0
            with ThreadPoolExecutor(max_workers=scan_workers, thread_name_prefix="vsc-scan") as pool:
                futures = {pool.submit(scan_one, item): item for item in items}
                for future in as_completed(futures):
                    item = futures[future]
                    item_id = item["id"]
                    completed_scans += 1
                    try:
                        found_id, _title, scan = future.result()
                        scanned[found_id] = scan
                        self.q.put(("item_scanned", {
                            "id": found_id,
                            "title": scan["title"],
                            "scan": {k: v for k, v in scan.items() if k not in {"info", "extra"}},
                            "status": "Scanned",
                        }))
                    except Exception as exc:
                        self.q.put(("download_item", {"id": item_id, "status": "Scan failed", "error": str(exc)}))
                    self.q.put(("download_progress", 25.0 * completed_scans / total))
                    self.q.put(("download_status", f"Scanned {completed_scans}/{len(items)} video(s)…"))
                    if self.download_stop_requested.is_set():
                        for pending in futures:
                            pending.cancel()
                        break

            if self.download_stop_requested.is_set():
                self.q.put(("download_status", "Stopped after scanning."))
                return

            self.q.put(("scan_complete", None))
            downloadables = [item for item in items if item["id"] in scanned]
            for index, item in enumerate(downloadables):
                if self.download_stop_requested.is_set():
                    break
                item_id = item["id"]
                scan = scanned[item_id]
                title = scan["title"]
                self.q.put(("download_item", {"id": item_id, "status": "Downloading", "title": title, "error": ""}))
                self.q.put(("download_status", f"Downloading {index + 1}/{len(downloadables)} — {title}"))

                def progress_cb(percent, eta_text, speed_text, *, _id=item_id, _title=title, _index=index):
                    status = "Downloading"
                    if percent is not None:
                        status += f" {percent:.0f}%"
                    payload = {"id": _id, "status": status}
                    self.q.put(("download_item", payload))
                    parts = [f"Downloading {_index + 1}/{len(downloadables)} — {_title}"]
                    if percent is not None:
                        parts.append(f"{percent:.1f}%")
                    if speed_text:
                        parts.append(speed_text.strip())
                    if eta_text and eta_text.strip() not in {"Unknown", "--:--"}:
                        parts.append(f"ETA {eta_text.strip()}")
                    self.q.put(("download_status", " · ".join(parts)))
                    base = 25.0 + (75.0 * _index / max(1, len(downloadables)))
                    frac = (percent or 0.0) / 100.0
                    self.q.put(("download_progress", base + frac * (75.0 / max(1, len(downloadables)))))

                try:
                    source = item["source"]
                    remote = urlparse(source).scheme.lower() in {"http", "https"}
                    if remote:
                        resolved = dict(scan)
                        session = self.prepare_video_job(
                            source,
                            out_root,
                            reuse_policy,
                            max_height=max_height,
                            resolved=resolved,
                            emit_func=lambda _kind, _value: None,
                            progress_cb=progress_cb,
                            stop_event=self.download_stop_requested,
                        )
                    else:
                        session = self.prepare_local_video_job(Path(source), out_root, emit_func=lambda _kind, _value: None,
                                                               item_id=item_id)
                    ready = {"id": item_id, "session": session, "title": session["title"], "status": "Ready", "error": ""}
                    if not remote:
                        ready["source"] = session["source"]  # the file may have been renamed after its title
                    self.q.put(("item_ready", ready))
                except InterruptedError:
                    self.q.put(("download_item", {"id": item_id, "status": "Stopped", "error": ""}))
                    break
                except Exception as exc:
                    log(f"\nFAILED VIDEO: {item['source']}\n{exc}")
                    traceback.print_exc()
                    self.q.put(("download_item", {"id": item_id, "status": "Failed", "error": str(exc)}))
                self.q.put(("download_progress", 25.0 + 75.0 * (index + 1) / max(1, len(downloadables))))

            if self.download_stop_requested.is_set():
                self.q.put(("download_status", "Stopped."))
            else:
                self.q.put(("download_progress", 100))
                self.q.put(("download_status", "Scan/download run complete."))
        finally:
            self.q.put(("download_done", None))

    def on_auto_capture_changed(self):
        if not self.auto_capture.get():
            self.screenshot_status.set("Automatic screenshot generation disabled.")
            return
        try:
            self.editor_options()
        except ValueError as exc:
            self.auto_capture.set(False)
            self.screenshot_status.set(str(exc))
            return
        ready = [item for item in self.items if item.get("session") and item["id"] not in self.capture_pending_ids]
        if ready:
            self.screenshot_status.set(f"Automatic screenshots enabled; queuing {len(ready)} completed video(s).")
            shared_dir = self.new_shared_project_dir("Auto") if self.output_mode.get() == "project" else None
            for item in ready:
                self.enqueue_capture_item(item, automatic=True, project_dir=shared_dir)
            if shared_dir:
                self.capture_requests.put({"kind": "finalize", "project_dir": str(shared_dir), "automatic": True})
        else:
            self.screenshot_status.set("Automatic screenshots enabled. New completed downloads will be captured as they become ready.")

    def new_shared_project_dir(self, suffix: str = "") -> Path:
        out_root = Path(self.output.get().strip() or str(DEFAULT_OUTPUT)).expanduser()
        out_root.mkdir(parents=True, exist_ok=True)
        name = safe_name(self.project_name.get(), "Screenshot project", 70)
        if suffix:
            name = safe_name(f"{name} - {suffix}", "Screenshot project", 80)
        project_dir = unused_output_name(out_root, name)
        project_dir.mkdir(parents=True, exist_ok=False)
        return project_dir

    def enqueue_capture_item(self, item: dict, automatic: bool, project_dir: Path | None = None, options: dict | None = None):
        if self.benchmark_running:
            self.screenshot_status.set("Wait for the download benchmark to finish, or stop it first.")
            return False
        if item["id"] in self.capture_pending_ids:
            return False
        session = item.get("session")
        if not session or not Path(session["source"]).is_file():
            return False
        if options is None:
            options = self.editor_options()
        snapshot = copy.deepcopy(item)
        snapshot.update(options)
        snapshot["keep_source"] = True
        snapshot["include_source"] = False
        from vsc_mcp.tasks import LocalOperation
        op=LocalOperation('screenshots',item.get('title') or session.get('title') or 'Video',
                          task_id=getattr(self,'_capture_task_id',None) if not automatic else None)
        self.capture_pending_ids.add(item["id"])
        item["capture_status"] = "Queued"
        self.capture_requests.put({
            "kind": "capture",
            "operation_id": op.id,
            "item": snapshot,
            "options": copy.deepcopy(options),
            "automatic": bool(automatic),
            "project_dir": str(project_dir) if project_dir else None,
        })
        self.refresh_screenshot_tree()
        return True

    def toggle_screenshot_options(self):
        if self.generate_images.get():
            self.screenshot_options_host.pack(fill="x", before=self.generation_actions)
        else:
            self.screenshot_options_host.pack_forget()

    def toggle_transcript_options(self):
        page = getattr(self, "transcript_page", None)
        if page:
            page.set_options_visible(self.generate_transcripts.get())

    def generate_outputs(self):
        images, transcripts = self.generate_images.get(), self.generate_transcripts.get()
        if not images and not transcripts:
            self.screenshot_status.set("Select Screenshots, Transcript, or both.")
            return
        selected = self.selected_ready_items()
        if not selected and transcripts and not images:
            page=getattr(self,"transcript_page",None)
            if page and page.tree.selection():
                page.start(False);self.screenshot_status.set(page.status.get());return
        if not selected:
            self.screenshot_status.set("Select videos above. For audio or URLs, use Transcript sources below.")
            return
        # Validate both requested jobs before launching either. Transcript-only work
        # intentionally does not validate screenshot schedules or ZIP settings.
        if images:
            if self.benchmark_running:
                self.screenshot_status.set("Stop the download benchmark first.")
                return
            try: self.editor_options()
            except ValueError as exc:
                self.screenshot_status.set(str(exc)); return
        page = getattr(self, "transcript_page", None)
        if transcripts:
            if page is None:
                self.screenshot_status.set("Transcript controls could not start. Restart VSC."); return
            if not page.start_for_items(selected):
                self.screenshot_status.set(page.status.get()); return
        if images:
            self.generate_screenshots()
        else:
            self.screenshot_status.set("Transcripts started. Screenshots are off.")
        self.stop_capture_btn.configure(state="normal")

    def stop_generation(self):
        self.request_capture_stop()
        page = getattr(self, "transcript_page", None)
        if page and page.busy: page.stop()

    def generate_screenshots(self):
        if self.benchmark_running:
            self.screenshot_status.set("Wait for the download benchmark to finish, or stop it first.")
            return
        try:
            options = self.editor_options()
        except ValueError as exc:
            self.screenshot_status.set(str(exc))
            return
        selected = self.selected_ready_items()
        if not selected:
            self.screenshot_status.set("Select one or more completed videos in this tab first.")
            return
        self.capture_stop_requested.clear()
        self.stop_capture_btn.configure(state="normal")
        project_dir = self.new_shared_project_dir() if self.output_mode.get() == "project" else None
        from vsc_mcp.tasks import Tasks
        self._capture_task_id=Tasks().create("Screenshots")["task_id"]
        queued = 0
        for item in selected:
            queued += int(self.enqueue_capture_item(item, automatic=False, project_dir=project_dir, options=options))
        if project_dir and queued:
            self.capture_requests.put({"kind": "finalize", "project_dir": str(project_dir), "automatic": False})
        if queued:
            self.screenshot_status.set(f"Queued screenshots for {queued} video(s).")
        else:
            self.screenshot_status.set("The selected videos are already queued for screenshots.")

    def request_capture_stop(self):
        self.capture_stop_requested.set()
        self.auto_capture.set(False)
        self.stop_capture_btn.configure(state="disabled")
        self.screenshot_status.set("Stopping screenshot work immediately…")
        _stop_active_capture_processes()

    def capture_dispatch_loop(self):
        while True:
            request = self.capture_requests.get()
            from vsc_mcp.tasks import Tasks
            task_store=Tasks();operation_id=request.get("operation_id")
            try:
                if request.get("kind") == "finalize":
                    if self.capture_stop_requested.is_set():
                        continue
                    self.finalize_shared_group(Path(request["project_dir"]), bool(request.get("automatic")))
                    continue
                if request.get("kind") != "capture":
                    continue
                item = request["item"]
                item_id = item["id"]
                if self.capture_stop_requested.is_set():
                    self.q.put(("capture_skipped", {"id": item_id}))
                    if operation_id:task_store.update(operation_id,"cancelled","Stopped before starting")
                    continue
                self.q.put(("capture_busy", True))
                if operation_id:task_store.update(operation_id,"running","Extracting screenshots",phase="extracting")
                options = request["options"]
                session = item["session"]
                project_dir = Path(request["project_dir"]) if request.get("project_dir") else None
                capture_dir = project_dir / ".staging" / item_id if project_dir else None
                start = time.monotonic()
                self.q.put(("capture_item", {"id": item_id, "capture_status": "Capturing", "status": "Capturing"}))

                def emitter(kind, value, *, _id=item_id, _start=start, _title=item.get("title") or session.get("title") or item["source"]):
                    elapsed = max(0.001, time.monotonic() - _start)
                    if kind == "status":
                        if operation_id:task_store.update(operation_id,message=str(value))
                        self.q.put(("capture_status", f"{_title} — {value}"))
                    elif kind == "progress":
                        try:
                            pct = max(0.0, min(100.0, float(value)))
                        except Exception:
                            pct = 0.0
                        eta = None
                        if pct >= 4.0 and pct < 100.0:
                            eta = elapsed * (100.0 - pct) / pct
                        self.q.put(("capture_progress", {"id": _id, "percent": pct, "elapsed": elapsed, "eta": eta}))
                    elif kind == "count":
                        try:
                            count, total = value
                        except Exception:
                            return
                        eta = None
                        if count and total and count < total:
                            rate = count / elapsed
                            if rate > 0:
                                eta = (total - count) / rate
                        if operation_id:
                            task_store.update(operation_id,frames_ready=count,frames_total=total,frames_generated=count)
                            task_store.video(operation_id,_id,0,title=_title,status="running",phase="extracting",frames_ready=count,frames_total=total)
                        self.q.put(("capture_count", {"id": _id, "count": count, "total": total, "eta": eta}))

                result = self.capture_job(
                    session,
                    options["unit"],
                    options["value"],
                    True,
                    False,
                    options["worker_setting"],
                    capture_dir=capture_dir,
                    make_zip=project_dir is None,
                    emit_func=emitter,
                    stop_event=self.capture_stop_requested,
                    schedules=options["schedules"],
                    zip_split=options.get("zip_split"),
                )
                elapsed = max(0.001, time.monotonic() - start)
                record_performance(session["details"], options["unit"], options["value"], options["worker_setting"], result.get("images", 0), elapsed, options["schedules"])
                if operation_id:
                    task_store.update(operation_id,"completed","Screenshots ready",frames_ready=result.get("images",0),frames_total=result.get("images",0))
                    task_store.video(operation_id,item_id,0,status="completed",phase="finished",frames_ready=result.get("images",0),frames_total=result.get("images",0))
                    task_store.checkpoint(operation_id,{"capture_dir":str(result.get("capture_dir") or ""),"zip_path":result.get("zip_path"),"zip_parts":result.get("zip_parts",[]),"images":result.get("images",0)})
                item["result"] = result
                item["status"] = "Screenshots done"
                item["capture_status"] = "Done"
                item.update(options)
                if project_dir:
                    group = self._shared_groups.setdefault(str(project_dir), [])
                    group.append(item)
                    # Preserve frames/timestamps until the shared project is assembled.
                    main_result = dict(result)
                else:
                    main_result = dict(result)
                    main_result.pop("frames", None)
                    main_result.pop("timestamps", None)
                self.q.put(("capture_done_item", {
                    "id": item_id,
                    "result": main_result,
                    "session": result.get("session", session),
                    "capture_status": "Done",
                    "status": "Screenshots done",
                    "elapsed": elapsed,
                    "images": result.get("images", 0),
                }))
            except InterruptedError:
                item_id = request.get("item", {}).get("id") if isinstance(request, dict) else None
                if operation_id:task_store.update(operation_id,"cancelled","Stopped; completed files kept")
                log("Screenshot generation stopped by user.")
                if item_id:
                    self.q.put(("capture_stopped", {"id": item_id}))
            except Exception as exc:
                item_id = request.get("item", {}).get("id") if isinstance(request, dict) else None
                if operation_id:task_store.update(operation_id,"failed",str(exc))
                log(f"Screenshot generation failed: {exc}")
                traceback.print_exc()
                if item_id:
                    self.q.put(("capture_failed", {"id": item_id, "error": str(exc)}))
            finally:
                if operation_id:task_store.checkpoint(operation_id)
                self.q.put(("capture_request_done", request.get("item", {}).get("id") if isinstance(request, dict) else None))
                self.capture_requests.task_done()

    def finalize_shared_group(self, project_dir: Path, automatic: bool):
        items = self._shared_groups.pop(str(project_dir), [])
        if not items:
            shutil.rmtree(project_dir, ignore_errors=True)
            return
        start = time.monotonic()

        def emitter(kind, value):
            if kind == "status":
                self.q.put(("capture_status", f"{project_dir.name} — {value}"))
            elif kind == "progress":
                self.q.put(("capture_progress", {"id": None, "percent": float(value), "elapsed": time.monotonic() - start, "eta": None}))

        try:
            zip_split = next((item["zip_split"] for item in items if isinstance(item.get("zip_split"), dict)), None)
            result = assemble_shared_project(items, project_dir, progress=emitter, stop_event=self.capture_stop_requested,
                                             zip_split=zip_split)
            for item in items:
                if item.get("result"):
                    updated = dict(item["result"], capture_dir=str(project_dir), zip_path=result["zip_path"],
                                   zip_parts=result.get("zip_parts") or [])
                    updated.pop("frames", None)
                    updated.pop("timestamps", None)
                    self.q.put(("capture_shared_final", {"id": item["id"], "result": updated, "capture_status": "Done", "status": "Screenshots done"}))
            shutil.rmtree(project_dir / ".staging", ignore_errors=True)
            if result.get("zip_parts"):
                try:
                    project_dir.rmdir()  # only removed when nothing else is left in it
                except OSError:
                    log(f"Kept {project_dir}: it still contains other files.")
                log(f"Shared project saved as {len(result['zip_parts'])} ZIP part(s) in {project_dir.parent}")
                self.q.put(("capture_status", f"Done — shared project saved as {len(result['zip_parts'])} ZIP part(s) in {project_dir.parent}"))
            else:
                self.q.put(("capture_status", f"Done — shared project: {project_dir}"))
            self.q.put(("capture_progress", {"id": None, "percent": 100.0, "elapsed": time.monotonic() - start, "eta": 0.0}))
        except InterruptedError:
            log("Shared project packaging stopped by user.")
            self.q.put(("capture_status", f"Stopped. Staged captures remain in {project_dir}."))
        except Exception as exc:
            log(f"Shared project packaging failed: {exc}")
            traceback.print_exc()
            self.q.put(("capture_status", f"Shared project packaging failed: {exc}. Staged captures remain in {project_dir}."))

    def maybe_auto_capture_ready(self, item):
        if not self.auto_capture.get() or item["id"] in self.capture_pending_ids:
            return
        try:
            options = self.editor_options()
        except ValueError as exc:
            self.screenshot_status.set(str(exc))
            return
        project_dir = None
        if self.output_mode.get() == "project":
            if not self._auto_project_active or self._auto_project_dir is None:
                self._auto_project_dir = self.new_shared_project_dir("Auto")
                self._auto_project_active = True
                self._auto_group_expected_finalize = True
            project_dir = self._auto_project_dir
        self.enqueue_capture_item(item, automatic=True, project_dir=project_dir, options=options)

    def finish_auto_group_after_download(self):
        if self._auto_project_active and self._auto_project_dir and self._auto_group_expected_finalize:
            self.capture_requests.put({"kind": "finalize", "project_dir": str(self._auto_project_dir), "automatic": True})
        self._auto_project_active = False
        self._auto_project_dir = None
        self._auto_group_expected_finalize = False

    def pump(self):
        changed = False
        try:
            while True:
                kind, value = self.q.get_nowait()
                if kind == "download_status":
                    self.download_status.set(str(value))
                elif kind == "download_progress":
                    self.download_progress["value"] = float(value)
                elif kind == "download_item":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update(value)
                        changed = True
                elif kind == "item_scanned":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update(value)
                        changed = True
                elif kind == "scan_complete":
                    self.update_estimates()
                    self.download_status.set("Scan complete. Screenshot totals are available; starting downloads…")
                elif kind == "item_ready":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update(value)
                        item["capture_status"] = item.get("capture_status") or "Ready"
                        changed = True
                        self.maybe_auto_capture_ready(item)
                        self.maybe_auto_ai_pack(item)
                        self.maybe_auto_find(item)
                elif kind == "screenshot_size":
                    self._shot_bytes_pending.discard(value["key"])
                    self._shot_bytes[value["key"]] = value["bytes"]
                    self.update_output_size_estimate()
                elif kind == "prepared":
                    self._preparing.difference_update(value)
                    if not self.download_running:
                        # Local videos have no download run to close an automatic
                        # one-project group, so close it once they are all checked.
                        self.finish_auto_group_after_download()
                elif kind == "download_done":
                    self.set_download_busy(False)
                    self.finish_auto_group_after_download()
                    finished_run = set(getattr(self, "_download_run_ids", set()))
                    if self._ai_after_download:
                        run_ids = finished_run
                        # In this run but not downloaded (failed, stopped or skipped).
                        missed = [item for item in self.items
                                  if item["id"] in self._ai_after_download and item["id"] in run_ids]
                        for item in missed:
                            item["ai_status"] = "Not downloaded — see Step 1"
                            self._ai_after_download.discard(item["id"])
                        # Waiting for a download that was not part of this run: start it now.
                        later = [item for item in self.items if item["id"] in self._ai_after_download]
                        self._ai_after_download.clear()
                        if later and not self.ai_stop_requested.is_set():
                            self._ai_after_download.update(item["id"] for item in later)
                            self.start_download(targets=later)
                            if not self.download_running:
                                self._ai_after_download.clear()
                                for item in later:
                                    item["ai_status"] = "Not downloaded — see Step 1"
                        if missed:
                            self.ai_status.set(f"{len(missed)} video(s) could not be downloaded, so they have no pack. See Step 1 for the reason.")
                        elif self._ai_after_download:
                            self.ai_status.set(f"Downloading {len(self._ai_after_download)} more video(s) for their packs…")
                    if not self.ai_pending_ids and not self._ai_after_download:
                        self.ai_stop_btn.configure(state="disabled")
                    if self._find_after_download:
                        # In the run that just ended but not downloaded (failed, stopped or skipped).
                        missed = [item for item in self.items
                                  if item["id"] in self._find_after_download and item["id"] in finished_run]
                        for item in missed:
                            self.set_find_state(item["id"], "Not downloaded — see Step 1")
                            self._find_after_download.discard(item["id"])
                        # Waiting for a download that was not part of that run: start it now,
                        # unless Step 1 was just stopped.
                        later = [item for item in self.items if item["id"] in self._find_after_download]
                        if later and self.download_stop_requested.is_set():
                            for item in later:
                                self.set_find_state(item["id"], "Not downloaded — Step 1 was stopped")
                            self._find_after_download.clear()
                            self.find_status.set(f"{len(later)} video(s) were not downloaded because Step 1 was stopped. "
                                                 "Click Read again to download and read them.")
                        elif later and not self.download_running and not self.find_stop_requested.is_set():
                            self.start_download(targets=later)
                            if not self.download_running:
                                for item in later:
                                    self.set_find_state(item["id"], "Not downloaded — see Step 1")
                                self._find_after_download.clear()
                        if missed:
                            self.find_status.set(f"{len(missed)} video(s) could not be downloaded, so they were not read. See Step 1 for the reason.")
                    if not self.find_running and not self._find_after_download and not self._find_queue:
                        self.find_stop_btn.configure(state="disabled")
                    self.maybe_finish_find_and_save()
                    changed = True
                elif kind == "benchmark_plan":
                    self.benchmark_results_box.pack(fill="x", pady=(8, 0))
                    self.benchmark_tree.delete(*self.benchmark_tree.get_children())
                    self.benchmark_rows = {}
                    self.benchmark_detail.set("")
                    self.benchmark_summary.set("Six fresh downloads, run sequentially. No manual connection tuning is needed.")
                    for row in value:
                        self.benchmark_rows[row["test_id"]] = dict(row)
                        self.benchmark_tree.insert("", "end", iid=row["test_id"], values=benchmark_row_values(row))
                    self.after(150, self.reveal_benchmark_results)
                elif kind == "benchmark_row":
                    self.benchmark_rows[value["test_id"]] = dict(value)
                    if self.benchmark_tree.exists(value["test_id"]):
                        self.benchmark_tree.item(value["test_id"], values=benchmark_row_values(value))
                elif kind == "benchmark_folder":
                    self.benchmark_report_folder = Path(value)
                    self.benchmark_folder_btn.configure(state="normal")
                elif kind == "benchmark_summary":
                    self.benchmark_summary.set(str(value))
                elif kind == "benchmark_done":
                    self.benchmark_running = False
                    self.set_download_busy(False)
                    changed = True
                elif kind == "playlist_progress":
                    if value["id"] in self._playlist_jobs:
                        self._playlist_jobs[value["id"]]["count"] = value["count"]
                elif kind == "playlist_done":
                    self.finish_playlist(value)
                elif kind == "playlist_failed":
                    self._playlist_jobs.pop(value["id"], None)
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update(title="Playlist — could not be read", status="Failed", error=value["error"])
                        changed = True
                        self.download_status.set(f"{value['error']} Paste the link again to retry.")
                elif kind == "capture_busy":
                    self.capture_running = bool(value)
                    self.stop_capture_btn.configure(state="normal" if value else "disabled")
                elif kind == "capture_status":
                    self.screenshot_status.set(str(value))
                elif kind == "capture_progress":
                    pct = float(value.get("percent") or 0)
                    self.screenshot_progress["value"] = pct
                    eta = value.get("eta")
                    if eta is not None and pct < 100:
                        base = self.screenshot_status.get().split(" · Live ETA")[0]
                        self.screenshot_status.set(f"{base} · Live ETA ~{human_eta(eta)}")
                elif kind == "capture_count":
                    if value.get("total"):
                        base = f"{value['count']:,} of {value['total']:,} screenshots generated"
                        if value.get("eta") is not None:
                            base += f" · Live ETA ~{human_eta(value['eta'])}"
                        self.screenshot_status.set(base)
                elif kind == "capture_item":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update(value)
                        changed = True
                elif kind == "capture_done_item":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update({k: v for k, v in value.items() if k != "id"})
                        changed = True
                        measured = (value.get("result") or {}).get("screenshot_bytes")
                        key = self.screenshot_size_key(item)
                        if measured and value.get("images") and key:
                            # The real average from this run beats the sample.
                            self._shot_bytes[key] = measured / value["images"]
                    done_text = f"Done — {value.get('images', 0):,} screenshots in {human_eta(value.get('elapsed', 0))}"
                    parts = (value.get("result") or {}).get("zip_parts") or []
                    if parts:
                        done_text += f" · saved as {len(parts)} ZIP part(s) in {Path(parts[0]).parent}"
                    self.screenshot_status.set(done_text)
                elif kind == "capture_shared_final":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update({k: v for k, v in value.items() if k != "id"})
                        changed = True
                elif kind == "capture_stopped":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item["capture_status"] = "Ready"
                        item["status"] = "Ready"
                        item["error"] = ""
                        changed = True
                    self.screenshot_progress["value"] = 0
                    self.screenshot_status.set("Stopped.")
                elif kind == "capture_failed":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item["capture_status"] = "Failed"
                        item["status"] = "Ready"
                        item["error"] = value.get("error", "")
                        changed = True
                    self.screenshot_status.set("Screenshot generation failed: " + value.get("error", ""))
                elif kind == "capture_skipped":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item["capture_status"] = "Ready"
                        changed = True
                elif kind == "capture_request_done":
                    if value:
                        self.capture_pending_ids.discard(value)
                    self.capture_running = not self.capture_requests.empty()
                    if not self.capture_running:
                        self.stop_capture_btn.configure(state="disabled")
                    changed = True
                elif kind == "ai_busy":
                    self.ai_running = True
                    self.ai_stop_btn.configure(state="normal")
                elif kind == "ai_status":
                    self.ai_status.set(str(value))
                elif kind == "ai_progress":
                    self.ai_progress["value"] = max(0.0, min(100.0, float(value)))
                elif kind == "ai_item":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item.update({k: v for k, v in value.items() if k != "id"})
                        if self.ai_tree.exists(item["id"]):
                            self.ai_tree.set(item["id"], "status", self.ai_status_text(item))
                elif kind == "ai_done_item":
                    result = value.get("result") or {}
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item["ai_status"] = ai_pack.summary_text(result)
                        item["ai_result"] = result
                        if not item.get("title") and result.get("title"):
                            item["title"] = result["title"]  # a link packed before it was scanned
                        changed = True
                    text = f"{value.get('title')} — {ai_pack.summary_text(result)} · {result.get('folder')}"
                    if result.get("warnings"):
                        text += " · Note: " + " ".join(result["warnings"])[:300]
                    self.ai_status.set(text)
                elif kind == "ai_failed":
                    item = next((x for x in self.items if x["id"] == value["id"]), None)
                    if item:
                        item["ai_status"] = "Failed: " + str(value.get("error") or "")[:160]
                        changed = True
                    self.ai_status.set(f"{value.get('title')} — pack failed: {value.get('error')}")
                elif kind == "find_status":
                    self.find_status.set(str(value))
                elif kind == "find_load_status":
                    self.find_status.set(str(value).replace(" for screenshot generation", " to read"))
                elif kind == "find_video":
                    if value.get("item_id"):
                        self.set_find_state(value["item_id"], str(value.get("state") or ""))
                elif kind == "find_device":
                    self.find_device.set(str(value))
                elif kind == "find_progress":
                    fraction = float(value.get("fraction") or 0)
                    self.find_progress["value"] = 100.0 * fraction
                    total, done = float(value.get("total") or 0), float(value.get("done") or 0)
                    if total > 0 and fraction < 1.0:
                        text = (f"Reading: {screen_text.clock(done, True)} of {screen_text.clock(total, True)} of video "
                                f"({100.0 * fraction:.0f}%)")
                        if value.get("rate"):
                            text += f" · {float(value['rate']):.1f}× real time"
                        if value.get("eta") is not None:
                            text += f" · about {screen_text.human_eta(value['eta'])} left"
                        self.find_status.set(text)
                elif kind == "find_finished":
                    self.find_status.set(str(value))
                elif kind == "find_run_done":
                    self.find_running = False
                    self._find_run_ids.clear()
                    screen_text.clear_lookup_cache()
                    for item_id in value or []:
                        if str(self._find_states.get(item_id, "")).startswith(("Waiting", "Reading")):
                            self._find_states.pop(item_id, None)  # the list shows what was read
                    if self.find_stop_requested.is_set():
                        self.find_progress["value"] = 0
                    elif self._find_queue:
                        self.after(500, self.start_find_queue)
                    if not self._find_queue and not self._find_after_download:
                        self.find_stop_btn.configure(state="disabled")
                    self.refresh_find_tree()
                    self.maybe_finish_find_and_save()
                elif kind == "find_search_done":
                    self.show_find_results(value)
                elif kind == "find_preview":
                    self.set_find_preview(value)
                elif kind == "find_save_status":
                    self.find_save_status.set(str(value))
                elif kind == "find_save_progress":
                    self.find_save_progress["value"] = max(0.0, min(100.0, float(value)))
                elif kind == "find_save_done":
                    self.find_saving = False
                    self.find_save_stop_btn.configure(state="disabled")
                    if value.get("error"):
                        self.find_save_status.set("Could not save: " + str(value["error"])[:300])
                    else:
                        self.find_last_folder = value["folder"]
                        self.find_open_results_btn.configure(state="normal")
                        self.find_save_progress["value"] = 100
                        if value.get("text_files") is not None:
                            self.find_save_status.set(f"Saved the on-screen text of {plural_text(value['videos'], 'video')} "
                                                      f"({plural_text(value['text_files'], 'file')}) to {value['folder']}")
                        else:
                            text = f"Saved {plural_text(value['saved'], 'result')}"
                            if value.get("best"):
                                text = (f"Find and save: saved {plural_text(value['saved'], 'result')} (the best "
                                        f"{FIND_SAVE_BEST} for each search; Save all results saves every one)")
                            if value.get("stopped"):
                                text += f" of {value['total']:,} (stopped)"
                            text += f" to {value['folder']}"
                            if value.get("failed"):
                                text += (f". {plural_text(value['failed'], 'screenshot')} could not be saved: "
                                         "see problems.txt there")
                            self.find_save_status.set(text)
                elif kind == "ai_request_done":
                    if value:
                        self.ai_pending_ids.discard(value)
                    if not self.ai_pending_ids:
                        self.ai_running = False
                        if not self._ai_after_download:
                            self.ai_stop_btn.configure(state="disabled")
                        if self.ai_stop_requested.is_set():
                            self.ai_progress["value"] = 0
                            self.ai_status.set("Stopped. Finished packs are kept.")
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self.refresh_all()
        if self._playlist_jobs:
            self.show_playlist_heartbeat()
        self.after(100, self.pump)

    def on_close(self):
        transcript_page = getattr(self, "transcript_page", None)
        if transcript_page is not None and transcript_page.busy:
            transcript_page.stop()
            transcript_page.status.set("Stopping local speech. Close again once the operation has stopped.")
            transcript_page.show()
            return
        reading = self.find_running and not self._find_run_stop.is_set()
        saving = self.find_saving and not self._find_save_stop.is_set()
        if reading or saving:
            self.find_status.set("Reading on-screen text is still running. Use Stop before closing." if reading else
                                 "Results are still being saved. Use Stop saving before closing.")
            self.show_step(4)
            return
        if self.download_running or self.capture_pending_ids or self.capture_running or self.ai_pending_ids:
            self.download_status.set("Work is still running. Use Stop before closing.")
            self.screenshot_status.set("Work is still running. Use Stop before closing.")
            self.ai_status.set("Work is still running. Use Stop before closing.")
            return
        for job in self._playlist_jobs.values():
            job["stop"].set()
        run = self._find_run_obj
        if run is not None:
            run.stop()  # a stopped reading run that is still winding down
        page = getattr(self, "mcp_page", None)
        if page is not None:
            page.close()
        if transcript_page is not None:
            transcript_page.close()
        self.destroy()

    def emit(self, kind, value):
        if kind == "status":
            self.q.put(("capture_status", value))
        elif kind == "progress":
            self.q.put(("capture_progress", {"id": None, "percent": float(value), "elapsed": 0.0, "eta": None}))

    def prepare_local_video_job(self, source: Path, out_root: Path, emit_func=None, item_id=None) -> dict:
        emit = emit_func or self.emit
        source = Path(source).expanduser().resolve()
        out_root = Path(out_root).expanduser()
        log("\nVideo Screenshot Compiler — local file job started")
        log("=" * 72)
        log(f"Local video: {source}")
        log(f"Output: {out_root}")
        out_root.mkdir(parents=True, exist_ok=True)

        emit("status", "Reading local video…")
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe(ffmpeg)
        ok, detail = inspect_video(ffmpeg, source)
        if not ok:
            raise RuntimeError(f"The selected file does not contain a usable video stream: {detail}")

        details = probe_source_details(ffprobe, source)
        downloaded = vsc_download_info(source)
        if downloaded:
            # Downloaded by VSC: keep using its own folder ('<title> [id]') and
            # its download.json, so screenshots land next to the video.
            title_full = downloaded["title"].strip()
            identity = downloaded["id"]
            video_root = source.parent
            page_url = str(downloaded.get("url") or "").strip()
            log(f"This video is in its download folder; screenshots go there: {video_root}")
            # A video an older build saved as 'source' is renamed after its title,
            # unless another video in the list is using that file.
            in_use = [str((item.get("session") or {}).get("source") or "")
                      for item in list(getattr(self, "items", []) or []) if item.get("id") != item_id]
            source = name_after_title(source, source_file_stem(title_full), in_use)
        else:
            title_full = local_video_title(source)
            identity = hashlib.sha1(str(source.resolve()).encode("utf-8", errors="replace")).hexdigest()[:10]
            video_root = out_root / f"{safe_name(title_full, max_len=58)} [{identity}]"
            video_root.mkdir(parents=True, exist_ok=True)
            page_url = ""
            meta = {
                "source_type": "local_file",
                "source_path": str(source),
                "id": identity,
                "title": title_full,
                "height": int(details.get("height") or 0),
                "fps": float(details.get("fps") or 0),
                "duration": float(details.get("duration") or 0),
                "size": int(details.get("size") or 0),
                "prepared_at": time.time(),
            }
            (video_root / "download.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        session = {
            "url": page_url or str(source),
            "title": title_full,
            "id": identity,
            "root": str(video_root),
            "source": str(source),
            "details": details,
            "resolve_mode": "local file",
            "source_status": f"Using local video directly: {source}",
            "downloaded_now": False,
            "local_source": not page_url,
        }
        emit("progress", 100)
        log("\nSTEP 1 COMPLETE")
        log(f"Video folder: {video_root}")
        log(f"Local source: {source}")
        return session

    def prepare_video_job(self, url: str, out_root: Path, reuse_policy: str = "reuse", resolved=None, emit_func=None, progress_cb=None, stop_event=None, max_height: int = 0) -> dict:
        emit = emit_func or self.emit
        out_root = Path(out_root).expanduser()
        log("\nVideo Screenshot Compiler — job started")
        log("=" * 72)
        log(f"URL: {url}")
        log(f"Output: {out_root}")
        out_root.mkdir(parents=True, exist_ok=True)

        emit("status", "Loading standalone runtime…")
        log("\n[1/2] Loading standalone runtime…")
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe(ffmpeg)
        log(f"FFmpeg: {ffmpeg}")
        log(f"ffprobe: {ffprobe}")
        emit("progress", 5)

        emit("status", "Resolving media with yt-dlp…")
        log("\n[2/2] Resolving media directly with yt-dlp…")
        if resolved:
            info = resolved.get("info") or {}
            extra = list(resolved.get("extra") or [])
            resolve_mode = str(resolved.get("resolve_mode") or "scanned")
            if not info:
                # Minimal info reconstructed from scan data if a caller omitted the original metadata payload.
                info = {"title": resolved.get("title"), "id": resolved.get("id"), "duration": (resolved.get("details") or {}).get("duration")}
            log("Using metadata from the completed scan; yt-dlp resolution does not run twice.")
        else:
            info, extra, resolve_mode = resolve_metadata(url)
        title_full = str(info.get("title") or "video")
        media_id = output_id(info, url)
        target_height = best_available_height(info, max_height)
        log(f"Title: {title_full}")
        log(f"ID: {media_id}")
        log(f"Video height to download: {target_height or 'unknown'}"
            + (f" (preferred: up to {max_height}p)" if max_height else " (highest available)"))
        log(f"Resolve mode: {resolve_mode}")
        emit("progress", 18)

        video_root = out_root / f"{safe_name(title_full, max_len=58)} [{media_id}]"
        video_root.mkdir(parents=True, exist_ok=True)
        stem = source_file_stem(title_full)
        existing = existing_source(video_root, ffmpeg, target_height, stem)
        reuse_existing = reuse_policy != "redownload"

        emit("status", "Downloading or reusing the source video…")
        source_status = "Reused existing source video."
        downloaded_now = False
        if existing is not None and reuse_existing:
            # Videos from older builds are named 'source'; name them after the
            # title, unless a loaded video in the list is using that file.
            in_use = [str((item.get("session") or {}).get("source") or "")
                      for item in list(getattr(self, "items", []) or [])]
            source = name_after_title(existing, stem, in_use)
            log("Reusing existing source video.")
            details_to_add = video_metadata(info, url)
            if str(source) not in in_use and not has_video_metadata(ffprobe, source, details_to_add):
                emit("status", "Adding the video's title, channel, date, description and link to the file…")
                if embed_video_metadata(ffmpeg, ffprobe, source, details_to_add):
                    log("Added the video's details to the existing file.")
        else:
            if existing is not None:
                log("Redownloading source video at user request.")
            source = download_best_video(
                url, video_root, extra, info=info, scanned_at=(resolved or {}).get("scanned_at") if resolved else None,
                progress_cb=progress_cb, stop_event=stop_event, max_height=max_height, file_stem=stem,
            )
            downloaded_now = True
            ok, detail = inspect_video(ffmpeg, source)
            if not ok:
                try:
                    source.unlink()
                except Exception:
                    pass
                raise RuntimeError(f"Downloaded file failed video validation: {detail}")
            emit("status", "Adding the video's title, channel, date, description and link to the file…")
            if embed_video_metadata(ffmpeg, ffprobe, source, video_metadata(info, url)):
                log("Added the video's details (title, channel, date, description, link) to the file.")
            source_status = "Downloaded a fresh source video."
            meta = {
                "url": url,
                "id": media_id,
                "title": title_full,
                "height": target_height,
                "resolve_mode": resolve_mode,
                "downloaded_at": time.time(),
            }
            (video_root / "download.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        details = probe_source_details(ffprobe, source)
        session = {
            "url": url,
            "title": title_full,
            "id": media_id,
            "root": str(video_root),
            "source": str(source),
            "details": details,
            "resolve_mode": resolve_mode,
            "source_status": source_status,
            "downloaded_now": downloaded_now,
            "local_source": False,
        }
        emit("progress", 100)
        log("\nSTEP 1 COMPLETE")
        log(f"Video folder: {video_root}")
        log(f"Source video: {source}")
        return session

    def capture_job(
        self,
        session: dict,
        unit: str,
        value: float,
        keep_source: bool,
        include_source: bool,
        worker_setting: str,
        capture_dir: Path | None = None,
        make_zip: bool = True,
        filename_prefix: str = "",
        emit_func=None,
        stop_event: threading.Event | None = None,
        schedules: list[dict] | None = None,
        offset: float = 0.0,
        end_offset: float = 0.0,
        zip_split: dict | None = None,
    ) -> dict:
        from capture_schedules import (normalize_schedules, count_captures, count_requested_times,
                                       capture_options_label, uses_schedule_engine)

        emit = emit_func or self.emit

        def check_capture_stop() -> None:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Screenshot generation stopped by user.")

        check_capture_stop()
        if unit not in {"frames", "seconds", "minutes"}:
            raise ValueError("Choose frames, seconds, or minutes for screenshot spacing.")
        value = float(value)
        if not math.isfinite(value) or value <= 0 or (unit == "frames" and not value.is_integer()):
            raise ValueError("Screenshot spacing must be positive; frames require a whole number.")
        if unit == "frames":
            value = int(value)
        schedules = normalize_schedules(schedules or [{
            "unit": unit, "value": value, "offset": offset,
            "end_offset": end_offset, "capture": True,
        }])
        use_schedule_engine = uses_schedule_engine(schedules)
        if not use_schedule_engine:
            # A supplied single row can supersede the old unit/value arguments.
            unit, value = schedules[0]["unit"], schedules[0]["value"]
        session = dict(session)
        source = Path(session["source"])
        video_root = Path(session["root"])
        title_full = session["title"]
        media_id = session["id"]
        ffmpeg = find_ffmpeg()
        ffprobe = find_ffprobe(ffmpeg)
        ok, validation_detail = inspect_video(ffmpeg, source)
        if not ok:
            raise RuntimeError(f"The source video is no longer usable: {validation_detail}. Prepare this item again.")
        details = probe_source_details(ffprobe, source)
        check_capture_stop()
        if not use_schedule_engine and uses_schedule_engine(schedules, details.get("fps")):
            # Finer than the video's frame rate: the schedule engine saves each
            # source frame once instead of repeating frames.
            use_schedule_engine = True
            log("This schedule is finer than the video's frame rate, so each source frame is saved once.")
        if use_schedule_engine and schedules[0]["unit"] == "frames" and not details.get("frame_count"):
            emit("status", "Reading the video's native frame count…")
            details["frame_count"] = count_source_frames(ffprobe, source, stop_event)
        if use_schedule_engine:
            unit, value = schedules[0]["unit"], schedules[0]["value"]
        session["details"] = details
        unit_seconds = capture_interval_seconds(unit, value)
        label = capture_options_label({"unit": unit, "value": value, "schedules": schedules})
        if capture_dir is None:
            captures_root = video_root / "Captures"
            captures_root.mkdir(parents=True, exist_ok=True)
            capture_dir = unused_output_name(captures_root, safe_name(label, max_len=80))
        else:
            capture_dir = Path(capture_dir).expanduser()
        shots_dir = capture_dir / "screenshots"
        if shots_dir.exists() and any(shots_dir.iterdir()):
            raise RuntimeError(f"The screenshot output folder is not empty: {shots_dir}")
        shots_dir.mkdir(parents=True, exist_ok=True)
        log("\nCreating screenshots…")
        log(f"Capture folder: {capture_dir}")
        source_fps = float(details.get("fps") or 0)
        if unit == "frames" and source_fps > 0:
            log(f"Source frame rate: {source_fps:.6g} fps")
        estimated = count_captures(details, schedules) if use_schedule_engine else estimate_count(details, unit, value)
        if use_schedule_engine and estimated <= 0:
            raise ValueError("These schedules do not add any screenshots within this video. Change the spacing or offsets.")
        if estimated:
            log(f"Expected screenshots: {estimated}")

        screenshot_progress = ScreenshotProgress(emit, estimated)
        screenshot_progress.reset()
        capture_engine = "sequential"
        worker_setting = normalize_worker_setting(worker_setting)
        cpu_count, cpu_count_detected = detected_cpu_count()
        effective_workers = 1
        decoder_threads, encoder_threads = sequential_thread_plan(cpu_count)
        candidate_workers = resolve_worker_count(worker_setting, estimated or 1, cpu_count)
        log(
            f"Worker setting: {worker_setting}; logical CPU threads: {cpu_count}"
            + ("" if cpu_count_detected else " (detection unavailable; using 5-thread fallback)")
        )
        frames: list[Path]
        timestamps: list[float]
        actual_timestamps: list[float] | None = None
        source_frames: list[int] | None = None

        def clean_partial_images() -> None:
            for partial in shots_dir.rglob("*.jpg"):
                try:
                    partial.unlink()
                except Exception:
                    pass
            shutil.rmtree(shots_dir / ".parallel_chunks", ignore_errors=True)

        def finish_sequential(raw_frames: list[Path]) -> tuple[list[Path], list[float]]:
            finished_frames: list[Path] = []
            finished_timestamps: list[float] = []
            for idx, old in enumerate(raw_frames):
                if unit == "frames":
                    source_frame = idx * int(value)
                    ts = (source_frame / source_fps) if source_fps > 0 else 0.0
                    new = shots_dir / (
                        f"frame_{idx + 1:05d}_src{source_frame:07d}_{format_time(ts)}.jpg"
                    )
                else:
                    ts = idx * unit_seconds
                    new = shots_dir / f"frame_{idx + 1:05d}_{format_time(ts)}.jpg"
                if old != new:
                    old.replace(new)
                finished_frames.append(new)
                finished_timestamps.append(ts)
            return finished_frames, finished_timestamps

        if use_schedule_engine:
            try:
                requested = count_requested_times(details, schedules)
                parallel_schedules = (
                    unit != "frames" and candidate_workers >= 2 and requested >= 40
                    and float(details.get("duration") or 0) >= 60
                    and float(details.get("duration") or 0) / max(requested, 1) >= 0.5
                )
                if parallel_schedules:
                    try:
                        (frames, timestamps, actual_timestamps, source_frames, effective_workers,
                         decoder_threads, encoder_threads) = run_parallel_scheduled_capture(
                            ffmpeg, ffprobe, source, shots_dir, details, schedules,
                            screenshot_progress, worker_setting, stop_event,
                        )
                        capture_engine = f"schedules_segmented_{effective_workers}_workers"
                    except InterruptedError:
                        raise
                    except Exception as parallel_error:
                        log(f"Parallel schedules could not finish: {parallel_error}")
                        clean_partial_images()
                        screenshot_progress.reset("Retrying all schedules in one continuous pass…")
                        effective_workers = 1
                        decoder_threads, encoder_threads = sequential_thread_plan(cpu_count)
                        frames, timestamps, actual_timestamps, source_frames = run_scheduled_screenshot_capture(
                            ffmpeg, source, shots_dir, details, schedules, screenshot_progress,
                            decoder_threads, encoder_threads, stop_event,
                        )
                        capture_engine = "schedules_sequential_fallback"
                else:
                    frames, timestamps, actual_timestamps, source_frames = run_scheduled_screenshot_capture(
                        ffmpeg, source, shots_dir, details, schedules, screenshot_progress,
                        decoder_threads, encoder_threads, stop_event,
                    )
                    capture_engine = "schedules_single_decode"
            except Exception:
                clean_partial_images()
                raise
        elif should_use_sparse_capture(details, unit, value, estimated):
            try:
                (
                    frames,
                    timestamps,
                    effective_workers,
                    decoder_threads,
                    encoder_threads,
                ) = run_sparse_screenshot_capture(
                    ffmpeg,
                    source,
                    shots_dir,
                    details,
                    unit,
                    value,
                    screenshot_progress,
                    worker_setting,
                    stop_event,
                )
                capture_engine = f"sparse_seek_{effective_workers}_workers"
            except InterruptedError:
                clean_partial_images()
                raise
            except Exception as sparse_error:
                log(f"Fast sparse capture could not finish: {sparse_error}")
                log("Cleaning partial images and retrying with the standard sequential engine.")
                clean_partial_images()
                screenshot_progress.reset("Fast capture was unavailable; retrying with the standard engine…")
                effective_workers = 1
                decoder_threads, encoder_threads = sequential_thread_plan(cpu_count)
                raw_frames = run_sequential_screenshot_capture(
                    ffmpeg,
                    source,
                    shots_dir,
                    unit,
                    value,
                    screenshot_progress,
                    decoder_threads,
                    encoder_threads,
                    stop_event,
                )
                frames, timestamps = finish_sequential(raw_frames)
                capture_engine = "sequential_fallback"
        elif should_use_segmented_capture(details, unit, value, estimated, candidate_workers):
            try:
                (
                    frames,
                    timestamps,
                    effective_workers,
                    decoder_threads,
                    encoder_threads,
                ) = run_segmented_screenshot_capture(
                    ffmpeg,
                    source,
                    shots_dir,
                    details,
                    unit,
                    value,
                    screenshot_progress,
                    worker_setting,
                    stop_event,
                )
                capture_engine = f"segmented_{effective_workers}_workers"
            except InterruptedError:
                clean_partial_images()
                raise
            except Exception as segmented_error:
                log(f"Parallel segmented capture could not finish: {segmented_error}")
                log("Cleaning partial images and retrying with the standard sequential engine.")
                clean_partial_images()
                screenshot_progress.reset(
                    "Parallel capture was unavailable; retrying with the standard engine…"
                )
                effective_workers = 1
                decoder_threads, encoder_threads = sequential_thread_plan(cpu_count)
                raw_frames = run_sequential_screenshot_capture(
                    ffmpeg,
                    source,
                    shots_dir,
                    unit,
                    value,
                    screenshot_progress,
                    decoder_threads,
                    encoder_threads,
                    stop_event,
                )
                frames, timestamps = finish_sequential(raw_frames)
                capture_engine = "sequential_fallback"
        else:
            effective_workers = 1
            decoder_threads, encoder_threads = sequential_thread_plan(cpu_count)
            raw_frames = run_sequential_screenshot_capture(
                ffmpeg,
                source,
                shots_dir,
                unit,
                value,
                screenshot_progress,
                decoder_threads,
                encoder_threads,
                stop_event,
            )
            frames, timestamps = finish_sequential(raw_frames)
            capture_engine = "sequential"
        check_capture_stop()
        if filename_prefix:
            prefix = safe_name(str(filename_prefix), fallback="item", max_len=80).rstrip("_") + "_"
            renamed_frames = []
            for frame in frames:
                check_capture_stop()
                prefixed = frame.with_name(prefix + frame.name)
                frame.replace(prefixed)
                renamed_frames.append(prefixed)
            frames = renamed_frames
        log(f"Created {len(frames)} screenshots.")
        screenshot_bytes = 0
        for frame in frames:
            try:
                screenshot_bytes += frame.stat().st_size
            except OSError:
                pass

        check_capture_stop()
        emit("status", "Preparing the screenshot index…")
        emit("progress", 84)
        create_index(capture_dir, title_full, frames, timestamps, unit, value,
                     float(details.get("fps") or 0), label, actual_timestamps, source_frames)
        with (capture_dir / "timestamps.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if use_schedule_engine and unit == "frames":
                w.writerow(["frame", "source_frame", "timestamp_seconds", "timestamp"])
                for idx, frame in enumerate(frames):
                    ts = timestamps[idx]
                    w.writerow([frame.name, source_frames[idx], f"{ts:.17g}", precise_capture_time(ts).replace("-", ":")])
            elif use_schedule_engine:
                w.writerow(["frame", "timestamp_seconds", "timestamp", "actual_timestamp_seconds", "actual_timestamp"])
                for idx, frame in enumerate(frames):
                    ts, actual = timestamps[idx], actual_timestamps[idx]
                    w.writerow([frame.name, f"{ts:.17g}", precise_capture_time(ts).replace("-", ":"),
                                f"{actual:.17g}", precise_capture_time(actual).replace("-", ":")])
            elif unit == "frames":
                w.writerow(["frame", "source_frame", "timestamp_seconds", "timestamp"])
                for idx, frame in enumerate(frames):
                    ts = timestamps[idx]
                    w.writerow([frame.name, idx * int(value), f"{ts:g}", format_time(ts).replace("-", ":")])
            else:
                w.writerow(["frame", "timestamp_seconds", "timestamp"])
                for idx, frame in enumerate(frames):
                    ts = timestamps[idx]
                    w.writerow([frame.name, f"{ts:g}", format_time(ts).replace("-", ":")])
        source_ref_name = "source_file.txt" if session.get("local_source") else "source_url.txt"
        (capture_dir / source_ref_name).write_text(session["url"] + "\n", encoding="utf-8")
        (capture_dir / "capture_settings.json").write_text(json.dumps({
            "unit": unit,
            "value": value,
            "offset": schedules[0]["offset"],
            "end_offset": schedules[0]["end_offset"],
            "schedules": schedules,
            "overlap_handling": "Save each requested time and each available source frame once; omit reference-only times.",
            "timestamp_method": "Native decoded frame timestamps" if use_schedule_engine else "Original single-schedule engine",
            "estimated_images": estimated or len(frames),
            "actual_images": len(frames),
            "capture_engine": capture_engine,
            "parallel_worker_setting": worker_setting,
            "effective_ffmpeg_workers": effective_workers,
            "decoder_threads_per_worker": decoder_threads,
            "jpeg_threads_per_worker": encoder_threads,
            "logical_cpu_threads": cpu_count,
            "logical_cpu_threads_detected": cpu_count_detected,
            "source_video": str(source),
            "video_title": title_full,
            "video_id": media_id,
        }, indent=2), encoding="utf-8")
        emit("progress", 86)

        zip_path = None
        zip_parts: list[str] = []
        split = normalize_split(zip_split)
        if make_zip and split["enabled"]:
            # ZIP-only output: everything in the capture folder goes into checked
            # ZIP parts, then the unzipped folder is removed. On failure or Stop
            # the parts are removed and the folder stays as it is.
            check_capture_stop()
            metadata_source = video_root / "download.json"
            if metadata_source.is_file():
                shutil.copy2(metadata_source, capture_dir / "download.json")
            extra = []
            if include_source:  # the source video itself always stays where it is
                info = source.stat()
                extra.append(ZipEntry(source, f"source/{source.name}", info.st_size, info.st_mtime, info.st_mode))
            log("\nCreating ZIP parts…")
            reference_name = "source_file.txt" if session.get("local_source") else "source_url.txt"
            parts, _problems = package_folder(
                capture_dir, capture_dir.name + " - screenshots", split,
                emit=emit, stop_event=stop_event, progress_range=(86.0, 99.0),
                lead=["index.html", "timestamps.csv", reference_name, "capture_settings.json", "download.json"],
                folder_order=["screenshots"], extra=extra, log=log,
            )
            zip_parts = [str(path) for path in parts]
            zip_path = parts[0]
        elif make_zip:
            zip_path = unique_path(capture_dir.with_name(capture_dir.name + " - screenshots.zip"))
            partial_zip_path = zip_path.with_suffix(zip_path.suffix + ".partial")
            partial_zip_path.unlink(missing_ok=True)
            log("\nCreating ZIP…")
            emit("status", f"Packaging 0 of {len(frames)} screenshots…")
            try:
                with zipfile.ZipFile(partial_zip_path, "w", allowZip64=True) as z:
                    reference_name = "source_file.txt" if session.get("local_source") else "source_url.txt"
                    for name in ["index.html", "timestamps.csv", reference_name, "capture_settings.json"]:
                        q = capture_dir / name
                        if q.exists():
                            zip_write_file_fast(
                                z,
                                q,
                                arcname=name,
                                compress_type=zipfile.ZIP_DEFLATED,
                                compresslevel=3,
                            )
                    if (video_root / "download.json").exists():
                        zip_write_file_fast(
                            z,
                            video_root / "download.json",
                            arcname="download.json",
                            compress_type=zipfile.ZIP_DEFLATED,
                            compresslevel=3,
                        )
                    package_batch = max(5, int(math.ceil(len(frames) / 100)))
                    for idx, frame in enumerate(frames, start=1):
                        check_capture_stop()
                        # JPEGs are already compressed. Storing them directly
                        # with a 1 MiB copy buffer avoids zipfile's small default
                        # buffer and improves throughput on larger batches.
                        zip_write_file_fast(
                            z,
                            frame,
                            arcname=f"screenshots/{frame.name}",
                            compress_type=zipfile.ZIP_STORED,
                        )
                        if idx == len(frames) or idx % package_batch == 0:
                            emit("status", f"Packaging {idx} of {len(frames)} screenshots…")
                            emit("progress", 86 + (12 * idx / max(1, len(frames))))
                    if include_source:
                        check_capture_stop()
                        emit("status", "Adding the source video to the ZIP…")
                        zip_write_file_fast(
                            z,
                            source,
                            arcname=f"source/{source.name}",
                            compress_type=zipfile.ZIP_STORED,
                        )
                partial_zip_path.replace(zip_path)
            except Exception:
                partial_zip_path.unlink(missing_ok=True)
                raise
            log(f"ZIP: {zip_path}")

        elif include_source:
            check_capture_stop()
            # Shared projects collect this private per-item copy after capture;
            # keeping it here lets cleanup respect each item's source setting.
            emit("status", "Adding the source video to the project…")
            source_dir = capture_dir / "source"
            source_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, source_dir / source.name)
        if not zip_parts:
            check_capture_stop()
            if (video_root / "download.json").is_file():
                metadata_path = capture_dir / "download.json"
                if metadata_path.resolve() != (video_root / "download.json").resolve():
                    shutil.copy2(video_root / "download.json", metadata_path)

        source_deleted = False
        owns_download = (
            bool(session.get("downloaded_now"))
            and not session.get("local_source")
            and source.resolve().parent == video_root.resolve()
            and source.stem in {"source", source_file_stem(title_full)}
        )
        if owns_download and not keep_source:
            try:
                source.unlink()
                source_deleted = True
                log("Deleted source video downloaded during Step 1, as requested.")
            except Exception as exc:
                log(f"Warning: could not delete source video: {exc}")
        elif not keep_source:
            log("Source video was reused and left untouched.")

        if not zip_parts:
            check_capture_stop()  # once the ZIP parts are saved, the run is complete
        emit("progress", 100)
        log("\nDONE")
        if zip_parts:
            emit("status", f"Done — {len(frames)} screenshots saved as {len(zip_parts)} ZIP part(s)")
            log(f"Saved as {len(zip_parts)} ZIP part(s) in {capture_dir.parent}")
            if capture_dir.exists():
                log(f"Note: {capture_dir} still holds files that could not be deleted.")
        else:
            emit("status", f"Done — {len(frames)} screenshots")
            log(f"Capture folder: {capture_dir}")
            log(f"ZIP: {zip_path}")
        return {
            "capture_dir": str(capture_dir),
            "zip_path": str(zip_path) if zip_path is not None else None,
            "zip_parts": zip_parts,
            "images": len(frames),
            "screenshot_bytes": screenshot_bytes,
            "session": session,
            "frames": frames,
            "timestamps": timestamps,
            "actual_timestamps": actual_timestamps,
            "source_frames": source_frames,
            "source_deleted": source_deleted,
        }


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--direct-download-worker":
        raise SystemExit(_direct_worker_main(sys.argv[2], sys.argv[3]))
    try:
        App().mainloop()
    except Exception as exc:
        log("\n=== STARTUP ERROR ===")
        log(str(exc))
        traceback.print_exc()
        input("\nPress Enter to close…")
