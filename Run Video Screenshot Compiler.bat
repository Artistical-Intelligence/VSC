@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0"

set "APP=%~dp0_app"
set "VENV=%APP%\.venv"
set "PY=%VENV%\Scripts\python.exe"
set "PIP_CACHE_DIR=%APP%\pip-cache"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"

set "ORT_DISABLE_TELEMETRY=1"
set "HF_HUB_DISABLE_TELEMETRY=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONHOME="
set "PYTHONPATH="
set "PYTHONUTF8=1"
if exist "%APP%\python\python.exe" goto portable
if exist "%~dp0START HERE.txt" goto incomplete

where py >nul 2>nul
if errorlevel 1 (
  where python >nul 2>nul
  if errorlevel 1 (
    echo Python 3 was not found.
    echo Install Python from python.org, then run this file again.
    pause
    exit /b 1
  )
  set "BOOTPY=python"
) else (
  set "BOOTPY=py -3"
)

if not exist "%PY%" (
  echo First run: creating private runtime...
  %BOOTPY% -m venv "%VENV%"
  if errorlevel 1 goto :fail
)

if not exist "%APP%\.deps_ready" (
  echo First run: installing yt-dlp and FFmpeg fallback...
  "%PY%" -m pip install --disable-pip-version-check --quiet --upgrade pip
  "%PY%" -m pip install --disable-pip-version-check --quiet --upgrade "yt-dlp[default]" yt-dlp-ejs imageio-ffmpeg curl_cffi
  if errorlevel 1 goto :fail
  echo ready>"%APP%\.deps_ready"
)

"%PY%" "%APP%\update_runtime.py"

goto launch

:portable
set "PY=%APP%\python\python.exe"
set "VSC_PORTABLE=1"
set "TCL_LIBRARY=%APP%\python\tcl\tcl8.6"
set "TK_LIBRARY=%APP%\python\tcl\tk8.6"
set "FFMPEG_EXE=%APP%\tools\ffmpeg.exe"
set "FFPROBE_EXE=%APP%\tools\ffprobe.exe"
set "PATH=%APP%\python;%APP%\tools;%PATH%"
if not exist "%FFMPEG_EXE%" goto incomplete
if not exist "%FFPROBE_EXE%" goto incomplete
if not exist "%APP%\python\DLLs\_tkinter.pyd" goto incomplete
if not exist "%APP%\video_screenshot_compiler.py" goto incomplete

:launch
echo Preparing local tools...
"%PY%" -u "%APP%\setup_ai.py"

"%PY%" -u "%APP%\video_screenshot_compiler.py"
set RC=%ERRORLEVEL%
if "%RC%"=="0" exit /b 0
echo.
echo Video Screenshot Compiler exited with code %RC%.
pause
exit /b %RC%

:incomplete
echo Please extract the entire ZIP to a writable folder, then run this file again.
pause
exit /b 1

:fail
echo.
echo Could not prepare the private runtime.
echo Remove personal details before sharing any error messages.
pause
exit /b 1
