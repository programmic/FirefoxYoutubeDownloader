# Firefox YouTube Downloader

A local YouTube download service with a Firefox extension, a persistent SQLite
queue, and an FFmpeg post-processing pipeline. The extension sends video URLs
to the service running on the same computer; yt-dlp downloads them and FFmpeg
produces the final media file.

## Contents

- [What it does](#what-it-does)
- [Requirements](#requirements)
- [Installation and first run](#installation-and-first-run)
- [Firefox extension](#firefox-extension)
- [Command-line operations](#command-line-operations)
- [Download and encoding behavior](#download-and-encoding-behavior)
- [Configuration reference](#configuration-reference)
- [SQLite database and title migration](#sqlite-database-and-title-migration)
- [Local API and security](#local-api-and-security)
- [Troubleshooting](#troubleshooting)
- [Tests](#tests)

## What it does

The application has three main parts:

1. **Firefox extension ([`extension/`](./extension/))**: sends the active YouTube video, all
   open YouTube video tabs, or a selected set of tabs to the local service. It
   also adds a **Smart Download** item to supported YouTube video menus.
2. **FastAPI application ([`app_nano.py`](./app_nano.py))**: validates and queues video URLs,
   restores queued work after a restart, and exposes the local HTTP and
   WebSocket endpoints used by the extension.
3. **Download worker ([`server/download_worker.py`](./server/download_worker.py))**: fetches metadata, runs
   yt-dlp, then uses FFmpeg/FFprobe to cut, encode, and move completed files
   into the library.

The queue is persistent, but the live queue and browser selection handoff are
in memory. On server startup, queued entries are restored from SQLite and
entries left in the `downloading` state are returned to `queued`. A pending
multi-tab selection is not persisted and is lost if the server exits before
the selection is submitted.

### Firefox controls

- **Toolbar button**: queues supported YouTube video tabs.
- **Popup - Download Current**: queues the active YouTube video tab.
- **Popup - Download All**: queues supported YouTube video tabs in open tabs.
- **Popup - Download Specific**: opens a selector for open YouTube watch tabs.
- **YouTube video menu - Smart Download**: queues the video represented by
  that menu item.
- **Popup - Settings**: opens the desktop settings window for SponsorBlock.

The queue worker waits up to 10 seconds for an extension WebSocket connection
when the server starts, then continues even if no extension connects. A
desktop session is required for the selector and settings windows.

## Requirements

- Python 3.11 or newer (`tomllib` is used to read TOML configuration).
- The Python packages in [`requirements.txt`](./requirements.txt).
- yt-dlp (installed by the Python requirements).
- FFmpeg and FFprobe. The FFmpeg build must include the encoder selected in
  configuration: `libx264`, `libx265`, and/or `libsvtav1`, plus `libopus`.
- Node.js is recommended for yt-dlp's YouTube JavaScript challenge support.
  The worker configures yt-dlp's `ejs:github` remote component when a valid
  JavaScript runtime path is configured.
- Firefox with the extension installed, if browser controls or browser-cookie
  extraction are wanted.

## Installation and first run

1. Create and activate a Python virtual environment if desired.
2. Install dependencies from the project root:

   ```sh
   python -m pip install -r requirements.txt
   ```

3. Make sure [`server/data/config.toml`](./server/data/config.toml) exists. The application reads it at
   startup and does not generate it automatically. If you need a minimal
   starting file, create `server/data/config.toml` with:

   ```toml
   [server]
   host = "127.0.0.1"
   port = 8765

   [downloads]
   output_dir = "downloads"
   output_template = "%(title).150B.%(ext)s"
   database_file = "downloads.db"
   ```

   TOML section names are only organizational: the application flattens the
   sections and reads the keys. Use the [configuration reference](#configuration-reference)
   to add optional settings.

4. Set `output_dir` to a writable directory. An absolute path is recommended;
   a relative output path is relative to the process's current working
   directory.
5. Install FFmpeg and FFprobe, and configure their executable paths as
   described under [Authentication and external tools](#authentication-and-external-tools). Configure Node.js if
   yt-dlp reports that JavaScript challenge support is unavailable.
6. Start the API server and download worker:

   ```sh
   python app_nano.py
   ```

   The default host and port are `127.0.0.1:8765`. Keep this process running
   while using the browser extension.
7. To process the existing database queue without starting the API server:

   ```sh
   python app_nano.py --no-server
   ```

The SQLite database path is controlled by `database_file`. Relative database
paths are resolved from the project root, not from the shell's current
directory.

## Firefox extension

The extension source and its packaging script are in [`extension/`](./extension/).
For local development, Firefox can load the source as a temporary add-on:

1. Open `about:debugging#/runtime/this-firefox` in Firefox.
2. Choose **Load Temporary Add-on**.
3. Select [`extension/manifest.json`](./extension/manifest.json).

A temporary add-on must be loaded again after Firefox restarts. To create a
versioned `.xpi` package, run:

```sh
python extension/build-xpi.py
```

The packaging script [updates the version in `extension/manifest.json`](./extension/manifest.json) and
creates the next `extension_v1-1-N.xpi` file; review the version change before
building.

The extension currently targets `http://127.0.0.1:8765` and
`ws://127.0.0.1:8765/ws`. If the service host or port is changed, update the
extension's endpoints as well.

## Command-line operations

Run `python app_nano.py --help` for the options supported by the current
checkout. These operations run and exit instead of starting the API server,
unless noted otherwise.

| Command | Behavior |
| --- | --- |
| `python app_nano.py` | Start the API server and background queue worker. |
| `python app_nano.py --no-server` | Rebuild and process the persisted queue without starting the API or waiting for the extension. |
| `python app_nano.py --queue` | Print the current queue and cached titles, then wait for Enter before exiting. |
| `python app_nano.py --queue fetch` | Fetch and cache missing titles, print the queue, then wait for Enter. |
| `python app_nano.py --get_titles` or `-gt` | Fetch and display titles for all queued videos, then exit. |
| `python app_nano.py --edit_queue` or `-eq` | Open the interactive queue editor. |
| `python app_nano.py --remove_old` | Move files older than `remove_old_age_seconds` into an `old` subdirectory under the output directory. |
| `python app_nano.py --remove_old 2d12h` | Use a one-off age threshold. Durations accept `d`, `h`, `m`, and `s`, or an integer number of seconds. |
| `python app_nano.py --db_list_failed` | List database entries that are not marked completed/downloaded. |
| `python app_nano.py --mark_successful_from_db` | Ask yt-dlp to mark successful database entries as watched. |
| `python app_nano.py --shutdown_on_idle 30` | Ask for confirmation, then shut down after the configured number of minutes with an idle device and queue. Intended for Windows. |
| `python app_nano.py --skip_existings` | Force `skip_existing` on for this run, regardless of configuration. |
| `python app_nano.py --overwrite_existing` | Force `skip_existing` off and `overwrite_existing` on for this run. |
| `python app_nano.py --no_override_existing` | Force `overwrite_existing` off for this run; colliding names receive a numeric suffix. |

The queue editor accepts these commands:

```text
remove <url-or-index>
move <url-or-index> <new-index>
exit
```

Queue indices start at zero. Removing an item asks for confirmation. Moving an
item updates its persisted queue order. `--queue fetch` and `--get_titles`
fetch titles; a normal `--queue` display only uses names already in the cache.
The three existing-file CLI switches are mutually exclusive where their
actions conflict: `--skip_existings` cannot be combined with
`--overwrite_existing`, and `--overwrite_existing` cannot be combined with
`--no_override_existing`. `--overwrite_existing` explicitly overrides a
configured `skip_existing = true`; `--no_override_existing` changes only the
overwrite behavior and leaves the configured skip policy in effect.

## Download and encoding behavior

### URL and queue handling

- Supported YouTube video URLs are normalized to a canonical watch URL. Video
  IDs are used to de-duplicate equivalent watch, short, Shorts, and live URLs.
- Unsupported URLs are rejected. A URL already downloading or completed is
  not added a second time. A failed or interrupted entry can be queued again.
- The database queue is restored when the server starts. The worker uses a
  shared concurrency limit and claims each database item so it is not
  processed twice by the queue worker and the run-all command.
- If the configured maximum concurrent count is less than one or invalid, the
  worker uses one concurrent download.
- `download_timeout = 0` means no per-video timeout. A nonzero value applies
  separately to each video.

### yt-dlp download

- yt-dlp downloads into an output-local `.staging` directory. A finished
  post-processed file is moved into the output directory; existing library
  files are not overwritten (a numeric suffix is added when needed).
- Source formats are selected up to `max_resolution`, preferring SDR video
  where available. If yt-dlp reports that the requested format is unavailable,
  the worker retries with a relaxed format selector.
- For yt-dlp failures classified as post-processing failures, the worker retries
  once with thumbnail and subtitle embedding disabled.
- Browser cookies, a cookies file, and the configured JavaScript runtime are
  shared between title fetching and video downloads.
- The output template uses yt-dlp's output-template syntax.

### FFmpeg post-processing

The worker analyzes the downloaded file with FFprobe and creates a final MKV
file. It can:

- Cut SponsorBlock segments marked in the download's chapter metadata.
- Rebuild and retime retained chapters and subtitle cues after cuts.
- Cap the output frame rate with `max_video_fps`.
- Encode video with AV1, HEVC, or H.264 and encode audio as Opus.
- Normalize audio to a configured loudness target.
- Preserve metadata and cover art, and embed configured subtitles and chapters.
- Adjust the output filename and title-related metadata to remove emoji
  characters.

The encoder uses `video_crf` as the preferred quality level. Lower CRF values
generally mean higher quality and larger files; `max_crf` is the worst quality
the size-management search is allowed to use.

When `avoid_size_increase` is enabled, the worker encodes short samples from
different points in the video, estimates full-file size at candidate CRF
values, and selects a candidate. It then performs a full encode with live size
projection. If the real output exceeds the allowed size, the result is used to
calibrate a corrective encode, up to `max_encode_attempts`. An encode that is
projected to be far too large can be stopped early. The accepted size allowance
is based on the source size after accounting for removed segments, plus the
configured base and elapsed-encode tolerances.

If no acceptable result can be produced, `on_size_fail` controls the outcome:

- `keep_source`: retain the source-quality download rather than fail the item.
- `fail`: fail the download.
- `encode_anyway`: accept an oversized encode at the configured CRF ceiling.

With `crf_search_only = true`, sample search results are printed but no full
encode is run; the download is kept. If size avoidance is disabled, the worker
encodes once at `video_crf` without sample search or size-based corrective
attempts.

## Configuration reference

Configuration is read from [`server/data/config.toml`](./server/data/config.toml). TOML keys are
case-sensitive; use the names below exactly. The file groups keys under
sections, but section names do not affect the flattened application settings.
The values in a local config file control that installation. Restart the server
after changing TOML settings; the SponsorBlock settings window is the exception
and saves those settings to the running server.

### Server and local access

| Key | Meaning |
| --- | --- |
| `host` | Bind address for the API server. `127.0.0.1` keeps it on loopback. |
| `port` | API and WebSocket port. The extension currently expects `8765`. |
| `allowed_origins` | Optional list of additional HTTP origins allowed by the request guard. Browser-extension origins are accepted by the application. |
| `API_TOKEN` | Optional environment variable in the project-root `.env` file. If set, HTTP clients must send it as `X-API-Token`. The current extension does not send this header; leave it unset when using the extension unless you update the client. |

The server checks request hosts and browser origins to limit cross-site access
to the local service. Binding to a non-loopback address exposes the service to
other machines on that network; do so only if that is intended and access is
properly controlled.

### Logging and progress

| Key | Meaning |
| --- | --- |
| `show_config_on_startup` | Print loaded configuration at startup. |
| `progress` | Show yt-dlp's progress output. |
| `ytdlp_verbal` | Enable verbose yt-dlp output. |
| `simple_progress` | Reduce terminal progress output. |
| `print_command` | Print the yt-dlp command for debugging. Avoid enabling this in environments where command arguments should not be logged. |
| `stats_interval` | Seconds between persistent FFmpeg status lines during a full encode; `0` disables these lines. |

### Queue and file cleanup

| Key | Meaning |
| --- | --- |
| `download_timeout` | Per-video timeout in seconds; `0` disables the timeout. |
| `max_concurrent_downloads` | Maximum concurrent video downloads. Values below one are treated as one. |
| `remove_old_age_seconds` | Default age threshold used by `--remove_old`; `0` disables moving old files. Accept seconds or a duration such as `2d12h`. |

### Authentication and external tools

| Key | Meaning |
| --- | --- |
| `cookies_from_browser` | If true, ask yt-dlp to read cookies from the configured browser profile. If false, authentication can instead use `cookies_file`. |
| `browser_name` | Browser name passed to yt-dlp when reading browser cookies (for example, `firefox`). |
| `cookies_file` | Optional path to an exported yt-dlp cookies file. Relative paths are resolved from the project root. Only set this to a file that exists and is readable by the downloader. |
| `ffmpeg_loc` | FFmpeg executable path; empty/unset can use PATH. |
| `ffprobe_loc` | FFprobe executable path; empty/unset can use PATH. |
| `js_runtime_loc` | JavaScript runtime path for yt-dlp. |

An external-tool setting can use `.env/VARIABLE_NAME` to resolve a path from
the project-root `.env` file, for example:

```toml
ffmpeg_loc = ".env/FFMPEG"
ffprobe_loc = ".env/FFPROBE"
js_runtime_loc = ".env/JSRUNTIME"
```

The corresponding `.env` file can contain local executable paths:

```dotenv
FFMPEG=C:/tools/ffmpeg/bin/ffmpeg.exe
FFPROBE=C:/tools/ffmpeg/bin/ffprobe.exe
JSRUNTIME=C:/Program Files/nodejs/node.exe
```

Do not commit `.env` files, exported cookies, or browser-profile data.

### Video selection and encoding

| Key | Meaning |
| --- | --- |
| `max_resolution` | Maximum source height. Accepts a height such as `1080`, a `1080p` value, or a resolution such as `1920x1080`. |
| `max_video_fps` | Maximum frame rate of the processed output. A nonpositive value leaves the source frame rate uncapped. |
| `video_codec` | `av1`, `hevc`, or `h264`. The selected encoder must be available in the configured FFmpeg build. |
| `video_pixel_format` | Currently supported values are `yuv420p` (8-bit) and `yuv420p10le` (10-bit). |
| `video_crf` | Preferred CRF. Lower values generally produce higher quality and larger files. |
| `max_crf` | Hard upper CRF ceiling for size-management retries. A value below `video_crf` is raised to `video_crf`. |
| `video_preset` | Encoder speed/quality preset (`ultrafast` through `placebo`), or a numeric preset from 1 to 10. AV1 maps the name to the SVT-AV1 preset scale. |
| `ffmpeg_threads` | FFmpeg thread limit; `0` lets FFmpeg choose. |

### Output-size management

| Key | Meaning |
| --- | --- |
| `avoid_size_increase` | Enables sample search, live output-size projection, and corrective encodes. When false, the worker encodes once at `video_crf`. |
| `on_size_fail` | `keep_source`, `fail`, or `encode_anyway`; see [FFmpeg post-processing](#ffmpeg-post-processing). |
| `base_size_tolerance` | Base permitted increase over the cut-adjusted source size, expressed as a percentage. |
| `size_tolerance_per_30m` | Additional permitted percentage for each 30 minutes of full-encode time. |
| `size_tolerance_max` | Maximum time-based addition to the base tolerance, expressed as a percentage. |
| `crf_search_only` | Run the sample search and print its results without a full encode. |
| `crf_search_samples` | Number of sample clips used in CRF search. `0` skips sampling. |
| `crf_search_seconds` | Duration of each sample clip in seconds. |
| `max_encode_attempts` | Maximum number of full encode attempts, including the first attempt. |

### Audio, subtitles, metadata, and SponsorBlock

| Key | Meaning |
| --- | --- |
| `audio_bitrate` | Opus audio bitrate, for example `96k`. |
| `normalize_audio` | Loudness target in LUFS. Valid targets are `-30` through `-5`; remove the setting to disable normalization. |
| `sponsorblock_enabled` | Ask yt-dlp to mark selected SponsorBlock segments and remove them during FFmpeg processing. |
| `sponsorblock_categories` | Categories to remove: `sponsor`, `selfpromo`, `interaction`, `intro`, `outro`, `preview`, `filler`, or `music_offtopic`. |
| `embed_chapters` | Embed chapter metadata in the output. SponsorBlock also uses marked chapters to locate cut segments. |
| `embed_metadata` | Pass metadata through to the final output. |
| `embed_thumbnail` | Ask yt-dlp to embed the downloaded thumbnail. |
| `write_subtitles` | Ask yt-dlp to download, convert to SRT, and embed available subtitles for the requested languages. Embedded subtitle cues are retimed when video segments are cut. |
| `subtitle_languages` | yt-dlp language codes to request when subtitle writing is enabled, for example `["en", "de"]`. |
| `mark_watched` | After a successful download, ask yt-dlp to mark the video as watched. |

### Output and browser behavior

| Key | Meaning |
| --- | --- |
| `output_dir` | Destination directory. Use a writable path; absolute paths avoid current-working-directory surprises. |
| `output_template` | yt-dlp output naming template. The current example is `%(title).150B.%(ext)s`. |
| `database_file` | SQLite file used for the queue, download state, file paths, and cached titles. Relative paths are project-root-relative. |
| `skip_existing` | If true, skip a video when the database already records an existing output file for its URL. This check happens before title fetching, downloading, and FFmpeg processing. |
| `overwrite_existing` | If true, replace a colliding final output filename. If false, keep the existing file and add a numeric suffix to the new output name. |
| `title_remove_emojis` | Remove emoji characters from output filenames and selected title-related metadata. |
| `close_tab_on_success` | Master switch for tab closing. |
| `close_tab_on` | `enqueue`, `download`, or `both`. Closing requires a connected extension; `download` closes only after a successful download. |

### Settings present but not currently applied

Some older settings may remain in local TOML files or in
[`server/configschema.json`](./server/configschema.json), but are not read by the current download pipeline:

- `compress`: downloads are post-processed regardless of this value.
- `merge_final`: the current worker always creates a single final MKV file.
- `embed_subtitles`: `write_subtitles` controls subtitle download and embedding.
- `sb_force_keyframe_at_cut`: the current cut pipeline does not read this key.

Changing these keys does not currently change runtime behavior.

The settings window exposed by the extension edits only
`sponsorblock_enabled` and `sponsorblock_categories`. Other options must be
changed in the TOML file and take effect after restarting the server.

## SQLite database and title migration

`database_file` stores both queue bookkeeping and title cache data:

- `videos`: URL, status, insertion time, output path, and queue position.
- `video_names`: title keyed by the normalized YouTube video ID (or the
  stripped input for non-YouTube lookup keys).
- `database_migrations`: records one-time imports.

The database is created if it does not exist. Existing `videos` tables are
updated to add missing `filepath` and `queue_position` columns. Queue ordering,
completed-file paths, and statuses survive restarts.

If `server/data/name_databank.json` is present and the database has not already
recorded the legacy-title import, the application imports its string titles
into `video_names`. Existing SQLite title rows win on conflicts. The import
marker is stored in the database, so removing or changing the JSON later does
not trigger another import. The JSON is not deleted automatically.

The server rebuilds its in-memory queue from rows marked `queued` at startup.
Rows left as `downloading` by a stopped process are reset to `queued`. Removing
an item from the queue marks it `removed`; it does not erase its database row.

The main video statuses are:

| Status | Meaning |
| --- | --- |
| `queued` | Waiting for a worker. |
| `downloading` | Claimed by a worker. If the process stops, it is reset to `queued` on startup. |
| `completed` | Download and post-processing finished; the output path is recorded. |
| `failed` | The worker failed or the per-video timeout elapsed. The item can be queued again. |
| `removed` | Removed from the active queue; its history remains in SQLite. |

Older databases may contain the successful status `downloaded`; it is still
recognized alongside `completed`.

Back up the SQLite file before manually editing it or changing `database_file`.
The database uses SQLite WAL mode while the application is running; stop the
server before copying the database and any associated `-wal`/`-shm` files.

## Local API and security

The Firefox extension uses these local interfaces:

- `POST /enqueue` to queue a video URL.
- `POST /command` for extension commands such as starting all queued downloads
  or opening the video selector.
- `GET` and `POST /select/{signal}` for the temporary selection workflow.
- `GET /settings` and `POST /settings/update` for SponsorBlock preferences.
- `GET /debug/db` for a basic queue snapshot.
- WebSocket `/ws` for extension connection status and tab commands.

For example, a local client can enqueue one video with:

```python
import json
import urllib.request

payload = {"url": "https://www.youtube.com/watch?v=abcdefghijk"}
request = urllib.request.Request(
    "http://127.0.0.1:8765/enqueue",
    data=json.dumps(payload).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request) as response:
    print(response.read().decode("utf-8"))
```

This example assumes `API_TOKEN` is unset. The request can also use
`{"urls": ["url1", "url2"]}` to queue multiple videos immediately. A
single-URL response has a `status` of `queued`, `already_exists`, or `rejected`.
`/enqueue` normalizes and validates every supplied URL before adding it.

To show a chooser instead of immediately queueing a group of URLs, a client can
send both `urls` and a unique `signal` to `/enqueue`, then issue
`{"cmd": "!SELECT <signal>"}` to `/command`. The server launches the desktop
selector; the selection is submitted to `/select/{signal}`. This workflow is
temporary, requires a desktop session, and is not retained across server
restarts.

The server defaults to loopback (`127.0.0.1`) on port `8765`. The application
checks the HTTP Host and Origin and optionally checks `API_TOKEN` from `.env`.
If `API_TOKEN` is configured, HTTP clients must send it in the
`X-API-Token` header. The current extension does not send that header, so token
protection requires updating the extension client as well.

Changing the server port or host alone is not sufficient: the extension's
HTTP and WebSocket addresses are currently hard-coded in
[`extension/background.js`](./extension/background.js) and
[`extension/popup.js`](./extension/popup.js).

## Troubleshooting

### The application cannot start

- Confirm [`server/data/config.toml`](./server/data/config.toml) exists and is valid TOML.
- Confirm it defines `host`, `port`, `output_dir`, `output_template`, and
  `database_file`.
- Check that the configured database directory and output directory are
  writable.

### The extension cannot reach the server

- Start `python app_nano.py` and check that it is listening on
  `127.0.0.1:8765`.
- Confirm the extension is enabled and its HTTP/WebSocket addresses match the
  configured service address. The extension currently assumes the default
  address.
- If `API_TOKEN` is set, the extension needs to be updated to send the token.

### yt-dlp cannot access a video

- Check the browser-cookie settings or the exported cookies-file path. Browser
  cookie extraction must run under a user account that can access that
  browser profile.
- Check that the configured Node.js runtime exists if yt-dlp reports a
  JavaScript challenge or signature problem.
- Set `ytdlp_verbal` temporarily for more yt-dlp details.
- The downloader accepts supported YouTube video URLs, not arbitrary websites
  or playlist URLs.

### FFmpeg or post-processing fails

- Verify that both `ffmpeg` and `ffprobe` resolve to the intended binaries.
- Verify the FFmpeg build includes the encoder for `video_codec` and the
  Opus audio encoder.
- Check the configured frame rate, pixel format, CRF ceiling, and output
  directory.
- Use `crf_search_only = true` to inspect sample-size estimates without
  performing a full encode, or temporarily disable `avoid_size_increase` to
  run a single encode at `video_crf`.
- If the size limit cannot be met, choose the intended `on_size_fail` behavior.

### The selector or settings window does not appear

These features launch desktop GUI processes and require a graphical desktop
session. They are not available in a headless server session.

## Tests

Run the standard-library unittest suite from the project root:

```sh
python -m unittest discover -s tests -v
```
