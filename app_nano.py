import asyncio
import copy
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi import WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import sys
import subprocess
import tempfile
import json
import argparse
import ctypes
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import signal
import sys
import hmac
import uuid

import server.state as state
import server.download_worker
import server.queue_manager as queue_manager
from server.terminal import install_terminal_output
from server.database import Database
from server.select import _fetch_titles_in_parallel
from server.config import CONFIG, API_TOKEN
from server.state import (
    register_extension,
    send_extension_command,
    unregister_extension,
    pending_extension_commands
)

install_terminal_output()

db = Database()
shutdown_on_idle_minutes = None
shutdown_monitor_task = None
worker_task = None

MARKER_UVICORN  = f"{'[UVICORN]':<15}"
MARKER_WEB_S    = f"{'[EXTENSION]':<15}"
class SuppressUvicornOutputFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        
        if "WebSocket /ws" in message:
            print(f"{MARKER_UVICORN} {message}")
            return False
            
        suppressed_phrases = (
            "connection open",
            "connection closed",
            "POST /enqueue HTTP/1.1",
        )
        if any(phrase in message for phrase in suppressed_phrases):
            return False
            
        return True



def _get_uvicorn_log_config():
    from uvicorn.config import LOGGING_CONFIG

    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["filters"] = {
        "suppress_accepted_websocket": {
            "()": SuppressUvicornOutputFilter,
        }
    }
    log_config["handlers"]["default"]["filters"] = [
        "suppress_accepted_websocket"
    ]
    return log_config

class CmdRequest(BaseModel):
    cmd: str

def _shutdown_handler(signum, frame):
    print("\n[SHUTDOWN] Received signal, cleaning up...")
    if shutdown_monitor_task or worker_task:
        # Cancel gracefully
        pass
    sys.exit(0)

def _queue_has_url(queue, url: str) -> bool:
    try:
        queued_items = getattr(queue, "_queue", None)
        if queued_items is None:
            return False
        return any(item == url for item in queued_items)
    except Exception:
        return False


async def _enqueue_url(url: str):
    # validates + normalises (watch?v=X&list=... -> watch?v=X); rejects anything that isn't a YouTube video (S2)
    clean_url = server.download_worker._normalize_url(url) if isinstance(url, str) else None
    if clean_url is None:
        print(f"[ENQUEUE] Rejected URL: {url!r}")
        return {"status": "rejected", "url": url}
    url = clean_url

    queue = getattr(state, "queue", None)
    if queue is None:
        state.queue = asyncio.Queue()
        queue = state.queue

    existing_status = db.get_status(url)
    if existing_status == "downloading":
        return {"status": "already_exists", "url": url}
    if server.download_worker._should_skip_existing(url, db, CONFIG):
        if db.has_existing_file(url):
            db.update_status(url, "completed")
        return {"status": "already_exists", "url": url}
    if existing_status == "queued" and _queue_has_url(queue, url):
        return {"status": "already_exists", "url": url}

    if existing_status is None:
        db.add_video(url, "queued")
    else:
        # failed / interrupted / output file deleted -> allow a retry (H2)
        db.update_status(url, "queued")

    if not _queue_has_url(queue, url):
        try:
            queue.put_nowait(url)
        except Exception as e:
            print(f"Failed to put {url} on queue: {e}")

    if state.CLOSE_TAB_MODE in ("enqueue", "both"):
        # If the extension requested to close the tab after enqueueing, send a command back to it.
        print(await send_extension_command({"action": "closeTab", "url": url}))
    else:
        print(f"[ENQUEUE] Queued {url} - no closeTab command sent (CLOSE_TAB_MODE={state.CLOSE_TAB_MODE}, {type(state.CLOSE_TAB_MODE)})")

    return {"status": "queued", "url": url}

@asynccontextmanager
async def lifespan(app):
    global shutdown_monitor_task, worker_task
    # initialize queue and bind it to the running event loop so other threads
    # (e.g. the tkinter selection GUI) can schedule work onto it safely.
    if state.queue is None:
        state.queue = asyncio.Queue()
    # store running loop for thread-safe scheduling
    state.loop = asyncio.get_running_loop()
    state.reset_extension_connection_event()

    # The queue lives in memory, the DB doesn't: rebuild it after a restart/crash (H2)
    interrupted = db.reset_interrupted()
    restored = db.get_queued()
    for restored_url in restored:
        state.queue.put_nowait(restored_url)
    if restored:
        print(f"[SYSTEM]  Restored {len(restored)} queued video(s) from the database ({interrupted} were interrupted).")

    # start the background queue worker (will run indefinitely)
    try:
        worker_task = asyncio.create_task(queue_manager.worker(state.queue))
    except Exception as e:
        print("Failed to start queue worker:", e)

    if shutdown_on_idle_minutes is not None:
        shutdown_monitor_task = asyncio.create_task(_shutdown_when_idle())

    print(f"[SYSTEM]  Listening on Port {CONFIG.get('port')}")
    try:
        yield
    finally:
        for task in (shutdown_monitor_task, worker_task):
            if task is not None:
                task.cancel()
        tasks = [task for task in (shutdown_monitor_task, worker_task) if task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(lifespan=lifespan)

_ALLOWED_ORIGIN_PREFIXES = ("moz-extension://", "chrome-extension://")

@app.middleware("http")
async def local_access_guard(request: Request, call_next):
    """Any website you visit can still *send* requests to 127.0.0.1, so check who is asking.
    - Host check blocks DNS-rebinding.
    - Origin check blocks other websites (browsers always send Origin on cross-site POSTs);
      curl/urllib/the local GUIs send none and pass.
    - Optional shared secret (API_TOKEN in .env)."""
    allowed_hosts = {"127.0.0.1", "localhost", str(CONFIG.get("host", "127.0.0.1"))}
    if request.url.hostname not in allowed_hosts:
        return JSONResponse(status_code=403, content={"detail": "Bad Host header"})

    origin = request.headers.get("origin")
    if origin and not origin.startswith(_ALLOWED_ORIGIN_PREFIXES) and origin not in CONFIG.get("allowed_origins", []):
        return JSONResponse(status_code=403, content={"detail": "Origin not allowed"})

    if API_TOKEN:
        supplied = request.headers.get("x-api-token", "")
        if not hmac.compare_digest(supplied.encode(), API_TOKEN.encode()):
            return JSONResponse(status_code=401, content={"detail": "Missing or wrong token"})

    return await call_next(request)

def _system_idle_seconds():
    if sys.platform != "win32":
        return 0.0

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        raise OSError("GetLastInputInfo failed")
    tick_count = ctypes.windll.kernel32.GetTickCount()
    return max(0.0, (tick_count - info.dwTime) / 1000.0)

def parse_age_string(age_str) -> int:
    """Convert a duration like 2d12h or a number of seconds to seconds.

    Args:
        age_str (str): A duration using d, h, m, and s units, or seconds as an integer.

    Raises:
        ValueError: If the age string is invalid.

    Returns:
        int: The age in seconds.
    """
    import re
    pattern = r'(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?'
    age_str = age_str.strip()
    if age_str.isdigit():
        return int(age_str)

    match = re.fullmatch(pattern, age_str)
    if not match or not any(part is not None for part in match.groups()):
        raise ValueError(f"Invalid age string: {age_str}")
    days, hours, minutes, seconds = (int(x) if x else 0 for x in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds

def move_old_files(age_threshold_seconds="default"):
    """Move files older than the age threshold (in seconds) to target_dir/old."""

    if age_threshold_seconds == "default":
        age_threshold_seconds = CONFIG.get("remove_old_age_seconds", 30 * 24 * 60 * 60)
    elif isinstance(age_threshold_seconds, str):
        age_threshold_seconds = parse_age_string(age_threshold_seconds)

    if age_threshold_seconds <= 0:
        print("[SYSTEM] --remove_old is disabled (age threshold <= 0).")
        return

    source_dir = CONFIG.get("output_dir", ".")

    old_dir = Path(source_dir) / "old"
    old_dir.mkdir(exist_ok=True)

    now = time.time()
    threshold_seconds = age_threshold_seconds

    moved_count = 0
    for file_path in Path(source_dir).iterdir():
        if file_path.is_file():
            file_age = now - file_path.stat().st_mtime
            if file_age > threshold_seconds:
                new_path = old_dir / file_path.name
                try:
                    print(f"[SYSTEM] Moving {file_path} to {new_path}")
                    file_path.rename(new_path)
                    moved_count += 1
                except Exception as e:
                    print(f"[SYSTEM] Failed to move {file_path} to {new_path}: {e}")

    print(f"[SYSTEM] Moved {moved_count} old file(s) to {old_dir}.")


async def _shutdown_when_idle():
    idle_seconds = shutdown_on_idle_minutes * 60
    empty_since = None
    while True:
        await asyncio.sleep(5)
        if state.queue is None or state.queue.qsize() != 0 or state.active_downloads:
            empty_since = None
            continue

        now = time.monotonic()
        if empty_since is None:
            empty_since = now
        if now - empty_since < idle_seconds:
            continue
        try:
            device_idle = _system_idle_seconds()
        except OSError as exc:
            print(f"[SYSTEM] Unable to determine device idle time: {exc}")
            return
        if device_idle < idle_seconds:
            continue

        print("[SYSTEM] Queue and device idle; shutting down the computer.")
        subprocess.run(["shutdown", "/s", "/t", "0"], check=False)
        return

def _try_get_title(url: str, fetch: bool = False) -> str | None:
    """Return the cached title, optionally fetching and caching a missing title."""
    try:
        return server.download_worker._get_or_fetch_title(url, fetch=fetch)
    except (AttributeError, OSError, TypeError, ValueError) as e:
        print(f"[SYSTEM] Error occurred while trying to get title: {e}")
        return None

def _queue_get_titles():
    """Fetch titles for all entries in the queue."""
    from server.select import _fetch_titles_in_parallel

    queued = db.get_queued()
    if not queued:
        print("[SYSTEM] Queue is empty.")
        return

    print(f"[SYSTEM] Fetching titles for {len(queued)} queued items:")
    titles = _fetch_titles_in_parallel(
        queued,
        title_fetcher=lambda url: _try_get_title(url, fetch=True),
    )
    for url, title in zip(queued, titles):
        print(f" - {url}: {title if title else 'Title not found'}")

def _list_not_done_entries():
    """Get all database entries that are not marked as done and print them."""
    not_done = db.get_not_done()
    if not not_done:
        print("No entries found that are not marked as done.")
        return
    print(f"Entries not marked as done ({len(not_done)}):")
    get_titles = []
    for entry in not_done:
        if len(entry) == 43:
            get_titles.append(entry)
    if get_titles:
        print("\nFetching titles for entries not marked as done:")

        titles = _fetch_titles_in_parallel(
            get_titles,
            title_fetcher=lambda url: _try_get_title(url, fetch=True),
        )
        for url, title in zip(get_titles, titles):
            status = db.get_status(url)
            print(
                f" - {url.removeprefix('https://www.youtube.com/watch?v=')}: "
                f"{status:>10} {title if title else 'Title not found'}"
            )

def _reenqueue_not_done_entries():
    """Displays all database entries that are not marked as done asks for user input for which entries to re-enqueue.
    Accepts:
    - Single index (e.g., 3)
    - Comma-separated indices (e.g., 1,3,5)
    - Range of indices (e.g., 2-4)
    - Video Title (e.g., "My Video Title")
    - url (e.g., "https://www.youtube.com/watch?v=VIDEO_ID")
    -url extension (e.g., "VIDEO_ID")
    - "all" to re-enqueue all entries
    """
    not_done = db.get_not_done()
    if not not_done:
        print("[SYSTEM] No entries found that are not marked as done.")
        return

    print(f"[SYSTEM] Entries not marked as done ({len(not_done)}):")
    titles = _fetch_titles_in_parallel(
        not_done,
        title_fetcher=lambda url: _try_get_title(url, fetch=True),
    )
    for idx, (url, title) in enumerate(zip(not_done, titles)):
        status = db.get_status(url)
        print(
            f"{str(idx):>3}: {url.removeprefix('https://www.youtube.com/watch?v=')}: "
            f"{status:>10} {title if title else 'Title not found'}"
        )

    user_input = input(
        "\nEnter indices (comma-separated), ranges (e.g., 1-3), titles, URLs, or 'all' to re-enqueue: "
    ).strip()

    if user_input.lower() == "all":
        urls_to_reenqueue = not_done
    elif user_input == "":
        print("[SYSTEM] No input provided; no entries will be re-enqueued.")
        return
    elif user_input.lower() == "failed":
        urls_to_reenqueue = [
            url for url in not_done if db.get_status(url) == "failed"
        ]
    elif user_input.lower() == "removed":
        urls_to_reenqueue = [
            url for url in not_done if db.get_status(url) == "removed"
        ]
    elif user_input.lower() == "timeout":
        urls_to_reenqueue = [
            url for url in not_done if db.get_status(url) == "timeout"
        ]
    elif user_input.lower() == "error":
        urls_to_reenqueue = [
            url for url in not_done if db.get_status(url) == "error"
        ]
    else:
        urls_to_reenqueue = set()
        parts = [p.strip() for p in user_input.split(",") if p.strip()]
        for part in parts:
            part = part.strip()
            if "-" in part:
                try:
                    start, end = map(int, part.split("-"))
                    urls_to_reenqueue.update(not_done[start:end + 1])
                except (ValueError, IndexError):
                    print(f"[SYSTEM] Invalid range: {part}")
            elif part.isdigit():
                try:
                    index = int(part)
                    urls_to_reenqueue.add(not_done[index])
                except IndexError:
                    print(f"[SYSTEM] Invalid index: {part}")
            else:
                # Match by title or URL
                matched_urls = [
                    url for url, title in zip(not_done, titles)
                    if (title is not None and part.lower() in title.lower())
                    or part in url
                ]
                if matched_urls:
                    urls_to_reenqueue.update(matched_urls)
                else:
                    print(f"[SYSTEM] No match found for: {part}")

    for url in urls_to_reenqueue:
        asyncio.run(_enqueue_url(url))

def _edit_queue():
    """Accept a few simple commands to edit the queue.
    Currently accepted commands:
    - remove <url / index>: Remove a URL from the queue by its URL or index.
    - move <url / index> <new_index>: Move a URL to a new position in the queue.
    - add <url>: Add a new URL to the queue.
    - exit: Exit the queue editor.
    """
    curr_queue = db.get_queued()
    if not curr_queue:
        print("[SYSTEM] Queue is empty.")
        return
    
    while True:
        print("\nCurrent queue:")
        for idx, url in enumerate(curr_queue):
            title = _try_get_title(url, fetch=False)
            print(f"{str(idx):>3}: {url.removeprefix('https://www.youtube.com/watch?v=')} - {title if title else '?'}")
        
        command = input("\nEnter command (remove <url/index>, move <url/index> <new_index>, add <url>, exit): ").strip()
        if command.lower() == "exit":
            break
        
        parts = command.split()
        if len(parts) < 2:
            print("[SYSTEM] Invalid command. Please provide a valid command.")
            continue
        
        action = parts[0].lower()
        target = parts[1]
        
        if action == "remove":
            url_to_remove = None
            try:
                index = int(target)
                if 0 <= index < len(curr_queue):
                    url_to_remove = curr_queue[index]
                else:
                    print("[SYSTEM] Invalid index.")
            except ValueError:
                if target in curr_queue:
                    url_to_remove = target
                else:
                    print("[SYSTEM] URL not found in the queue.")

            if url_to_remove is not None:
                confirmation = input(
                    f"[SYSTEM] Remove {url_to_remove.removeprefix('https://www.youtube.com/watch?v=')} - {_try_get_title(url_to_remove, fetch=False)} from the queue? [y/N]: "
                ).strip().lower()
                if confirmation in ("y", "yes"):
                    db.remove_from_queue(url_to_remove)
                    curr_queue.remove(url_to_remove)
                    print(f"[SYSTEM] Removed {url_to_remove} from the queue.")
                else:
                    print("[SYSTEM] Removal cancelled.")
        
        elif action == "move" and len(parts) == 3:
            try:
                index = int(target)
                new_index = int(parts[2])
                if 0 <= index < len(curr_queue) and 0 <= new_index < len(curr_queue):
                    url_to_move = curr_queue.pop(index)
                    curr_queue.insert(new_index, url_to_move)
                    db.update_queue_order(curr_queue)
                    print(f"[SYSTEM] Moved {url_to_move} to position {new_index}.")
                else:
                    print("[SYSTEM] Invalid index or new index.")
            except ValueError:
                print("[SYSTEM] Invalid indices provided.")
        
        elif action == "add":
            url_to_add = target
            if url_to_add in curr_queue:
                print("[SYSTEM] URL already in the queue.")
            else:
                db.add_video(url_to_add, "queued")
                curr_queue.append(url_to_add)
                print(f"[SYSTEM] Added {url_to_add} to the queue.")
        
        else:
            print("[SYSTEM] Unknown command.")

def _parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--shutdown_on_idle",
        type=float,
        metavar="MINUTES",
        help="ask for confirmation, then shut down when the device and download queue are idle",
    )
    parser.add_argument(
        "-q",
        "--queue",
        action="store_true",
        help="display a short overview of the current queue and exit. if used with the fetch sideword, every title not pre-stored in the database will be fetched and cached, then the queue will be displayed and the program will exit.",
    )
    parser.add_argument(
        "queue_mode",
        nargs="?",
        choices=["fetch"],
        default=None,
        help=argparse.SUPPRESS,
    )
    
    parser.add_argument(
        "--remove_old",
        nargs="?",
        const="default",
        default=None,
        help="Move old downloaded files into the `old` subdirectory. Optionally specify a threshold in seconds or as a duration (e.g. 172800 or 2d12h).",
    )

    parser.add_argument(
        "--db_list_failed",
        action="store_true",
        help="List all failed database entries and exit.",
    )
    
    parser.add_argument(
        "--mark_successful_from_db",
        action="store_true",
        help="YTDLP-mark all successful entries from the database as watched and exit.",
    )
    
    parser.add_argument(
        "--edit_queue",
        "-eq",
        action="store_true",
        help="Edit the download queue and exit.",
    )
    
    parser.add_argument(
        "--get_titles",
        "-gt",
        action="store_true",
        help="Fetch and display titles for all entries in the queue and exit.",
    )
    
    parser.add_argument(
        "--db_not_done",
        action="store_true",
        help="List all database entries that are not marked as done and exit.",
    )
    
    parser.add_argument(
        "--reenqueue_not_done",
        action="store_true",
        help="Re-enqueue database entries that are not marked as done and exit.",
    )
    
    parser.add_argument(
        "--no-server",
        action="store_true",
        help="Do not start the FastAPI server. Only download queued videos, then exit.",
    )
    parser.add_argument(
        "--skip_existings",
        action="store_true",
        help="Skip videos with an existing database-recorded output file, overriding skip_existing in config.",
    )
    parser.add_argument(
        "--overwrite_existing",
        action="store_true",
        help="Reprocess existing videos and overwrite matching output files, overriding skip_existing and overwrite_existing in config.",
    )
    parser.add_argument(
        "--no_override_existing",
        action="store_true",
        help="Do not overwrite matching output files; append a numeric suffix instead, overriding overwrite_existing in config.",
    )

    args = parser.parse_args(argv)
    if args.shutdown_on_idle is not None and args.shutdown_on_idle <= 0:
        parser.error("--shutdown_on_idle must be greater than zero")
    if args.skip_existings and args.overwrite_existing:
        parser.error("--skip_existings and --overwrite_existing cannot be used together")
    if args.overwrite_existing and args.no_override_existing:
        parser.error("--overwrite_existing and --no_override_existing cannot be used together")

    args.queue_fetch = args.queue_mode == "fetch"
    if args.get_titles and args.queue:
        _queue_get_titles()
        sys.exit(0)

    if args.queue:
        # display queue and exit
        try:
            queued = db.get_queued()
            print(f"Current queue ({len(queued)} items):")
            for url in queued:
                title = _try_get_title(url, fetch=args.queue_fetch)
                print(" -", str(url).replace("https://www.youtube.com/watch?v=", "") + ":", title if title else "")
            # wait for any input to allow the user to read the queue before the console closes
            input("Press Enter to exit...")
        except Exception as e:
            print("Failed to retrieve queue:", e)
        sys.exit(0)

    if args.remove_old is not None:
        try:
            move_old_files(age_threshold_seconds=args.remove_old)
        except Exception as e:
            print("Failed to remove old files:", e)
        sys.exit(0)

    if args.db_list_failed:
        _list_failed_entries()
        sys.exit()
    
    if args.mark_successful_from_db:
        _mark_successful_entries_watched()
        sys.exit()

    if args.edit_queue:
        _edit_queue()
        sys.exit()

    if args.get_titles:
        _queue_get_titles()
        sys.exit()

    if args.db_not_done:
        _list_not_done_entries()
        sys.exit()

    if args.reenqueue_not_done:
        _reenqueue_not_done_entries()
        sys.exit()

    return args


def _apply_existing_cli_options(args):
    if args.skip_existings:
        CONFIG["skip_existing"] = True
    elif args.overwrite_existing:
        CONFIG["skip_existing"] = False
        CONFIG["overwrite_existing"] = True

    if args.no_override_existing:
        CONFIG["overwrite_existing"] = False


async def _run_without_server():
    """Download the persisted queue without starting the FastAPI server."""
    db.reset_interrupted()
    queued = db.get_queued()
    if not queued:
        print("[SYSTEM] Queue is empty.")
        return

    queue = asyncio.Queue()
    state.queue = queue
    state.loop = asyncio.get_running_loop()
    for url in queued:
        queue.put_nowait(url)

    print(f"[SYSTEM] Downloading {len(queued)} queued video(s) without starting the server.")
    worker_task = asyncio.create_task(
        queue_manager.worker(queue, wait_for_extension=False)
    )
    join_task = asyncio.create_task(queue.join())
    try:
        done, _ = await asyncio.wait(
            (worker_task, join_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if worker_task in done:
            worker_task.result()
            if not join_task.done():
                raise RuntimeError("Download worker stopped before the queue was drained.")
        await join_task
    finally:
        join_task.cancel()
        worker_task.cancel()
        await asyncio.gather(join_task, worker_task, return_exceptions=True)

    print("[SYSTEM] Queued downloads finished.")


def _list_failed_entries():
    """Get all failed entries from the database and print them."""
    failed = db.get_failed()
    if not failed:
        print("No failed entries found.")
        return
    print(f"Failed entries ({len(failed)}):")
    get_titles = []
    for entry in failed:
        # print(f" - {entry.url}: {entry.error}")
        if len(entry) == 43:
            get_titles.append(entry)
    if get_titles:
        print("\nFetching titles for failed entries:")
        for url in get_titles:
            title = _try_get_title(url, fetch=True)
            print(f" - {url}: {title if title else 'Title not found'}")

def _mark_successful_entries_watched():
    """Mark all successful entries from the database as watched."""
    successful = db.get_successful()
    if not successful:
        print("No successful entries found.")
        return
    print(f"Marking {len(successful)} successful entries as watched:")
    auth_args = server.download_worker._build_ytdlp_auth_args(CONFIG)
    with ThreadPoolExecutor(max_workers=min(4, len(successful))) as executor:
        futures = {}
        for entry in successful:
            # print(entry)
            future = executor.submit(
                server.download_worker._ytdlp_mark_watched,
                entry,
                auth_args,
            )
            futures[future] = entry

        for future in as_completed(futures):
            entry = futures[future]
            future.result()
            print(f" - {entry} marked as watched.")


def _configure_shutdown_on_idle(argv=None):
    global shutdown_on_idle_minutes
    args = _parse_args(argv)
    if args.shutdown_on_idle is None:
        return
    answer = input(
        f"Shut down this PC after {args.shutdown_on_idle:g} minutes of device and queue idle time? [y/N] "
    ).strip().lower()
    if answer in {"y", "yes"}:
        shutdown_on_idle_minutes = args.shutdown_on_idle
        print("[SYSTEM] Shutdown-on-idle enabled.")
    else:
        print("[SYSTEM] Shutdown-on-idle disabled.")


@app.post("/enqueue")
async def enqueue(request: Request):
    # Log raw request for debugging 422 validation errors
    body_bytes = await request.body()
    try:
        body_text = body_bytes.decode(errors="replace")
    except Exception:
        body_text = str(body_bytes)

    try:
        data = await request.json()
    except Exception as e:
        print("ENQUEUE: failed to parse JSON:", e)
        return JSONResponse(status_code=422, content={"detail": "Invalid JSON"})

    # Single-url enqueue (backwards-compatible)
    url = data.get("url")
    if url:
        return await _enqueue_url(url)

    # Bulk enqueue for immediate queueing (no selection)
    urls = data.get("urls")
    signal = data.get("signal")

    if urls and not signal:
        queued = 0
        for u in urls:
            if not isinstance(u, str):
                continue
            result = await _enqueue_url(u)
            if result.get("status") == "queued":
                queued += 1
        return {"status": "bulk_queued", "count": queued}

    # Bulk enqueue with signal -> store pending selection
    if urls and signal:
        if not isinstance(urls, list):
            return JSONResponse(status_code=422, content={"detail": "'urls' must be a list"})
        # store pending selection in memory
        state.pending_selections[signal] = urls
        # print(f"Stored selection signal {signal} with {len(urls)} urls")
        return {"status": "selection_received", "signal": signal, "count": len(urls), "select_url": f"/select/{signal}"}

    return JSONResponse(
        status_code=422,
        content={"detail": "Missing 'url' field or 'urls' payload"}
    )


@app.post("/log")
async def log(msg: dict):
    print("[EXTENSION]", msg.get("text"))
    return {"ok": True}


@app.post("/command")
async def command(request: Request):
    try:
        data = await request.json()
    except Exception as e:
        print(f"[COMMAND] Failed to parse JSON: {e}")
        return JSONResponse(status_code=422, content={"detail": "Invalid JSON"})
    cmd = data.get("cmd")
    if not isinstance(cmd, str):
        print(f"[COMMAND] Missing 'cmd' string. Received: {data} ({type(data)})")
        return JSONResponse(status_code=422, content={"detail": "Missing 'cmd' string"})

    if cmd == "!RUNALL":
        runall = getattr(server.download_worker, "runall", None)
        if asyncio.iscoroutinefunction(runall):
            asyncio.create_task(runall())
        else:
            loop = asyncio.get_running_loop()
            loop.run_in_executor(None, runall)
        return {"status": "runall_started"}

    if cmd.startswith("!SELECT "):
        # plugin requested selection API for a pending signal
        signal = cmd.split(" ", 1)[1].strip()
        if signal in state.pending_selections:
            select_url = f"/select/{signal}"
            urls = state.pending_selections.get(signal, [])

            # spawn a separate process to run the GUI selector to avoid Tkinter
            # thread issues inside the server process. We write a small JSON file
            # containing the signal and urls and invoke the CLI runner module.
            try:
                # The signal comes from the client and must never end up in a file name (S4): use a random one
                tmp = tempfile.NamedTemporaryFile(prefix=f"select_{uuid.uuid4().hex}_", suffix=".json", delete=False)
                tmp.write(json.dumps({"signal": signal, "urls": urls}).encode('utf-8'))
                tmp.flush()
                tmp.close()

                project_root = Path(__file__).resolve().parent
                select_cmd = [sys.executable, '-m', 'server.select_cli', tmp.name]
                subprocess.Popen(select_cmd, cwd=str(project_root))
            except Exception as e:
                print(f"[ERROR]   Failed to start selection runner for {signal!r}:", e)

            return {"status": "selection_ready", "signal": signal, "select_url": select_url}
        else:
            return JSONResponse(status_code=404, content={"detail": "Signal not found"})
    print(f"[COMMAND] Unknown command: {cmd}")
    return {"status": "unknown_command"}


@app.post("/settings/open")
async def open_settings():
    # spawn settings GUI in separate process
    try:
        project_root = Path(__file__).resolve().parent
        cmd = [sys.executable, '-m', 'server.settings_cli']
        subprocess.Popen(cmd, cwd=str(project_root))
        return {"status": "settings_started"}
    except Exception as e:
        print('Failed to start settings GUI:', e)
        return JSONResponse(status_code=500, content={"detail": str(e)})


@app.get("/settings")
async def get_settings():
    try:
        from server import config as cfg
        return {
            "sponsorblock_enabled": cfg.CONFIG.get("sponsorblock_enabled", False),
            "sponsorblock_categories": cfg.CONFIG.get("sponsorblock_categories", []),
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"detail": str(e)})


@app.post("/settings/update")
async def post_settings(request: Request):
    try:
        data = await request.json()
    except Exception as e:
        return JSONResponse(status_code=422, content={"detail": "Invalid JSON"})

    enabled = data.get("sponsorblock_enabled")
    categories = data.get("sponsorblock_categories")

    try:
        from server import config as cfg
        cfg.update_sponsorblock(bool(enabled), list(categories) if categories is not None else [])
        return {"status": "ok"}
    except Exception as e:
        print('Failed to update settings:', e)
        return JSONResponse(status_code=500, content={"detail": str(e)})


@app.get("/select/{signal}")
async def get_select(signal: str):
    urls = state.pending_selections.get(signal)
    if urls is None:
        return JSONResponse(status_code=404, content={"detail": "Signal not found"})
    return {"signal": signal, "count": len(urls), "urls": urls}


@app.post("/select/{signal}")
async def post_select(signal: str, request: Request):
    urls = state.pending_selections.get(signal)
    if urls is None:
        return JSONResponse(status_code=404, content={"detail": "Signal not found"})

    try:
        data = await request.json()
    except Exception as e:
        print("SELECT POST: failed to parse JSON:", e)
        return JSONResponse(status_code=422, content={"detail": "Invalid JSON"})

    selected = data.get("selected")  # can be list of indices or urls
    to_enqueue = []

    if selected is None:
        # default: enqueue all
        to_enqueue = urls
    else:
        if not isinstance(selected, list):
            return JSONResponse(status_code=422, content={"detail": "'selected' must be a list of indices or urls"})
        # if list of ints -> map indices
        if all(isinstance(x, int) for x in selected):
            for idx in selected:
                if 0 <= idx < len(urls):
                    to_enqueue.append(urls[idx])
        else:
            # assume list of url strings
            for u in selected:
                if isinstance(u, str):
                    to_enqueue.append(u)

    queued = 0
    for u in to_enqueue:
        result = await _enqueue_url(u)
        if result.get("status") == "queued":
            queued += 1

    # remove the pending selection after choosing
    state.pending_selections.pop(signal, None)

    return {"status": "enqueued", "count": queued}


@app.get("/debug/db")
async def debug_db():
    try:
        queued = db.get_queued()
    except Exception as e:
        return {"error": str(e)}
    return {"queued_count": len(queued), "items": queued}


@app.websocket("/ws")
async def extension_websocket(websocket: WebSocket):
    await websocket.accept()
    await register_extension(websocket)

    print(f"{MARKER_WEB_S}Extension connected")

    try:
        while True:
            message = await websocket.receive_json()

            if message.get("action") == "commandResult":
                command_id = message.get("commandId")

                pending = pending_extension_commands.get(command_id)

                if pending and pending["websocket"] is websocket:
                    future = pending["future"]

                    if not future.done():
                        future.set_result({
                            "success": message.get("success", False),
                            "result": message.get("result"),
                            "error": message.get("error")
                        })

            elif message.get("action") == "pong":
                print(f"{MARKER_WEB_S}Extension alive")

    except WebSocketDisconnect:
        print(f"{MARKER_WEB_S}Extension disconnected")

    finally:
        await unregister_extension(websocket)

if __name__ == "__main__":
    args = _parse_args()
    _apply_existing_cli_options(args)
    if args.no_server:
        asyncio.run(_run_without_server())
        sys.exit(0)
    _configure_shutdown_on_idle()
    signal.signal(signal.SIGINT, _shutdown_handler)
    signal.signal(signal.SIGTERM, _shutdown_handler)
    print("Starting the downloader server.")
    print("Use: python app_nano.py [--shutdown_on_idle MINUTES]")
    import uvicorn
    uvicorn.run(
        app,
        host=CONFIG["host"],
        port=CONFIG["port"],
        log_config=_get_uvicorn_log_config(),
    )