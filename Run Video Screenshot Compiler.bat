@echo off
setlocal
cd /d "%~dp0"

set "APP=%~dp0_app"
set "VENV=%APP%\.venv"
set "PY=%VENV%\Scripts\python.exe"
set "PIP_CACHE_DIR=%APP%\pip-cache"
set "PIP_DISABLE_PIP_VERSION_CHECK=1"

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

echo Preparing speech and AI connections...
"%PY%" -u "%APP%\setup_ai.py"

"%PY%" -u "%APP%\video_screenshot_compiler.py"
set RC=%ERRORLEVEL%
echo.
echo Program exited with code %RC%.
pause
exit /b %RC%

:fail
echo.
echo Could not prepare the private runtime.
echo Copy this command window into ChatGPT if you want help diagnosing it.
pause
exit /b 1
