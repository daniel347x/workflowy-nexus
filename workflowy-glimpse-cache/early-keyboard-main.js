/**
 * Workflowy GLIMPSE Cache — Early MAIN-world keyboard ingress.
 *
 * Runs at document_start in MAIN world, before Workflowy's runtime scripts.
 * It exists for one proven boundary: on Dan's Chrome/Workflowy setup the
 * physical number-row `2` produces no capturable KeyboardEvent at all (the
 * index-0 MAIN/document_start listener is installed and sees Escape/Alt, but
 * never Digit2). The dialog therefore uses the reliably delivered A/B keys.
 *
 * This file owns ZERO Apply semantics. While the private Apply popup exists it
 * captures only A/B/Escape and emits one private CustomEvent. The later main
 * client owns group/options/action state and handles that event.
 */

(function installGlimpseEarlyKeyboardIngress() {
  'use strict';

  const VERSION = '1.1.0';
  const EVENT_NAME = '__glimpse_slice_apply_key__';
  const POPUP_ID = 'glimpse-sliceapply-popup';
  window.__GLIMPSE_EARLY_KEYBOARD_VERSION__ = VERSION;

  // @beacon[
  //   id=explorer@early-main-slice-apply-key-ingress,
  //   slice_labels=nexus--glimpse-extension,nexus--explorer,f8-expand,
  //   kind=ast,
  //   comment=Tiny MAIN/document_start ingress for UUID Explorer slice-Apply A/B/Escape. Exhaustive real-browser proof: this index-0 listener loads first and receives Escape/Alt, but Dan's physical number-row 2 produces NO KeyboardEvent in the Workflowy page at all (not merely propagation loss), so the UI deliberately switched from unavailable 1/2 to reliably delivered A/B. While #glimpse-sliceapply-popup exists, normalize KeyA/KeyB + Escape, suppress the original, and synchronously emit __glimpse_slice_apply_key__. Owns ZERO Apply semantics; glimpse-cache-client.js sliceApplyDialogState is sole authority. Keydown normally closes popup synchronously, so paired keyup sees no popup and cannot double-fire.
  // ]
  function handleEarlySliceApplyKey(event) {
    if (!document.getElementById(POPUP_ID)) return;

    let key = event.key;
    if (event.code === 'KeyA' || String(event.key).toLowerCase() === 'a') key = 'A';
    else if (event.code === 'KeyB' || String(event.key).toLowerCase() === 'b') key = 'B';
    else if (event.code === 'Escape') key = 'Escape';
    if (key !== 'A' && key !== 'B' && key !== 'Escape') return;

    event.preventDefault();
    event.stopPropagation();
    if (typeof event.stopImmediatePropagation === 'function') {
      event.stopImmediatePropagation();
    }

    try {
      console.log(`[GLIMPSE Early Keyboard v${VERSION}] captured '${key}' via ${event.type}`);
    } catch (_error) { /* diagnostic only */ }

    // dispatchEvent is synchronous. The main client closes/removes the popup
    // before this returns, so keyup later fails the POPUP_ID gate.
    window.dispatchEvent(new CustomEvent(EVENT_NAME, {
      detail: { key, phase: event.type, ingress_version: VERSION },
    }));
  }

  window.addEventListener('keydown', handleEarlySliceApplyKey, true);
  window.addEventListener('keyup', handleEarlySliceApplyKey, true);

  try {
    console.log(`[GLIMPSE Early Keyboard v${VERSION}] installed at document_start MAIN`);
  } catch (_error) { /* diagnostic only */ }
})();
