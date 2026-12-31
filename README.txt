Video Screenshot Compiler
========================
Build: 2026.12.31.1 — Windows x64 portable release

Portable ZIP
------------
Extract the complete archive to a short, writable folder on a Windows x64 PC.
Double-click Run Video Screenshot Compiler.bat inside VSC. Keep _app next to it.
Python, Tcl/Tk, FFmpeg, FFprobe and the on-screen reader are included.
Select Later to open without a speech download. Confirm a speech model when
you want transcription. Downloads and online services require internet access.
Use a fresh extracted copy when sharing. A used copy contains local settings.

Navigation
----------
Step 1: Video Download.
Step 2: Generate screenshots, transcripts, or both.
AI Tasks: Watch Packs, Jobs, Shared media.
Jobs combines desktop and MCP operations, with task folders and live progress.
Find on Screen: existing screen-text search.
AI connection setup: plugin ZIP export, autofill, and the existing connection controls.

Updating
--------
Close VSC. Copy the contents of the extracted folder into your existing
installation and replace program files. Keep your existing folder in place.
Settings, projects, media, models, credentials and private runtimes are preserved.
Launch Run Video Screenshot Compiler.bat. The browser helper is unchanged (1.3.0).
No extension reload or Cloudflare bridge redeployment is required for this update.

Plugin ZIP setup (new, optional)
-------------------------------
1. Start Quick Tunnel or your existing Cloudflare Stable connection.
2. In AI connection setup, choose that connection under Plugin ZIP setup.
3. Click Create ChatGPT ZIP or Create Claude ZIP. VSC verifies the endpoint.
4. Open the provider's Plugins upload screen and choose the generated ZIP.
5. Complete authorization, then use Check connections to confirm provider activity.

ZIPs are saved in _app/ai-connection/plugins, with separate provider formats.
They contain connection configuration and task-directed evidence guidance only.
No videos, speech models, credentials or pairing codes are packaged.
The ZIP does not move VSC to a cloud runtime. Keep VSC and its tunnel running.
After a Quick Tunnel hostname change, export again; the package version increments.
Repeated exports of the same configuration keep the same version. Export status
reports stale addresses, not installation success. Update the existing plugin
where the provider supports it; do not create duplicate installations blindly.

All prior options are still present: local MCP, manual connector setup, autofill,
auto-reconnect, Quick Tunnel and Cloudflare Stable. Exporting does not delete,
replace, disable or authorize any existing provider connection. It does not change
your autoreconnect preferences. Direct connection remains a fallback if ZIP
import is unavailable or the provider rejects the package.

Generate screenshots and transcripts
-----------------------------------
In Step 2, select completed videos and choose Screenshots, Transcript, or both.
Click Generate selected. Combined work runs in separate local workers.
Transcript options: source and model. Advanced contains language, names/terms,
formats, output folder and refresh. Stop stops both generation workers.
For audio files or URL-only transcription, open Transcript sources & results.
TXT, SRT, VTT and JSON exports are retained. Ordinary transcript jobs do not share
files with an AI. Speech downloads use audio-only streams when needed.

Speech setup
------------
Small Q8 (264 MB) is selected by default on a new installation. Choose Use this
choice to continue without checking the computer. Later postpones speech setup.

Detect and recommend checks this PC's model, processor, graphics and memory
locally. It runs only on request. No benchmark runs. Review the selection,
change it if desired, and confirm before any new speech model downloads.
The other main option is Large v3 Turbo Q5 (574 MB). Both are multilingual.
Graphics acceleration uses an optional third-party Vulkan build from DomoticX.
Uncheck it to use the official CPU build only. Other engine offers Faster-Whisper
Turbo with INT8 on the CPU and an optional NVIDIA CUDA setting.

To change the model, open Step 2, select Transcript and click Change…
The app saves a new selection after successful setup. Under Advanced you can
retry a failed setup or switch off speech detection to process quiet sections.
Local transcription uses ten-minute audio sections with 12 seconds of overlap.
For download sources, memory details and troubleshooting, see _app/SPEECH_GUIDE.html.

AI connections
--------------
Local MCP: supported desktop/CLI clients, no public address. Not browser chats.
Quick Tunnel: free accountless browser connection, temporary address, no uptime
promise. Local jobs survive connection loss.
Cloudflare Stable: stable browser address, account/deployment and free quotas.
ChatGPT and Claude authorize separately and can share the same endpoint.

Autofill
--------
AI connection setup -> Install helper. Open chrome://extensions or
edge://extensions, enable Developer mode -> Load unpacked, select
_app/browser-helper/extension, and pin VSC Connection Autofill.
Click Claude setup to open its connector form directly, then Fill this page.
On ChatGPT, open setup with the helper and click Fill this page. Allow the request for
this VSC address to fill the later pairing code automatically. Submit the provider
form, then approve VSC. Without that optional permission, opening the helper on
VSC's approval page fills the code immediately. It never approves for you.

ChatGPT uses Server URL (not Tunnel) and OAuth. Claude uses MCP server URL and,
on its later authentication screen, Sign in now -> Register automatically.
Claude setup (opens Add custom connector directly): https://claude.ai/new?modal=add-custom-connector#customize/connectors
Existing different field values stay unchanged unless you choose Replace values.
When setup opens in a new tab, click the helper there. A hidden/loading tab address
is handled without a URL parsing error; no broader browser access is requested.

Check connections
-----------------
Shows endpoint reachability and separate provider authorization, initialization,
tool discovery, and successful calls, with timestamps. It does not equate local
startup or filled forms with working provider access. For a current test, ask the
assistant to call search_video_library without downloading anything, then check.

Detailed setup: _app/AUTOFILL_GUIDE.html and _app/MCP_GUIDE.html.

Faster visual requests
----------------------
Start with task-relevant evidence; there is no mandatory transcript-first step.
Visual requests retrieve captions only with include_transcript=true. VSC caches frames and overlapping media,
shares nearby decoding passes, and preserves original timestamps. Auto acquisition
compares segment overhead against full retrieval. Failed selective downloads do
not silently download a whole video. Normal exhaustive jobs stay exhaustive.

Task folders and progress
-------------------------
New ordinary output defaults to Local output. Saved custom/older paths are kept.
AI output/jobs/<task>/operations/<operation>/ holds task records, selected frames,
and exports. Related MCP calls can reuse task_id. New task locations can be changed
in AI Tasks -> Jobs. Existing folders are not moved. Click Open in a job row to
open its task folder. Desktop jobs retain their normal outputs; their task record
records those locations. Counts show available images (new and reused separately),
not fabricated download-byte totals. Unknown totals remain unknown.

Progressive evidence and exports
--------------------------------
Use compact job_status and since_revision to poll only for changes. Result pages
can request frames, transcript segments, or matches separately. Completed ranges
and selected frames are usable before the rest of a task finishes.
export_video_frames packages the selected cached source images and manifest.
Browser MCP returns expiring, resource-scoped HTTPS download links over the active
Quick Tunnel or Stable route. Stable transfers above 3 MiB use Range requests
in chunks of at most 3 MiB; Quick Tunnel can download complete bundles. Links carry access; do not publish them. The actual
artifact environment must fetch the bytes and verify SHA-256. A returned link or
local path is not proof of transfer. Request get_export_links after expiration or
a tunnel-address change; source files need not be downloaded again. Standard local
MCP clients may use resources/read for small files. Revoking a shared source blocks
its exports; revoking the connection invalidates issued download capabilities.

Recovering work after disconnection
----------------------------------
Long requests can carry a unique request_id. An identical retry with that same
ID returns the original job rather than starting a duplicate, including after
completion. Changed arguments must use a new ID. The assistant can use
list_video_jobs to recover job IDs and job_status to continue reading result
pages. A tunnel failure does not stop work on the PC. A full service restart
marks unfinished work interrupted; Resume selected or resume_job explicitly
restarts the operation under the same job ID and reuses completed caches.
This is a cache-aware retry, not an exact mid-inference model checkpoint.

Permitted frame downloads on the authenticated web endpoint support HTTP byte
ranges and SHA-256 ETags. This enables compatible clients to resume evidence
transfers; it does not force an assistant to use ranged downloads or upload full
videos to any hosting service. Source revocation is checked on every read.

The connection guide is _app/MCP_GUIDE.html.

MCP evidence permissions
------------------------
Transcript-only MCP requests remain captions-only unless the assistant explicitly
requests speech fallback. Installing the model does not authorize every request
to download audio. Local media stays private until explicitly shared.
The AI Watch Packs checkbox uses your selected speech engine
for already-local audio. URL-only Watch Packs keep their existing acquisition
rules; use Step 2 transcripts for standalone URL/audio transcription.

One-click benchmark
-------------------
Select one YouTube row on Step 1 and click "Benchmark YouTube Download" ONCE.
The app automatically redownloads the same 720p format six times:

  Configured connections      VSC / aria2       OMM-style
  4                           one full pass    one full pass
  8                           one full pass    one full pass
  16                          one full pass    one full pass

The six tests run ONE AFTER ANOTHER, not simultaneously. They always use fresh
isolated files regardless of the "Redownload existing sources" checkbox. There
is no connection-setting step and no need to manually restart between tests.
The method order alternates between count pairs; repeat sweeps reverse the count
order and swap the paired order. One pass per configuration is still a single
measurement, not a statistical guarantee for all future downloads.

The table shows configured connections, status, exact bytes, elapsed seconds,
average throughput, and reported peak. Average/peak rates in this table use
MiB/s. The JSON/CSV keep exact bytes and bytes/second values. Configured counts
are not a claim that that many network sockets were active at every instant.
Any sampled aria2 connection readout is retained separately in JSON, when shown.

Each test uses the same format ID, height, frame rate, codec, and container.
Metadata refresh and range probing happen outside the timed transfer. Both
methods' timed runs include their downloader process startup; file-stability
waiting and SHA-256 content verification are excluded. Peaks use the individual
downloaders' progress samples, so average throughput is used to rank the tests.

The winner saves BOTH method and connection count for matching YouTube format
profiles and the corresponding codec/container family. Normal downloads then
use that saved combination. Old method-only benchmark history remains readable;
older screenshot timing history is retained as well.

Results are checkpointed after every test in the chosen output folder:
  Download Benchmarks/<timestamp - video ID>/results.json
  Download Benchmarks/<timestamp - video ID>/results.csv
Use "Open results folder" below the table to find this run's report. Temporary
benchmark video copies are deleted after each test; ordinary downloaded videos
and screenshot files are not touched. Expect roughly six times the selected
720p format's size in network traffic, plus any retries and protocol overhead.
Only one temporary video copy is needed at a time.

Tests never silently switch to another downloader or connection count. A failed
test is recorded and the remaining tests continue. A same-count comparison of
both methods must succeed, and all successful transfers must match the same
complete bytes and SHA-256 before a fastest configuration can be learned. When
some tests fail, the report explicitly identifies the fastest successful result,
not a complete six-way winner. A byte/content/format mismatch or interrupted
suite leaves the previous preference unchanged.

Stop cancels the active benchmark subprocess, including a stalled probe or
transfer, and skips the remaining tests. Finished results remain in the report.
Finish or stop screenshot work before benchmarking; new screenshot jobs are
blocked during the sweep to avoid CPU/disk contention. Pause unrelated network
traffic for a cleaner measurement.

The benchmark requires a direct 720p format with byte-range support and a working
aria2c installation for VSC tests. Use the normal launcher to repair private
runtime dependencies when needed. "OMM-style" is VSC's self-contained range
implementation, not an invocation of the separate OMM application.

Interface
---------
The app stays in one main window and does not show a tab strip. Use the four
navigation buttons at the top: "Step 1 - Video Download",
"Step 2 - Generate", "AI - Watch Packs" and
"Step 4 - Find on Screen". No avoidable popup window is used.

Videos & Downloads — Part 1
----------------------------
- "Paste URL(s)" opens an inline paste field. Click the same button again after
  pasting to add the URLs.
- "Load URL(s) (.txt)" reads one URL per line from one or more text files.
- A YouTube playlist link (youtube.com/playlist?list=...) becomes one row per
  video. While the playlist is read, its row shows how many videos have been
  found so far and the time taken; nothing is downloaded yet. The videos then
  take the playlist row's place, in playlist order. Videos already in the queue
  are skipped, and private/deleted videos are left out (both are counted in the
  status line). Downloads can start once the videos appear.
- A link to one video inside a playlist (watch?v=...&list=...) still adds just
  that video. If a playlist can't be read, its row shows Failed; paste the link
  again to retry, or delete the row (deleting it while it is read stops reading).
- A video titled "Sample Tutorial" is saved as "Sample Tutorial.mp4" inside
  its "<title> [id]" folder.
  Very long titles are shortened the same way as the folder name. A video an
  older build saved as "source" is renamed after its title on disk the next time
  it is reused from its link, or when it is loaded from its download folder in
  either tab. It is left alone while another video in the list is using that
  file, and a file that already has the title name is never overwritten.
- Each download also gets the video's details written into the file: title,
  channel (as artist), upload date, description and the video's link (as
  comment). The streams are copied, not re-encoded, and the file is replaced
  only after the copy checks out; if that fails, the download is kept as it is.
  A video downloaded before this gets them the next time it is reused (not
  while a video loaded in the list is using that file). File Explorer shows them
  for .mp4 files (Properties > Details); .webm files hold them too, but Explorer
  can't display them (VLC or MediaInfo can).
- Loading a video that is in its VSC download folder ("<title> [id]", in either
  tab) keeps using that folder: screenshots go into its Captures folder, and its
  download.json and link are kept, instead of a second "<title> [code]" folder.
- "Download quality" (next to Redownload existing sources): Highest available,
  1080p, 720p or 480p. It picks the tallest version at or below your choice, or
  the smallest above it if nothing smaller exists. An existing source at or
  above your choice is reused. It applies to new downloads only and is
  remembered between runs.
- "Load Existing Video(s)" opens the normal file picker so one or more already
  downloaded video files can be selected directly. Local videos are used in place
  and are not downloaded or copied first. After selection they are validated/probed
  automatically and appear in Step 2 as soon as they are ready; no Download click is
  required for an already-downloaded local file.
- Plain row clicks select/deselect rows. Ctrl-click and Shift-click retain their
  normal multi-selection behavior.
- "Select all / none" is one toggle button. "Delete selected" removes queue rows
  without deleting downloaded media or screenshot output.
- The output folder, separate/shared project mode, project name, and source reuse
  setting remain in Part 1.
- "Download Selected" processes the selected rows; selecting every row therefore
  processes the entire queue.
- "Scan and Download All" scans every queued video before downloads begin. The
  scan collects title/duration and available FPS/resolution metadata, updates the
  per-video screenshot estimate, and updates the combined screenshot estimate.
- "Benchmark YouTube Download" runs the automatic 4/8/16 connection sweep
  described above. One click starts all six fresh downloads and learns the fastest
  verified method AND connection count. Results remain visible below the progress
  bar and are saved in the output folder.
- Normal downloads honor the learned configuration. If an OMM-style learned path
  later fails, VSC falls back to its normal yt-dlp/aria2 path. Normal VSC downloads
  still retain native fallback; benchmark tests deliberately do not use it.
- Batch metadata scans use a small parallel worker pool so long URL lists do not
  spend unnecessary time resolving videos one at a time.
- Download rows now change from Scanning to Downloading to Ready instead of
  remaining on Preparing. yt-dlp percentage, speed, and ETA are shown live when
  yt-dlp reports them.
- YouTube now uses an automatic turbo path on Windows. The private runtime
  installs the official aria2c 1.37.0 binary (SHA-256 verified) and lets yt-dlp
  fetch an ordinary high-resolution YouTube HTTP video through as many as 16
  ranged connections at once. This is most useful on fast internet connections
  where one YouTube connection is the bottleneck.
- DASH/HLS streams stay on yt-dlp's native downloader with up to 32 concurrent
  fragments. If aria2c is unavailable or fails on a particular video, the app
  automatically retries once using native yt-dlp plus 10 MB HTTP chunks.
- aria2c's native percentage, speed, and ETA are parsed into the app so turbo
  downloads continue to show live progress instead of appearing stuck.
- Stop requests terminate an active download subprocess without waiting for its
  next progress update, and stop further download queue work.

Screenshots — Part 2
--------------------
- Successfully downloaded or validated videos appear on Step 2 as soon as they
  are ready, even while later videos are still downloading.
- "Load Video(s)…" on Step 2 adds video files from this computer for
  screenshots only. They are checked, then selected and ready to generate; they
  never appear in the Step 1 download list or its estimates and are never
  downloaded. "Remove Loaded" takes selected ones off the list (the files are
  not deleted); videos from Step 1 are removed in Step 1. Loading the same file
  in Step 1 later moves it into the Step 1 list too, without a duplicate. If
  "Create screenshots ... for all completed videos" is ticked, loaded videos
  start automatically like any other ready video (in one-project mode their
  project ZIP is finished once they are checked; before, local videos waited
  for a download run to finish it).
- Each screenshot schedule has an interval, a start offset, and an end offset.
  All three values use the selected unit: seconds, minutes, or frames.
- Click "+ Add schedule" to capture several schedules in the same run. Images
  are combined in timestamp order, and the same source frame is saved once.
- "Optimize new schedules automatically" is enabled by default: clicking +
  immediately applies the chosen optimization mode, including the starting
  offset. With a 4-second first schedule, + adds every 8 seconds starting at 2;
  clicking + again adds every 8 seconds starting at 6. Uncheck the option to
  choose values manually. The preference is remembered between runs.
- Example: Schedule 1 = every 4 seconds, start offset 0, end offset 0.
  Add Schedule 2 = every 8 seconds, start offset 2, end offset 0.
  The added schedule captures at 2, 10, 18, 26, ... seconds, between the original
  4-second screenshots. Both sets go into the same capture folder and ZIP.
- Start offset means the position of the first requested capture. End offset
  leaves the final part of the video uncaptured: 10 seconds means stop before
  the final 10 seconds. Use 0 for no trimming. Each schedule has its own offsets.
- "Optimize coverage" on an added schedule considers every earlier schedule.
  "Best spacing + interval" chooses an interval and starting offset that place
  new captures as far as possible from earlier schedules; with an earlier
  4-second schedule, it recommends every 8 seconds with a 2-second start offset.
  "Keep interval, adjust offset" keeps the interval you entered and chooses
  its best starting offset. For example, every 6 seconds becomes +1 second
  against an earlier 4-second schedule. The end offset is kept as entered.
- The optimizer improves temporal spacing. It cannot tell whether two images
  look alike. Decimal intervals and offsets are supported for time schedules;
  frame schedules require whole frame values. Seconds and minutes can be mixed
  in one run; frame schedules must be used together without time schedules.
- To add only new screenshots to an existing set, enter its original schedule
  and check "Already captured". Click + to add the automatically optimized
  second schedule. Reference
  schedules create no images, and exact timestamp overlaps with them are skipped.
  This uses the timing values you enter; it does not scan old screenshot folders.
- The preview below each row shows the first few requested capture positions.
  Screenshot estimates count the combined unique requests, excluding reference
  overlaps and each schedule's start/end trims. A source video has discrete
  frames, so requests may map to the same frame or to the next available frame;
  actual capture timestamps are recorded in timestamps.csv.
- Schedule settings and the FFmpeg worker setting are remembered between runs.
- "Generate screenshots" applies the current settings to the videos selected on
  Step 2.
- "Create screenshots with these settings for all completed videos" is an
  automatic mode. When enabled, each newly completed download is queued for
  screenshots using the settings active when that video becomes ready.
- Screenshot creation runs on its own worker queue, so one video can be generating
  screenshots while the download worker continues with later videos.
- The Screenshot Generation Stop button stops immediately: active FFmpeg screenshot
  processes are terminated and queued screenshot jobs are cancelled instead of
  waiting for the current video to finish.
- Downloaded source videos are always kept. Source videos are never embedded in
  the screenshot ZIP.
- All application buttons have hover tooltips.

Schedule offsets
----------------
- A blank Start offset or End offset counts as 0, so it no longer stops
  + Add schedule, Optimize coverage, or the estimates.
- Each schedule's Optimize coverage button is now greyed out while that
  schedule is marked Already captured, and available again when unmarked.
- Overlapping schedules never create duplicate screenshots: a time shared by
  several schedules is captured once, and if schedules ask for times closer
  together than the video's frames, each frame is saved once.
- A single schedule finer than the video's frame rate (e.g. every 0.01 s) also
  saves each source frame once instead of repeating frames. Each file is named
  after the first requested time that reached its frame; timestamps.csv also
  lists the frame's actual time.
- Estimates count those skipped duplicates out, so "Est. screenshots" matches
  what is saved (worked out from the video's average frame rate).

ZIP parts (optional)
--------------------
- Step 2 has a "ZIP output" box: "Save only as ZIP parts, each at most [500] [MB]".
  The unit can be MB, GB, or files (1 MB = 1,000,000 bytes). It is off by
  default, and the choice is remembered between runs.
- When it is on, each screenshot run is saved ONLY as ZIP parts; no unzipped
  copy of the folder is kept beside them:
    Captures/<schedule> - screenshots - Part 01.zip, Part 02.zip, ...
  Shared projects: <project> - screenshots - Part 01.zip, ... in the output folder.
- Files fill the parts in ascending name order, the order File Explorer shows
  (2 before 10). Part 01 starts with index.html, timestamps.csv and the other
  small files. Extracting every part into one folder recreates the complete
  screenshot folder exactly as a normal run would leave it.
- A size limit applies to the whole ZIP file, so no part is bigger than the
  limit. A single file bigger than the limit gets a part to itself (noted in the
  console window). A file-count limit counts every file in the part.
- Four parts are written at a time. Each part is read back and every file's
  CRC-32 is checked before it gets its final name. The unzipped folder is
  deleted only after ALL parts have passed.
- If zipping fails or you press Stop, that run's parts are removed and the
  unzipped folder is kept, so nothing is lost.
- While parts are saved, the status line shows parts done, data written, speed
  and elapsed time, then a file count while the unzipped copy is removed.
- With the option off nothing changes: each run keeps its folder plus one ZIP.
- The box also shows the expected output size for the videos selected in
  Step 2: the screenshot count times the size of a few sample screenshots from
  each video (taken a few seconds after a video is selected), plus the index
  files. With ZIP parts on it also gives about how many parts; with them off it
  counts both the screenshot folders and their ZIPs. After a video has had
  screenshots made, its real average screenshot size is used instead. Actual
  sizes vary with what is on screen.

AI Watch Pack — Step 3
----------------------
Claude and ChatGPT chats can't open a YouTube link and watch it. AI -> Watch Packs turns
each video into a pack they can read in an ordinary chat (web, desktop or phone):
the video's details (title, channel, date, link, chapters, description, YouTube's
"most replayed" moments) and its timestamped transcript, plus key frames picked
where the picture changes. No API keys, extensions or agent apps are needed.

Quick use:
  1. Step 1: paste links or a playlist (or load video files).
  2. AI -> Watch Packs: the videos are listed and selected; click "Make AI packs for
     selected". Videos not downloaded yet are downloaded first with the Step 1
     settings (720p or 1080p is plenty for packs and downloads faster).
  3. Upload:
     Claude  — drag the video's "for Claude" PDF into the chat and ask.
     ChatGPT — open the video's "for ChatGPT" folder, select every file in it and
               drag them in. With several "upload" folders, send each one as its
               own message, in order (ChatGPT takes up to 20 files per message).
     Close-up — every frame is also saved full size in "frames", named by its
               number and time (e.g. "012 - 00-03-45.jpg"); drag in the one the
               AI asks for.

Settings (remembered between runs):
- Detail: Transcript only (no download, no pictures, very fast) · Light · Standard
  (default) · Detailed. Light and Standard decode only the video's key pictures
  (encoders add one at most scene cuts and every few seconds), so even long
  videos take seconds to a few minutes. Detailed checks the picture every second
  (every 2 s for videos over an hour) and is slower. A recording whose key
  pictures are too far apart is checked picture by picture automatically.
- A frame is kept when the picture changed since the last kept frame (including a
  change in just one area, like new text or a pop-up), and at least every 2 min
  (Light), 45 s (Standard) or 15 s (Detailed). Near-identical frames and black
  or white flashes are skipped. Each video has a frame budget (about 2.5, 6 or
  15 per minute at most) so a pack stays a sensible size for a chat; on very
  long or very busy videos that spaces frames further apart, and the pack's guide
  states the real longest gap.
- Captions: Original language (the creator's subtitles first, then YouTube's
  automatic captions in the video's own language) or English (machine-translated
  by YouTube when needed). Local files use a same-name .srt/.vtt file next to the
  video or subtitles stored inside it. Videos without captions get frames only;
  the pack says so.
- Make: Claude PDF / ChatGPT images + transcript / Full-size frames — untick what
  you don't use.
- "Make packs automatically for every video that finishes downloading in Step 1"
  works like Step 2's automatic screenshots.

What is in a pack (Output folder\AI Packs\<title> [id]):
- "<title> - for Claude.pdf": page 1 has the details and a short guide for the
  AI; then storyboard pages with up to 4 frames (6 for very long videos), each
  labelled with its number and the time it is on screen, beside what is said in
  those minutes. Claude reads both the pictures and the text of a PDF. A PDF has
  at most 40 pages; longer videos are split into "part 1 of 2" and so on. Frames
  link to that moment of the YouTube video.
- "for ChatGPT": "00 - transcript and guide.txt" (details, guide, full
  transcript, which frames are on which sheet) and frame sheets of 6, 12 or 20
  labelled frames. ChatGPT Plus/Pro ignores pictures inside PDFs, which is why it
  gets images. Over 19 sheets go into "for ChatGPT - upload 1 of N" folders.
  ChatGPT allows about 80 uploaded files every 3 hours, so a typical pack (about
  5-15 files) fits several videos per 3 hours; for big batches Claude, with one
  PDF per video, is quicker.
- "frames": every chosen frame, full size (up to 2560 px on the long side).
- Transcript only: one "<title> - transcript (for Claude or ChatGPT).txt".
A pack is never overwritten: making it again creates "<title> [id] (2)".
Double-click a finished row in AI -> Watch Packs to open its pack folder.

Find on Screen — Step 4
-----------------------
For long videos such as full game walkthroughs: find every moment a piece of
text is shown (a skill's description when the player hovers over it, an item,
a menu, a line of dialogue) without watching anything, and get full-size
screenshots and the text. The program reads all the text shown in each video
once, on this PC (free and offline; no AI account, API key or upload). After
that, searching every video read so far takes about a second, however many
hours they hold.

Quick use:
  1. Add the videos: links or a playlist in Step 1, or "Load Video(s)…" on
     Step 4 for video files you already have (also listed in Steps 2 and 3,
     like videos loaded in Step 2; "Remove Loaded" takes them off the list).
  2. Step 4: select them, type what to look for (one search per line; paste a
     whole list of skill names to look for all of them at once) and click
     "Find and save". It reads the videos that aren't read yet (videos not
     downloaded yet are downloaded first with the Step 1 settings; leave it
     running, overnight for many long videos), then saves the best 3 different
     results for each line by itself: full-size screenshots, results.txt and
     the "for Claude" PDF. All results still appear in the list.
  3. Claude  — drag the "for Claude" PDF into the chat (one page per result: the
               screenshot and the text read from it) and ask it to write it up.
     ChatGPT — drag results.txt and the screenshots you need into the chat (up
               to 20 files per message).
Step by step instead: "Read on-screen text for selected", then Search (instant
once read). Click a result to see its picture (yellow: the text box it is in;
red: the words found) and all the text read on that screen. "Save selected
results" or "Save all results" saves them ("Stop saving" keeps what is saved
so far).

Searching:
- Capital letters, accents and punctuation don't matter, and words are matched
  from their start: "Vantage" finds "Vantage" and "Vantage+", not "Advantage".
- The same text in the same place within a few seconds is one moment, and with
  "One row per text (combine repeats)" (the default) the same text shown many
  times is one row that lists every time it was shown.
- Help and description boxes come first and plain lists (like a list of skill
  names) last, so a skill's description is usually the first row.
- A search that ends in a number matches that number exactly: "Lv 1" does not
  find "Lv 12".
- "Also match similar spellings" also finds words the text reader got a letter
  or two wrong (words of 5 letters or fewer are still matched exactly).
- Every video read so far into this Output folder is searched, including ones
  read in earlier sessions and videos still being read (the parts finished so
  far).

Settings (remembered between runs):
- "Look at the picture": every 0.5 s (default) catches anything shown for half
  a second or more; every 0.25 s also catches very quick moments; every 1 s is
  fastest. Text shown for less than the chosen time can be missed. While the
  whole picture moves (scrolling, cutscenes, battle scenes) text is looked for
  every 1.5 s (every 0.75 s with the 0.25 s setting) until it settles.
- "Use the graphics card when it is faster": the graphics card (any DirectX 12
  card on Windows) is tested for decoding the video and for finding text, and
  used only where it gives the same result and is clearly faster. The line
  under the progress bar says what is used.
- "Read automatically every video as soon as it is ready (from Step 1, or
  loaded here)": each video downloaded or loaded in Step 1, or loaded with
  Step 4's Load Video(s), is read as soon as it is ready. Videos loaded in
  Step 2 for screenshots are not.

Reading time, stopping and resuming:
- Each video is read once. The time depends on the PC and the video: the
  progress line shows the speed (for example "4× real time" means an hour of
  video takes 15 minutes) and the time left. Try one video first to see what
  your PC does. Reading keeps the processor busy, so other work on the PC is
  slower meanwhile.
- Videos are read in 10-minute pieces and each finished piece is saved at once.
  Stop keeps every finished piece (the piece being read is read again next
  time); clicking Read again continues where it stopped. A video that has been
  read completely is skipped (choosing a shorter "Look at the picture" time
  reads it again at that setting).
- While it is reading or saving, the program closes only after Stop (or Stop
  saving).
- Screenshots are taken from the video files, so keep them. If you move a
  video, add it again from its new place: it shows as read and is not read
  again. A renamed video is read again.

What is saved (Output folder\Find on Screen):
- Index\<title> [code]: what was read from each video (much smaller than the
  video). Searching uses it, so keep it.
- Results\<search> - <date time>: "screenshots" (full-size PNG files named by
  number, search, video and time), results.txt (each result's time, a link to
  that moment for YouTube videos, the text with the words, every other time it
  was shown and the rest of the text on that screen) and "<search> - for
  Claude.pdf" (its pictures are smaller copies, so each PDF stays under
  Claude's 30 MB upload limit; more than 90 results, or about 24 MB, go into
  parts). problems.txt lists anything that could not be saved.
- Videos added with Step 4's Load Video(s) also get a small "<title> [code]"
  folder in the Output folder, like videos loaded in Steps 1 and 2 (the video
  itself is not copied).
- Text for AI\<date time> - <n> videos: "Save on-screen text for AI" writes
  everything read from the selected videos (or all of them, if none is
  selected) as "<title> - on-screen text.txt" files, one line per screen with
  its time. Add them to a Claude Project (or a ChatGPT project) to ask what a
  search can't, like "which settings control the brightness?", then search for the text it
  names here to get the screenshot.
- reading log.txt: what happened while reading (choices made, problems).

Limits:
- The text is read from the pictures automatically. Unusual names can be
  misread now and then; the screenshot always shows the real text, and
  "Also match similar spellings" finds most misread names.
- Very small text in low-resolution video (480p or less) and decorative fonts
  are read less reliably; 720p or higher is best.
- Text in English and other Latin-alphabet languages, Chinese and Japanese is
  read; Korean is not.
- Find on Screen needs 64-bit Windows on an Intel or AMD processor (most PCs;
  not Windows on ARM). If the text reader cannot be installed or started, the
  status line says why (for example, Microsoft's Visual C++ Redistributable,
  which most PCs already have, is needed).

Screenshot estimates and ETA
----------------------------
- Scan metadata is used before download whenever possible, so screenshot counts
  can be calculated for the whole queue without waiting for every source video to
  finish downloading.
- Step 2 shows both a queue-wide estimate and an estimate for the currently
  selected ready videos.
- During screenshot generation, the ETA is recalculated live from observed
  progress.
- _app/performance_history.json records aggregate throughput for different
  combinations of screenshot unit/interval, worker setting, and resolution.
  Future runs use the closest saved profile to provide an immediate pre-run ETA.
  Until at least one comparable run has completed, the UI says that ETA is still
  calibrating instead of inventing a machine-specific speed.
- Adding an offset or another schedule reuses comparable timing history for
  its ETA. Estimates use the distinct screenshot count and the covered video
  duration, so reference-only schedules and start/end trims are included.

Output layout
-------------
(With "Save only as ZIP parts" on, only the ZIP parts described above are kept.)

Separate video folders:
- Each video keeps its own output folder.
- Every screenshot run gets a new Captures subfolder and a new screenshot ZIP.

One shared project folder:
- A screenshot run combines the selected videos into one new project folder and
  one ZIP.
- Shared projects contain a combined HTML index, timestamps.csv, sources.txt,
  project.json, source references, and screenshots.
- Source videos remain outside the ZIP.

Screenshot progress
-------------------
- Capture progress is reported in small batches, for example
  "5 of 1000 screenshots generated".
- ZIP packaging has its own progress stage after capture.
- The live ETA continues updating through the overall capture/package progress.
- Offset and combined-schedule runs record native frame timestamps separately
  from FFmpeg's console output. Timestamp recovery uses the images already
  created, without decoding the video again.
- If image/timestamp validation still fails, the error includes both counts
  and the location of a diagnostic file in that capture folder.

Runtime
-------
The portable package includes its own tools. It skips the source launcher's
dependency installation and daily update. Use a new release to update them.
These setup notes describe the source distribution.
- yt-dlp and FFmpeg support are kept in the program's private environment.
- Pillow and fpdf2 (pictures and PDFs for Step 3) are installed there too, plus the
  optional uharfbuzz (correct Arabic, Hebrew, Indic and Thai text in the PDF). They
  are installed separately from yt-dlp, so they can never hold back its update; if
  they are missing when a pack is made, the program installs them once by itself.
- The Step 4 text reader (RapidOCR 3.10.0 with its built-in PP-OCR models, on ONNX
  Runtime; the DirectML build on Windows, so the graphics card can help) is
  installed there once and then kept as it is, separately from yt-dlp. If it is
  missing or damaged when Step 4 reads, the program installs or repairs it by
  itself.
- Deno/EJS support is retained for current YouTube extraction compatibility.
- Ambient yt-dlp config files and third-party yt-dlp plugins are ignored so they
  cannot unexpectedly alter downloads.
- The discontinued local image model and AI-only packages remain removed.

QUICK TUNNEL AUTO-RECONNECT
Reload VSC Connection Autofill (1.3.0) after this update. Connect each provider
once, then expand Auto-reconnect in the extension and enable ChatGPT and/or Claude.
Approve the optional site access. Keep this browser profile and VSC running.
After a new tunnel address, the helper can replace only the VSC connector whose
old endpoint matches, submit the new connector, and approve its verified VSC flow.
Other connectors and existing conversation tabs are not operated.

If the old endpoint is hidden, accounts changed, controls are unrecognized, or
a login/challenge blocks setup, it stops for manual review. It never reports
success from a button click alone: VSC must observe the provider token exchange.
Stop with the helper checkboxes or VSC's Stop automatic reconnect button.
Revoke access also disables reconnect. Stable/local connections are unchanged.
