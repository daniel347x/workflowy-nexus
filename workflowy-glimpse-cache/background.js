/**
 * Workflowy GLIMPSE Cache - Background Service Worker
 *
 * Owns the WebSocket connection to the Python MCP server at ws://localhost:8765.
 *
 * Why a service worker (not a main-world WebSocket): Chrome's Private Network
 * Access policy and CSP behaviors increasingly restrict ws://localhost
 * connections from https:// pages. Service workers in extensions are not
 * subject to those restrictions — they connect to localhost without preflight.
 *
 * Architecture:
 *   PAGE CONTEXT (main world)    glimpse-cache-client.js
 *     ↕ window.postMessage
 *   ISOLATED WORLD               content-bridge.js
 *     ↕ chrome.runtime.sendMessage / chrome.tabs.sendMessage
 *   SERVICE WORKER               background.js (this file)
 *     ↕ ws://localhost:8765
 *   PYTHON MCP SERVER
 *
 * The bridge is transparent: whatever JSON envelope the page-context client
 * would have written to a direct WebSocket is forwarded unchanged through
 * the bridge to the Python server, and vice versa.
 */

'use strict';

// Import the shared hotkey catalog + helpers so the service worker can
// merge defaults with the user's stored overrides before broadcasting to
// the page client. Service workers use importScripts() for sync inclusion.
try {
  importScripts('hotkeys-shared.js');
} catch (e) {
  console.error('[GLIMPSE SW] Failed to importScripts hotkeys-shared.js:', e);
}

const WS_URL = 'ws://localhost:8765';
const RECONNECT_DELAY_MS = 3000;
const HOTKEY_STORAGE_KEY = 'hotkey_config';

let ws = null;
let reconnectTimer = null;
let isConnecting = false;

// Track which tab(s) the page-context client lives in. We only support one
// Workflowy tab at a time for the active GLIMPSE bridge; if there are
// multiple, we'll broadcast to all of them (cheap and safe — duplicates
// are filtered by the bridge sentinel on the receiving side).
const workflowyTabs = new Set();

function logSw(msg, ...rest) {
  // Service-worker logs appear in chrome://extensions/ → this extension →
  // "service worker" link → DevTools console.
  console.log(`[GLIMPSE SW] ${msg}`, ...rest);
}

/**
 * Broadcast a payload to every known Workflowy tab. Each tab's
 * content-bridge.js will forward it to its main-world client via
 * window.postMessage.
 */
async function broadcastToTabs(payload) {
  if (workflowyTabs.size === 0) {
    // No tabs registered — try discovery as a fallback.
    try {
      const tabs = await chrome.tabs.query({
        url: ['https://workflowy.com/*', 'https://*.workflowy.com/*'],
      });
      tabs.forEach((t) => workflowyTabs.add(t.id));
    } catch (e) {
      logSw('tab discovery failed', e);
    }
  }

  const deadTabs = [];
  for (const tabId of workflowyTabs) {
    try {
      await chrome.tabs.sendMessage(tabId, {
        __glimpse_bridge__: true,
        direction: 'sw-to-page',
        payload,
      });
    } catch (e) {
      // Tab closed or no listener — clean up.
      deadTabs.push(tabId);
    }
  }
  deadTabs.forEach((id) => workflowyTabs.delete(id));
}

function clearReconnectTimer() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

function scheduleReconnect() {
  clearReconnectTimer();
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket();
  }, RECONNECT_DELAY_MS);
}

function connectWebSocket() {
  if (isConnecting) return;
  if (ws && ws.readyState === WebSocket.OPEN) return;
  if (ws && ws.readyState === WebSocket.CONNECTING) return;

  isConnecting = true;
  logSw(`Connecting to ${WS_URL} ...`);

  try {
    ws = new WebSocket(WS_URL);
  } catch (e) {
    logSw('WebSocket construction threw:', e);
    isConnecting = false;
    scheduleReconnect();
    return;
  }

  ws.onopen = () => {
    isConnecting = false;
    clearReconnectTimer();
    logSw('✅ Connected to Python MCP server');
    broadcastToTabs({ type: 'bridge_event', event: 'open' });
  };

  ws.onmessage = (event) => {
    // Forward server → page transparently.
    broadcastToTabs({ type: 'ws_message', data: event.data });
  };

  ws.onerror = (event) => {
    logSw('WebSocket error', event);
    // Don't broadcast 'error' separately — onclose will follow and the page
    // logic only cares about open/close transitions.
  };

  ws.onclose = () => {
    isConnecting = false;
    logSw('⚠️ Disconnected from Python MCP server; will retry.');
    broadcastToTabs({ type: 'bridge_event', event: 'close' });
    ws = null;
    scheduleReconnect();
  };
}

/**
 * Send a payload from the page out to the Python server via the live
 * WebSocket. If the socket is not currently open, drop the message and
 * trigger a reconnect — the page-context client is responsible for
 * retrying based on its own state (it already polls bridge.readyState
 * before sending).
 */
function sendToServer(jsonString) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    try {
      ws.send(jsonString);
      return true;
    } catch (e) {
      logSw('ws.send threw', e);
      return false;
    }
  }
  // Not connected — make sure reconnect is in flight.
  if (!ws || ws.readyState === WebSocket.CLOSED) {
    connectWebSocket();
  }
  return false;
}

// ---------------------------------------------------------------------------
// Hotkey config storage helpers — read from chrome.storage.sync, merge with
// defaults (via GlimpseHotkeys.mergeHotkeyConfig from hotkeys-shared.js),
// broadcast changes to all open Workflowy tabs.
// ---------------------------------------------------------------------------
async function loadHotkeyConfig() {
  return new Promise((resolve) => {
    try {
      chrome.storage.sync.get([HOTKEY_STORAGE_KEY], (raw) => {
        const userConfig = (raw && raw[HOTKEY_STORAGE_KEY]) || {};
        try {
          if (self.GlimpseHotkeys && self.GlimpseHotkeys.mergeHotkeyConfig) {
            resolve(self.GlimpseHotkeys.mergeHotkeyConfig(userConfig));
            return;
          }
        } catch (e) {
          // Fall through to raw return.
        }
        resolve(userConfig);
      });
    } catch (e) {
      logSw('loadHotkeyConfig threw:', e);
      resolve({});
    }
  });
}

async function broadcastHotkeyConfig() {
  const merged = await loadHotkeyConfig();
  broadcastToTabs({ type: 'hotkey_config', config: merged });
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== 'sync') return;
  if (!changes[HOTKEY_STORAGE_KEY]) return;
  logSw('Hotkey config changed in storage; broadcasting to tabs.');
  broadcastHotkeyConfig();
});

// ---------------------------------------------------------------------------
// Message routing — chrome.runtime.onMessage handles requests from the
// isolated-world content-bridge.js (which itself proxies the page-context
// main-world client).
// ---------------------------------------------------------------------------
chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || message.__glimpse_bridge__ !== true) return false;

  if (sender && sender.tab && sender.tab.id != null) {
    workflowyTabs.add(sender.tab.id);
  }

  if (message.direction === 'page-to-sw') {
    if (message.kind === 'send') {
      const ok = sendToServer(message.payload);
      sendResponse({
        __glimpse_bridge__: true,
        ok,
        readyState: ws ? ws.readyState : WebSocket.CLOSED,
      });
      return true;
    }
    if (message.kind === 'query_state') {
      sendResponse({
        __glimpse_bridge__: true,
        readyState: ws ? ws.readyState : WebSocket.CLOSED,
      });
      return true;
    }
    if (message.kind === 'request_connect') {
      connectWebSocket();
      sendResponse({
        __glimpse_bridge__: true,
        readyState: ws ? ws.readyState : WebSocket.CLOSED,
      });
      return true;
    }
    if (message.kind === 'get_hotkey_config') {
      loadHotkeyConfig().then((config) => {
        sendResponse({
          __glimpse_bridge__: true,
          ok: true,
          config,
        });
      }).catch((e) => {
        sendResponse({
          __glimpse_bridge__: true,
          ok: false,
          error: String(e),
        });
      });
      return true; // async response
    }
  }
  return false;
});

// Drop tabs from our registry as they close.
chrome.tabs.onRemoved.addListener((tabId) => {
  workflowyTabs.delete(tabId);
});

// ---------------------------------------------------------------------------
// Bootstrap — connect as soon as the service worker starts (which happens on
// extension install, browser startup, or whenever the SW wakes from idle in
// response to a tab event).
// ---------------------------------------------------------------------------
chrome.runtime.onStartup.addListener(() => {
  logSw('Extension started (browser launch)');
  connectWebSocket();
});

chrome.runtime.onInstalled.addListener(() => {
  logSw('Extension installed/updated');
  connectWebSocket();
});

// Eager initial connection attempt (the SW also starts when the first
// Workflowy tab fires a message; this catches the case where the SW is
// alive before any tab message arrives).
connectWebSocket();
