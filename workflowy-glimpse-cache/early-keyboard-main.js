/**
 * Workflowy GLIMPSE Cache — Early MAIN-world keyboard ingress.
 *
 * Runs at document_start in MAIN world, before Workflowy's runtime scripts.
 * It exists for one proven boundary: Workflowy's earlier printable-key handler
 * stopImmediatePropagation()s 1/2 before any document_idle or console listener
 * (even window capture) can observe them. ISOLATED-world document_start was
 * also insufficient because propagation arbitration occurs in MAIN world.
 *
 * This file owns ZERO Apply semantics. While the private Apply popup exists it
 * captures only 1/2/Escape and emits one private CustomEvent. The later main
 * client owns group/options/action state and handles that event.
 */

(function installGlimpseEarlyKeyboardIngress() {
  'use strict';

  const VERSION = '1.0.0';
  const EVENT_NAME = '__glimpse_slice_apply_key__';
  const POPUP_ID = 'glimpse-sliceapply-popup';
  window.__GLIMPSE_EARLY_KEYBOARD_VERSION__ = VERSION;

  // @beacon[
  //   id=explorer@early-main-slice-apply-key-ingress,
  //   slice_labels=nexus--glimpse-extension,nexus--explorer,f8-expand,
  //   kind=ast,
  //   comment=Tiny document_start MAIN-world keyboard ingress for UUID Explorer slice-Apply 1/2/Escape. Real-browser proof: with native title tooltips removed and popup explicitly focused, an all-phase probe still saw zero printable-key events, establishing that Workflowy's MAIN runtime stopImmediatePropagation()s them before document_idle listeners. ISOLATED document_start was also insufficient. This script registers MAIN/window/capture before Workflowy, gates on #glimpse-sliceapply-popup, normalizes Digit/Numpad 1/2 + Escape, suppresses the original key, and synchronously emits __glimpse_slice_apply_key__. It owns ZERO Apply semantics; glimpse-cache-client.js sliceApplyDialogState is sole authority. Keydown normally closes popup synchronously, so paired keyup sees no popup and cannot double-fire.
  // ]
  function handleEarlySliceApplyKey(event) {
    if (!document.getElementById(POPUP_ID)) return;

    let key = event.key;
    if (event.code === 'Digit1' || event.code === 'Numpad1') key = '1';
    else if (event.code === 'Digit2' || event.code === 'Numpad2') key = '2';
    else if (event.code === 'Escape') key = 'Escape';
    if (key !== '1' && key !== '2' && key !== 'Escape') return;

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
