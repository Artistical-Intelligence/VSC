# Video Screenshot Compiler

Video Screenshot Compiler (VSC) is a Windows desktop app for capturing video frames, creating timestamped transcripts and searching for text that appears on screen. Start with a local recording or a supported video URL.

## Get started

1. Download the **VSC Windows x64 ZIP** under [Releases](../../releases/latest). The automatic GitHub source archives are for developers.
2. Extract the entire ZIP to a writable folder. Keep the `_app` folder next to the launcher.
3. Open **VSC** and double-click **Run Video Screenshot Compiler.bat**. The portable package includes Python, FFmpeg, FFprobe and the on-screen text reader. No separate installation is needed. Choose **Later** to start without downloading a speech model.
4. Add a recording in **Step 1**. In **Step 2**, select **Screenshots**, **Transcript** or both, then click **Generate selected**.

For an update, close VSC and extract the new release into a fresh folder. Keep your previous installation and output folders until you have moved the projects you need.

For a source checkout, install 64-bit Python 3.12 with Tcl/Tk and put FFmpeg and FFprobe on PATH. The source launcher creates a private environment and downloads its dependencies.

## Local transcription

| Option | Model download | When to choose it |
| --- | ---: | --- |
| Small Q8 | 264 MB | Default for lower memory use |
| Large v3 Turbo Q5 | 574 MB | More demanding speech on capable hardware |
| Faster-Whisper Turbo INT8 | About 1.62 GB | Optional alternative under **Other engine** |

**Detect and recommend** reads the PC model, processor, graphics and memory locally when you click it. Review the recommendation before downloading. To change your selection, open **Step 2 → Transcript → Change…**. You can postpone speech setup and use the other features.

VSC processes long recordings in ten-minute sections with twelve seconds of overlap. Review the transcript for missed words and timing errors, especially around joins. The optional Vulkan graphics setting downloads a third-party Windows build from [DomoticX](https://github.com/DomoticX/whisper.cpp-windows-vulkan). The CPU option uses the [official whisper.cpp build](https://github.com/ggml-org/whisper.cpp).

## Privacy and sharing

Local recognition and screenshot generation work without connecting an AI service. Downloads, updates and optional external connections use the network. If you enable a connector, review what you share. Treat pairing codes, connection files and temporary download links as sensitive.

Keep your installed app folder private. It can contain downloaded media, transcripts, settings, logs and credentials. Share the original source archive when distributing VSC.

## Guides

- [Full instructions and output formats](README.txt)
- [Speech models and setup](_app/SPEECH_GUIDE.html)
- [Optional AI connections](_app/MCP_GUIDE.html)
- [Browser helper](_app/AUTOFILL_GUIDE.html)

Open the HTML guides in a browser after extracting the archive.
