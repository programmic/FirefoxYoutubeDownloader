
const SERVER = (typeof browser !== 'undefined' && browser.runtime && browser.runtime.getURL)
    ? 'http://127.0.0.1:8765'
    : 'http://127.0.0.1:8765';

const SERVER_URL = `${SERVER}/enqueue`;

const WS_URL = 'ws://127.0.0.1:8765/ws';

let socket = null;
let reconnectDelay = 1000;


// ============================================================
// WEBSOCKET CONNECTION
// ============================================================

function connectWebSocket() {
    if (socket &&
        (socket.readyState === WebSocket.OPEN ||
            socket.readyState === WebSocket.CONNECTING)) {
        return;
    }

    console.log('Connecting to local server...');

    socket = new WebSocket(WS_URL);

    socket.onopen = () => {
        console.log('Connected to local server');
        reconnectDelay = 1000;
    };

    socket.onmessage = async (event) => {
        let message;

        try {
            message = JSON.parse(event.data);
        } catch (err) {
            console.error('Invalid server message:', event.data);
            return;
        }

        console.log('Server command received:', message);

        // Prepare response
        const response = {
            action: 'commandResult',
            commandId: message.commandId,
            success: false,
            result: null,
            error: null
        };

        try {
            switch (message.action) {

                case 'closeTab':
                    await closeTab(message);
                    response.success = true;
                    response.result = 'Tab closed successfully';
                    break;

                case 'closeAllYoutubeTabs':
                    const count = await closeAllYoutubeTabs();
                    response.success = true;
                    response.result = `${count} YouTube tabs closed`;
                    break;

                case 'ping':
                    response.success = true;
                    response.result = 'pong';
                    break;

                default:
                    throw new Error('Unknown command: ' + message.action);
            }

        } catch (err) {
            response.success = false;
            response.error = err.message || String(err);

            console.error('Failed to execute server command:', err);
        }

        // Send acknowledgement to server
        if (socket && socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify(response));
        } else {
            console.error('Cannot send command result: WebSocket disconnected');
        }
    };

    socket.onerror = (err) => {
        console.error('WebSocket error:', err);
    };

    socket.onclose = () => {
        console.log(`WebSocket disconnected. Reconnecting in ${reconnectDelay}ms`);

        setTimeout(connectWebSocket, reconnectDelay);

        reconnectDelay = Math.min(reconnectDelay * 2, 30000);
    };
}


// ============================================================
// BROWSER COMMANDS
// ============================================================


// Close a specific tab
async function closeTab(message) {
    let tab = null;

    if (message.tabId !== undefined) {
        try {
            tab = await browser.tabs.get(message.tabId);
        } catch (err) {
            throw new Error(`Tab not found: ${message.tabId}`);
        }

    } else if (message.url) {
        const tabs = await browser.tabs.query({
            url: message.url
        });

        tab = tabs[0];
    }

    if (!tab) {
        throw new Error('No matching tab found');
    }

    // Safety check: only close YouTube video tabs
    if (!isYoutubeVideoUrl(tab.url)) {
        throw new Error('Refusing to close non-YouTube tab');
    }

    await browser.tabs.remove(tab.id);

    console.log('Closed YouTube tab:', tab.id);

    return true;
}


// Close all YouTube video tabs
async function closeAllYoutubeTabs() {
    const tabs = await browser.tabs.query({});

    const ids = tabs
        .filter(tab => isYoutubeVideoUrl(tab.url))
        .map(tab => tab.id);

    if (ids.length > 0) {
        await browser.tabs.remove(ids);
    }

    console.log(`Closed ${ids.length} YouTube tabs`);

    return ids.length;
}


// Start WebSocket connection
connectWebSocket();


// ============================================================
// HTTP COMMUNICATION WITH LOCAL SERVER
// ============================================================

async function send(endpoint, data) {
    try {
        const res = await fetch(`${SERVER}/${endpoint}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data),
        });

        let json = null;

        try {
            json = await res.json();
        } catch (e) {
            // Ignore invalid JSON response
        }

        return {
            ok: res.ok,
            status: res.status,
            json
        };

    } catch (err) {
        console.error('Network error to server:', err);

        return {
            ok: false,
            error: String(err)
        };
    }
}


// ============================================================
// YOUTUBE TAB HELPERS
// ============================================================

async function getYoutubeTabs() {
    const tabs = await browser.tabs.query({
        url: "*://*.youtube.com/*"
    });

    return tabs;
}


function isYoutubeVideoUrl(url) {
    if (!url) return false;

    try {
        const parsed = new URL(url);
        const pathname = parsed.pathname || '';
        const host = parsed.hostname.toLowerCase();

        return (
            (host === 'youtube.com' ||
                host === 'www.youtube.com' ||
                host === 'm.youtube.com') &&
            (pathname === '/watch' ||
                pathname.startsWith('/watch/') ||
                pathname.startsWith('/shorts/') ||
                pathname.startsWith('/live/'))
        ) || (host === 'youtu.be' && pathname.length > 1);

    } catch (err) {
        return false;
    }
}


// ============================================================
// DOWNLOAD FUNCTIONS
// ============================================================

async function downloadCurrent() {
    // Prefer the active tab in the current window
    const activeTabs = await browser.tabs.query({
        active: true,
        currentWindow: true
    });

    const tab = activeTabs[0];

    if (!tab || !tab.url || !isYoutubeVideoUrl(tab.url)) {
        return {
            message: "Current tab is not a YouTube video"
        };
    }

    const res = await send('enqueue', { url: tab.url });

    if (!res.ok) {
        return {
            message: 'Failed to enqueue: ' + (res.error || res.status)
        };
    }

    return {
        message: 'Current video queued'
    };
}


async function downloadAll() {
    const tabs = await getYoutubeTabs();

    let count = 0;

    for (const tab of tabs) {
        if (!isYoutubeVideoUrl(tab.url))
            continue;

        const res = await send('enqueue', { url: tab.url });

        if (res.ok) count++;
    }

    return {
        count
    };
}


async function downloadUrl(url) {
    if (!isYoutubeVideoUrl(url)) {
        return {
            message: "Invalid YouTube video URL"
        };
    }

    const res = await send("enqueue", { url });

    if (!res.ok) {
        return {
            message: "Failed to enqueue: " +
                (res.error || res.status)
        };
    }

    return {
        message: "Video queued successfully"
    };
}


async function enqueueTab(tab) {
    try {
        const res = await fetch(SERVER_URL, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: tab.url }),
        });

        return res.ok;

    } catch (err) {
        console.error("Failed to enqueue tab:", tab.url, err);
        return false;
    }
}


async function enqueueAllTabs() {
    console.log("BUTTON CLICKED");

    await fetch(`${SERVER}/log`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: 'BUTTON CLICKED' })
    });

    const tabs = await browser.tabs.query({});

    console.log("TABS FOUND:", tabs.length);

    let count = 0;

    for (const tab of tabs) {
        if (!tab.url) continue;
        if (!isYoutubeVideoUrl(tab.url)) continue;

        const res = await fetch(`${SERVER}/enqueue`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: tab.url })
        });

        if (res.ok) count++;
    }

    await fetch(`${SERVER}/log`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            text: `All found tabs (${count}) enqueued, starting to download...`
        })
    });
}


async function downloadSpecific() {
    // Gather all YouTube video URLs
    const tabs = await browser.tabs.query({});

    const urls = [];

    for (const tab of tabs) {
        if (!tab.url) continue;
        if (!tab.url.includes("youtube.com/watch")) continue;

        urls.push(tab.url);
    }

    if (urls.length === 0) {
        return {
            message: "No YouTube video tabs found"
        };
    }

    // Create unique signal identifier
    const signal = `SELECT_${Date.now()}`;

    // Send URLs as a single payload
    await fetch(`${SERVER}/enqueue`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ urls, signal })
    });

    // Send selection command
    await fetch(`${SERVER}/command`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cmd: `!SELECT ${signal}` })
    });

    return {
        count: urls.length,
        signal
    };
}


// ============================================================
// POPUP MESSAGE HANDLER
// ============================================================

browser.runtime.onMessage.addListener((message, sender) => {

    if (!message || !message.action) {
        return Promise.resolve({ error: 'no_action' });
    }

    switch (message.action) {

        case 'downloadAll':
            return downloadAll();

        case 'downloadCurrent':
            return downloadCurrent();

        case 'downloadSpecific':
            return downloadSpecific();

        case 'downloadUrl':
            return downloadUrl(message.url);

        default:
            return Promise.resolve({ error: 'unknown_action' });
    }
});


// ============================================================
// BROWSER ACTION HANDLER
// ============================================================

// Prefer action.onClicked (MV3), fall back to browserAction (MV2)

if (browser.action && browser.action.onClicked) {
    try {
        browser.action.onClicked.addListener(enqueueAllTabs);
    } catch (e) {
        console.warn('Failed to register action.onClicked:', e);
    }

} else if (browser.browserAction && browser.browserAction.onClicked) {
    try {
        browser.browserAction.onClicked.addListener(enqueueAllTabs);
    } catch (e) {
        console.warn('Failed to register browserAction.onClicked:', e);
    }
}
