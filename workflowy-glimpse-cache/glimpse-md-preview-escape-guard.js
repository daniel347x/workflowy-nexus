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
    version: '3.16.6',
    isOpen: false,
    close: null,
    suppressUntil: 0,
    swallowNextEscapeKeyup: false,
    patchActive: false,
    lastEscapeSeenAt: 0,
    lastEscapeAction: '',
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
    state.lastEscapeSeenAt = Date.now();
    if (!state.isOpen) {
      state.lastEscapeAction = 'pass-through-keydown-not-open';
      return;
    }
    swallow(evt);
    state.lastEscapeAction = 'guard-keydown-close';
    closePreviewFromEscape();
  }

  function onKeyup(evt) {
    if (!isEscapeKeyEvent(evt)) return;
    state.lastEscapeSeenAt = Date.now();
    if (!state.swallowNextEscapeKeyup && !state.isOpen) {
      state.lastEscapeAction = 'pass-through-keyup-not-open';
      return;
    }
    swallow(evt);
    state.lastEscapeAction = 'guard-keyup-swallow';
    state.swallowNextEscapeKeyup = false;
    state.suppressUntil = Date.now() + 150;
  }

  // Strong guard: because Workflowy may register its own window/document
  // capture listeners before a late-loaded content script can act, this
  // document_start script monkey-patches future keydown/keyup listener
  // registration. Any Workflowy listener registered after this guard is
  // wrapped; while the Markdown preview is open, Escape is swallowed and
  // the original Workflowy handler is NOT invoked. This is intentionally
  // narrow: only keydown/keyup are wrapped, only Escape is intercepted,
  // and only while state.isOpen is true.
  function installAddEventListenerPatch() {
    if (EventTarget.prototype.__glimpseMdPreviewEscapePatched) return;
    const originalAdd = EventTarget.prototype.addEventListener;
    const originalRemove = EventTarget.prototype.removeEventListener;
    const wrapperByOriginal = new WeakMap();

    function getWrappedListener(type, listener) {
      if ((type !== 'keydown' && type !== 'keyup') || !listener) return listener;
      const listenerKind = typeof listener;
      if (listenerKind !== 'function' && !(listenerKind === 'object' && typeof listener.handleEvent === 'function')) {
        return listener;
      }
      let byType = wrapperByOriginal.get(listener);
      if (!byType) {
        byType = new Map();
        wrapperByOriginal.set(listener, byType);
      }
      if (byType.has(type)) return byType.get(type);

      const wrapped = function(evt) {
        if (isEscapeKeyEvent(evt)) {
          state.lastEscapeSeenAt = Date.now();
          if (type === 'keydown' && state.isOpen) {
            swallow(evt);
            state.lastEscapeAction = 'patched-keydown-close';
            closePreviewFromEscape();
            return;
          }
          if (type === 'keyup' && (state.swallowNextEscapeKeyup || state.isOpen)) {
            swallow(evt);
            state.lastEscapeAction = 'patched-keyup-swallow';
            state.swallowNextEscapeKeyup = false;
            state.suppressUntil = Date.now() + 150;
            return;
          }
        }
        if (typeof listener === 'function') {
          return listener.call(this, evt);
        }
        return listener.handleEvent.call(listener, evt);
      };
      byType.set(type, wrapped);
      return wrapped;
    }

    EventTarget.prototype.addEventListener = function(type, listener, options) {
      return originalAdd.call(this, type, getWrappedListener(type, listener), options);
    };

    EventTarget.prototype.removeEventListener = function(type, listener, options) {
      return originalRemove.call(this, type, getWrappedListener(type, listener), options);
    };

    try {
      Object.defineProperty(EventTarget.prototype, '__glimpseMdPreviewEscapePatched', {
        value: true,
        configurable: false,
        enumerable: false,
        writable: false,
      });
    } catch (e) {
      EventTarget.prototype.__glimpseMdPreviewEscapePatched = true;
    }
    state.patchActive = true;
  }

  installAddEventListenerPatch();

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
