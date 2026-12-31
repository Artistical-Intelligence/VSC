from pathlib import Path
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

root = Path(__file__).resolve().parent
os.environ.setdefault('PIP_CACHE_DIR', str(root / 'pip-cache'))
os.environ.setdefault('PIP_DISABLE_PIP_VERSION_CHECK', '1')
tools = root / 'tools'
tools.mkdir(parents=True, exist_ok=True)
downloads = root / 'download-cache'
downloads.mkdir(parents=True, exist_ok=True)
stamp = root / '.last_update'
schema = root / '.runtime_schema_v12'  # v12: text reader (RapidOCR + ONNX Runtime) for Step 4 Find on Screen
cleanup_stamp = root / '.local_ai_removed'
bgutil_cleanup_stamp = root / '.unconfigured_bgutil_removed'


def log(msg):
    print(msg, flush=True)


def run_pip(*packages, upgrade=True, quiet=True, extra=()):
    return subprocess.run(
        [sys.executable, '-m', 'pip', 'install', '--disable-pip-version-check',
         *(['--quiet'] if quiet else []), *(['--upgrade'] if upgrade else []), *extra, *packages],
        check=False,
    ).returncode == 0


# The text reader comes only as ready-made packages (never built from source,
# which would take very long and fail on most PCs); a short retry when offline.
READER_PIP = ('--only-binary=:all:', '--retries', '2', '--timeout', '30')


def module_missing(name):
    import importlib
    import importlib.util
    importlib.invalidate_caches()
    try:
        return importlib.util.find_spec(name) is None
    except Exception:
        return True


def ocr_package():
    """The pinned RapidOCR version, kept in one place (screen_text.py)."""
    try:
        import re
        text = (root / 'screen_text.py').read_text(encoding='utf-8')
        match = re.search(r'^OCR_PACKAGE = "([^"]+)"', text, re.M)
        if match:
            return match.group(1)
    except Exception:
        pass
    return 'rapidocr==3.10.0'


def ensure_text_reader():
    """Step 4 (Find on Screen) text reader: RapidOCR on ONNX Runtime.

    Installed once and then left as it is (not upgraded daily), so a working
    setup keeps working. On Windows the DirectML build of ONNX Runtime is used:
    it runs on the processor like the plain build and also lets the program
    use the graphics card where that is faster. The plain build is installed
    only when DirectML cannot be, and never next to it.
    """
    ok = True
    if module_missing('onnxruntime'):
        log('Installing the Step 4 text reader (one time, about 120 MB)...')
        installed = (run_pip('onnxruntime-directml', upgrade=False, quiet=False, extra=READER_PIP)
                     if os.name == 'nt' else False)
        if not installed and module_missing('onnxruntime'):
            installed = run_pip('onnxruntime', upgrade=False, quiet=False, extra=READER_PIP)
        ok = installed and not module_missing('onnxruntime')
    if any(module_missing(name) for name in ('numpy', 'cv2', 'rapidocr', 'rapidfuzz')):
        ok = run_pip(ocr_package(), 'rapidfuzz', upgrade=False, quiet=False, extra=READER_PIP) and ok
    return ok


def remove_unconfigured_bgutil():
    """Remove the plugin-only BGUtil install from older app runtimes.

    The Python plugin expects either a separately running HTTP server on
    localhost:4416 or a fully installed provider script. Older builds
    installed only the plugin, so yt-dlp probed a server the app never
    supplied and emitted a misleading warning even when downloads succeeded.
    """
    if bgutil_cleanup_stamp.exists():
        return
    log('Removing the unused BGUtil PO-token plugin from the private runtime...')
    result = subprocess.run(
        [sys.executable, '-m', 'pip', 'uninstall', '-y', 'bgutil-ytdlp-pot-provider'],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stdout or '').strip().splitlines()
        if detail:
            log(f'Warning: BGUtil cleanup returned {result.returncode}: {detail[-1]}')
        else:
            log(f'Warning: BGUtil cleanup returned {result.returncode}.')
        return
    bgutil_cleanup_stamp.touch()


def remove_old_local_ai():
    if cleanup_stamp.exists():
        return
    model_dir = root / 'models' / 'sd-turbo'
    if model_dir.exists():
        log('Removing the old bundled local-AI model...')
        shutil.rmtree(model_dir, ignore_errors=True)
    # This is the app's private venv, so removing the old AI-only packages is safe
    # and reclaims most of the storage used by the discontinued image editor.
    log('Removing old local-AI runtime packages from the private environment...')
    subprocess.run([
        sys.executable, '-m', 'pip', 'uninstall', '-y',
        'torch', 'torchvision', 'diffusers', 'transformers', 'accelerate',
        'safetensors', 'huggingface-hub', 'tokenizers',
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    cleanup_stamp.touch()


def download_with_progress(url: str, dest: Path, label: str):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.part')
    req = urllib.request.Request(url, headers={'User-Agent': 'Video-Screenshot-Compiler/1.0'})
    with urllib.request.urlopen(req, timeout=120) as src, tmp.open('wb') as dst:
        total = src.headers.get('Content-Length')
        try:
            total_i = int(total) if total else 0
        except Exception:
            total_i = 0
        read = 0
        last_report = 0.0
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            dst.write(chunk)
            read += len(chunk)
            now = time.time()
            if now - last_report >= 0.5:
                if total_i > 0:
                    pct = (read / total_i) * 100.0
                    log(f'  {label}: {pct:5.1f}%')
                else:
                    log(f'  {label}: {read // (1024*1024)} MB')
                last_report = now
    tmp.replace(dest)


def ensure_aria2c():
    """Install a private aria2c on Windows for high-bandwidth YouTube downloads.

    yt-dlp can hand ordinary HTTP(S) video objects to aria2c, which can fetch
    multiple byte ranges in parallel. The official Windows x64/x86 release is
    small, portable, and verified here with a pinned SHA-256 before extraction.
    """
    existing = shutil.which('aria2c')
    if existing:
        return Path(existing)
    target = tools / ('aria2c.exe' if os.name == 'nt' else 'aria2c')
    if target.is_file():
        return target
    if os.name != 'nt':
        log('aria2c was not found; non-Windows systems will use native yt-dlp acceleration.')
        return None

    machine = platform.machine().lower()
    if machine in {'amd64', 'x86_64'}:
        asset = 'aria2-1.37.0-win-64bit-build1.zip'
        expected_sha256 = '67d015301eef0b612191212d564c5bb0a14b5b9c4796b76454276a4d28d9b288'
    elif machine in {'x86', 'i386', 'i686'}:
        asset = 'aria2-1.37.0-win-32bit-build1.zip'
        expected_sha256 = '35f6514cc5dd7e98a87b3c4c2d25a0754b9b063dbe59bc0f22d483464f61e5b6'
    else:
        log(f'No private aria2c build is configured for Windows architecture {machine!r}; using native yt-dlp acceleration.')
        return None

    url = f'https://github.com/aria2/aria2/releases/download/release-1.37.0/{asset}'
    archive = downloads / 'aria2.zip'
    log('Installing private aria2c turbo downloader for YouTube HTTP streams...')
    try:
        download_with_progress(url, archive, 'aria2c')
        digest = hashlib.sha256(archive.read_bytes()).hexdigest().lower()
        if digest != expected_sha256:
            raise RuntimeError(f'aria2c archive checksum mismatch: {digest}')
        with zipfile.ZipFile(archive) as z:
            member = next((n for n in z.namelist() if Path(n).name.lower() == 'aria2c.exe'), None)
            if not member:
                raise RuntimeError('aria2 archive did not contain aria2c.exe')
            with z.open(member) as src, target.open('wb') as dst:
                shutil.copyfileobj(src, dst)
        log(f'Private aria2c ready: {target}')
        return target
    except Exception as exc:
        log(f'Warning: could not install private aria2c; native yt-dlp will be used instead: {exc}')
        return None
    finally:
        try:
            archive.unlink(missing_ok=True)
        except Exception:
            pass


def ensure_deno():
    existing = shutil.which('deno')
    if existing:
        return Path(existing)
    target = tools / ('deno.exe' if os.name == 'nt' else 'deno')
    if target.is_file():
        return target
    machine = platform.machine().lower()
    if os.name == 'nt':
        asset = 'deno-aarch64-pc-windows-msvc.zip' if machine in {'arm64', 'aarch64'} else 'deno-x86_64-pc-windows-msvc.zip'
    elif sys.platform == 'darwin':
        asset = 'deno-aarch64-apple-darwin.zip' if machine in {'arm64', 'aarch64'} else 'deno-x86_64-apple-darwin.zip'
    else:
        asset = 'deno-aarch64-unknown-linux-gnu.zip' if machine in {'arm64', 'aarch64'} else 'deno-x86_64-unknown-linux-gnu.zip'
    url = f'https://github.com/denoland/deno/releases/latest/download/{asset}'
    archive = downloads / 'deno.zip'
    log('Installing private Deno runtime for YouTube JS challenges...')
    try:
        download_with_progress(url, archive, 'Deno runtime')
        with zipfile.ZipFile(archive) as z:
            member = next((n for n in z.namelist() if Path(n).name.lower() in {'deno', 'deno.exe'}), None)
            if not member:
                raise RuntimeError('Deno archive did not contain the executable')
            with z.open(member) as src, target.open('wb') as dst:
                shutil.copyfileobj(src, dst)
        if os.name != 'nt':
            target.chmod(0o755)
        log(f'Private Deno ready: {target}')
        return target
    except Exception as exc:
        log(f'Warning: could not install private Deno runtime: {exc}')
        return None
    finally:
        try:
            archive.unlink(missing_ok=True)
        except Exception:
            pass


try:
    remove_old_local_ai()
    remove_unconfigured_bgutil()
    due = (not schema.exists()) or (not stamp.exists()) or time.time() - stamp.stat().st_mtime >= 86400
    if due:
        log('Checking for yt-dlp runtime updates...')
        run_pip('yt-dlp[default]', 'yt-dlp-ejs', 'imageio-ffmpeg', 'curl_cffi')
        # Step 3 (AI packs): separate installs, so a problem with these never
        # holds back the yt-dlp update above. uharfbuzz is optional (shapes
        # Arabic, Hebrew, Indic and Thai text in the Claude PDF).
        if not run_pip('Pillow', 'fpdf2'):
            log('Note: picture/PDF support for AI Watch Packs could not be installed now; the program retries when needed.')
        run_pip('uharfbuzz')
        # Step 4 (Find on Screen): also separate, so it never holds back yt-dlp.
        if not ensure_text_reader():
            log('Note: the Step 4 text reader could not be installed now; the program retries when needed.')
        stamp.touch()
        schema.touch()
    ensure_deno()
    ensure_aria2c()
except Exception as exc:
    log(f'Runtime update warning: {exc}')
