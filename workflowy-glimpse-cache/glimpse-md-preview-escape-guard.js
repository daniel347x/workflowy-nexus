/**
 * GLIMPSE Markdown Preview Escape Guard
 *
 * Loaded at document_start in the MAIN world so its Escape key listeners are
 * registered before Workflowy's own keyboard handlers. The late-loaded
 * glimpse-cache-client.js updates the shared state object below when the
 * Markdown preview popup opens/closes and installs the actual close callback.
 */
(function() {
  'use strict';

  const KEY = '__GLIMPSE_MD_PREVIEW_ESCAPE_GUARD__';
  if (window[KEY]) return;

  const state = {
    isOpen: false,
    close: null,
    suppressUntil: 0,
    swallowNextEscapeKeyup: false,
  };

  try {
    Object.defineProperty(window, KEY, {
      value: state,
      configurable: false,
      enumerable: false,
      writable: false,
    });
  } catch (e) {
    // Extremely defensive fallback if defineProperty is blocked somehow.
    window[KEY] = state;
  }

  function isEscapeKeyEvent(evt) {
    return !!evt && (
      evt.key === 'Escape' ||
      evt.key === 'Esc' ||
      evt.keyCode === 27 ||
      evt.which === 27
    );
  }

  function swallow(evt) {
    try { evt.stopPropagation(); } catch (e) { /* no-op */ }
    try { evt.stopImmediatePropagation(); } catch (e) { /* no-op */ }
    try { evt.preventDefault(); } catch (e) { /* no-op */ }
  }

  function closePreviewFromEscape() {
    state.suppressUntil = Date.now() + 350;
    state.swallowNextEscapeKeyup = true;
    if (typeof state.close === 'function') {
      try {
        state.close('escape');
      } catch (e) {
        // If the late close callback throws, still mark closed to avoid
        // trapping Escape forever.
        state.isOpen = false;
      }
    } else {
      state.isOpen = false;
    }
  }

  function onKeydown(evt) {
    if (!isEscapeKeyEvent(evt)) return;
    if (!state.isOpen) return;
    swallow(evt);
    closePreviewFromEscape();
  }

  function onKeyup(evt) {
    if (!isEscapeKeyEvent(evt)) return;
    if (!state.swallowNextEscapeKeyup && !state.isOpen) return;
    swallow(evt);
    state.swallowNextEscapeKeyup = false;
    state.suppressUntil = Date.now() + 150;
  }

  // Register on window at capture phase as early as possible. Also register
  // document-level capture/bubble fallbacks once document exists; these are
  // mostly belt-and-suspenders, but harmless and useful if Workflowy changes
  // its event wiring.
  window.addEventListener('keydown', onKeydown, true);
  window.addEventListener('keyup', onKeyup, true);

  function addDocumentFallbacks() {
    if (!document || document.__glimpseMdPreviewEscapeGuardDocListeners) return;
    document.__glimpseMdPreviewEscapeGuardDocListeners = true;
    document.addEventListener('keydown', onKeydown, true);
    document.addEventListener('keyup', onKeyup, true);
    document.addEventListener('keydown', onKeydown, false);
    document.addEventListener('keyup', onKeyup, false);
  }

  if (document) {
    addDocumentFallbacks();
  } else {
    window.addEventListener('DOMContentLoaded', addDocumentFallbacks, { once: true });
  }
})();
