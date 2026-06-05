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
const SETTINGS_STORAGE_KEY = 'extension_settings';

// ─────────────────────────────────────────────────────────────────────────
// Service-worker keepalive via chrome.alarms.
//
// PROBLEM: MV3 service workers idle out after ~30 seconds of no activity. When
// the SW idles, Chrome closes its WebSocket. If the Workflowy tab is fully
// backgrounded, Chrome throttles or pauses page timers, so the page-side
// CARTO polling that would normally keep the SW alive stops firing. After
// idle, the next workflowy_glimpse() call from the MCP host arrives at the
// Python server with no live browser peer, and fails.
//
// FIX: chrome.alarms fires even when all tabs are backgrounded and the SW is
// asleep — alarm fire is itself a SW-wake event. We register a 30-second
// recurring alarm; on each fire we check WebSocket health, reconnect if it
// has died, or send a ping if it's still alive (which both proves liveness
// to the Python server and exercises the connection so any half-open state
// surfaces immediately).
//
// Minimum alarm period in MV3 is 0.5 minutes (30 seconds) — attempting
// shorter intervals is rounded up silently by Chrome and is Web-Store-
// flagged on review. 30s is sufficient: even in worst-case alarm timing, the
// SW is asleep for at most ~30 seconds before being woken back into a
// connected state.
// ─────────────────────────────────────────────────────────────────────────
const KEEPALIVE_ALARM_NAME = 'glimpse-keepalive';
const KEEPALIVE_PERIOD_MINUTES = 0.5; // 30 seconds (MV3 minimum)

function ensureKeepaliveAlarm() {
  try {
    chrome.alarms.create(KEEPALIVE_ALARM_NAME, {
      delayInMinutes: KEEPALIVE_PERIOD_MINUTES,
      periodInMinutes: KEEPALIVE_PERIOD_MINUTES,
    });
    logSw('Keepalive alarm registered (period 30s).');
  } catch (e) {
    logSw('Failed to register keepalive alarm:', e);
  }
}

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


async function loadExtensionSettings() {
  return new Promise((resolve) => {
    try {
      chrome.storage.sync.get([SETTINGS_STORAGE_KEY], (raw) => {
        const userSettings = (raw && raw[SETTINGS_STORAGE_KEY]) || {};
        try {
          if (self.GlimpseHotkeys && self.GlimpseHotkeys.mergeExtensionSettings) {
            resolve(self.GlimpseHotkeys.mergeExtensionSettings(userSettings));
            return;
          }
        } catch (e) {
          // Fall through to raw return.
        }
        resolve(userSettings);
      });
    } catch (e) {
      logSw('loadExtensionSettings threw:', e);
      resolve({ max_glimpse_payload_kb: 500 });
    }
  });
}

async function broadcastExtensionSettings() {
  const settings = await loadExtensionSettings();
  broadcastToTabs({ type: 'extension_settings', settings });
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName !== 'sync') return;
  if (changes[HOTKEY_STORAGE_KEY]) {
    logSw('Hotkey config changed in storage; broadcasting to tabs.');
    broadcastHotkeyConfig();
  }
  if (changes[SETTINGS_STORAGE_KEY]) {
    logSw('Extension settings changed in storage; broadcasting to tabs.');
    broadcastExtensionSettings();
  }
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
    if (message.kind === 'set_extension_setting') {
      // Persist a single extension_settings key written by the page client
      // (e.g. the MD-preview dock toggle / width / split fraction adjusted
      // from the docked panel's ribbon). We read the RAW stored object (not
      // the merged view) so we round-trip exactly what the user has, set the
      // one key, and write it back. The chrome.storage.onChanged listener
      // above then broadcasts the freshly-merged settings to every tab.
      try {
        const key = message.payload && message.payload.key;
        const value = message.payload && message.payload.value;
        if (!key) {
          sendResponse({ __glimpse_bridge__: true, ok: false, error: 'missing key' });
          return true;
        }
        chrome.storage.sync.get([SETTINGS_STORAGE_KEY], (raw) => {
          const current = (raw && raw[SETTINGS_STORAGE_KEY]) || {};
          current[key] = value;
          chrome.storage.sync.set({ [SETTINGS_STORAGE_KEY]: current }, () => {
            sendResponse({ __glimpse_bridge__: true, ok: !chrome.runtime.lastError,
              error: chrome.runtime.lastError ? String(chrome.runtime.lastError) : undefined });
          });
        });
      } catch (e) {
        sendResponse({ __glimpse_bridge__: true, ok: false, error: String(e) });
      }
      return true; // async response
    }
    if (message.kind === 'get_hotkey_config') {
      Promise.all([loadHotkeyConfig(), loadExtensionSettings()]).then(([config, settings]) => {
        sendResponse({
          __glimpse_bridge__: true,
          ok: true,
          config,
          settings,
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

// Keepalive alarm handler: wakes the SW every 30s, checks WebSocket health,
// reconnects if needed, otherwise sends a ping to exercise the connection.
chrome.alarms.onAlarm.addListener((alarm) => {
  if (!alarm || alarm.name !== KEEPALIVE_ALARM_NAME) return;

  if (!ws || ws.readyState !== WebSocket.OPEN) {
    logSw('Keepalive alarm: WebSocket not open; reconnecting.');
    connectWebSocket();
    return;
  }

  try {
    ws.send(JSON.stringify({ action: 'ping', source: 'glimpse-sw-keepalive' }));
  } catch (e) {
    logSw('Keepalive ping failed; closing and reconnecting:', e);
    try { ws.close(); } catch (_) { /* no-op */ }
    ws = null;
    connectWebSocket();
  }
});

// ---------------------------------------------------------------------------
// Bootstrap — connect as soon as the service worker starts (which happens on
// extension install, browser startup, or whenever the SW wakes from idle in
// response to a tab event).
// ---------------------------------------------------------------------------
chrome.runtime.onStartup.addListener(() => {
  logSw('Extension started (browser launch)');
  ensureKeepaliveAlarm();
  connectWebSocket();
});

chrome.runtime.onInstalled.addListener(() => {
  logSw('Extension installed/updated');
  ensureKeepaliveAlarm();
  connectWebSocket();
});

// Eager initial connection attempt (the SW also starts when the first
// Workflowy tab fires a message; this catches the case where the SW is
// alive before any tab message arrives). Also register the keepalive alarm
// at top-level so it gets re-registered on every SW wake — chrome.alarms
// persists across SW restarts, but belt-and-suspenders since alarm
// registration is idempotent (chrome.alarms.create with an existing name
// just updates the schedule).
ensureKeepaliveAlarm();
connectWebSocket();
