/**
 * Workflowy GLIMPSE Cache - Content Script Bridge (ISOLATED world)
 *
 * Tiny relay between:
 *   - The main-world page client (glimpse-cache-client.js), which talks via
 *     window.postMessage with sentinel { __glimpse_bridge__: true }
 *   - The extension service worker (background.js), which owns the actual
 *     WebSocket to ws://localhost:8765 and talks via chrome.runtime.sendMessage.
 *
 * This file is intentionally minimal. It performs strict sentinel checks
 * on both sides and forwards transparently. ONE tightly-scoped input-ingress
 * exception lives here by architectural necessity: document_start window-
 * capture for the UUID Explorer slice-Apply dialog's 1/2/Escape keys. The
 * MAIN client loads at document_idle, after Workflowy's editor has already
 * installed a window listener that stopImmediatePropagation()s printable keys;
 * therefore no late MAIN-world or console listener can observe those keys
 * (proven by the all-phase [SLICE-KEY-PROBE], Aug 2026). This bridge captures
 * them before Workflowy and relays only {key, phase}; ALL action semantics
 * remain in glimpse-cache-client.js.
 */

'use strict';

const BRIDGE_SENTINEL = '__glimpse_bridge__';

// ---------------------------------------------------------------------------
// EARLY keyboard ingress — slice-group Apply dialog (document_start)
// ---------------------------------------------------------------------------
// @beacon[
//   id=explorer@early-slice-apply-key-ingress,
//   slice_labels=nexus--glimpse-extension,nexus--explorer,f8-expand,
//   kind=ast,
//   comment=document_start ISOLATED-world keyboard ingress for the UUID Explorer slice-group Apply dialog. A real-browser all-phase probe proved Workflowy's earlier window listener stopImmediatePropagation()s printable 1/2 before ANY document_idle MAIN-world or console listener (even window capture) can observe them. This early listener runs before Workflowy's application scripts, checks only for #glimpse-sliceapply-popup, captures 1/2/Escape on BOTH keydown+keyup, suppresses Workflowy handling, and relays the normalized {key,phase} to the MAIN client via a strict-sentinel isolated-to-page postMessage. It knows no group/options/action semantics; openSliceApplyDialog's sliceApplyDialogState remains the sole action authority. Dual legs are idempotent because the first accepted message closes the dialog/state.
// ]
function handleEarlySliceApplyKey(event) {
  // Shared DOM is the cross-world gate. When the private popup is absent this
  // handler is a zero-effect return for every Workflowy keypress.
  if (!document.getElementById('glimpse-sliceapply-popup')) return;

  let key = event.key;
  // Normalize physical digit/numpad keys too, insulating the private menu from
  // keyboard-layout spelling differences in KeyboardEvent.key.
  if (event.code === 'Digit1' || event.code === 'Numpad1') key = '1';
  else if (event.code === 'Digit2' || event.code === 'Numpad2') key = '2';
  else if (event.code === 'Escape') key = 'Escape';
  if (key !== '1' && key !== '2' && key !== 'Escape') return;

  // We registered at document_start on WINDOW capture, before Workflowy's app
  // scripts. Consume the private modal key here so its editor cannot type it or
  // stop it before our MAIN client hears the relayed message.
  event.preventDefault();
  event.stopPropagation();
  if (typeof event.stopImmediatePropagation === 'function') {
    event.stopImmediatePropagation();
  }

  window.postMessage(
    {
      [BRIDGE_SENTINEL]: true,
      direction: 'isolated-to-page',
      kind: 'slice_apply_key',
      key,
      phase: event.type,
    },
    '*'
  );
}

// BOTH legs match the established popup hotkey defense. Usually keydown wins;
// if a browser reserves it unusually, keyup remains. MAIN closes state on the
// first message, so the paired second message cannot execute twice.
window.addEventListener('keydown', handleEarlySliceApplyKey, true);
window.addEventListener('keyup', handleEarlySliceApplyKey, true);

// ---------------------------------------------------------------------------
// Page (main world) → Service Worker
// ---------------------------------------------------------------------------
window.addEventListener('message', (event) => {
  // Strict origin + window-source check: only accept messages posted from
  // the same window. Cross-frame messages are dropped.
  if (event.source !== window) return;
  const msg = event.data;
  if (!msg || msg[BRIDGE_SENTINEL] !== true) return;
  if (msg.direction !== 'page-to-sw') return;

  // Relay to the service worker. The SW responds via sendResponse, which we
  // pipe back to the page as a separate postMessage so the main-world
  // client's request/response logic stays callback-friendly.
  const correlationId = msg.correlationId;
  try {
    chrome.runtime.sendMessage(msg, (response) => {
      if (chrome.runtime.lastError) {
        // Service worker hadn't woken in time, or some other transient.
        // Tell the page so its readyState logic can react.
        window.postMessage(
          {
            [BRIDGE_SENTINEL]: true,
            direction: 'sw-to-page',
            correlationId,
            payload: {
              type: 'bridge_response',
              ok: false,
              readyState: WebSocket.CLOSED,
              error: chrome.runtime.lastError.message,
            },
          },
          '*'
        );
        return;
      }
      // Forward any non-internal fields from the SW response transparently
      // alongside the standard bridge envelope. This lets handlers (e.g.
      // get_hotkey_config) receive arbitrary structured data through the
      // same channel without each new action kind needing a bridge edit.
      const innerPayload = {
        type: 'bridge_response',
        ok: response ? response.ok !== false : true,
      };
      // IMPORTANT: readyState is a TRANSPORT/LIFECYCLE signal, not a generic
      // response field. Only include it when the service worker explicitly
      // returned a numeric readyState (query_state / request_connect / send).
      // Many unrelated extension bridge calls (e.g. set_extension_setting from
      // the docked modal) legitimately return no readyState. The old default
      // here was WebSocket.CLOSED, which made the page-side BridgeSocket treat
      // a harmless storage-write ack as a real socket close, detach its
      // listener, and orphan in-flight modal render requests. That is why the
      // modal saw bogus WebSocket timeouts while F3/F12/GLIMPSE appeared stable.
      if (response && typeof response.readyState === 'number') {
        innerPayload.readyState = response.readyState;
      }
      if (response && typeof response === 'object') {
        for (const k of Object.keys(response)) {
          if (k === '__glimpse_bridge__' || k === 'ok' || k === 'readyState') continue;
          innerPayload[k] = response[k];
        }
      }
      window.postMessage(
        {
          [BRIDGE_SENTINEL]: true,
          direction: 'sw-to-page',
          correlationId,
          payload: innerPayload,
        },
        '*'
      );
    });
  } catch (e) {
    // Extension context invalidated (e.g., extension reloaded). Tell the
    // page; it will keep retrying via its reconnect timer.
    window.postMessage(
      {
        [BRIDGE_SENTINEL]: true,
        direction: 'sw-to-page',
        correlationId,
        payload: {
          type: 'bridge_response',
          ok: false,
          readyState: WebSocket.CLOSED,
          error: String(e),
        },
      },
      '*'
    );
  }
});

// ---------------------------------------------------------------------------
// Service Worker → Page (main world)
// ---------------------------------------------------------------------------
chrome.runtime.onMessage.addListener((message, _sender, _sendResponse) => {
  if (!message || message[BRIDGE_SENTINEL] !== true) return false;
  if (message.direction !== 'sw-to-page') return false;

  // Forward to the main-world client. The page-side listener filters by
  // the same sentinel so unrelated postMessages on the workflowy.com tab
  // are ignored.
  window.postMessage(
    {
      [BRIDGE_SENTINEL]: true,
      direction: 'sw-to-page',
      payload: message.payload,
    },
    '*'
  );
  return false;
});

// Signal page presence so the SW can register this tab (and so the SW gets
// a chance to wake from idle if it had ticked over).
try {
  chrome.runtime.sendMessage({
    [BRIDGE_SENTINEL]: true,
    direction: 'page-to-sw',
    kind: 'query_state',
  });
} catch (e) {
  // No-op; the SW will see us when the page posts its first real message.
}
