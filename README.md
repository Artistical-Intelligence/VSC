# Video Screenshot Compiler

Video Screenshot Compiler (VSC) is a Windows desktop app for capturing video frames, creating timestamped transcripts and searching for text that appears on screen. Start with a local recording or a supported video URL.

## Get started

1. Download the **VSC Windows x64 ZIP** under [Releases](../../releases/latest). The automatic GitHub source archives are for developers.
2. Extract the entire ZIP to a writable folder. Open the **VSC** folder and double-click **VSC.exe**. Keep the `_app` folder beside it. The ZIP includes Python, FFmpeg, FFprobe, the downloader, the screen text reader and the Small Q8 speech model.
3. Leave Small Q8 selected and click **Use this choice** to transcribe offline. You can also choose **Later**.

## Add videos and choose a task

Start in **Download** under **1. Add videos**. Paste video links and click **Download All**, or add files from your computer. Once a video is ready, use either option under **2. Choose a task**. You can also open local videos directly in either task.

| Task | What it does |
| --- | --- |
| **Create Files** | Select videos, check any combination of **Screenshots**, **Transcript** and **AI packs**, then click **Generate selected**. |
| **Search in Video** | Find words visible on screen and save pictures of the matching moments. |

Under **Create Files → AI packs**, choose **Claude PDF**, **ChatGPT images + transcript** or **Full-size frames**. You can select multiple formats. VSC saves the files locally. No AI connection is required.

Open **AI** at the far right to review **Watch packs**, track **Jobs**, manage **Shared media** or open **Connection setup**. You can use these controls at any time.

## Repair and updates

The launcher checks for missing files locally. Keep the original ZIP beside the extracted folder for offline repair. If needed, VSC downloads the affected dependency and verifies its checksum. If Python itself cannot start, recovery requires internet access or a fresh extraction. A complete copy needs no online setup for local work.

For an update, close VSC and extract the new release into a fresh folder. Keep your previous installation and output folders until you have moved the projects you need.

## Run from source on Windows

Install 64-bit Python 3.12 with Tcl/Tk and put FFmpeg and FFprobe on PATH. From the repository root, run the following commands in PowerShell. Use a dedicated virtual environment because the runtime updater removes obsolete packages.

```powershell
py -3.12 -m venv _app\.venv
.\_app\.venv\Scripts\python.exe _app\update_runtime.py
.\_app\.venv\Scripts\python.exe _app\setup_ai.py
.\_app\.venv\Scripts\python.exe _app\video_screenshot_compiler.py
```

After setup, use the last command to start VSC.

## Download choices

For direct YouTube videos, VSC learns from completed downloads of similar size. It starts with aria2 at up to 16 connections and tries OMM at 4 on another requested video. A change of more than 15% in favor of the other method can switch the preference. A failed or stalled transfer can restart with another method. Moving downloads finish normally. No extra copies are fetched to measure speed.

The desktop and local MCP service share anonymous size-group statistics in `_app/transfer-rates.sqlite3`. Manual choices do not change the averages. See the [MCP guide](_app/MCP_GUIDE.html) for downloader controls and results.

## Local transcription

| Option | Model size | When to choose it |
| --- | ---: | --- |
| Small Q8 | 264 MB | Included by default for lower memory use |
| Large v3 Turbo Q5 | 574 MB | More demanding speech on capable hardware |
| Faster-Whisper Turbo INT8 | About 1.62 GB | Optional alternative under **Other engine** |

**Detect and recommend** reads the PC model, processor, graphics and memory locally when you click it. Review the recommendation before confirming. To change your selection, open **Create Files → Transcript → Change…**. You can postpone speech setup and use the other features.

VSC processes long recordings in ten-minute sections with twelve seconds of overlap. Review the transcript for missed words and timing errors, especially around joins. The optional Vulkan graphics setting downloads a third-party Windows build from [DomoticX](https://github.com/DomoticX/whisper.cpp-windows-vulkan). The CPU option uses the [official whisper.cpp build](https://github.com/ggml-org/whisper.cpp).

## Privacy and sharing

Local recognition and screenshot generation work without connecting an AI service. Downloads, updates and optional external connections use the network. If you enable a connector, review what you share. Treat pairing codes, connection files and temporary download links as sensitive.

Keep your installed app folder private. It can contain downloaded media, transcripts, settings, logs and credentials. Share the original Windows ZIP when distributing VSC.

## Guides

- [Full instructions and output formats](README.txt)
- [Speech models and setup](_app/SPEECH_GUIDE.html)
- [Optional AI connections](_app/MCP_GUIDE.html)
- [Browser helper](_app/AUTOFILL_GUIDE.html)

Open the HTML guides in a browser after extracting the archive.
