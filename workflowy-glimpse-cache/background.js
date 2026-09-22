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

// @beacon[
//   id=auto-beacon@WS_URL-ww96,
//   role=WS_URL,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const WS_URL = 'ws://localhost:8765';
// @beacon[
//   id=auto-beacon@RECONNECT_DELAY_MS-vj5w,
//   role=RECONNECT_DELAY_MS,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const RECONNECT_DELAY_MS = 3000;
// @beacon[
//   id=auto-beacon@HOTKEY_STORAGE_KEY-fv39,
//   role=const HOTKEY_STORAGE_KEY,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,f12-popup,
//   kind=ast,
// ]
const HOTKEY_STORAGE_KEY = 'hotkey_config';
// @beacon[
//   id=auto-beacon@SETTINGS_STORAGE_KEY-s4qp,
//   role=SETTINGS_STORAGE_KEY,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const SETTINGS_STORAGE_KEY = 'extension_settings';

// chrome.storage.LOCAL key holding the F8 slice-group definitions
// ({ expand_groups, active_group }). MOVED OUT of the sync SETTINGS blob
// (Dan, 2026): expand_groups historically lived INSIDE SETTINGS_STORAGE_KEY in
// chrome.storage.SYNC, which is capped at QUOTA_BYTES_PER_ITEM = 8192 bytes per
// key. A slice group with a long tag list (or several groups with long
// descriptions) pushed the whole settings blob past 8192, so
// chrome.storage.sync.set FAILED -- silently, because the write was
// fire-and-forget -- and the group's tags reverted to their last-persisted
// (blank) value on the next storage re-read (tab refresh / new tab / cross-tab
// broadcast). storage.LOCAL is ~10MB with NO per-item cap, so slice-group
// definitions (which grow without bound) belong here. Trade-off: local does
// NOT sync across machines and is wiped on uninstall (surfaced to the user in
// the widget slice-group save-status line).
// @beacon[
//   id=auto-beacon@EXPAND_GROUPS_LOCAL_KEY,
//   role=EXPAND_GROUPS_LOCAL_KEY,
//   slice_labels=nexus--glimpse-extension,nexus--config,f8-expand,
//   kind=ast,
//   comment=chrome.storage.LOCAL key for F8 slice-group defs (expand_groups+active_group); moved out of the 8192-byte-capped sync SETTINGS blob so long tag lists no longer silently fail to persist,
// ]
const EXPAND_GROUPS_LOCAL_KEY = 'expand_groups_local';

// chrome.storage.LOCAL key holding the saved anchor-view definitions
// ({ anchor_views: [...] }). Completely orthogonal to EXPAND_GROUPS_LOCAL_KEY
// — a separate data collection for saved anchor views (root UUID + descend at
// child anchors), stored in local (NOT sync) for the same quota reasons as
// expand_groups. An empty array is a legitimate state (the user has not
// created any anchor views yet).
const ANCHOR_VIEWS_LOCAL_KEY = 'anchor_views_local';

// Broker protocol identity (must match src/workflowy_mcp/broker_protocol.py).
// @beacon[
//   id=auto-beacon@BROKER_PROTOCOL_NAME-3zth,
//   role=BROKER_PROTOCOL_NAME,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const BROKER_PROTOCOL_NAME = 'workflowy-glimpse-broker';
// @beacon[
//   id=auto-beacon@BROKER_PROTOCOL_VERSION-eb94,
//   role=BROKER_PROTOCOL_VERSION,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const BROKER_PROTOCOL_VERSION = 1;
// chrome.storage key holding the broker shared-secret token. The user pastes
// the SAME token configured for the MCP server (WORKFLOWY_BROKER_TOKEN, or the
// broker's generated per-machine token file contents) into the extension
// options. A browser extension cannot read the filesystem token file directly,
// so manual paste is how the browser side learns the secret.
//
// IMPORTANT — this token lives in chrome.storage.LOCAL, not sync. It is a
// per-LOCAL-MACHINE pairing secret: the broker generates a different token on
// each machine, so syncing it across machines (via chrome.storage.sync) would
// copy the wrong token to other computers and cause silent bad_token
// rejections. Local-only is both more correct (per-machine) and more secure
// (the secret never leaves this machine via Google sync). The lookup below
// reads local first and falls back to sync ONLY to migrate any token a prior
// build may have written to sync.
// @beacon[
//   id=auto-beacon@BROKER_TOKEN_STORAGE_KEY-1ejb,
//   role=BROKER_TOKEN_STORAGE_KEY,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const BROKER_TOKEN_STORAGE_KEY = 'broker_token';
// chrome.storage.local key holding this extension/profile's stable connection
// id. Persistent per profile (survives browser restarts), identifying THIS
// browser as a single broker browser-connection that multiplexes many tabs.
// @beacon[
//   id=auto-beacon@BROKER_CONNECTION_ID_KEY-76xb,
//   role=BROKER_CONNECTION_ID_KEY,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const BROKER_CONNECTION_ID_KEY = 'broker_connection_id';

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
// @beacon[
//   id=auto-beacon@KEEPALIVE_ALARM_NAME-u7ln,
//   role=KEEPALIVE_ALARM_NAME,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const KEEPALIVE_ALARM_NAME = 'glimpse-keepalive';
// @beacon[
//   id=auto-beacon@KEEPALIVE_PERIOD_MINUTES-9148,
//   role=KEEPALIVE_PERIOD_MINUTES,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
const KEEPALIVE_PERIOD_MINUTES = 0.5; // 30 seconds (MV3 minimum)

// @beacon[
//   id=auto-beacon@ensureKeepaliveAlarm-w7qv,
//   role=ensureKeepaliveAlarm,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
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
let brokerHandshakeDone = false;

// This extension/profile's stable broker connection id (resolved lazily from
// chrome.storage.local, generated on first use).
let brokerConnectionId = null;

// Track which tab(s) the page-context client lives in.
const workflowyTabs = new Set();

// Endpoint multiplexing: the broker addresses logical Workflowy tabs by
// endpoint_id, but the SW must deliver each targeted frame to the correct
// physical tab. These maps maintain that routing, populated as each tab's
// page client registers its endpoint (relayed through the bridge).
const endpointToTab = new Map(); // endpoint_id -> tabId
const tabToEndpoint = new Map(); // tabId -> endpoint_id

// ─────────────────────────────────────────────────────────────────────────
// Endpoint-roster settling window (Option B: SW-authoritative endpoint
// liveness). The service worker is the ONLY component that can observe which
// Workflowy tabs (endpoints) currently exist behind this one browser
// connection — a killed tab whose `endpoint_unregister` frame was lost (SW
// asleep, socket mid-reconnect, tab hard-killed) otherwise ghosts in the
// broker's registry forever, breaking single-tab auto-select. So the keepalive
// ping now carries the SW's live endpoint roster (endpointToTab), and the
// broker reconciles its endpoint registry against it.
//
// CRITICAL SAFETY (per the design audit): the broker may ONLY prune from an
// AUTHORITATIVE roster. Right after a (re)connect the SW has broadcast
// `broker_request_endpoint_register` but the page clients have not yet
// answered, so endpointToTab may be empty/incomplete. Pruning on THAT would
// wrongly drop live tabs. We therefore stamp `roster_complete:false` on pings
// until a short settling window elapses; the broker refreshes last_seen from a
// non-authoritative roster but NEVER prunes on it. 30s keepalive cadence makes
// a ~2s settling window free.
// ─────────────────────────────────────────────────────────────────────────
const ROSTER_SETTLING_MS = 2000; // grace after (re)connect before roster is authoritative
let rosterSettlingUntil = 0; // epoch ms; roster is authoritative once now >= this

// @beacon[
//   id=broker-ext@current-endpoint-roster,
//   role=currentEndpointRoster(): snapshot the SW's live endpoint->tab map for the broker,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
function currentEndpointRoster() {
  // The SW's endpointToTab map IS the authoritative set of live endpoints for
  // this browser connection (each entry was created by observing a tab's
  // endpoint_register and is torn down on onRemoved / dead-tab send failure).
  const out = [];
  for (const epId of endpointToTab.keys()) {
    out.push(epId);
  }
  return out;
}

// @beacon[
//   id=broker-ext@roster-is-authoritative,
//   role=rosterIsAuthoritative(): true once the post-(re)connect settling window has elapsed,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
function rosterIsAuthoritative() {
  // Not authoritative until tabs have had a chance to (re)register after the
  // last (re)connect. rosterSettlingUntil is (re)armed on hello_ack.
  return rosterSettlingUntil !== 0 && Date.now() >= rosterSettlingUntil;
}

// Resolve (and lazily create + persist) the per-profile connection id.
// @beacon[
//   id=broker-ext@get-connection-id,
//   role=getBrokerConnectionId(): resolve/create the per-profile broker connection_id,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
async function getBrokerConnectionId() {
  if (brokerConnectionId) return brokerConnectionId;
  brokerConnectionId = await new Promise((resolve) => {
    try {
      chrome.storage.local.get([BROKER_CONNECTION_ID_KEY], (raw) => {
        let id = raw && raw[BROKER_CONNECTION_ID_KEY];
        if (!id) {
          id = 'chrome-' + (self.crypto && self.crypto.randomUUID
            ? self.crypto.randomUUID()
            : String(Date.now()) + '-' + Math.random().toString(36).slice(2));
          chrome.storage.local.set({ [BROKER_CONNECTION_ID_KEY]: id });
        }
        resolve(id);
      });
    } catch (e) {
      resolve('chrome-' + String(Date.now()));
    }
  });
  return brokerConnectionId;
}

// Read the broker shared-secret token from storage (LOCAL first, then sync).
// Local is the canonical store for this per-machine pairing secret (see the
// BROKER_TOKEN_STORAGE_KEY comment above); the sync fallback exists only to
// migrate a token written by an older build that used sync as primary.
// @beacon[
//   id=broker-ext@get-token,
//   role=getBrokerToken(): read broker shared-secret token from chrome.storage (local-first),
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
async function getBrokerToken() {
  return new Promise((resolve) => {
    try {
      chrome.storage.local.get([BROKER_TOKEN_STORAGE_KEY], (raw) => {
        const tok = raw && raw[BROKER_TOKEN_STORAGE_KEY];
        if (tok && String(tok).trim()) {
          resolve(String(tok).trim());
          return;
        }
        chrome.storage.sync.get([BROKER_TOKEN_STORAGE_KEY], (raw2) => {
          const tok2 = raw2 && raw2[BROKER_TOKEN_STORAGE_KEY];
          resolve(tok2 && String(tok2).trim() ? String(tok2).trim() : null);
        });
      });
    } catch (e) {
      resolve(null);
    }
  });
}

function logSw(msg, ...rest) {
  // Service-worker logs appear in chrome://extensions/ → this extension →
  // "service worker" link → DevTools console.
  console.log(`[GLIMPSE SW] ${msg}`, ...rest);
}

// STEP 4 (WSLIVE) instrumentation flag + sink for the SW leg. Silent by
// default (open-source-clean); flips on only when the extension setting
// `wslive_verbose` is truthy (kept live via the storage.onChanged /
// loadExtensionSettings path below). Correlated [wslive] lines carry the
// request_id / endpoint_id so a reap -> ghost -> black-hole chain can be
// stitched across the broker + SW + page legs.
let wsliveVerbose = false;
function logWslive(msg, ...rest) {
  if (wsliveVerbose) console.log(`[GLIMPSE SW][wslive] ${msg}`, ...rest);
}

/**
 * Broadcast a payload to every known Workflowy tab. Each tab's
 * content-bridge.js will forward it to its main-world client via
 * window.postMessage.
 */
// @beacon[
//   id=auto-beacon@broadcastToTabs-59kx,
//   role=broadcastToTabs,
//   slice_labels=nexus--glimpse-extension,nexus--broker,
//   kind=ast,
// ]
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

// @beacon[
//   id=auto-beacon@clearReconnectTimer-04hv,
//   role=clearReconnectTimer,
//   slice_labels=nexus--glimpse-extension,nexus--broker,
//   kind=ast,
// ]
function clearReconnectTimer() {
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

// @beacon[
//   id=auto-beacon@scheduleReconnect-ojt9,
//   role=scheduleReconnect,
//   slice_labels=nexus--glimpse-extension,nexus--broker,
//   kind=ast,
// ]
function scheduleReconnect() {
  clearReconnectTimer();
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket();
  }, RECONNECT_DELAY_MS);
}

// @beacon[
//   id=auto-beacon@connectWebSocket-zwgn,
//   role=connectWebSocket,
//   slice_labels=nexus--glimpse-extension,nexus--broker,
//   kind=ast,
// ]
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

  ws.onopen = async () => {
    isConnecting = false;
    brokerHandshakeDone = false;
    clearReconnectTimer();
    logSw('✅ Connected to GLIMPSE broker; performing hello handshake.');
    // Broker handshake: announce this browser connection (role=browser) with
    // protocol identity + shared-secret token. Endpoints (tabs) register
    // separately via endpoint_register frames once the page clients announce.
    try {
      const [connId, token] = await Promise.all([
        getBrokerConnectionId(),
        getBrokerToken(),
      ]);
      if (!token) {
        logSw('⚠️ No broker token set in extension options; broker will reject. '
          + 'Open the extension options and paste the broker shared-secret token.');
      }
      const hello = {
        action: 'hello',
        role: 'browser',
        connection_id: connId,
        protocol: BROKER_PROTOCOL_NAME,
        protocol_version: BROKER_PROTOCOL_VERSION,
      };
      if (token) hello.token = token;
      ws.send(JSON.stringify(hello));
    } catch (e) {
      logSw('hello handshake send failed:', e);
    }
  };

  ws.onmessage = async (event) => {
    let msg = null;
    try { msg = JSON.parse(event.data); } catch (e) { /* non-JSON */ }

    // Intercept broker handshake ack before forwarding anything to tabs.
    if (msg && msg.type === 'hello_ack') {
      if (msg.accepted === false) {
        logSw(`❌ Broker rejected this browser connection: ${msg.error} [${msg.code}]`);
        brokerHandshakeDone = false;
        // Do not spin-reconnect on auth failure; wait for the user to fix the
        // token. onclose (if the broker closes us) will schedule a retry.
        return;
      }
      brokerHandshakeDone = true;
      logSw('✅ Broker handshake accepted; (re)registering tab endpoints.');
      // Arm the roster settling window: we are about to ask all tabs to
      // re-register, but their endpoint_register frames have not arrived yet,
      // so endpointToTab may be stale/empty for a beat. Until this window
      // elapses the keepalive ping marks the roster non-authoritative so the
      // broker refreshes last_seen but NEVER prunes on an incomplete roster.
      rosterSettlingUntil = Date.now() + ROSTER_SETTLING_MS;
      // Flush any frames that were enqueued while the socket was cold/connecting
      // (cold-SW race). Do this BEFORE re-registration broadcasts so a queued
      // F12/GLIMPSE frame goes out as soon as the link is live.
      flushOutboundQueue();
      broadcastToTabs({ type: 'bridge_event', event: 'open' });
      // Ask every known tab to (re)register its endpoint after a (re)connect.
      // Sent as a ws_message-shaped frame so it reaches the page client's
      // onmessage dispatch (the BridgeSocket only surfaces ws_message +
      // bridge_event payload types to the page).
      broadcastToTabs({
        type: 'ws_message',
        data: JSON.stringify({ type: 'broker_request_endpoint_register' }),
      });
      return;
    }

    // Endpoint-collision notice: route to the specific tab so it can
    // regenerate its endpoint_id.
    if (msg && msg.type === 'endpoint_collision' && msg.endpoint_id) {
      const tabId = endpointToTab.get(msg.endpoint_id);
      if (tabId != null) {
        sendToTab(tabId, { type: 'ws_message', data: event.data });
      }
      return;
    }

    // Targeted frame: deliver only to the owning tab (multiplexing).
    //
    // AMENDMENT A (WSLIVE): the two SILENT BLACK-HOLES healed here. When the
    // broker still has the endpoint but THIS SW's endpointToTab map has lost
    // it (drift), a targeted frame used to be logged-and-dropped with NO
    // reply, and the originating MCP/tab waited out its full timeout ->
    // opaque 'server unavailable'. Two drop cases now emit a CORRELATED
    // `unknown_endpoint` frame back over the broker socket (echoing
    // request_id), which rides the broker's existing request_id->origin rail
    // to the correct waiter (STEP 3 on the MCP side / the tab on the browser
    // side), and tells the tab to re-register:
    //   (1) MAP-MISS: no tabId for target_endpoint_id (endpointToTab drifted).
    //   (2) SEND-FAILURE: a tabId exists but chrome.tabs.sendMessage throws,
    //       which ALSO purges the mapping inside sendToTab (returns false) --
    //       the sendToTab-purges-a-live-tab drift documented in AMENDMENT A.
    if (msg && msg.target_endpoint_id) {
      const tabId = endpointToTab.get(msg.target_endpoint_id);
      if (tabId != null) {
        const delivered = await sendToTab(tabId, { type: 'ws_message', data: event.data });
        if (!delivered) {
          logWslive(
            `targeted-frame sendToTab FAILED (purged mapping) for `
            + `target_endpoint_id=${msg.target_endpoint_id} `
            + `request_id=${msg.request_id}`,
          );
          emitUnknownEndpointToBroker(
            msg,
            'Service worker could not deliver to the target tab (it was '
            + 'purged on a failed send); tab should re-register.',
          );
        }
      } else {
        logWslive(
          `targeted-frame MAP-MISS for target_endpoint_id=`
          + `${msg.target_endpoint_id} request_id=${msg.request_id}`,
        );
        emitUnknownEndpointToBroker(
          msg,
          'Service worker has no live tab for target_endpoint_id; tab should '
          + 're-register.',
        );
      }
      return;
    }

    // Untargeted broker→browser frame (broadcasts like F8/F9 results): fan out.
    broadcastToTabs({ type: 'ws_message', data: event.data });
  };

  ws.onerror = (event) => {
    logSw('WebSocket error', event);
    // Don't broadcast 'error' separately — onclose will follow and the page
    // logic only cares about open/close transitions.
  };

  ws.onclose = () => {
    isConnecting = false;
    brokerHandshakeDone = false;
    logSw('⚠️ Disconnected from GLIMPSE broker; will retry.');
    broadcastToTabs({ type: 'bridge_event', event: 'close' });
    ws = null;
    scheduleReconnect();
  };
}

/**
 * Send a payload to a single tab's content-bridge.js (which forwards to the
 * main-world page client). Used for endpoint-targeted multiplexed delivery.
 */
// @beacon[
//   id=broker-ext@send-to-tab,
//   role=sendToTab(): deliver an endpoint-targeted frame to one Workflowy tab,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
async function sendToTab(tabId, payload) {
  try {
    await chrome.tabs.sendMessage(tabId, {
      __glimpse_bridge__: true,
      direction: 'sw-to-page',
      payload,
    });
    return true;
  } catch (e) {
    // Tab closed / no listener — purge its endpoint mapping.
    workflowyTabs.delete(tabId);
    const ep = tabToEndpoint.get(tabId);
    if (ep) {
      endpointToTab.delete(ep);
      tabToEndpoint.delete(tabId);
    }
    return false;
  }
}

// @beacon[
//   id=broker-ext@emit-unknown-endpoint,
//   role=emitUnknownEndpointToBroker(): reply unknown_endpoint on a targeted-frame drop (WSLIVE AMENDMENT A),
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
// ]
function emitUnknownEndpointToBroker(msg, errorText) {
  // AMENDMENT A (WSLIVE): send a CORRELATED unknown_endpoint failure back over
  // the broker socket when a targeted frame cannot be delivered to its tab
  // (map-miss or purged-on-failed-send). The broker's request_id->origin map
  // routes this to the correct waiter (the MCP server for a GLIMPSE/apply, or
  // the originating tab for a browser-initiated nested read), so the caller
  // fails LOUD + actionable instead of waiting out an opaque timeout. Rides
  // the SAME code:'unknown_endpoint' rail the broker's own resolve-miss /
  // dead-forward replies use, so STEP 3 (MCP) and the tab handlers react to
  // it identically.
  //
  // A frame with NO request_id has no waiter to answer (it is an untargeted
  // work/broadcast frame that should not have reached this targeted branch
  // anyway), so we skip the emit and only breadcrumb it. The reply itself is
  // best-effort over the live socket; a dead socket here just means the
  // originator's own transport path will surface the failure.
  const requestId = msg && msg.request_id;
  if (requestId == null) {
    logWslive(
      `targeted-frame drop had no request_id (no waiter to answer); `
      + `target_endpoint_id=${msg && msg.target_endpoint_id}`,
    );
    return;
  }
  const reply = {
    success: false,
    code: 'unknown_endpoint',
    request_id: requestId,
    target_endpoint_id: msg && msg.target_endpoint_id,
    error: errorText,
  };
  try {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(reply));
      logWslive(
        `emitted unknown_endpoint reply (request_id=${requestId}, `
        + `target_endpoint_id=${msg && msg.target_endpoint_id})`,
      );
    } else {
      logWslive(
        `could NOT emit unknown_endpoint reply (broker socket not OPEN); `
        + `request_id=${requestId}`,
      );
    }
  } catch (e) {
    logSw('emitUnknownEndpointToBroker send failed:', e);
  }
}

// ---------------------------------------------------------------------------
// Saved Tabs (Tier-0) — cross-tab render-spec collection for the widget's
// Export button. EXTENSION-INTERNAL plumbing only: one in-flight collection
// per Export click, keyed by a fresh request_id; each entry maps tabId -> the
// partially-filled row and holds the originating widget's sendResponse.
// These rows NEVER ride the broker WebSocket and never touch the protected
// render_slice_modal / apply_slice_in_dock server wire — the survey is
// chrome.tabs.query + chrome.tabs.sendMessage (host_permissions already grant
// url/title for workflowy.com; no new manifest permissions) and each tab
// answers from its own page-world stored render_spec blob.
// ---------------------------------------------------------------------------
const SAVED_TABS_COLLECT_TIMEOUT_MS = 6000; // generous: tabs answer in ms
const pendingSavedTabsCollections = new Map(); // request_id -> { state, finish }

// @beacon[
//   id=saved-tabs@collect-orchestrator,
//   role=collectSavedTabsSpecs(sendResponse): survey every Workflowy tab for its stored modal render spec,
//   slice_labels=nexus--glimpse-extension,nexus--broker,
//   kind=ast,
//   comment=Saved-Tabs EXPORT orchestrator (SW half): chrome.tabs.query the workflowy.com tabs (url/title LIVE from chrome.tabs — the broker roster's urls are register-time and go stale), send each tab a saved_tabs_spec_request over the existing sw-to-page relay, collect the page-world saved_tabs_spec_response replies (endpoint_id/alias/stored render_spec blob VERBATIM) into rows keyed per tab, and answer the originating widget when every tab responded or the collection window elapsed; read-only survey — never purges broker routing state, never touches the server wire,
// ]
async function collectSavedTabsSpecs(sendResponse) {
  const requestId = 'stc-' + Date.now().toString(36) + '-'
    + Math.random().toString(36).slice(2, 8);
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({
      url: ['https://workflowy.com/*', 'https://*.workflowy.com/*'],
    });
  } catch (e) {
    logSw('saved-tabs collect: chrome.tabs.query failed:', e);
    try {
      sendResponse({
        __glimpse_bridge__: true,
        ok: false,
        error: 'chrome.tabs.query failed: ' + String(e),
      });
    } catch (e2) { /* widget timeout will surface it */ }
    return;
  }
  // One row per tab, in query order. endpoint_id is PROVISIONAL from the SW
  // routing map (the tab's own response — its sessionStorage identity —
  // overwrites it); url/title are LIVE from chrome.tabs.
  const byTab = new Map();
  for (const t of tabs) {
    byTab.set(t.id, {
      tab_id: t.id,
      endpoint_id: tabToEndpoint.get(t.id) || ('tab-' + t.id),
      alias: '',
      url: t.url || '',
      title: t.title || '',
      responded: false,
      result: null,
    });
  }
  const state = { done: false, byTab, timer: null };
  const finish = () => {
    if (state.done) return;
    state.done = true;
    if (state.timer) {
      try { clearTimeout(state.timer); } catch (e) { /* ignore */ }
      state.timer = null;
    }
    pendingSavedTabsCollections.delete(requestId);
    const rows = [];
    byTab.forEach((row) => rows.push(row));
    try {
      sendResponse({ __glimpse_bridge__: true, ok: true, request_id: requestId, rows });
    } catch (e) { /* widget already gone; nothing to do */ }
  };
  pendingSavedTabsCollections.set(requestId, { state, finish });
  state.timer = setTimeout(() => {
    logSw('saved-tabs collect: window elapsed; finishing with partial rows.');
    finish();
  }, SAVED_TABS_COLLECT_TIMEOUT_MS);
  if (tabs.length === 0) {
    finish();
    return;
  }
  for (const t of tabs) {
    try {
      await chrome.tabs.sendMessage(t.id, {
        __glimpse_bridge__: true,
        direction: 'sw-to-page',
        payload: { type: 'saved_tabs_spec_request', request_id: requestId },
      });
      // Resolved == the content-script relay exists; the page-world answer
      // arrives separately as a 'saved_tabs_spec_response' message.
    } catch (e) {
      // No content-script listener in this tab (closed, or loaded before the
      // extension was installed). Leave responded:false — the widget lists it
      // as not-exportable. Deliberately does NOT purge workflowyTabs /
      // endpointToTab: this is a read-only survey and must not interfere with
      // broker routing state (sendToTab's purge is for broker-frame delivery).
    }
  }
}

// ---------------------------------------------------------------------------
// Outbound queue — cold-service-worker / not-yet-OPEN-socket race fix.
//
// MV3 evicts this service worker after ~30s idle; the only real WebSocket to
// the broker lives here. When the SW wakes in response to a page message
// (e.g. an F12 keypress after a long modal-reading idle), the socket is not
// yet OPEN — it must reconnect + perform the hello handshake first. The old
// behavior dropped the frame and returned ok=false, which the page surfaced
// as "GLIMPSE server unavailable". Instead we now ENQUEUE the frame, kick a
// reconnect, and FLUSH the queue once the handshake completes (see
// flushOutboundQueue, called from the hello_ack-accepted path). Each queued
// frame carries a deadline so a never-completing reconnect can't make us
// deliver stale frames indefinitely.
// ---------------------------------------------------------------------------
// @beacon[
//   id=glimpse-ext@outbound-queue,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
//   comment=Outbound frame queue + TTL for the cold-SW race: frames sent while the broker socket is not yet OPEN are buffered here and flushed on hello_ack-accepted instead of being dropped,
// ]
const outboundQueue = []; // [{ jsonString, deadline }]
const OUTBOUND_QUEUE_TTL_MS = 8000; // drop frames not flushed within this window
const OUTBOUND_QUEUE_MAX = 200; // hard cap so a wedged socket can't grow it unbounded

// @beacon[
//   id=glimpse-ext@flush-outbound-queue,
//   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
//   kind=ast,
//   comment=Flush the outbound queue once the broker handshake is live: sends every non-expired buffered frame in order; called from the hello_ack-accepted branch,
// ]
function flushOutboundQueue() {
  if (!ws || ws.readyState !== WebSocket.OPEN || !brokerHandshakeDone) return;
  const now = Date.now();
  let flushed = 0;
  let dropped = 0;
  while (outboundQueue.length) {
    const item = outboundQueue.shift();
    if (!item) continue;
    if (item.deadline && now > item.deadline) { dropped++; continue; }
    try {
      ws.send(item.jsonString);
      flushed++;
    } catch (e) {
      // Socket died mid-flush — put it back at the front and bail; the next
      // reconnect's handshake will trigger another flush.
      outboundQueue.unshift(item);
      logSw('flushOutboundQueue: ws.send threw, will retry on next handshake', e);
      break;
    }
  }
  if (flushed || dropped) {
    logSw(`flushOutboundQueue: sent ${flushed} queued frame(s)`
      + (dropped ? `, dropped ${dropped} expired` : ''));
  }
}

/**
 * Send a payload from the page out to the broker via the live WebSocket.
 *
 * If the socket is OPEN, send immediately. Otherwise — the cold-SW race —
 * ENQUEUE the frame (with a TTL), trigger a reconnect, and return true so the
 * page does NOT surface a spurious "server unavailable". The queue is flushed
 * the instant the broker handshake completes (flushOutboundQueue, called from
 * the hello_ack-accepted path). Returns true when sent-or-queued, false only
 * on a hard send error.
 */
// @beacon[
//   id=auto-beacon@sendToServer-65kn,
//   role=sendToServer,
//   slice_labels=nexus--glimpse-extension,nexus--broker,ra-websocket,
//   kind=ast,
// ]
function sendToServer(jsonString) {
  if (ws && ws.readyState === WebSocket.OPEN && brokerHandshakeDone) {
    try {
      ws.send(jsonString);
      return true;
    } catch (e) {
      logSw('ws.send threw; enqueuing for retry', e);
      // Fall through to enqueue so the frame isn't lost.
    }
  }
  // Not (fully) connected — enqueue and make sure a reconnect is in flight.
  // Trim the oldest frame if we somehow exceed the cap (wedged socket).
  if (outboundQueue.length >= OUTBOUND_QUEUE_MAX) {
    outboundQueue.shift();
  }
  outboundQueue.push({ jsonString, deadline: Date.now() + OUTBOUND_QUEUE_TTL_MS });
  if (!ws || ws.readyState === WebSocket.CLOSED) {
    connectWebSocket();
  }
  // Queued (or will be sent on handshake) — treat as success from the page's
  // perspective so it shows "reconnecting" rather than a hard failure.
  return true;
}

// ---------------------------------------------------------------------------
// Hotkey config storage helpers — read from chrome.storage.sync, merge with
// defaults (via GlimpseHotkeys.mergeHotkeyConfig from hotkeys-shared.js),
// broadcast changes to all open Workflowy tabs.
// ---------------------------------------------------------------------------
// @beacon[
//   id=auto-beacon@loadHotkeyConfig-skm1,
//   role=function loadHotkeyConfig(),
//   slice_labels=nexus--glimpse-extension,f12-popup,
//   kind=ast,
// ]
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

// @beacon[
//   id=auto-beacon@broadcastHotkeyConfig-qggc,
//   role=function broadcastHotkeyConfig(),
//   slice_labels=nexus--glimpse-extension,f12-popup,
//   kind=ast,
// ]
async function broadcastHotkeyConfig() {
  const merged = await loadHotkeyConfig();
  broadcastToTabs({ type: 'hotkey_config', config: merged });
}


// @beacon[
//   id=auto-beacon@loadExtensionSettings-r5yi,
//   role=loadExtensionSettings,
//   slice_labels=nexus--glimpse-extension,
//   kind=ast,
// ]
async function loadExtensionSettings() {
  return new Promise((resolve) => {
    // Merge the sync SETTINGS blob with the chrome.storage.LOCAL slice-group
    // defs (expand_groups/active_group) AND the anchor-view defs (anchor_views),
    // both of which were moved out of the sync blob to escape the 8192-byte per-
    // item quota. The in-memory settings object stays UNIFIED (both are still
    // keys on it), so every downstream reader is unchanged; only the physical
    // storage area differs.
    const finish = (effective) => {
      try {
        if (self.GlimpseHotkeys && self.GlimpseHotkeys.mergeExtensionSettings) {
          resolve(self.GlimpseHotkeys.mergeExtensionSettings(effective));
          return;
        }
      } catch (e) {
        // Fall through to raw return.
      }
      resolve(effective);
    };
    try {
      chrome.storage.sync.get([SETTINGS_STORAGE_KEY], (rawSync) => {
        const syncSettings = (rawSync && rawSync[SETTINGS_STORAGE_KEY]) || {};
        try {
          chrome.storage.local.get([EXPAND_GROUPS_LOCAL_KEY, ANCHOR_VIEWS_LOCAL_KEY], (rawLocal) => {
            const local = (rawLocal && rawLocal[EXPAND_GROUPS_LOCAL_KEY]) || null;
            const localAnchorViews = (rawLocal && rawLocal[ANCHOR_VIEWS_LOCAL_KEY]) || null;
            const localHasGroups = !!(local && Array.isArray(local.expand_groups));
            const syncHasGroups = Array.isArray(syncSettings.expand_groups);
            // Anchor views: read from local. Unlike expand_groups, there is no
            // migration from sync (anchor views were never in sync). An empty
            // array is legitimate (no anchor views created yet).
            const anchorViews = (localAnchorViews && Array.isArray(localAnchorViews.anchor_views))
              ? localAnchorViews.anchor_views : [];
            if (localHasGroups) {
              // Steady state: local is authoritative for the slice-group defs.
              finish(Object.assign({}, syncSettings, {
                expand_groups: local.expand_groups,
                active_group: local.active_group,
                anchor_views: anchorViews,
              }));
              return;
            }
            if (syncHasGroups) {
              // One-time migration: copy the sync-blob groups down to local,
              // then strip them from the sync blob (best-effort) to free up its
              // per-item quota. Use the migrated values for THIS load.
              const migrated = {
                expand_groups: syncSettings.expand_groups,
                active_group: syncSettings.active_group,
              };
              try {
                chrome.storage.local.set({ [EXPAND_GROUPS_LOCAL_KEY]: migrated }, () => {
                  const stripped = Object.assign({}, syncSettings);
                  delete stripped.expand_groups;
                  delete stripped.active_group;
                  try {
                    chrome.storage.sync.set({ [SETTINGS_STORAGE_KEY]: stripped }, () => {
                      if (chrome.runtime.lastError) {
                        logSw('expand_groups migration: sync strip failed:',
                          chrome.runtime.lastError);
                      }
                    });
                  } catch (e) { logSw('expand_groups migration strip threw:', e); }
                });
              } catch (e) { logSw('expand_groups migration set threw:', e); }
              finish(Object.assign({}, syncSettings, migrated, { anchor_views: anchorViews }));
              return;
            }
            // Neither area has groups (fresh install): let
            // mergeExtensionSettings materialize the default group in-memory
            // (persisted to local on the first edit), exactly as before.
            finish(Object.assign({}, syncSettings, { anchor_views: anchorViews }));
          });
        } catch (e) {
          // chrome.storage.local unavailable -- degrade to sync-only.
          logSw('loadExtensionSettings local read threw:', e);
          finish(syncSettings);
        }
      });
    } catch (e) {
      logSw('loadExtensionSettings threw:', e);
      resolve({ max_glimpse_payload_kb: 500 });
    }
  });
}

// @beacon[
//   id=auto-beacon@broadcastExtensionSettings-s7bp,
//   role=broadcastExtensionSettings,
//   slice_labels=nexus--glimpse-extension,
//   kind=ast,
// ]
async function broadcastExtensionSettings() {
  const settings = await loadExtensionSettings();
  syncWsliveVerbose(settings);
  broadcastToTabs({ type: 'extension_settings', settings });
}

// STEP 4 (WSLIVE): adopt the `wslive_verbose` setting into the SW-leg
// instrumentation flag. Tolerant of absent/typed values; defaults OFF.
function syncWsliveVerbose(settings) {
  try {
    const v = settings && settings.wslive_verbose;
    wsliveVerbose = v === true || v === 'true' || v === 1 || v === '1';
  } catch (e) {
    wsliveVerbose = false;
  }
}

// Hydrate the flag once at SW startup so verbose mode is live even before the
// first settings-change broadcast (best-effort; never throws into startup).
try {
  loadExtensionSettings().then(syncWsliveVerbose).catch(() => {});
} catch (e) {
  /* ignore */
}

chrome.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === 'sync') {
    if (changes[HOTKEY_STORAGE_KEY]) {
      logSw('Hotkey config changed in storage; broadcasting to tabs.');
      broadcastHotkeyConfig();
    }
    if (changes[SETTINGS_STORAGE_KEY]) {
      logSw('Extension settings changed in storage; broadcasting to tabs.');
      broadcastExtensionSettings();
    }
  } else if (areaName === 'local') {
    // Slice-group defs (expand_groups/active_group) now live in storage.LOCAL
    // (see EXPAND_GROUPS_LOCAL_KEY). A change here -- a widget edit, an MCP
    // create/update_slice_group, a sibling tab, or the one-time migration --
    // must re-broadcast the MERGED settings so every tab's in-memory mirror
    // stays current. Since U7 ([ap:256S33]) the mirror is the DISPLAY cache
    // (F8, the widget table); the server's slice-group config reads go to the
    // durable store via get_expand_groups and never consult it, so a late
    // echo can no longer feed a stale merge base.
    if (changes[EXPAND_GROUPS_LOCAL_KEY]) {
      logSw('Slice-group defs changed in local storage; broadcasting to tabs.');
      broadcastExtensionSettings();
    }
    if (changes[ANCHOR_VIEWS_LOCAL_KEY]) {
      logSw('Anchor-view defs changed in local storage; broadcasting to tabs.');
      broadcastExtensionSettings();
    }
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
      // Inspect outbound frames so the SW can maintain the endpoint->tab
      // routing table used for multiplexed delivery of broker responses.
      try {
        const parsed = JSON.parse(message.payload);
        const tabId = sender && sender.tab ? sender.tab.id : null;
        if (parsed && tabId != null) {
          const act = parsed.action;
          if (act === 'endpoint_register' || act === 'endpoint_update'
              || act === 'browser_endpoint_register') {
            const epId = parsed.endpoint_id;
            if (epId) {
              // Maintain bidirectional map; drop any prior endpoint for this tab.
              const prior = tabToEndpoint.get(tabId);
              if (prior && prior !== epId) endpointToTab.delete(prior);
              endpointToTab.set(epId, tabId);
              tabToEndpoint.set(tabId, epId);
            }
          } else if (act === 'endpoint_unregister'
              || act === 'browser_endpoint_unregister') {
            const epId = parsed.endpoint_id;
            if (epId) {
              endpointToTab.delete(epId);
              if (tabToEndpoint.get(tabId) === epId) tabToEndpoint.delete(tabId);
            }
          }
        }
      } catch (e) { /* non-JSON or no tab; forward as-is */ }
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
    if (message.kind === 'set_extension_settings') {
      // Persist MULTIPLE extension_settings keys in ONE atomic read-modify-write.
      // This exists because writing several keys via separate
      // 'set_extension_setting' (singular) messages RACES: each message does an
      // independent async get->set of the whole settings object, so two
      // near-simultaneous writes can each read the pre-write object and the
      // second clobbers the first. (Symptom: adding an F8 expand group flashed
      // in and immediately reverted, because the 'active_group' write reverted
      // the 'expand_groups' write.) Callers that change >1 key at once MUST use
      // this plural form so the patch is applied as a single get->set.
      try {
        const patch = message.payload && message.payload.patch;
        if (!patch || typeof patch !== 'object') {
          sendResponse({ __glimpse_bridge__: true, ok: false, error: 'missing patch' });
          return true;
        }
        chrome.storage.sync.get([SETTINGS_STORAGE_KEY], (raw) => {
          const current = (raw && raw[SETTINGS_STORAGE_KEY]) || {};
          for (const k of Object.keys(patch)) {
            current[k] = patch[k];
          }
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
    if (message.kind === 'set_expand_groups') {
      // Persist the F8 slice-group defs ({ expand_groups, active_group }) to
      // chrome.storage.LOCAL (see EXPAND_GROUPS_LOCAL_KEY). This is the write
      // twin of the sync 'set_extension_settings' path, deliberately kept
      // SEPARATE so slice-group defs land in local (10MB, no per-item cap)
      // while everything else stays in sync. It is the ONLY writer of the local
      // key, driven by the client's persistExpandGroups (widget edits AND the
      // MCP create/update_slice_group tools both funnel through it). The ack
      // carries ok + any chrome.runtime.lastError so the client can surface a
      // loud save-status message instead of silently losing data (the old bug).
      try {
        const patch = message.payload && message.payload.patch;
        if (!patch || typeof patch !== 'object') {
          sendResponse({ __glimpse_bridge__: true, ok: false, error: 'missing patch' });
          return true;
        }
        chrome.storage.local.get([EXPAND_GROUPS_LOCAL_KEY], (raw) => {
          const current = (raw && raw[EXPAND_GROUPS_LOCAL_KEY]) || {};
          for (const k of Object.keys(patch)) {
            current[k] = patch[k];
          }
          chrome.storage.local.set({ [EXPAND_GROUPS_LOCAL_KEY]: current }, () => {
            sendResponse({ __glimpse_bridge__: true, ok: !chrome.runtime.lastError,
              error: chrome.runtime.lastError ? String(chrome.runtime.lastError) : undefined });
          });
        });
      } catch (e) {
        sendResponse({ __glimpse_bridge__: true, ok: false, error: String(e) });
      }
      return true; // async response
    }
    if (message.kind === 'get_expand_groups') {
      // U7 ([ap:256S33]): the durable READ twin of set_expand_groups. Answers
      // the CURRENT expand_groups/active_group from chrome.storage via the ONE
      // merge authority loadExtensionSettings() (sync blob + local key + the
      // one-time migration fallback — no new merge logic here, and no new copy
      // of the settings anywhere). Deliberately NOT sourced from any tab's
      // in-memory mirror: the page-world get_slice_group_config handler asks
      // for this so the server's read-modify-write merge base is the durable
      // store every writer completes into — a late broadcast echo (which can
      // revert a tab's mirror) or a broker route to a lagging tab can no
      // longer feed a stale base. The content-bridge forwards
      // expand_groups/active_group transparently into the page's
      // bridge_response payload; ok:false makes the page handler fail loudly
      // (never fall back to the mirror for group state).
      try {
        loadExtensionSettings().then((settings) => {
          sendResponse({
            __glimpse_bridge__: true,
            ok: true,
            expand_groups: Array.isArray(settings && settings.expand_groups)
              ? settings.expand_groups
              : [],
            active_group: (settings && settings.active_group != null)
              ? settings.active_group
              : null,
          });
        }).catch((e) => {
          sendResponse({ __glimpse_bridge__: true, ok: false,
            error: (e && e.message) ? e.message : String(e) });
        });
      } catch (e) {
        sendResponse({ __glimpse_bridge__: true, ok: false, error: String(e) });
      }
      return true; // async response
    }
    if (message.kind === 'set_anchor_views') {
      // Persist the saved anchor-view defs ({ anchor_views }) to
      // chrome.storage.LOCAL (see ANCHOR_VIEWS_LOCAL_KEY). Completely
      // orthogonal to set_expand_groups — a separate local-storage key for a
      // separate data collection. The ack carries ok + any
      // chrome.runtime.lastError so the client can surface a loud save-status
      // message.
      try {
        const patch = message.payload && message.payload.patch;
        if (!patch || typeof patch !== 'object') {
          sendResponse({ __glimpse_bridge__: true, ok: false, error: 'missing patch' });
          return true;
        }
        chrome.storage.local.get([ANCHOR_VIEWS_LOCAL_KEY], (raw) => {
          const current = (raw && raw[ANCHOR_VIEWS_LOCAL_KEY]) || {};
          for (const k of Object.keys(patch)) {
            current[k] = patch[k];
          }
          chrome.storage.local.set({ [ANCHOR_VIEWS_LOCAL_KEY]: current }, () => {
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
    if (message.kind === 'collect_saved_tabs') {
      // Saved Tabs (Tier-0) EXPORT: survey every Workflowy tab for its stored
      // modal render spec (see collectSavedTabsSpecs). Async: the widget's
      // sendResponse fires when every tab answered or the collection window
      // elapsed; the guarded respond() makes a double-sendResponse impossible.
      let responded = false;
      const respond = (obj) => {
        if (responded) return;
        responded = true;
        try { sendResponse(obj); } catch (e) { /* widget already gone */ }
      };
      collectSavedTabsSpecs(respond).catch((e) => {
        logSw('saved-tabs collect failed:', e);
        respond({
          __glimpse_bridge__: true,
          ok: false,
          error: 'collect failed: ' + String(e),
        });
      });
      return true; // async response
    }
    if (message.kind === 'saved_tabs_spec_response') {
      // One tab's page-world answer to the saved_tabs_spec_request survey
      // (endpoint_id + alias + the stored render_spec blob, VERBATIM). Matched
      // to its collection by request_id; the row is located by sender.tab.id.
      // When every surveyed tab has answered, the collection finishes early.
      try {
        const p = (message.payload && typeof message.payload === 'object') ? message.payload : {};
        const tabId = (sender && sender.tab && sender.tab.id != null) ? sender.tab.id : null;
        const coll = pendingSavedTabsCollections.get(p.request_id);
        if (coll && tabId != null) {
          const row = coll.state.byTab.get(tabId);
          if (row && !row.responded) {
            row.responded = true;
            row.result = (p.result && typeof p.result === 'object') ? p.result : null;
            // The tab's OWN endpoint identity overwrites the provisional map value.
            if (typeof p.endpoint_id === 'string' && p.endpoint_id) row.endpoint_id = p.endpoint_id;
            if (typeof p.alias === 'string') row.alias = p.alias;
          }
          let allDone = true;
          coll.state.byTab.forEach((r) => { if (!r.responded) allDone = false; });
          if (allDone) coll.finish();
        }
        sendResponse({ __glimpse_bridge__: true, ok: true });
      } catch (e) {
        sendResponse({ __glimpse_bridge__: true, ok: false, error: String(e) });
      }
      return true;
    }
  }
  return false;
});

// Drop tabs from our registry as they close, and tell the broker to drop the
// corresponding endpoint so it no longer routes to a dead tab.
chrome.tabs.onRemoved.addListener((tabId) => {
  workflowyTabs.delete(tabId);
  const ep = tabToEndpoint.get(tabId);
  if (ep) {
    endpointToTab.delete(ep);
    tabToEndpoint.delete(tabId);
    if (ws && ws.readyState === WebSocket.OPEN) {
      try {
        ws.send(JSON.stringify({ action: 'endpoint_unregister', endpoint_id: ep }));
      } catch (e) { /* best-effort */ }
    }
  }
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
    // Option B: carry the SW's authoritative live endpoint roster on the
    // keepalive ping so the broker can reconcile away ghost endpoints (killed
    // tabs whose endpoint_unregister was lost). roster_complete gates whether
    // the broker may PRUNE from it (only after the post-connect settling
    // window); before that it refreshes last_seen but never prunes.
    ws.send(JSON.stringify({
      action: 'ping',
      source: 'glimpse-sw-keepalive',
      endpoint_roster: currentEndpointRoster(),
      roster_complete: rosterIsAuthoritative(),
    }));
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
