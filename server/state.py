import asyncio, uuid
from .config import CONFIG as config

# Queue will be created on application startup so it's bound to the running event loop
queue = None

# In-memory mapping for pending "selection" payloads sent by the extension.
# Key: signal string (e.g. "SELECT_..."), Value: list of urls
pending_selections = {}

# Running event loop reference (set on app startup) so other threads can schedule
# safe calls into the asyncio loop (e.g. enqueueing items from a Tk GUI thread).
loop = None

# Heartbeat flag to pause heartbeat during certain tasks (e.g. fetching video titles in the selector) to reduce noise in logs.
heartbeat = True

# Number of downloads currently being processed by queue workers.
active_downloads = 0

def _resolve_close_tab_mode(settings: dict) -> str:
    mode = settings.get("close_tab_on")
    if settings.get("close_tab_on_success") and mode in ("enqueue", "download", "both"):
        return mode
    return "none"


CLOSE_TAB_MODE = _resolve_close_tab_mode(config)



extension_clients = set()
extension_clients_lock = asyncio.Lock()
extension_connected_event = asyncio.Event()

pending_extension_commands = {}


def reset_extension_connection_event():
    global extension_connected_event
    extension_connected_event = asyncio.Event()


async def register_extension(websocket):
    async with extension_clients_lock:
        extension_clients.add(websocket)
        extension_connected_event.set()


async def wait_for_extension(timeout: float = 10) -> bool:
    try:
        await asyncio.wait_for(extension_connected_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return False
    return True


async def unregister_extension(websocket):
    async with extension_clients_lock:
        extension_clients.discard(websocket)

    # Fail pending commands associated with this connection
    for command_id, pending in list(pending_extension_commands.items()):
        if pending["websocket"] is websocket:
            if not pending["future"].done():
                pending["future"].set_result({
                    "success": False,
                    "error": "Extension disconnected"
                })


async def send_extension_command(message, timeout=10):
    async with extension_clients_lock:
        clients = list(extension_clients)

    if not clients:
        return {
            "success": False,
            "error": "No extension connected"
        }

    websocket = next(iter(clients))

    command_id = str(uuid.uuid4())
    future = asyncio.get_running_loop().create_future()

    pending_extension_commands[command_id] = {
        "future": future,
        "websocket": websocket
    }

    try:
        await websocket.send_json({
            **message,
            "commandId": command_id
        })

        return await asyncio.wait_for(future, timeout=timeout)

    except asyncio.TimeoutError:
        return {
            "success": False,
            "error": "Extension command timed out"
        }

    except Exception as e:
        return {
            "success": False,
            "error": str(e)
        }

    finally:
        pending_extension_commands.pop(command_id, None)