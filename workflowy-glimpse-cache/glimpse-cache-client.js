/**
 * Workflowy GLIMPSE Cache - Standalone WebSocket Client
 * 
 * Injected directly into Workflowy desktop app (Electron).
 * No Chrome extension APIs - pure WebSocket + DOM extraction.
 */

(function() {
  'use strict';

  const GLIMPSE_VERSION = '3.54.0';
  console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Standalone client initializing...`);

  // ─────────────────────────────────────────────────────────────────────────
  // @beacon[
  //   id=glimpse-ext@interactive-reply-timeout,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=SINGLE source of truth for the interactive client<->server WS reply-timeout (how long a client-initiated round trip waits for its correlated reply before resolve(null)). Shared by ALL SIX interactive round-trip helpers -- requestSliceModalRender (Apply/per-row/multi-select), requestMarkdownModalRender (live-DOM modal), requestCompileSliceSearch, requestAnchorListForWidget, the scoped Lightning Rod, and the F8 expansion plan -- so the ceiling can never drift between them. Raised from 12s to 30s (Dan) because a genuinely large server render can legitimately exceed 12s. DISTINCT from: the push path's generous 180000ms leak-cap (a ~minute-long render is decoupled from the MCP ack), and MODAL_KEEPALIVE_MS=12000 (the SW keepalive, which MUST stay < ~30s MV3 idle-eviction and is NOT a reply timeout).,
  // ]
  const INTERACTIVE_WS_REPLY_TIMEOUT_MS = 30000;
  // Shared absolute ceiling for generated cache renders (large lens refreshes,
  // pushed scopes, and row re-projections). Socket closure still settles the
  // promise immediately; this is only a live-but-never-replied leak cap.
  const CACHE_RENDER_LONG_TIMEOUT_MS = 180000;
  // ─────────────────────────────────────────────────────────────────────────

  // ─────────────────────────────────────────────────────────────────────────
  // mdTrace — TEMPORARY docked-Markdown-modal diagnostic trace (Opus 4.8 +
  // Dan, 2026). Zero behavior change; PURE logging. Added to capture ONE real
  // spontaneous 'WebSocket unavailable' wipe and ONE real false cache-mismatch
  // / scroll-down warning BEFORE redesigning the transport-vs-render seam
  // (per the ARCH-FIX anchor's 'capture before patching' directive). Every
  // content-affecting and transport-transition site in the docked-modal path
  // calls this. Gated OFF by default so it costs nothing when unused.
  //
  // TURN ON (from the Workflowy page DevTools console, no reload):
  //     window.__MD_MODAL_TRACE__ = true;
  // TURN OFF:
  //     window.__MD_MODAL_TRACE__ = false;
  // The captured rows print as '[MD-MODAL-TRACE]' with a snapshot of the
  // render/transport state at that instant. REMOVE this helper + its call
  // sites once the redesign lands.
  // ─────────────────────────────────────────────────────────────────────────
  function mdTrace(event, data) {
    try {
      if (!window.__MD_MODAL_TRACE__) return;
      const selRow = (typeof dockedListRows !== 'undefined' && dockedListRows)
        ? dockedListRows[dockedSelectedIndex]
        : null;
      console.log('[MD-MODAL-TRACE]', JSON.stringify({
        t: Date.now(),
        event,
        gen: (typeof dockedRenderGeneration !== 'undefined') ? dockedRenderGeneration : null,
        selIdx: (typeof dockedSelectedIndex !== 'undefined') ? dockedSelectedIndex : null,
        selUuid: (selRow && selRow.uuid) || null,
        goodUuid: (typeof dockedRenderedGoodUuid !== 'undefined') ? (dockedRenderedGoodUuid || null) : null,
        mode: (typeof dockedServerRenderMode !== 'undefined') ? dockedServerRenderMode : null,
        frozen: (typeof dockedFrozen !== 'undefined') ? !!dockedFrozen : null,
        wsState: (typeof ws !== 'undefined' && ws) ? ws.readyState : null,
        rootUuid: (typeof dockedRootUuid !== 'undefined') ? (dockedRootUuid || null) : null,
        ...(data || {}),
      }));
    } catch (e) {
      // Never let tracing throw into the traced path.
    }
  }

  // ─────────────────────────────────────────────────────────────────────────
  // BridgeSocket — drop-in polyfill that mimics the WebSocket interface but
  // proxies all traffic through the extension's service worker via
  // window.postMessage <-> content-bridge.js <-> chrome.runtime.sendMessage.
  //
  // The actual WebSocket to ws://localhost:8765 lives in background.js (the
  // extension service worker), which is not subject to Chrome's Private
  // Network Access restrictions the way an https://workflowy.com page would
  // be. The page-context client just sees a WebSocket-shaped object.
  //
  // Interface compatibility: readyState (mirrors SW-reported state),
  // send(jsonString), onopen/onmessage/onerror/onclose setters. Static
  // constants like WebSocket.OPEN are read from the global WebSocket class,
  // unchanged.
  // ─────────────────────────────────────────────────────────────────────────
  const BRIDGE_SENTINEL = '__glimpse_bridge__';

  class BridgeSocket {
    constructor() {
      this.readyState = WebSocket.CONNECTING;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.onclose = null;

      this._messageListener = (event) => this._handlePageMessage(event);
      window.addEventListener('message', this._messageListener);

      // Ask the service worker for an initial state snapshot — and trigger a
      // connect attempt if it isn't already up. If the SW is already connected,
      // we'll get back readyState=OPEN and synthesize an 'open' event so the
      // page's onopen handler fires identically to a real WebSocket lifecycle.
      try {
        window.postMessage(
          {
            [BRIDGE_SENTINEL]: true,
            direction: 'page-to-sw',
            kind: 'request_connect',
            correlationId: 'bridge-init',
          },
          '*'
        );
      } catch (e) {
        // Will retry via the page-level reconnect loop.
      }
    }

    _handlePageMessage(event) {
      if (event.source !== window) return;
      const msg = event.data;
      if (!msg || msg[BRIDGE_SENTINEL] !== true) return;
      if (msg.direction !== 'sw-to-page') return;
      const payload = msg.payload;
      if (!payload) return;

      if (payload.type === 'ws_message') {
        if (typeof this.onmessage === 'function') {
          try {
            this.onmessage({ data: payload.data });
          } catch (e) {
            console.error('[GLIMPSE Cache] onmessage handler threw:', e);
          }
        }
        return;
      }

      if (payload.type === 'bridge_event') {
        if (payload.event === 'open') {
          this.readyState = WebSocket.OPEN;
          try { mdTrace('bridge_event.open'); } catch (e) { /* trace-safe */ }
          if (typeof this.onopen === 'function') {
            try { this.onopen({}); } catch (e) { console.error('[GLIMPSE Cache] onopen threw:', e); }
          }
        } else if (payload.event === 'close') {
          this.readyState = WebSocket.CLOSED;
          try { mdTrace('bridge_event.close'); } catch (e) { /* trace-safe */ }
          if (typeof this.onclose === 'function') {
            try { this.onclose({}); } catch (e) { console.error('[GLIMPSE Cache] onclose threw:', e); }
          }
          window.removeEventListener('message', this._messageListener);
        }
        return;
      }

      if (payload.type === 'bridge_response') {
        // Synthesize lifecycle events from response-state if we haven't yet
        // emitted them. This catches the case where the SW was already
        // connected before this BridgeSocket existed — no separate 'open'
        // bridge_event will fire, so we promote ourselves to OPEN here.
        if (typeof payload.readyState === 'number') {
          const prevState = this.readyState;
          this.readyState = payload.readyState;
          if (prevState !== payload.readyState) {
            try { mdTrace('bridge_response.readyState', { prevState, newState: payload.readyState }); } catch (e) { /* trace-safe */ }
          }
          if (
            prevState !== WebSocket.OPEN &&
            payload.readyState === WebSocket.OPEN &&
            typeof this.onopen === 'function'
          ) {
            try { this.onopen({}); } catch (e) { console.error('[GLIMPSE Cache] onopen threw:', e); }
          }
          if (
            prevState === WebSocket.OPEN &&
            payload.readyState !== WebSocket.OPEN &&
            typeof this.onclose === 'function'
          ) {
            try { this.onclose({}); } catch (e) { console.error('[GLIMPSE Cache] onclose threw:', e); }
            window.removeEventListener('message', this._messageListener);
          }
        }
        return;
      }
    }

    send(data) {
      // Mirror native WebSocket.send semantics: if not open, native sockets
      // throw a DOMException 'InvalidStateError'. We surface the same shape
      // so existing try/catch sites behave identically.
      if (this.readyState !== WebSocket.OPEN) {
        throw new DOMException(
          'BridgeSocket is not open: readyState ' + this.readyState,
          'InvalidStateError'
        );
      }
      try {
        window.postMessage(
          {
            [BRIDGE_SENTINEL]: true,
            direction: 'page-to-sw',
            kind: 'send',
            payload: data,
          },
          '*'
        );
      } catch (e) {
        console.error('[GLIMPSE Cache] BridgeSocket.send postMessage threw:', e);
        throw e;
      }
    }

    close() {
      // Cooperative close — we cannot actually close the SW's WebSocket from
      // here (that's a global resource). Just detach our listener and mark
      // ourselves closed so the page logic moves on. The page's reconnect
      // timer will create a fresh BridgeSocket which will pick the SW's
      // current state back up.
      this.readyState = WebSocket.CLOSED;
      try {
        window.removeEventListener('message', this._messageListener);
      } catch (e) { /* no-op */ }
      if (typeof this.onclose === 'function') {
        try { this.onclose({}); } catch (e) { /* no-op */ }
      }
    }
  }

  let ws = null;
  let reconnectInterval = null;
  let isConnecting = false;

  // ─────────────────────────────────────────────────────────────────────────
  // Hotkey config
  // ─────────────────────────────────────────────────────────────────────────
  // Active hotkey bindings. Starts as built-in defaults (so the very first
  // few keystrokes after page load still work, before the SW has
  // responded), then gets replaced with the SW-merged config the moment
  // the bridge response arrives. Live-updated when the user changes a
  // binding in the options page (broadcast via hotkey_config from the SW).
  //
  // The GlimpseHotkeys global comes from hotkeys-shared.js, which the
  // manifest loads BEFORE this file in the main world.
  let hotkeyConfig = (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.defaultHotkeyConfig)
    ? GlimpseHotkeys.defaultHotkeyConfig()
    : {
        uuid_copy_verbose: 'F2',
        uuid_copy_compact: 'F3',
        uuid_copy_bare: 'F4',
        expand_nexus_roots: 'F8',
        open_in_windsurf: 'F9',
        toggle_marker_tag: 'Ctrl+F10',
        cartographer_popup: 'Ctrl+F12',
        markdown_preview_close: 'Ctrl+F1',
        command_palette: 'Ctrl+Shift+K',
        toggle_deck: 'Alt+N',
      };

  let extensionSettings = (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.mergeExtensionSettings)
    ? GlimpseHotkeys.mergeExtensionSettings({})
    : {
        max_glimpse_payload_kb: 500,
        expand_tag_prefixes: ['wfy-'],
        // Mirror the merged-default group model in the (rare) no-shared-module
        // fallback so getExpandTagPrefixes()'s group path still resolves.
        expand_groups: [{ id: 'grp-default', name: 'default', prefixes: ['wfy-'] }],
        active_group: 'grp-default',
        marker_tags: ['wfy-\uD83C\uDFF7\uFE0F'],
      };

  // @carto-group id=client-group-0 label="Group number zero"

  // @beacon[
  //   id=auto-beacon@__lambdao_1.matchesHotkey-8w6o,
  //   role=function matchesHotkey(event, binding),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  function matchesHotkey(event, binding) {
    if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.matchesHotkey) {
      return GlimpseHotkeys.matchesHotkey(event, binding);
    }
    // Defensive fallback if shared module didn't load.
    return !!event && event.key === binding;
  }

  // Ask the service worker for the current hotkey config and adopt the
  // returned value. Idempotent and safe to call multiple times.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestHotkeyConfig-bcte,
  //   role=function requestHotkeyConfig(),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  function requestHotkeyConfig() {
    try {
      const listener = (ev) => {
        if (ev.source !== window) return;
        const m = ev.data;
        if (!m || m[BRIDGE_SENTINEL] !== true) return;
        if (m.direction !== 'sw-to-page') return;
        const p = m.payload;
        if (!p) return;
        // Either a direct response to our request OR a broadcast.
        if (p.type === 'bridge_response' && m.correlationId === 'hotkey-init' && p.config) {
          window.removeEventListener('message', listener);
          adoptHotkeyConfig(p.config);
          if (p.settings) {
            adoptExtensionSettings(p.settings);
          }
        }
      };
      window.addEventListener('message', listener);
      window.postMessage(
        {
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'get_hotkey_config',
          correlationId: 'hotkey-init',
        },
        '*'
      );
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] requestHotkeyConfig failed:`, e);
    }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.adoptHotkeyConfig-5odg,
  //   role=function adoptHotkeyConfig(incoming),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  function adoptHotkeyConfig(incoming) {
    if (!incoming || typeof incoming !== 'object') return;
    if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.mergeHotkeyConfig) {
      hotkeyConfig = GlimpseHotkeys.mergeHotkeyConfig(incoming);
    } else {
      hotkeyConfig = Object.assign({}, hotkeyConfig, incoming);
    }
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Hotkey config updated:`, hotkeyConfig);
  }


  // STEP 4 (WSLIVE) instrumentation for the PAGE leg. Silent unless the
  // wslive_verbose extension setting is on (adopted in adoptExtensionSettings).
  // Correlated [wslive] lines carry the endpoint_id so the page-side of a
  // reap -> ghost -> re-register chain can be matched to the SW + broker legs.
  let wsliveVerbose = false;
  function logWslive(msg) {
    if (wsliveVerbose) {
      try { console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}][wslive] ${msg}`); }
      catch (e) { /* ignore */ }
    }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.adoptExtensionSettings-y85j,
  //   role=function adoptExtensionSettings(incoming),
  //   slice_labels=nexus--config,
  //   kind=ast,
  // ]
  function adoptExtensionSettings(incoming) {
    if (!incoming || typeof incoming !== 'object') return;
    if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.mergeExtensionSettings) {
      extensionSettings = GlimpseHotkeys.mergeExtensionSettings(incoming);
    } else {
      extensionSettings = Object.assign({}, extensionSettings, incoming);
    }
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Extension settings updated:`, extensionSettings);
    // STEP 4 (WSLIVE): adopt the wslive_verbose flag for the page leg's
    // correlated instrumentation (silent by default; see logWslive).
    try {
      const _v = extensionSettings && extensionSettings.wslive_verbose;
      wsliveVerbose = _v === true || _v === 'true' || _v === 1 || _v === '1';
    } catch (e) { wsliveVerbose = false; }
    // The 'rename_tab_with_alias' setting may have just changed; re-apply the
    // tab-title state so toggling the option in the Options page takes effect
    // live (renaming now, or releasing the title if the user turned it off).
    // Guarded with typeof so the very first settings adoption (which may land
    // before applyTabTitleFromAlias is defined in source order at parse time)
    // never throws. In practice the function is hoisted, but this is belt-and-
    // suspenders against load-order surprises.
    try {
      if (typeof applyTabTitleFromAlias === 'function') applyTabTitleFromAlias();
    } catch (e) { /* ignore */ }
    // The docked-panel top offset may have just changed; re-apply it live so
    // toggling md_preview_dock_top_offset_px in the Options page moves the
    // panel immediately (no reload). No-op if the panel isn't built yet.
    try {
      if (typeof applyDockTopOffset === 'function') applyDockTopOffset();
    } catch (e) { /* ignore */ }
    // The F8 expand GROUPS / active group may have just changed (initial load,
    // an edit in the options page, or a sibling tab's edit broadcast here).
    // Repaint the drawers that read settings (Slices, Tabs, Rod, and Settings
    // with its read-only global tags) and re-apply theme + layout. No-op until
    // the deck is mounted. getExpandTagPrefixes() already reads the
    // freshly-merged extensionSettings, so F8 itself needs no extra wiring.
    try {
      if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) {
        GlimpseUI.refreshDrawer('slices'); GlimpseUI.refreshDrawer('tabs'); GlimpseUI.refreshDrawer('rod'); GlimpseUI.refreshDrawer('settings');
        GlimpseUI.applyTheme(); GlimpseUI.applyLayout();
      }
    } catch (e) { /* ignore */ }
    // Repaint the dock ribbon's sort widget from the per-tab modal state. (The
    // sort mode/dir are per-tab session state now, NOT synced settings, so a
    // settings broadcast never changes them — this repaint is a harmless,
    // idempotent belt-and-suspenders kept alongside the other broadcast
    // re-syncs.) No-op until the dock is built.
    try {
      if (typeof dockedSortWidgetRefresh === 'function') dockedSortWidgetRefresh();
    } catch (e) { /* ignore */ }
    // Likewise repaint the headings-only toggle / `since` field + footer from
    // the per-tab modal state (also per-tab session state now, not synced).
    // No-op until the dock is built.
    try {
      if (typeof dockedSinceHeadingsRefresh === 'function') dockedSinceHeadingsRefresh();
    } catch (e) { /* ignore */ }
    try {
      if (typeof dockedStatusFooterRefresh === 'function') dockedStatusFooterRefresh();
    } catch (e) { /* ignore */ }
  }

  // Listen for unsolicited hotkey_config broadcasts from the SW (sent
  // whenever chrome.storage.sync changes — i.e., the user just edited
  // a binding in the options page).
  window.addEventListener('message', (ev) => {
    if (ev.source !== window) return;
    const m = ev.data;
    if (!m || m[BRIDGE_SENTINEL] !== true) return;
    if (m.direction !== 'sw-to-page') return;
    const p = m.payload;
    if (!p) return;
    if (p.type === 'hotkey_config') {
      adoptHotkeyConfig(p.config);
    } else if (p.type === 'extension_settings') {
      adoptExtensionSettings(p.settings);
    } else if (p.type === 'saved_tabs_spec_request') {
      // Saved Tabs (Tier-0) cross-tab export survey: the SW asks EVERY
      // Workflowy tab for its stored modal render spec. Answer from the ONE
      // shared builder the ⚡/⌖ button and the render_spec='modal' leaf query
      // use — extension-internal plumbing, never the server wire.
      try { handleSavedTabsSpecRequest(p); } catch (e) {
        console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved_tabs_spec_request failed:`, e);
      }
    } else if (p.type === 'saved_tabs_drive_apply') {
      // Saved Tabs (Tier-2) DRIVE apply (spec [ap:7S217K] §6 receiver): the
      // SW delivered ONE entry (alias + spec) to this freshly created tab.
      // Apply through the ONE shared funnel and post the terminal
      // saved_tabs_drive_apply_response over the page-to-sw bridge —
      // extension-internal plumbing, never the server wire. The receiver
      // ALWAYS answers (bounded by the apply's own long render timeout plus
      // the socket-death settle, P7); this .catch is a last-resort breadcrumb.
      handleSavedTabsDriveApply(p).catch((e) => {
        console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved_tabs_drive_apply failed:`, e);
      });
    } else if (p.type === 'saved_tabs_drive_progress') {
      // Saved Tabs (Tier-2) DRIVE progress (spec [ap:7S217K] §6/§9, unit T2B):
      // the SW PUSHES per-entry transitions + the terminal summary for the
      // drive THIS tab started. Paint into the open import dialog's console
      // rows and through setSavedTabsStatus (the ONE status writer, P11) —
      // extension-internal plumbing, never the server wire. Pushed, never
      // polled (§9.9); this .catch is a last-resort breadcrumb.
      try { handleSavedTabsDriveProgress(p); } catch (e) {
        console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved_tabs_drive_progress failed:`, e);
      }
    }
  });
  
  function getSerializedByteLength(s) {
    try {
      if (typeof TextEncoder !== 'undefined') {
        return new TextEncoder().encode(s).length;
      }
    } catch (e) {
      // Fall through to Blob / length estimate.
    }
    try {
      return new Blob([s]).size;
    } catch (e) {
      // Fallback: approximate UTF-16 string as up to 2 bytes per code unit.
      return s.length * 2;
    }
  }

  const WS_URL = 'ws://localhost:8765';
  const RECONNECT_DELAY = 3000; // 3 seconds
  const F12_POPUP_ENABLED = true;
  const F12_BULK_VISIBLE_APPLY_ENABLED = true;
  // @beacon-close[
  //   id=glimpse-loading@standalone-client-config,
  // ]

  // ------------------------------------------------------------
  // 🔎 NEXUS-ROOT EXPANSION HELPERS (#nexus-- tags)
  // ------------------------------------------------------------

  // REMOVED: Obsolete expandSubtreeSafeById with isExpanded guard.
  // The working version (below) unconditionally calls WF.expandItem(item)
  // to handle tag-filtered views where isExpanded=true but children are
  // only partially visible.

  // Extract Workflowy UUID from a DOM node representing a bullet row
  // @beacon[
  //   id=auto-beacon@__lambdao_1.extractItemIdFromDomNode-c4c2,
  //   role=__lambdao_1.extractItemIdFromDomNode,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function extractItemIdFromDomNode(node) {
    if (!node) return null;
    const id = node.getAttribute('projectid');
    if (id) return id;
    // Fallback: in case of short IDs, try WF.shortIdToId
    const shortId = node.getAttribute('data-projectid');
    if (shortId && WF.shortIdToId) {
      try {
        return WF.shortIdToId(shortId);
      } catch (e) {
        console.warn('[GLIMPSE Cache] Failed to convert shortId to UUID:', e);
      }
    }
    return null;
  }

  // Return the active list of expand-tag prefixes (canonical, '#'-less form),
  // read live from the user-configurable extension settings so changes made in
  // the options page take effect on the very next F8 without a reload. Falls
  // back to the shipped default ['wfy-'] if settings are somehow unpopulated.
  // @beacon[
  //   id=auto-beacon@getExpandTagPrefixes,
  //   role=function getExpandTagPrefixes(),
  //   slice_labels=slices,live-dom,
  //   kind=ast,
  // ]
  function getExpandTagPrefixes() {
    // F8 now acts on the ACTIVE GROUP's prefixes (July 2026). The single
    // source of truth lives in hotkeys-shared.js so the SW, options page, and
    // this client all resolve identically; it normalizes on the fly (auto-
    // creates a 'default' group ['wfy-'] if none exist, resolves active_group
    // by id, falls back to ['wfy-'] only if everything is empty). Because
    // adoptExtensionSettings re-merges on every settings broadcast, switching
    // the active group in the widget takes effect on the very next F8 with no
    // reload — exactly like the old flat-list edit did.
    try {
      if (typeof GlimpseHotkeys !== 'undefined'
          && GlimpseHotkeys.activeExpandPrefixesFromSettings) {
        return GlimpseHotkeys.activeExpandPrefixesFromSettings(extensionSettings);
      }
    } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] getExpandTagPrefixes group resolve failed:`, e);
    }
    // Defensive fallback if the shared module is somehow unavailable: try the
    // active group inline, then the legacy flat list, then the shipped prefix.
    try {
      const s = extensionSettings || {};
      const groups = Array.isArray(s.expand_groups) ? s.expand_groups : [];
      if (groups.length) {
        const active = groups.find((g) => g && g.id === s.active_group) || groups[0];
        if (active && Array.isArray(active.prefixes) && active.prefixes.length) {
          return active.prefixes;
        }
      }
      if (Array.isArray(s.expand_tag_prefixes) && s.expand_tag_prefixes.length) {
        return s.expand_tag_prefixes;
      }
    } catch (e) { /* ignore */ }
    return ['wfy-'];
  }

  // Does a single tag token (e.g. "#wfy-overview" or, for older/plain-text
  // structures, "wfy-overview") begin with any configured expand prefix?
  // The stored prefixes are '#'-less, so we strip a leading '#' off the tag
  // token before comparing.
  // @beacon[
  //   id=auto-beacon@tagTokenMatchesExpandPrefix,
  //   role=function tagTokenMatchesExpandPrefix(token),
  //   slice_labels=slices,live-dom,
  //   kind=ast,
  //   comment=Test whether one tag token begins with any configured F8 expand prefix (strips a leading '#' before comparing),
  // ]
  function tagTokenMatchesExpandPrefix(token) {
    // ⚠️ INTENTIONALLY naked startsWith -- do NOT add the slice-family hyphen-
    // boundary rule here. This is the F8 EXPAND-PREFIX detector: it decides
    // which visible ROOTS carry an expand prefix (default 'wfy-') so the F8
    // gesture surfaces them. Expand prefixes are meant to match broadly by
    // prefix (e.g. 'wfy-' MUST match 'wfy-ns', 'wfy-overview', ...), which the
    // empty-or-hyphen middle rule would BREAK ('ns' has no leading '-'). The
    // slice-FAMILY boundary rule (comm-jim not bleeding into comm-jimx) lives
    // ONLY in the server-side slice_tag_variant_match, which the real slice
    // membership/deprecation/expand PLAN (build_expansion_plan) uses. This
    // client helper is a different concern (root discovery for the gesture),
    // so it stays a plain startsWith.
    if (!token) return false;
    let t = String(token);
    if (t.startsWith('#')) t = t.slice(1);
    if (!t) return false;
    const prefixes = getExpandTagPrefixes();
    return prefixes.some(prefix => t.startsWith(prefix));
  }

  // Check if a node name contains any tag token matching a configured expand
  // prefix (default prefix 'wfy-'). Replaces the former hard-coded '#nexus--'.
  // @beacon[
  //   id=auto-beacon@nameHasNexusExpandTag,
  //   role=function nameHasNexusExpandTag(nameText),
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=Plain-text-name check for F8 expansion: true when any whitespace-split tag token matches a configured expand prefix,
  // ]
  function nameHasNexusExpandTag(nameText) {
    if (!nameText) return false;
    const parts = nameText.split(/\s+/);
    return parts.some(p => p.startsWith('#') && tagTokenMatchesExpandPrefix(p));
  }

  // Robust check: does this row have any Workflowy tag whose value starts with "#nexus--"?
  // We look both at the plain text (for older structures) and at the .contentTag
  // elements Workflowy uses for clickable tags (data-val="#tag")...
// @beacon[
//   id=extract-node-name@22225,
//   role=function rowHasNexusExpandTag(row),
//   slice_labels=live-dom,
//   kind=ast,
//   comment=foo,
// ]
  function rowHasNexusExpandTag(row) {
    if (!row) return false;

    // First: fall back to the plain-text name check (historical behavior).
    const nameText = extractNodeName(row);
    if (nameHasNexusExpandTag(nameText)) {
      return true;
    }

    // Second: inspect tag widgets rendered in the name container.
    // Workflowy renders tags roughly as:
    //   <span class="contentTag" data-val="#nexus--cartographer">#<span class="contentTagText">nexus--cartographer</span>...</span>
    try {
      const tagEls = row.querySelectorAll(':scope > .name .contentTag');
      for (const tagEl of tagEls) {
        const dataVal = (tagEl.getAttribute('data-val') || '').trim();
        const textVal = (tagEl.textContent || '').trim();
        if (tagTokenMatchesExpandPrefix(dataVal) || tagTokenMatchesExpandPrefix(textVal)) {
          return true;
        }
      }
    } catch (e) {
      // Non-fatal: if DOM structure changes, we simply fall back to text-only behavior.
    }

    return false;
  }

  // Find all visible nodes whose name contains a #nexus-- tag (expansion)
  // @beacon[
  //   id=auto-beacon@findVisibleNexusExpandNodes-rlf8,
  //   role=function findVisibleNexusExpandNodes(),
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function findVisibleNexusExpandNodes() {
    const results = [];
    const rows = document.querySelectorAll('div[projectid]');

    rows.forEach(row => {
      if (!rowHasNexusExpandTag(row)) return;

      const id = extractItemIdFromDomNode(row);
      if (!id) return;

      const name = extractNodeName(row);
      results.push({ id, name, el: row });
    });

    return results;
  }

  // Prune nested NEXUS-tagged nodes so we only operate on highest-level roots
  // among the currently visible set.
// @beacon[
//   id=auto-beacon@pruneNestedNexusRoots,
//   role=function pruneNestedNexusRoots(nodes),
//   slice_labels=live-dom,
//   kind=ast,
// ]
  function pruneNestedNexusRoots(nodes) {
    if (!nodes || nodes.length === 0) return [];

    const byId = new Map();
    const keep = new Set();

    // Index by id and initialize as "keep"
    nodes.forEach(node => {
      byId.set(node.id, node);
      keep.add(node.id);
    });

    // For each candidate node, walk up its ancestor chain; if it finds another
    // candidate ancestor, mark this node as nested and drop it from the keep set.
    nodes.forEach(node => {
      let current = node.el.parentElement && node.el.parentElement.closest('div[projectid]');
      while (current) {
        const ancestorId = current.getAttribute('projectid');
        if (ancestorId && byId.has(ancestorId)) {
          // This node is nested under another #nexus-- root; drop it
          keep.delete(node.id);
          break;
        }
        current = current.parentElement && current.parentElement.closest('div[projectid]');
      }
    });

    const pruned = nodes.filter(node => keep.has(node.id));
    console.log(
      `[GLIMPSE Cache v${GLIMPSE_VERSION}] GLIMPSE-EXPAND: Found ${nodes.length} #nexus-- nodes, pruned to ${pruned.length} top-level roots.`
    );
    return pruned;
  }

  const DEFAULT_NEXUS_EXPAND_OPTIONS = {
    maxDepth: 50,
    maxNodes: 4000,
    log: true,
  };

  // Expand all visible top-level #nexus-- roots
// @beacon[
//   id=auto-beacon@expandAllVisibleNexusRoots,
//   role=function expandAllVisibleNexusRoots(options),
//   slice_labels=live-dom,
//   kind=ast,
// ]
  function expandAllVisibleNexusRoots(options) {
    const candidates = findVisibleNexusExpandNodes();
    const roots = pruneNestedNexusRoots(candidates);

    if (!roots.length) {
      console.log('[GLIMPSE Cache] GLIMPSE-EXPAND: No visible #nexus-- roots found.');
      return;
    }

    const mergedOptions = Object.assign({}, DEFAULT_NEXUS_EXPAND_OPTIONS, options || {});
    console.log('[GLIMPSE Cache] GLIMPSE-EXPAND: Expanding #nexus-- roots:', roots.map(r => r.name));

    roots.forEach(root => {
      expandSubtreeSafeById(root.id, mergedOptions);
    });
  }

  // Expand an entire subtree (top-down) under a given UUID
  // @beacon[
  //   id=auto-beacon@__lambdao_1.expandSubtreeSafeById-csne,
  //   role=__lambdao_1.expandSubtreeSafeById,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function expandSubtreeSafeById(id, {
    maxDepth = 6,
    maxNodes = 2000,
    log = true,
  } = {}) {
    const root = WF.getItemById(id);
    if (!root) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] GLIMPSE-EXPAND: No item found for id ${id}`);
      return;
    }

    const queue = [{ item: root, depth: 0 }];
    let count = 0;

    while (queue.length && count < maxNodes) {
      const { item, depth } = queue.shift();

      // Always call expandItem – even if Workflowy thinks the node is already
      // expanded, this guarantees we don't miss partially expanded branches.
      WF.expandItem(item);

      count++;
      if (depth >= maxDepth) continue;

      const children = item.getChildren();
      for (const child of children) {
        queue.push({ item: child, depth: depth + 1 });
      }
    }

    if (log) {
      console.log(
        `[GLIMPSE Cache v${GLIMPSE_VERSION}] GLIMPSE-EXPAND: Expanded ${count} nodes (maxNodes=${maxNodes}, maxDepth=${maxDepth}) from "${root.getNameInPlainText()}"`
      );
    }
  }

  // Allow external callers (e.g., MCP or DevTools) to trigger expansion.
  window.GlimpseExpandNexusRoots = function(options) {
    expandAllVisibleNexusRoots(options);
  };

  // ------------------------------------------------------------
  // 🏷️ MARKER-TAG TOGGLE (F10)
  // ------------------------------------------------------------
  //
  // A "marker tag" is a temporary, Workflowy-only tag the user toggles onto a
  // subtree root so they can click it in Workflowy's native tag filter to
  // isolate just those roots, then press F8 to expand only the visible ones.
  // F10 toggles the configured marker tag on whatever node the cursor is over.
  //
  // This is a pure client-side edit via WF.setItemName (confirmed to
  // round-trip to the Workflowy server, same as typing). It is intentionally
  // NOT persisted to disk by us; if the user later runs F12+2 / F12+3 the tag
  // will persist like any other tag, which is fine and out of scope here.

  const TRIDENT_CHAR = '\uD83D\uDD31'; // 🔱 decoration marker added to beaconed names

  // Return the active list of marker tags (canonical, '#'-less form), read
  // live from the user-configurable extension settings. Falls back to the
  // shipped default if settings are somehow unpopulated.
  function getMarkerTags() {
    const tags = extensionSettings && Array.isArray(extensionSettings.marker_tags)
      ? extensionSettings.marker_tags
      : null;
    return (tags && tags.length) ? tags : ['wfy-\uD83C\uDFF7\uFE0F'];
  }

  // Toggle a single marker tag (canonical, '#'-less) on a Workflowy item's
  // NAME, operating ONLY on the trailing tag region. The trailing tag region
  // is the maximal run of trailing whitespace-split tokens that are either
  // tags (start with '#') or the trident decoration. Everything to the left
  // of that region is base text and is preserved byte-for-byte.
  //
  // If the marker tag occurs one or more times in the tag region, ALL
  // occurrences are removed. Otherwise one occurrence is appended at the far
  // right of the tag region. Idempotent round-trip; all other tags untouched.
  function toggleMarkerTagOnItem(item, markerCanonical) {
    if (!item || !markerCanonical) return;
    const markerTag = '#' + markerCanonical;

    let rawName = '';
    try {
      rawName = (typeof item.getName === 'function')
        ? item.getName()
        : (typeof item.getNameInPlainText === 'function' ? item.getNameInPlainText() : '');
    } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F10 marker toggle: failed to read name:`, e);
      return;
    }

    const tokens = String(rawName).split(/\s+/).filter(t => t.length > 0);

    // Find the start index of the trailing tag region.
    let regionStart = tokens.length;
    for (let i = tokens.length - 1; i >= 0; i--) {
      const t = tokens[i];
      if (t.startsWith('#') || t === TRIDENT_CHAR) {
        regionStart = i;
      } else {
        break;
      }
    }
    const base = tokens.slice(0, regionStart);
    const region = tokens.slice(regionStart);

    const isMarker = (t) => t === markerTag;
    const hadMarker = region.some(isMarker);

    let newRegion;
    if (hadMarker) {
      newRegion = region.filter(t => !isMarker(t)); // remove ALL occurrences
    } else {
      newRegion = region.concat([markerTag]); // append at far right of tag region
    }

    const nextName = base.concat(newRegion).join(' ');
    if (nextName === rawName) {
      return; // no-op (e.g. removing a marker that, after split/join, is identical)
    }

    try {
      const doEdit = () => { WF.setItemName(item, nextName); };
      if (typeof WF.editGroup === 'function') {
        WF.editGroup(doEdit);
      } else {
        doEdit();
      }
      console.log(
        `[GLIMPSE Cache v${GLIMPSE_VERSION}] F10 marker toggle: ${hadMarker ? 'REMOVED' : 'ADDED'} ${markerTag}`
      );
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F10 marker toggle: WF.setItemName failed:`, e);
    }
  }

  // Resolve the Workflowy item under the cursor and toggle the marker tag.
  // If exactly one marker tag is configured, toggle it directly. If two or
  // more are configured, show an inline picker popup (reusing the same
  // numbered-popup family as the F12 action popup) to choose which one.
  // @beacon[
  //   id=auto-beacon@handleMarkerTagToggleHotkey,
  //   role=function handleMarkerTagToggleHotkey(),
  //   slice_labels=f12-popup,
  //   kind=ast,
  //   comment=F10 entrypoint: resolve hovered node, then toggle the single configured marker tag or show a picker popup for 2+,
  // ]
  function handleMarkerTagToggleHotkey() {
    if (!lastMousePos) return;
    const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
    const projectEl = el && el.closest('div[projectid]');
    if (!projectEl) return;

    const uuid = extractItemIdFromDomNode(projectEl);
    if (!uuid) return;
    const item = WF.getItemById(uuid);
    if (!item) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F10 marker toggle: no WF item for ${uuid}`);
      return;
    }

    const markers = getMarkerTags();
    if (markers.length <= 1) {
      toggleMarkerTagOnItem(item, markers[0]);
      return;
    }

    // 2+ markers: show inline picker popup.
    showMarkerTagPickerPopup(projectEl, item, markers);
  }

  // ---- Marker-tag picker popup (only used when 2+ marker tags configured) ----
  let markerPickerEl = null;
  let markerPickerState = null;

  // Every floating element the client draws (cursor menus, pickers, dialogs, the tooltip) mounts
  // on the deck's shared layer under <html>, never on <body>: "The Rail, side by side" pushes
  // Workflowy aside by narrowing <body> (shifting it on a left dock) and moving Workflowy's fixed
  // chrome off the deck's edge, and the floats stay out of all of that. Only three invisible
  // helpers stay on <body> (the clipboard textarea, the file input, the download anchor):
  // tests/js/test_rail_layout.js counts them.
  function glimpseFloatLayer() {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.layer) return GlimpseUI.layer(); } catch (e) { /* ignore */ }
    return document.body;
  }

  function ensureMarkerPickerPopup() {
    if (markerPickerEl) return markerPickerEl;
    const el = document.createElement('div');
    el.id = 'glimpse-marker-picker-popup';
    el.className = 'nx-float';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.display = 'none';
    try { el.setAttribute('data-theme', GlimpseUI.themeName()); } catch (e) { /* ignore */ }
    glimpseFloatLayer().appendChild(el);
    markerPickerEl = el;
    return el;
  }

  function hideMarkerPickerPopup() {
    if (markerPickerEl) {
      markerPickerEl.style.display = 'none';
    }
    markerPickerState = null;
  }

  function executeMarkerPickerSelection(selectionKey) {
    if (!markerPickerState || !Array.isArray(markerPickerState.markers)) return false;
    // selectionKey is '1'..'9' or '0' (=10). Map to index.
    let idx;
    if (selectionKey === '0') {
      idx = 9;
    } else {
      idx = parseInt(selectionKey, 10) - 1;
    }
    if (Number.isNaN(idx) || idx < 0 || idx >= markerPickerState.markers.length) {
      return false;
    }
    const item = markerPickerState.item;
    const marker = markerPickerState.markers[idx];
    hideMarkerPickerPopup();
    toggleMarkerTagOnItem(item, marker);
    return true;
  }

  // @beacon[
  //   id=auto-beacon@showMarkerTagPickerPopup,
  //   role=function showMarkerTagPickerPopup(projectEl, item, markers),
  //   slice_labels=f12-popup,
  //   kind=ast,
  //   comment=Inline numbered picker popup for choosing which marker tag F10 should toggle when 2+ are configured (keys 1-9 and 0 for the 10th; click for any),
  // ]
  function showMarkerTagPickerPopup(projectEl, item, markers) {
    hideUuidTooltip();
    const popup = ensureMarkerPickerPopup();
    markerPickerState = { projectEl, item, markers };
    // Keys 1-9 select the first nine; 0 selects the tenth; beyond ten a row is click-only.
    const keyFor = (i) => (i < 9 ? String(i + 1) : (i === 9 ? '0' : '·'));
    // "The Rail": painted by GlimpseUI.renderMenu, the Ctrl+F12 menu's language.
    GlimpseUI.renderMenu(popup, {
      title: (GlimpseUI.hotkeyLabel('toggle_marker_tag') || 'Ctrl+F10') + ' · Toggle a marker tag',
      rows: markers.map((marker, i) => ({
        key: keyFor(i),
        label: '#' + marker,
        onClick: () => {
          const item2 = markerPickerState && markerPickerState.item;
          hideMarkerPickerPopup();
          if (item2) toggleMarkerTagOnItem(item2, marker);
        },
      })),
      footer: markers.length <= 10
        ? 'Press the number or click · Esc cancels'
        : 'Press 1-9 / 0 for the first ten, or click any · Esc cancels',
    });
    const rect = projectEl.getBoundingClientRect();
    popup.style.top = (window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 18) + 'px';
    popup.style.left = (window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 12) + 'px';
    popup.style.display = 'block';
  }

  // ------------------------------------------------------------
  // F9 ambiguous-MD_PATH picker (Option C, Dan June 2026)
  // ------------------------------------------------------------
  // When F9 targets a Markdown heading whose MD_PATH chain is shared by N>1
  // sibling headings under the same parent (e.g. two '## Dump Bay' under one
  // Curation Capsule) and the server could NOT auto-resolve which duplicate
  // by cache ordinal, the server returns an 'ambiguous_md_path' result
  // carrying a candidate list ([{occurrence, line, hint}], in document order)
  // instead of silently jumping to the first one. We render a numbered picker
  // (same 1-9 / 0 family as the marker-tag picker); on selection we re-issue
  // open_node_in_windsurf with the chosen candidate's explicit file_path+line
  // so the server's explicit-line fast path opens WindSurf at the right spot.
  // @beacon[
  //   id=f9-ambiguous-md-picker@glimpse-ext,
  //   slice_labels=nexus-md-header-path,f12-popup,
  //   kind=span,
  //   comment=F9 duplicate-sibling MD_PATH picker UI + selection->explicit-line re-dispatch (Option C client completion); digit and click both dispatch the chosen candidate BEFORE clearing the picker state the dispatch reads.,
  // ]
  let ambiguousMdPickerEl = null;
  let ambiguousMdPickerState = null;

  function ensureAmbiguousMdPickerPopup() {
    if (ambiguousMdPickerEl) return ambiguousMdPickerEl;
    const el = document.createElement('div');
    el.id = 'glimpse-ambiguous-md-picker-popup';
    el.className = 'nx-float';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.display = 'none';
    try { el.setAttribute('data-theme', GlimpseUI.themeName()); } catch (e) { /* ignore */ }
    glimpseFloatLayer().appendChild(el);
    ambiguousMdPickerEl = el;
    return el;
  }

  function hideAmbiguousMdPickerPopup() {
    if (ambiguousMdPickerEl) {
      ambiguousMdPickerEl.style.display = 'none';
    }
    ambiguousMdPickerState = null;
  }

  // Re-issue the F9 open request for a chosen candidate via the server's
  // explicit-line fast path. node_id is forwarded only for logging symmetry.
  function dispatchAmbiguousMdSelection(candidate) {
    if (!candidate || !ambiguousMdPickerState) return;
    const filePath = ambiguousMdPickerState.filePath;
    const line = candidate.line;
    const nodeId = ambiguousMdPickerState.nodeId;
    if (!filePath || !(typeof line === 'number' && line > 0)) {
      return;
    }
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      return;
    }
    ws.send(JSON.stringify({
      action: 'open_node_in_windsurf',
      node_id: nodeId,
      explicit_file_path: filePath,
      explicit_line: line,
    }));
  }

  function executeAmbiguousMdPickerSelection(selectionKey) {
    if (!ambiguousMdPickerState || !Array.isArray(ambiguousMdPickerState.candidates)) return false;
    // selectionKey is '1'..'9' or '0' (=10). Map to index.
    let idx;
    if (selectionKey === '0') {
      idx = 9;
    } else {
      idx = parseInt(selectionKey, 10) - 1;
    }
    if (Number.isNaN(idx) || idx < 0 || idx >= ambiguousMdPickerState.candidates.length) {
      return false;
    }
    const candidate = ambiguousMdPickerState.candidates[idx];
    // Dispatch first: it reads ambiguousMdPickerState (file path, node id),
    // which hiding clears.
    dispatchAmbiguousMdSelection(candidate);
    hideAmbiguousMdPickerPopup();
    return true;
  }

  // Render the picker. candidates = [{occurrence, line, hint}], document order.
  function showAmbiguousMdPickerPopup(candidates, filePath, nodeId) {
    hideUuidTooltip();
    const popup = ensureAmbiguousMdPickerPopup();
    ambiguousMdPickerState = { candidates, filePath, nodeId };
    const keyFor = (i) => (i < 9 ? String(i + 1) : (i === 9 ? '0' : '•'));
    // "The Rail": painted by GlimpseUI.renderMenu, the Ctrl+F12 menu's language.
    GlimpseUI.renderMenu(popup, {
      title: (GlimpseUI.hotkeyLabel('open_in_windsurf') || 'F9') + ' · Several headings share this path — pick one',
      subtitle: String(filePath || ''),
      rows: candidates.map((cand, i) => ({
        key: keyFor(i),
        label: (typeof cand.line === 'number' && cand.line > 0) ? ('line ' + cand.line) : 'line ?',
        detail: (cand.hint || '').toString().trim(),
        onClick: () => {
          const cand2 = (ambiguousMdPickerState && Array.isArray(ambiguousMdPickerState.candidates))
            ? ambiguousMdPickerState.candidates[i] : null;
          if (cand2) dispatchAmbiguousMdSelection(cand2);
          hideAmbiguousMdPickerPopup();
        },
      })),
      footer: candidates.length <= 10
        ? 'Press the number or click — Esc cancels'
        : 'Press 1-9 / 0 for the first ten, or click any — Esc cancels',
    });
    popup.style.top = (window.scrollY + (lastMousePos ? lastMousePos.y : 120) + 18) + 'px';
    popup.style.left = (window.scrollX + (lastMousePos ? lastMousePos.x : 120) + 12) + 'px';
    popup.style.display = 'block';
  }

  // ------------------------------------------------------------
  // Existing GLIMPSE logic below
  // ------------------------------------------------------------
  
  /**
   * Detect if Workflowy search is active
   */
  // @beacon[
  //   id=auto-beacon@__lambdao_1.isSearchActive-4s0g,
  //   role=__lambdao_1.isSearchActive,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function isSearchActive() {
    // Check for search results by looking for nodes with 'matches' class
    const matchedNodes = document.querySelectorAll('div[projectid].matches');
    return matchedNodes.length > 0;
  }
  
  /**
   * Extract complete node tree from DOM
   * 
   * Behavior:
   * - If Workflowy search is active: extract only matching nodes + their ancestor paths
   * - If no search: extract based on expansion state (existing behavior)
   */
  // ─────────────────────────────────────────────────────────────────────────
  // Workflowy virtualization guard — fail fast if not scrolled to bottom
  // ─────────────────────────────────────────────────────────────────────────
  //
  // Workflowy virtualizes its DOM: large expanded forests are only fully
  // present in the document after the user has scrolled to the bottom of the
  // visible Workflowy view. If the user is not at/near the bottom, a DOM-based
  // GLIMPSE would silently omit below-viewport nodes. Silent truncation is far
  // worse than an explicit failure, so GLIMPSE returns a clear error requiring
  // the user to scroll to the bottom first.
  //
  // This guard intentionally does NOT auto-scroll. Auto-scroll depends on the
  // browser rendering pipeline and fails or hangs when Workflowy is in a
  // hidden/background tab — exactly the common agent workflow. The check below
  // uses only stable browser scroll metrics (scrollTop/clientHeight/scrollHeight)
  // and is therefore non-brittle.

  // @beacon[
  //   id=auto-beacon@__lambdao_1.findScrollableAncestor-k9ph,
  //   role=__lambdao_1.findScrollableAncestor,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function findScrollableAncestor(el) {
    let cur = el && el.parentElement;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      try {
        const style = window.getComputedStyle(cur);
        const overflowY = style.overflowY;
        if (
          (overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay') &&
          cur.scrollHeight > cur.clientHeight + 1
        ) {
          return cur;
        }
      } catch (e) {
        // getComputedStyle can throw on detached nodes; keep walking.
      }
      cur = cur.parentElement;
    }
    return null;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.getScrollMetrics-xciz,
  //   role=__lambdao_1.getScrollMetrics,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function getScrollMetrics(scroller) {
    if (scroller === window || scroller == null) {
      const el = document.scrollingElement || document.documentElement;
      const top = window.scrollY || window.pageYOffset || el.scrollTop || 0;
      const left = window.scrollX || window.pageXOffset || el.scrollLeft || 0;
      const clientHeight = window.innerHeight || el.clientHeight || 0;
      return {
        scroller: 'window',
        scroll_top: top,
        scroll_left: left,
        client_height: clientHeight,
        scroll_height: el.scrollHeight || 0,
      };
    }
    return {
      scroller: 'inner_element',
      scroll_top: scroller.scrollTop || 0,
      scroll_left: scroller.scrollLeft || 0,
      client_height: scroller.clientHeight || 0,
      scroll_height: scroller.scrollHeight || 0,
    };
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.detectScrollBottomRequirement-dijg,
  //   role=__lambdao_1.detectScrollBottomRequirement,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function detectScrollBottomRequirement(rootElement) {
    const thresholdPx = 80;
    const scroller = findScrollableAncestor(rootElement) || window;
    const metrics = getScrollMetrics(scroller);
    const distanceFromBottom = Math.max(
      0,
      metrics.scroll_height - (metrics.scroll_top + metrics.client_height)
    );
    const scrollable = metrics.scroll_height > metrics.client_height + thresholdPx;
    const atBottom = distanceFromBottom <= thresholdPx;
    return {
      possible_truncation: scrollable && !atBottom,
      reason: scrollable && !atBottom ? 'workflowy_view_not_scrolled_to_bottom' : null,
      threshold_px: thresholdPx,
      distance_from_bottom_px: Math.round(distanceFromBottom),
      scrollable,
      at_bottom: atBottom,
      visibility_state: document.visibilityState || 'unknown',
      ...metrics,
    };
  }

// @beacon[
//   id=extract-dom-tree@glimpse-ext,
//   role=ƒ function extractDOMTree(nodeId),
//   slice_labels=live-dom,
//   kind=ast,
//   comment=Main DOM extraction - converts visible Workflowy tree to JSON for MCP server,
// ]
  function extractDOMTree(nodeId) {
    console.log('[GLIMPSE Cache] 🔍 Extracting DOM tree for node:', nodeId);
    
    try {
      // Resolve "current zoom" sentinel (or missing UUID) to whatever Workflowy
      // is currently zoomed into. Workflowy tags the currently-zoomed-in node's
      // top-level <div projectid="..."> with the CSS class `root`; other
      // visible bullets carry `project` but not `root`. This lets the agent
      // call workflowy_glimpse() with no UUID and always get exactly what the
      // user sees, which is the natural Workflowy workflow (zoom in, GLIMPSE).
      let rootElement;
      if (!nodeId || nodeId === '__current_zoom__') {
        rootElement = document.querySelector('div.project.root[projectid]');
        if (!rootElement) {
          console.warn('[GLIMPSE Cache] ❌ Could not find currently-zoomed-in root in DOM');
          return {
            success: false,
            error: 'No currently-zoomed-in root found in DOM (expected div.project.root[projectid])'
          };
        }
        nodeId = rootElement.getAttribute('projectid');
        console.log('[GLIMPSE Cache] 🎯 Auto-resolved current zoom to:', nodeId);
      } else {
        rootElement = document.querySelector(`div[projectid="${nodeId}"]`);
        if (!rootElement) {
          console.warn('[GLIMPSE Cache] ❌ Node not found in DOM:', nodeId);
          return {
            success: false,
            error: `Node ${nodeId} not found in DOM (may be collapsed or not loaded)`
          };
        }
      }

      const scrollCheck = detectScrollBottomRequirement(rootElement);
      if (scrollCheck.possible_truncation) {
        const msg = 'Workflowy view is not scrolled to the bottom. GLIMPSE uses Workflowy’s rendered DOM, and Workflowy virtualizes large outlines; below-viewport nodes may not exist in the DOM until you scroll down. Please scroll to the bottom of the visible Workflowy view, then ask the agent to GLIMPSE again.';
        console.warn('[GLIMPSE Cache] ⚠️ Refusing potentially truncated GLIMPSE:', scrollCheck);
        return {
          success: false,
          error: msg,
          code: 'workflowy_view_not_scrolled_to_bottom',
          _virtualization_warning: scrollCheck,
        };
      }
      
      const rootName = extractNodeNameHtml(rootElement);
      const rootNote = extractNodeNoteHtml(rootElement);
      
      // Check if search is active
      const searchActive = isSearchActive();
      console.log(`[GLIMPSE Cache] Search active: ${searchActive}`);
      
      const children = searchActive ? 
        extractSearchResults(rootElement, true) : 
        extractChildren(rootElement, true);
      
      const nodeCount = 1 + countNodesRecursive(children);
      const depth = calculateDepth(children);
      
      console.log(`[GLIMPSE Cache] ✅ Extracted ${nodeCount} nodes, depth ${depth}`);
      console.log('[GLIMPSE Cache] 📊 TREE STRUCTURE:');
      printTree(children, 0);
      
      return {
        success: true,
        root: {
          id: nodeId,
          name: rootName,
          note: rootNote,
          parent_id: rootElement.parentElement?.closest('div[projectid]')?.getAttribute('projectid') || null
        },
        children: children,
        node_count: nodeCount,
        depth: depth,
        _source: searchActive ? 'search_results' : 'expansion'
      };
      
    } catch (error) {
      console.error('[GLIMPSE Cache] Error during extraction:', error);
      return {
        success: false,
        error: error.message
      };
    }
  }

  function extractVisibleActionTree(nodeId) {
    console.log('[GLIMPSE Cache] 🏷️ Extracting visible action tree for node:', nodeId);

    try {
      const rootElement = document.querySelector(`div[projectid="${nodeId}"]`);

      if (!rootElement) {
        console.warn('[GLIMPSE Cache] ❌ Action root not found in DOM:', nodeId);
        return {
          success: false,
          error: `Node ${nodeId} not found in DOM (may be collapsed or not loaded)`
        };
      }

      const rootName = extractNodeName(rootElement);
      const rootNote = extractNodeNote(rootElement);
      const searchActive = isSearchActive();
      const children = searchActive ?
        extractSearchResults(rootElement, false) :
        extractChildren(rootElement, false);

      const nodeCount = 1 + countNodesRecursive(children);
      const depth = calculateDepth(children);

      return {
        success: true,
        root: {
          id: nodeId,
          name: rootName,
          note: rootNote,
          parent_id: rootElement.parentElement?.closest('div[projectid]')?.getAttribute('projectid') || null
        },
        children: children,
        node_count: nodeCount,
        depth: depth,
        _source: searchActive ? 'search_results' : 'expansion'
      };
    } catch (error) {
      console.error('[GLIMPSE Cache] Error during visible action tree extraction:', error);
      return {
        success: false,
        error: error.message
      };
    }
  }
  
  // @beacon[
  //   id=auto-beacon@__lambdao_1.extractNodeName-t1fa,
  //   role=function extractNodeName(element),
  //   slice_labels=nexus--md-preview,live-dom,
  //   kind=ast,
  // ]
  function extractNodeName(element) {
    // SPAN DEMO START: lines inside function, wrapped by span beacon
    const spanDemoData = [
      'SPAN_DEMO_01',
      'SPAN_DEMO_02',
      'SPAN_DEMO_03',
      'SPAN_DEMO_04',
      'SPAN_DEMO_05',
      'SPAN_DEMO_06',
      'SPAN_DEMO_07',
      'SPAN_DEMO_08',
      'SPAN_DEMO_09',
      'SPAN_DEMO_10',
      'SPAN_DEMO_11',
      'SPAN_DEMO_12',
      'SPAN_DEMO_13',
      'SPAN_DEMO_14',
      'SPAN_DEMO_15',
      'SPAN_DEMO_16',
      'SPAN_DEMO_17',
      'SPAN_DEMO_18',
      'SPAN_DEMO_19',
      'SPAN_DEMO_20',
      'SPAN_DEMO_21',
      'SPAN_DEMO_22',
      'SPAN_DEMO_23',
      'SPAN_DEMO_24',
      'SPAN_DEMO_25',
    ];
    void spanDemoData;
    // SPAN DEMO END
    const nameContainer = element.querySelector(':scope > .name > .content > .innerContentContainer');
    return nameContainer ? nameContainer.textContent.trim() : 'Untitled';
  }
  
// @beacon[
//   id=extract-node-note@glimpse-ext,
//   role=function extractNodeNote(element),
//   slice_labels=nexus--md-preview,live-dom,
//   kind=ast,
//   comment=Extract node note text from Workflowy DOM element,
// ]
  function extractNodeNote(element) {
    const noteContainer = element.querySelector(':scope > .notes > .content > .innerContentContainer');
    if (!noteContainer || !noteContainer.textContent.trim()) {
      return null;
    }
    return noteContainer.textContent;
  }

  // Dewhiten HTML entities: &lt; &gt; &amp; → < > &
  // @beacon[
  //   id=auto-beacon@dewhitenText-ol8k,
  //   role=function dewhitenText(text),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function dewhitenText(text) {
    if (!text || typeof text !== 'string') return text;
    return text.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  }

  // Markup-preserving variants for GLIMPSE JSON (do not strip HTML tags).
// @beacon[
//   id=auto-beacon@extractNodeNameHtml,
//   role=function extractNodeNameHtml(element),
//   slice_labels=nexus--md-preview,live-dom,
//   kind=ast,
// ]
  function extractNodeNameHtml(element) {
    const nameContainer = element.querySelector(':scope > .name > .content > .innerContentContainer');
    if (!nameContainer) {
      return 'Untitled';
    }
    // Preserve semantics of "empty = Untitled" while returning innerHTML
    const text = nameContainer.textContent.trim();
    if (!text) {
      return 'Untitled';
    }
    return dewhitenText(nameContainer.innerHTML);
  }

  // @beacon[
  //   id=auto-beacon@extractNodeNoteHtml,
  //   role=function extractNodeNoteHtml(element),
  //   slice_labels=nexus--md-preview,live-dom,
  //   kind=ast,
  // ]
  function extractNodeNoteHtml(element) {
    const noteContainer = element.querySelector(':scope > .notes > .content > .innerContentContainer');
    if (!noteContainer) {
      return null;
    }
    if (!noteContainer.textContent.trim()) {
      return null;
    }
    // Return raw HTML so formatted notes (bold/italic/code/color spans) round-trip.
    return dewhitenText(noteContainer.innerHTML);
  }
  
  /**
   * Extract search results from DOM (when Workflowy search is active)
   * 
   * Returns hierarchical structure containing only nodes that match the search,
   * plus their ancestor path elements (for context and proper nesting).
   */
  // @beacon[
  //   id=auto-beacon@extractSearchResults-v534,
  //   role=ƒ function extractSearchResults(rootElement, useHtml = false),
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function extractSearchResults(rootElement, useHtml = false) {
    const results = [];
    const processedIds = new Set();
    
    // Find all matching nodes under this root
    const matchedElements = rootElement.querySelectorAll('div[projectid].matches, div[projectid].terminalMatch');
    
    console.log(`[GLIMPSE Cache] Found ${matchedElements.length} search result nodes`);
    
    // For each matched node, build its path from root and collect all ancestors
    matchedElements.forEach(matchedEl => {
      const matchedId = matchedEl.getAttribute('projectid');
      if (!matchedId || processedIds.has(matchedId)) return;
      
      // Build path from root to this matched node
      const path = [];
      let current = matchedEl;
      
      while (current && current !== rootElement) {
        const id = current.getAttribute('projectid');
        if (id) {
          path.unshift({
            id: id,
            element: current,
            isMatch: current.classList.contains('matches') || current.classList.contains('terminalMatch')
          });
        }
        current = current.parentElement?.closest('div[projectid]');
      }
      
      // Insert this path into the results tree
      let currentLevel = results;
      let currentParentId = rootElement.getAttribute('projectid');
      
      path.forEach((pathNode, depth) => {
        if (processedIds.has(pathNode.id)) {
          // Already added - find it and descend
          const existing = currentLevel.find(n => n.id === pathNode.id);
          if (existing) {
            currentLevel = existing.children;
            currentParentId = existing.id;
          }
          return;
        }
        
        processedIds.add(pathNode.id);
        
        const node = {
          id: pathNode.id,
          name: useHtml ? extractNodeNameHtml(pathNode.element) : extractNodeName(pathNode.element),
          note: useHtml ? extractNodeNoteHtml(pathNode.element) : extractNodeNote(pathNode.element),
          parent_id: currentParentId,
          children: [],
          has_hidden_children: !pathNode.isMatch // Path elements might have hidden children
        };
        
        currentLevel.push(node);
        currentLevel = node.children;
        currentParentId = node.id;
      });
    });
    
    return results;
  }
  
// @beacon[
//   id=auto-beacon@extractChildren,
//   role=ƒ function extractChildren(parentElement, useHtml = false),
//   slice_labels=live-dom,
//   kind=ast,
// ]
  function extractChildren(parentElement, useHtml = false) {
    const children = [];
    const childrenContainer = parentElement.querySelector(':scope > .children');
    
    if (!childrenContainer) {
      return children;
    }
    
    const childElements = childrenContainer.querySelectorAll(':scope > div[projectid]');
    
    childElements.forEach(childElement => {
      const childId = childElement.getAttribute('projectid');
      const childName = useHtml ? extractNodeNameHtml(childElement) : extractNodeName(childElement);
      const childNote = useHtml ? extractNodeNoteHtml(childElement) : extractNodeNote(childElement);
      
      // Detect hidden children metadata for NEXUS safety
      const isCollapsed = childElement.classList.contains('collapsed');
      const expandButton = childElement.querySelector('a[data-handbook="expand.toggle"] svg');
      const hasExpandIcon = expandButton !== null;
      const grandchildrenContainer = childElement.querySelector(':scope > .children');
      const visibleGrandchildCount = grandchildrenContainer ? 
        grandchildrenContainer.querySelectorAll(':scope > div[projectid]').length : 0;
      const hasHiddenChildren = isCollapsed || (hasExpandIcon && visibleGrandchildCount === 0);
      
      const grandchildren = grandchildrenContainer ? extractChildren(childElement, useHtml) : [];
      
      children.push({
        id: childId,
        name: childName,
        note: childNote,
        parent_id: parentElement.getAttribute('projectid'),
        children: grandchildren,
        has_hidden_children: hasHiddenChildren
      });
    });
    
    return children;
  }
  
  function countNodesRecursive(nodes) {
    let count = nodes.length;
    nodes.forEach(node => {
      if (node.children && node.children.length > 0) {
        count += countNodesRecursive(node.children);
      }
    });
    return count;
  }
  
  function calculateDepth(nodes, currentDepth = 1) {
    if (!nodes || nodes.length === 0) {
      return currentDepth - 1;
    }
    
    let maxDepth = currentDepth;
    nodes.forEach(node => {
      if (node.children && node.children.length > 0) {
        const childDepth = calculateDepth(node.children, currentDepth + 1);
        maxDepth = Math.max(maxDepth, childDepth);
      }
    });
    
    return maxDepth;
  }
  
  function printTree(nodes, level) {
    const indent = '    '.repeat(level);
    nodes.forEach(node => {
      // Determine bullet emoji based on whether node has children
      const bullet = (node.children && node.children.length > 0) ? '◉' : '●';
      console.log(`${indent}${bullet} ${node.name}`);
      if (node.children && node.children.length > 0) {
        printTree(node.children, level + 1);
      }
    });
  }
  
  /**
   * Connect to Python MCP WebSocket server
   */
  // ─────────────────────────────────────────────────────────────────────────
  // Broker endpoint identity (per-tab). The broker addresses logical Workflowy
  // tabs by endpoint_id; each tab owns a stable-per-tab id in sessionStorage
  // (survives reloads in this tab, unique vs other tabs, gone when tab closes)
  // plus an optional human alias the user can set in the UI to target this tab
  // by name (e.g. "spine"). tab_marker distinguishes physically-different tabs
  // that may share a CLONED sessionStorage after a tab-duplicate, so the broker
  // can detect and signal that collision.
  // ─────────────────────────────────────────────────────────────────────────
  // @beacon[
  //   id=auto-beacon@connectWebSocket-fh7i,
  //   role=connectWebSocket,
  //   slice_labels=nexus--config,nexus-loading-flow,
  //   kind=ast,
  // ]
  const ENDPOINT_ID_KEY = 'glimpse_endpoint_id';
  const ENDPOINT_ALIAS_KEY = 'glimpse_endpoint_alias';

  // ─────────────────────────────────────────────────────────────────────────
  // PER-TAB MODAL 'CURRENT STATE' (sort + since + headings) — de-globalize
  // step 1 (Dan, July 2026). The dock ribbon's sort/since/headings state used
  // to live ONLY in chrome.storage.SYNC (extensionSettings.md_preview_*),
  // which is shared across every tab AND synced across machines — so two tabs
  // could not hold different sorts, and an agent PUSH that (correctly) never
  // writes the sync global left the ribbon showing the PREVIOUS state (the
  // off-by-one). This per-tab store, kept in sessionStorage (dies on reload,
  // unique per tab — SAME scoping as endpoint_id/alias above), holds what the
  // modal in THIS tab is CURRENTLY displaying. The getMdPreviewSort*/Since/
  // HeadingsOnly accessors read it FIRST and fall back to the sync global when
  // a field is unset (back-compat: a fresh tab inherits the synced default on
  // first read). Both writers set it: the ribbon widgets (on user edit) AND
  // displaySliceInDock (on a push/apply, so the ribbon reflects the actually-
  // rendered slice). It represents RENDERED state, not merely requested state:
  // displaySliceInDock only records it once the server render has succeeded.
  //
  // ⚠️ SOLE SOURCE (July 2026): the sort/since/headings view knobs now live ONLY
  // here. The former chrome.storage.SYNC fallback in the accessors and the
  // dual-writes to md_preview_sort_by/_dir/_since/_headings_only were REMOVED
  // -- a cross-tab / cross-machine synced global for a transient, per-tab,
  // session-lived VIEW state never made sense (different tabs need different
  // sorts; the state dies on reload anyway). A fresh tab starts at the
  // hardcoded defaults in the accessors (natural sort / no since / headings
  // off). The agent PUSH was always de-globalized; now the manual paths are
  // too. (Unrelated md_preview_* DOCK-LAYOUT settings -- width, dock fraction,
  // max_chars, etc. -- legitimately REMAIN global; only the four view knobs
  // moved.) The per-slice-group stored DEFAULT SORT (SGSORT, 2026) is a
  // separate layer that sits ABOVE this per-tab current state, not a
  // replacement: on Apply the server resolves the group's stored default sort
  // and the resulting render_scope echo seeds these per-tab knobs via
  // adoptRenderScope. WHY SORT IS A GROUP PROPERTY (do NOT 'simplify' it away):
  // a slice group is FUNDAMENTALLY either append-log/chronological (the
  // frictionless 'log work as you go' case -- you expect newest at the bottom)
  // or document-order; that character is intrinsic to the group, not a
  // per-view choice. Without a stored default, clicking Apply on a
  // chronological group yields document order until the user manually hits the
  // Created-sort ribbon button -- a confusing, adoption-killing friction point
  // right after the README promised frictionless append. Hence the group
  // carries its own default sort. `since`, by contrast, is a TRANSITORY VIEW
  // LENS ('show me the last 10') that narrows the CURRENT view without
  // changing what the group IS -- a per-group stored `since` would be
  // nonsensical (you cannot 'define' a group by 'the last ten'). So `since`
  // is fully implemented (all three forms) but deliberately stays a per-render
  // knob, never a group property. The two are DECOUPLED: `since` selects the
  // final SET, `sort` orders WITHIN it -- e.g. 'last 10 in document order'
  // then shown created-ascending.
  // The single in-memory home for the dock's render VIEW parameters. Replaces
  // the former sessionStorage glimpse_modal_state store (see the beacon above):
  // deliberately dies on page reload. Starts empty; the accessors below supply
  // the hardcoded defaults (natural sort / no since / headings off) for any
  // field not yet set this page-load.
  // @beacon[
  //   id=md-dock@per-tab-modal-state,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=THE modal render-parameter store: a single IN-MEMORY object (dockedModalRenderState) holding the dock's render-defining VIEW parameters sort_by / sort_dir / since / headings_only. getTabModalState() returns it ({} when unset); setTabModalState(patch) merge-patches it (null/undefined value DELETES a key -> 'inherit the hardcoded default'). Aug-2026 DE-STORAGE: formerly sessionStorage-backed (key glimpse_modal_state) so the knobs survived a full page reload; Dan's explicit decision made that reload-persistence unwanted (a refresh SHOULD reset the dock -- you re-Apply the slice and retype any since/item-count override; slice groups now carry their own stored default SORT (SGSORT, 2026), so Apply seeds the sort knob for free via the server render_scope echo -- the `since` feature is fully implemented but has no per-group stored default, so an item-count/window override is retyped per render), so the backing is now a plain module var that dies with the page. Function names/signatures UNCHANGED so every getMdPreview*/setTabModalState call site is unaffected; still per-page-context (per-tab), still the SOLE authority the accessors read; ribbon widgets write on user edit, adoptRenderScope writes on a successful server render echo. NOT chrome.storage.sync and NO LONGER sessionStorage.,
  // ]
  let dockedModalRenderState = {};

  // Read the whole modal render-parameter object ({} when nothing set yet).
  // Returns the LIVE object (callers only read it or hand it to setTabModalState;
  // no caller mutates the returned object in place).
  function getTabModalState() {
    return (dockedModalRenderState && typeof dockedModalRenderState === 'object')
      ? dockedModalRenderState
      : {};
  }

  // Merge-patch the per-tab modal-state object. Only the keys present in
  // `patch` are written; others are preserved. A key whose value is null/
  // undefined is DELETED (so a caller can clear `since` back to "inherit").
  function setTabModalState(patch) {
    if (!patch || typeof patch !== 'object') return;
    if (!dockedModalRenderState || typeof dockedModalRenderState !== 'object') {
      dockedModalRenderState = {};
    }
    for (const k of Object.keys(patch)) {
      const v = patch[k];
      if (v === null || v === undefined) delete dockedModalRenderState[k];
      else dockedModalRenderState[k] = v;
    }
  }

  // @carto-group id=client-group-4 label="Client group four"

  // @beacon[
  //   id=auto-beacon@__lambdao_1.genId-vo2v,
  //   role=__lambdao_1.genId,
  //   slice_labels=nexus--broker,
  //   kind=ast,
  // ]
  function genId(prefix) {
    const rnd = (self.crypto && self.crypto.randomUUID)
      ? self.crypto.randomUUID()
      : String(Date.now()) + '-' + Math.random().toString(36).slice(2);
    return prefix + rnd;
  }

  // @beacon[
  //   id=broker-ext@get-endpoint-id,
  //   role=getEndpointId(): stable per-tab endpoint_id from sessionStorage (create if absent),
  //   slice_labels=nexus--broker,
  //   kind=ast,
  // ]
  function getEndpointId() {
    let id = null;
    try { id = sessionStorage.getItem(ENDPOINT_ID_KEY); } catch (e) { /* private mode */ }
    if (!id) {
      id = genId('tab-');
      try { sessionStorage.setItem(ENDPOINT_ID_KEY, id); } catch (e) { /* ignore */ }
    }
    return id;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.regenerateEndpointId-ra8z,
  //   role=__lambdao_1.regenerateEndpointId,
  //   slice_labels=nexus--broker,
  //   kind=ast,
  // ]
  function regenerateEndpointId() {
    const id = genId('tab-');
    try { sessionStorage.setItem(ENDPOINT_ID_KEY, id); } catch (e) { /* ignore */ }
    return id;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.getEndpointAlias-ikru,
  //   role=__lambdao_1.getEndpointAlias,
  //   slice_labels=nexus--broker,
  //   kind=ast,
  // ]
  function getEndpointAlias() {
    try { return sessionStorage.getItem(ENDPOINT_ALIAS_KEY) || null; } catch (e) { return null; }
  }

  // @beacon[
  //   id=broker-ext@set-endpoint-alias,
  //   role=function setEndpointAlias(alias),
  //   slice_labels=nexus--broker,nexus--explorer,saved-tabs,
  //   kind=ast,
  // ]
  function setEndpointAlias(alias) {
    try {
      if (alias) sessionStorage.setItem(ENDPOINT_ALIAS_KEY, alias);
      else sessionStorage.removeItem(ENDPOINT_ALIAS_KEY);
    } catch (e) { /* ignore */ }
    // Keep the widget's Tab alias box in step with EVERY alias change (Saved
    // Tabs follow-up 3, [ap:DLGU66]): a drive import names the tab long after
    // the widget was built, and a stale empty box used to be written back on
    // blur, wiping the alias.
    syncEndpointAliasBox();
    registerBrokerEndpoint();  // push the change to the broker immediately
    // Reflect the alias change in the browser tab title (if the feature is
    // enabled). Setting the alias renames the tab to 'Workflowy - <alias>';
    // clearing it releases the title back to Workflowy's own management.
    applyTabTitleFromAlias();
  }
  // Expose alias setter for the options/UI layer.
  try { self.glimpseSetEndpointAlias = setEndpointAlias; } catch (e) { /* ignore */ }

  // The Tabs drawer's alias box and
  // whether the user has typed in it since it last showed the stored alias
  // (Saved Tabs follow-up 3, [ap:DLGU66]). One box per page.
  let endpointAliasInputEl = null;
  let endpointAliasBoxEdited = false;

  // Show the tab's CURRENT alias in the box — called by setEndpointAlias on
  // every change, at widget build and when the alias row opens. Never
  // overwrites a box the user is typing in (focused); clears the edited flag.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.syncEndpointAliasBox-nemy,
  //   role=__lambdao_1.syncEndpointAliasBox,
  //   slice_labels=saved-tabs,nexus--broker,
  //   kind=ast,
  // ]
  function syncEndpointAliasBox() {
    const el = endpointAliasInputEl;
    if (!el) return;
    try {
      if (typeof document !== 'undefined' && document.activeElement === el) return;
    } catch (e) { /* ignore */ }
    el.value = getEndpointAlias() || '';
    endpointAliasBoxEdited = false;
  }

  // Commit the box to this tab's alias. `explicit` = Enter or the Set alias
  // button; otherwise (blur — clicking away, closing the widget) it commits
  // ONLY when the user actually typed in the box, so closing the widget can
  // never write back an alias it did not change. Always a no-op when the
  // trimmed value equals the stored alias. Returns true iff it wrote.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.commitEndpointAliasBox-2ypy,
  //   role=__lambdao_1.commitEndpointAliasBox,
  //   slice_labels=saved-tabs,nexus--broker,
  //   kind=ast,
  // ]
  function commitEndpointAliasBox(inputEl, explicit) {
    if (!inputEl) return false;
    if (!explicit && !endpointAliasBoxEdited) return false;
    const value = String(inputEl.value || '').trim();
    endpointAliasBoxEdited = false;
    if (value === (getEndpointAlias() || '')) return false;
    setEndpointAlias(value || null);
    return true;
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Default GLIMPSE tab (Dan, June 2026)
  // ─────────────────────────────────────────────────────────────────────────
  //
  // A per-broker ROUTING PREFERENCE: the user presses 'Set default' in ONE
  // tab's Tabs drawer to make untargeted GLIMPSEs (target_tab omitted)
  // land on THAT tab even when several tabs are connected — instead of the
  // broker returning a multi-tab 'ambiguous' error. The broker holds the
  // designation IN MEMORY (transient; tied to this tab's endpoint_id) and
  // broadcasts 'default_endpoint_changed' to every tab so each tab's deck can show
  // the right button state. Pressing 'Set default' on the tab that is ALREADY
  // the default clears it (toggle).
  //
  // brokerDefaultEndpointId mirrors the broker's current default for THIS
  // browser's view; defaultTabBtnEl is the button whose label we keep in sync.
  let brokerDefaultEndpointId = null;
  let defaultTabBtnEl = null;
  // Default-tab STAR (Dan, July 2026), now the Tabs drawer's Default-tab
  // toggle (renderDefaultTabBtnLabel paints it) so the user can see AND set
  // whether THIS tab is the default GLIMPSE target. Gold ⭐ = default; gray
  // ☆ = not default. Click sets THIS tab as default (set-only, never clears;
  // clicking the gold star is a no-op). Kept in sync by renderDefaultTabBtnLabel.
  let defaultTabStarEl = null;

  // Render the 'Set default' / 'Default tab ✓' button label from the current
  // broker default vs this tab's own endpoint_id. Safe to call before the
  // button exists (no-op until initializeUuidNavigator builds it).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDefaultTabBtnLabel-oe1q,
  //   role=function renderDefaultTabBtnLabel(),
  //   slice_labels=nexus--broker,nexus--explorer,
  //   kind=ast,
  // ]
  function renderDefaultTabBtnLabel() {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.tabs) GlimpseUI.tabs.update(); } catch (e) { /* ignore */ }
    let myId = null;
    try { myId = getEndpointId(); } catch (e) { myId = null; }
    const isDefault = !!myId && brokerDefaultEndpointId === myId;
    if (defaultTabBtnEl) {
      if (isDefault) {
        defaultTabBtnEl.textContent = '\u2B50 Default tab \u2713';
        defaultTabBtnEl.style.color = '#ffd479';
        defaultTabBtnEl.title = 'This tab is the DEFAULT for untargeted GLIMPSEs. '
          + 'Click to clear (untargeted GLIMPSEs revert to needing target_tab when '
          + 'multiple tabs are open).';
      } else {
        defaultTabBtnEl.textContent = 'Set default';
        defaultTabBtnEl.style.color = '';
        defaultTabBtnEl.title = 'Make THIS tab the default target for GLIMPSEs that '
          + "don't specify target_tab, even when multiple Workflowy tabs are open. "
          + 'Click again on the default tab to clear it.';
      }
    }
    // Header-strip star mirrors the SAME default-vs-not state, so it tracks
    // every broker 'default_endpoint_changed' broadcast for free (this is the
    // single re-render point both the section button and the star flow through).
    if (defaultTabStarEl) {
      if (isDefault) {
        defaultTabStarEl.textContent = '\u2B50'; // gold star
        defaultTabStarEl.style.opacity = '1';
        defaultTabStarEl.style.cursor = 'default';
        defaultTabStarEl.title = 'This tab is the DEFAULT for untargeted GLIMPSEs.';
      } else {
        defaultTabStarEl.textContent = '\u2606'; // hollow (gray) star
        defaultTabStarEl.style.opacity = '0.55';
        defaultTabStarEl.style.cursor = 'pointer';
        defaultTabStarEl.title = 'Click to make THIS tab the default target for '
          + "GLIMPSEs that don't specify target_tab.";
      }
    }
  }

  // Set THIS tab as the broker's default GLIMPSE target. SET-ONLY (never
  // clears): clicking the header star when it is already gold is a deliberate
  // no-op (the star is a status+set affordance, not a toggle, per Dan). The
  // section button (toggleDefaultTab) remains the clear path.
  // @beacon[
  //   id=broker-ext@set-default-tab-star,
  //   role=function setThisTabAsDefault(),
  //   slice_labels=nexus--broker,nexus--explorer,
  //   kind=ast,
  // ]
  function setThisTabAsDefault() {
    let myId = null;
    try { myId = getEndpointId(); } catch (e) { myId = null; }
    if (!myId) return;
    if (brokerDefaultEndpointId === myId) return; // already default -> no-op
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = 'block';
        uuidNavigatorOutputEl.textContent = 'WebSocket not connected (cannot set default tab).';
      }
      return;
    }
    try {
      ws.send(JSON.stringify({ action: 'set_default_endpoint', endpoint_id: myId }));
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] setThisTabAsDefault send failed:`, e);
    }
  }

  // Adopt a broker-reported default endpoint id and refresh the label.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.applyDefaultTabState-qs7o,
  //   role=function applyDefaultTabState(defaultEndpointId),
  //   slice_labels=nexus--broker,nexus--explorer,
  //   kind=ast,
  // ]
  function applyDefaultTabState(defaultEndpointId) {
    brokerDefaultEndpointId = defaultEndpointId || null;
    renderDefaultTabBtnLabel();
  }

  // Toggle THIS tab as the default: if already the default, clear it;
  // otherwise set it. Sends a frame straight to the broker (it handles this
  // routing-preference frame directly, like endpoint_register) and waits for
  // the broker's 'default_endpoint_changed' broadcast to update the label.
  // @beacon[
  //   id=broker-ext@toggle-default-tab,
  //   role=function toggleDefaultTab(),
  //   slice_labels=nexus--broker,nexus--explorer,
  //   kind=ast,
  // ]
  function toggleDefaultTab() {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = 'block';
        uuidNavigatorOutputEl.textContent = 'WebSocket not connected (cannot set default tab).';
      }
      return;
    }
    let myId = null;
    try { myId = getEndpointId(); } catch (e) { myId = null; }
    const alreadyDefault = !!myId && brokerDefaultEndpointId === myId;
    try {
      if (alreadyDefault) {
        ws.send(JSON.stringify({ action: 'clear_default_endpoint' }));
      } else {
        ws.send(JSON.stringify({ action: 'set_default_endpoint', endpoint_id: myId }));
      }
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] toggleDefaultTab send failed:`, e);
    }
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Tab rename on alias (Dan, June 2026)
  // ─────────────────────────────────────────────────────────────────────────
  //
  // When the user sets a tab alias AND the 'rename_tab_with_alias' setting is
  // enabled (default true), rename the browser tab to 'Workflowy - <alias>'.
  //
  // Why a MutationObserver and not a one-shot `document.title = ...`?
  // Workflowy is a single-page app that actively rewrites document.title as
  // the user zooms/navigates (to the current node name, "WorkFlowy", etc.).
  // A single assignment would be clobbered on the very next navigation. So we
  // install a MutationObserver on the <title> element's child text and, when
  // an alias rename is active, RE-ASSERT our desired title whenever anything
  // else changes it. A guard (only write when the current title differs from
  // our target) prevents an infinite observer loop.
  //
  // Cross-browser: document.title + a <title> MutationObserver is fully
  // supported in Chrome, Firefox, and Electron. The MAIN-world content script
  // can set document.title directly with no extra permissions. When the alias
  // is cleared (or the feature disabled), we disconnect the observer and do a
  // best-effort restore of the title Workflowy last set itself.
  let _tabTitleObserver = null;
  let _tabTitleDesired = null;      // the full title string we are enforcing
  let _tabTitlePreAlias = null;     // title observed just before we took over

  // ─────────────────────────────────────────────────────────────────────────
  // ANTI-BOUNCE TAB-TITLE OBSERVER (2026-07, Dan) -- the self-defending rewrite
  // of the original crisis guard.
  //
  // HISTORY: our tab-rename installs a <title> MutationObserver that re-asserts
  // our desired title whenever anything changes it. That is fine ALONE. But a
  // SECOND title-enforcing agent -- root-caused to a THIRD-PARTY "Tab Modifier"
  // Chrome extension (NOT Workflowy) that also ran a <title> observer -- created
  // a non-converging ping-pong (it writes its title -> our observer re-asserts
  // ours -> its observer re-asserts its -> ...), pegging the main thread and
  // hanging/crashing all of Chrome. Removing Tab Modifier fixed it; this guard
  // makes our feature immune to EVER re-entering that state (another such
  // extension, or Tab Modifier reinstalled).
  //
  // THE SAFETY: _enforceTabTitle counts how many times WE re-assert the title
  // within a rolling window. A normal SPA title change (Workflowy zoom) is a
  // SINGLE revert that then settles. A competing enforcer produces RAPID
  // repeated reverts. If we exceed TITLE_BOUNCE_MAX reverts within
  // TITLE_BOUNCE_WINDOW_MS, we conclude a fight is underway, PERMANENTLY tear
  // down our observer for this session (stop writing entirely -- we yield), and
  // surface a warning in the widget status. This CANNOT freeze: our own
  // participation is capped at ~TITLE_BOUNCE_MAX quick writes, then we bow out.
  //
  // Set _titleRewriteHardDisabled = true to force the whole feature off again
  // (the old crisis-guard behavior) without removing this machinery.
  const _titleRewriteHardDisabled = false;
  const TITLE_BOUNCE_MAX = 6;            // reverts allowed within the window
  const TITLE_BOUNCE_WINDOW_MS = 2000;   // rolling window
  let _titleConflictDetected = false;    // trips once; latches for the session
  let _titleBounceCount = 0;
  let _titleBounceWindowStart = 0;

  function _titleEl() {
    try {
      let el = document.querySelector('title');
      if (!el && document.head) {
        el = document.createElement('title');
        document.head.appendChild(el);
      }
      return el || null;
    } catch (e) {
      return null;
    }
  }

  // Re-assert the desired title if something changed it. Guarded so we never
  // write a value equal to the current one (no self-loop), AND rate-limited by
  // the anti-bounce detector: if we find ourselves re-asserting more than
  // TITLE_BOUNCE_MAX times within TITLE_BOUNCE_WINDOW_MS, a SECOND title
  // enforcer (e.g. a Tab-Modifier-style extension) is fighting us -> we YIELD
  // permanently (tear down our observer, stop writing) and warn the user. This
  // is the loop-breaker that makes the two-observer freeze impossible.
  function _enforceTabTitle() {
    if (!_tabTitleDesired || _titleConflictDetected) return;
    try {
      if (document.title === _tabTitleDesired) return;  // already ours; nothing to do.

      // Rolling-window bounce accounting BEFORE we write.
      const now = (typeof performance !== 'undefined' && performance.now)
        ? performance.now() : Date.now();
      if (now - _titleBounceWindowStart > TITLE_BOUNCE_WINDOW_MS) {
        // Window elapsed with no trip -> reset the counter (a lone SPA revert
        // every few seconds is normal and never trips).
        _titleBounceWindowStart = now;
        _titleBounceCount = 0;
      }
      _titleBounceCount += 1;
      if (_titleBounceCount > TITLE_BOUNCE_MAX) {
        // A competing enforcer is bouncing us. Yield the title for good (this
        // session): trip the latch, tear down our observer, stop writing, and
        // warn. We deliberately do NOT write again here.
        _titleConflictDetected = true;
        try { _stopTabTitleObserver(); } catch (e) { /* ignore */ }
        try { _warnTabTitleConflict(); } catch (e) { /* ignore */ }
        return;
      }
      document.title = _tabTitleDesired;
    } catch (e) { /* ignore */ }
  }

  // Surface the title-rewrite conflict to the user IN the widget status area
  // (uuidNavigatorOutputEl) plus a transient toast. The alias is STILL
  // registered with the broker, so target_tab targeting keeps working -- we say
  // so explicitly. Best-effort: never throw.
  function _warnTabTitleConflict() {
    const msg = '\u26A0 Tab-title rename disabled: another extension (e.g. "Tab '
      + 'Modifier") is also controlling this tab\u2019s title and was fighting '
      + 'ours. We yielded to avoid a freeze. You can STILL target this tab by its '
      + 'alias in MCP tools (target_tab="<alias>"); only the browser tab NAME is '
      + 'unaffected. Remove/disable the other extension to restore the rename.';
    try {
      if (uuidNavigatorOutputEl) {
        if (typeof revealUuidNavigatorOutputForAsyncStatus === 'function') {
          revealUuidNavigatorOutputForAsyncStatus();
        } else {
          uuidNavigatorOutputEl.style.display = 'block';
        }
        uuidNavigatorOutputEl.textContent = msg;
      }
    } catch (e) { /* ignore */ }
    try { if (typeof showDockToast === 'function') showDockToast(msg, 9000); } catch (e) { /* ignore */ }
    try { console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ${msg}`); } catch (e) { /* ignore */ }
  }

  function _startTabTitleObserver() {
    if (_tabTitleObserver) return;
    const titleEl = _titleEl();
    if (!titleEl || typeof MutationObserver === 'undefined') return;
    try {
      _tabTitleObserver = new MutationObserver(() => { _enforceTabTitle(); });
      // Observe child text changes (Workflowy replaces the <title> text node)
      // as well as the subtree, to catch either mutation style.
      _tabTitleObserver.observe(titleEl, { childList: true, characterData: true, subtree: true });
    } catch (e) {
      _tabTitleObserver = null;
    }
  }

  function _stopTabTitleObserver() {
    if (_tabTitleObserver) {
      try { _tabTitleObserver.disconnect(); } catch (e) { /* ignore */ }
      _tabTitleObserver = null;
    }
  }

  // Returns true when the tab-rename feature is currently enabled in settings.
  function _tabRenameEnabled() {
    return !!(extensionSettings && extensionSettings.rename_tab_with_alias);
  }

  // Compose the desired tab title from the configured affix word + position +
  // the given alias. Uses the shared GlimpseHotkeys.composeTabTitle so the
  // result matches the options-page live example byte-for-byte; falls back to
  // an inline equivalent if the shared module somehow didn't load.
  function _composeDesiredTabTitle(alias) {
    const affix = (extensionSettings && extensionSettings.tab_title_affix) || 'Workflowy';
    const position = (extensionSettings && extensionSettings.tab_title_affix_position) === 'suffix'
      ? 'suffix' : 'prefix';
    if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.composeTabTitle) {
      return GlimpseHotkeys.composeTabTitle(affix, position, alias);
    }
    const a = String(affix).trim() || 'Workflowy';
    return position === 'suffix' ? `${alias} - ${a}` : `${a} - ${alias}`;
  }

  // Apply (or release) the tab title based on the current alias + setting.
  // Idempotent and safe to call repeatedly: it is invoked on alias change,
  // on settings change, and once after initial settings load.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.applyTabTitleFromAlias-c59w,
  //   role=function applyTabTitleFromAlias(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function applyTabTitleFromAlias() {
    // HARD-DISABLE escape hatch (old crisis-guard behavior): if forced off, or
    // if the anti-bounce safety already tripped this session, do nothing to the
    // title and ensure no observer runs. The alias->broker registration is
    // unaffected (it happens in setEndpointAlias, not here), so target_tab MCP
    // targeting keeps working regardless.
    if (_titleRewriteHardDisabled || _titleConflictDetected) {
      _tabTitleDesired = null;
      try { _stopTabTitleObserver(); } catch (e) { /* ignore */ }
      return;
    }
    let alias = null;
    try { alias = getEndpointAlias(); } catch (e) { alias = null; }

    const wantRename = _tabRenameEnabled() && !!alias;

    if (wantRename) {
      // Remember the pre-takeover title once, so we can restore it later.
      if (_tabTitleDesired === null) {
        try { _tabTitlePreAlias = document.title; } catch (e) { _tabTitlePreAlias = null; }
      }
      _tabTitleDesired = _composeDesiredTabTitle(alias);
      _enforceTabTitle();
      _startTabTitleObserver();
    } else {
      // Feature off or alias cleared: stop enforcing and best-effort restore.
      const wasEnforcing = _tabTitleDesired !== null;
      _tabTitleDesired = null;
      _stopTabTitleObserver();
      if (wasEnforcing) {
        try {
          // Let Workflowy retake control; nudge it by restoring the title we
          // saw before we took over (Workflowy will overwrite on next nav).
          if (_tabTitlePreAlias != null) document.title = _tabTitlePreAlias;
        } catch (e) { /* ignore */ }
        _tabTitlePreAlias = null;
      }
    }
  }

  // tab_marker: a per-page-load id distinguishing physically-different tabs
  // even if sessionStorage was cloned by a tab-duplicate. Lives in a module
  // variable (NOT sessionStorage), so a duplicated tab gets a fresh one.
  const TAB_MARKER = genId('tm-');

  // @beacon[
  //   id=broker-ext@register-endpoint,
  //   role=registerBrokerEndpoint(): announce this tab to the broker as an addressable endpoint,
  //   slice_labels=nexus--broker,
  //   kind=ast,
  // ]
  function registerBrokerEndpoint() {
    try {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        // STEP 4 (WSLIVE): a re-register attempt while the mirror socket is
        // not OPEN is itself a diagnostic breadcrumb (it means the heal path
        // fired during a cold window; the SW's own reconnect will re-drive it).
        logWslive(`registerBrokerEndpoint skipped (socket not OPEN) for endpoint_id=${getEndpointId()}`);
        return;
      }
      ws.send(JSON.stringify({
        action: 'endpoint_register',
        endpoint_id: getEndpointId(),
        alias: getEndpointAlias(),
        title: (typeof document !== 'undefined' ? document.title : null),
        url: (typeof location !== 'undefined' ? location.href : null),
        tab_marker: TAB_MARKER,
      }));
      logWslive(`registerBrokerEndpoint SENT endpoint_id=${getEndpointId()}`);
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] registerBrokerEndpoint failed:`, e);
    }
  }

  // @carto-group id=client-group-1 label="Group number one"

  // @beacon[
  //   id=glimpse-ext@page-connect-websocket,
  //   slice_labels=nexus--broker,live-dom,
  //   kind=ast,
  //   comment=THE PAGE-WORLD (main-world content script) connectWebSocket -- distinct from the SW-side background.js connectWebSocket (nexus--broker). It constructs the BridgeSocket polyfill (page proxy to the SW's real socket), wires ws.onopen (endpoint register + ping + CARTO poll), the giant ws.onmessage Direction-A dispatch (extract_dom / get_extension_settings / get_slice_group_config / render_slice_modal_result / render_slice_row_result / the apply_slice_in_dock push receiver IIFE / etc.), ws.onerror, and ws.onclose (reconnect loop). ⭐ G3 EDIT SITE for the async dock-render-task refactor: ws.onclose here is where pending pendingSliceModalRenders promises must be REJECTED (liveness cleanup) so a socket drop mid-render routes through the ONE G2 error sink instead of hanging until a wall-clock timeout. Beaconed to DISAMBIGUATE from the SW-side twin (an agent told 'edit connectWebSocket's onclose for G3' must land HERE, in the page world, NOT background.js).,
  // ]
  function connectWebSocket() {
    if (isConnecting || (ws && ws.readyState === WebSocket.OPEN)) {
      return;
    }
    
    isConnecting = true;
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Connecting to`, WS_URL);
    
    try {
      ws = new BridgeSocket();
      // Expose WebSocket globally for UI helpers (e.g., CARTO CANCEL button).
      try {
        // eslint-disable-next-line no-undef
        window.ws = ws;
      } catch (e) {
        // In case window is not available for some reason, ignore.
      }
      
      ws.onopen = () => {
        console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ✅ Connected to Python MCP server`);
        isConnecting = false;
        try { if (typeof GlimpseUI !== 'undefined') GlimpseUI.setConnected(true); } catch (e) { /* ignore */ }
        
        if (reconnectInterval) {
          clearInterval(reconnectInterval);
          reconnectInterval = null;
        }
        
        // Register THIS tab as a broker endpoint so GLIMPSE requests can be
        // routed to it specifically (multiplexing across multiple tabs).
        registerBrokerEndpoint();

        // Send initial ping to keep connection alive
        ws.send(JSON.stringify({action: 'ping'}));
        console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Sent initial ping`);

        // @beacon[
        //   id=carto-jobs@ws-open-polling,
        //   role=Start polling for CARTO_REFRESH job status via carto_list_jobs,
        //   slice_labels=ra-carto-jobs,nexus--config,
        //   kind=span,
        //   comment=Start polling for CARTO_REFRESH job status via carto_list_jobs,
        // ]
        // Start polling for CARTO_REFRESH job status once per second (best-effort)
        if (!cartoJobsInterval) {
          cartoJobsInterval = setInterval(() => {
            try {
              if (!ws || ws.readyState !== WebSocket.OPEN) {
                return;
              }
              ws.send(JSON.stringify({ action: 'carto_list_jobs' }));
            } catch (err) {
              console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_list_jobs poll failed:`, err);
            }
          }, 1000);
        }
        // @beacon-close[
        //   id=carto-jobs@ws-open-polling,
        // ]
      };
      
      // @beacon[
      //   id=ws-onmessage@glimpse-ext,
      //   role=WebSocket message handler - dispatches MCP server requests to client handlers,
      //   slice_labels=nexus--broker,
      //   kind=span,
      //   comment=WebSocket message handler - dispatches MCP server requests to client handlers,
      // ]
      ws.onmessage = (event) => {
        try {
          const request = JSON.parse(event.data);
          if (request.action !== 'carto_list_jobs_result' && request.action !== 'carto_cancel_job_result') {
            console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] 📩 Request from Python:`, request.action);
          }
          
          if (request.action === 'extract_dom') {
            const result = extractDOMTree(request.node_id);
            // Stage-0 correlation: echo the server-supplied request_id (if any)
            // straight back on the response object so the MCP server can match
            // this response to the exact request it sent, instead of relying on
            // FIFO queue order. Harmless when request_id is absent (older server).
            if (result && typeof result === 'object' && request.request_id !== undefined) {
              result.request_id = request.request_id;
            }
            let payloadText = JSON.stringify(result);

            // Guard against huge expanded forests causing opaque Chrome bridge
            // drops or Python-side WebSocket timeouts. If the serialized
            // payload exceeds the user-configured limit, return a compact,
            // actionable error instead of attempting to send the giant tree.
            const maxKb = Number(extensionSettings.max_glimpse_payload_kb || 500);
            const maxBytes = Math.max(64, Math.min(10240, Math.round(maxKb))) * 1024;
            const payloadBytes = getSerializedByteLength(payloadText);
            if (result && result.success !== false && payloadBytes > maxBytes) {
              // The size we just measured (payloadBytes) is the FULL node tree:
              // the actual bytes that cross the WebSocket to the server. This
              // guard is therefore a WEBSOCKET-TRANSPORT limit, not a limit on
              // the eventual tool-call output. In Markdown mode the server
              // strips UUIDs + Cartographer metadata AFTER this hop, so the
              // text finally returned to the agent is typically far smaller
              // than this transport size. The extension cannot measure that
              // smaller rendered size (it does not render Markdown). We use the
              // as_markdown flag forwarded by the server (see api_client_nexus
              // workflowy_glimpse) purely to phrase the error truthfully.
              const isMarkdownMode = request.as_markdown === true;
              const fullKb = (payloadBytes / 1024).toFixed(1);
              const limitKb = (maxBytes / 1024).toFixed(0);
              let errorText;
              if (isMarkdownMode) {
                errorText =
                  `GLIMPSE payload too large for the WebSocket transport. ` +
                  `IMPORTANT: this limit is measured on the FULL node tree (UUIDs + Cartographer metadata) ` +
                  `that crosses the WebSocket \u2014 NOT on the final Markdown output. ` +
                  `In Markdown mode the SERVER strips that metadata AFTER the transfer, so the text actually ` +
                  `returned to the agent is usually MUCH smaller than the figure below. ` +
                  `The bottleneck here is purely WebSocket transport, not your tool-call output size. ` +
                  `To see this GLIMPSE, raise the extension's "Max GLIMPSE payload" setting to fit the full ` +
                  `(pre-Markdown) transport size shown below. ` +
                  `[FUTURE TODO: this single setting currently conflates two distinct concerns \u2014 ` +
                  `(1) WebSocket transport size (this number) and (2) rendered tool-call output size ` +
                  `(the much smaller Markdown result). These should become two separate limits.] ` +
                  `Node count: ${result.node_count || 0}. Depth: ${result.depth || 0}. ` +
                  `Full WebSocket payload: ${fullKb} KB. Current limit: ${limitKb} KB.`;
              } else {
                errorText =
                  `The expanded Workflowy view is too large to send through GLIMPSE in one response. ` +
                  `Collapse some branches, zoom into a smaller subtree, or raise the extension's Max GLIMPSE ` +
                  `payload setting if you know this machine can handle it. ` +
                  `Node count: ${result.node_count || 0}. Depth: ${result.depth || 0}. ` +
                  `Estimated payload: ${fullKb} KB. Limit: ${limitKb} KB.`;
              }
              const err = {
                success: false,
                code: 'glimpse_payload_too_large',
                error: errorText,
                markdown_mode: isMarkdownMode,
                node_count: result.node_count || 0,
                depth: result.depth || 0,
                payload_bytes_estimate: payloadBytes,
                payload_limit_bytes: maxBytes,
                payload_limit_kb: Math.round(maxBytes / 1024),
                // Stage-0 correlation: echo request_id on the error path too, so
                // an oversized-payload error still resolves the correct waiter.
                request_id: request.request_id,
              };
              payloadText = JSON.stringify(err);
              ws.send(payloadText);
              console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Refused oversized GLIMPSE payload:`, err);
            } else {
              ws.send(payloadText);
              console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ✅ Sent response:`, result.node_count || 0, 'nodes',
                result._virtualization_warning && result._virtualization_warning.possible_truncation ? '(blocked: not scrolled to bottom)' : `(${(payloadBytes / 1024).toFixed(1)} KB)`);
            }
          } else if (request.action === 'get_extension_settings') {
            // MCP-initiated Direction-A request (the SECOND such request after
            // GLIMPSE/extract_dom): the server is asking THIS tab for its LIVE
            // note-session config. We answer from the in-memory extensionSettings
            // mirror (kept fresh by adoptExtensionSettings on every SW settings
            // broadcast), echoing request_id so the broker routes the reply back
            // to ONLY the originating MCP server (1-to-1 correlation; no node_id
            // shim needed -- this rides the generic request_id rail).
            let nsTags = [];
            let globalTags = [];
            try {
              if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.parseExpandTagPrefixes) {
                nsTags = GlimpseHotkeys.parseExpandTagPrefixes(extensionSettings.note_session_tags);
                globalTags = GlimpseHotkeys.parseExpandTagPrefixes(extensionSettings.global_tags);
              }
            } catch (e) { /* fall through to raw */ }
            // parseExpandTagPrefixes returns canonical ('#'-less) tokens; re-add
            // the leading '#' so the server's trailing-tag matcher (which works
            // in '#tag' space) compares correctly.
            const hashed = (arr) => (Array.isArray(arr) ? arr : []).map(
              (t) => (typeof t === 'string' && t.length && !t.startsWith('#')) ? `#${t}` : t,
            );
            // LOCAL-ANCHOR postfix words: bare words (NOT '#'-tags), so they
            // are NOT run through parseExpandTagPrefixes / hashed(). Pass the
            // sanitized in-memory list straight through, defaulting to
            // ['local'] so an older stored settings blob (predating this
            // field) still yields a usable postfix on the server side. The
            // server's _local_anchor_postfixes_from_reply re-sanitizes +
            // re-defaults, so this is belt-and-suspenders, never the sole
            // guard.
            const localPostfixes = Array.isArray(extensionSettings.note_session_local_postfixes)
              && extensionSettings.note_session_local_postfixes.length
                ? extensionSettings.note_session_local_postfixes.filter(
                    (w) => typeof w === 'string' && w.trim().length,
                  )
                : ['local'];
            // FAVORITE-ANCHOR postfix words: the same bare-word pass-through
            // discipline as the local list above (NOT '#'-tags, so no
            // parseExpandTagPrefixes / hashed()), defaulting to ['fav'] so an
            // older stored settings blob (predating this field) still yields
            // a usable postfix on the server side. The server's
            // _favorite_anchor_postfixes_from_reply re-sanitizes + re-defaults,
            // so this is belt-and-suspenders, never the sole guard.
            const favoritePostfixes = Array.isArray(extensionSettings.note_session_favorite_postfixes)
              && extensionSettings.note_session_favorite_postfixes.length
                ? extensionSettings.note_session_favorite_postfixes.filter(
                    (w) => typeof w === 'string' && w.trim().length,
                  )
                : ['fav'];
            const reply = {
              action: 'get_extension_settings_result',
              success: true,
              note_session_tags: hashed(nsTags),
              global_tags: hashed(globalTags),
              default_note_sessions_parent:
                (typeof extensionSettings.default_note_sessions_parent === 'string'
                  ? extensionSettings.default_note_sessions_parent.trim()
                  : '') || null,
              note_session_local_postfixes:
                (localPostfixes && localPostfixes.length) ? localPostfixes : ['local'],
              note_session_favorite_postfixes:
                (favoritePostfixes && favoritePostfixes.length) ? favoritePostfixes : ['fav'],
              // Archive Reads: the ONE folder NEXUS reads export archives
              // from; the daemon remembers the last value it saw here, so
              // archive reads never need a connected tab.
              archive_folder:
                typeof extensionSettings.archive_folder === 'string'
                  ? extensionSettings.archive_folder.trim()
                  : '',
              // Default Markdown folder (the F12+4 standalone case): public
              // through system.config.get. Trimmed; blank/absent -> null.
              default_markdown_folder:
                (typeof extensionSettings.default_markdown_folder === 'string'
                  ? extensionSettings.default_markdown_folder.trim()
                  : '') || null,
              // Project Maps location: the user's Workflowy node pointer
              // (UUID, 8-hex or [ap:…]). Public through system.config.get as
              // project_maps_location — a pointer only, never resolved or
              // interpreted. Trimmed; blank/absent -> null.
              project_maps_location:
                (typeof extensionSettings.project_maps_location === 'string'
                  ? extensionSettings.project_maps_location.trim()
                  : '') || null,
              request_id: request.request_id,
            };
            ws.send(JSON.stringify(reply));
          } else if (request.action === 'get_slice_group_config') {
            // MCP-initiated Direction-A request (the F8 slice-group copy
            // button's NESTED settings read). The server asks THIS tab for its
            // LIVE slice-group + postfix config so it — the SINGLE settings
            // reader — can compile the Workflowy membership search string
            // server-side. U7 ([ap:256S33]): the GROUP state (expand_groups /
            // active_group) is answered from the DURABLE STORE —
            // chrome.storage via the SW's get_expand_groups bridge kind — NOT
            // from the in-memory extensionSettings mirror. The mirror has two
            // unsequenced write paths (persistExpandGroups' synchronous
            // self-update + the late storage.onChanged broadcast echo adopted
            // by adoptExtensionSettings), so it can be transiently REVERTED;
            // answering from it fed the server's read-modify-write a stale
            // merge base, and sequential single-field updates reverted each
            // other (the [-N] order-index flicker rode inside the reverted
            // stored name). The mirror remains the source for the sync-blob
            // VOCABULARY below (postfix words, global-never list, note-session
            // vocab — race-free data classes that never ride the local
            // expand_groups key). A failed durable read is a LOUD failure
            // (success:false) — NEVER a silent mirror fallback for group
            // state. Echoing request_id so the broker routes the reply back to
            // ONLY the originating MCP server (generic request_id rail). The
            // server never trusts the client to compile; it only reads config
            // here.
            requestDurableExpandGroups().then((durable) => {
              if (!durable || durable.ok !== true) {
                ws.send(JSON.stringify({
                  action: 'get_slice_group_config_result',
                  success: false,
                  error: 'durable expand_groups read via the service worker failed: '
                    + ((durable && durable.error) || 'unknown bridge error')
                    + ' (no in-memory mirror fallback for group state)',
                  request_id: request.request_id,
                }));
                return;
              }
              let _sliceGroups = [];
              let _sliceActive = null;
              try {
                if (typeof GlimpseHotkeys !== 'undefined'
                    && GlimpseHotkeys.normalizeExpandGroups
                    && GlimpseHotkeys.resolveActiveGroupId) {
                  _sliceGroups = GlimpseHotkeys.normalizeExpandGroups(
                    durable.expand_groups,
                  );
                  _sliceActive = GlimpseHotkeys.resolveActiveGroupId(
                    durable.active_group, _sliceGroups,
                  );
                } else {
                  _sliceGroups = Array.isArray(durable.expand_groups)
                    ? durable.expand_groups : [];
                  _sliceActive = durable.active_group || null;
                }
              } catch (e) { /* fall through to raw */ }
              const _cfgReply = {
                action: 'get_slice_group_config_result',
                success: true,
                // Canonical groups (each { id, name, prefixes, root_uuid }) —
                // sourced from the durable store (U7), normalized exactly as
                // the mirror-sourced reply always was.
                expand_groups: _sliceGroups,
                active_group: _sliceActive,
                // Postfix words + global-never-expand list (server joins/uses).
                // S05 render_lens Stage-0 context needs both slice policy and
                // Anchor Dock boundary vocabulary from this ONE config read.
                // These are tiny shared-settings lists, not document content.
                // Still sourced from the in-memory mirror: sync-blob data
                // classes, race-free — U7 changes ONLY the group-state source.
                note_session_tags: GlimpseHotkeys.parseExpandTagPrefixes(
                  extensionSettings.note_session_tags
                ).map((tag) => tag.startsWith('#') ? tag : `#${tag}`),
                note_session_local_postfixes:
                  Array.isArray(extensionSettings.note_session_local_postfixes)
                  && extensionSettings.note_session_local_postfixes.length
                    ? extensionSettings.note_session_local_postfixes.filter(
                        (x) => typeof x === 'string' && x.trim()
                      )
                    : ['local'],
                // FAVORITE-ANCHOR postfix words: the same bare-word filter +
                // ['fav'] fallback idiom as the local list. The LensSpec
                // Stage-0 Dock boundary classifies with the FULL family
                // vocabulary from this ONE config read, so a --fav-only Dock
                // must be recognised here too (a missing key would leave that
                // boundary on the shipped default words).
                note_session_favorite_postfixes:
                  Array.isArray(extensionSettings.note_session_favorite_postfixes)
                  && extensionSettings.note_session_favorite_postfixes.length
                    ? extensionSettings.note_session_favorite_postfixes.filter(
                        (x) => typeof x === 'string' && x.trim()
                      )
                    : ['fav'],
                f8_postfix_auto_expand: extensionSettings.f8_postfix_auto_expand || 'expand',
                f8_postfix_suppress: extensionSettings.f8_postfix_suppress || 'suppress',
                f8_postfix_deprecated: extensionSettings.f8_postfix_deprecated || 'deprecated',
                f8_global_never_expand_tags: Array.isArray(extensionSettings.f8_global_never_expand_tags)
                  ? extensionSettings.f8_global_never_expand_tags : [],
                request_id: request.request_id,
              };
              ws.send(JSON.stringify(_cfgReply));
            }).catch((e) => {
              // The async branch runs OUTSIDE the dispatch's synchronous
              // try/catch — any handler exception must still produce a LOUD
              // shaped reply so the server never hangs until its transport
              // timeout (and never silently answers from the mirror).
              try {
                ws.send(JSON.stringify({
                  action: 'get_slice_group_config_result',
                  success: false,
                  error: 'get_slice_group_config handler failed: '
                    + ((e && e.message) ? e.message : String(e)),
                  request_id: request.request_id,
                }));
              } catch (e2) { /* socket already gone; server times out loudly */ }
            });
          } else if (request.action === 'get_current_modal_render_spec') {
            // @beacon[
            //   id=glimpse-md-dock@ws-get-current-modal-render-spec,
            //   slice_labels=nexus--md-preview,
            //   kind=span,
            //   comment=MCP-initiated Direction-A LEAF query backing glimpse(render_spec='modal') -- the 'GLIMPSE exactly what I'm looking at in the docked modal' capability. The server asks THIS tab for the scope+focus it is CURRENTLY showing; we answer from the ONE shared helper currentDockRenderSpecWithSelectedFocus(), which reads in-memory dock state ONLY (no compute, no nested round-trip, so NO deadlock note applies): dockedSliceContext.render_spec (the server-adopted RenderProjectionSpec the dock last rendered) with the currently-selected tree-view row (dockedListRows[dockedSelectedIndex]) merged in as the occurrence-exact focus field. Only well-defined for a cache-sourced SLICE render (dockedRenderSource==='slice'); a live-DOM dock has no server-side scope to reproduce, so we reply success:false with actionable guidance. The agent types ZERO UUIDs -- the blob is the tab's OWN server-canonical scope -- so this eliminates focus-UUID hallucination at the source. Echoes request_id so the broker routes the reply to ONLY the originating MCP server (generic request_id rail).,
            // ]
            // The server is asking what the docked modal is currently showing,
            // so it can re-project that exact scope+focus server-side (the
            // render_spec='modal' path). We answer purely from in-memory dock
            // state via the SAME helper the ribbon copy button uses -- one
            // source of truth for the full spec+focus blob.
            const _mrsReply = Object.assign(
              {
                action: 'get_current_modal_render_spec_result',
                request_id: request.request_id,
              },
              currentDockRenderSpecWithSelectedFocus(),
            );
            ws.send(JSON.stringify(_mrsReply));
          } else if (request.action === 'set_slice_groups') {
            // MCP-initiated Direction-A WRITE (the slice-group create/update
            // MCP tools). The server has already done all policy/normalization
            // (tag base-collapse, id minting, field merge) and sends the FULL
            // canonical expand_groups array + the active_group id to persist.
            // We persist via the SAME path the Slices drawer uses (persistExpandGroups
            // -> normalize -> atomic set_extension_settings SW write -> in-
            // memory update -> broadcast to all tabs), then repaint the
            // Slices drawer if it's on screen, and ACK with the persisted
            // (re-normalized) groups + active id so the server returns ground
            // truth to the agent. request_id is echoed so the broker routes the
            // ACK back to ONLY the originating MCP server.
            const _ack = {
              action: 'set_slice_groups_result',
              success: false,
              request_id: request.request_id,
            };
            try {
              const _groups = Array.isArray(request.expand_groups) ? request.expand_groups : [];
              const _active = (typeof request.active_group === 'string' && request.active_group)
                ? request.active_group : currentActiveGroupId();
              persistExpandGroups(_groups, _active);
              // Reflect the persisted (normalized) state back to the server.
              let _normGroups = _groups;
              let _normActive = _active;
              try {
                if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.normalizeExpandGroups) {
                  _normGroups = GlimpseHotkeys.normalizeExpandGroups(_groups);
                  _normActive = GlimpseHotkeys.resolveActiveGroupId(_active, _normGroups);
                }
              } catch (e) { /* fall back to raw */ }
              _ack.success = true;
              _ack.expand_groups = _normGroups;
              _ack.active_group = _normActive;
              // Keep the Slices drawer in sync immediately.
              try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) GlimpseUI.refreshDrawer('slices'); } catch (e) { /* ignore */ }
            } catch (e) {
              _ack.error = (e && e.message) ? e.message : String(e);
            }
            ws.send(JSON.stringify(_ack));
          } else if (request.action === 'compile_slice_search_result') {
            // Reply to the slice-group copy button's browser-initiated
            // correlated request. Resolve the pending promise keyed on the
            // client-minted request_id (broker routed this reply back to this
            // tab). See requestCompileSliceSearch.
            handleCompileSliceSearchResult(request);
          } else if (request.action === 'resolve_node_titles_result') {
            // Reply to the Slice groups drawer's root-title lookup (browser-initiated,
            // correlated; see requestResolveNodeTitles).
            handleResolveNodeTitlesResult(request);
          } else if (request.action === 'mutate_node_tags_result') {
            // Reply to a Q4 batch Workflowy tag-mutation request. Resolve the
            // pending promise keyed on the client-minted request_id (broker
            // routed this reply back to this tab). See requestMutateNodeTags.
            handleMutateNodeTagsResult(request);
          } else if (request.action === 'merge_slice_groups_result') {
            // Reply to a MergeSliceGroups request. Resolve the pending promise
            // keyed on the client-minted request_id. See requestMergeSliceGroups.
            handleMergeSliceGroupsResult(request);
          } else if (request.action === 'anchor_dock_update_result') {
            // Reply to an Anchors-modal star toggle. Resolve the pending
            // promise keyed on the client-minted request_id. See
            // requestAnchorDockUpdate.
            handleAnchorDockUpdateResult(request);
          } else if (request.action === 'list_anchors_for_widget_result') {
            // Reply to the anchor-view section's read-only "List anchors"
            // button. The SERVER delegated to the SAME list_anchors tool path
            // (same local-anchor suppression, same visual-order cache walk),
            // and this tab only formats/copies/displays the plain UUID/name list.
            handleAnchorListForWidgetResult(request);
          } else if (request.action === 'f8_expansion_plan_result') {
            // Reply to the live F8 keypress's browser-initiated correlated
            // request. Resolve the pending promise keyed on the client-minted
            // request_id (broker routed this reply back to this tab); runF8
            // Expansion then executes the returned plan. See
            // requestF8ExpansionPlan / handleF8ExpansionPlanResult.
            handleF8ExpansionPlanResult(request);
          } else if (request.action === 'broker_request_endpoint_register'
                     || request.type === 'broker_request_endpoint_register') {
            // The SW (re)connected to the broker and is asking every tab to
            // (re)announce its endpoint registration.
            registerBrokerEndpoint();
          } else if (request.type === 'endpoint_collision') {
            // Two tabs reported the same endpoint_id (likely a duplicated tab
            // with cloned sessionStorage). Regenerate ours and re-register so
            // each physical tab has a distinct endpoint_id.
            console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Endpoint id collision; regenerating.`);
            regenerateEndpointId();
            registerBrokerEndpoint();
          } else if (request.type === 'default_endpoint_changed') {
            // The broker told every tab which endpoint is now the DEFAULT
            // GLIMPSE tab (set/cleared by a user button press, or self-cleared
            // when a tab closed). Update THIS tab's 'Set default' button label
            // so it reads 'Default tab ✓' only on the tab that is the default.
            applyDefaultTabState(request.default_endpoint_id || null);
          } else if (request.type === 'set_default_endpoint_rejected'
                     || request.action === 'set_default_endpoint_rejected') {
            // GHOST-ENDPOINT SELF-HEAL ([ap:WSFLAP2]). The broker refused our
            // 'Set default' because THIS tab's endpoint_id is not in its live
            // roster -- our endpoint was dropped during an MV3 service-worker
            // reconnect and (because registerBrokerEndpoint is otherwise only
            // called from ws.onopen) was never re-registered. The broker has
            // LEFT the existing default untouched (no more destructive clobber
            // of the other tab's default). Our job: re-register this endpoint
            // so we stop being a ghost, then tell the user to click again.
            // (We deliberately do NOT auto-retry the set here: re-registration
            // is async on the broker; a single explicit re-click after healing
            // is simpler and race-free than chaining an auto-retry.)
            console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] set_default_endpoint rejected `
              + `(ghost endpoint); re-registering this tab.`, request.error || '');
            try { registerBrokerEndpoint(); } catch (e) { /* best-effort */ }
            // Reconcile our button label to the broker's real (unchanged)
            // default so we don't show a stale/half state.
            applyDefaultTabState(request.default_endpoint_id || null);
            if (uuidNavigatorOutputEl) {
              uuidNavigatorOutputEl.style.display = 'block';
              uuidNavigatorOutputEl.textContent =
                'This tab had lost its broker registration; it has been '
                + "re-registered. Click 'Set default' again.";
            }
          } else if (request.action === 'open_node_in_windsurf_result') {
            handleOpenNodeInWindsurfResult(request);
          } else if (request.action === 'uuid_path_result') {
            handleUuidPathResult(request);
          } else if (request.action === 'refresh_nodes_export_cache_status') {
            handleRefreshCacheStatus(request);
          } else if (request.action === 'refresh_nodes_export_cache_result') {
            handleRefreshCacheResult(request);
          } else if (request.action === 'bulk_apply_visible_nodes_result') {
            handleBulkApplyVisibleResult(request);
          } else if (request.action === 'classify_bulk_f12p3_result') {
            handleClassifyBulkF12p3Result(request);
          } else if (request.action === 'render_markdown_modal_result') {
            // Docked-modal SERVER render reply. Resolve the pending promise
            // keyed on the client-minted request_id (rides the generic
            // request_id rail; the broker routed this reply back to this tab).
            handleRenderMarkdownModalResult(request);
          } else if (request.action === 'render_slice_modal_result') {
            // Apply-slice (Tier 1) cache-projected render reply. Resolve the
            // pending promise keyed on the client-minted request_id (same
            // generic rail; the broker routed it back to this tab). See
            // requestSliceModalRender / handleRenderSliceModalResult.
            handleRenderSliceModalResult(request);
          } else if (request.action === 'render_slice_row_result') {
            // Apply-slice PER-ROW render reply (the SINGLE / above-threshold
            // path: clicking a tree-view row in a large applied slice fires
            // render_slice_row, and the server replies render_slice_row_result).
            // BUG FIX (Dan, July 2026): this branch was MISSING, so the per-row
            // reply arrived but matched no dispatch case and was silently
            // dropped -> requestSliceRowRender's pending promise never resolved
            // -> it timed out -> the dock painted 'GLIMPSE server unavailable'
            // ~timeout later on EVERY middle-row click of a large slice. It
            // rides the SAME generic request_id rail as render_slice_modal_result
            // and resolves through the SAME handler (which keys purely on
            // request_id, not action), exactly as the requestSliceRowRender
            // doc comment already promised.
            handleRenderSliceModalResult(request);
          } else if (request.action === 'render_lightning_dom_capture_result') {
            // SCOPED LIGHTNING ROD reply (ap:LRSCOPE): a Lightning Rod confined
            // to the dock's current frozen artifact (DOM-frozen or slice-base).
            // Resolve the pending promise keyed on the client-minted
            // request_id (its own small pending map, mirroring
            // compile_slice_search). The reply is a kind='dom_capture'
            // ephemeral artifact; triggerLightningRod routes it through
            // displaySliceInDock -> the crack-closer -> displayScopedDom
            // CaptureInDock (never a durable spec).
            handleRenderLightningDomCaptureResult(request);
          } else if (request.action === 'apply_slice_in_dock') {
            // MCP-INITIATED UI COMMAND (Dan, July 2026): the agent asked, via
            // glimpse(slice_group=..., push_to_modal=true), to render a slice
            // group straight into THIS tab's docked Markdown modal -- the
            // server-push twin of a human clicking APPLY. It rides the SAME
            // generic request_id rail as GLIMPSE (the broker routed it to this
            // one target tab and will route our ack back to ONLY the originating
            // MCP server). Unlike every other Direction-A request (extract_dom /
            // get_extension_settings / get_slice_group_config), which asks the
            // tab to COMPUTE data, this one COMMANDS a UI action -- so we invoke
            // the exact same shared apply function the APPLY button uses
            // (applySliceGroupIntoDock), forwarding the agent-supplied sort as an
            // EXPLICIT override (never the tab's global dock sort). We ack with
            // success + a small summary; the shared function paints the dock and
            // arms the live-GUI-sync watcher exactly as a button-Apply would.
            (async () => {
              // ⭐ ACK-ON-RECEIPT, RENDER ASYNC (Dan, Aug 2026 -- the fix for
              // the render_symbols push_to_modal 20s timeout, [ap:TMO20S]).
              // A large dynamic beacon slice (~50 symbols) takes ~a minute to
              // resolve+prerender client-side, which blew the MCP side's fixed
              // 20s apply_slice_in_dock ack window. The transport question
              // ('did the command arrive and is the socket warm?') and the
              // WORK question ('did the 60-node dock finish painting?') were
              // conflated into one post-render ack. We now DECOUPLE them: ack
              // IMMEDIATELY once the socket is confirmed warm (command
              // accepted), THEN run applySliceGroupIntoDock DETACHED so the
              // dock fills while the human watches -- exactly Dan's 'like
              // watching the agent work' framing. The MCP tool returns fast on
              // this receipt-ack.
              //
              // WHAT THIS DELIBERATELY DROPS (and why it's safe): the ack no
              // longer carries the post-render render_scope/node_count/
              // render_mode courtesy echo to the agent (they are only known
              // AFTER the render we're no longer awaiting). This is a
              // SANCTIONED special-case break in the usual client<->server
              // render_scope symmetry, valid because: (1) the DOCK still adopts
              // its render_scope INTERNALLY inside applySliceGroupIntoDock ->
              // displaySliceInDock (client provenance for Refresh/per-row is
              // fully preserved); (2) the SERVER does nothing with the echoed
              // render_scope but pass it through as tool output (see
              // _glimpse_push_slice_to_modal); (3) render_symbols is
              // agent-originated-only (no ribbon gesture), so no human-in-GUI
              // state goes stale. Only the agent's post-hoc confirmation stat
              // is lost -- an acceptable trade to never time out.
              //
              // FAILURE is still LOUD + INSTANT: if ensureSocketReady fails
              // (genuinely down socket) we ack a FAILURE rather than fire the
              // render, so 'did it arrive' stays actionable; only the render
              // DURATION is decoupled, never the arrival signal.
              const ack = {
                action: 'apply_slice_in_dock_result',
                request_id: request.request_id,
                success: false,
              };
              // OPAQUE WIRE: the push carries the WHOLE request as ONE nested
              // render_spec blob -- the SOLE scope/view contract on the wire.
              // Reconstruct the spec via the SAME normalizer adoptRenderScope
              // uses (it reads the blob's scope/view fields + the opaque
              // lightning selection), then drive the shared apply path from it.
              // The (group_id, root_uuid, lightning) truth table -- SAME as the
              // GLIMPSE tool -- is carried by the blob: group_id (slice lens),
              // root_uuid (bare RAW-DUMP root -> the zero-token anchor push),
              // or BOTH (slice lens scoped to an override root), or lightning
              // (the group-less 4th cell). At least one scope is present
              // (glimpse() rejects a bare live-DOM push). The SERVER branches
              // on presence to project the right subtree.
              const pushSpec = normalizeRenderScopeToSpec(
                (request.render_spec && typeof request.render_spec === 'object') ? request.render_spec : {}
              );
              const gid = (typeof pushSpec.group_id === 'string' && pushSpec.group_id) ? pushSpec.group_id : null;
              const rid2 = (typeof pushSpec.root_uuid === 'string' && pushSpec.root_uuid.trim()) ? pushSpec.root_uuid.trim() : '';
              // LIGHTNING ROD scope: the 4th push cell. When present, the
              // opaque `pushSpec.lightning` selection {mode, tags?, query?,
              // query_mode?, symbols?, root_uuids?, favor?, match_scope} rides
              // alongside root_uuid (gid stays null -- lightning is group-less).
              // Forwarded to the SAME shared apply fn; the SERVER injects the
              // predicate at the one projection point (gather short-circuits to
              // the raw-text tag outline; render_symbols resolves symbols->LCA
              // server-side).
              const lightning2 = (pushSpec.lightning && typeof pushSpec.lightning === 'object' && pushSpec.lightning.mode)
                ? pushSpec.lightning : null;
              try {
                if (!gid && !rid2 && !lightning2) {
                  // Missing scope is a fast, deterministic failure -- ack it
                  // immediately (no render to attempt).
                  ack.error = 'apply_slice_in_dock: missing scope (need group_id, root_uuid, and/or lightning).';
                  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(ack));
                  return;
                }
                // Wake the SW/socket if it went cold during a long idle read.
                // Its SUCCESS is the receipt-ack's meaning: 'command arrived,
                // socket is warm, render is starting'. Its FAILURE is a loud,
                // instant negative ack (never silently fire-and-forget a render
                // into a dead socket).
                let socketReady = false;
                try { socketReady = await ensureSocketReady(4000); } catch (e) { socketReady = false; }
                if (!socketReady && !(ws && ws.readyState === WebSocket.OPEN)) {
                  ack.error = 'apply_slice_in_dock: no live socket to render into (service worker did not wake).';
                  try {
                    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(ack));
                  } catch (e2) { /* ignore -- originating server will time out and report */ }
                  return;
                }
                // ── G1 CLAIM-ON-INTENT: stake this push's place in the shared
                //    dockedRenderGeneration supersession clock NOW, before the
                //    (possibly ~minute-long) detached render begins. Two pushes
                //    (or a push then a manual Apply) racing => each claims a
                //    distinct, monotonically-increasing generation at intent
                //    time; only the LATEST-claimed one survives the validate in
                //    displaySliceInDock, so an earlier push can never paint over
                //    a newer render even though both round-trips are in flight.
                //    Claiming HERE (at intent) rather than at paint time is what
                //    makes most-recent-INTENT-wins correct. ──
                const myGen = ++dockedRenderGeneration;
                // ── RECEIPT-ACK: fire NOW, BEFORE the (possibly ~minute-long)
                //    render. This is what defeats the 20s timeout. ──
                ack.success = true;
                ack.rendering = true;  // signal: dock is filling asynchronously
                if (gid) ack.group_id = gid;
                if (rid2) ack.root_uuid = rid2;
                if (lightning2) ack.lightning = lightning2;
                try {
                  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(ack));
                } catch (e) { /* ignore -- originating server will time out and report */ }

                // ── DETACHED RENDER: fill the dock while the human watches.
                //    NOT awaited by the ack above; the dock adopts its own
                //    render_scope internally here -- client provenance for
                //    Refresh/per-row is fully preserved.
                //
                //    TIMEOUT ([ap:TMO20S-B]): pass a GENEROUS renderTimeoutMs
                //    (180s) so a large render_symbols slice (~50 symbols, ~a
                //    minute of server-side resolve+prerender) does NOT hit
                //    requestSliceModalRender's 12s interactive default and
                //    resolve(null) -> paint nothing. The push is already
                //    decoupled from the MCP ack; the human just watches the
                //    dock fill.
                //
                //    NEVER-SILENT ([ap:TMO20S-B]): the earlier code fired this
                //    with only a .catch (which caught THROWS but NOT a
                //    resolve(null) timeout/ERR), so a timed-out render vanished
                //    with no dock feedback -- the exact 'nothing appears'
                //    symptom. We now inspect the RESOLVED result: a null/
                //    unsuccessful render shows an explicit dock toast so a
                //    render-half failure can never again be invisible. ──
                //
                //    "The Rail, side by side": the Reader pane may be hidden
                //    (a panel open alone) or a picker sheet may be open; an
                //    agent's push re-shows the Reader so what it sent is seen.
                try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted() && GlimpseUI.showReaderPane) GlimpseUI.showReaderPane(); } catch (e) { /* ignore */ }
                applySliceGroupIntoDock(gid, {
                  // ALL view knobs come from the push's ONE render_spec blob
                  // (reconstructed as pushSpec above) -- the server-initiated
                  // render carries its OWN sort/since/headings/descend choice
                  // (sourced from the MCP tool args), never the tab's dock
                  // state. sort_by uses the wire 'none' sentinel for natural
                  // order, which applySliceGroupIntoDock/requestSliceModalRender
                  // already treat as the default-sort branch.
                  sortBy: (pushSpec.sort_by === null || pushSpec.sort_by === undefined)
                    ? null
                    : ((typeof pushSpec.sort_by === 'string' && pushSpec.sort_by) ? pushSpec.sort_by : 'none'),
                  sortDir: (typeof pushSpec.sort_direction === 'string' && pushSpec.sort_direction) ? pushSpec.sort_direction : 'asc',
                  // Carry `since` as the object/null wire shape only.
                  since: (pushSpec.since != null ? sinceFromWire(pushSpec.since) : null),
                  headingsOnly: !!pushSpec.headings_only,
                  descendPolicy: (String(pushSpec.descend_policy || '').trim().toLowerCase() === 'stop_at_child_anchors')
                    ? 'stop_at_child_anchors' : 'all',
                  // [ap:EPR86W] part a: the depth leg rides the pushed blob
                  // (a raw-root-only knob; forwarded so the pushed render and
                  // every later Refresh/per-row re-projection keep the cap).
                  recursive: (pushSpec.recursive === false) ? false : true,
                  // SERVER-SIDE SCOPE root: bare raw-dump root (gid null) or
                  // slice override root (gid present) OR the lightning root
                  // (gid null + lightning present). '' => the group's default
                  // root (a plain slice push).
                  rootUuid: rid2,
                  // SELECTION scope (title-only vs title+body) for a slice /
                  // slice-override push; a lightning push carries it inside
                  // lightning2.match_scope instead.
                  matchScope: (typeof pushSpec.match_scope === 'string') ? pushSpec.match_scope : 'name',
                  // LIGHTNING scope: null for slice/raw-dump pushes.
                  lightning: lightning2,
                  // Generous render timeout for the (possibly ~minute-long)
                  // detached push render; interactive callers omit this and
                  // keep the shared interactive default.
                  renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS,
                  // G1: hand the CLAIMED generation to the shared apply path so
                  // the early bail + the central displaySliceInDock validate can
                  // drop this render if a newer intent supersedes it mid-flight.
                  renderGeneration: myGen,
                  // No hooks: the push has no button UI to flash/glow.
                }).then((res) => {
                  // resolve(null) (transport/timeout) OR success!==true
                  // (server error / empty result) -> the dock painted nothing;
                  // surface it LOUDLY so a render-half failure is never silent.
                  if (!res || res.success !== true) {
                    try {
                      const detail = (res && res.error)
                        ? String(res.error)
                        : 'render timed out or returned no result (try Refresh, or check the MCP server log).';
                      showDockToast('\u26A0 Push render did not complete: ' + detail, 8000);
                    } catch (e2) { /* ignore */ }
                  }
                }).catch((e) => {
                  try {
                    showDockToast('\u26A0 Push render failed: ' + ((e && e.message) ? e.message : String(e)), 8000);
                  } catch (e2) { /* ignore */ }
                });
              } catch (e) {
                // A synchronous failure BEFORE the receipt-ack fired: ack the
                // failure so the agent is not left hanging.
                if (!ack.success) {
                  ack.error = (e && e.message) ? e.message : String(e);
                  try {
                    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(ack));
                  } catch (e2) { /* ignore */ }
                }
              }
            })();
          } else if (request.action === 'bulk_generate_markdown_result') {
            handleBulkGenerateMarkdownResult(request);
          } else if (request.action === 'refresh_file_node_result'
              || request.action === 'refresh_folder_node_result'
              || request.action === 'generate_markdown_file_result'
              || request.action === 'materialize_markdown_file_result') {
            // @beacon[
            //   id=carto-launch-feedback@ws-result-branches,
            //   slice_labels=ra-carto-jobs,
            //   kind=span,
            //   comment=Dispatch the four single-shot CARTO launch result actions (F12+1 file/folder, F12+3 single, F12+4/+5) to the ONE shared refusal/ack handler. Before this branch these replies were dropped silently, so an overlap/cooldown refusal appeared to do nothing.,
            // ]
            handleCartoLaunchResult(request);
            // @beacon-close[
            //   id=carto-launch-feedback@ws-result-branches,
            // ]
          } else if (request.action === 'classify_bulk_materialize_result') {
            // F12+4 bulk eligibility verdict (the FIRST server-queried menu-
            // visibility decision). Resolve the pending popup promise keyed by
            // node_id so showF12ActionPopup can enable/append the '4' row.
            handleClassifyBulkMaterializeResult(request);
          } else if (request.action === 'bulk_materialize_markdown_result') {
            handleBulkMaterializeMarkdownResult(request);
          } else if (request.action === 'expand_nexus_roots') {
            // @beacon[
            //   id=f8@ws-action-handler,
            //   slice_labels=live-dom,
            //   kind=span,
            //   comment=Browser-side WebSocket receiver for the agent/remote 'expand_nexus_roots' action: runs the same F8 expand-all-visible-roots over the live DOM and replies expand_nexus_roots_result. This is the latent hook for automating GLIMPSE-this-topic without a human pressing F8; there is currently no server/MCP sender of this action.,
            // ]
            // Agent-triggered: expand all visible #nexus-- roots
            const opts = request.options || {};
            expandAllVisibleNexusRoots(opts);
            ws.send(JSON.stringify({
              success: true,
              action: 'expand_nexus_roots_result',
              expanded: true
            }));
            // @beacon-close[
            //   id=f8@ws-action-handler,
            // ]
          } else if (request.action === 'carto_list_jobs_result') {
            // @beacon[
            //   id=carto-jobs@ws-carto-result-branch,
            //   slice_labels=ra-carto-jobs,
            //   kind=span,
            //   role=Dispatch CARTO_REFRESH job list updates to handleCartoJobsResult,
            //   comment=Dispatch CARTO_REFRESH job list updates to handleCartoJobsResult,
            // ]
            handleCartoJobsResult(request);
            // @beacon-close[
            //   id=carto-jobs@ws-carto-result-branch,
            // ]
          } else if (request.action === 'carto_cancel_job_result') {
            if (!request.success) {
              console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_cancel_job_result error:`, request.error);
            }
            // Surface the pending/stop acknowledgement on the shared transient
            // feedback line; the next carto_list_jobs poll still owns the list.
            handleCartoLaunchResult(request);
          } else if (request.action === 'carto_clear_job_history_result') {
            if (!request.success) {
              console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_clear_job_history_result error:`, request.error);
              if (cartoJobsEl) {
                cartoJobsEl.textContent = `Clear job history failed: ${request.error || 'Unknown error'}`;
              }
            } else if (cartoJobsEl) {
              cartoJobsEl.textContent = `Cleared ${request.deleted_jobs || 0} job(s), ${request.deleted_artifacts || 0} artifact(s).`;
            }
            // Next carto_list_jobs poll will refresh the visible list.
          }
          
        } catch (error) {
          console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Error handling message:`, error);
          if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({
              success: false,
              error: error.message
            }));
          }
        }
      };
      // @beacon-close[
      //   id=ws-onmessage@glimpse-ext,
      // ]
      
      ws.onerror = (error) => {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] WebSocket error:`, error);
        isConnecting = false;
      };
      
      ws.onclose = () => {
        console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ⚠️ Disconnected from Python MCP server`);
        try { if (typeof GlimpseUI !== 'undefined') GlimpseUI.setConnected(false); } catch (e) { /* ignore */ }
        ws = null;
        try {
          // eslint-disable-next-line no-undef
          window.ws = null;
        } catch (e) {
          // Ignore if window not available.
        }
        isConnecting = false;

        // G3 LIVENESS CLEANUP (transport gone). The BridgeSocket just closed
        // (MV3 SW eviction, network churn, broker restart). Any in-flight
        // render_slice_modal / render_slice_row promise can NEVER resolve now
        // -- its reply will never arrive over this dead socket -- so settle
        // them all immediately instead of leaking a promise + a 180s timer
        // until the leak-cap fires. Each is resolved with null, the SAME
        // 'render failed' signal the leak-cap timeout uses, so a socket drop
        // mid-push routes through the ONE existing G2 failure sink (the push
        // receiver's dock toast / the APPLY button's flash('ERR')) rather than
        // hanging. Generation-agnostic on purpose: the transport is gone, so
        // every pending render is moot regardless of dockedRenderGeneration.
        // NOTE: for a push, the MCP-side receipt-ack ([ap:TMO20S]) ALREADY
        // fired (success:true, rendering:true) before the detached render, so
        // this socket-close failure surfaces ONLY as client-side dock feedback
        // -- the agent is never told, by design.
        try { failAllPendingSliceRenders('websocket closed (transport gone)'); } catch (e) { /* ignore */ }

        if (!reconnectInterval) {
          reconnectInterval = setInterval(connectWebSocket, RECONNECT_DELAY);
        }
      };
      
    } catch (error) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Failed to create WebSocket:`, error);
      isConnecting = false;
      
      if (!reconnectInterval) {
        reconnectInterval = setInterval(connectWebSocket, RECONNECT_DELAY);
      }
    }
  }

  // ───────────────────────────────────────────────────────────────────────
  // ensureSocketReady — cold-service-worker race helper.
  //
  // MV3 evicts the extension service worker (which owns the only real
  // WebSocket) after ~30s idle. The docked Markdown modal encourages long
  // idle reading periods with zero Workflowy mutations and zero socket
  // traffic, so the SW evicts; the page-side BridgeSocket then reflects a
  // CLOSED/null socket. Previously, browser-initiated actions (F12/F9/etc.)
  // checked readyState !== OPEN and immediately surfaced "GLIMPSE server
  // unavailable", DROPPING the user's keypress even though a reconnect would
  // have succeeded within a beat.
  //
  // This helper instead kicks a reconnect and AWAITS the socket becoming
  // OPEN (up to timeoutMs), so callers can `await ensureSocketReady()` and
  // proceed normally on the common case (SW just needed waking), only
  // showing an error if the reconnect genuinely fails. Pairs with the SW's
  // outbound queue (background.js) which buffers+flushes frames sent during
  // the cold window.
  // ───────────────────────────────────────────────────────────────────────
  // @beacon[
  //   id=glimpse-ext@ensure-socket-ready,
  //   slice_labels=nexus--broker,
  //   kind=ast,
  //   comment=Awaitable cold-SW reconnect helper: triggers connectWebSocket and resolves true once the BridgeSocket reports OPEN (polling), false on timeout; lets F12/F9 handlers wake an evicted MV3 service worker instead of failing fast,
  // ]
  function ensureSocketReady(timeoutMs) {
    const deadline = Date.now() + (Number.isFinite(timeoutMs) ? timeoutMs : 4000);
    return new Promise((resolve) => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        resolve(true);
        return;
      }
      // Kick a (re)connect if one isn't already in flight.
      try { connectWebSocket(); } catch (e) { /* poll will retry */ }
      const POLL_MS = 100;
      const timer = setInterval(() => {
        if (ws && ws.readyState === WebSocket.OPEN) {
          clearInterval(timer);
          resolve(true);
          return;
        }
        if (Date.now() > deadline) {
          clearInterval(timer);
          resolve(false);
          return;
        }
        // Keep nudging a reconnect in case the BridgeSocket settled CLOSED.
        if (!ws || ws.readyState === WebSocket.CLOSED) {
          try { connectWebSocket(); } catch (e) { /* keep polling */ }
        }
      }, POLL_MS);
    });
  }

  /**
   * UUID Hover Helper - copy Workflowy node UUIDs without DevTools
   * 
   * Algorithm (v3.9.0+):
   * - Tracks cursor position on mousemove
   * - F2 keyup → copy all UUIDs in path (instant)
   * - F3 keyup → copy leaf UUID only (instant)
   * - Mousemove hides tooltip
   * - No park timer needed (F2/F3 press is explicit intent)
   */
  let lastMousePos = null;
  let uuidTooltipEl = null;

  // Deck state ("The Rail"): the deck root, so the selection listener ignores
  // clicks inside it, and the hidden status sink the Activity log observes.
  let uuidNavigatorEl = null;
  let uuidNavigatorOutputEl = null;
  // Container for async CARTO_REFRESH job summaries (F12)
  let cartoJobsEl = null;
  // Dedicated transient launch-feedback line (refusals/acks) inside cartoJobsEl.
  // Kept as a distinct child div so the ~1Hz carto_list_jobs poll repaint never
  // stomps it (handleCartoJobsResult re-inserts it at the top of each repaint).
  let cartoLaunchFeedbackEl = null;
  // Pending transient launch-feedback text, held in closure so the poll's
  // repaint (which destroys child elements via textContent) can re-render it.
  let _cartoLaunchFeedbackText = '';
  // Polling interval handle for CARTO job status
  let cartoJobsInterval = null;
  // Snapshot of the CARTO status line(s) currently displayed in the Jobs drawer,
  // assembled from the STRUCTURED job data by handleCartoJobsResult (NOT
  // scraped from the DOM, so it's always clean multi-line text). The drawer's
  // 'Copy status' action copies exactly this. Updated on every poll render so
  // a click always copies what is on screen at that instant.
  let lastRenderedCartoStatusLines = [];
  // Watchdog for /nodes-export cache refresh status. If the terminal
  // result WebSocket message is dropped/missed, do not leave the Activity log
  // claiming "Refreshing..." forever.
  let refreshCacheStatusTimeout = null;
  const REFRESH_CACHE_STATUS_STALE_MS = 180000;
  // Module-level mirror of the skip-toggle state. The button's primary state
  // lives inside initializeUuidNavigator(), but cache-refresh status handlers
  // are top-level functions; they need a read-only view so a late/missed
  // refresh status frame cannot leave the output line stuck on "Refreshing..."
  // while the user has explicitly enabled the skip window.
  let cacheRefreshSkipActiveForStatus = false;
  let cacheRefreshSkipDeadlineMsForStatus = 0;
  // Tracks whether the next uuid_path_result should be rendered in FULL
  // (verbose) mode rather than compact mode.
  let uuidNavigatorFullMode = false;
  // F12 action popup state
  let f12PopupEl = null;
  let f12PopupState = null;

  // @beacon[
  //   id=auto-beacon@ensureUuidTooltipElement-pm6x,
  //   role=function ensureUuidTooltipElement(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function ensureUuidTooltipElement() {
    if (uuidTooltipEl) return uuidTooltipEl;
    const el = document.createElement('div');
    el.id = 'glimpse-uuid-tooltip';
    el.className = 'nx-float';
    el.style.position = 'absolute';
    el.style.zIndex = '9999';
    el.style.display = 'none';
    el.style.pointerEvents = 'none';
    try { el.setAttribute('data-theme', GlimpseUI.themeName()); } catch (e) { /* ignore */ }
    glimpseFloatLayer().appendChild(el);
    uuidTooltipEl = el;
    return el;
  }

  function hideUuidTooltip() {
    if (uuidTooltipEl) {
      uuidTooltipEl.style.display = 'none';
    }
  }

  function showUuidTooltip(targetEl, uuid, copied, verboseMode) {
    const el = ensureUuidTooltipElement();
    const rect = targetEl.getBoundingClientRect();
    
    // Hide any existing tooltip first to prevent ghost positioning
    hideUuidTooltip();
    
    // Build hierarchical path (same as clipboard format)
    const pathData = [];
    let current = targetEl;
    while (current) {
      const name = extractNodeName(current) || 'Untitled';
      const nodeUuid = current.getAttribute('projectid');
      pathData.unshift({name, uuid: nodeUuid});
      current = current.parentElement && current.parentElement.closest('div[projectid]');
    }
    
    // Format tooltip to match clipboard (with inline backticks for ancestors)
    const lines = [];
    pathData.forEach((node, depth) => {
      const prefix = '#'.repeat(depth + 1);
      lines.push(`${prefix} ${node.name}`);
      if (verboseMode) {
        lines.push(`\`${node.uuid}\``);
        lines.push('');
      }
    });
    
    // Always show final UUID with arrow indicator
    if (verboseMode) {
      lines.push('--> Use Leaf UUID:');
      lines.push(`\`${uuid}\``);
    } else {
      lines.push('');
      lines.push(`→ \`${uuid}\``);
    }
    
    if (copied) {
      lines.push('');
      const mode = verboseMode ? ' (verbose)' : '';
      lines.push(`✓ Copied${mode}`);
    }
    
    el.textContent = lines.join('\n');
    
    // Position tooltip below cursor, accounting for scroll offset
    const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
    el.style.top = `${top}px`;
    el.style.left = `${left}px`;
    el.style.display = 'block';
    clearTimeout(el._hideTimer);
    el._hideTimer = setTimeout(() => {
      hideUuidTooltip();
    }, 10000);
  }

  function showUuidTooltipText(targetEl, text) {
    const el = ensureUuidTooltipElement();
    const rect = targetEl.getBoundingClientRect();
    
    // Hide any existing tooltip first to prevent ghost positioning
    hideUuidTooltip();
    
    // Add "Copied" indicator
    const displayLines = text.split('\n');
    displayLines.push('');
    displayLines.push('✓ Copied (from server)');
    
    // Render with blue bullets (same logic as Navigator widget)
    el.textContent = '';
    el.innerHTML = '';
    
    displayLines.forEach((line) => {
      const lineDiv = document.createElement('div');
      
      // Add hanging indent styling (matches renderUuidNavigatorPath)
      lineDiv.style.whiteSpace = 'pre-wrap';
      lineDiv.style.paddingLeft = '12px';
      lineDiv.style.textIndent = '-12px';
      
      // Preserve blank lines by giving them minimal content
      if (line.trim().length === 0) {
        lineDiv.innerHTML = '&nbsp;';  // Non-breaking space prevents collapse
      } else {
        // Check for header with bullet: "# ⦿ Name" or "## • Name"
        const headerMatch = line.match(/^(#+)(\s+)([⦿•])(\s+)(.*)$/);
        if (headerMatch) {
          const hashes = headerMatch[1];
          const bullet = headerMatch[3];
          const rest = headerMatch[5];
          
          const hashesNode = document.createTextNode(hashes + ' ');
          const bulletSpan = document.createElement('span');
          bulletSpan.textContent = bullet;
          bulletSpan.style.color = '#66b3ff';
          const spaceNode = document.createTextNode(' ');
          const restNode = document.createTextNode(rest);
          
          lineDiv.appendChild(hashesNode);
          lineDiv.appendChild(bulletSpan);
          lineDiv.appendChild(spaceNode);
          lineDiv.appendChild(restNode);
        } else {
          // Check for arrow lines: "→ Use Leaf UUID:" or "→ `uuid`"
          const arrowMatch = line.match(/^(\s*)(→)(\s*)(.*)$/);
          if (arrowMatch) {
            const leading = arrowMatch[1] || '';
            const arrow = arrowMatch[2];
            const between = arrowMatch[3] || ' ';
            const tail = arrowMatch[4] || '';
            
            if (leading) {
              lineDiv.appendChild(document.createTextNode(leading));
            }
            const arrowSpan = document.createElement('span');
            arrowSpan.textContent = arrow;
            arrowSpan.style.color = '#66b3ff';
            lineDiv.appendChild(arrowSpan);
            lineDiv.appendChild(document.createTextNode(between + tail));
          } else {
            // Plain text line (UUID, checkmark, etc.)
            lineDiv.textContent = line;
          }
        }
      }
      
      el.appendChild(lineDiv);
    });
    
    // Position tooltip below cursor, accounting for scroll offset
    const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
    el.style.top = `${top}px`;
    el.style.left = `${left}px`;
    el.style.display = 'block';
    clearTimeout(el._hideTimer);
    el._hideTimer = setTimeout(() => {
      hideUuidTooltip();
    }, 10000);
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.ensureF12ActionPopup-rcxo,
  //   role=function ensureF12ActionPopup(),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  function ensureF12ActionPopup() {
    if (f12PopupEl) return f12PopupEl;
    const el = document.createElement('div');
    el.id = 'glimpse-f12-popup';
    el.className = 'nx-float';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.display = 'none';
    try { el.setAttribute('data-theme', GlimpseUI.themeName()); } catch (e) { /* ignore */ }
    glimpseFloatLayer().appendChild(el);
    f12PopupEl = el;
    return el;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.hideF12ActionPopup-g2d0,
  //   role=function hideF12ActionPopup(),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  function hideF12ActionPopup() {
    if (f12PopupEl) {
      f12PopupEl.style.display = 'none';
    }
    f12PopupState = null;
  }

  // @beacon[
  //   id=glimpse-path@getCartographerHeaderInfo,
  //   role=function getCartographerHeaderInfo(noteText),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Parse the first Path:/Root: header and LINE COUNT metadata used by extension-side F12 routing,
  // ]
  function getCartographerHeaderInfo(noteText) {
    const lines = String(noteText || '').split('\n');
    let firstHeader = '';
    let hasLineCount = false;

    // HEADER DETECTION MUST MIRROR THE PYTHON CONTRACT (parse_path_or_root_from_note
    // / _extract_path_header_from_note in api_client_nexus.py): a Cartographer
    // FILE/FOLDER header is ONLY ever the VERY FIRST LINE, and its FIRST
    // whitespace-delimited token must be EXACTLY 'Path:' or 'Root:'. This is
    // deliberately strict so that ordinary NOTE PROSE deeper in the note (e.g. a
    // pasted discussion line like 'Root:/Path ancestor OR default_markdown_folder')
    // is NOT misread as a real header. The old version scanned EVERY line with a
    // loose startsWith(), which mis-classified such a node as a FOLDER and hid the
    // F12+4 'materialize' action. (Bug: a Dump Bay note quoting 'Root:/Path ...'.)
    // NOTE: use .split(/\s+/)[0] WITHOUT a limit. JS String.split(re, 1) does
    // NOT stop at the first whitespace — the limit only truncates the result
    // array, so on a no-leading-whitespace line it can return the WHOLE string
    // as element 0. The unlimited split yields the true first token. This also
    // matches the Python contract (first_line.split(None, 1)[0]) exactly, incl.
    // requiring the space after the colon ('Path: x', not 'Path:x').
    const firstStripped = (lines.length ? lines[0] : '').trim();
    if (firstStripped) {
      const firstToken = firstStripped.split(/\s+/)[0] || '';
      if (firstToken === 'Path:' || firstToken === 'Root:') {
        firstHeader = firstStripped;
      }
    }

    // LINE COUNT: may legitimately appear on a later metadata line of a real
    // mapped file node, so this detection still scans all lines (it only ever
    // CONFIRMS a file, never mis-promotes prose to a header).
    lines.forEach((line) => {
      const stripped = line.trim();
      if (stripped.startsWith('LINE COUNT:')) {
        hasLineCount = true;
      }
    });

    return { firstHeader, hasLineCount };
  }

  // @beacon[
  //   id=glimpse-path@pathHeaderLooksLikeFile,
  //   role=function pathHeaderLooksLikeFile(firstHeader, nameText),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Infer file-vs-folder semantics from a Path: header and visible node name for F12 action routing,
  // ]
  function pathHeaderLooksLikeFile(firstHeader, nameText) {
    const header = String(firstHeader || '').trim();
    if (!header.startsWith('Path:')) return false;

    const pathValue = header.slice('Path:'.length).trim().replace(/^['"]|['"]$/g, '');
    if (!pathValue || pathValue === '.' || pathValue.endsWith('/') || pathValue.endsWith('\\')) {
      return false;
    }

    const lowerPath = pathValue.toLowerCase();
    const lowerName = String(nameText || '').trim().toLowerCase();

    // Manual file nodes may not yet have a LINE COUNT header because they were
    // created directly in Workflowy before any Cartographer refresh. If the
    // Path: value (or the visible node name) clearly ends with a filename
    // extension, treat the target as a FILE node so F12 can offer file actions
    // such as Markdown roundtrip generation.
    if (/(^|[\\/])[^\\/]+\.[^\\/.\s]+$/.test(lowerPath)) return true;
    if (/\.[a-z0-9_-]+$/.test(lowerName)) return true;
    return false;
  }

  // @beacon[
  //   id=glimpse-path@classifyF12Target,
  //   role=function classifyF12Target(nameText, noteText),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Classify a hovered Workflowy node as folder/file/node from Path:/Root: and Cartographer note headers,
  // ]
  function classifyF12Target(nameText, noteText) {
    const note = String(noteText || '');
    const { firstHeader, hasLineCount } = getCartographerHeaderInfo(note);

    if (firstHeader.startsWith('Root:')) return 'folder';
    if (firstHeader.startsWith('Path:')) {
      return (hasLineCount || pathHeaderLooksLikeFile(firstHeader, nameText)) ? 'file' : 'folder';
    }
    // F12+4 "saved generated file" regime (Dan, 2026): a node that lives INSIDE
    // a mapped Markdown file and was materialized with "keep the generated .md"
    // carries a DUMMY metadata block whose FIRST line is 'MD_PATH:' and whose
    // BODY holds an absolute 'Path:' line (see _extract_dummy_path_from_metadata_block
    // / refresh_file_node_beacons on the Python side). Such a node is NOT a
    // plain AST 'node' — a direct F12+1 on it must re-split the saved subset .md.
    // Classify it as 'file' so the popup offers the "Async file refresh" action
    // (which sends refresh_file_node with this node's UUID; the server reads the
    // dummy-block Path:). This MUST come before the generic MD_PATH:/BEACON
    // 'node' fallback below, since the dummy block also contains 'MD_PATH:'.
    if (noteHasDummyPathBlock(note)) {
      return 'file';
    }
    if (note.includes('AST_QUALNAME:') || note.includes('BEACON (') || note.includes('MD_PATH:')) {
      return 'node';
    }
    return 'unsupported';
  }

  // @beacon[
  //   id=glimpse-path@noteHasDummyPathBlock,
  //   role=function noteHasDummyPathBlock(noteText),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Detect the F12+4 "saved generated file" dummy metadata block: first line exactly 'MD_PATH:' with a 'Path:' line inside the block (before its closing '---'). Mirrors the Python _extract_dummy_path_from_metadata_block contract so classifyF12Target can route a saved-regime node to the 'file' action set rather than the generic 'node' set.,
  // ]
  function noteHasDummyPathBlock(noteText) {
    const lines = String(noteText || '').split('\n');
    if (!lines.length || lines[0].trim() !== 'MD_PATH:') return false;
    for (let i = 1; i < lines.length; i++) {
      const stripped = lines[i].trim();
      if (stripped === '---') break;
      const firstToken = stripped ? stripped.split(/\s+/)[0] : '';
      if (firstToken === 'Path:') return true;
    }
    return false;
  }

  function showTransientHoverText(targetEl, text, timeoutMs = 6000) {
    if (!targetEl) return;
    const tooltip = ensureUuidTooltipElement();
    const rect = targetEl.getBoundingClientRect();
    const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
    tooltip.style.top = `${top}px`;
    tooltip.style.left = `${left}px`;
    tooltip.textContent = text;
    tooltip.style.display = 'block';
    clearTimeout(tooltip._hideTimer);
    tooltip._hideTimer = setTimeout(() => {
      hideUuidTooltip();
    }, timeoutMs);
  }

  // @beacon[
  //   id=glimpse-path@dispatchF12RefreshAction,
  //   role=function dispatchF12RefreshAction(state, cartoAsync, force),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Route extension-side F12 actions to file vs folder refresh requests based on classified Path:/Root: semantics. U5: a confirmed force=true (only ever sent by the popup's two-step override row) rides in the WS payload so the daemon threads the explicit per-run fail-closed-guard override into the job JSON; absent = normal guarded run and old daemons ignore the key.,
  // ]
  function dispatchF12RefreshAction(state, cartoAsync, force) {
    if (!state || !state.uuid || !ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }

    const payload = {
      action: state.targetType === 'folder' ? 'refresh_folder_node' : 'refresh_file_node',
      node_id: state.uuid,
      node_name: state.name,
      node_note: state.note,
      carto_async: !!cartoAsync,
    };
    if (force) {
      // U5 fail-closed override: ONLY the popup's confirmed override row sets
      // this. The key is omitted entirely for normal runs so older daemons
      // (which do not know it) behave exactly as before.
      payload.force = true;
    }
    ws.send(JSON.stringify(payload));

    let message = 'Starting refresh...';
    if (force) {
      message = 'Starting FORCED refresh (mass-deletion guards overridden for this run)...';
    } else if (state.targetType === 'folder') {
      message = 'Starting async CARTO_REFRESH for folder subtree...';
    } else if (state.targetType === 'file') {
      message = 'Starting async CARTO_REFRESH for file node...';
    } else if (cartoAsync) {
      message = 'Starting async CARTO_REFRESH for containing file...';
    } else {
      message = 'Running fast node beacon update + visual file refresh...';
    }
    showTransientHoverText(state.projectEl, message, cartoAsync ? 10000 : 6000);
    return true;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.dispatchF12BulkApplyAction-ye7w,
  //   role=function dispatchF12BulkApplyAction(state),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  // ]
  function dispatchF12BulkApplyAction(state) {
    if (!state || !state.uuid || !ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }

    const visibleTree = extractVisibleActionTree(state.uuid);
    if (!visibleTree || !visibleTree.success) {
      const errorText = visibleTree && visibleTree.error
        ? visibleTree.error
        : 'Failed to extract visible subtree for batch apply.';
      showTransientHoverText(state.projectEl, errorText, 6000);
      return false;
    }

    const payload = {
      action: 'bulk_apply_visible_nodes',
      root_uuid: state.uuid,
      root_name: state.name,
      root_note: state.note,
      root_mode: state.targetType,
      visible_tree: visibleTree,
    };
    ws.send(JSON.stringify(payload));

    const message = state.targetType === 'folder'
      ? 'Starting bulk visible beacon/tag apply for folder subtree...'
      : 'Starting bulk visible beacon/tag apply for file...';
    showTransientHoverText(state.projectEl, message, 10000);
    return true;
  }

  // @beacon[
  //   id=glimpse-path@findEnclosingFileFromNode,
  //   role=function findEnclosingFileFromNode(state),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Walk DOM ancestors from an AST/beacon node to find the enclosing FILE node by Path:/Root: header,
  // ]
  function findEnclosingFileFromNode(state) {
    if (!state || !state.projectEl) return null;

    // Walk up DOM ancestors looking for a node whose note has a Path: or Root: header.
    // The first such ancestor is treated as the enclosing FILE/FOLDER target. This is
    // the same heuristic used server-side in update_beacon_from_node and lets the user
    // trigger the file-level bulk apply from any descendant AST/beacon node WITHOUT
    // scrolling the file node back into view (a long-standing UX trap that causes the
    // file refresh to delete tags on nodes that scrolled OFF the bottom of the viewport).
    let current = state.projectEl.parentElement
      && state.projectEl.parentElement.closest('div[projectid]');
    while (current) {
      const ancestorUuid = current.getAttribute('projectid');
      if (!ancestorUuid) {
        current = current.parentElement
          && current.parentElement.closest('div[projectid]');
        continue;
      }

      const ancestorName = extractNodeName(current);
      const ancestorNote = extractNodeNote(current);
      const ancestorType = classifyF12Target(ancestorName, ancestorNote);

      if (ancestorType === 'file' || ancestorType === 'folder') {
        return {
          uuid: ancestorUuid,
          name: ancestorName,
          note: ancestorNote,
          targetType: ancestorType,
          projectEl: current,
        };
      }

      current = current.parentElement
        && current.parentElement.closest('div[projectid]');
    }
    return null;
  }

  // @beacon[
  //   id=glimpse-path@dispatchF12BulkApplyForContainingFile,
  //   role=function dispatchF12BulkApplyForContainingFile(state),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Run F12+2 bulk visible apply targeting the AST node's enclosing FILE - safe to invoke when the file node is scrolled out of view,
  // ]
  function dispatchF12BulkApplyForContainingFile(state) {
    if (!state || !state.uuid || !ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }

    const fileState = findEnclosingFileFromNode(state);
    if (!fileState) {
      showTransientHoverText(
        state.projectEl,
        'Could not locate enclosing FILE/FOLDER ancestor (Path:/Root: header).',
        6000,
      );
      return false;
    }

    // Use the SAME bulk-apply dispatcher rooted at the FILE node. Because Workflowy
    // keeps ancestor DOM elements rendered regardless of scroll position, the
    // extractVisibleActionTree call inside dispatchF12BulkApplyAction successfully
    // captures the entire currently-visible subtree under the file -- the same payload
    // you would get if you scrolled up and triggered F12+2 directly on the file node.
    return dispatchF12BulkApplyAction(fileState);
  }

  // @carto-group id=client-group-5 label="Client group five"

  // @beacon[
  //   id=glimpse-path@getF12ActionOptions,
  //   role=function getF12ActionOptions(state),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Select available F12 actions from extension-side file/folder/node classification derived from Cartographer headers,
  // ]
  function getF12ActionOptions(state) {
    if (!state) return [];

    if (state.targetType === 'folder') {
      return [
        {
          key: '1',
          label: 'Async folder refresh',
          detail: 'Detached CARTO_REFRESH over this subtree',
          disabled: false,
          onSelect: () => dispatchF12RefreshAction(state, true),
        },
        {
          key: '2',
          label: 'Bulk visible beacon/tag apply',
          detail: 'Apply current visible Workflowy metadata in one batch',
          disabled: !F12_BULK_VISIBLE_APPLY_ENABLED,
          onSelect: () => dispatchF12BulkApplyAction(state),
        },
      ];
    }

    if (state.targetType === 'file') {
      const { firstHeader } = getCartographerHeaderInfo(state.note);
      const loweredHeader = String(firstHeader || '').toLowerCase();
      const loweredName = String(state.name || '').toLowerCase();
      // A saved-regime F12+4 node (lives inside a mapped Markdown file, kept
      // its generated subset .md) has neither a '.md' firstHeader (its first
      // note line is 'MD_PATH:') nor a '.md' name (it's a heading title), yet
      // it IS by definition a Markdown file and must offer option 3 (F12+3
      // roundtrip write-back). noteHasDummyPathBlock detects that dummy block;
      // its Python twin _extract_dummy_path_from_metadata_block is what the
      // F12+3 pipeline uses to target the saved .md. (classifyF12Target
      // already routes such a node to 'file' via the same predicate.)
      const isMarkdownFile =
        loweredHeader.endsWith('.md') ||
        loweredHeader.endsWith('.markdown') ||
        loweredName.includes('.md') ||
        loweredName.includes('.markdown') ||
        noteHasDummyPathBlock(state.note);

      return [
        {
          key: '1',
          label: 'Async file refresh',
          detail: 'Detached CARTO_REFRESH for this file',
          disabled: false,
          onSelect: () => dispatchF12RefreshAction(state, true),
        },
        {
          key: '2',
          label: 'Bulk visible beacon/tag apply',
          detail: 'Apply current visible Workflowy metadata in one batch',
          disabled: !F12_BULK_VISIBLE_APPLY_ENABLED,
          onSelect: () => dispatchF12BulkApplyAction(state),
        },
        {
          key: '3',
          label: 'Generate Markdown roundtrip file',
          detail: isMarkdownFile
            ? 'Overwrites local file with Markdown roundtrip of this subtree'
            : 'Markdown file nodes only',
          disabled: !isMarkdownFile,
          onSelect: () => {
            ws.send(JSON.stringify({ action: 'generate_markdown_file', node_id: state.uuid }));
            showTransientHoverText(state.projectEl, 'Generating Markdown roundtrip...', 4000);
          },
        },
      ];
    }

    if (state.targetType === 'materialize') {
      return buildMaterializeOption(state);
    }

    if (state.targetType === 'node') {
      const baseNodeActions = [
        {
          key: '1',
          label: 'Fast node beacon update',
          detail: 'Sync per-node update + visual file refresh',
          disabled: false,
          onSelect: () => dispatchF12RefreshAction(state, false),
        },
        {
          key: '2',
          label: 'Async containing-file refresh',
          detail: 'Detached CARTO_REFRESH after node update',
          disabled: false,
          onSelect: () => dispatchF12RefreshAction(state, true),
        },
        {
          key: '3',
          label: 'Bulk visible beacon/tag apply (containing file)',
          detail: 'Run F12+2 against enclosing FILE without needing to scroll back to it',
          disabled: !F12_BULK_VISIBLE_APPLY_ENABLED,
          onSelect: () => dispatchF12BulkApplyForContainingFile(state),
        },
      ];
      // F12+4 ALSO on already-mapped Markdown heading leaves (Dan, 2026).
      // A node classified as 'node' because its note carries an MD_PATH:
      // (i.e. it was already written back into its primary Markdown file)
      // should STILL be explode-able via F12+4 when it is a CHILDLESS
      // Markdown heading with a non-empty note -- exactly the md-in-md
      // "explode this heading's note into a subtree" workflow. We keep the
      // three normal node actions above (lots of leaf nodes need them) and
      // APPEND the materialize option as key '4'. Gating: childless +
      // has-note + Markdown-heading (noteLooksLikeMarkdownAstNode). A
      // Markdown-heading node lives inside a Markdown file by definition, so
      // this naturally restricts the option to the md-in-md (is_temporary)
      // regime, which then routes through the Save/Delete sub-popup just like
      // a raw 'materialize' node. The SERVER already strips the leading
      // MD_PATH:/BEACON metadata block before writing the temp .md
      // (_strip_leading_cartographer_metadata_block) and rebuilds correct
      // metadata on the next F12+3, so this is safe before/after mapping.
      const hasNote = !!(state.note && state.note.trim());
      const childless = !nodeHasAnyChildren(state.projectEl);
      const isMdHeadingNode =
        (typeof noteLooksLikeMarkdownAstNode === 'function')
        && noteLooksLikeMarkdownAstNode(state.note);
      if (hasNote && childless && isMdHeadingNode) {
        baseNodeActions.push(...buildMaterializeOption(state));
      }
      return baseNodeActions;
    }

    // Build the F12+4 and F12+5 materialize/explode option objects.
    // Shared by BOTH the synthetic 'materialize' target (raw, not-yet-mapped
    // childless note node) AND the 'node' target append-path (an already-
    // mapped childless Markdown heading leaf). Returns an ARRAY of option
    // objects (key '4' for persistent materialize, key '5' for discard).
    // Declared as a nested function so it hoists above its call sites within
    // getF12ActionOptions.
    function buildMaterializeOption(state) {
      // F12+4: turn this childless node's NOTE (a raw Markdown blob) into a
      // NEW on-disk Markdown FILE node, then auto-run F12+1 to map it. The
      // default folder (used only when no ancestor Root:/folder exists) comes
      // from the user-configurable extension setting.
      const defaultFolder =
        (extensionSettings && typeof extensionSettings.default_markdown_folder === 'string')
          ? extensionSettings.default_markdown_folder
          : '';
      // MARKDOWN-INSIDE-MARKDOWN detection (client-side mirror of the server's
      // resolve_new_markdown_dir_from_ancestors is_temporary branch). When the
      // nearest enclosing FILE ancestor is itself a mapped Markdown file, F12+4
      // does NOT create a persistent .md here; it writes a THROWAWAY .md to the
      // default folder purely to SPLIT this node's note into a Workflowy
      // subtree (then deletes the temp file and clears the note). The wording
      // must reflect that 'explode in place' meaning rather than 'create a
      // file'. We reuse findEnclosingFileFromNode (the same DOM ancestor walk
      // used elsewhere) and check whether that enclosing file is Markdown.
      const enclosingMarkdownExplode = (() => {
        try {
          const fileState = findEnclosingFileFromNode(state);
          if (!fileState || fileState.targetType !== 'file') return false;
          const { firstHeader } = getCartographerHeaderInfo(fileState.note);
          const loweredHeader = String(firstHeader || '').toLowerCase();
          const loweredName = String(fileState.name || '').toLowerCase();
          return (
            loweredHeader.endsWith('.md') ||
            loweredHeader.endsWith('.markdown') ||
            loweredName.includes('.md') ||
            loweredName.includes('.markdown')
          );
        } catch (e) {
          return false;
        }
      })();
      const materializeLabel = enclosingMarkdownExplode
        ? 'Explode note into this Markdown file'
        : 'Materialize note → Markdown file';
      const materializeDetail = enclosingMarkdownExplode
        ? 'Split this note into a subtree inside the enclosing Markdown file (choose keep / delete next)'
        : 'Write this note to a new .md (ancestor folder, else default), then F12+1';
      const materializeHoverText = enclosingMarkdownExplode
        ? 'Exploding note into Markdown document…'
        : 'Materializing note → Markdown file…';
      // Stash the regime onto state so the popup TITLE (built by the caller,
      // showF12ActionPopup) can phrase itself consistently with these options.
      state.isMarkdownExplode = enclosingMarkdownExplode;

      // Shared sender: emit the materialize_markdown_file frame.
      // Accepts an options object: { keepGenerated?, discardGenerated? }.
      // - keepGenerated: honored by the server ONLY in the md-in-md
      //   (is_temporary) regime; harmless/ignored otherwise.
      // - discardGenerated: tells the server to delete the generated .md
      //   after reconcile and NOT set a Path: header. In md-in-md it
      //   collapses onto keepGenerated=false.
      const sendMaterialize = ({ keepGenerated = false, discardGenerated = false } = {}) => {
        // Gather the LIVE ancestor chain (id + note) straight from the DOM
        // and send it in the payload. The server resolves FILEBASE: and the
        // target directory (ancestor Root:/Path:) from THIS live data rather
        // than the /nodes-export cache — critical because F12+4 skips the
        // (rate-limited) pre-flight cache refresh, so the cache may not yet
        // contain the user's just-typed FILEBASE: or folder notes. Workflowy
        // always keeps a hovered node's ANCESTOR chain rendered in the DOM
        // regardless of scroll (the same guarantee findEnclosingFileFromNode
        // relies on), so this chain is reliable. Order: leaf-first
        // (self excluded), i.e. nearest ancestor first.
        const ancestors = [];
        let cur = state.projectEl.parentElement
          && state.projectEl.parentElement.closest('div[projectid]');
        while (cur) {
          const aid = cur.getAttribute('projectid');
          if (aid) {
            ancestors.push({ id: aid, note: extractNodeNote(cur) || '' });
          }
          cur = cur.parentElement && cur.parentElement.closest('div[projectid]');
        }
        const frame = {
          action: 'materialize_markdown_file',
          node_id: state.uuid,
          node_name: state.name,
          node_note: state.note,
          default_markdown_folder: defaultFolder,
          ancestors: ancestors,
        };
        if (keepGenerated) frame.keep_generated_file = true;
        if (discardGenerated) frame.discard_generated_file = true;
        ws.send(JSON.stringify(frame));
        showTransientHoverText(state.projectEl, materializeHoverText, 8000);
      };
      // Expose for the second-stage Save/Delete popup (md-in-md case).
      state.sendMaterialize = sendMaterialize;

      const options = [
        {
          key: '4',
          label: materializeLabel,
          detail: materializeDetail,
          disabled: false,
          onSelect: () => {
            if (enclosingMarkdownExplode) {
              // Markdown-inside-markdown: open the SECOND-STAGE Save/Delete
              // sub-popup rather than sending immediately, so the user must
              // consciously choose whether the generated subset .md is kept
              // permanently or treated as a throwaway split-vehicle.
              showF12MaterializeSavePopup(state);
            } else {
              // Standalone node → ordinary persistent new-file materialize.
              sendMaterialize({ keepGenerated: false });
            }
          },
        },
      ];

      // F12+5: same node eligibility as F12+4 (childless, non-empty Markdown
      // note), but uses a throwaway .md — the file is deleted after successful
      // reconcile and the node gets NO Path: header. In the md-in-md regime it
      // is a one-key shortcut equivalent to the existing Delete path (the server
      // collapses discard_generated_file onto keep_generated_file=False).
      options.push({
        key: '5',
        label: 'Explode note → subtree (no backing file)',
        detail: 'Split via temp .md, delete file after reconcile — subtree stays, no file remains',
        disabled: false,
        onSelect: () => sendMaterialize({ discardGenerated: true }),
      });

      return options;
    }

    return [];
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.executeF12PopupAction-b3zu,
  //   role=function executeF12PopupAction(selectionKey),
  //   slice_labels=f12-popup,
  //   kind=ast,
  // ]
  async function executeF12PopupAction(selectionKey) {
    if (!f12PopupState || !Array.isArray(f12PopupState.actions)) {
      return false;
    }

    const action = f12PopupState.actions.find((opt) => opt.key === selectionKey);
    if (!action) {
      return false;
    }

    const state = f12PopupState;

    // U5 two-click confirm step (spec [ap:HFYAG2] §6 — inside the popup, not
    // a new modal system): the fail-closed override row carries confirmFirst.
    // The FIRST selection only arms the row in place — relabeled, popup stays
    // open, nothing is sent over the socket. Only a second deliberate
    // selection of the SAME row dispatches. ESC, choosing any other row, or
    // reopening the popup discards the armed state (action objects are
    // rebuilt fresh on every popup open, so the override is never sticky and
    // never the default).
    if (action.confirmFirst && !action._confirmArmed) {
      action._confirmArmed = true;
      if (action.confirmLabel) action.label = action.confirmLabel;
      if (action.confirmDetail) action.detail = action.confirmDetail;
      if (typeof state.rerender === 'function') {
        try {
          state.rerender();
        } catch (e) {
          // Keep the popup as-is on a re-render error; the row is armed
          // regardless, so a second click still dispatches.
        }
      }
      return true;
    }

    hideF12ActionPopup();

    if (action.disabled) {
      showTransientHoverText(state.projectEl, `${action.label} — coming soon.`, 4000);
      return true;
    }

    // Cold-SW race: the popup itself is client-side, but the chosen action
    // sends a frame over the socket (the dispatch* helpers fail-fast if it
    // isn't OPEN). If the MV3 service worker was evicted during a long modal
    // read, wake/reconnect it first and only error if that truly fails —
    // rather than letting the action silently no-op.
    const ready = await ensureSocketReady(5000);
    if (!ready) {
      showTransientHoverText(state.projectEl,
        'GLIMPSE server unavailable (reconnecting failed — try again).', 6000);
      return false;
    }

    try {
      action.onSelect();
    } catch (err) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F12 popup action failed:`, err);
      const msg = err && err.message ? err.message : String(err);
      showTransientHoverText(state.projectEl, `F12 action failed: ${msg}`, 6000);
    }
    return true;
  }

  // F12+4 eligibility helper: does this node have ANY children (visible OR
  // hidden/collapsed)? Mirrors the canonical hidden-children detection in
  // extractChildren(): a node has children iff it has a visible rendered child
  // row, OR it is collapsed, OR it shows an expand toggle. F12+4 (materialize
  // note -> .md) requires a CHILDLESS node so the auto-F12+1 reconcile is a
  // pure create. The server re-checks this authoritatively against the cache.
  // @beacon[
  //   id=glimpse-path@showF12ActionPopup,
  //   role=function nodeHasAnyChildren(projectEl),
  //   slice_labels=nexus-path-resolution-logic,carto-rev-markdown-materialize,f12-popup,
  //   kind=ast,
  //   comment=Top-level F12 popup entrypoint that classifies the current node using Path:/Root: semantics before presenting actions | F12+4 eligibility check: does a Workflowy node have ANY children (visible OR hidden/collapsed)? Mirrors the canonical hidden-children detection in extractChildren() (visible child row, OR .collapsed class, OR an expand-toggle icon). F12+4 (materialize note -> .md) requires a CHILDLESS node so the auto-F12+1 reconcile is a pure create; the server re-checks authoritatively against the cache as belt-and-suspenders.,
  // ]
  function nodeHasAnyChildren(projectEl) {
    if (!projectEl) return false;
    const childrenContainer = projectEl.querySelector(':scope > .children');
    const visibleChildCount = childrenContainer
      ? childrenContainer.querySelectorAll(':scope > div[projectid]').length
      : 0;
    if (visibleChildCount > 0) return true;
    if (projectEl.classList.contains('collapsed')) return true;
    const expandButton = projectEl.querySelector('a[data-handbook="expand.toggle"] svg');
    if (expandButton !== null) return true;
    return false;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.showF12ActionPopup-eiu6,
  //   role=function showF12ActionPopup(projectEl),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Opens the Ctrl+F12 menu with the per-class numbered actions and the two-press force row last; the async bulk F12+3/F12+4 verdicts may extend only this exact, still-open main menu (never a sub-menu or a newer menu on the same node).,
  // ]
  function showF12ActionPopup(projectEl) {
    const uuid = projectEl && projectEl.getAttribute('projectid');
    if (!projectEl || !uuid) return false;

    const name = extractNodeName(projectEl) || '';
    const note = extractNodeNote(projectEl) || '';
    let targetType = classifyF12Target(name, note);

    // F12+4 child-visibility snapshot (DOM-only; the server can't know it).
    const childVis = nodeChildVisibility(projectEl);

    // F12+4 BULK eligibility: kick off the server verdict NOW (parallel with
    // the synchronous render below). This is the FIRST server-queried F12
    // menu-visibility check; we must ask the server because, when the user is
    // ZOOMED IN, the DOM lacks the ancestors needed to tell whether this node
    // lives inside a mapped non-Markdown (e.g. .py) file. The verdict resolves
    // asynchronously and (when bulk-eligible) appends/opens the '4' entry.
    const bulkVerdictPromise = requestBulkMaterializeVerdict(
      uuid, childVis.hasVisible, childVis.hasHidden,
    );

    // BULK F12+3 eligibility: fire the parallel verdict for the Markdown
    // REGENERATE bulk action. Twin of the F12+4 bulk verdict above, but it
    // needs no child-visibility input (F12+3 bulk has no availability
    // submenu). When the verdict says mode==='bulk' we append a "Bulk
    // regenerate Markdown files" entry (next free numeric key). The server
    // walks the cache ancestor chain (zoom-proof) to classify the node:
    // folder/Root: node or a plain unmapped node NOT inside any file -> bulk.
    const bulkF12p3VerdictPromise = requestBulkF12p3Verdict(uuid);

    // F12+4 special case: a node that is NOT yet a Cartographer FILE/FOLDER/AST
    // node (classify == 'unsupported') but carries a non-empty NOTE and has NO
    // children is a candidate to be MATERIALIZED into a new Markdown file. We
    // route it to a synthetic 'materialize' target type so the popup offers
    // exactly that one action. (If it has children, materialize is unsafe; if
    // the note is empty, there's nothing to write -> fall through to the
    // normal 'no actions' message.)
    //
    // BULK F12+4 (Dan, 2026): a node WITH children is no longer a dead end. It
    // may be bulk-eligible (explode all qualifying childless Markdown-content
    // descendants). We no longer hard-reject 'unsupported + hasChildren' here;
    // instead we render a minimal placeholder popup and let the async bulk
    // verdict populate the '4' entry. The single-leaf 'materialize' synthetic
    // type is preserved unchanged for the childless+note case.
    let bulkPlaceholder = false;
    if (targetType === 'unsupported') {
      const hasNote = !!(note && note.trim());
      const hasChildren = nodeHasAnyChildren(projectEl);
      if (hasNote && !hasChildren) {
        targetType = 'materialize';
      } else if (hasChildren) {
        // Could be bulk-eligible (the verdict decides). Render a placeholder
        // that the async verdict will fill in; if the verdict says not
        // eligible, the placeholder is dismissed with an info message.
        bulkPlaceholder = true;
      } else {
        // Childless AND no note: nothing to do.
        showTransientHoverText(projectEl, 'No F12 actions available for this node.', 5000);
        return false;
      }
    }

    hideUuidTooltip();

    const popup = ensureF12ActionPopup();
    popup.innerHTML = '';

    const state = {
      projectEl,
      uuid,
      name,
      note,
      targetType,
      actions: [],
    };
    state.actions = getF12ActionOptions(state);

    // U5 fail-closed override row (spec [ap:HFYAG2] §6): ALWAYS present on
    // refresh popups (folder/file/node targets), placed LAST, never the
    // default or preselected row. Dispatches the ordinary F12+1 async
    // refresh with force:true ONLY after the second confirming click (the
    // confirmFirst step in executeF12PopupAction). '0' is its dedicated key:
    // static rows use 1-5 and the async bulk verdicts use fixed '3'/'4', so
    // '0' can never collide. Materialize-only popups get no override row —
    // they dispatch no refresh action.
    if (targetType === 'folder' || targetType === 'file' || targetType === 'node') {
      state.actions.push({
        key: '0',
        label: '⚠ Refresh allowing mass deletion (override fail-closed guards)',
        detail: 'Two-step confirm · only for a deliberately moved/emptied root',
        disabled: false,
        alwaysLast: true,
        confirmFirst: true,
        confirmLabel: '⚠ Press 0 AGAIN to confirm the forced refresh',
        confirmDetail: 'Deletions beyond the configured thresholds will be allowed for THIS run only',
        onSelect: () => dispatchF12RefreshAction(state, true, true),
      });
    }
    f12PopupState = state;
    // A sub-menu reuses this same state and replaces state.actions, so a late
    // verdict checks the action array identity as well as the state object.
    const mainActions = state.actions;

    // Full popup (re)render. Factored into a closure so the async bulk-F12+4
    // verdict can append a '4' row and re-render in place without rebuilding
    // the whole show path. Rebuilds title + subtitle + rows + footer from the
    // current state.actions + bulkPlaceholder flag.
    const renderPopup = () => {
      // "The Rail": the menu is painted by GlimpseUI.renderMenu (keycaps, title,
      // subtitle, rows, footer); the state machine above is unchanged.
      const kind = bulkPlaceholder ? 'Bulk Markdown explode'
        : targetType === 'folder' ? 'Folder actions'
          : targetType === 'file' ? 'File actions'
            : targetType === 'materialize' ? (state.isMarkdownExplode ? 'Explode Markdown note' : 'Materialize Markdown')
              : 'Node actions';
      const rows = (state.actions || []).map((action) => ({
        key: action.key,
        label: action.label,
        detail: action.detail,
        disabled: !!action.disabled,
        armed: !!(action.confirmFirst && action._confirmArmed),
        onClick: () => executeF12PopupAction(action.key),
      }));
      const actionKeyHint = (Array.isArray(state.actions) && state.actions.length)
        ? state.actions.map((a) => a.key).join(' / ')
        : '1 / 2 / 3';
      GlimpseUI.renderMenu(popup, {
        title: 'Ctrl+F12 · ' + kind,
        subtitle: name || 'Untitled',
        pending: (bulkPlaceholder && (!state.actions || !state.actions.length)) ? 'Checking F12+4 eligibility…' : '',
        rows,
        footer: 'Press ' + actionKeyHint + ' or click · Esc cancels',
      });
    };

    // U5: expose the in-popup re-render so executeF12PopupAction's two-step
    // confirm can relabel the armed override row without leaving the popup.
    state.rerender = renderPopup;

    renderPopup();

    // Resolve the async bulk-F12+4 verdict and, when bulk-eligible, append a
    // '4' entry that opens the bulk sub-popup. Guard against the popup having
    // been dismissed or re-targeted to another node in the meantime.
    // Track which async bulk verdicts have appended an entry, so the
    // placeholder-dismissal logic only fires once BOTH verdicts have come back
    // empty (a placeholder node could be eligible for bulk F12+4 OR bulk
    // F12+3, or neither). nextFreeKey() picks the lowest unused 1-9 digit so a
    // dynamically-appended bulk entry never collides with the static rows.
    const verdictState = { f12p4: 'pending', f12p3: 'pending' };
    // Bulk entries use FIXED, intuition-matching keys: bulk F12+3 -> '3'
    // (alongside the normal F12+3 mental model) and bulk F12+4 -> '4'. The two
    // verdicts resolve asynchronously in either order, so after appending we
    // sort state.actions by key to guarantee the rows render 3-before-4
    // regardless of which verdict landed first. hasKey() guards against a
    // collision with any static row already using that key (shouldn't happen
    // for bulk-eligible targets, but cheap insurance).
    const hasKey = (k) => Array.isArray(state.actions) && state.actions.some((a) => a.key === k);
    const sortActionsByKey = () => {
      if (Array.isArray(state.actions)) {
        // U5: the override row (alwaysLast) stays LAST regardless of its '0'
        // key; every other row sorts by key as before.
        state.actions.sort((a, b) => {
          if (a.alwaysLast && !b.alwaysLast) return 1;
          if (!a.alwaysLast && b.alwaysLast) return -1;
          return String(a.key).localeCompare(String(b.key));
        });
      }
    };
    const maybeDismissPlaceholder = () => {
      if (!bulkPlaceholder) return;
      if (verdictState.f12p4 === 'pending' || verdictState.f12p3 === 'pending') return;
      // Both verdicts resolved; if neither appended an action, dismiss.
      if (Array.isArray(state.actions) && state.actions.length) return;
      hideF12ActionPopup();
      showTransientHoverText(
        projectEl,
        'No F12+3 / F12+4 bulk action available for this node.',
        5000,
      );
    };

    if (bulkVerdictPromise && typeof bulkVerdictPromise.then === 'function') {
      bulkVerdictPromise.then((verdict) => {
        // Stale-guard: only act if THIS popup's main menu is still the live
        // one (not a sub-menu, not a newer popup opened on the same node).
        if (!f12PopupState || f12PopupState.uuid !== uuid
          || f12PopupState !== state || state.actions !== mainActions) return;
        verdictState.f12p4 = 'done';
        const showBulk = !!(verdict && verdict.success && verdict.show && verdict.mode === 'bulk');
        if (showBulk) {
          // Bulk F12+4 -> fixed key '4' (unless an existing '4' is present,
          // e.g. the single-leaf materialize path already added one).
          if (!hasKey('4')) {
            state.actions.push({
              key: '4',
              label: 'Bulk explode Markdown leaves',
              detail: 'Run F12+4 on every childless Markdown-content descendant',
              disabled: false,
              onSelect: () => showF12BulkMaterializePopup(state, verdict),
            });
            sortActionsByKey();
          }
          bulkPlaceholder = false;
          renderPopup();
        }
        maybeDismissPlaceholder();
      }).catch(() => { verdictState.f12p4 = 'done'; maybeDismissPlaceholder(); });
    } else {
      verdictState.f12p4 = 'done';
    }

    // Resolve the BULK F12+3 verdict and, when bulk-eligible, append a
    // "Bulk regenerate Markdown files" entry opening the F12+3 bulk sub-popup.
    if (bulkF12p3VerdictPromise && typeof bulkF12p3VerdictPromise.then === 'function') {
      bulkF12p3VerdictPromise.then((verdict) => {
        if (!f12PopupState || f12PopupState.uuid !== uuid
          || f12PopupState !== state || state.actions !== mainActions) return;
        verdictState.f12p3 = 'done';
        const showBulk = !!(verdict && verdict.success && verdict.show && verdict.mode === 'bulk');
        if (showBulk) {
          // Bulk F12+3 -> fixed key '3' (unless an existing '3' is present).
          if (!hasKey('3')) {
            state.actions.push({
              key: '3',
              label: 'Bulk regenerate Markdown files',
              detail: 'Run F12+3 on every Markdown FILE node in this subtree',
              disabled: false,
              onSelect: () => showF12BulkGeneratePopup(state, verdict),
            });
            sortActionsByKey();
            bulkPlaceholder = false;
            renderPopup();
          }
        }
        maybeDismissPlaceholder();
      }).catch(() => { verdictState.f12p3 = 'done'; maybeDismissPlaceholder(); });
    } else {
      verdictState.f12p3 = 'done';
    }

    const rect = projectEl.getBoundingClientRect();
    const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 18;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 12;
    popup.style.top = `${top}px`;
    popup.style.left = `${left}px`;
    popup.style.display = 'block';
    return true;
  }

  // @beacon[
  //   id=glimpse-path@__bulkMatVerdicts,
  //   role=const pendingBulkMaterializeVerdicts,
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Correlation map for the F12+4 bulk eligibility round-trip. Keyed by node_id -> {resolve, timer}. requestBulkMaterializeVerdict registers an entry and sends classify_bulk_materialize; handleClassifyBulkMaterializeResult resolves it. This is the FIRST server-queried F12 menu-visibility check; all other menu items remain client-side.,
  // ]
  const pendingBulkMaterializeVerdicts = new Map();

  // @beacon[
  //   id=glimpse-path@handleClassifyBulkMaterializeResult,
  //   role=function handleClassifyBulkMaterializeResult(message),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Resolve the pending F12+4 bulk eligibility promise for message.node_id with the server verdict {show,mode,visible_option_enabled,all_option_enabled,...}.,
  // ]
  function handleClassifyBulkMaterializeResult(message) {
    const nid = message && message.node_id;
    if (!nid) return;
    const pending = pendingBulkMaterializeVerdicts.get(nid);
    if (!pending) return;
    pendingBulkMaterializeVerdicts.delete(nid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=glimpse-path@__bulkF12p3Verdicts,
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=span,
  //   show_span=false,
  //   comment=Correlation map for the BULK F12+3 eligibility round-trip. Keyed by node_id -> {resolve, timer}. requestBulkF12p3Verdict registers an entry and sends classify_bulk_f12p3; handleClassifyBulkF12p3Result resolves it. Twin of the F12+4 pendingBulkMaterializeVerdicts map.,
  // ]
  const pendingBulkF12p3Verdicts = new Map();

  // @beacon[
  //   id=glimpse-path@handleClassifyBulkF12p3Result,
  //   role=function handleClassifyBulkF12p3Result(message),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Resolve the pending BULK F12+3 eligibility promise for message.node_id with the server verdict {show,mode,reason,classification}. Twin of handleClassifyBulkMaterializeResult.,
  // ]
  function handleClassifyBulkF12p3Result(message) {
    const nid = message && message.node_id;
    if (!nid) return;
    const pending = pendingBulkF12p3Verdicts.get(nid);
    if (!pending) return;
    pendingBulkF12p3Verdicts.delete(nid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=glimpse-path@requestBulkF12p3Verdict,
  //   role=function requestBulkF12p3Verdict(uuid),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Fire the BULK F12+3 eligibility query (classify_bulk_f12p3) and return a Promise that resolves with the server verdict (or null on timeout). Unlike the F12+4 twin it needs NO child-visibility booleans (F12+3 bulk has no availability submenu). The server walks the cache ancestor chain (zoom-proof). Used on F12-popup open.,
  // ]
  function requestBulkF12p3Verdict(uuid) {
    return new Promise((resolve) => {
      if (!uuid || !ws || ws.readyState !== WebSocket.OPEN) {
        resolve(null);
        return;
      }
      const existing = pendingBulkF12p3Verdicts.get(uuid);
      if (existing) {
        try { if (existing.timer) clearTimeout(existing.timer); } catch (e) { /* ignore */ }
        try { existing.resolve(null); } catch (e) { /* ignore */ }
      }
      const timer = setTimeout(() => {
        pendingBulkF12p3Verdicts.delete(uuid);
        resolve(null);
      }, 6000);
      pendingBulkF12p3Verdicts.set(uuid, { resolve, timer });
      try {
        ws.send(JSON.stringify({
          action: 'classify_bulk_f12p3',
          node_id: uuid,
        }));
      } catch (e) {
        pendingBulkF12p3Verdicts.delete(uuid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // @beacon[
  //   id=glimpse-path@requestBulkMaterializeVerdict,
  //   role=function requestBulkMaterializeVerdict(uuid, hasVisibleChildren, hasHiddenChildren),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Fire the F12+4 bulk eligibility query (classify_bulk_materialize) and return a Promise that resolves with the server verdict (or null on timeout). The server walks the cache ancestor chain (zoom-proof) using the client-reported visible/hidden child booleans. Used on F12-popup open.,
  // ]
  function requestBulkMaterializeVerdict(uuid, hasVisibleChildren, hasHiddenChildren) {
    return new Promise((resolve) => {
      if (!uuid || !ws || ws.readyState !== WebSocket.OPEN) {
        resolve(null);
        return;
      }
      // Replace any stale pending entry for this uuid.
      const existing = pendingBulkMaterializeVerdicts.get(uuid);
      if (existing) {
        try { if (existing.timer) clearTimeout(existing.timer); } catch (e) { /* ignore */ }
        try { existing.resolve(null); } catch (e) { /* ignore */ }
      }
      const timer = setTimeout(() => {
        pendingBulkMaterializeVerdicts.delete(uuid);
        resolve(null);
      }, 6000);
      pendingBulkMaterializeVerdicts.set(uuid, { resolve, timer });
      try {
        ws.send(JSON.stringify({
          action: 'classify_bulk_materialize',
          node_id: uuid,
          has_visible_children: !!hasVisibleChildren,
          has_hidden_children: !!hasHiddenChildren,
        }));
      } catch (e) {
        pendingBulkMaterializeVerdicts.delete(uuid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // @beacon[
  //   id=glimpse-path@nodeChildVisibility,
  //   role=function nodeChildVisibility(projectEl),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Return {hasVisible, hasHidden} for a node's children from the DOM. hasVisible = >=1 rendered child row. hasHidden = node is collapsed OR shows an expand toggle (children exist but are not rendered). The server cannot know visible-vs-hidden (it's pure DOM/expansion state), so the client must report it for the F12+4 bulk sub-option enable/disable decision.,
  // ]
  function nodeChildVisibility(projectEl) {
    if (!projectEl) return { hasVisible: false, hasHidden: false };
    const childrenContainer = projectEl.querySelector(':scope > .children');
    const visibleChildCount = childrenContainer
      ? childrenContainer.querySelectorAll(':scope > div[projectid]').length
      : 0;
    const hasVisible = visibleChildCount > 0;
    const collapsed = projectEl.classList.contains('collapsed');
    const expandButton = projectEl.querySelector('a[data-handbook="expand.toggle"] svg');
    // Hidden children exist when the node is collapsed or shows an expand
    // toggle while NOT rendering visible child rows.
    const hasHidden = (collapsed || expandButton !== null) && !hasVisible;
    return { hasVisible, hasHidden };
  }

  // @beacon[
  //   id=glimpse-path@dispatchF12BulkMaterialize,
  //   role=function dispatchF12BulkMaterialize(state, walkMode, persistFiles),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Send the F12+4 bulk execution frame (bulk_materialize_markdown). walkMode 'visible' attaches the client visible-DOM subtree payload (extractVisibleActionTree); 'all' sends only the root UUID so the server walks the cache (incl. hidden). Carries persist_files + the live DOM ancestor chain + default_markdown_folder, mirroring the single-node F12+4 payload.,
  // ]
  function dispatchF12BulkMaterialize(state, walkMode, persistFiles) {
    if (!state || !state.uuid || !ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    const defaultFolder =
      (extensionSettings && typeof extensionSettings.default_markdown_folder === 'string')
        ? extensionSettings.default_markdown_folder
        : '';
    // Live DOM ancestor chain (leaf-first, self excluded) so the server can
    // resolve FILEBASE:/target dir from fresh data even though F12+4 skips the
    // pre-flight cache refresh. Same gathering as the single-node path.
    const ancestors = [];
    let cur = state.projectEl.parentElement
      && state.projectEl.parentElement.closest('div[projectid]');
    while (cur) {
      const aid = cur.getAttribute('projectid');
      if (aid) ancestors.push({ id: aid, note: extractNodeNote(cur) || '' });
      cur = cur.parentElement && cur.parentElement.closest('div[projectid]');
    }
    const frame = {
      action: 'bulk_materialize_markdown',
      node_id: state.uuid,
      walk_mode: walkMode,
      persist_files: !!persistFiles,
      default_markdown_folder: defaultFolder,
      ancestors: ancestors,
    };
    if (walkMode === 'visible') {
      const visibleTree = extractVisibleActionTree(state.uuid);
      if (!visibleTree || !visibleTree.success) {
        showTransientHoverText(
          state.projectEl,
          (visibleTree && visibleTree.error) || 'Failed to extract visible subtree.',
          6000,
        );
        return false;
      }
      frame.visible_tree = visibleTree;
    }
    ws.send(JSON.stringify(frame));
    const modeWord = walkMode === 'visible' ? 'visible' : 'all (incl. hidden)';
    showTransientHoverText(
      state.projectEl,
      `Bulk F12+4: exploding ${modeWord} Markdown leaves${persistFiles ? ' (persisting files)' : ''}…`,
      9000,
    );
    return true;
  }

  // @beacon[
  //   id=glimpse-path@showF12BulkGeneratePopup,
  //   role=function showF12BulkGeneratePopup(state, verdict),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Second-stage BULK F12+3 sub-popup. Two choices: (1) recurse VISIBLE only and (2) recurse ALL incl. hidden. SIMPLER than the F12+4 bulk sub-popup -- NO persist checkbox (F12+3 just regenerates existing on-disk Markdown files in place; there is no temp/persist regime). Reuses f12PopupState.actions + executeF12PopupAction so the existing 1/2/ESC keydown handler drives it.,
  // ]
  function showF12BulkGeneratePopup(state, verdict) {
    if (!state) return false;
    const popup = ensureF12ActionPopup();
    popup.innerHTML = '';

    state.actions = [
      {
        key: '1',
        label: 'Recurse VISIBLE nodes only',
        detail: 'Walk only what is currently expanded/visible in Workflowy.',
        disabled: false,
        onSelect: () => dispatchF12BulkGenerate(state, 'visible'),
      },
      {
        key: '2',
        label: 'Recurse ALL nodes (incl. hidden)',
        detail: 'Server walks the full subtree from the cache, ignoring expansion state.',
        disabled: false,
        onSelect: () => dispatchF12BulkGenerate(state, 'all'),
      },
    ];
    f12PopupState = state;

    const title = document.createElement('div');
    title.textContent = 'F12 · Bulk regenerate Markdown files';
    title.style.fontWeight = '600';
    title.style.marginBottom = '6px';
    popup.appendChild(title);

    const explain = document.createElement('div');
    explain.style.fontSize = '10px';
    explain.style.color = '#bbb';
    explain.style.lineHeight = '1.5';
    explain.style.marginBottom = '8px';
    explain.style.maxWidth = '420px';
    explain.innerHTML =
      'Walk this node\'s descendants and run F12+3 (Markdown roundtrip write-back) '
      + 'on every MARKDOWN FILE node found. Folder/path nodes are traversed; '
      + 'non-Markdown files are skipped; the walk does NOT descend INTO a file '
      + '(each file is regenerated whole from its own Workflowy subtree). Each '
      + 'file gets its own detached job + status line.';
    popup.appendChild(explain);

    state.actions.forEach((action) => {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'flex-start';
      row.style.gap = '8px';
      row.style.padding = '6px 4px';
      row.style.borderRadius = '6px';
      row.style.marginBottom = '4px';
      row.style.cursor = action.disabled ? 'default' : 'pointer';
      row.style.opacity = action.disabled ? '0.55' : '1';
      row.style.background = action.disabled ? 'transparent' : 'rgba(255, 255, 255, 0.03)';
      if (!action.disabled) {
        row.addEventListener('mouseenter', () => {
          row.style.background = 'rgba(102, 179, 255, 0.12)';
        });
        row.addEventListener('mouseleave', () => {
          row.style.background = 'rgba(255, 255, 255, 0.03)';
        });
      }
      row.addEventListener('click', (evt) => {
        evt.stopPropagation();
        executeF12PopupAction(action.key);
      });
      const key = document.createElement('div');
      key.textContent = action.key;
      key.style.minWidth = '16px';
      key.style.fontWeight = '700';
      key.style.color = action.disabled ? '#888' : '#66b3ff';
      const body = document.createElement('div');
      body.style.display = 'flex';
      body.style.flexDirection = 'column';
      const label = document.createElement('div');
      label.textContent = action.label;
      label.style.fontSize = '12px';
      const detail = document.createElement('div');
      detail.textContent = action.detail;
      detail.style.fontSize = '10px';
      detail.style.color = '#aaa';
      body.appendChild(label);
      body.appendChild(detail);
      row.appendChild(key);
      row.appendChild(body);
      popup.appendChild(row);
    });

    const footer = document.createElement('div');
    footer.textContent = 'Press 1 / 2 or click · ESC cancels';
    footer.style.marginTop = '6px';
    footer.style.fontSize = '10px';
    footer.style.color = '#999';
    popup.appendChild(footer);

    popup.style.display = 'block';
    return true;
  }

  // @beacon[
  //   id=glimpse-path@dispatchF12BulkGenerate,
  //   role=function dispatchF12BulkGenerate(state, walkMode),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Send the BULK F12+3 execution frame (bulk_generate_markdown). walkMode 'visible' attaches the client visible-DOM subtree payload (extractVisibleActionTree); 'all' sends only the root UUID so the server walks the cache (incl. hidden). No persist/ancestor/default-folder fields needed -- F12+3 regenerates files already mapped on disk. Twin shape of dispatchF12BulkMaterialize minus the F12+4-only fields.,
  // ]
  function dispatchF12BulkGenerate(state, walkMode) {
    if (!state || !state.uuid || !ws || ws.readyState !== WebSocket.OPEN) {
      return false;
    }
    const frame = {
      action: 'bulk_generate_markdown',
      node_id: state.uuid,
      walk_mode: walkMode,
    };
    if (walkMode === 'visible') {
      const visibleTree = extractVisibleActionTree(state.uuid);
      if (!visibleTree || !visibleTree.success) {
        showTransientHoverText(
          state.projectEl,
          (visibleTree && visibleTree.error) || 'Failed to extract visible subtree.',
          6000,
        );
        return false;
      }
      frame.visible_tree = visibleTree;
    }
    ws.send(JSON.stringify(frame));
    const modeWord = walkMode === 'visible' ? 'visible' : 'all (incl. hidden)';
    showTransientHoverText(
      state.projectEl,
      `Bulk F12+3: regenerating ${modeWord} Markdown files…`,
      9000,
    );
    return true;
  }

  // Re-insert the transient launch-feedback line as the first child of
  // cartoJobsEl. The poll clears the container via textContent (which DESTROYS
  // child elements), so after a repaint we must re-create the div if it was
  // torn down; the handler holds the pending text in closure state so the
  // message survives the ~1Hz repaint cycle.
  function _ensureCartoLaunchFeedbackLine() {
    if (!cartoJobsEl) return;
    if (cartoLaunchFeedbackEl && cartoLaunchFeedbackEl.parentNode === cartoJobsEl) {
      return; // already in place
    }
    const el = document.createElement('div');
    el.id = 'glimpse-carto-launch-feedback';
    el.style.color = '#f0c36d';
    el.style.fontSize = '10px';
    el.style.marginBottom = '2px';
    el.textContent = _cartoLaunchFeedbackText || '';
    el.style.display = _cartoLaunchFeedbackText ? 'block' : 'none';
    cartoJobsEl.insertBefore(el, cartoJobsEl.firstChild);
    cartoLaunchFeedbackEl = el;
  }

  // @beacon[
  //   id=carto-launch-feedback@handleCartoLaunchResult,
  //   slice_labels=ra-carto-jobs,
  //   kind=ast,
  //   comment=Shared transient refusal/ack feedback for the four single-shot CARTO launch results (F12+1 file/folder, F12+3 single, F12+4/+5) and the carto_cancel_job result. Surfaces launch refusals that otherwise appear to do nothing: cooldown_active (with retry_after), overlap_conflict (with conflicting job id), dedupe reuse, launch preflight failures and success acks; for a cancel it distinguishes a failed request from a pending cooperative stop (modern cancellation_pending marker or the legacy kill_refused_in_process_job outcome), an already-stopped job (cooperative/already_terminal) and any other acknowledgement, and never claims a stop it has not seen. Writes a DEDICATED child line at the top of cartoJobsEl (not textContent, which the ~1Hz poll repaint would stomp); the poll re-inserts the line each repaint so the message survives. Transient: fades after ~8s; never fabricates or edits a persistent job row, disables polling, or adds a second timer.,
  // ]
  function handleCartoLaunchResult(message) {
    if (!message) return;
    if (!cartoJobsEl) return;
    // Transient feedback ONLY. Never fabricate a persistent job row; admitted
    // jobs continue to use the normal carto_list_jobs poll lifecycle.
    let text = '';
    const kind = String(message.error_kind || '');
    const err = String(message.error || '');
    const conflict = (message.conflict && typeof message.conflict === 'object') ? message.conflict : null;
    const conflictJobId = conflict ? String(conflict.job_id || conflict.id || conflict.lease_id || '') : '';
    const conflictPath = conflict && conflict.footprint && conflict.footprint.path
      ? String(conflict.footprint.path)
      : (conflict && conflict.path ? String(conflict.path) : '');

    if (message.action === 'carto_cancel_job_result') {
      // CF-38: a cancel reply is NOT a launch ack. A pending cooperative stop
      // (modern marker or the legacy in-process outcome) must never be shown
      // as stopped; only the cooperative/already_terminal outcomes may say so.
      const jobId = message.job_id || '';
      if (message.success !== true) {
        text = `Cancellation request failed: ${err || 'Unknown error'}`;
      } else if (message.cancellation_pending === true
          || message.outcome === 'kill_refused_in_process_job') {
        text = `Cancellation pending for job ${jobId}; waiting for a safe stop. Poll job.status.`;
      } else if (message.outcome === 'cooperative'
          || message.outcome === 'already_terminal') {
        text = `Job ${jobId} has stopped.`;
      } else {
        text = `Cancellation requested for job ${jobId}; poll job.status.`;
      }
    } else if (message.success === true) {
      if (message.deduplicated) {
        text = `Already running — reused job ${message.job_id || ''}.`;
      } else {
        text = `Launched ${message.mode || 'job'} ${message.job_id ? `(${message.job_id})` : ''}.`;
      }
    } else if (kind === 'cooldown_active') {
      const retry = Number(message.retry_after);
      const retryText = Number.isFinite(retry) ? `; retry in ${Math.ceil(retry)}s` : '';
      text = `Refused: cooldown active${retryText}.`;
    } else if (kind === 'overlap_conflict') {
      const owner = conflictJobId ? ` by job ${conflictJobId}` : '';
      const where = conflictPath ? ` (${conflictPath})` : '';
      text = `Refused: overlap conflict${owner}${where}.`;
    } else if (kind === 'governance_state_unclassifiable') {
      const artifact = message.blocking_artifacts && message.blocking_artifacts.length
        ? ` at ${message.blocking_artifacts[0]}` : '';
      text = `Refused: governance state unclassifiable${artifact}.`;
    } else if (kind === 'governance_cleanup_required') {
      text = `Refused: governance cleanup required${err ? ` — ${err}` : ''}.`;
    } else if (kind) {
      text = `Refused (${kind}): ${err}`;
    } else {
      text = `Refused: ${err || 'Unknown error'}.`;
    }

    // Store the pending text so the poll's repaint can re-render the line.
    _cartoLaunchFeedbackText = text;
    _ensureCartoLaunchFeedbackLine();
    if (cartoLaunchFeedbackEl) {
      cartoLaunchFeedbackEl.textContent = text;
      cartoLaunchFeedbackEl.style.display = 'block';
    }
    clearTimeout(cartoJobsEl._launchFeedbackTimer);
    cartoJobsEl._launchFeedbackTimer = setTimeout(() => {
      try {
        _cartoLaunchFeedbackText = '';
        if (cartoLaunchFeedbackEl) {
          cartoLaunchFeedbackEl.textContent = '';
          cartoLaunchFeedbackEl.style.display = 'none';
        }
      } catch (e) { /* best-effort */ }
    }, 8000);
  }

  // @beacon[
  //   id=glimpse-path@handleBulkGenerateMarkdownResult,
  //   role=function handleBulkGenerateMarkdownResult(message),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Feedback handler for the BULK F12+3 execution result: reports file_count / launched job count (and any errors) via the Jobs drawer's status line; the N per-file F12+3 jobs each show their own status line as usual. Twin of handleBulkMaterializeMarkdownResult.,
  // ]
  function handleBulkGenerateMarkdownResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_generate_markdown_result:`, message);
    if (!message) return;
    if (!message.success) {
      if (cartoJobsEl) {
        _cartoLaunchFeedbackText = `Bulk F12+3 failed: ${message.error || 'Unknown error'}`;
        _ensureCartoLaunchFeedbackLine();
        if (cartoLaunchFeedbackEl) {
          cartoLaunchFeedbackEl.textContent = _cartoLaunchFeedbackText;
          cartoLaunchFeedbackEl.style.display = 'block';
        }
      }
      return;
    }
    const n = message.file_count || 0;
    const launched = message.launched || 0;
    // Surface the first per-file refusal dialect (cooldown_active /
    // overlap_conflict with retry_after) so bulk launches don't appear to do
    // nothing when governance refuses individual children.
    const firstErr = (Array.isArray(message.errors) && message.errors.length)
      ? message.errors[0] : null;
    const errKind = firstErr && firstErr.error_kind ? ` [${firstErr.error_kind}]` : '';
    const errRetry = firstErr && Number.isFinite(Number(firstErr.retry_after))
      ? ` retry in ${Math.ceil(Number(firstErr.retry_after))}s` : '';
    const errs = firstErr ? ` (${message.errors.length} error(s)${errKind}${errRetry})` : '';
    if (cartoJobsEl) {
      let _txt;
      if (n === 0) {
        _txt = 'Bulk F12+3: no Markdown FILE nodes found under this node.';
      } else {
        _txt = `Bulk F12+3: launched ${launched}/${n} F12+3 job(s)${errs}.`;
      }
      _cartoLaunchFeedbackText = _txt;
      _ensureCartoLaunchFeedbackLine();
      if (cartoLaunchFeedbackEl) {
        cartoLaunchFeedbackEl.textContent = _txt;
        cartoLaunchFeedbackEl.style.display = 'block';
      }
    }
  }

  // @beacon[
  //   id=glimpse-path@handleBulkMaterializeMarkdownResult,
  //   role=function handleBulkMaterializeMarkdownResult(message),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Feedback handler for the F12+4 bulk execution result: reports leaf_count / launched job count (and any errors) via the Jobs drawer's status line; the N per-leaf F12+1 jobs each show their own status line as usual.,
  // ]
  function handleBulkMaterializeMarkdownResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_materialize_markdown_result:`, message);
    if (!message) return;
    if (!message.success) {
      if (cartoJobsEl) {
        _cartoLaunchFeedbackText = `Bulk F12+4 failed: ${message.error || 'Unknown error'}`;
        _ensureCartoLaunchFeedbackLine();
        if (cartoLaunchFeedbackEl) {
          cartoLaunchFeedbackEl.textContent = _cartoLaunchFeedbackText;
          cartoLaunchFeedbackEl.style.display = 'block';
        }
      }
      return;
    }
    const n = message.leaf_count || 0;
    const launched = message.launched || 0;
    const firstErr = (Array.isArray(message.errors) && message.errors.length)
      ? message.errors[0] : null;
    const errKind = firstErr && firstErr.error_kind ? ` [${firstErr.error_kind}]` : '';
    const errRetry = firstErr && Number.isFinite(Number(firstErr.retry_after))
      ? ` retry in ${Math.ceil(Number(firstErr.retry_after))}s` : '';
    const errs = firstErr ? ` (${message.errors.length} error(s)${errKind}${errRetry})` : '';
    if (cartoJobsEl) {
      let _txt;
      if (n === 0) {
        _txt = 'Bulk F12+4: no qualifying Markdown leaves found under this node.';
      } else {
        _txt = `Bulk F12+4: launched ${launched}/${n} F12+1 job(s)${errs}.`;
      }
      _cartoLaunchFeedbackText = _txt;
      _ensureCartoLaunchFeedbackLine();
      if (cartoLaunchFeedbackEl) {
        cartoLaunchFeedbackEl.textContent = _txt;
        cartoLaunchFeedbackEl.style.display = 'block';
      }
    }
  }

  // @beacon[
  //   id=glimpse-path@showF12BulkMaterializePopup,
  //   role=function showF12BulkMaterializePopup(state, verdict),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Second-stage F12+4 BULK sub-popup. Two primary choices: (1) recurse VISIBLE only (enabled iff verdict.visible_option_enabled) and (2) recurse ALL incl. hidden (always enabled in bulk). Plus a two-line 'Persist backing .md files' checkbox (default OFF) whose sub-line states it ONLY applies to Markdown-in-Markdown leaves (a leaf already inside a mapped .md); plain Workflowy nodes are unmapped and always produce a kept .md so the toggle is a no-op for them. Reuses f12PopupState.actions + executeF12PopupAction so the existing 1/2/ESC keydown handler drives it. The checkbox state is read live at dispatch time.,
  // ]
  function showF12BulkMaterializePopup(state, verdict) {
    if (!state) return false;
    const popup = ensureF12ActionPopup();
    popup.innerHTML = '';

    // Persist toggle is held on state so both action onSelects read it live.
    state.bulkPersistFiles = false;
    const visibleEnabled = !!(verdict && verdict.visible_option_enabled);

    state.actions = [
      {
        key: '1',
        label: 'Recurse VISIBLE nodes only',
        detail: visibleEnabled
          ? 'Walk only what is currently expanded/visible in Workflowy.'
          : 'Disabled: this node has no visible children. Use option 2.',
        disabled: !visibleEnabled,
        onSelect: () => dispatchF12BulkMaterialize(state, 'visible', state.bulkPersistFiles),
      },
      {
        key: '2',
        label: 'Recurse ALL nodes (incl. hidden)',
        detail: 'Server walks the full subtree from the cache, ignoring expansion state.',
        disabled: false,
        onSelect: () => dispatchF12BulkMaterialize(state, 'all', state.bulkPersistFiles),
      },
    ];
    f12PopupState = state;

    const title = document.createElement('div');
    title.textContent = 'F12 · Bulk explode Markdown leaves';
    title.style.fontWeight = '600';
    title.style.marginBottom = '6px';
    popup.appendChild(title);

    const explain = document.createElement('div');
    explain.style.fontSize = '10px';
    explain.style.color = '#bbb';
    explain.style.lineHeight = '1.5';
    explain.style.marginBottom = '8px';
    explain.style.maxWidth = '420px';
    explain.innerHTML =
      'Walk this node\'s descendants and run F12+4 on every CHILDLESS node whose '
      + 'note is Markdown content (≥ 1 heading). Folder/path nodes are traversed; '
      + 'non-Markdown files (e.g. .py) are skipped; nodes with children are never '
      + 'exploded (only their descendants are).';
    popup.appendChild(explain);

    // Persist checkbox row.
    const cbRow = document.createElement('label');
    cbRow.style.display = 'flex';
    cbRow.style.alignItems = 'flex-start';
    cbRow.style.gap = '6px';
    cbRow.style.fontSize = '11px';
    cbRow.style.color = '#ddd';
    cbRow.style.marginBottom = '8px';
    cbRow.style.cursor = 'pointer';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = false;
    cb.style.marginTop = '2px';
    cb.addEventListener('change', (e) => {
      state.bulkPersistFiles = !!cb.checked;
      e.stopPropagation();
    });
    // Clicking the checkbox must not bubble to the popup-dismiss listener.
    cbRow.addEventListener('click', (e) => { e.stopPropagation(); });
    // Two-line text: the toggle label + a plain-English clarifier of WHEN it
    // actually applies. The checkbox ONLY has an effect in the
    // "Markdown-in-Markdown" regime (a leaf that already lives inside a mapped
    // .md file): there, unchecked = throwaway split-vehicle (deleted after the
    // split), checked = keep the subset .md on disk. For every OTHER leaf (a
    // plain Workflowy node, or a node under a folder/Root: chain that is not
    // inside a mapped file) the explode ALWAYS writes a kept .md and maps the
    // node as a real FILE node, so the toggle is a no-op there. The wording
    // says this plainly so the open-source user is never confused.
    const cbTextWrap = document.createElement('div');
    cbTextWrap.style.display = 'flex';
    cbTextWrap.style.flexDirection = 'column';
    const cbText = document.createElement('span');
    cbText.textContent = 'Persist backing .md files (default: throwaway)';
    const cbSub = document.createElement('span');
    cbSub.textContent =
      'Only applies to Markdown-in-Markdown (a leaf already inside a mapped .md '
      + 'file). Plain Workflowy nodes are not mapped to the file system, so they '
      + 'always produce a kept .md — this toggle is ignored for them.';
    cbSub.style.fontSize = '10px';
    cbSub.style.color = '#999';
    cbSub.style.lineHeight = '1.4';
    cbSub.style.marginTop = '1px';
    cbTextWrap.appendChild(cbText);
    cbTextWrap.appendChild(cbSub);
    cbRow.appendChild(cb);
    cbRow.appendChild(cbTextWrap);
    popup.appendChild(cbRow);

    state.actions.forEach((action) => {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'flex-start';
      row.style.gap = '8px';
      row.style.padding = '6px 4px';
      row.style.borderRadius = '6px';
      row.style.marginBottom = '4px';
      row.style.cursor = action.disabled ? 'default' : 'pointer';
      row.style.opacity = action.disabled ? '0.55' : '1';
      row.style.background = action.disabled ? 'transparent' : 'rgba(255, 255, 255, 0.03)';
      if (!action.disabled) {
        row.addEventListener('mouseenter', () => {
          row.style.background = 'rgba(102, 179, 255, 0.12)';
        });
        row.addEventListener('mouseleave', () => {
          row.style.background = 'rgba(255, 255, 255, 0.03)';
        });
      }
      row.addEventListener('click', (evt) => {
        evt.stopPropagation();
        executeF12PopupAction(action.key);
      });
      const key = document.createElement('div');
      key.textContent = action.key;
      key.style.minWidth = '16px';
      key.style.fontWeight = '700';
      key.style.color = action.disabled ? '#888' : '#66b3ff';
      const body = document.createElement('div');
      body.style.display = 'flex';
      body.style.flexDirection = 'column';
      const label = document.createElement('div');
      label.textContent = action.label;
      label.style.fontSize = '12px';
      const detail = document.createElement('div');
      detail.textContent = action.detail;
      detail.style.fontSize = '10px';
      detail.style.color = '#aaa';
      body.appendChild(label);
      body.appendChild(detail);
      row.appendChild(key);
      row.appendChild(body);
      popup.appendChild(row);
    });

    const footer = document.createElement('div');
    footer.textContent = 'Press 1 / 2 or click · toggle checkbox to persist · ESC cancels';
    footer.style.marginTop = '6px';
    footer.style.fontSize = '10px';
    footer.style.color = '#999';
    popup.appendChild(footer);

    popup.style.display = 'block';
    return true;
  }

  // @beacon[
  //   id=glimpse-path@showF12MaterializeSavePopup,
  //   role=function showF12MaterializeSavePopup(state),
  //   slice_labels=nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Second-stage F12+4 sub-popup for the markdown-inside-markdown case. Forces the user to choose Save (keep the generated subset .md permanently, node gets a dummy MD_PATH: Path: block) vs Delete (throwaway split-vehicle, historical default). Reuses the same popup element + f12PopupState.actions so the existing 1/2/ESC keydown handler and executeF12PopupAction route the choice. Carries the workflow-explanation paragraph the user asked for.,
  // ]
  function showF12MaterializeSavePopup(state) {
    if (!state || typeof state.sendMaterialize !== 'function') return false;
    const popup = ensureF12ActionPopup();
    popup.innerHTML = '';

    // Replace the popup's action set with the two Save/Delete choices. Because
    // we keep using f12PopupState + executeF12PopupAction, the existing keydown
    // interceptor (keys 1-9 / ESC) drives this second stage with zero new
    // wiring. ESC still cancels via hideF12ActionPopup.
    state.actions = [
      {
        key: '1',
        label: 'Delete generated file (default)',
        detail:
          'Throwaway: the temp .md is used only to split this note into a '
          + 'subtree, then deleted. The node becomes a clean structural parent. '
          + 'This is the normal explode-in-place behavior.',
        disabled: false,
        onSelect: () => state.sendMaterialize({ keepGenerated: false }),
      },
      {
        key: '2',
        label: 'Save generated file (keep on disk)',
        detail:
          'Keep the generated .md as a permanent SUBSET backing file (written '
          + 'to your default Markdown folder). The node gets a dummy Path: '
          + 'pointer so a DIRECT F12+1 on it can re-split that file later. '
          + 'Harmless to the primary file.',
        disabled: false,
        onSelect: () => state.sendMaterialize({ keepGenerated: true }),
      },
    ];
    f12PopupState = state;

    const title = document.createElement('div');
    title.textContent = 'F12 · Explode note — keep or delete the file?';
    title.style.fontWeight = '600';
    title.style.marginBottom = '6px';
    popup.appendChild(title);

    // The workflow-explanation paragraph (user-requested). Kept compact but
    // complete so this complex case is self-documenting at the point of use.
    const explain = document.createElement('div');
    explain.style.fontSize = '10px';
    explain.style.color = '#bbb';
    explain.style.lineHeight = '1.5';
    explain.style.marginBottom = '8px';
    explain.style.maxWidth = '400px';
    explain.innerHTML =
      'This node lives inside a mapped Markdown file. F12+4 splits its note '
      + 'into a child subtree. <br><br>'
      + '<b>Typical workflow:</b> after this, run <b>F12+3 on the primary '
      + 'Markdown root node</b> — it rewrites the whole file from Workflowy, '
      + 'cleans up all metadata, and does the right thing. <br><br>'
      + '<b>Optionally,</b> choose <b>Save</b> to keep the generated file. A '
      + 'dummy Path: entry is stored on this node so you can later run '
      + '<b>F12+1 on this node</b> to regenerate its subtree from that saved '
      + 'file — then again F12+3 on the primary file to fold it back in. The '
      + 'saved file is a harmless subset; it is never written into the primary '
      + 'file.'
      + '<br><br>'
      + '<i>(HINT: once the operation completes, click into the note area to '
      + 'force Workflowy to repaint it — Workflowy has a display glitch where an '
      + 'updated note (e.g. the new dummy Path: block) may not visually refresh '
      + 'until the note is focused. The change has already been applied; this '
      + 'just makes it show.)</i>';
    popup.appendChild(explain);

    state.actions.forEach((action) => {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'flex-start';
      row.style.gap = '8px';
      row.style.padding = '6px 4px';
      row.style.borderRadius = '6px';
      row.style.marginBottom = '4px';
      row.style.cursor = 'pointer';
      row.style.background = 'rgba(255, 255, 255, 0.03)';
      row.addEventListener('mouseenter', () => {
        row.style.background = 'rgba(102, 179, 255, 0.12)';
      });
      row.addEventListener('mouseleave', () => {
        row.style.background = 'rgba(255, 255, 255, 0.03)';
      });
      row.addEventListener('click', (evt) => {
        evt.stopPropagation();
        executeF12PopupAction(action.key);
      });

      const key = document.createElement('div');
      key.textContent = action.key;
      key.style.minWidth = '16px';
      key.style.fontWeight = '700';
      key.style.color = '#66b3ff';

      const body = document.createElement('div');
      body.style.display = 'flex';
      body.style.flexDirection = 'column';

      const label = document.createElement('div');
      label.textContent = action.label;
      label.style.fontSize = '12px';

      const detail = document.createElement('div');
      detail.textContent = action.detail;
      detail.style.fontSize = '10px';
      detail.style.color = '#aaa';

      body.appendChild(label);
      body.appendChild(detail);
      row.appendChild(key);
      row.appendChild(body);
      popup.appendChild(row);
    });

    const footer = document.createElement('div');
    footer.textContent = 'Press 1 / 2 or click · ESC cancels';
    footer.style.marginTop = '6px';
    footer.style.fontSize = '10px';
    footer.style.color = '#999';
    popup.appendChild(footer);

    // Popup element is already positioned from the first stage; just ensure
    // it is visible (it was not hidden between stages).
    popup.style.display = 'block';
    return true;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.copyUuidForElement-kekt,
  //   role=function copyUuidForElement(el, includeAllUuids),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function copyUuidForElement(el, includeAllUuids) {
    const uuid = el.getAttribute('projectid');
    if (!uuid) return;

    // Use WebSocket to resolve full path from server if available
    if (ws && ws.readyState === WebSocket.OPEN) {
      isHoverRequest = true;
      isHoverFullMode = includeAllUuids; // F2=true, F3=false
      lastHoverTargetEl = el;
      
      const payload = {
        action: 'resolve_uuid_path',
        target_uuid: uuid,
        format: includeAllUuids ? 'f2' : 'f3'
      };
      ws.send(JSON.stringify(payload));
      
      // Show immediate feedback
      const elTooltip = ensureUuidTooltipElement();
      // Position...
      const rect = el.getBoundingClientRect();
      const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
      const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
      elTooltip.style.top = `${top}px`;
      elTooltip.style.left = `${left}px`;
      elTooltip.textContent = 'Resolving full path from server...';
      elTooltip.style.display = 'block';
      return;
    }
    
    // Fallback to DOM traversal if WebSocket unavailable
    // Build path from root to current node
    const pathData = [];
    let current = el;
    while (current) {
      const name = extractNodeName(current) || 'Untitled';
      const nodeUuid = current.getAttribute('projectid');
      pathData.unshift({name, uuid: nodeUuid});
      current = current.parentElement && current.parentElement.closest('div[projectid]');
    }
    
    // Format as Markdown
    const lines = [];
    pathData.forEach((node, depth) => {
      const prefix = '#'.repeat(depth + 1);
      lines.push(`${prefix} ${node.name}`);
      if (includeAllUuids) {
        lines.push(`\`${node.uuid}\``);
        lines.push('');
      }
    });
    
    // Always show final UUID with arrow indicator
    if (includeAllUuids) {
      lines.push('--> Use Leaf UUID:');
      lines.push(`\`${uuid}\``);
    } else {
      lines.push('');
      lines.push(`→ \`${uuid}\``);
    }
    
    const copyText = lines.join('\n');
    
    const finish = (copied) => {
      showUuidTooltip(el, uuid, copied, includeAllUuids);
    };
    
    // Modern Clipboard API requires document focus - try to ensure it
    if (navigator.clipboard && navigator.clipboard.writeText) {
      if (document.hasFocus && !document.hasFocus()) {
        window.focus();
      }
      
      navigator.clipboard.writeText(copyText).then(
        () => finish(true),
        (err) => fallbackCopy(copyText, finish)
      );
    } else {
      fallbackCopy(copyText, finish);
    }
  }

  // Build Markdown path from DOM hierarchy for a given element
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildMarkdownPathFromDom-8py4,
  //   role=function buildMarkdownPathFromDom(el),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function buildMarkdownPathFromDom(el) {
    if (!el) return null;
    const uuid = el.getAttribute('projectid');
    if (!uuid) return null;

    const pathData = [];
    let current = el;
    while (current) {
      const name = extractNodeName(current) || 'Untitled';
      const nodeUuid = current.getAttribute('projectid');
      pathData.unshift({ name, uuid: nodeUuid });
      current = current.parentElement && current.parentElement.closest('div[projectid]');
    }

    const lines = [];
    pathData.forEach((node, depth) => {
      const prefix = '#'.repeat(depth + 1);
      lines.push(`${prefix} ${node.name}`);
    });
    lines.push('');
    lines.push(`→ \`${uuid}\``);

    return lines.join('\n');
  }

  // Resolve a Cartographer FILE node's REPO-ROOT-RELATIVE path (NOT absolute)
  // by walking UP the DOM ancestor chain, collecting Path:/Root: headers and
  // returning only the part BELOW the repo root:
  //
  //   * If the file node (or an ancestor folder chain) carries RELATIVE Path:
  //     segments under an absolute Root: ancestor (the normal repo-mapped
  //     case), return reversed(relChain) joined with '/', e.g.
  //     'src/workflowy_mcp/client/api_client_nexus.py'. The absolute Root:
  //     prefix is deliberately OMITTED.
  //   * If the file node carries an ABSOLUTE Path: of its own (a legacy /
  //     standalone absolute-Path: file node with no relative chain), there is
  //     no repo root to be relative to, so return just the BASENAME, e.g.
  //     'api_client_nexus.py'.
  //   * Returns null when no Cartographer Path:/Root: header is found in the
  //     ancestor chain (caller falls back to the node name / UUID).
  //
  // Used by the CARTO jobs status line (handleCartoJobsResult) so the
  // once-per-second 'file=...' tail shows a human-meaningful repo-relative
  // path instead of the bare file UUID. It mirrors the same Path:/Root:
  // header-parse + ancestor walk used by the server-side resolver
  // resolve_cartographer_path_from_node, but returns a repo-relative path /
  // basename (root prefix omitted) rather than the absolute on-disk path.
  // @beacon[
  //   id=glimpse-path@resolveCartographerRelPathFromDom,
  //   role=function resolveCartographerRelPathFromDom(el),
  //   slice_labels=nexus-path-resolution-logic,ra-carto-jobs,nexus--explorer,
  //   kind=ast,
  //   comment=DOM-ancestor Path:/Root: walk returning the REPO-ROOT-RELATIVE path (root prefix omitted) for the CARTO jobs file= status tail; bare basename when the file node has its own absolute Path: and no relative chain; null when no Cartographer header is found.,
  // ]
  function resolveCartographerRelPathFromDom(el) {
    if (!el) return null;

    // Header parse: the first line of a node's note, first token exactly
    // 'Path:' or 'Root:'.
    function headerOf(node) {
      const note = extractNodeNote(node) || '';
      const info = getCartographerHeaderInfo(note);
      const h = String(info.firstHeader || '').trim();
      if (h.startsWith('Path:')) {
        return { kind: 'Path', val: h.slice('Path:'.length).trim().replace(/^['"]|['"]$/g, '') };
      }
      if (h.startsWith('Root:')) {
        return { kind: 'Root', val: h.slice('Root:'.length).trim().replace(/^['"]|['"]$/g, '') };
      }
      return null;
    }

    function looksAbsolute(p) {
      const s = String(p || '');
      return /^[A-Za-z]:[\\/]/.test(s) || /^\\\\/.test(s) || /^\//.test(s);
    }

    // Basename of an absolute (or any) path: trailing trailing-sep stripped,
    // then the final '/' or '\' segment.
    function basenameOf(p) {
      const s = String(p || '').replace(/[\\/]+$/, '');
      const idx = Math.max(s.lastIndexOf('/'), s.lastIndexOf('\\'));
      return idx >= 0 ? s.slice(idx + 1) : s;
    }

    const relChain = [];        // relative Path: segments, leaf-most first
    let baseAbs = null;         // first absolute base encountered (Path: or Root:)
    let rootAbs = null;         // absolute Root: (repo root) if seen
    let sawFullRelpath = false; // a relative value that already contains a sep

    let current = el;
    while (current) {
      const hdr = headerOf(current);
      if (hdr && hdr.val) {
        if (looksAbsolute(hdr.val)) {
          if (baseAbs == null) baseAbs = hdr.val;
          if (hdr.kind === 'Root' && rootAbs == null) rootAbs = hdr.val;
        } else if (baseAbs == null && !sawFullRelpath) {
          relChain.push(hdr.val);
          if (hdr.val.indexOf('/') >= 0 || hdr.val.indexOf('\\') >= 0) sawFullRelpath = true;
        }
      }
      if (baseAbs != null && rootAbs != null) break;
      current = current.parentElement && current.parentElement.closest('div[projectid]');
    }

    // No Cartographer header found anywhere in the chain.
    if (baseAbs == null && relChain.length === 0) return null;

    // Relative chain present (normal repo-mapped file under a Root:): the
    // repo-relative path is reversed(relChain) joined with '/'. We normalize
    // every segment's separators to '/' for a clean, OS-agnostic display in
    // the status line. The absolute Root: prefix is intentionally NOT included.
    if (relChain.length) {
      const parts = [];
      for (let i = relChain.length - 1; i >= 0; i--) {
        const seg = relChain[i].replace(/[\\/]+$/, '').replace(/^[\\/]+/, '');
        if (seg) parts.push(seg.replace(/[\\/]/g, '/'));
      }
      const rel = parts.join('/');
      return rel || null;
    }

    // No relative chain: the file node itself carried an absolute Path: (or
    // Root:). There is no repo root to be relative to, so show just the
    // basename of that absolute path.
    if (baseAbs != null) {
      return basenameOf(baseAbs) || null;
    }

    return null;
  }

  function fallbackCopy(text, callback) {
    try {
      const tmp = document.createElement('textarea');
      tmp.value = text;
      tmp.style.position = 'fixed';
      tmp.style.opacity = '0';
      tmp.style.pointerEvents = 'none';
      document.body.appendChild(tmp);
      tmp.select();
      tmp.focus(); // Explicitly focus the textarea
      const success = document.execCommand('copy');
      document.body.removeChild(tmp);
      callback(success);
    } catch (err) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Fallback copy failed:`, err);
      callback(false);
    }
  }

  // UUID validation helper
  // @beacon[
  //   id=auto-beacon@__lambdao_1.isValidUuid-aicu,
  //   role=function isValidUuid(str),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function isValidUuid(str) {
    if (!str) return false;
    const trimmed = str.trim();
    // UUID format: 8-4-4-4-12 hex digits, or virtual_<uuid>_...
    // Also accept virtual UUIDs (server will parse them)
    if (trimmed.startsWith('virtual_')) return true;
    return /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(trimmed);
  }
  
  // Extract UUID from pasted text (handles markdown with UUIDs)
  // @beacon[
  //   id=auto-beacon@__lambdao_1.extractUuidFromText-os4c,
  //   role=function extractUuidFromText(text),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function extractUuidFromText(text) {
    if (!text) return null;
    
    // If already a valid UUID, return as-is
    if (isValidUuid(text)) return text.trim();
    
    // FIRST: Check for F2 "→ Use Leaf UUID:" pattern (explicit leaf UUID marker)
    const leafUuidMatch = text.match(/→\s*Use Leaf UUID:\s*\n?\s*`?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|virtual_[0-9a-f-_]+)`?/i);
    if (leafUuidMatch && leafUuidMatch[1]) {
      return leafUuidMatch[1];
    }
    
    // FALLBACK: Try to extract UUID from markdown patterns:
    // "→ `uuid`" or just "`uuid`" (works for F3 output)
    const uuidPattern = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|virtual_[0-9a-f-_]+/gi;
    const matches = text.match(uuidPattern);
    
    if (matches && matches.length > 0) {
      // Return last match (typically the leaf UUID in F3 format)
      return matches[matches.length - 1];
    }
    
    return null;
  }

  // Widget-era minimize hook, kept as a no-op: the deck has no minimized state
  // (a drawer closes through GlimpseUI.closeDrawer, the deck through toggleDeck).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.applyUuidNavigatorMinimizeState-jtop,
  //   role=function applyUuidNavigatorMinimizeState(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function applyUuidNavigatorMinimizeState() {
    // The widget is gone ("The Rail"); the deck has no minimized state to apply.
  }

  // Funnel for INCOMING async status updates (cache-refresh status/result, the
  // bulk-apply result, the refresh watchdog). Callers write their text into
  // uuidNavigatorOutputEl, the hidden sink the Jobs drawer's Activity log
  // observes, so there is nothing to reveal; kept as the one funnel they share.
  // @beacon[
  //   id=uuidnav-async-reveal@glimpse-ext,
  //   slice_labels=nexus--explorer,
  //   kind=span,
  //   comment=Funnel for INCOMING async status updates (cache refresh / bulk apply / watchdog): the text lands in the hidden status sink and surfaces in the Jobs drawer's Activity log, so the reveal itself is a no-op. Used by handleRefreshCacheStatus/Result, handleBulkApplyVisibleResult, and the refresh watchdog.,
  // ]
  function revealUuidNavigatorOutputForAsyncStatus() {
    // Status text lands in the Activity log (the sink observer); nothing to reveal.
  }
  // @beacon-close[
  //   id=uuidnav-async-reveal@glimpse-ext,
  // ]

  // @carto-group id=client-group-2 label="Group number two"

  // @beacon[
  //   id=auto-beacon@__lambdao_1.initializeUuidNavigator-as01,
  //   role=function initializeUuidNavigator(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  //   comment=Boot entry for the deck ("The Rail"): mounts GlimpseUI once through ensureDockedMarkdownPanel so the rail is present from page load with the deck body closed, then paints the default-tab label. The UUID Explorer widget this used to build is gone; its capabilities live in the drawers.,
  // ]
  function initializeUuidNavigator() {
    // "The Rail" (designer F): the UUID Explorer widget is gone. The whole
    // deck (rail + drawers + Reader) is built once by GlimpseUI through the
    // dock binder, so the rail is present from boot while the body stays closed.
    if (uuidNavigatorEl) return;
    ensureDockedMarkdownPanel();
    try { renderDefaultTabBtnLabel(); } catch (e) { /* ignore */ }
  }

  // @carto-group id=client-group-6 label="Client group six"

  function requestUuidPath(targetUuid) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = 'block';
        uuidNavigatorOutputEl.textContent = 'WebSocket not connected (GLIMPSE server unavailable).';
      }
      return;
    }

    const payload = {
      action: 'resolve_uuid_path',
      target_uuid: targetUuid,
      format: uuidNavigatorFullMode ? 'f2' : 'f3'
    };

    ws.send(JSON.stringify(payload));

    if (uuidNavigatorOutputEl) {
      uuidNavigatorOutputEl.style.display = 'block';
      uuidNavigatorOutputEl.textContent = `Resolving path for ${targetUuid}...`;
    }
  }

  // Render a resolved path into the hidden status sink, one <div> per logical
  // line; the sink observer joins them for the Jobs drawer's Activity log.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderUuidNavigatorPath-6epl,
  //   role=function renderUuidNavigatorPath(text),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function renderUuidNavigatorPath(text) {
    if (!uuidNavigatorOutputEl) return;

    uuidNavigatorOutputEl.style.display = 'block';

    const markdown = text || '(No path information returned)';

    // Render each logical line with a hanging indent so the start of the line
    // is visually outset relative to its own word-wrapped continuation.
    uuidNavigatorOutputEl.textContent = '';
    const lines = markdown.split('\n');

    // Determine how many leading header lines we have (before the first blank
    // line). The last header line is treated as the leaf; earlier ones are
    // treated as ancestors ("has children").
    let headerCount = 0;
    for (let i = 0; i < lines.length; i++) {
      const raw = lines[i];
      if (raw.trim().length === 0) break;
      if (!raw.match(/^(#+)(\s+)(.*)$/)) break;
      headerCount++;
    }

    lines.forEach((line, idx) => {
      const lineEl = document.createElement('div');
      lineEl.style.whiteSpace = 'pre-wrap';
      lineEl.style.paddingLeft = '12px';
      lineEl.style.textIndent = '-12px';

      if (line.trim().length === 0) {
        // Preserve visual blank lines in the widget by giving the div minimal
        // content; clipboard reconstruction still inserts a real '\n' for
        // this logical line.
        lineEl.textContent = ' ';
      } else {
        let display = line;
        const m = display.match(/^(#+)(\s+)(.*)$/);
        if (m) {
          const hashes = m[1];
          const rest = m[3];
          
          // Check if bullet already present in server markdown
          // Server now sends: "# ⦿ Work" or "# • Leaf"
          const bulletMatch = rest.match(/^([⦿•])(\s+)(.*)$/);
          
          if (bulletMatch) {
            // Bullet already present - just colorize it
            const bullet = bulletMatch[1];
            const restAfterBullet = bulletMatch[3];
            
            lineEl.textContent = '';
            const hashesNode = document.createTextNode(hashes + ' ');
            const bulletSpan = document.createElement('span');
            bulletSpan.textContent = bullet;
            bulletSpan.style.color = '#66b3ff';
            const spaceAfter = document.createTextNode(' ');
            const restNode = document.createTextNode(restAfterBullet);
            lineEl.appendChild(hashesNode);
            lineEl.appendChild(bulletSpan);
            lineEl.appendChild(spaceAfter);
            lineEl.appendChild(restNode);
          } else {
            // No bullet in server markdown (shouldn't happen with new server, but fallback)
            lineEl.textContent = line;
          }
        } else {
          // Special case: color the leading arrow on the UUID line, but keep
          // the rest of the text in the default color.
          const arrowMatch = display.match(/^(\s*)→(\s*)(.*)$/);
          if (arrowMatch) {
            const leading = arrowMatch[1] || '';
            const between = arrowMatch[2] || ' ';
            const tail = arrowMatch[3] || '';
            lineEl.textContent = '';
            if (leading) {
              lineEl.appendChild(document.createTextNode(leading));
            }
            const arrowSpan = document.createElement('span');
            arrowSpan.textContent = '→';
            arrowSpan.style.color = '#66b3ff';
            lineEl.appendChild(arrowSpan);
            lineEl.appendChild(document.createTextNode(between + tail));
          } else {
            lineEl.textContent = display;
          }
        }
      }

      uuidNavigatorOutputEl.appendChild(lineEl);
    });
  }

  // Show a FULL (verbose) path for a UUID now uses server-resolved path
  // (message.path) via uuidNavigatorFullMode; no DOM-based ancestry.
  // The actual rendering is handled in handleUuidPathResult.

  // Determine whether the last request came from F2/F3 keypress
  // so we can show tooltip instead of Navigator.
  let isHoverRequest = false;
  // If F2 (verbose) was pressed, we want the FULL path mode.
  let isHoverFullMode = false;
  // Store the target element for tooltip positioning when async response returns
  let lastHoverTargetEl = null;

  // @beacon[
  //   id=f9-open-result-handler@glimpse-ext,
  //   role=function handleOpenNodeInWindsurfResult(message),
  //   slice_labels=nexus-md-header-path,f12-popup,nexus--explorer,
  //   kind=ast,
  //   comment=F9 result handler. On error_code 'ambiguous_md_path' (duplicate same-named sibling headings, Option C) shows the candidate picker; on other failure surfaces the error tooltip; on success clears the 'Opening...' tooltip. Pairs with the explicit-line fast path in server._handle_open_node_in_windsurf.,
  // ]
  function handleOpenNodeInWindsurfResult(message) {
    if (!message) return;
    // Ambiguous duplicate-sibling MD_PATH: show the picker instead of guessing.
    if (
      !message.success
      && message.error_code === 'ambiguous_md_path'
      && Array.isArray(message.candidates)
      && message.candidates.length > 0
      && message.file_path
    ) {
      showAmbiguousMdPickerPopup(message.candidates, message.file_path, message.node_id || null);
      return;
    }
    // Plain failure: surface the error in the hover tooltip (best-effort).
    if (!message.success) {
      try {
        const tooltip = ensureUuidTooltipElement();
        const top = window.scrollY + (lastMousePos ? lastMousePos.y : 120) + 20;
        const left = window.scrollX + (lastMousePos ? lastMousePos.x : 120) + 16;
        tooltip.style.top = `${top}px`;
        tooltip.style.left = `${left}px`;
        tooltip.textContent = 'F9 (WindSurf): ' + (message.error || 'could not open node.');
        tooltip.style.display = 'block';
        clearTimeout(tooltip._hideTimer);
        tooltip._hideTimer = setTimeout(() => { hideUuidTooltip(); }, 6000);
      } catch (e) { /* best-effort */ }
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] open_node_in_windsurf_result error:`, message.error);
      return;
    }
    // Success: WindSurf launched. Clear the transient 'Opening...' tooltip.
    try { hideUuidTooltip(); } catch (e) { /* best-effort */ }
  }

  // @beacon[
  //   id=auto-beacon@handleUuidPathResult-96tu,
  //   role=function handleUuidPathResult(message),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  //   comment=F2/F3 hover + UUID-Navigator click result handler. Receives {action:'uuid_path_result'} from server after _resolve_uuid_path_and_respond walks ancestor chain via /nodes-export cache. Not directly part of F12+3 timeout pipeline, but listed alongside other ws.onmessage dispatch handlers for completeness in the GUI handler beacon slice.,
  // ]
  function handleUuidPathResult(message) {
    if (isHoverRequest) {
      isHoverRequest = false;
      // Handle result for F2/F3 hover request -> show tooltip + copy to clipboard
      if (!message.success) {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F2/F3 path resolution failed:`, message.error);
        return;
      }

      // Use server-generated markdown directly (already has bullets, HTML decoding, etc.)
      let markdown = message.markdown || '';
      const targetUuid = message.target_uuid || message.uuid;

      // Fallback to DOM only if server didn't provide markdown
      if ((!markdown || !markdown.trim()) && targetUuid && lastHoverTargetEl) {
        const domMarkdown = buildMarkdownPathFromDom(lastHoverTargetEl);
        if (domMarkdown) {
          markdown = domMarkdown;
        }
      }

      if (!markdown) return;

      // Copy to clipboard
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(markdown).catch(err => {
          console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Clipboard write failed:`, err);
          fallbackCopy(markdown, () => {});
        });
      } else {
        fallbackCopy(markdown, () => {});
      }

      // Show tooltip
      if (lastHoverTargetEl) {
        // Reuse existing showUuidTooltip logic but pass pre-formatted text
        // We'll modify showUuidTooltip to accept text directly.
        showUuidTooltipText(lastHoverTargetEl, markdown);
      }
      return;
    }

    if (!uuidNavigatorOutputEl) return;

    uuidNavigatorOutputEl.style.display = 'block';

    if (!message.success) {
      uuidNavigatorOutputEl.textContent = `Error: ${message.error || 'Unknown error'}`;
      return;
    }

    let markdown = message.markdown || '';
    const targetUuid = message.target_uuid || message.uuid;

    // COMPACT MODE (or fallback if server didn't already format it fully):
    // rely on the MCP server's resolved markdown path. Only if that is
    // empty do we attempt a DOM fallback.
    // NOTE: The server now handles full/compact formatting internally
    // based on the 'format' param (f2/f3). So we just render what we get.
    if ((!markdown || !markdown.trim()) && targetUuid) {
      const el = document.querySelector(`div[projectid="${targetUuid}"]`);
      if (el) {
        const domMarkdown = buildMarkdownPathFromDom(el);
        if (domMarkdown) {
          markdown = domMarkdown;
        }
      }
    }

    uuidNavigatorFullMode = false;
    renderUuidNavigatorPath(markdown || '(No path information returned)');
  }

  // @beacon[
  //   id=auto-beacon@handleRefreshCacheStatus-fxm12,
  //   role=function clearRefreshCacheStatusWatchdog(),
  //   slice_labels=ra-workflowy-cache,nexus--explorer,
  //   kind=ast,
  //   comment=Cache-refresh STATUS handler (queued/running). Receives {action:'refresh_nodes_export_cache_status'} pushes from server during F12+3 step [1] preflight + step [4] quiescence wait. UI lifecycle: shows 'Refreshing /nodes-export cache...' in the Activity log. NOTE: previously had a misplaced beacon block (id=...handleRefreshCacheResult-ppk6) anchored here — that beacon was for handleRefreshCacheResult below; corrected May 2026.,
  // ]
  function clearRefreshCacheStatusWatchdog() {
    if (refreshCacheStatusTimeout) {
      clearTimeout(refreshCacheStatusTimeout);
      refreshCacheStatusTimeout = null;
    }
  }

  function armRefreshCacheStatusWatchdog(label) {
    clearRefreshCacheStatusWatchdog();
    refreshCacheStatusTimeout = setTimeout(() => {
      refreshCacheStatusTimeout = null;
      if (!uuidNavigatorOutputEl) return;
      const current = uuidNavigatorOutputEl.textContent || '';
      if (!current.includes('Refreshing /nodes-export cache')) return;
      // Reveal only if not minimized; while minimized, update the stale-status
      // text silently (set below) and leave the collapsed strip untouched.
      revealUuidNavigatorOutputForAsyncStatus();
      uuidNavigatorOutputEl.textContent = (
        `Cache refresh status stale after ${Math.round(REFRESH_CACHE_STATUS_STALE_MS / 1000)}s ` +
        `(${label || 'no terminal result received'}). ` +
        'If needed, click Refresh cache to force a fresh status/result.'
      );
    }, REFRESH_CACHE_STATUS_STALE_MS);
  }

  function handleRefreshCacheStatus(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] refresh_nodes_export_cache_status:`, message);
    if (!uuidNavigatorOutputEl) return;

    // Reveal only if not minimized; while minimized, update text silently
    // (set below) and leave the collapsed strip untouched.
    revealUuidNavigatorOutputForAsyncStatus();

    const status = String(message.status || '').toLowerCase();
    if (status === 'queued' || status === 'running') {
      const skipRemainingMs = Math.max(0, cacheRefreshSkipDeadlineMsForStatus - Date.now());
      if (cacheRefreshSkipActiveForStatus && skipRemainingMs > 0) {
        // A queued/running cache-refresh status can arrive late or have its
        // terminal result dropped while the user has explicitly enabled the
        // skip window. Do not show a misleading "Refreshing..." line in that
        // state; the server will still overwrite this with a real success or
        // skipped result if/when one arrives.
        clearRefreshCacheStatusWatchdog();
        uuidNavigatorOutputEl.textContent = `Cache refresh skipped (~${Math.ceil(skipRemainingMs / 1000)}s remaining): skip toggle active`;
        return;
      }
    }
    if (status === 'queued') {
      uuidNavigatorOutputEl.textContent = 'Refreshing /nodes-export cache (queued)...';
      armRefreshCacheStatusWatchdog('queued');
      return;
    }
    if (status === 'running') {
      uuidNavigatorOutputEl.textContent = 'Refreshing /nodes-export cache...';
      armRefreshCacheStatusWatchdog('running');
      return;
    }

    clearRefreshCacheStatusWatchdog();
    uuidNavigatorOutputEl.textContent = `Cache refresh status: ${message.status || 'unknown'}`;
  }

  // @beacon[
  //   id=auto-beacon@handleRefreshCacheResult-ppk6,
  //   role=function handleRefreshCacheResult(message),
  //   slice_labels=ra-workflowy-cache,nexus--explorer,
  //   kind=ast,
  //   comment=Cache-refresh RESULT handler (final completion). Receives {action:'refresh_nodes_export_cache_result'} after server-side cache settles. UI lifecycle: 'Cache refreshed successfully. nodes=N'. HYPOTHESIS (unverified): if this never fires after F12+3, the Activity log would show 'in progress' indefinitely — worth checking against the F12+3 timeout symptom Dan reports.,
  // ]
  function handleRefreshCacheResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] refresh_nodes_export_cache_result:`, message);
    if (!uuidNavigatorOutputEl) return;

    // Reveal only if not minimized; while minimized, update text silently
    // (set below) and leave the collapsed strip untouched.
    revealUuidNavigatorOutputForAsyncStatus();

    clearRefreshCacheStatusWatchdog();

    if (!message.success) {
      uuidNavigatorOutputEl.textContent = `Cache refresh failed: ${message.error || 'Unknown error'}`;
      return;
    }

    if (message.skipped) {
      const remaining = message.skip_remaining_seconds != null
        ? ` (~${Math.ceil(Number(message.skip_remaining_seconds) || 0)}s remaining)`
        : '';
      uuidNavigatorOutputEl.textContent = `Cache refresh skipped${remaining}: ${message.skip_reason || message.reason || 'skip toggle active'}`;
      return;
    }

    const count = message.node_count != null ? message.node_count : 'unknown';
    uuidNavigatorOutputEl.textContent = `Cache refreshed successfully. nodes=${count}`;
  }

  // @beacon[
  //   id=auto-beacon@handleBulkApplyVisibleResult-bvr1,
  //   role=function handleBulkApplyVisibleResult(message),
  //   slice_labels=ra-bulk-visible-apply,ra-carto-jobs,nexus--explorer,
  //   kind=ast,
  //   comment=Bulk-apply RESULT handler. Receives {action:'bulk_apply_visible_nodes_result'} after _start_carto_bulk_visible_apply_job returns its job_id. UI lifecycle: 'Bulk apply queued: <job_id>'. This is the QUEUE acknowledgment only — actual completion would be reported separately via handleCartoJobsResult polling. HYPOTHESIS (unverified): the persistent 'in progress' Activity entry during F12+3 timeout may originate from continuing carto_list_jobs polls finding the job in 'running' state, not from this handler.,
  // ]
  function handleBulkApplyVisibleResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_apply_visible_nodes_result:`, message);
    if (!uuidNavigatorOutputEl) return;

    // Reveal only if not minimized; while minimized, update text silently
    // (set below) and leave the collapsed strip untouched.
    revealUuidNavigatorOutputForAsyncStatus();

    if (!message.success) {
      uuidNavigatorOutputEl.textContent = `Bulk apply failed: ${message.error || 'Unknown error'}`;
      return;
    }

    if (message.job_id) {
      uuidNavigatorOutputEl.textContent = `Bulk apply queued: ${message.job_id}`;
      return;
    }

    uuidNavigatorOutputEl.textContent = message.message || 'Bulk apply request accepted.';
  }

  // @beacon[
  //   id=carto-widget@heartbeat-triage,
  //   slice_labels=ra-carto-jobs,nexus--explorer,
  //   kind=ast,
  //   comment=Compact neutral formatter for additive detached-worker heartbeat diagnostics. Missing legacy fields preserve the old row byte-for-byte; stale/missing/invalid text never replaces or escalates the authoritative job status.,
  // ]
  function formatCartoHeartbeatDiagnostic(job) {
    try {
      const heartbeat = job && job.heartbeat;
      if (!heartbeat || typeof heartbeat !== 'object' || heartbeat.applicable !== true) {
        return '';
      }
      const state = String(heartbeat.state || '').toLowerCase();
      const rawAge = Number(heartbeat.age_seconds);
      const age = Number.isFinite(rawAge) ? Math.max(0, rawAge) : null;
      const ageText = age == null
        ? ''
        : age < 0.1 ? '<0.1s' : age < 10 ? `${age.toFixed(1)}s` : `${Math.round(age)}s`;
      if (state === 'fresh') {
        return ageText ? `heartbeat ${ageText} ago` : 'heartbeat active';
      }
      if (state === 'stale') {
        return ageText ? `heartbeat stale (${ageText})` : 'heartbeat stale';
      }
      if (state === 'invalid') {
        return heartbeat.identity_mismatch
          ? 'heartbeat identity mismatch'
          : 'heartbeat invalid';
      }
      if (state === 'missing') return 'heartbeat unavailable';
      return '';
    } catch (e) {
      return '';
    }
  }

  // Render CARTO_REFRESH jobs into the UUID widget (best-effort)
  // @beacon[
  //   id=auto-beacon@handleCartoJobsResult-cjr1,
  //   role=function handleCartoJobsResult(message),
  //   slice_labels=ra-bulk-visible-apply,ra-carto-jobs,nexus--explorer,
  //   kind=ast,
  //   comment=CARTO jobs polling RESULT handler. Renders active CARTO_REFRESH + CARTO_BULK_APPLY jobs with authoritative status/progress plus compact additive heartbeat triage for detached workers. Heartbeat text is neutral diagnostics only and never replaces status, failure, cancellation, or lifecycle authority.,
  // ]
  function handleCartoJobsResult(message) {
    if (!cartoJobsEl) return;

    if (!message.success) {
      const failMsg = `Job listing failed: ${message.error || 'Unknown error'}`;
      cartoJobsEl.textContent = failMsg;
      lastRenderedCartoStatusLines = [failMsg];
      return;
    }

    const jobs = Array.isArray(message.jobs) ? message.jobs : [];
    // VISIBILITY POLICY (May 2026 expanded):
    //   - `completed` and `cancelled`: hide (these are the "clean exit" states).
    //   - `failed`: keep visible (red status persists until cleared).
    //   - `completed_with_warnings`: keep visible (yellow ⚠️ persists until cleared).
    // Both `failed` and `completed_with_warnings` are also exempt from the
    // server-side GC sweep, so they will persist on disk and remain renderable
    // here until the user manually cleans them up.
    const active = jobs.filter((j) => {
      if (!j || typeof j !== 'object') return false;
      const status = String(j.status || 'unknown').toLowerCase();
      return status !== 'completed' && status !== 'cancelled';
    });
    try { if (typeof GlimpseUI !== 'undefined') GlimpseUI.setJobsCount(active.length); } catch (e) { /* ignore */ }

    if (active.length === 0) {
      cartoJobsEl.textContent = 'No active CARTO jobs.';
      _ensureCartoLaunchFeedbackLine();
      lastRenderedCartoStatusLines = ['No active CARTO jobs.'];
      // Clear a stale bulk-apply acknowledgment left in the separate output
      // line. handleBulkApplyVisibleResult writes 'Bulk apply queued: <id>' to
      // uuidNavigatorOutputEl and never clears it, so once the job leaves the
      // (authoritative) carto_list_jobs poll, that line would otherwise stay
      // stuck on 'queued/proceeding' forever even though the job is done. Tie
      // its lifecycle to the empty job list. Only clear when it is actually the
      // stale bulk-apply message, so we never stomp other output content.
      if (
        uuidNavigatorOutputEl &&
        typeof uuidNavigatorOutputEl.textContent === 'string' &&
        uuidNavigatorOutputEl.textContent.startsWith('Bulk apply queued:')
      ) {
        uuidNavigatorOutputEl.textContent = 'Bulk apply complete.';
      }
      return;
    }

    cartoJobsEl.textContent = '';
    // Re-insert the transient launch-feedback line at the top so it survives
    // this repaint (the poll clears the container every second).
    _ensureCartoLaunchFeedbackLine();
    // Reset the copyable snapshot; we re-accumulate one line per active job as
    // we build each row below (from the SAME composed text shown on screen).
    lastRenderedCartoStatusLines = [];
    active.forEach((job) => {
      const mode = job.mode || 'file';
      const kind = String(job.kind || '');
      const rootUuid = job.root_uuid || '';
      const progress = job.progress || {};
      const total = progress.total_files || 0;
      const completed = progress.completed_files || 0;

      const phase = String(progress.current_phase || '');
      const nodesCreated = Number(progress.nodes_created || 0);
      const nodesUpdated = Number(progress.nodes_updated || 0);
      const nodesMoved = Number(progress.nodes_moved || 0);
      const nodesDeleted = Number(progress.nodes_deleted || 0);
      const currentFileUuid = String(progress.current_file || '');
      // Authoritative repo-relative path computed server-side by the CARTO
      // worker (DOM-independent). Preferred over the DOM walk below, which
      // only works when the file node happens to be rendered in the Workflowy
      // DOM (frequently NOT the case for the file being reconciled mid-F12+1).
      const currentFileRelpath = String(progress.current_file_relpath || '');

      // Try to resolve root name via DOM; fall back to UUID
      let label = rootUuid;
      if (rootUuid) {
        const el = document.querySelector(`div[projectid="${rootUuid}"]`);
        if (el) {
          const name = extractNodeName(el) || '';
          const prefix = kind === 'CARTO_BULK_APPLY'
            ? '🏷️'
            : mode === 'folder' ? '📂' : '📄';
          label = name ? `${prefix} ${name}` : `${prefix} ${rootUuid}`;
        }
      }

      const line = document.createElement('div');
      // WRAP rather than clip (Dan, Aug 2026): long CARTO status lines (big
      // phase / nodes:+~↻- / file=… tails) were truncated on the right with an
      // ellipsis, and since file=… is appended LAST it was exactly what fell
      // off the edge — losing the filename being processed. Let the line wrap
      // onto multiple rows so the whole status (including the filename) stays
      // visible.
      line.style.whiteSpace = 'normal';
      line.style.overflowWrap = 'anywhere';
      line.style.wordBreak = 'break-word';
      line.style.display = 'flex';
      line.style.alignItems = 'center';

      const status = String(job.status || 'unknown');
      let progressText = '';

      // Show X/Y whenever there is meaningful multi-file work; avoid noisy 1/1.
      if (total && total > 1) {
        progressText = ` (${completed}/${total})`;
      }

      // Extra progress info (phase + node counters) when available.
      //
      // ORDERING (Dan): the rendered tail is
      // `nodes:... | file=... | phase=... | heartbeat...` when every
      // diagnostic is present. `file=` is inserted at index 1 below.
      // The node COUNTERS stay FIRST, then the current file, then phase and
      // the neutral heartbeat diagnostic. The counters are the most volatile
      // numeric part, so pinning them left keeps the core progress readable.
      const extraBits = [];
      if (phase && phase !== 'refresh') {
        extraBits.push(`phase=${phase}`);
      }
      const heartbeatText = formatCartoHeartbeatDiagnostic(job);
      if (heartbeatText) {
        extraBits.push(heartbeatText);
      }

      // ALWAYS show the node counters, even when every value is 0 (Dan, July
      // 2026). An all-zero `nodes:+0 ~0 ↻0 -0` is a POSITIVE sanity-check that
      // the reconcile ran and found nothing to change (the idempotent steady
      // state) — far less ambiguous than the counters simply being absent
      // (which could read as 'not reported yet' rather than 'genuinely zero').
      // It also keeps the counters present as the stable left-anchor of the
      // tail on every line. Previously this was gated behind a
      // first-nonzero-change guard; that guard is intentionally removed.
      extraBits.unshift(`nodes:+${nodesCreated} ~${nodesUpdated} ↻${nodesMoved} -${nodesDeleted}`);

      // When server reports which file is being processed, show it (best-effort).
      //
      // PREFER the repo-root-RELATIVE path over the bare node name, and the
      // bare node name over the raw UUID. The server reports current_file as a
      // Workflowy UUID; rendering that UUID is nearly useless to the human
      // (they'd have to resolve it through the palette's UUID path command to learn which file it
      // is). resolveCartographerRelPathFromDom walks the file node's DOM
      // ancestor chain (Path:/Root: headers) and yields a human-meaningful
      // path: the repo-relative path (root prefix omitted) for a normally
      // mapped file, or just the basename for a standalone absolute-Path: file
      // node. Falls back to the node name, then the UUID, if the node isn't in
      // the DOM or carries no Cartographer header.
      if (currentFileUuid || currentFileRelpath) {
        let fileLabel = currentFileUuid || currentFileRelpath;
        if (currentFileRelpath) {
          // BEST: server-supplied repo-relative path. Authoritative and
          // DOM-independent — use it directly without touching the DOM.
          fileLabel = currentFileRelpath;
        } else {
          // Fallback chain (older worker JSON without current_file_relpath, or
          // a non-worker path): resolve from the DOM if the node is rendered,
          // else the node name, else the bare UUID.
          const el = document.querySelector(`div[projectid="${currentFileUuid}"]`);
          if (el) {
            let relPath = null;
            try {
              relPath = resolveCartographerRelPathFromDom(el);
            } catch (e) {
              relPath = null;
            }
            if (relPath) {
              fileLabel = relPath;
            } else {
              const name = extractNodeName(el) || '';
              fileLabel = name ? name : currentFileUuid;
            }
          }
        }
        // Insert `file=...` at index 1 — i.e. immediately AFTER the node
        // counters (which are unshifted to index 0), and BEFORE phase. Final
        // tail order: `nodes:... | file=... | phase=... | heartbeat...`.
        //
        // Why counters FIRST, file SECOND (Dan, July 2026 — reversed from the
        // earlier file-first layout): when an F12+1 whips through many files
        // quickly, the FILENAME changes every second and its LENGTH varies
        // wildly file-to-file, so anything to its right gets shoved around and
        // is impossible to track. The node counters, by contrast, have a
        // near-CONSTANT width (they only widen by one char at 9->10, 99->100,
        // etc.), so anchoring them on the LEFT gives the eye a stable position
        // to read the running +created ~updated ↻moved -deleted tallies even as
        // the filename to their right snaps around. In the slow single-file
        // case (a file that sits for minutes) this is equally fine. splice(1,0)
        // lands file just after the leading counters when present, or at the
        // front when there are none (all-zero counters).
        extraBits.splice(1, 0, `file=${fileLabel}`);
      }

      if (extraBits.length > 0) {
        progressText += ` | ${extraBits.join(' | ')}`;
      }

      // STATUS RENDERING (May 2026 expanded):
      //   - `failed` -> red
      //   - `completed_with_warnings` -> yellow/orange ⚠️ with warning count
      //   - everything else -> default
      const labelSpan = document.createElement('span');
      const statusLower = status.toLowerCase();
      let statusBadge = `[${status}]`;
      if (statusLower === 'completed_with_warnings') {
        const warnCount = Number(job.warning_count || 0);
        statusBadge = warnCount > 0
          ? `⚠️ [completed_with_warnings: ${warnCount}]`
          : '⚠️ [completed_with_warnings]';
      }
      labelSpan.textContent = `${statusBadge} ${label}${progressText}`;
      // Record the exact composed status text for the 'Copy status' button so a
      // click copies precisely what the widget shows (clean, from structured
      // data — no DOM scraping, no run-on text).
      lastRenderedCartoStatusLines.push(labelSpan.textContent);
      if (statusLower === 'failed') {
        labelSpan.style.color = '#f88';
      } else if (statusLower === 'completed_with_warnings') {
        labelSpan.style.color = '#fc6'; // yellow/orange for warnings
      }

      // WARNING MESSAGE HOVER (Dan, 2026). The status badge shows only a COUNT
      // (`⚠️ [completed_with_warnings: N]`); the actual warning MESSAGES now
      // ride along in job.warnings[] (the server's _scan_carto_job_files
      // forwards the structured list from the job JSON). Surface them on HOVER
      // via a native title tooltip — zero extra layout, no click target, works
      // across Chrome/Firefox/Electron — so the user can read what went wrong
      // (e.g. a per-beacon skip, or a duplicate-beacon-id repair) without a log
      // dive. We build the tooltip from each entry's human 'message' (falling
      // back to 'error'), one per line, capped for sanity. Also give the label
      // a help cursor + subtle dotted underline as an affordance that there is
      // more on hover. Applies whenever the job carries warnings (normally the
      // completed_with_warnings state, but harmless if warnings ever ride a
      // failed/other status too).
      try {
        const warns = Array.isArray(job.warnings) ? job.warnings : [];
        if (warns.length) {
          const TOOLTIP_CAP = 40; // don't build a monstrous title string
          const lines = [];
          for (let wi = 0; wi < warns.length && wi < TOOLTIP_CAP; wi++) {
            const w = warns[wi];
            let msg = '';
            if (w && typeof w === 'object') {
              msg = String(w.message || w.error || '').trim();
              // Prefix with the warning's OWN file, when present. Do not rely
              // on progress.current_file here: that is only a live "currently
              // processing" field and may refer to a different/last file in a
              // multi-file job. Warnings can span files, so file identity is
              // per-warning data.
              const wfile = String(w.file || w.source_path || '').trim();
              if (wfile && msg && !msg.includes(wfile)) msg = `${wfile}: ${msg}`;
              else if (wfile && !msg) msg = wfile;
              // Prefix with a short type tag when present, so a mixed list
              // (per-beacon skips + duplicate-id repairs) is scannable.
              const wtype = String(w.type || '').trim();
              if (wtype && msg) msg = `[${wtype}] ${msg}`;
              else if (wtype && !msg) msg = `[${wtype}]`;
            } else if (w != null) {
              msg = String(w).trim();
            }
            if (!msg) msg = '(warning with no message)';
            lines.push(`${wi + 1}. ${msg}`);
          }
          const hiddenCount = warns.length - Math.min(warns.length, TOOLTIP_CAP);
          if (hiddenCount > 0) {
            lines.push(`… and ${hiddenCount} more (see the job log for the full list).`);
          }
          const warnCountForTitle = Number(job.warning_count || warns.length) || warns.length;
          const header = warnCountForTitle === 1
            ? '⚠️ 1 warning:'
            : `⚠️ ${warnCountForTitle} warnings:`;
          labelSpan.title = `${header}\n${lines.join('\n')}`;
          // Affordance: this label has more to show on hover.
          labelSpan.style.cursor = 'help';
          labelSpan.style.textDecoration = 'underline dotted';
          labelSpan.style.textUnderlineOffset = '2px';
        }
      } catch (e) {
        // Never let tooltip wiring break the status render.
      }
      labelSpan.style.flex = '1';
      // Allow the status text to WRAP inside the flex row (paired with the
      // line-level wrap above) so a long phase/nodes/file= tail stays fully
      // visible instead of being clipped with an ellipsis.
      labelSpan.style.whiteSpace = 'normal';
      labelSpan.style.overflowWrap = 'anywhere';
      labelSpan.style.wordBreak = 'break-word';

      const canCancelStatus = status.toLowerCase();
      // Terminal states (no point in offering a CANCEL button):
      //   completed, cancelled, failed, completed_with_warnings
      const cancellable = (
        canCancelStatus !== 'completed'
        && canCancelStatus !== 'failed'
        && canCancelStatus !== 'cancelled'
        && canCancelStatus !== 'completed_with_warnings'
      );

      line.appendChild(labelSpan);

      // CLICK-TO-COPY the status line (Dan, Aug 2026). There is no clickable
      // pop-up to target: the warning "pop-up" is a NATIVE `title` tooltip
      // (see the WARNING MESSAGE HOVER block above), which the browser renders
      // and the page cannot put widgets inside. So the copy affordance lives
      // on the STATUS LINE itself — clicking anywhere on the row copies that
      // one job's composed status text PLUS its warning detail (if any) to the
      // clipboard. The hint is delivered through the SAME native title tooltip,
      // worded to steer people to click the line (not the tooltip/hint, which
      // aren't clickable) and to invite a suggestion.
      try {
        // Payload = the exact on-screen status text, plus the full warning
        // detail already assembled into labelSpan.title (when warnings exist),
        // so a click yields the genuinely useful blob rather than just the
        // badge. labelSpan.title holds the '⚠️ N warnings:\n1. …' block built
        // above; reuse it verbatim instead of re-deriving.
        const lineText = labelSpan.textContent || '';
        const warnDetail = (labelSpan.title || '').trim();
        const copyText = warnDetail ? `${lineText}\n${warnDetail}` : lineText;

        const HINT = 'Click this status line to copy it to the clipboard.';
        // Surface the click-to-copy HINT on hover. IMPORTANT: labelSpan has
        // flex:1 and fills nearly the whole row, so the element actually under
        // the cursor is almost always the labelSpan, NOT the line padding — a
        // `title` on the line alone would rarely show. So we put the HINT on
        // BOTH: the labelSpan (the common hover target) AND the line (the thin
        // padding/margin fallback). For a warnings job we PREPEND the hint
        // above the existing warning detail so both are honest in one tooltip;
        // for a normal job the tooltip is just the hint. (The labelSpan keeps
        // its warnings-only help cursor + dotted underline from the block
        // above; the pointer cursor below signals the click affordance.)
        const tooltip = warnDetail ? `${HINT}\n\n${warnDetail}` : HINT;
        labelSpan.title = tooltip;
        line.title = tooltip;
        line.style.cursor = 'pointer';
        labelSpan.style.cursor = 'pointer';

        const flashCopied = (ok) => {
          const prev = labelSpan.textContent;
          labelSpan.textContent = ok ? '✓ Copied status line' : 'Copy failed';
          setTimeout(() => { labelSpan.textContent = prev; }, 1000);
        };
        const doCopy = (event) => {
          // Never let a copy-click bubble into other row handlers, and never
          // fire when the CANCEL span was the target (it stopPropagation's
          // already, but guard anyway).
          if (event) event.stopPropagation();
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(copyText).then(
              () => flashCopied(true),
              () => fallbackCopy(copyText, flashCopied),
            );
          } else {
            fallbackCopy(copyText, flashCopied);
          }
        };
        line.addEventListener('click', doCopy);
      } catch (e) {
        // Never let click-to-copy wiring break the status render.
      }

      if (cancellable && window.ws && window.ws.readyState === WebSocket.OPEN) {
        const cancelSpan = document.createElement('span');
        cancelSpan.textContent = 'CANCEL';
        cancelSpan.style.marginLeft = '8px';
        cancelSpan.style.cursor = 'pointer';
        cancelSpan.style.color = '#f88';
        cancelSpan.style.flexShrink = '0';
        cancelSpan.title = 'Cancel this CARTO job';

        cancelSpan.addEventListener('click', (event) => {
          event.stopPropagation();
          try {
            window.ws.send(
              JSON.stringify({
                action: 'carto_cancel_job',
                job_id: job.job_id,
              }),
            );
          } catch (err) {
            console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_cancel_job send failed:`, err);
          }
        });

        line.appendChild(cancelSpan);
      }

      cartoJobsEl.appendChild(line);
    });
  }

  // Removed: timer-based scheduling (replaced with Ctrl-keyup check)

  // @carto-group id=client-group-7 label="Client group seven"

  // @beacon[
  //   id=auto-beacon@initializeUuidHoverHelper-n238,
  //   role=function initializeUuidHoverHelper(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  //   comment=Installs the pointer-relative F-key gestures and the numbered-popup key dispatch (slice Apply, F9, F10, F12 precedence unchanged); pairs each F12 digit's keydown with its keyup so one physical key is one press: the force row's two presses are real and a sub-menu never takes the opening key's release.,
  // ]
  function initializeUuidHoverHelper() {
    // Track cursor position on every mousemove
    document.addEventListener('mousemove', (event) => {
      lastMousePos = {x: event.clientX, y: event.clientY};
      hideUuidTooltip(); // Hide tooltip when cursor moves
    });

    // A physical F12 digit must act exactly once. The first 0 only arms the
    // force row and keeps f12PopupState open, so its paired keyup must not
    // count as the second, confirming press; likewise a sub-menu opened on
    // keydown must not take that same key's release. Held-key repeats never act.
    let f12ConsumedKeyDown = null;
    // When a numbered popup is open (F12 actions, F10 marker picker, F9
    // ambiguous-path picker, or the Slices drawer's Apply popover),
    // intercept its action keys on keydown so Workflowy's contenteditable does
    // not also type the digit into the node. For slice Apply this document_idle
    // branch is defense-in-depth: the authoritative ingress is the tiny MAIN-
    // world document_start early-keyboard-main.js, proven necessary after the
    // zero-event probe persisted with native title tooltips removed. F12
    // digits are consumed once across keydown/keyup (above).
    // @beacon[
    //   id=f12-popup@keydown-dispatch,
    //   slice_labels=f12-popup,nexus--explorer,
    //   kind=span,
    //   show_span=true,
    //   comment=Central document_idle capture-phase dispatcher for numbered extension popups: slice Apply first, then F9/F10/F12, digits swallowed so Workflowy never types them. For slice Apply this is a FALLBACK only: the primary path is the dialog's focused real 'Shortcut' text input (page-command layers like Vimium consume bare digits against a non-editable focus but step aside for editable controls). An F12 digit acts once per physical key (its keyup is consumed, held-key repeats ignored), so the force row needs two real presses.,
    // ]
    document.addEventListener('keydown', (event) => {
      // The Slices drawer's Apply popover publishes its state through the api's
      // setSliceApplyDialogState; this central branch shares the proven F12 popup
      // dispatch surface rather than installing per-dialog document listeners.
      if (sliceApplyDialogState) {
        const handled = sliceApplyDialogState.executeKey(event.key, 'keydown');
        if (handled) {
          event.preventDefault();
          event.stopPropagation();
          if (typeof event.stopImmediatePropagation === 'function') {
            event.stopImmediatePropagation();
          }
        }
        // While this modal popup is open, never route the same key into another
        // extension popup family. Unhandled keys remain available to Workflowy.
        return;
      }

      // F9 ambiguous-MD_PATH picker (duplicate same-named sibling headings).
      if (ambiguousMdPickerState) {
        if (event.key === 'Escape') {
          event.preventDefault();
          event.stopPropagation();
          if (typeof event.stopImmediatePropagation === 'function') {
            event.stopImmediatePropagation();
          }
          hideAmbiguousMdPickerPopup();
          return;
        }
        // Keys 1-9 select the first nine; 0 selects the tenth. Entries beyond
        // the tenth are click-only.
        if (/^[0-9]$/.test(event.key)) {
          const handled = executeAmbiguousMdPickerSelection(event.key);
          if (handled) {
            event.preventDefault();
            event.stopPropagation();
            if (typeof event.stopImmediatePropagation === 'function') {
              event.stopImmediatePropagation();
            }
          }
          return;
        }
        // Any other key while picker is open: ignore (do not fall through).
        return;
      }

      // Marker-tag picker popup (F10 with 2+ configured marker tags).
      if (markerPickerState) {
        if (event.key === 'Escape') {
          event.preventDefault();
          event.stopPropagation();
          if (typeof event.stopImmediatePropagation === 'function') {
            event.stopImmediatePropagation();
          }
          hideMarkerPickerPopup();
          return;
        }
        // Keys 1-9 select the first nine; 0 selects the tenth. Entries beyond
        // the tenth are click-only.
        if (/^[0-9]$/.test(event.key)) {
          const handled = executeMarkerPickerSelection(event.key);
          if (handled) {
            event.preventDefault();
            event.stopPropagation();
            if (typeof event.stopImmediatePropagation === 'function') {
              event.stopImmediatePropagation();
            }
          }
          return;
        }
        // Any other key while picker is open: ignore (do not fall through).
        return;
      }

      if (!f12PopupState) {
        return;
      }

      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (typeof event.stopImmediatePropagation === 'function') {
          event.stopImmediatePropagation();
        }
        hideF12ActionPopup();
        return;
      }

      if (/^[0-9]$/.test(event.key)) {
        f12ConsumedKeyDown = event.key;
        const handled = event.repeat || executeF12PopupAction(event.key);
        if (handled) {
          event.preventDefault();
          event.stopPropagation();
          if (typeof event.stopImmediatePropagation === 'function') {
            event.stopImmediatePropagation();
          }
        }
      }
    }, true);
    // @beacon-close[
    //   id=f12-popup@keydown-dispatch,
    // ]

    // F2, F3, F4, F8, F9, F10, F12, and slice-Apply-dialog KEYUP handlers.
    // The slice branch is a late fallback only; early-keyboard-main.js owns the
    // proven MAIN/document_start path. An F12 digit already handled on keydown
    // is consumed here first; F12 keyup otherwise stays the fallback for an
    // environment that never delivered the keydown.
    document.addEventListener('keyup', (event) => {
      if (f12ConsumedKeyDown !== null && event.key === f12ConsumedKeyDown) {
        f12ConsumedKeyDown = null;
        event.preventDefault();
        event.stopPropagation();
        if (typeof event.stopImmediatePropagation === 'function') {
          event.stopImmediatePropagation();
        }
        return;
      }
      // Slices drawer Apply popover — the keyup twin of the keydown
      // dispatcher branch (see the dual-leg note just above).
      if (sliceApplyDialogState) {
        const handled = sliceApplyDialogState.executeKey(event.key, 'keyup');
        if (handled) {
          event.preventDefault();
          event.stopPropagation();
          if (typeof event.stopImmediatePropagation === 'function') {
            event.stopImmediatePropagation();
          }
        }
        // Modal semantics: while the dialog is open, never fall through to the
        // F2/F3/... hotkey checks below. Unhandled keys still reach Workflowy
        // normally (no stopPropagation on the unhandled path).
        return;
      }

      if (f12PopupState) {
        if (event.key === 'Escape') {
          event.preventDefault();
          hideF12ActionPopup();
          return;
        }
        if (/^[0-9]$/.test(event.key)) {
          const handled = executeF12PopupAction(event.key);
          if (handled) {
            event.preventDefault();
            return;
          }
        }
      }

      // "The Rail": the command palette and the deck toggle (both rebindable).
      if (hotkeyConfig.command_palette && matchesHotkey(event, hotkeyConfig.command_palette)) {
        event.preventDefault();
        try { GlimpseUI.openPalette(); } catch (e) { /* ignore */ }
        return;
      }
      if (hotkeyConfig.toggle_deck && matchesHotkey(event, hotkeyConfig.toggle_deck)) {
        event.preventDefault();
        try { GlimpseUI.toggleDeck(); } catch (e) { /* ignore */ }
        return;
      }

      // UUID copy — verbose (all UUIDs in path). Default F2.
      if (matchesHotkey(event, hotkeyConfig.uuid_copy_verbose)) {
        event.preventDefault();
        
        if (!lastMousePos) {
          return;
        }
        
        const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const projectEl = el && el.closest('div[projectid]');
        
        if (projectEl) {
          copyUuidForElement(projectEl, true); // true = all UUIDs in path
        }
      }
      
      // UUID copy — compact (path, leaf UUID only). Default F3.
      if (matchesHotkey(event, hotkeyConfig.uuid_copy_compact)) {
        event.preventDefault();
        
        if (!lastMousePos) {
          return;
        }
        
        const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const projectEl = el && el.closest('div[projectid]');
        
        if (projectEl) {
          copyUuidForElement(projectEl, false); // false = leaf UUID only
        }
      }
      
      // UUID copy — bare UUID, nothing else. Default F4.
      if (matchesHotkey(event, hotkeyConfig.uuid_copy_bare)) {
        event.preventDefault();
        
        if (!lastMousePos) {
          return;
        }
        
        const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const projectEl = el && el.closest('div[projectid]');
        
        if (projectEl) {
          let uuid = projectEl.getAttribute('projectid');
          if (!uuid) return;
          
          // If virtual UUID, extract the real one
          if (uuid.startsWith('virtual_')) {
            const parts = uuid.split('_');
            if (parts.length >= 2) {
              uuid = parts[1]; // First UUID is the actual node
            }
          }
          
          // Copy to clipboard
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(uuid).catch(err => {
              fallbackCopy(uuid, () => {});
            });
          } else {
            fallbackCopy(uuid, () => {});
          }
          
          // Show simple tooltip with just the UUID
          const elTooltip = ensureUuidTooltipElement();
          const rect = projectEl.getBoundingClientRect();
          const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
          const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
          elTooltip.style.top = `${top}px`;
          elTooltip.style.left = `${left}px`;
          elTooltip.innerHTML = '';
          elTooltip.textContent = `${uuid}\n\n✓ Copied`;
          elTooltip.style.display = 'block';
          clearTimeout(elTooltip._hideTimer);
          elTooltip._hideTimer = setTimeout(() => {
            hideUuidTooltip();
          }, 10000);
        }
      }

      // @beacon[
      //   id=f8@keydown-handler,
      //   slice_labels=f12-popup,
      //   kind=span,
      //   comment=The F8 keypress entry point: when the configured expand_nexus_roots hotkey (default F8) fires, run the SERVER-DRIVEN expansion plan (runF8Expansion -> serialize visible tree -> f8_expansion_plan round-trip -> execute collapse/expand). Replaced the old client-side expandAllVisibleNexusRoots engine (July 2026): ALL slice policy now lives on the server (f8_slice_policy.py), the client is a thin realizer, and there is NO fallback. The keypress trigger for the whole F8 slice-policy engine; lives in the shared global keydown listener alongside the F9/F10/F12 branches.,
      // ]
      // Server-driven F8: compute the expansion plan on the server and execute
      // it. Default F8. No client-side policy, no fallback (see runF8Expansion).
      if (matchesHotkey(event, hotkeyConfig.expand_nexus_roots)) {
        event.preventDefault();
        runF8Expansion();
      }
      // @beacon-close[
      //   id=f8@keydown-handler,
      // ]

      // Toggle the configured marker tag on the hovered node. Default F10.
      if (matchesHotkey(event, hotkeyConfig.toggle_marker_tag)) {
        event.preventDefault();
        handleMarkerTagToggleHotkey();
      }

      // Open associated code file in WindSurf (beacon-aware). Default F9.
      // Uses beacon_line from MCP server response for precise navigation.
      if (matchesHotkey(event, hotkeyConfig.open_in_windsurf)) {
        event.preventDefault();

        if (!lastMousePos) {
          return;
        }

        const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const projectEl = el && el.closest('div[projectid]');

        if (!projectEl) {
          return;
        }

        const uuid = projectEl.getAttribute('projectid');
        if (!uuid) {
          return;
        }

        const name = extractNodeName(projectEl) || '';
        // Cold-SW race: wake/reconnect the (possibly evicted) MV3 service
        // worker rather than failing fast when the socket isn't OPEN. Only
        // surface the "unavailable" tooltip if the reconnect genuinely fails.
        (async () => {
          const ready = await ensureSocketReady(5000);
          const tooltip = ensureUuidTooltipElement();
          const rect = projectEl.getBoundingClientRect();
          const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
          const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
          tooltip.style.top = `${top}px`;
          tooltip.style.left = `${left}px`;
          if (!ready) {
            tooltip.textContent = 'GLIMPSE server unavailable (cannot open in WindSurf).';
            tooltip.style.display = 'block';
            clearTimeout(tooltip._hideTimer);
            tooltip._hideTimer = setTimeout(() => {
              hideUuidTooltip();
            }, 5000);
            return;
          }
          const payload = {
            action: 'open_node_in_windsurf',
            node_id: uuid,
            node_name: name,
          };
          ws.send(JSON.stringify(payload));

          // Immediate feedback while the server resolves the beacon/file/line.
          tooltip.textContent = 'Opening in WindSurf...';
          tooltip.style.display = 'block';
          clearTimeout(tooltip._hideTimer);
          tooltip._hideTimer = setTimeout(() => {
            hideUuidTooltip();
          }, 5000);
        })();
      }
      // @beacon-close[
      //   id=f9-handler@glimpse-ext,
      // ]

      // Cartographer refresh/update popup. Default Ctrl+F12 (Chrome
      // reserves bare F12 for DevTools so the default must be modified).
      // @beacon[
      //   id=f12-popup@keyup-open,
      //   slice_labels=f12-popup,
      //   kind=span,
      //   show_span=true,
      //   comment=The keyup branch matching hotkeyConfig.cartographer_popup (default Ctrl+F12) - the actual invocation that OPENS the F12 action popup. Resolves the node under the cursor (elementFromPoint -> closest div[projectid]), requires a live WebSocket, then calls showF12ActionPopup(projectEl) when F12_POPUP_ENABLED (else falls back to a direct dispatchF12RefreshAction). Bare F12 is reserved by Chrome for DevTools, hence the Ctrl+F12 default.,
      // ]
      if (matchesHotkey(event, hotkeyConfig.cartographer_popup)) {
        event.preventDefault();

        if (!lastMousePos) {
          return;
        }

        const el = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const projectEl = el && el.closest('div[projectid]');

        if (!projectEl) {
          return;
        }

        // The F12 popup is purely client-side (it renders a menu); it does NOT
        // itself need a live socket — the socket is only needed once the user
        // picks an action. So open it immediately. The cold-SW reconnect is
        // handled when an action is dispatched (dispatchF12RefreshAction
        // awaits ensureSocketReady, and the SW outbound queue buffers frames).
        if (F12_POPUP_ENABLED) {
          showF12ActionPopup(projectEl);
          return;
        }

        const uuid = projectEl.getAttribute('projectid');
        if (!uuid) {
          return;
        }

        const name = extractNodeName(projectEl) || '';
        const note = extractNodeNote(projectEl) || '';
        // Cold-SW race: instead of failing fast when the socket isn't OPEN,
        // wake/reconnect and only error if that genuinely fails.
        (async () => {
          const ready = await ensureSocketReady(5000);
          if (!ready) {
            const tooltip = ensureUuidTooltipElement();
            const rect = projectEl.getBoundingClientRect();
            const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 20;
            const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 16;
            tooltip.style.top = `${top}px`;
            tooltip.style.left = `${left}px`;
            tooltip.textContent = 'GLIMPSE server unavailable (cannot refresh node).';
            tooltip.style.display = 'block';
            clearTimeout(tooltip._hideTimer);
            tooltip._hideTimer = setTimeout(() => {
              hideUuidTooltip();
            }, 5000);
            return;
          }
          dispatchF12RefreshAction({
            projectEl,
            uuid,
            name,
            note,
            targetType: classifyF12Target(name, note),
          }, true);
        })();
      }
      // @beacon-close[
      //   id=f12-popup@keyup-open,
      // ]
    });

    document.addEventListener('mousedown', (event) => {
      if (!f12PopupEl || f12PopupEl.style.display !== 'block') {
        return;
      }
      if (event.target instanceof Node && f12PopupEl.contains(event.target)) {
        return;
      }
      hideF12ActionPopup();
    }, true);
  }

  // @beacon[
  //   id=auto-beacon@initializeMutationNotifications-twd1,
  //   role=function initializeMutationNotifications(),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  // ]
  function initializeMutationNotifications() {
    const pending = new Set();
    let debounceTimer = null;
    const DEBOUNCE_MS = 800;

    function scheduleNotify(uuid) {
      if (!uuid) return;
      pending.add(uuid);
      if (debounceTimer) clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        if (!ws || ws.readyState !== WebSocket.OPEN) {
          pending.clear();
          return;
        }
        const ids = Array.from(pending);
        pending.clear();

        // Build a richer payload so the MCP server (and its stderr logs) can
        // include both the UUID and the current node name.
        const nodes = ids.map((id) => {
          const el = document.querySelector(`div[projectid="${id}"]`);
          const name = el ? extractNodeName(el) : null;
          return { id, name };
        });

        console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] notify_node_mutated (batch):`, nodes);
        ws.send(JSON.stringify({
          action: 'notify_node_mutated',
          node_ids: ids,
          nodes: nodes,
          reason: 'dom_edit'
        }));
      }, DEBOUNCE_MS);
    }

    document.addEventListener('input', (event) => {
      const target = event.target;
      if (!(target instanceof HTMLElement)) return;
      if (!target.matches('div.content[contenteditable="true"]')) return;

      const projectEl = target.closest('div[projectid]');
      if (!projectEl) return;
      const uuid = projectEl.getAttribute('projectid');
      scheduleNotify(uuid);
    }, true);

    // NOTE:
    // We intentionally do NOT send additional notifications on 'blur' events.
    // The debounced 'input' handler above is sufficient to catch name/note
    // edits, and the MutationObserver below handles structural changes
    // (moves/creates/deletes). A separate blur-based notifier caused noisy
    // duplicate "dirty" logs without adding meaningful signal.

    // Observe structural changes to .children containers for moves/creates/deletes
    try {
      const observer = new MutationObserver((mutations) => {
        const collapseToggled = new Set(); // projectid strings
        const touchedParents = new Set();  // projectid strings

        // Pass 1: track project nodes whose 'collapsed' class flipped in this batch
        for (const m of mutations) {
          if (m.type !== 'attributes') continue;
          if (m.attributeName !== 'class') continue;
          const target = m.target;
          if (!(target instanceof HTMLElement)) continue;
          if (!target.matches('div[projectid]')) continue;

          const oldClass = m.oldValue || '';
          const hadCollapsed = oldClass.includes('collapsed');
          const hasCollapsed = target.classList.contains('collapsed');
          if (hadCollapsed !== hasCollapsed) {
            const pid = target.getAttribute('projectid');
            if (pid) collapseToggled.add(pid);
          }
        }

        // Pass 2: for .children childList changes, ignore those associated with collapse/expand
        for (const m of mutations) {
          if (m.type !== 'childList') continue;
          const target = m.target;
          if (!(target instanceof HTMLElement)) continue;
          if (!target.matches('div.children')) continue;

          const projectEl = target.closest('div[projectid]');
          if (!projectEl) continue;
          const pid = projectEl.getAttribute('projectid');
          if (!pid) continue;

          // If this parent just toggled collapsed in this batch, treat as UI-only change
          if (collapseToggled.has(pid)) continue;

          // Only treat as structural change if real node children were added/removed
          const changedNode = [...m.addedNodes, ...m.removedNodes].some(
            n => n instanceof HTMLElement && n.matches('div[projectid]')
          );
          if (!changedNode) continue;

          touchedParents.add(pid);
        }

        for (const pid of touchedParents) {
          scheduleNotify(pid);
        }
      });

      observer.observe(document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ['class'],
        attributeOldValue: true
      });
    } catch (err) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] MutationObserver init failed:`, err);
    }
  }

  // ---------------------------------------------------------------------
  // Markdown Preview popup (Dan, May 2026)
  //
  // Floating overlay that renders the currently-focused Workflowy node's
  // NOTE as rendered Markdown, positioned above or below the node based on
  // available viewport space. (Legacy: the deck's Reader is the document view
  // now; the Reader's open action still calls hideMarkdownPreview first.)
  //
  // Selection model: a single click/focusin listener watches for events
  // whose target lies inside a div[projectid]. When the toggle is ON and
  // the event target is inside the node's NAME (not its NOTE), the popup
  // shows the node's NOTE rendered via marked.parse(). When the event
  // target is inside the node's NOTE area, the popup is hidden (Workflowy
  // expands the note natively in that case, so the popup is redundant).
  // Clicks outside any Workflowy node also hide the popup.
  // ---------------------------------------------------------------------
  // @beacon[
  //   id=glimpse-md-preview@module,
  //   role=markdown-preview-popup,
  //   slice_labels=nexus--md-preview,
  //   kind=span,
  //   show_span=false,
  //   comment=Markdown preview popup module: toggle state, popup element, position logic, click/focus listener,
  // ]

  let markdownPreviewEnabled = false;
  let mdPreviewPopupEl = null;
  let mdPreviewLastNodeUuid = null;

  // ── Docked split-panel state (Dan, June 2026) ───────────────────────────
  // When extensionSettings.md_preview_docked is true, the MD preview renders
  // into a full-viewport-height panel pinned to the right edge instead of the
  // floating popup. The panel is split vertically into a flat node LIST (top)
  // and the rendered Markdown for the selected row (bottom).
  let dockedPanelEl = null;        // outer docked container
  let dockedListEl = null;         // top region: flat indented node list
  let dockedRenderEl = null;       // bottom region: rendered markdown
  let dockedWarnEl = null;         // yellow not-scrolled-to-bottom warning bar
  let dockedStatusFooterEl = null; // fine-print italic footer state line
  let dockedRootUuid = null;       // UUID the panel is currently rooted at
  // Set by ensureDockedMarkdownPanel to its refreshSortWidgetUi closure so the
  // settings-broadcast path (adoptExtensionSettings) can re-sync the sort
  // widget's button highlight + direction glyph when md_preview_sort_* changes
  // in another tab / the options page. No-op until the panel is built.
  let dockedSortWidgetRefresh = null;
  // Set by ensureDockedMarkdownPanel to a closure that re-syncs the ribbon's
  // headings-only toggle label + the `since` field value + the `since` mode-
  // hint/validity label from the persisted settings. Called on the settings
  // broadcast (adoptExtensionSettings) so an options-page / sibling-tab change
  // to md_preview_headings_only / md_preview_since reflects live, exactly like
  // dockedSortWidgetRefresh does for the sort widget. No-op until built.
  let dockedSinceHeadingsRefresh = null;
  // ── FIX 1 (Dan, this session — DOM-mode sort/since Freeze-gating) ────────
  // Chronological sort + the `since` recent-tail filter are only COHERENT when
  // the render has a stable, chronologically-meaningful shape behind it:
  //   • SLICE mode — a cache projection; frozen by construction; sort/since
  //     legitimately work (they always have).
  //   • FROZEN DOM mode — the visible tree is captured at freeze time into a
  //     stable snapshot; sorting/windowing THAT captured tree is well-defined.
  //   • UNFROZEN DOM mode — the dock merely MIRRORS the live, virtualized
  //     Workflowy DOM, which has NO chronological order. A chronological sort
  //     there produces the top-list/bottom-pane MISMATCH (symptom #3): the
  //     server sorts the bottom pane but the top tree-view stays the
  //     document-order DOM walk. Dan's ruling (this session): sort is
  //     ABSOLUTELY NOT allowed unfrozen. `since` (a date/tail filter) rides the
  //     same gate for the same reason. headings-only is EXEMPT — it is a pure
  //     projection (drop note bodies), not a reordering, so it works fine on
  //     document order and stays enabled unfrozen.
  // Returns true iff a chronological sort / `since` is permitted right now.
  const sortSinceAllowedNow = () =>
    (dockedRenderSource === 'slice') || !!dockedFrozen;
  // FIX 1 companion: force the per-tab sort back to 'none' and clear `since`
  // whenever we are (or have just become) an unfrozen DOM view, so a sort/
  // since left over from a prior frozen/slice session does NOT silently ride
  // into an unfrozen DOM render (which would re-create the top/bottom
  // mismatch). headings-only is left untouched (it stays enabled unfrozen).
  // Repaints both ribbon widgets so their reset + disabled state shows.
  const resetSortSinceForUnfrozenDom = () => {
    if (sortSinceAllowedNow()) return;  // frozen / slice: leave the knobs be
    const patch = {};
    if (getMdPreviewSortBy() !== 'none') patch.sort_by = 'none';
    if (getMdPreviewSince()) patch.since = null;
    if (Object.keys(patch).length) setTabModalState(patch);
    try { if (typeof dockedSortWidgetRefresh === 'function') dockedSortWidgetRefresh(); } catch (e) { /* ignore */ }
    try { if (typeof dockedSinceHeadingsRefresh === 'function') dockedSinceHeadingsRefresh(); } catch (e) { /* ignore */ }
  };
  // Set by ensureDockedMarkdownPanel to a closure that repaints the fine-print
  // italic footer STATUS line (render provenance + slice group + sort +
  // headings-only + since). Called after every render/refresh and on settings
  // change so the footer always mirrors the pipeline's actual state (and makes
  // any internal desync visible rather than silent). No-op until built.
  let dockedStatusFooterRefresh = null;
  let dockedListRows = [];         // [{ uuid, depth, text, el }] for the flat list
  let dockedSelectedIndex = -1;    // currently-selected row in the flat list
  // PHASE 1 MULTI-SELECT (ap:MULTISEL). A SET of selected row INDICES for the
  // docked tree-view. Plain click = single-select (this set is cleared to the
  // one clicked index, byte-for-byte the pre-multi-select behavior -- the
  // regression anchor). Ctrl/Cmd-click = toggle a row in/out. Shift-click =
  // contiguous range from the anchor to the clicked row (current render order).
  // When size > 1 the bottom pane renders the MINIMAL COVERING SUBTREE over the
  // selected rows (a full-document render_slice_modal carrying a mode='rows'
  // focus); when size <= 1 the existing single-row path runs unchanged.
  // dockedSelectedIndex remains the PRIMARY/active row (the marching cursor for
  // arrow-key nav + the shift-range anchor origin); the set is the full
  // selection. Slice-mode only (cache-sourced rows carry the occurrence-exact
  // triple the server needs); a DOM/frozen render leaves it a single index.
  let dockedSelectedIndices = new Set();  // multi-select row indices (slice mode)
  let dockedMultiAnchorIndex = -1;        // shift-range anchor origin
  // PAGE-LOAD SESSION FLAG (Dan, 2026-06-22): false until the user makes a
  // GENUINE node selection (a real click/focusin on a Workflowy node, routed
  // through handleSelectionEvent -> showDockedMarkdownPanel). This module-level
  // `let` is initialized exactly ONCE per page load (the main-world content
  // script runs once per document), so it cleanly means "no node has been
  // actively selected since this page loaded." While false, the dock must NOT
  // auto-root at a FALLBACK node (resolveCurrentPreviewNode returns the
  // document.activeElement / zoomed root, which on a fresh load is the
  // top-level 'Home' node — one level above the user's actual zoom). Auto-
  // rooting there showed 'Home' as the modal root and raised a spurious
  // 'cannot match root UUID' warning even though nothing was wrong. Instead we
  // show an empty-state prompt until a real selection arrives.
  let userHasSelectedAModalNode = false;

  // ── Freeze mode (Dan, June 2026) ──────────────────────────────────
  // When frozen, the panel STOPS tracking the Workflowy tree entirely: it no
  // longer re-roots on outside node clicks, and each row's rendered Markdown
  // is served from an in-memory snapshot taken at freeze time — NOT a fresh DOM
  // walk. This lets the user collapse/scroll/edit freely in Workflowy (even
  // away from the bottom, even collapsing the whole tree) while still browsing
  // the captured pseudo-file in the panel. Unfreezing resumes live tracking.
  let dockedFrozen = false;
  // uuid -> { mode, name, text/truncated | note } snapshot of the SERVER-
  // composed Markdown per row, captured at freeze time so frozen row
  // navigation renders from memory (see buildFrozenSnapshot).
  let dockedFrozenRenderCache = null;
  // ── Render PROVENANCE (Dan, July 2026 — Apply-slice state machine) ────────
  // The dock renders from one of two SOURCES, and this flag is the single
  // source of truth for which:
  //   'dom'   — the live (virtualized) Workflowy DOM, rooted at dockedRootUuid.
  //             Refresh re-walks the DOM from that root; live bullet clicks
  //             re-root (unless frozen); freeze snapshots the current view.
  //   'slice' — a server CACHE projection of an Apply-slice group. Inherently
  //             frozen by construction (there is no live DOM behind it). Live
  //             Workflowy clicks/scrolls/edits do NOT disturb it (that is the
  //             whole point: curate against a stable slice). Refresh RE-APPLIES
  //             the same slice from the current nodes cache + group config.
  // TRANSITION DISCIPLINE (keep write sites minimal — only these three):
  //   • displaySliceInDock (APPLY)      -> 'slice' (+ capture dockedSliceContext)
  //   • toggleDockFreeze UNFREEZE       -> 'dom'  (+ clear dockedSliceContext);
  //     leaves the rendered content on screen (no immediate re-render).
  //   • destroyDockedMarkdownPanelState -> 'dom'  (full teardown / page reset).
  // A live Workflowy bullet click NEVER implicitly leaves slice mode: slice is
  // frozen, and showDockedMarkdownPanel already returns early while frozen, so
  // the dangerous 'stale group_id drives the wrong root' transition is designed
  // OUT rather than guarded against. Unfreeze is the deliberate slice exit.
  let dockedRenderSource = 'dom';   // 'dom' | 'slice'
  // When dockedRenderSource === 'slice': { group_id, group_name } captured at
  // APPLY time so a SLICE-mode Refresh can re-fire the exact same slice render
  // (re-projected from the CURRENT nodes cache + the group's live config + the
  // dock's current sort). Null in DOM mode.
  let dockedSliceContext = null;
  // ── SERVER-RENDER state (Dan, July 2026 — modal centralization) ──────────
  // The docked modal now composes its Markdown on the SERVER (the canonical,
  // zoom-proof Python composer). dockedServerRenderCache holds the
  // below-threshold all-rows snapshot ({uuid -> {markdown, truncated}})
  // fetched once per root-set/refresh; row clicks are then instant cache
  // lookups. dockedServerRenderMode records which strategy is active for the
  // current root: 'snapshot' (cache populated), 'single' (above threshold ->
  // one server round trip per selection), or 'local' (cold socket / server
  // unavailable -> renderDockedSelectionLocal paints a clear error; there is
  // no in-browser renderer to fall back to).
  let dockedServerRenderCache = null;   // Map<uuid, {markdown, truncated}> | null
  let dockedServerRenderMode = 'local'; // 'snapshot' | 'single' | 'local'
  // TIMESTAMP-SORT TREE-VIEW ROWS (Dan, 2026): when a sort (created/modified)
  // is active, the SERVER returns the ordered flat row list derived from the
  // SAME reordered tree it renders the bottom half from. We render the top-half
  // list from THESE rows instead of the DOM walk, because a DOM walk is in
  // document order and cannot reproduce the sorted doc (the trie-merge re-emits
  // straddled ancestors). null when unsorted / cold socket / no rows returned
  // -> the list falls back to the DOM walk verbatim (default path unchanged).
  // Server rows carry {uuid, depth, name}; the per-row icon kind + has-hidden-
  // children halo are re-derived from the LIVE DOM keyed by uuid (child
  // visibility is a DOM concern), so the server need not compute them.
  let dockedServerRows = null;          // Array<{uuid, depth, name, ancestor_path, occurrence}> | null
  // How dockedServerRenderCache is keyed: 'uuid' (unsorted DOM -- uuid unique)
  // or 'row' (sorted DOM -- keyed by the (uuid, ancestor_path, occurrence)
  // row-identity triple via sliceRowKey, because the trie-merge re-emits a
  // straddled ancestor's uuid in multiple rows). Set from the snapshot reply.
  let dockedServerRenderKeyedBy = 'uuid';
  let dockedServerCacheStale = false;   // server reported DOM/cache divergence
  let dockedServerRootMatched = true;   // server matched the modal root in cache
  // `since` validation feedback from the LAST render reply (Dan, 2026). When
  // the server REFUSES a render because of an invalid `since` combination it
  // replies success:false + a since_error code (for example
  // curated_requires_slice / since_parse_failed) + a human error string. We
  // stash the message here so applyDockedServerWarning paints the YELLOW bar
  // (highest priority -- the render was refused, so this supersedes the
  // staleness/root warnings) and the user learns the allowed combinations by
  // doing. Cleared to '' on any successful render reply. Empty-window (a
  // VALID answer, success:true) is tracked separately (dockedSinceEmptyWindow)
  // and shown as an informational note, NOT an error.
  let dockedServerSinceError = '';
  let dockedSinceEmptyWindow = false;
  // ISSUE-2 GUARD (Dan, 2026-06-22): the uuid of the row for which the bottom
  // render pane currently holds GOOD (successfully-composed) content. Set by
  // applyDockedServerMarkdown on success; CLEARED at every selection change /
  // root re-set (in setDockedSelection / prepareDockedServerRender) so the
  // leave-previous-content-to-avoid-a-flash window does NOT count as good
  // content for the NEW row. A late / timed-out / null server reply for the
  // row we are ALREADY viewing must NOT wipe a good render with the server-
  // unavailable error; but a genuinely new selection (or a Refresh) with a
  // down socket SHOULD show the error. Keying on do-we-already-have-good-
  // content-for-THIS-selection gives us exactly that: spontaneous wipes are
  // suppressed, real cold-socket renders of content we do not yet have still
  // surface the message.
  let dockedRenderedGoodUuid = null;
  // TRANSPORT/RENDER SEAM FIX (Opus 4.8 + Dan, 2026): does the render pane
  // currently hold ANY good rendered content? Set true by
  // applyDockedServerMarkdown on a successful paint; reset false ONLY when the
  // pane is deliberately cleared (empty-state). This — NOT the fragile per-uuid
  // dockedRenderedGoodUuid stamp — is what renderDockedSelectionLocal consults
  // to decide whether a transport failure may paint 'unavailable' (cold start
  // only) or must be a silent no-op (last-known-good is sacred). See the long
  // comment atop renderDockedSelectionLocal.
  let dockedPaneHasGoodContent = false;
  // STEP-2 ARCHITECTURE FIX (Dan, 2026-06-22): a monotonic RENDER GENERATION.
  // The modal fires async server-render round trips; replies can arrive LATE
  // and OUT OF ORDER (a slow reply for an old selection landing after the user
  // moved on, or after a re-prep). The old guard keyed on dockedSelectedIndex,
  // which is fragile (same index after a re-prep; snapshot path had no guard;
  // a stale SUCCESS reply still clobbered the pane because only the FAILURE
  // paint was guarded). The fix: bump dockedRenderGeneration whenever a new
  // render intent begins (selection change, root re-set, refresh). Each
  // request captures the generation it was fired under; when its reply lands,
  // it acts ONLY if its captured generation still equals the current one.
  // This discards EVERY stale reply (success, failure, null, timeout) with one
  // rule, so a late reply can never clobber a newer view, and a stale failure
  // can never paint 'server unavailable' over a current good render.
  //
  // @beacon[
  //   id=md-dock@render-generation-counter,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=THE single monotonic RENDER-GENERATION counter for the docked modal -- the keystone of the dock's async-render supersession model. A new render INTENT (a genuine selection change in setDockedSelection, a root-set/Refresh in prepareDockedServerRender, and -- as of the async dock-render-task refactor -- a slice APPLY/PUSH via displaySliceInDock) claims a fresh generation by ++dockedRenderGeneration; each async request captures the value it was fired under and acts ONLY if it still equals the current one at reply/paint time, so EVERY stale reply (success, failure, null, timeout) is dropped by ONE rule and a superseded render can never clobber a newer view. ONE shared clock governs BOTH the DOM-render path and the slice/push paint path (most-recent intent wins the paint chokepoint, independent of which async render finishes first). Historically unbeaconed, which hid it from the f8-expand/md-preview slice and led an architecture session to propose a NEW counter instead of extending this one; beaconed now so the next agent to touch async-render correctness sees it. NOTE: a bare top-level `let` is not symbol-addressable via read_text_snippet_by_symbol, so this block is also the read handle for the counter.,
  // ]
  let dockedRenderGeneration = 0;
  // Request_id correlation for the modal render WS round trip. FIRST
  // client-initiated request_id in the system; rides the same generic
  // request_id rail GLIMPSE uses (server echoes it; broker routes the reply
  // back to ONLY this tab). pendingModalRenders maps request_id -> {resolve,timer}.
  const pendingModalRenders = new Map();
  let modalRenderReqCounter = 0;
  // Above-threshold ('single') mode reuses one serialized visible tree across
  // per-selection renders (and across the frozen session) so we don't re-walk
  // the DOM on every row click. Captured by prepareDockedServerRender.
  let dockedServerSingleTree = null;       // { root, children } | null
  let dockedServerSingleRootUuid = '';
  // BELOW-THRESHOLD SNAPSHOT INPUT TREE (Dan + audit, render_spec="modal"
  // DOM-frozen mod #2). The below-threshold path builds an all-rows snapshot
  // MAP from the tree it serialized AT PREPARE TIME; if a later freeze
  // re-serialized the CURRENT live DOM as its retained tree, a render_spec=
  // "modal" read could compose from a tree that is NOT the one that produced
  // the snapshot map (violating 'compose from the tree the render path uses').
  // So we STASH the exact snapshot INPUT tree here at prepare time, and freeze
  // retains THIS (never a fresh serialize) -- see frozenDomCapturedTree().
  let dockedServerSnapshotTree = null;     // { root, children } serialized for the snapshot | null
  let dockedServerSnapshotRootUuid = '';   // that tree's root uuid
  // ── FIX 2 (Dan, this session — FROZEN-DOM-SINGLE mode) ─────────────────
  // A real state, NOT merely 'skip the freeze snapshot'. When we freeze an
  // ABOVE-THRESHOLD DOM view, pre-rendering ALL rows into a snapshot is what
  // hangs 10-15s+ and then times out into per-row 'server unavailable'
  // (symptoms #4/#5). Instead we CAPTURE the visible tree at freeze time into
  // dockedFrozenSingleTree and route each frozen row click through the EXISTING
  // single-render path against that STABLE captured tree (one ~0.5s render per
  // clicked row; DOM mutation after freeze is irrelevant because the tree is
  // cached). dockedFrozenSingleActive gates the new branch in
  // renderDockedMarkdownForSelection; it is set ONLY for the large-DOM freeze
  // and cleared on unfreeze / any re-prepare. The captured tree is an
  // EPHEMERAL client input (NOT a durable server-side scope like a slice), so
  // it deliberately stays OUT of the RenderProjectionSpec system.
  let dockedFrozenSingleActive = false;    // true iff frozen + DOM + above-threshold
  let dockedFrozenSingleTree = null;       // { root, children } captured at freeze | null
  let dockedFrozenSingleRootUuid = '';     // the captured tree's root uuid
  // FROZEN-DOM-SINGLE + sorted: the server-supplied ordered rows for the
  // captured tree (from a cheap ROWS-ONLY server response). Drives the sorted
  // top-half list so the frozen sort's top list matches the bottom pane and
  // each row click can send its (uuid, ancestor_path, occurrence) triple.
  // null when unsorted (the frozen list is then the plain captured-tree walk).
  let dockedFrozenSingleRows = null;       // Array<{uuid, depth, name, ancestor_path, occurrence}> | null
  let dockedFreezeBtnEl = null;    // ribbon freeze toggle button (label updates)
  // SCOPED LIGHTNING ROD (ap:LRSCOPE): a closure the ribbon publishes so
  // applyFreezeUi can re-sync the [Scoped|Global] toggle's enabled/label state
  // on every freeze/unfreeze (Scoped is only available while the dock is
  // frozen). null until the lightning ribbon row is built.
  let dockedLightningScopedRefresh = null;
  // Module-level mirror of the Lightning row's [Title|Title+Body] toggle
  // (lightningBoxScope closure inside ensureDockedMarkdownPanel). Exposed so
  // triggerDynamicSliceGroup can read the current match_scope at submit time
  // without reaching into the panel's closure.
  let _lightningBoxScope = 'name';
  let dockedFreezeNoteEl = null;   // small note shown under the ribbon when frozen
  let dockedCharCountEl = null;    // ribbon (far left): size of bottom render, in KB
  let dockedLeafCountEl = null;    // ribbon: 'bottom N' leaf count from the selected row down (Feature 1; [ap:TVIIBN] 4d(a) renamed from 'last N' -- the ribbon means the POSITIONAL tail, which is now spelled 'bottom N')
  let dockedCopyIdBtnEl = null;    // ribbon: 'Copy ID' toggle button (label reflects on/off)
  // The ribbon's 🏷️ Tags… button refresher closure (null until the panel is
  // built). Called from the three repainting chokepoints (updateDockRowMarkers,
  // setDockedSelection, applyFreezeUi) so the button's enabled/disabled state
  // tracks the current selection + provenance without any new state polling.
  let dockedTagMutationBtnRefresh = null;
  let dockedTagMutationBtnEl = null;   // ribbon: '🏷️ Tags…' button (batch tag mutation)
  // IN-MEMORY toggle (deliberately NOT persisted to extension settings, per
  // Dan): when ON, clicking/arrowing a tree-view row ALSO copies that node's
  // Workflowy search string `id:<uuid>` to the clipboard (in ADDITION to the
  // row's normal render behavior, which is left completely unchanged). Pasting
  // that string into Workflowy's search box reveals the node -- an
  // (undocumented) Workflowy feature. Resets to OFF on every page load.
  let dockedCopyIdMode = false;
  // The exact text currently shown in the bottom render region, as its SOURCE
  // (Markdown source for md content, or the plain note text for the non-md
  // fallback) — NOT the rendered HTML. This is what the char-count label
  // measures and what the 'Copy MD' button writes to the clipboard, so the
  // copy is faithful Markdown rather than HTML-stripped text. Kept in sync by
  // setDockedRenderedSource(), called from every branch of
  // renderDockedMarkdownForSelection.
  let dockedRenderedSource = '';

  // Single source of truth for the Markdown emoji (📘 BOOKS / closed book)
  // used wherever the dock indicates a Markdown FILE node, the flat-list
  // Markdown-file icon, or a MARKDOWN reset-sentinel H1. Keep all usages
  // routed through this constant so the glyph stays consistent codebase-wide.
  const MARKDOWN_EMOJI = '\uD83D\uDCD8';

  // Is the docked panel currently visible on screen?
  // @beacon[
  //   id=auto-beacon@__lambdao_1.isDockedPanelShown-2cw7,
  //   role=__lambdao_1.isDockedPanelShown,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function isDockedPanelShown() {
    return !!(dockedPanelEl && dockedPanelEl.style.display !== 'none');
  }

  // ───────────────────────────────────────────────────────────────────────
  // Modal keepalive — directly attacks the cold-SW correlation.
  //
  // The docked Markdown modal invites long idle READING with zero Workflowy
  // mutations and zero socket traffic. That idle lets Chrome evict the MV3
  // service worker (which owns the only real WebSocket), so the next F12/F9
  // had to pay a cold reconnect (the symptom this whole change addresses).
  // While the dock is VISIBLE we send a lightweight app-level ping every
  // ~12s — below the ~30s MV3 idle-eviction threshold — so the SW stays warm
  // and the socket stays live for the entire reading session. The broker
  // answers {action:'ping'} with {action:'pong'} directly (see broker
  // _handle_connection), so this is the canonical liveness exercise; it also
  // keeps the SW's own 30s keepalive alarm honest. A no-op when the dock is
  // hidden, so there is zero cost outside modal sessions.
  //
  // Implemented as ONE always-on poller (rather than hooking every dock
  // show/hide entry point) because the dock has several lifecycle paths
  // (full hide, visual-only hide, preserved re-show, fresh show); a single
  // visibility-gated timer is robust against all of them.
  // ───────────────────────────────────────────────────────────────────────
  // @beacon[
  //   id=glimpse-ext@modal-keepalive,
  //   slice_labels=nexus--broker,nexus--md-preview,
  //   kind=ast,
  //   comment=While the docked Markdown modal is visible, ping the broker every ~12s so the MV3 service worker never idle-evicts during long modal reads (belt-and-suspenders for the cold-SW race),
  // ]
  let modalKeepaliveInterval = null;
  const MODAL_KEEPALIVE_MS = 12000; // < ~30s MV3 idle-eviction threshold
  function startModalKeepalive() {
    if (modalKeepaliveInterval) return;
    modalKeepaliveInterval = setInterval(() => {
      try {
        if (!isDockedPanelShown()) return;
        if (ws && ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ action: 'ping', source: 'glimpse-modal-keepalive' }));
        } else {
          // Socket already cold while the modal is open — nudge a reconnect so
          // the link is warm before the user's next F12/F9.
          try { connectWebSocket(); } catch (e) { /* reconnect loop will retry */ }
        }
      } catch (e) {
        // Best-effort; never let the keepalive throw out of the interval.
      }
    }, MODAL_KEEPALIVE_MS);
  }

  // Persist a single MD-preview-related extension setting to chrome.storage
  // (via the SW bridge) AND update the in-memory copy immediately so the UI
  // reacts on the very next render without waiting for the broadcast echo.
  // Mirrors the write path the options page uses; key lives alongside the
  // other extension_settings keys (md_preview_width_px, etc.).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.persistMdPreviewSetting-827x,
  //   role=__lambdao_1.persistMdPreviewSetting,
  //   slice_labels=nexus--md-preview,nexus--config,
  //   kind=ast,
  // ]
  function persistMdPreviewSetting(key, value) {
    if (!extensionSettings || typeof extensionSettings !== 'object') {
      extensionSettings = {};
    }
    extensionSettings[key] = value;
    try {
      window.postMessage(
        {
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'set_extension_setting',
          payload: { key: key, value: value },
        },
        '*'
      );
    } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] persistMdPreviewSetting failed:`, e);
    }
  }

  // ---------------------------------------------------------------------------
  // F8 expand-GROUP persistence (Dan, July 2026)
  //
  // The Slices drawer (glimpse-ui-drawers.js) hosts the group editor. Every
  // edit writes the WHOLE expand_groups array + active_group id through
  // persistExpandGroups and updates the in-memory copy immediately so F8 reacts
  // on the very next press without waiting for the broadcast echo.
  // ---------------------------------------------------------------------------
  // ── Saved Tabs (Tier-0, Dan 2026-09) ─────────────────────────────────
  // Tabs drawer status line (the setSavedTabsStatus single writer) + the
  // shared export-popup / import-dialog Esc handler (the two share ONE popup
  // slot: 'glimpse-saved-tabs-popup' / 'glimpse-saved-tabs-backdrop').
  let savedTabsStatusEl = null;
  let savedTabsPopupEscHandler = null;
  // The Tier-2 DRIVE console session (unit T2B, spec [ap:7S217K] §9): set by
  // openSavedTabsDriveConsole on an accepted saved_tabs_drive_request, painted
  // by handleSavedTabsDriveProgress (the ONE progress branch), cleared at the
  // summary/aborted frame. Holds the dialog row map (drive entry_index -> row
  // record), the posted entries, and the cancel-once flag — the §9.9 permitted
  // direct-state internals.
  let savedTabsDriveConsoleSession = null;

  // Close any open deck popover before a Dock opens in the Reader. (A widget-era
  // name: tests pin its call order ahead of applySliceGroupIntoDock.)
  function closeAnchorListPopup() {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.closePop) GlimpseUI.closePop(); } catch (e) { /* ignore */ }
  }

  // Anchors-drawer traversal is intentionally independent from slice-group
  // Apply options. Both surfaces expose a similarly-worded boundary choice,
  // but changing one must NEVER change the other.
  const ANCHOR_POPUP_OPTS_KEY = 'glimpse_anchor_popup_options';
  function _readAnchorPopupOptions() {
    const out = { descendThroughDocks: true };
    try {
      const raw = localStorage.getItem(ANCHOR_POPUP_OPTS_KEY);
      if (!raw) return out;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.descendThroughDocks === 'boolean') {
        out.descendThroughDocks = parsed.descendThroughDocks;
      }
    } catch (e) { /* ignore -- preserve the default */ }
    return out;
  }
  function _saveAnchorPopupOptions(patch) {
    try {
      const next = _readAnchorPopupOptions();
      if (patch && typeof patch.descendThroughDocks === 'boolean') {
        next.descendThroughDocks = patch.descendThroughDocks;
      }
      localStorage.setItem(ANCHOR_POPUP_OPTS_KEY, JSON.stringify(next));
    } catch (e) { /* ignore -- persistence is best-effort */ }
  }

  // @beacon[
  //   id=anchor-widget@render-anchor-from-popup,
  //   slice_labels=nexus--explorer,nexus--md-preview,
  //   kind=ast,
  //   comment=The Anchors drawer's open action (api.renderAnchor). Claims the shared dock render generation at intent time, closes any popover and the drawer just like slice-group Apply, and delegates a raw-root RenderProjectionSpec to the ONE applySliceGroupIntoDock pipeline with the persisted descend-through-child-Docks preference and the established long-render timeout. No new endpoint, render kind, or composer path.,
  // ]
  function _renderAnchorFromPopup(rawUuid) {
    const uid = String(rawUuid || '').trim();
    if (!uid) return;
    const applyOpts = _readAnchorPopupOptions();
    const generation = ++dockedRenderGeneration;
    closeAnchorListPopup();
    _minimizeUuidNavigatorWidget();
    applySliceGroupIntoDock(null, {
      rootUuid: uid,
      descendPolicy: applyOpts.descendThroughDocks ? 'all' : 'stop_at_child_anchors',
      sortBy: 'none',
      sortDir: 'asc',
      headingsOnly: (typeof getMdPreviewHeadingsOnly === 'function')
        ? !!getMdPreviewHeadingsOnly() : false,
      renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS,
      renderGeneration: generation,
      fallbackMessage: 'Render Anchor Dock failed (server unavailable or error).',
    }).catch((e) => {
      try {
        showDockToast('\u26a0 Render Anchor Dock failed: '
          + (e && e.message ? e.message : String(e)), 6000);
      } catch (e2) { /* ignore */ }
    });
  }

  // Build the slice-group EXPORT JSON (Dan, 2026): a durable, re-importable
  // snapshot of every slice group + the active-group id. Loss-protection belt
  // now that slice-group defs live in chrome.storage.LOCAL (machine-local, NOT
  // synced, wiped on uninstall): copy it to a note, or hand it to an agent to
  // re-create the groups via the create_slice_group MCP tool. The kind/version
  // header makes a future in-widget import button unambiguous. Sources the
  // groups from currentExpandGroupsCopy() (already normalized: id, name,
  // prefixes, root_uuid, description) + currentActiveGroupId().
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildSliceGroupsExportJson,
  //   role=function buildSliceGroupsExportJson(),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Build the re-importable slice-group export JSON (kind/version header + active_group + full expand_groups) for the Slices drawer's Export; the loss-protection belt for the machine-local storage.local defs,
  // ]
  function buildSliceGroupsExportJson() {
    const payload = {
      kind: 'glimpse-slice-groups-export',
      version: 1,
      exported_at: new Date().toISOString(),
      active_group: currentActiveGroupId(),
      expand_groups: currentExpandGroupsCopy(),
    };
    return JSON.stringify(payload, null, 2);
  }

  // Set the Slices drawer's status line to `message` (success or error). The
  // ONE writer of that line; both the save path and the import path route
  // through it. GlimpseUI.setStatus keeps it until the next write and toasts
  // an error when the drawer is closed, so a failed save is never silent.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.setSliceGroupStatus,
  //   role=function setSliceGroupStatus(message, ok),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Single writer of the Slices drawer's status line (success / error) via GlimpseUI.setStatus; shared by the save-status and import-status paths,
  // ]
  function setSliceGroupStatus(message, ok) {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.setStatus) GlimpseUI.setStatus('slices', message, ok); } catch (e) { /* ignore */ }
  }

  // Show the slice-group section's persistent save-status line (Dan, 2026).
  // ok=true -> "Saved." + the machine-only caveat; ok=false -> the error.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.showSliceGroupSaveStatus,
  //   role=function showSliceGroupSaveStatus(ok, error),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Paint the slice-group save-status line via setSliceGroupStatus: success shows the machine-only (storage.local) caveat, failure shows the error verbatim,
  // ]
  function showSliceGroupSaveStatus(ok, error) {
    if (ok) {
      setSliceGroupStatus(
        'Saved. Saved to this machine only. Will not persist on other machines. '
        + 'Will not persist if you uninstall the extension.', true);
    } else {
      setSliceGroupStatus('Save failed: ' + (error ? String(error) : 'unknown error'), false);
    }
  }

  // Parse an imported slice-groups JSON blob (Dan, 2026) into { groups, active }.
  // Accepts the export wrapper ({kind,version,active_group,expand_groups}) OR a
  // bare expand_groups array, so a hand-authored or partial blob still works.
  // Throws on invalid JSON or when no expand_groups array can be found (the
  // caller surfaces the message).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.parseSliceGroupsImport,
  //   role=function parseSliceGroupsImport(text),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Parse+validate an imported slice-groups JSON blob (export wrapper or bare array) into {groups,active}; throws with an actionable message on bad JSON / missing expand_groups,
  // ]
  function parseSliceGroupsImport(text) {
    const data = JSON.parse(text);
    let groups = null;
    let active = null;
    if (Array.isArray(data)) {
      groups = data;
    } else if (data && typeof data === 'object' && Array.isArray(data.expand_groups)) {
      groups = data.expand_groups;
      active = (typeof data.active_group === 'string') ? data.active_group : null;
    }
    if (!Array.isArray(groups)) {
      throw new Error('no "expand_groups" array found in the JSON');
    }
    return { groups: groups, active: active };
  }

  // Build a timestamped filename for a slice-groups file export.
  function sliceGroupsExportFilename() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return 'glimpse-slice-groups-'
      + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) + '-'
      + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + '.json';
  }

  // ── SAVED TABS (Tier-0, Dan 2026-09): tab RENDER-STATE export/import ────
  // The slice-group helpers above save GROUP DEFINITIONS; this section saves
  // the RENDER STATE of every Workflowy tab (each modal's RenderProjectionSpec
  // blob) so the ~15-tab estate survives a browser exit. ONE payload format
  // everywhere (clipboard tonight; file and Anchor-Dock routes in later tiers
  // MUST reuse buildSavedTabsExportPayload/buildSavedTabsExportJson so the
  // bytes are identical): a JSON array of { alias, title, spec } (U02
  // [ap:DLGU66]: the page url is no longer exported — older payloads that
  // carry { alias, title, url, spec } still import, their url ignored).
  //   • spec is the tab's STORED render_spec blob VERBATIM — the exact object
  //     currentDockRenderSpecWithSelectedFocus() returns (the ⚡/⌖ button's
  //     own builder), never re-minted, re-prefixed or normalized (all three
  //     group_id flavors round-trip byte-exact).
  //   • title (and the url the export popup displays) are LIVE from
  //     chrome.tabs (SW side) — the broker roster's urls are register-time
  //     and go stale under SPA navigation.
  //   • Import applies IN-PAGE through the shared apply funnel
  //     (normalizeRenderScopeToSpec → applySliceGroupIntoDock) — no MCP, no
  //     broker, no command frame — and DROPS the saved `focus` deliberately
  //     (import paints the FULL document).
  // Cross-tab collection is extension-INTERNAL plumbing (widget → SW →
  // chrome.tabs.sendMessage → each tab's page-world responder); it never
  // touches the protected server wire (render_slice_modal / apply_slice_in_dock
  // frames) and adds no flat fields to any server-bound frame.

  // Derive the RenderProjectionSpec kind for LABELING/validation triage.
  // Mirrors normalizeRenderScopeToSpec's truth table exactly (explicit kind
  // wins; else lightning|group_id+root_uuid|group_id|raw_root presence).
  // Display/triage only — the APPLY path uses normalizeRenderScopeToSpec as
  // the authoritative kind source.
  // @beacon[
  //   id=saved-tabs@spec-kind,
  //   role=function savedTabsSpecKind(spec),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Derive a saved-tabs entry's spec kind for labeling/triage, mirroring normalizeRenderScopeToSpec's (lightning|group_id+root_uuid|group_id|raw_root) presence truth table; display-only — apply normalizes authoritatively,
  // ]
  function savedTabsSpecKind(spec) {
    const s = (spec && typeof spec === 'object') ? spec : {};
    const kind = String(s.kind || '').trim().toLowerCase();
    if (['raw_root', 'slice', 'slice_override', 'lightning_rod'].indexOf(kind) !== -1) {
      return kind;
    }
    if (s.lightning || s.selection) return 'lightning_rod';
    if (s.group_id && s.root_uuid) return 'slice_override';
    if (s.group_id) return 'slice';
    return 'raw_root';
  }

  // Classify ONE collected tab row (as assembled by the SW's collect_saved_tabs
  // orchestrator): exportable, or not-exportable WITH a short human reason.
  // The not-exportable cases are exactly the builder outcomes plus transport
  // silence: the two builder refusals (unfrozen live-DOM / nothing applied),
  // a frozen-DOM capture (an EPHEMERAL captured tree — no reproducible
  // render_spec blob exists, so it cannot ride the {alias,title,url,spec}
  // payload), and a tab that never answered (no content script / unresponsive).
  // PURE — no DOM, no module state; unit-tested against the harvest fixtures.
  // @beacon[
  //   id=saved-tabs@classify-row,
  //   role=function savedTabsClassifyRow(row),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Classify one collected saved-tabs row: exportable (cache_render_spec blob present) or not, with a short human reason for the four not-exportable cases (unfrozen live-DOM refusal, nothing-applied refusal, frozen-DOM ephemeral capture, non-responding tab); pure — the not-exportable list is NAMED in the export UI per Ask 1, never silently dropped,
  // ]
  function savedTabsClassifyRow(row) {
    if (!row || typeof row !== 'object') {
      return { exportable: false, reason: 'malformed collection row' };
    }
    const result = (row.result && typeof row.result === 'object') ? row.result : null;
    if (!row.responded || !result) {
      return {
        exportable: false,
        reason: 'no response from this tab (content script missing or page unresponsive)',
      };
    }
    if (result.ok !== true) {
      const err = (typeof result.error === 'string' && result.error)
        ? result.error : 'render-spec builder returned no result';
      let short = err;
      if (err.indexOf('NOT frozen') !== -1) {
        // E2 wording fix: in the EXPORT context freezing does NOT help (a
        // frozen DOM capture is not exportable either) — the reason text is
        // export-specific, not the agent-readback path's 'freeze first'.
        short = 'live DOM view — nothing to reproduce; apply a slice, a Dock render or a Lightning Rod to make this tab exportable';
      } else if (err.indexOf('not currently showing') !== -1) {
        short = 'nothing applied to the modal — apply a slice or freeze a view first';
      } else if (short.length > 160) {
        short = short.slice(0, 157) + '\u2026';
      }
      return { exportable: false, reason: short };
    }
    if (result.modal_payload_kind === 'cache_render_spec'
        && result.render_spec && typeof result.render_spec === 'object') {
      return { exportable: true, reason: '' };
    }
    if (result.modal_payload_kind === 'dom_captured_tree') {
      return {
        exportable: false,
        reason: 'frozen DOM capture — an ephemeral tree with no reproducible render spec (re-apply its scope by hand)',
      };
    }
    return {
      exportable: false,
      reason: 'unrecognized builder response (modal_payload_kind='
        + String(result.modal_payload_kind || '?') + ')',
    };
  }

  // The import pre-validation KERNEL ([ap:HIH414] ruling 5): does `groupId`
  // exist in the stored slice-group definitions? EXACT string match — and
  // deliberately NOTHING else. The server render handler (_handle_render_slice_
  // modal) resolves group ids by exact match against the stored defs and then
  // SILENTLY falls back to the active/first group; a prefix-tolerant check
  // here would admit ids the render handler will NOT exact-match, letting a
  // stale/foreign group paint the WRONG slice "successfully". The three stored
  // id flavors (grp-dashed · grp-hex-nodash · bare 32-hex) are distinct strings
  // and must never cross-match. PURE (groups injected) for testability; the
  // caller sources `groups` from currentExpandGroupsCopy() — the in-memory
  // mirror of chrome.storage.local (a DISPLAY cache since U7, [ap:256S33]:
  // the server's own get_slice_group_config query reads the durable store via
  // the SW, not this mirror).
  // @beacon[
  //   id=saved-tabs@group-id-exists,
  //   role=function savedTabsGroupIdExists(groupId, groups),
  //   slice_labels=nexus--explorer,
  //   kind=ast,
  //   comment=Import pre-validation kernel: EXACT-string membership of a spec's group_id in the stored slice-group defs — deliberately no prefix/hyphen tolerance, mirroring _handle_render_slice_modal's exact match so a stale/foreign id is refused in the UI instead of riding the server's silent active/first-group fallback,
  // ]
  function savedTabsGroupIdExists(groupId, groups) {
    if (typeof groupId !== 'string' || !groupId) return false;
    if (!Array.isArray(groups)) return false;
    for (const g of groups) {
      if (g && typeof g === 'object' && g.id === groupId) return true;
    }
    return false;
  }

  // Build the canonical Saved-Tabs EXPORT payload: a JSON-ready array of
  // { alias, title, spec } rows — ONE format everywhere (the clipboard
  // tonight; Tier-1 file/Anchor-Dock routes MUST reuse this so the bytes are
  // identical). `rows` are the SW collection's rows; only EXPORTABLE rows
  // (savedTabsClassifyRow) contribute, and when `selectedIds` is given
  // (array/Set of endpoint_id strings — rows are keyed by endpoint_id) only
  // selected rows contribute; null/undefined selects every exportable row.
  // The `spec` field is the stored render_spec blob VERBATIM — passed through
  // by object identity, never copied field-by-field, re-minted or normalized.
  // The page url is deliberately NOT written (U02, Dan's ruling
  // [ap:DLGU66]): a restore opens plain workflowy.com and applies the spec, and
  // replaying a saved zoom/search url is what made entries fail.
  // PURE — unit-tested byte-exact against the 10 harvested tab specs.
  // @beacon[
  //   id=saved-tabs@build-export-payload,
  //   role=function buildSavedTabsExportPayload(rows, selectedIds),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=THE Saved-Tabs payload assembly (pure, Tier-1-reusable): collected SW rows + endpoint_id selection -> the canonical [{alias,title,spec}] array (no page url since U02 — older url-carrying payloads still import, url ignored) with the stored render_spec blob VERBATIM (all three group_id flavors round-trip byte-exact; never re-minted/re-prefixed); a not-exportable row contributes only NAME-ONLY ({alias,title,spec:null}) and only when its tab has an alias (follow-up 2),
  // ]
  function buildSavedTabsExportPayload(rows, selectedIds) {
    const list = Array.isArray(rows) ? rows : [];
    let selected = null;
    if (selectedIds != null) {
      selected = new Set();
      if (Array.isArray(selectedIds)) {
        selectedIds.forEach((id) => { if (typeof id === 'string' && id) selected.add(id); });
      } else if (typeof selectedIds.forEach === 'function') {
        selectedIds.forEach((id) => { if (typeof id === 'string' && id) selected.add(id); });
      }
    }
    const out = [];
    for (const row of list) {
      // Follow-up 2 (Dan, [ap:DLGU66]): a NOT-exportable row whose tab reported
      // a non-empty alias still contributes, NAME-ONLY — {alias, title,
      // spec: null} — so the import can reopen it just to set its target tab
      // name. A refused row with no alias never contributes (it would do
      // nothing).
      const exportable = savedTabsClassifyRow(row).exportable;
      const nameOnly = !exportable && !!row && typeof row.alias === 'string' && !!row.alias.trim();
      if (!exportable && !nameOnly) continue;
      // Row key = endpoint_id (the contract's row key); the 'tab-<id>'
      // fallback mirrors showSavedTabsExportPopup's key derivation so the
      // checkbox selection and this filter can never disagree.
      const key = (typeof row.endpoint_id === 'string' && row.endpoint_id)
        ? row.endpoint_id
        : ((row.tab_id != null) ? ('tab-' + String(row.tab_id)) : null);
      if (selected && !(key != null && selected.has(key))) continue;
      out.push({
        alias: (typeof row.alias === 'string') ? row.alias : '',
        title: (typeof row.title === 'string') ? row.title : '',
        // VERBATIM — the stored blob, unmodified; null for a name-only row.
        spec: exportable ? row.result.render_spec : null,
      });
    }
    return out;
  }

  // THE ONE serializer for the Saved-Tabs payload (every export medium —
  // clipboard, file, dock-run notes — calls THIS so the bytes are identical
  // everywhere). COMPACT single-line JSON, deliberately NOT pretty-printed:
  // the Workflowy UI note editor converts every LEADING indent space of a
  // pasted multi-line payload to U+00A0 NBSP, which JSON.parse rejects —
  // a compact payload has no leading whitespace, so hand-pasted dock runs
  // stay parse-safe (Ledger ST-007; ruling [ap:K6IJS0]). The import parser
  // is whitespace-agnostic, so legacy PRETTY payloads still parse.
  // @beacon[
  //   id=saved-tabs@build-export-json,
  //   role=function buildSavedTabsExportJson(rows, selectedIds),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=THE ONE Saved-Tabs payload serializer — JSON.stringify(buildSavedTabsExportPayload(...)) COMPACT single-line (paste-safe: the Workflowy UI note editor NBSP-mangles the leading indent spaces of multi-line pastes and JSON.parse rejects NBSP); every export medium (clipboard, file, dock-run notes) calls this so the bytes are identical everywhere; legacy pretty payloads still import (the parser is whitespace-agnostic),
  // ]
  function buildSavedTabsExportJson(rows, selectedIds) {
    return JSON.stringify(buildSavedTabsExportPayload(rows, selectedIds));
  }

  // Tolerant parse of an imported Saved-Tabs payload (the parseSliceGroupsImport
  // "wrapper OR bare" precedent). Accepts:
  //   1. the canonical JSON array of {alias,title,url,spec} entries;
  //   2. a SINGLE {alias,title,url,spec} object (convenience);
  //   3. a BARE render_spec blob (the ⚡ focus button's single-tab export) —
  //      wrapped as one anonymous entry.
  // Returns { entries: [{alias,title,url,spec,valid,invalid_reason}] }; an
  // entry whose `spec` is not an object is kept but flagged invalid (listed,
  // never applicable). THROWS with an actionable message on bad JSON or a
  // wrong top-level shape — including a targeted redirect when the paste is a
  // slice-groups or anchor-views export (wrong Import button). On any throw
  // the caller surfaces the message and applies NOTHING.
  // @beacon[
  //   id=saved-tabs@parse-import,
  //   role=function parseSavedTabsImport(text),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Tolerant Saved-Tabs import parse (wrapper-OR-bare precedent): canonical [{alias,title,url,spec}] array, a single wrapper object, or a bare render_spec blob; per-entry validity flags; actionable throws on bad JSON / wrong shape / a slice-groups or anchor-views export pasted into the wrong Import,
  // ]
  function parseSavedTabsImport(text) {
    let data;
    try {
      data = JSON.parse(text);
    } catch (e) {
      throw new Error('invalid JSON (' + ((e && e.message) ? e.message : String(e)) + ')');
    }
    const coerceEntry = (raw) => {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
        return {
          alias: '', title: '', url: '', spec: null,
          valid: false, invalid_reason: 'entry is not an object',
        };
      }
      const spec = (raw.spec && typeof raw.spec === 'object' && !Array.isArray(raw.spec))
        ? raw.spec : null;
      return {
        alias: (typeof raw.alias === 'string') ? raw.alias : '',
        title: (typeof raw.title === 'string') ? raw.title : '',
        url: (typeof raw.url === 'string') ? raw.url : '',
        spec: spec,
        valid: !!spec,
        invalid_reason: spec ? '' : 'no "spec" object on this entry',
      };
    };
    if (Array.isArray(data)) {
      return { entries: data.map(coerceEntry) };
    }
    if (data && typeof data === 'object') {
      // Wrong-file guard: the sibling export formats are NOT saved-tabs
      // payloads — say which Import button they belong to.
      const kindTag = (typeof data.kind === 'string') ? data.kind : '';
      if (kindTag === 'glimpse-slice-groups-export' || Array.isArray(data.expand_groups)) {
        throw new Error('this is a SLICE-GROUPS export, not a saved-tabs payload '
          + '— import it via the Slices drawer\u2019s menu \u2192 Import');
      }
      if (kindTag === 'glimpse_anchor_views_export' || Array.isArray(data.anchor_views)) {
        throw new Error('this is an ANCHOR-VIEWS export, not a saved-tabs payload');
      }
      if (data.spec && typeof data.spec === 'object') {
        return { entries: [coerceEntry(data)] };
      }
      // BARE render_spec blob (the ⚡ focus button's single-tab export):
      // recognizable by an explicit spec kind or any scope field.
      const kindStr = String(data.kind || '').trim().toLowerCase();
      const looksLikeSpec =
        ['raw_root', 'slice', 'slice_override', 'lightning_rod'].indexOf(kindStr) !== -1
        || data.group_id != null || data.root_uuid != null
        || data.lightning != null || data.selection != null;
      if (looksLikeSpec) {
        return { entries: [coerceEntry({ alias: '', title: '', url: '', spec: data })] };
      }
    }
    throw new Error('expected a JSON array of { alias, title, url, spec } entries '
      + '(or a single such entry, or one bare render_spec blob)');
  }

  // Human-friendly SHORT label for one parsed import entry (Dan: "group name,
  // or the root node's title"). Derivation per kind:
  //   slice / slice_override → the spec's group_name (else group_id); a
  //     slice_override appends its shortened override root for disambiguation.
  //   raw_root → the wrapper's alias, else its title, else kind + shortened
  //     root_uuid. (The contract's first choice — the ROOT NODE'S TITLE via an
  //     existing cheap client-side lookup — has no such lookup in this client:
  //     there is no uuid→title cache page-side, and inventing a retrieval path
  //     or hitting the server is forbidden, so the wrapper fields are the
  //     honest fallback.)
  //   lightning_rod → a short selection label (mode-specific).
  // PURE — display only; unit-tested.
  // @beacon[
  //   id=saved-tabs@entry-label,
  //   role=function savedTabsEntryLabel(entry),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Human-friendly short label for one imported saved-tabs entry: slice kinds -> group_name (else group_id, slice_override appends the short root); raw_root -> wrapper alias/title else kind+short root_uuid (no cheap client-side node-title lookup exists, so the wrapper fields are the honest fallback); lightning -> mode-specific selection label,
  // ]
  function savedTabsEntryLabel(entry) {
    const spec = (entry && entry.spec && typeof entry.spec === 'object') ? entry.spec : null;
    if (!spec) return '(invalid entry — no spec object)';
    const kind = savedTabsSpecKind(spec);
    if (kind === 'slice' || kind === 'slice_override') {
      let label = (typeof spec.group_name === 'string' && spec.group_name.trim())
        ? spec.group_name.trim()
        : ((typeof spec.group_id === 'string' && spec.group_id) ? spec.group_id : '(unnamed group)');
      if (kind === 'slice_override') {
        const r = (typeof spec.root_uuid === 'string') ? spec.root_uuid.trim() : '';
        if (r) label += ' \u00B7 root ' + r.slice(0, 8);
      }
      return label;
    }
    if (kind === 'lightning_rod') {
      const sel = (spec.lightning && typeof spec.lightning === 'object') ? spec.lightning
        : ((spec.selection && typeof spec.selection === 'object') ? spec.selection : null);
      const mode = String((sel && sel.mode) || '');
      if (!sel) return '\u26A1 lightning (no selection)';
      if (mode === 'render_tags' || mode === 'tags') {
        const tags = Array.isArray(sel.tags) ? sel.tags : [];
        const shown = tags.slice(0, 4)
          .map((t) => (String(t).startsWith('#') ? String(t) : '#' + String(t))).join(' ');
        return '\u26A1 tags: ' + (shown || '(none)')
          + (tags.length > 4 ? ' +' + (tags.length - 4) : '');
      }
      if (mode === 'render_search' || mode === 'search') {
        const q = String(sel.query || '');
        return '\u26A1 search: "' + (q.length > 40 ? q.slice(0, 40) + '\u2026' : q) + '"';
      }
      if (mode === 'render_symbols' || mode === 'symbols') {
        const n = Array.isArray(sel.symbols) ? sel.symbols.length : 0;
        return '\u26A1 symbols \u00D7' + n;
      }
      if (mode === 'render_lens' || mode === 'lens') {
        const q = (typeof sel.query === 'string' && sel.query)
          ? ': "' + (sel.query.length > 30 ? sel.query.slice(0, 30) + '\u2026' : sel.query) + '"'
          : '';
        return '\u26A1 lens' + q;
      }
      if (mode === 'gather') return '\u26A1 gather';
      return '\u26A1 ' + (mode || 'lightning');
    }
    // raw_root
    const alias = (typeof entry.alias === 'string') ? entry.alias.trim() : '';
    const title = (typeof entry.title === 'string') ? entry.title.trim() : '';
    const rootUuid = (typeof spec.root_uuid === 'string') ? spec.root_uuid.trim() : '';
    if (alias) return alias;
    if (title) return title;
    if (rootUuid) return 'raw_root ' + rootUuid.slice(0, 8);
    return 'raw_root (no root)';
  }

  // Display name for a collected export row (alias wins; the contract says
  // "display whatever is easiest (alias or title)"; unnamed tabs fall through
  // to url / tab id so EVERY row is distinguishable).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.savedTabsRowDisplayName-xatg,
  //   role=__lambdao_1.savedTabsRowDisplayName,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function savedTabsRowDisplayName(row) {
    if (!row || typeof row !== 'object') return '(unknown tab)';
    const alias = (typeof row.alias === 'string') ? row.alias.trim() : '';
    if (alias) return alias;
    const title = (typeof row.title === 'string') ? row.title.trim() : '';
    if (title) return title;
    const url = (typeof row.url === 'string') ? row.url.trim() : '';
    if (url) return url;
    return 'tab ' + String(row.tab_id != null ? row.tab_id : '?');
  }

  // The ONE writer of the Saved-Tabs section status line (mirrors
  // setSliceGroupStatus): green success / red error, ribbon-style (sits until
  // the next write). Also the status surface for import-apply progress once
  // the dialog has closed.
  // @beacon[
  //   id=saved-tabs@set-status,
  //   role=function setSavedTabsStatus(message, ok),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Single writer of the Saved-Tabs section status line (green/red, ribbon-style); collect progress, the NAMED could-not-export list, and import-apply outcomes all route through it,
  // ]
  function setSavedTabsStatus(message, ok) {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.setStatus) { GlimpseUI.setStatus('tabs', message, ok); return; } } catch (e) { /* fall through */ }
    if (!savedTabsStatusEl) return;
    savedTabsStatusEl.style.color = ok ? '#7ec87e' : '#e08a8a';
    savedTabsStatusEl.textContent = message || '';
    savedTabsStatusEl.style.display = message ? 'block' : 'none';
  }

  // Ask the SW to survey EVERY Workflowy tab for its stored modal render spec
  // (kind 'collect_saved_tabs' — extension-INTERNAL; never touches the broker
  // WebSocket). Promise wrapper over the persistExpandGroups bridge idiom:
  // postMessage with a correlationId + a transient sw-to-page listener + a
  // widget-side timeout that outlasts the SW's own collection window.
  // Resolves the bridge response payload { ok, rows?, error? } — never throws.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestSavedTabsCollection-f0fn,
  //   role=__lambdao_1.requestSavedTabsCollection,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function requestSavedTabsCollection() {
    return new Promise((resolve) => {
      const corr = 'svtabs-' + Date.now().toString(36) + '-'
        + Math.random().toString(36).slice(2, 8);
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve({ ok: false, error: 'no response from the extension (timed out)' });
      }, 12000);  // > the SW's 6s collection window + query/bridge overhead
      function onResp(ev) {
        if (ev.source !== window) return;
        const m = ev.data;
        if (!m || m[BRIDGE_SENTINEL] !== true || m.direction !== 'sw-to-page') return;
        if (m.correlationId !== corr) return;
        const p = m.payload || {};
        if (p.type !== 'bridge_response') return;
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve(p);
      }
      try {
        window.addEventListener('message', onResp);
        window.postMessage({
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'collect_saved_tabs',
          correlationId: corr,
          payload: {},
        }, '*');
      } catch (e) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          try { window.removeEventListener('message', onResp); } catch (e2) { /* ignore */ }
          resolve({ ok: false, error: String(e) });
        }
      }
    });
  }

  // ── Saved Tabs EXPORT popup ──────────────────────────────────────────────

  // @beacon[
  //   id=auto-beacon@__lambdao_1.closeSavedTabsPopup-29in,
  //   role=__lambdao_1.closeSavedTabsPopup,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function closeSavedTabsPopup() {
    ['glimpse-saved-tabs-popup', 'glimpse-saved-tabs-backdrop'].forEach((id) => {
      const el = document.getElementById(id);
      if (el && el.parentNode) {
        try { el.parentNode.removeChild(el); } catch (e) { /* ignore */ }
      }
    });
    if (savedTabsPopupEscHandler) {
      try { document.removeEventListener('keydown', savedTabsPopupEscHandler, true); } catch (e) { /* ignore */ }
      savedTabsPopupEscHandler = null;
    }
  }

  // EXPORT button handler: collect every Workflowy tab's render spec through
  // the SW, NAME the could-not-export tabs in the section status (Ask 1 —
  // collected, never stop at the first), then open the multi-select popup.
  // @beacon[
  //   id=saved-tabs@open-export-popup,
  //   role=async function openSavedTabsExportPopup(),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs EXPORT entry point: requestSavedTabsCollection (page -> SW -> chrome.tabs.query + per-tab page-world builder round-trip) -> status line naming every could-NOT-export tab -> multi-select popup (Select All/None, rows keyed by endpoint_id; a not-exportable tab WITH an alias is a selectable NAME-ONLY row, exported as {alias,title,spec:null} — follow-up 2) -> clipboard JSON array of {alias,title,spec} with each spec VERBATIM; Shift+click on Copy JSON downloads the SAME built bytes as a timestamped .json file (savedTabsExportFilename + downloadTextFile — the Tier-1 file route, one serializer everywhere),
  // ]
  async function openSavedTabsExportPopup() {
    setSavedTabsStatus('Collecting render specs from every Workflowy tab\u2026', true);
    let resp = null;
    try {
      resp = await requestSavedTabsCollection();
    } catch (e) {
      resp = { ok: false, error: (e && e.message) ? e.message : String(e) };
    }
    if (!resp || resp.ok !== true || !Array.isArray(resp.rows)) {
      setSavedTabsStatus('Saved-tabs collect failed: '
        + ((resp && resp.error) ? resp.error : 'no rows returned'), false);
      return;
    }
    const rows = resp.rows;
    const classified = rows.map((r) => ({ row: r, cls: savedTabsClassifyRow(r) }));
    const exportable = classified.filter((c) => c.cls.exportable);
    const refused = classified.filter((c) => !c.cls.exportable);
    let msg = 'Collected ' + rows.length + ' tab' + (rows.length === 1 ? '' : 's')
      + ' \u00B7 ' + exportable.length + ' exportable';
    if (refused.length) {
      // Follow-up 2: a refused tab WITH an alias still exports name-only (🏷️).
      msg += ' \u00B7 could NOT export a render spec: '
        + refused.map((c) => {
          const named = typeof c.row.alias === 'string' && !!c.row.alias.trim();
          return (named ? '\uD83C\uDFF7\uFE0F ' : '') + savedTabsRowDisplayName(c.row)
            + ' (' + c.cls.reason + (named ? ' \u2014 exported by name only' : '') + ')';
        }).join('; ');
    }
    setSavedTabsStatus(msg, refused.length === 0);
    showSavedTabsExportPopup(rows);
  }

  // The multi-select export popup (the deck's dialog surface): one row
  // per collected tab KEYED BY endpoint_id (duplicates share selection state —
  // harmless per the contract), exportable rows checkable and checked by
  // default, not-exportable rows LISTED and clearly marked with their reason
  // — selectable (and checked) only when the tab has an alias: those export
  // NAME-ONLY (🏷️, spec null; follow-up 2), the rest are never selectable. Copy JSON assembles the ONE payload format via
  // buildSavedTabsExportJson and rides the shared navigator.clipboard →
  // fallbackCopy idiom.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.showSavedTabsExportPopup-ri56,
  //   role=__lambdao_1.showSavedTabsExportPopup,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function showSavedTabsExportPopup(rows) {
    closeSavedTabsPopup();
    const list = Array.isArray(rows) ? rows : [];

    const backdrop = document.createElement('div');
    backdrop.id = 'glimpse-saved-tabs-backdrop';
    backdrop.className = 'nx-backdrop';
    backdrop.addEventListener('click', closeSavedTabsPopup);

    const pop = document.createElement('div');
    pop.id = 'glimpse-saved-tabs-popup';
    // "The Rail": the dialog wears the deck's surface (glimpse-ui.css .nx-dialog)
    // and follows its theme; the DOM skeleton below is unchanged.
    pop.className = 'nx-dialog nx-float';
    try { pop.setAttribute('data-theme', (typeof GlimpseUI !== 'undefined' && GlimpseUI.themeName) ? GlimpseUI.themeName() : 'light'); } catch (e) { /* ignore */ }
    pop.style.width = '780px';
    pop.addEventListener('click', (ev) => ev.stopPropagation());

    const header = document.createElement('div');
    header.className = 'nx-dialog-head';
    const title = document.createElement('div');
    title.className = 'nx-dialog-title';
    title.textContent = 'Saved tabs \u2014 export';
    const closeBtn = document.createElement('button');
    closeBtn.textContent = '\u2715';
    closeBtn.title = 'Close (Esc)';
    closeBtn.className = 'nx-iconbtn nx-dialog-close';
    closeBtn.addEventListener('click', closeSavedTabsPopup);
    header.appendChild(title);
    header.appendChild(closeBtn);
    pop.appendChild(header);

    const hint = document.createElement('div');
    hint.textContent = 'Select the tabs to include, then Copy JSON (Shift+click = download '
      + 'the SAME bytes as a timestamped .json file). The payload is a '
      + 'JSON array of { alias, title, spec } — each spec is the tab\u2019s stored '
      + 'render spec VERBATIM (the \u26A1 button\u2019s own blob). A named tab with no render '
      + 'spec exports \uD83C\uDFF7\uFE0F NAME ONLY (spec null \u2014 the import just sets its tab '
      + 'name); unnamed tabs that cannot export are listed and marked, never silently dropped.';
    hint.className = 'nx-dialog-hint';
    pop.appendChild(hint);

    const status = document.createElement('div');
    status.className = 'nx-dialog-status';
    pop.appendChild(status);

    const body = document.createElement('div');
    body.className = 'nx-dialog-list';
    pop.appendChild(body);

    // Selection state keyed by endpoint_id (the contract's row key). Every
    // exportable row starts CHECKED so the common flow is Export → Copy.
    const selected = new Set();
    // Follow-up 2: a not-exportable row whose tab has an alias is NAME-ONLY
    // (🏷️) — selectable and checked by default too; it exports as
    // {alias, title, spec: null} so the import can restore just the tab name.
    const classified = list.map((row) => {
      const cls = savedTabsClassifyRow(row);
      const nameOnly = !cls.exportable && !!row && typeof row.alias === 'string' && !!row.alias.trim();
      return { row, cls, nameOnly, selectable: cls.exportable || nameOnly };
    });
    classified.forEach((c) => {
      if (c.selectable && typeof c.row.endpoint_id === 'string' && c.row.endpoint_id) {
        selected.add(c.row.endpoint_id);
      }
    });

    const footer = document.createElement('div');
    footer.className = 'nx-dialog-foot';
    pop.appendChild(footer);

    const mkBtn = (label, tip) => {
      const b = document.createElement('button');
      b.textContent = label;
      b.title = tip;
      b.className = 'nx-btn';
      return b;
    };
    const copyBtn = mkBtn('Copy JSON', 'Copy the selected tabs to the clipboard as the canonical saved-tabs JSON array. Shift+click = download the SAME bytes as a timestamped .json file (the house click/Shift+click idiom).');
    const allBtn = mkBtn('Select All', 'Check every exportable tab.');
    const noneBtn = mkBtn('Select None', 'Uncheck every tab.');
    const spacer = document.createElement('span');
    spacer.className = 'nx-spacer';
    footer.appendChild(allBtn);
    footer.appendChild(noneBtn);
    footer.appendChild(spacer);
    footer.appendChild(copyBtn);

    function refreshCopyLabel() {
      copyBtn.textContent = 'Copy JSON (' + selected.size + ')';
      copyBtn.style.opacity = selected.size ? '1' : '0.5';
    }

    const rowEls = [];
    classified.forEach((c) => {
      const key = (typeof c.row.endpoint_id === 'string' && c.row.endpoint_id)
        ? c.row.endpoint_id : ('tab-' + String(c.row.tab_id));
      const el = document.createElement('div');
      el.setAttribute('data-endpoint-id', key);
      el.className = 'nx-dialog-row';
      if (!c.selectable) el.style.opacity = '0.62';

      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.disabled = !c.selectable;
      cb.checked = c.selectable && selected.has(key);
      cb.addEventListener('change', () => {
        if (cb.checked) selected.add(key);
        else selected.delete(key);
        refreshCopyLabel();
      });

      const textCol = document.createElement('div');
      textCol.className = 'nx-dialog-text';
      const nameLine = document.createElement('div');
      nameLine.textContent = savedTabsRowDisplayName(c.row);
      nameLine.className = 'nx-dialog-label';
      const detailLine = document.createElement('div');
      const specKind = (c.cls.exportable && c.row.result && c.row.result.render_spec)
        ? savedTabsSpecKind(c.row.result.render_spec) : '';
      detailLine.textContent = (c.cls.exportable
        ? ('\u2713 exportable' + (specKind ? ' \u00B7 ' + specKind : ''))
        : (c.nameOnly
          ? ('\uD83C\uDFF7\uFE0F name only (no render spec \u2014 the import just sets its tab name) \u2014 ' + c.cls.reason)
          : ('\u26A0 NOT exportable \u2014 ' + c.cls.reason)))
        + (c.row.url ? '  \u00B7  ' + c.row.url : '');
      detailLine.className = 'nx-dialog-detail ' + (c.cls.exportable ? 'is-ok' : (c.nameOnly ? 'is-warn' : 'is-bad'));
      textCol.appendChild(nameLine);
      textCol.appendChild(detailLine);

      el.appendChild(cb);
      el.appendChild(textCol);
      body.appendChild(el);
      rowEls.push({ el, cb, key, exportable: c.selectable });
    });
    if (!rowEls.length) {
      const empty = document.createElement('div');
      empty.textContent = '(no Workflowy tabs found)';
      empty.className = 'nx-empty';
      body.appendChild(empty);
    }

    allBtn.addEventListener('click', () => {
      rowEls.forEach((r) => {
        if (!r.exportable) return;
        selected.add(r.key);
        r.cb.checked = true;
      });
      refreshCopyLabel();
    });
    noneBtn.addEventListener('click', () => {
      rowEls.forEach((r) => {
        selected.delete(r.key);
        r.cb.checked = false;
      });
      refreshCopyLabel();
    });
    copyBtn.addEventListener('click', (evt) => {
      if (!selected.size) {
        status.textContent = 'Nothing selected — check at least one exportable tab.';
        status.style.color = '#e0a060';
        return;
      }
      let json = '';
      try {
        json = buildSavedTabsExportJson(list, Array.from(selected));
      } catch (e) {
        console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs export build failed:`, e);
      }
      if (!json) {
        status.textContent = 'Export build failed (see console).';
        status.style.color = '#e08a8a';
        return;
      }
      if (evt && evt.shiftKey) {
        // FILE route (Tier-1, 3a): the SAME built bytes as the clipboard —
        // downloadTextFile + the timestamped filename (the slice-group
        // Export Shift+click precedent). One serializer, identical bytes.
        try {
          const fname = savedTabsExportFilename();
          downloadTextFile(json, fname);
          status.textContent = '\u2713 Downloaded ' + selected.size + ' saved-tab entr'
            + (selected.size === 1 ? 'y' : 'ies') + ' to ' + fname + '.';
          status.style.color = '#7ec87e';
          setSavedTabsStatus('Exported ' + selected.size + ' saved-tab entr'
            + (selected.size === 1 ? 'y' : 'ies') + ' to file ' + fname + '.', true);
        } catch (e) {
          console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs file export failed:`, e);
          status.textContent = 'File download failed (see console).';
          status.style.color = '#e08a8a';
        }
        return;
      }
      const done = (ok) => {
        status.textContent = ok
          ? '\u2713 Copied ' + selected.size + ' saved-tab entr'
            + (selected.size === 1 ? 'y' : 'ies') + ' to the clipboard.'
          : 'Clipboard copy failed.';
        status.style.color = ok ? '#7ec87e' : '#e08a8a';
        if (ok) {
          setSavedTabsStatus('Exported ' + selected.size + ' saved-tab entr'
            + (selected.size === 1 ? 'y' : 'ies') + ' to the clipboard.', true);
        }
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(json).then(() => done(true), () => fallbackCopy(json, done));
      } else {
        fallbackCopy(json, done);
      }
    });

    refreshCopyLabel();
    status.textContent = classified.filter((c) => c.cls.exportable).length + ' exportable, '
      + classified.filter((c) => !c.cls.exportable).length + ' not exportable (listed below).';
    status.style.color = '#aaa';

    glimpseFloatLayer().appendChild(backdrop);
    glimpseFloatLayer().appendChild(pop);
    savedTabsPopupEscHandler = (ev) => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeSavedTabsPopup(); }
    };
    document.addEventListener('keydown', savedTabsPopupEscHandler, true);
  }

  // ── Saved Tabs IMPORT ────────────────────────────────────────────────────

  // Shared ADMISSION kernel for one imported entry: normalize the spec via
  // the client's ONE fan-in (normalizeRenderScopeToSpec — the JS twin of the
  // server normalizers) and run the MANDATORY group pre-validation
  // ([ap:HIH414] ruling 5): a slice/slice_override spec's group_id must exist
  // EXACTLY in the stored slice-group defs (chrome.storage.local mirror — the
  // same store the server's get_slice_group_config query reads durably via the
  // SW since U7, [ap:256S33]) BEFORE
  // anything is applied, so a stale/foreign id can never reach the server's
  // silent active/first-group fallback. raw_root needs no group check (the
  // server resolves the root against the nodes cache; misses fail loudly);
  // lightning is group-less. Returns { ok, spec, gid, rid, lightning } or
  // { ok:false, error } with an actionable message.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.savedTabsValidateEntrySpec-zm6i,
  //   role=__lambdao_1.savedTabsValidateEntrySpec,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function savedTabsValidateEntrySpec(entry) {
    if (!entry || !entry.spec || typeof entry.spec !== 'object') {
      return { ok: false, error: 'entry has no spec object — nothing to apply' };
    }
    let spec;
    try {
      spec = normalizeRenderScopeToSpec(entry.spec);
    } catch (e) {
      return {
        ok: false,
        error: 'spec normalization failed: ' + ((e && e.message) ? e.message : String(e)),
      };
    }
    const gid = (typeof spec.group_id === 'string' && spec.group_id) ? spec.group_id : null;
    const rid = (typeof spec.root_uuid === 'string' && spec.root_uuid.trim())
      ? spec.root_uuid.trim() : '';
    const lightning = (spec.lightning && typeof spec.lightning === 'object' && spec.lightning.mode)
      ? spec.lightning : null;
    if (spec.kind === 'slice' || spec.kind === 'slice_override') {
      if (!gid) {
        return { ok: false, error: 'slice spec carries no group_id — nothing to apply' };
      }
      let groups = [];
      try { groups = currentExpandGroupsCopy(); } catch (e) { groups = []; }
      if (!savedTabsGroupIdExists(gid, groups)) {
        return {
          ok: false,
          error: 'group \'' + gid + '\' not found on this browser — import your '
            + 'slice-group definitions first (Slices drawer \u2192 menu \u2192 Import)',
        };
      }
    }
    if (!gid && !rid && !lightning) {
      return {
        ok: false,
        error: 'spec carries no scope (group_id / root_uuid / lightning) — nothing to apply',
      };
    }
    return { ok: true, spec, gid, rid, lightning };
  }

  // ── Saved Tabs E2 — restore a saved row FOCUS after an import paint ─────
  // ([ap:ARDOF6] §E2 — Dan's ruling REVERSING [ap:HIH414] ruling 6.)

  // PURE identity-triple equality: one painted dockedListRows row vs one
  // saved focus row. The triple is (uuid, ancestor_path, occurrence) — a
  // bare uuid match is NEVER enough (mirrors/duplicate placements share a
  // uuid; occurrence disambiguates them). Both sides are stringified /
  // int-parsed with the file's own tolerant idioms so a hand-authored estate
  // with numeric path elements or a string occurrence still matches.
  function savedTabsRowFocusTripleEqual(row, f) {
    if (!row || !f || typeof f !== 'object') return false;
    if (String(row.uuid || '') !== String(f.uuid || '')) return false;
    const ra = Array.isArray(row.ancestor_path) ? row.ancestor_path.map((p) => String(p)) : [];
    const fa = Array.isArray(f.ancestor_path) ? f.ancestor_path.map((p) => String(p)) : [];
    if (ra.length !== fa.length) return false;
    for (let i = 0; i < ra.length; i++) { if (ra[i] !== fa[i]) return false; }
    const ro = (function () { try { return parseInt(row.occurrence, 10) || 0; } catch (e) { return 0; } })();
    const fo = (function () { try { return parseInt(f.occurrence, 10) || 0; } catch (e) { return 0; } })();
    return ro === fo;
  }

  // THE ONE shared focus-restore helper (E2), called by EVERY import route —
  // applySavedTabsEntry (paste · From file · Latest from dock) and the
  // Tier-2 drive receiver handleSavedTabsDriveApply — right AFTER the
  // entry's render paints. The focus is read VERBATIM from the RAW entry
  // spec blob (normalizeRenderScopeToSpec deliberately does not carry
  // `focus`, and applySliceGroupIntoDock has no focus argument — the
  // restore is a CLIENT-side re-selection, never a render-spec or wire
  // change):
  //   • {mode:'row', uuid, ancestor_path, occurrence} → looked up by its
  //     identity triple in the painted dockedListRows and selected through
  //     the EXISTING plain-click path setDockedSelection(idx, true) — the
  //     same state a human click produces (the ⌖ focus button and
  //     render_spec='modal' read back the same focus).
  //   • {mode:'rows', rows:[…]} → every row looked up the same way, then
  //     selected through the EXISTING multi-select paint path — the settled
  //     tail of handleDockRowClick: the selection set + primary/anchor, a
  //     dockedRenderGeneration bump, updateDockRowMarkers(), and
  //     renderDockedMultiSelection() (the covering-subtree render). Primary
  //     = the FIRST (topmost) saved row: exports carry rows ascending, so
  //     the list stays near the top and the filled-dot row is visible.
  //   • FAIL SOFT (mandatory): if ANY saved row is absent from the new
  //     render (or unidentifiable), NOTHING is selected — the full document
  //     the paint just produced stays up — and the caller is told 'stale'
  //     so it says so on the Saved-Tabs status line. Never guess a
  //     neighbour; never fail the import over a missing row.
  // Returns { status: 'none' | 'restored' | 'stale', count: N } — 'none'
  // when the spec carried no (named-row) focus, so the caller's behaviour
  // is unchanged from before E2.
  function restoreSavedTabsRowFocus(focus) {
    if (!focus || typeof focus !== 'object') return { status: 'none', count: 0 };
    const mode = String(focus.mode || '').trim().toLowerCase();
    let wanted = null;
    if (mode === 'row') {
      wanted = [focus];
    } else if (mode === 'rows' && Array.isArray(focus.rows)) {
      wanted = focus.rows;
    }
    if (!wanted || !wanted.length) return { status: 'none', count: 0 };
    try {
      const indices = [];
      for (let k = 0; k < wanted.length; k++) {
        const f = wanted[k];
        const idx = (f && typeof f === 'object' && f.uuid)
          ? (Array.isArray(dockedListRows) ? dockedListRows : [])
            .findIndex((r) => savedTabsRowFocusTripleEqual(r, f))
          : -1;
        if (idx < 0) {
          // FAIL SOFT — select NOTHING (dockedSelectedIndex -1 is the
          // dock's established no-selection state); the full document the
          // paint just produced stays painted. The caller reports 'stale'.
          dockedSelectedIndex = -1;
          dockedSelectedIndices = new Set();
          dockedMultiAnchorIndex = -1;
          updateDockRowMarkers();
          return { status: 'stale', count: 0 };
        }
        indices.push(idx);
      }
      if (indices.length === 1) {
        // Single saved row → the EXISTING single-select paint path (a
        // plain click: markers + the row's option-Y bottom-pane render).
        setDockedSelection(indices[0], true);
        return { status: 'restored', count: 1 };
      }
      // Multiple saved rows → the EXISTING multi-select paint path (the
      // settled tail of handleDockRowClick — no second selection
      // mechanism). A multi-select is always SLICE-mode here: the import
      // just painted through displaySliceInDock, so dockedRenderSource is
      // 'slice' and renderDockedMultiSelection applies.
      const primary = indices[0];  // the first (topmost) saved row
      dockedSelectedIndices = new Set(indices);
      dockedSelectedIndex = primary;
      dockedMultiAnchorIndex = primary;
      dockedRenderGeneration++;
      updateDockRowMarkers();
      renderDockedMultiSelection();
      return { status: 'restored', count: indices.length };
    } catch (e) {
      // A focus-restore hiccup must NEVER fail a successful import.
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs focus restore failed (full document kept):`, e);
      return { status: 'stale', count: 0 };
    }
  }

  // Apply ONE imported entry to THIS tab's docked modal, IN-PAGE: the same
  // two functions the push receiver rides (normalizeRenderScopeToSpec →
  // applySliceGroupIntoDock — the ONE shared apply funnel the human APPLY
  // button and the server push also use). No MCP, no broker, no command
  // frame; the render round-trip rides the page's live BridgeSocket, and a
  // cold socket / server failure stays LOUD (surfaceRenderFailure toast
  // inside applySliceGroupIntoDock + the status hook here).
  //   • `focus` is RE-SELECTED after the paint ([ap:ARDOF6] §E2 — Dan's
  //     ruling REVERSING [ap:HIH414] ruling 6): the normalizer still does
  //     not carry it and applySliceGroupIntoDock still has no focus arg —
  //     the restore is a CLIENT-side re-selection through the existing
  //     selection paint paths (restoreSavedTabsRowFocus above). FAIL SOFT:
  //     a missing saved row keeps the FULL document and says so loudly.
  //   • renderGeneration is OMITTED: a synchronous click gesture —
  //     displaySliceInDock claims a fresh generation at paint time.
  //   • renderTimeoutMs mirrors the push receiver (CACHE_RENDER_LONG_TIMEOUT_MS)
  //     because a restored estate render can be a ~1000-row beacon slice —
  //     far past the interactive default.
  //   • the saved `url` is NOT applied (tab navigation is Tier 2; the modal
  //     never reads it) — the dialog displays it for manual navigation.
  // @beacon[
  //   id=saved-tabs@apply-entry,
  //   role=async function applySavedTabsEntry(entry, hooks),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs IMPORT apply: validate (savedTabsValidateEntrySpec — exact group_id pre-validation) then drive the ONE shared apply funnel in-page (normalizeRenderScopeToSpec -> applySliceGroupIntoDock, push-receiver opts minus renderGeneration); saved row-focus RE-SELECTED after the paint via restoreSavedTabsRowFocus (E2 — fail-soft to the full document + a loud status line), url never applied, failures loud via surfaceRenderFailure + the status hook,
  // ]
  async function applySavedTabsEntry(entry, hooks) {
    const o = (hooks && typeof hooks === 'object') ? hooks : {};
    const status = (msg, ok) => {
      try { if (typeof o.onStatus === 'function') o.onStatus(msg, ok); } catch (e) { /* ignore */ }
    };
    const check = savedTabsValidateEntrySpec(entry);
    if (!check.ok) {
      status('\u26A0 ' + check.error, false);
      return null;
    }
    const spec = check.spec;
    status('Applying\u2026', true);
    try {
      const res = await applySliceGroupIntoDock(check.gid, {
        // View knobs come from the imported spec itself (receiver-identical
        // mapping) — never from this tab's dock state.
        sortBy: (spec.sort_by === null || spec.sort_by === undefined)
          ? null
          : ((typeof spec.sort_by === 'string' && spec.sort_by) ? spec.sort_by : 'none'),
        sortDir: (typeof spec.sort_direction === 'string' && spec.sort_direction)
          ? spec.sort_direction : 'asc',
        since: (spec.since != null ? sinceFromWire(spec.since) : null),
        headingsOnly: !!spec.headings_only,
        descendPolicy: (String(spec.descend_policy || '').trim().toLowerCase() === 'stop_at_child_anchors')
          ? 'stop_at_child_anchors' : 'all',
        rootUuid: check.rid,
        matchScope: (typeof spec.match_scope === 'string') ? spec.match_scope : 'name',
        lightning: check.lightning,
        // Generous timeout: a restored estate render can be a ~1000-row slice.
        renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS,
        // renderGeneration deliberately OMITTED — synchronous click gesture;
        // displaySliceInDock claims at paint time ([ap:HIH414] ruling 6).
        fallbackMessage: 'Saved-tabs import apply failed (server unavailable or error).',
      });
      if (!res || res.success !== true) {
        const detail = (res && res.error)
          ? String(res.error)
          : 'render timed out or returned no result (try Refresh, or check the MCP server log).';
        status('\u26A0 Apply failed: ' + detail, false);
        return res || null;
      }
      // E2: RE-SELECT the saved row focus (if any) through the existing
      // selection paint paths — read VERBATIM from the RAW entry spec (the
      // normalized check.spec does not carry `focus`). Fail SOFT: a missing
      // saved row keeps the full document and a loud status line; the
      // import itself has already succeeded and never fails over focus.
      const focusRes = restoreSavedTabsRowFocus(entry.spec && entry.spec.focus);
      if (focusRes.status === 'restored') {
        status('\u2713 Applied — the saved row focus was re-selected ('
          + focusRes.count + (focusRes.count === 1 ? ' row).' : ' rows).'), true);
      } else if (focusRes.status === 'stale') {
        status('\u26A0 Applied — saved focus row(s) no longer present — '
          + 'showing the full document.', false);
      } else {
        status('\u2713 Applied — the modal now shows the FULL document.', true);
      }
      return res;
    } catch (e) {
      status('\u26A0 Apply failed: ' + ((e && e.message) ? e.message : String(e)), false);
      return null;
    }
  }

  // IMPORT button handler: paste dialog (textarea) → tolerant parse → labeled
  // entry list → click one → pre-validate → apply in-page. The entry click
  // validates FIRST (refusals keep the dialog open so another entry can be
  // tried); on admission it closes the dialog and the drawer (the Anchors
  // open idiom) and routes apply status to the Tabs drawer's Saved-Tabs
  // status line.
  // TIER-1 ROUTES (additive; the paste path is untouched): opts.prefillText
  // (+prefillSource/autoList) opens the dialog pre-filled from a file; the
  // "From file…" button reads a .json inline through openSavedTabsFileImport;
  // "Latest from dock" scans the last-used Anchor Dock through the server's
  // nodes cache (requestSavedTabsRecentDockRuns), lists its newest runs, and
  // loads the picked run's ```json payload into the SAME frozen listing path
  // (listBtn.click() — one parse, one entry list, one apply route).
  // @beacon[
  //   id=saved-tabs@open-import-dialog,
  //   role=function openSavedTabsImportDialog(opts),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs IMPORT entry point: paste dialog -> parseSavedTabsImport (tolerant; actionable throws) -> labeled entry list (savedTabsEntryLabel, followed in parentheses by the tab's saved name — its alias — when that differs; a spec-less entry WITH a saved name is a drivable 🏷️ NAME-ONLY row under an info bar at the top of the list — Go opens a plain workflowy.com tab and only sets its name, never a row-click apply, follow-up 2; an older payload's url shown, never applied — the drive opens plain workflowy.com, U02) -> click -> savedTabsValidateEntrySpec pre-validation (exact group_id, refusal keeps the dialog open) -> close/minimize -> applySavedTabsEntry into THIS tab's modal. Tier-1 additions: opts prefill/auto-list (file route), the From-file button (openSavedTabsFileImport inline), and Latest-from-dock (cache-render scan of the last-used dock's newest 'Saved Tabs Export' runs -> payload -> the SAME listing path). U01 additions (contract [ap:08ZEAO]): the header DELAY STEPPER — the saved_tabs_drive_delay_seconds extension option read from the page's merged mirror and written through the ONE writer persistMdPreviewSetting, clamped by the ONE authority GlimpseHotkeys.mergeExtensionSettings, usable during a drive — and endDriveConsole: after any drive's summary/aborted frame the dialog returns to its editable selection list with the SETTLED entries unticked (failed/cancelled/skipped stay ticked, so Go (N) re-drives the rest),
  // ]
  function openSavedTabsImportDialog(opts) {
    closeSavedTabsPopup();
    const dlgOpts = (opts && typeof opts === 'object') ? opts : {};

    const backdrop = document.createElement('div');
    backdrop.id = 'glimpse-saved-tabs-backdrop';
    backdrop.className = 'nx-backdrop';
    backdrop.addEventListener('click', closeSavedTabsPopup);

    const pop = document.createElement('div');
    pop.id = 'glimpse-saved-tabs-popup';
    // "The Rail": the dialog wears the deck's surface (glimpse-ui.css .nx-dialog)
    // and follows its theme; the DOM skeleton below is unchanged.
    pop.className = 'nx-dialog nx-float';
    try { pop.setAttribute('data-theme', (typeof GlimpseUI !== 'undefined' && GlimpseUI.themeName) ? GlimpseUI.themeName() : 'light'); } catch (e) { /* ignore */ }
    pop.style.width = '780px';
    pop.addEventListener('click', (ev) => ev.stopPropagation());

    const header = document.createElement('div');
    header.className = 'nx-dialog-head';
    const title = document.createElement('div');
    title.className = 'nx-dialog-title';
    title.textContent = 'Saved tabs \u2014 import';
    const closeBtn = document.createElement('button');
    closeBtn.textContent = '\u2715';
    closeBtn.title = 'Close (Esc)';
    closeBtn.className = 'nx-iconbtn nx-dialog-close';
    closeBtn.addEventListener('click', closeSavedTabsPopup);
    // Inter-tab delay stepper (U01, Dan): the saved_tabs_drive_delay_seconds
    // extension option, adjustable here without the Options page. Reads the
    // page's merged settings mirror; writes through the ONE page->SW settings
    // writer (persistMdPreviewSetting -> set_extension_setting); clamps through
    // the ONE clamp authority (GlimpseHotkeys.mergeExtensionSettings). Live
    // during a drive: the running drive re-reads the value at its next gap.
    const delayCtl = document.createElement('span');
    delayCtl.className = 'nx-dialog-stepper';
    delayCtl.title = 'Pause between opening one tab and the next during a drive '
      + '(extension option saved_tabs_drive_delay_seconds, default 5 s, 0\u201360; also '
      + 'on the extension Options page). A change takes effect at the next tab, even mid-drive.';
    const delayLabel = document.createElement('span');
    delayLabel.textContent = 'Delay between tabs';
    const delayVal = document.createElement('span');
    const readDelay = () => {
      const v = Number(extensionSettings && extensionSettings.saved_tabs_drive_delay_seconds);
      return Number.isFinite(v) ? v : 0;
    };
    const paintDelay = () => { delayVal.textContent = readDelay() + ' s'; };
    const mkDelayStep = (glyph, delta, tip) => {
      const b = document.createElement('button');
      b.textContent = glyph;
      b.title = tip;
      b.className = 'nx-btn is-ghost';
      b.addEventListener('click', () => {
        if (typeof GlimpseHotkeys === 'undefined' || !GlimpseHotkeys.mergeExtensionSettings) return;
        const cur = readDelay();
        const next = GlimpseHotkeys.mergeExtensionSettings({
          saved_tabs_drive_delay_seconds: cur + delta,
        }).saved_tabs_drive_delay_seconds;
        if (next !== cur) persistMdPreviewSetting('saved_tabs_drive_delay_seconds', next);
        paintDelay();
      });
      return b;
    };
    const delayDown = mkDelayStep('\u2212', -1, 'One second less (0 = no delay).');
    const delayUp = mkDelayStep('+', 1, 'One second more (maximum 60).');
    delayCtl.appendChild(delayLabel);
    delayCtl.appendChild(delayDown);
    delayCtl.appendChild(delayVal);
    delayCtl.appendChild(delayUp);
    paintDelay();
    // header: title · delay stepper · ✕ (the stepper lives INSIDE the header
    // so the pop's child order — header, help, textarea, status, buttons,
    // body, drive footer — is unchanged).
    header.appendChild(title);
    header.appendChild(delayCtl);
    header.appendChild(closeBtn);
    pop.appendChild(header);

    const help = document.createElement('div');
    help.textContent = 'Paste the saved-tabs JSON (the array the Export button copied), load it '
      + 'From file\u2026, or pull the Latest from dock (the last-used Anchor Dock\u2019s newest '
      + '"' + SAVED_TABS_DOCK_RUN_PREFIX + '" runs \u2014 pick the dock via the Tabs drawer\u2019s '
      + 'Pick dock button). Then click an entry to apply it to THIS tab\u2019s Reader \u2014 or tick '
      + 'entries and click Go to DRIVE them: one NEW tab per ticked entry (sequential), '
      + 'each named by its saved alias, each modal loading its saved render \u2014 this tab '
      + 'stays the progress console. Cancel stops the drive IMMEDIATELY (tabs already '
      + 'opened stay open), and afterwards the list is live again with the settled entries '
      + 'unticked so Go re-drives the rest. The Delay stepper at the top sets the pause '
      + 'between tab opens. Applying renders the FULL document, then RE-SELECTS any saved '
      + 'row-focus \u2014 a saved row that no longer exists falls back to the full document, '
      + 'never fails the import. A saved page url (older exports carry one) is IGNORED \u2014 '
      + 'driven tabs open at plain workflowy.com and then load the saved render; '
      + 'slice entries are pre-validated against this browser\u2019s slice-group definitions.';
    help.className = 'nx-dialog-hint';
    pop.appendChild(help);

    const ta = document.createElement('textarea');
    ta.rows = 6;
    ta.placeholder = 'Paste the saved-tabs JSON here — a [{ alias, title, url, spec }, …] array, '
      + 'a single { alias, title, url, spec } entry, or one bare render_spec blob…';
    ta.className = 'nx-textarea';
    pop.appendChild(ta);

    const status = document.createElement('div');
    status.className = 'nx-dialog-status';
    const dialogStatus = (msg, ok) => {
      status.textContent = msg || '';
      status.style.color = (ok === undefined) ? '#aaa' : (ok ? '#7ec87e' : '#e08a8a');
    };
    pop.appendChild(status);

    const btnRow = document.createElement('div');
    btnRow.className = 'nx-dialog-foot';
    const mkBtn = (label, tip) => {
      const b = document.createElement('button');
      b.textContent = label;
      b.title = tip;
      b.className = 'nx-btn';
      return b;
    };
    const pasteBtn = mkBtn('Paste', 'Read the clipboard into the box (or just Ctrl+V).');
    const fileBtn = mkBtn('From file\u2026', 'Pick a saved-tabs .json file (the Export popup\u2019s Shift+click output) — its bytes load into the box and list automatically through the SAME tolerant parse.');
    const recentBtn = mkBtn('Latest from dock', 'Scan the last-used Anchor Dock (Tabs drawer \u2192 Saved tabs \u2192 Pick dock) through the server\u2019s nodes cache and list its newest "' + SAVED_TABS_DOCK_RUN_PREFIX + '" runs, newest-first by Workflowy created date; click one to load its payload entries.');
    const listBtn = mkBtn('List entries', 'Parse the pasted JSON and list the saved tabs.');
    btnRow.appendChild(pasteBtn);
    btnRow.appendChild(fileBtn);
    btnRow.appendChild(recentBtn);
    btnRow.appendChild(listBtn);
    pop.appendChild(btnRow);

    const body = document.createElement('div');
    body.className = 'nx-dialog-list';
    body.style.maxHeight = '34vh';
    body.style.display = 'none';
    pop.appendChild(body);

    // ── Tier-2 DRIVE footer (unit T2B, spec [ap:7S217K] §9): the multi-select
    // controls + Go + Cancel — the export popup's idiom (P12), hidden until
    // entries are listed. The dialog BECOMES the drive console while a drive
    // runs (per-entry state rows + Cancel); the single-entry row-click apply
    // is untouched (§9.2-6a).
    const driveFooter = document.createElement('div');
    driveFooter.className = 'nx-dialog-foot';
    driveFooter.style.display = 'none';
    pop.appendChild(driveFooter);
    const driveAllBtn = mkBtn('Select All', 'Tick every drivable entry \u2014 full-spec and \uD83C\uDFF7\uFE0F name-only (greyed rows can never be driven).');
    const driveNoneBtn = mkBtn('Select None', 'Untick every entry.');
    const driveSpacer = document.createElement('span');
    driveSpacer.className = 'nx-spacer';
    const driveCancelBtn = mkBtn('Cancel', 'Stop the drive NOW: the entry in flight is interrupted (its tab stays open) and the rest are reported skipped-cancelled; the list then becomes editable again. Posts saved_tabs_drive_cancel ONCE, then disables.');
    const driveGoBtn = mkBtn('Go (0)', 'Drive the ticked entries: one NEW tab per entry, sequential, each named by its saved alias and loading its saved render — this tab stays the progress console. Tabs open at plain workflowy.com (any saved page url is ignored) in the drive window — the previous drive\u2019s window when it is still open, otherwise a new one. Duplicate non-empty aliases inside the selection refuse the drive.');
    driveCancelBtn.style.display = 'none';
    driveCancelBtn.disabled = true;
    driveFooter.appendChild(driveAllBtn);
    driveFooter.appendChild(driveNoneBtn);
    driveFooter.appendChild(driveSpacer);
    driveFooter.appendChild(driveCancelBtn);
    driveFooter.appendChild(driveGoBtn);

    // Per-listing drive state (§9.9 permitted internals): the selection Set
    // (row indices), rebuilt by every List-entries run.
    let driveListState = null;
    const setDriveConsoleMode = (active, drivenSet) => {
      ta.disabled = active;
      [pasteBtn, fileBtn, recentBtn, listBtn].forEach((b) => { b.disabled = active; });
      driveAllBtn.disabled = active;
      driveNoneBtn.disabled = active;
      driveGoBtn.style.display = active ? 'none' : '';
      driveCancelBtn.style.display = active ? '' : 'none';
      driveCancelBtn.disabled = !active;
      driveCancelBtn.style.opacity = active ? '1' : '0.5';
      const s = driveListState;
      if (s) {
        s.rowRecs.forEach((r, i) => {
          r.cb.disabled = active ? true : !r.drivable;
          r.el.style.pointerEvents = active ? 'none' : '';
          // U01: while driving, a row in this drive's set starts with a CLEAN
          // state line; otherwise the line is LEFT EXACTLY AS IT IS — so the
          // outcome of the last drive that included the row stays readable
          // after the drive ends (the dialog is given back, §6.4.2).
          if (active && drivenSet && drivenSet.has(i)) {
            r.stateEl.textContent = '';
            r.stateEl.style.display = 'block';
          }
        });
      }
    };
    // U01: the drive ended (summary or aborted) — give the dialog back. Entries
    // that SETTLED are unticked (done); failed / cancelled / skipped ones stay
    // ticked, so Go (N) re-drives exactly the rest. Everything is editable again.
    const endDriveConsole = (settledListIdx) => {
      const s = driveListState;
      if (s && Array.isArray(settledListIdx)) {
        settledListIdx.forEach((i) => {
          s.driveSelected.delete(i);
          if (s.rowRecs[i]) s.rowRecs[i].cb.checked = false;
        });
      }
      setDriveConsoleMode(false, null);
      if (s) s.refreshGoLabel();
    };
    driveAllBtn.addEventListener('click', () => {
      const s = driveListState;
      if (!s) return;
      s.rowRecs.forEach((r, i) => {
        if (r.drivable) { s.driveSelected.add(i); r.cb.checked = true; }
      });
      s.refreshGoLabel();
    });
    driveNoneBtn.addEventListener('click', () => {
      const s = driveListState;
      if (!s) return;
      s.rowRecs.forEach((r) => { r.cb.checked = false; });
      s.driveSelected.clear();
      s.refreshGoLabel();
    });
    driveGoBtn.addEventListener('click', async () => {
      const s = driveListState;
      if (!s) return;
      // Go-time validation BEFORE any bridge traffic (§9.2-2): non-empty
      // selection; duplicate non-empty aliases refuse the drive (D3).
      const sel = Array.from(s.driveSelected).sort((a, b) => a - b);
      if (!sel.length) {
        dialogStatus('Tick at least one entry to drive, then Go — or click an entry to apply just that one.');
        return;
      }
      const verdict = savedTabsDriveValidateSelection(s.entries, sel);
      if (!verdict.ok) {
        dialogStatus('\u26A0 ' + verdict.error, false);
        return;
      }
      await openSavedTabsDriveConsole({
        entries: s.entries,
        rowRecs: s.rowRecs,
        pop,
        cancelBtn: driveCancelBtn,
        dialogStatus,
        setDriveConsoleMode,
        endConsole: endDriveConsole,
      }, sel);
    });
    driveCancelBtn.addEventListener('click', () => {
      const s = savedTabsDriveConsoleSession;
      if (!s || s.cancelPosted) return;
      s.cancelPosted = true;
      cancelSavedTabsDrive(s.drive_id);
      driveCancelBtn.disabled = true;
      driveCancelBtn.style.opacity = '0.5';
      dialogStatus('Stopping now — the in-flight entry is interrupted; the list becomes editable when the drive reports back.');
    });

    pasteBtn.addEventListener('click', () => {
      if (navigator.clipboard && navigator.clipboard.readText) {
        navigator.clipboard.readText().then(
          (text) => { ta.value = text; dialogStatus('Clipboard pasted — now click List entries.'); },
          (err) => {
            dialogStatus('Could not read the clipboard'
              + ((err && err.message) ? ' (' + err.message + ')' : '')
              + ' — paste into the box with Ctrl+V instead.', false);
          }
        );
      } else {
        dialogStatus('Clipboard read is unavailable here — paste into the box with Ctrl+V.', false);
      }
    });

    fileBtn.addEventListener('click', () => {
      // Tier-1 file route (3a): the SAME picker+reader as the widget's
      // Shift+click (openSavedTabsFileImport), reading inline — the file's
      // bytes land in the box and auto-list through the SAME frozen path.
      openSavedTabsFileImport({
        onText: (text, fname) => {
          ta.value = text;
          dialogStatus('Loaded file "' + fname + '" \u2014 listing entries\u2026');
          listBtn.click();
        },
        onError: (msg) => dialogStatus('\u26A0 ' + msg, false),
      });
    });

    recentBtn.addEventListener('click', async () => {
      // Tier-1 dock route (3c): scan the last-used Anchor Dock's children
      // through the server's nodes cache (read-only; nothing painted), list
      // the newest runs, and load the picked run's payload into the SAME
      // frozen listing path.
      dialogStatus('Scanning the last-used Anchor Dock\u2026');
      const scan = await requestSavedTabsRecentDockRuns();
      if (!scan.ok) {
        dialogStatus('\u26A0 ' + scan.error, false);
        return;
      }
      const dockLabel = scan.dock.name || scan.dock.uuid.slice(0, 8);
      body.textContent = '';
      if (!scan.runs.length) {
        body.style.display = 'block';
        const empty = document.createElement('div');
        empty.textContent = 'No "' + SAVED_TABS_DOCK_RUN_PREFIX + '" Anchor Points '
          + 'under dock "' + dockLabel + '".';
        empty.className = 'nx-empty';
        body.appendChild(empty);
        dialogStatus('\u26A0 No matching runs under dock "' + dockLabel + '" \u2014 nothing '
          + 'was applied. (Widget dock-save ships after the 3d ruling; until then an '
          + 'agent can capture a run in the canonical format: name starting "'
          + SAVED_TABS_DOCK_RUN_PREFIX + '", payload in a ```json fence.)', false);
        return;
      }
      scan.runs.forEach((run) => {
        const el = document.createElement('div');
        el.className = 'nx-dialog-row is-clickable';
        const labelLine = document.createElement('div');
        labelLine.textContent = '\uD83D\uDDD3 ' + run.name;
        labelLine.className = 'nx-dialog-label';
        const detailLine = document.createElement('div');
        const when = (run.created != null)
          ? new Date(run.created * 1000).toLocaleString()
          : ((run.modified != null)
            ? 'no created date \u00B7 modified ' + new Date(run.modified * 1000).toLocaleString()
            : 'no timestamp');
        detailLine.textContent = 'created: ' + when + '  \u00B7  ' + run.uuid.slice(0, 8)
          + '  \u00B7  click to load its entries';
        detailLine.className = 'nx-dialog-detail';
        const runText = document.createElement('div');
        runText.className = 'nx-dialog-text';
        runText.appendChild(labelLine);
        runText.appendChild(detailLine);
        el.appendChild(runText);
        el.title = 'Load this dock run\u2019s saved-tabs payload and list its entries.';
        el.addEventListener('click', async () => {
          dialogStatus('Loading "' + run.name + '"\u2026');
          const got = await requestSavedTabsDockRunPayload(run.uuid);
          if (!got.ok) {
            dialogStatus('\u26A0 ' + got.error, false);
            return;
          }
          ta.value = got.text;
          // The FROZEN Tier-0 listing path takes over: same parse, same entry
          // rows, same click-to-apply; its own status line ("Parsed N
          // entries…" / the parse error) is the final word.
          listBtn.click();
        });
        body.appendChild(el);
      });
      body.style.display = 'block';
      dialogStatus('Found ' + scan.runs.length + ' saved-tab run'
        + (scan.runs.length === 1 ? '' : 's') + ' under dock "' + dockLabel
        + '" \u2014 newest first (Workflowy created date). Click one to load its entries.', true);
    });

    listBtn.addEventListener('click', () => {
      let parsed;
      try {
        parsed = parseSavedTabsImport(ta.value);
      } catch (e) {
        body.style.display = 'none';
        body.textContent = '';
        driveFooter.style.display = 'none';
        dialogStatus('Import parse failed: '
          + ((e && e.message) ? e.message : 'invalid JSON') + '. Nothing was applied.', false);
        return;
      }
      const entries = parsed.entries;
      body.textContent = '';
      if (!entries.length) {
        driveFooter.style.display = 'none';
        body.style.display = 'block';
        const empty = document.createElement('div');
        empty.textContent = 'Parsed 0 entries — nothing to apply.';
        empty.className = 'nx-empty';
        body.appendChild(empty);
        dialogStatus('Parsed 0 entries.', false);
        return;
      }
      // Tier-2 (unit T2B): per-listing selection state — keyed by ROW INDEX
      // (§9.1); a fresh listing resets it. The export popup's idiom (P12).
      const driveSelected = new Set();
      const rowRecs = [];
      const refreshGoLabel = () => {
        driveGoBtn.textContent = 'Go (' + driveSelected.size + ')';
        driveGoBtn.style.opacity = driveSelected.size ? '1' : '0.5';
      };
      driveListState = { entries, rowRecs, driveSelected, refreshGoLabel };
      // Follow-up 2 (Dan, [ap:DLGU66]): an entry with NO spec object but a
      // saved name (alias) is NAME-ONLY (🏷️): drivable — the drive opens plain
      // workflowy.com and only sets the tab name — never applied in THIS tab.
      // A spec-less entry with no name stays greyed (it would do nothing).
      const isNameOnly = (e) => !!e && !e.valid
        && typeof e.alias === 'string' && !!e.alias.trim();
      if (entries.some(isNameOnly)) {
        // The info bar at the TOP of the checklist, only when one is present.
        const info = document.createElement('div');
        info.textContent = '\uD83C\uDFF7\uFE0F These don\u2019t have a saved specification, so they will be '
          + 'imported simply to set the target tab name.';
        info.className = 'nx-dialog-info';
        body.appendChild(info);
      }
      entries.forEach((entry, entryIndex) => {
        const nameOnly = isNameOnly(entry);
        const drivable = entry.valid || nameOnly;
        const el = document.createElement('div');
        el.setAttribute('data-entry-index', String(entryIndex));
        el.className = 'nx-dialog-row';
        // The drive checkbox: UNCHECKED by default (a drive is opt-in — U8);
        // an invalid entry can never be driven (disabled — the export-popup
        // idiom). Ticking NEVER applies — the row's text click still does
        // (§9.2-6a); the checkbox's own click must not bubble into it.
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.disabled = !drivable;
        cb.checked = false;
        cb.title = entry.valid
          ? 'Tick to include this entry in a drive (Go opens one NEW tab per ticked entry).'
          : (nameOnly
            ? 'Name only: tick and Go to open a NEW plain workflowy.com tab with this saved name (there is no render to apply).'
            : 'This entry has no spec object - it cannot be applied or driven.');
        cb.addEventListener('click', (ev) => { ev.stopPropagation(); });
        cb.addEventListener('change', () => {
          if (cb.checked) driveSelected.add(entryIndex);
          else driveSelected.delete(entryIndex);
          refreshGoLabel();
        });
        const textCol = document.createElement('div');
        textCol.className = 'nx-dialog-text';
        const labelLine = document.createElement('div');
        labelLine.textContent = nameOnly
          ? ('\uD83C\uDFF7\uFE0F ' + entry.alias.trim())
          : ((entry.valid ? '\u25B8 ' : '\u2715 ') + savedTabsEntryLabel(entry));
        labelLine.className = 'nx-dialog-label' + (entry.valid ? '' : (nameOnly ? ' is-warn' : ' is-bad'));
        // U02 follow-up (Dan): the tab's SAVED NAME — its alias, the name the
        // drive gives the new tab — in parentheses to the RIGHT of the label
        // (the label itself stays exactly as it was). Shown only when it adds
        // something: non-empty and different from the label (a raw_root
        // entry's label already is its alias). Display only.
        const savedName = (typeof entry.alias === 'string') ? entry.alias.trim() : '';
        if (!nameOnly && savedName && savedName !== savedTabsEntryLabel(entry)) {
          const nameSpan = document.createElement('span');
          nameSpan.textContent = '  (' + savedName + ')';
          nameSpan.className = 'nx-dialog-sub';
          nameSpan.title = 'The tab\u2019s saved name \u2014 a driven tab opens with this name.';
          labelLine.appendChild(nameSpan);
        }
        const detailBits = [];
        if (entry.valid && entry.spec) detailBits.push(savedTabsSpecKind(entry.spec));
        if (nameOnly) detailBits.push('name only \u2014 no saved specification; Go opens a plain workflowy.com tab with this name');
        else if (!entry.valid) detailBits.push(entry.invalid_reason);
        if (entry.alias) detailBits.push('alias: ' + entry.alias);
        else if (entry.title) detailBits.push('title: ' + entry.title);
        if (entry.url) detailBits.push(entry.url);
        const detailLine = document.createElement('div');
        detailLine.textContent = detailBits.join('  \u00B7  ');
        detailLine.className = 'nx-dialog-detail';
        // The drive-state line: hidden until this dialog becomes the console.
        const stateEl = document.createElement('div');
        stateEl.className = 'nx-dialog-state';
        stateEl.style.display = 'none';
        textCol.appendChild(labelLine);
        textCol.appendChild(detailLine);
        textCol.appendChild(stateEl);
        el.appendChild(cb);
        el.appendChild(textCol);
        if (entry.valid) {
          el.className = 'nx-dialog-row is-clickable';
          el.title = 'Click to apply this saved tab to THIS tab\u2019s Reader (full document; saved focus dropped).';
          el.addEventListener('click', () => {
            // Admission FIRST (pre-validation refusal keeps the dialog open so
            // another entry can be tried); on admission, close the dialog + the
            // drawer (the Anchors open idiom) and apply with status on the Tabs line.
            const check = savedTabsValidateEntrySpec(entry);
            if (!check.ok) {
              dialogStatus('\u26A0 ' + check.error, false);
              return;
            }
            const label = savedTabsEntryLabel(entry);
            closeSavedTabsPopup();
            try { _minimizeUuidNavigatorWidget(); } catch (e) { /* ignore */ }
            setSavedTabsStatus('Applying "' + label + '"\u2026', true);
            applySavedTabsEntry(entry, {
              onStatus: (msg, ok) => setSavedTabsStatus(msg, ok),
            });
          });
        } else if (nameOnly) {
          // Name-only: no row-click apply (nothing to apply to THIS tab).
          el.title = 'Name only \u2014 tick it and Go: a NEW plain workflowy.com tab opens with this name.';
        } else {
          el.style.opacity = '0.62';
        }
        body.appendChild(el);
        rowRecs.push({ el, cb, textCol, stateEl, entry, drivable,
          label: nameOnly ? entry.alias.trim() : savedTabsEntryLabel(entry) });
      });
      body.style.display = 'block';
      driveFooter.style.display = 'flex';
      refreshGoLabel();
      const validCount = entries.filter((e) => e.valid).length;
      const nameOnlyCount = entries.filter(isNameOnly).length;
      dialogStatus('Parsed ' + entries.length + ' entr' + (entries.length === 1 ? 'y' : 'ies')
        + ' (' + validCount + ' applicable'
        + (nameOnlyCount ? (', ' + nameOnlyCount + ' \uD83C\uDFF7\uFE0F name-only') : '') + ') — click one to apply it to THIS tab, or tick several and Go (N) to drive them into NEW tabs.', true);
    });

    glimpseFloatLayer().appendChild(backdrop);
    glimpseFloatLayer().appendChild(pop);
    savedTabsPopupEscHandler = (ev) => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeSavedTabsPopup(); }
    };
    document.addEventListener('keydown', savedTabsPopupEscHandler, true);

    // Tier-1 prefill (the file route): bytes loaded from a file ride the SAME
    // textarea + parse + listing as a paste. autoList runs the frozen List
    // entries handler once; its status line ("Parsed N entries…" / the parse
    // error) is the final word either way.
    if (typeof dlgOpts.prefillText === 'string' && dlgOpts.prefillText) {
      ta.value = dlgOpts.prefillText;
      dialogStatus('Loaded from ' + (dlgOpts.prefillSource || 'file')
        + (dlgOpts.autoList ? ' \u2014 listing entries\u2026' : '.'));
      if (dlgOpts.autoList) listBtn.click();
    }
  }

  // ── Saved Tabs TIER-2 DRIVE UI (unit T2B, spec [ap:7S217K] §6/§9) ──
  // The ORIGIN-tab half of the multi-tab drive: the import-dialog multi-select
  // + Go, the saved_tabs_drive_request sender, the ONE progress branch's
  // painter, and the cancel sender. The SW drives (T2A); this UI only posts
  // bridge kinds and paints what the SW pushes — progress is PUSHED, never
  // polled (§9.9); the Saved-Tabs status line is written ONLY through
  // setSavedTabsStatus (the ONE writer, P11); the drive never applies here —
  // the NEW tab's receiver applies through the ONE shared funnel (§6).

  // Go-time validation (§9.2-2, D3) — PURE: a non-empty selection is required;
  // duplicate NON-EMPTY aliases inside the selection refuse the drive, each
  // offender named (two new tabs sharing one broker alias would make
  // target_tab routing first-match-ambiguous — §12 item 5). Empty aliases are
  // exempt: unnamed entries stay unnamed (D3).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.savedTabsDriveValidateSelection-p8bl,
  //   role=__lambdao_1.savedTabsDriveValidateSelection,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function savedTabsDriveValidateSelection(entries, selectedIndices) {
    const sel = Array.isArray(selectedIndices) ? selectedIndices : [];
    if (!sel.length) {
      return { ok: false, error: 'Tick at least one entry to drive.' };
    }
    const seen = new Set();
    const dups = [];
    sel.forEach((i) => {
      const e = (entries && entries[i] && typeof entries[i] === 'object') ? entries[i] : {};
      const alias = (typeof e.alias === 'string') ? e.alias.trim() : '';
      if (!alias) return;
      if (seen.has(alias)) {
        if (dups.indexOf(alias) < 0) dups.push(alias);
      } else {
        seen.add(alias);
      }
    });
    if (dups.length) {
      return {
        ok: false,
        error: 'Duplicate alias' + (dups.length === 1 ? '' : 'es') + ' in the selection: '
          + dups.join(', ') + ' \u2014 two new tabs would share one broker alias '
          + '(first-match routing becomes ambiguous). Deselect entries until no '
          + 'duplicates remain, then Go again.',
      };
    }
    return { ok: true };
  }

  // Ask the SW to START a drive (kind 'saved_tabs_drive_request' —
  // extension-INTERNAL; never touches the broker WebSocket, A2). Promise
  // wrapper over the requestSavedTabsCollection bridge idiom (P10):
  // postMessage with a correlationId + a transient sw-to-page listener + a
  // widget-side timeout. The SW answers IMMEDIATELY — an acceptance ack only
  // (§6; outcomes arrive as saved_tabs_drive_progress); resolves the bridge
  // response payload { ok, drive_id?, error? } — never throws.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestSavedTabsDrive-kuf8,
  //   role=__lambdao_1.requestSavedTabsDrive,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function requestSavedTabsDrive(entries, driveId) {
    return new Promise((resolve) => {
      const corr = 'svtabsdrv-' + Date.now().toString(36) + '-'
        + Math.random().toString(36).slice(2, 8);
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve({ ok: false, error: 'no response from the extension (timed out)' });
      }, 12000);  // the SW's ack is IMMEDIATE; this outlasts any SW wake
      function onResp(ev) {
        if (ev.source !== window) return;
        const m = ev.data;
        if (!m || m[BRIDGE_SENTINEL] !== true || m.direction !== 'sw-to-page') return;
        if (m.correlationId !== corr) return;
        const p = m.payload || {};
        if (p.type !== 'bridge_response') return;
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve(p);
      }
      try {
        window.addEventListener('message', onResp);
        window.postMessage({
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'saved_tabs_drive_request',
          correlationId: corr,
          payload: { drive_id: driveId, entries },
        }, '*');
      } catch (e) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          try { window.removeEventListener('message', onResp); } catch (e2) { /* ignore */ }
          resolve({ ok: false, error: String(e) });
        }
      }
    });
  }

  // Cancel (U01 — stops the drive IMMEDIATELY): fire-and-forget — no response
  // is defined (§6); the drive's own summary reports the cancellation, the
  // in-flight entry interrupted (its tab stays open). The cancel-once flag
  // lives on the console session (§9.9).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.cancelSavedTabsDrive-ngng,
  //   role=__lambdao_1.cancelSavedTabsDrive,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function cancelSavedTabsDrive(driveId) {
    try {
      window.postMessage({
        [BRIDGE_SENTINEL]: true,
        direction: 'page-to-sw',
        kind: 'saved_tabs_drive_cancel',
        payload: { drive_id: driveId },
      }, '*');
    } catch (e) { /* best effort — the SW's state is the ground truth */ }
  }

  // @beacon[
  //   id=saved-tabs@drive-console,
  //   role=async function openSavedTabsDriveConsole(ctx, selectedIndices),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs Tier-2 DRIVE console opener (page world of the ORIGIN tab, spec [ap:7S217K] §6/§9, unit T2B; U01 per contract [ap:08ZEAO]): build the drive entries in LIST order with each spec BY OBJECT IDENTITY from the parsed payload (A1/G4 — never cloned, re-keyed or mutated), mint the drive_id, turn the import dialog into the drive console, and post saved_tabs_drive_request through the requestSavedTabsCollection bridge idiom (P10); a refused ack ({ok:false} — the SW's remaining refusals, or the 12 s no-response timeout) paints LOUDLY in the dialog + the ONE status writer and REVERTS to the selection list; the SW never refuses because another drive runs — a concurrent request SUPERSEDES it, and the accepted status surfaces the ack's superseded_drive_id when one was stopped first; an acceptance registers the module console session (the dialog row map keyed by drive entry_index + the cancel-once flag + U01's sel (drive entry -> list row), settled (entry indices that settled) and endConsole (gives the dialog back when the drive ends) — permitted internals) that handleSavedTabsDriveProgress paints into,
  // ]
  async function openSavedTabsDriveConsole(ctx, selectedIndices) {
    const sel = (Array.isArray(selectedIndices) ? selectedIndices.slice() : [])
      .sort((a, b) => a - b);
    const driveEntries = sel.map((i) => {
      const e = (ctx.entries && ctx.entries[i] && typeof ctx.entries[i] === 'object')
        ? ctx.entries[i] : {};
      return {
        alias: (typeof e.alias === 'string') ? e.alias : '',
        title: (typeof e.title === 'string') ? e.title : '',
        url: (typeof e.url === 'string') ? e.url : '',
        spec: e.spec,   // BY OBJECT IDENTITY (A1/G4) — the drive never reads it
      };
    });
    const driveId = 'std-' + Date.now().toString(36) + '-'
      + Math.random().toString(36).slice(2, 8);
    // §9.2-2: the dialog becomes the drive console, then the request is posted.
    ctx.setDriveConsoleMode(true, new Set(sel));
    ctx.dialogStatus('Requesting the drive\u2026');
    const ack = await requestSavedTabsDrive(driveEntries, driveId);
    if (!ack || ack.ok !== true) {
      const err = (ack && ack.error) ? String(ack.error) : 'no response from the extension';
      // §9.2-5: a refused drive request paints LOUDLY — and the console
      // reverts to the selection list so the selection can be re-posted.
      ctx.dialogStatus('\u26A0 Saved-tabs drive refused: ' + err, false);
      setSavedTabsStatus('\u26A0 Saved-tabs drive refused: ' + err, false);
      ctx.setDriveConsoleMode(false, null);
      return false;
    }
    // Acceptance: register the console session the progress branch paints
    // into. The SW acks BEFORE the drive starts (the acceptance ack is
    // synchronous), so no progress frame can arrive first; the drive
    // entry_index keys the row map (§6). U01 session fields: sel (drive
    // entry index -> list row index), settled (drive entry indices that
    // settled) and endConsole (gives the dialog back when the drive ends).
    const rows = new Map();
    sel.forEach((listIdx, driveIdx) => { rows.set(driveIdx, ctx.rowRecs[listIdx]); });
    savedTabsDriveConsoleSession = {
      drive_id: (typeof ack.drive_id === 'string' && ack.drive_id) ? ack.drive_id : driveId,
      pop: ctx.pop,
      rows,
      entries: driveEntries,
      total: driveEntries.length,
      sel,
      settled: new Set(),
      cancelPosted: false,
      cancelBtn: ctx.cancelBtn,
      dialogStatus: ctx.dialogStatus,
      endConsole: (typeof ctx.endConsole === 'function') ? ctx.endConsole : null,
    };
    // U01: Cancel stops the drive IMMEDIATELY; when this request superseded
    // an earlier drive that was still running, say so (the ack's honest
    // superseded_drive_id signal, §5.3).
    let acceptedMsg = 'Drive accepted \u2014 running sequentially, one new tab per entry. '
      + 'Cancel stops it immediately (its tab stays open).';
    if (typeof ack.superseded_drive_id === 'string' && ack.superseded_drive_id) {
      acceptedMsg += ' An earlier drive that was still running was stopped first.';
    }
    ctx.dialogStatus(acceptedMsg, true);
    setSavedTabsStatus('\u23F3 Saved-tabs drive started \u00B7 0/' + driveEntries.length
      + ' \u2014 progress paints here and in the dialog.', true);
    return true;
  }

  // The ONE progress branch's painter (§9.2-3/4/5): per-entry frames update
  // the matching dialog row's state line AND ride through setSavedTabsStatus
  // (the ONE writer); the summary paints counts + named failures and REMAINS
  // on the status line after the dialog closes. Frames are gated on the
  // session's drive_id — a stale or foreign drive never paints.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.handleSavedTabsDriveProgress-jcvc,
  //   role=__lambdao_1.handleSavedTabsDriveProgress,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function handleSavedTabsDriveProgress(p) {
    const s = savedTabsDriveConsoleSession;
    if (!s || !p || p.drive_id !== s.drive_id) return;
    const total = (typeof p.total === 'number') ? p.total : s.total;
    if (p.kind === 'entry') {
      const idx = p.entry_index;
      const state = String(p.state || '');
      const name = (typeof p.name === 'string' && p.name) ? p.name : ('entry ' + (idx + 1));
      const glyph = (state === 'settled') ? '\u2713'
        : (state === 'failed') ? '\u26A0'
        : (state === 'skipped-cancelled') ? '\u2298' : '\u25B8';
      const color = (state === 'settled') ? '#7ec87e'
        : (state === 'failed') ? '#e08a8a'
        : (state === 'skipped-cancelled') ? '#e0a060' : '#9ecbff';
      const row = (s.rows && typeof s.rows.get === 'function') ? s.rows.get(idx) : null;
      // U01: a settled drive entry is REMEMBERED so the dialog can untick it
      // when the drive ends (the endConsole call in the summary/aborted
      // branches below).
      if (state === 'settled' && typeof idx === 'number' && s.settled) s.settled.add(idx);
      // Dialog rows live inside the dialog (§9.2-6c); once the dialog closes,
      // the status line alone carries the drive (§9.2-3). U01: the detail
      // appends for EVERY state that carries one (e.g. the delaying state's
      // wait seconds), not only failures.
      if (row && row.stateEl && s.pop && s.pop.isConnected) {
        row.stateEl.textContent = glyph + ' ' + state
          + (p.detail ? (' \u2014 ' + p.detail) : '');
        row.stateEl.style.color = color;
        row.stateEl.style.display = 'block';
      }
      const n = (typeof idx === 'number') ? (idx + 1) : '?';
      if (state === 'failed') {
        setSavedTabsStatus('\u26A0 Saved-tabs drive \u00B7 ' + n + '/' + total
          + ' FAILED: ' + name + ' \u2014 ' + (p.detail || 'failed'), false);
      } else if (state === 'settled') {
        setSavedTabsStatus('\u2713 Saved-tabs drive \u00B7 ' + n + '/' + total
          + ' settled: ' + name, true);
      } else if (state === 'skipped-cancelled') {
        setSavedTabsStatus('\u2298 Saved-tabs drive \u00B7 ' + n + '/' + total
          + ' skipped-cancelled: ' + name, true);
      } else {
        setSavedTabsStatus('\u23F3 Saved-tabs drive \u00B7 ' + n + '/' + total
          + ' \u2014 ' + state + ': ' + name, true);
      }
      return;
    }
    if (p.kind === 'summary') {
      const applied = (typeof p.applied === 'number') ? p.applied : 0;
      const failedList = Array.isArray(p.failed) ? p.failed : [];
      const skipped = (typeof p.skipped === 'number') ? p.skipped : 0;
      let msg = '\u2713 Saved-tabs drive complete \u2014 ' + applied + ' applied';
      if (failedList.length) {
        msg += ' \u00B7 \u26A0 ' + failedList.length + ' failed: '
          + failedList.map((f) => {
            const frec = (f && typeof f === 'object') ? f : {};
            return (frec.name || '?') + ' (' + (frec.phase || '?')
              + (frec.reason ? (' \u2014 ' + frec.reason) : '') + ')';
          }).join('; ');
      }
      if (skipped) msg += ' \u00B7 ' + skipped + ' skipped-cancelled';
      const okFinal = failedList.length === 0;
      // The summary REMAINS on the status line after the dialog closes (§9.2-3).
      setSavedTabsStatus(msg, okFinal);
      // U01: give the dialog back — the settled entries are unticked, the rest
      // stay ticked, everything is editable again; the DIALOG message (not the
      // status line) ends with the resume hint.
      const settledListIdx = Array.from(s.settled || [])
        .map((d) => (s.sel || [])[d]).filter((x) => typeof x === 'number');
      if (typeof s.endConsole === 'function') s.endConsole(settledListIdx);
      if (typeof s.dialogStatus === 'function') {
        s.dialogStatus(msg + ' The list is live again: settled entries were unticked '
          + '\u2014 Go re-drives whatever is still ticked.', okFinal);
      }
      if (s.cancelBtn) { s.cancelBtn.disabled = true; s.cancelBtn.style.opacity = '0.5'; }
      savedTabsDriveConsoleSession = null;   // G8: nothing left to paint into
      return;
    }
    if (p.kind === 'aborted') {
      const msg = '\u26A0 Saved-tabs drive ABORTED \u2014 '
        + (p.detail || 'the drive was interrupted; re-run the remaining entries');
      setSavedTabsStatus(msg, false);
      // U01: an aborted drive gives the dialog back exactly like a summary —
      // the interrupted and remaining entries stay ticked for a re-Go.
      const settledListIdx = Array.from(s.settled || [])
        .map((d) => (s.sel || [])[d]).filter((x) => typeof x === 'number');
      if (typeof s.endConsole === 'function') s.endConsole(settledListIdx);
      if (typeof s.dialogStatus === 'function') {
        s.dialogStatus(msg + ' The list is live again: settled entries were unticked '
          + '\u2014 Go re-drives whatever is still ticked.', false);
      }
      if (s.cancelBtn) { s.cancelBtn.disabled = true; s.cancelBtn.style.opacity = '0.5'; }
      savedTabsDriveConsoleSession = null;
    }
  }

  // ── Saved Tabs TIER-1 (file + Anchor-Dock routes, Dan 2026-09) ──────────
  // ONE payload format everywhere: the file and dock routes carry the EXACT
  // bytes buildSavedTabsExportJson produces (the ONE serializer — never a
  // second one), and every import route (paste / file / dock) feeds the SAME
  // tolerant parseSavedTabsImport. Retrieval for the dock routes goes through
  // the SERVER + the /nodes-export cache (the existing render_slice_modal
  // wire action via requestSliceModalRender — read-only, nothing painted),
  // never by scraping the DOM.
  //
  // DOCK-SAVE (the mutation) IS DELIBERATELY NOT WIRED: discovery found NO
  // existing client→server action that creates a Workflowy node (the wire's
  // mutation actions are mutate_node_tags / merge_slice_groups — tags+config
  // on EXISTING nodes — and the CARTO job family, which edits EXISTING mapped
  // nodes beside disk writes; the central capture impl
  // _anchor_point_capture_impl is reachable only through the MCP boundary).
  // A dock save would need a NEW server wire action riding that impl →
  // stop-and-wait per the program's standing rules. The CANONICAL DOCK-RUN
  // FORMAT below is what it will write once ruled (and what agents/Dan can
  // capture by hand today so the read side is testable):
  //   name:  "Saved Tabs Export — YYYY-MM-DD HH:MM — N tabs" (a leading
  //          [ap:…] bracket and/or emojis are allowed before the prefix;
  //          free text is allowed after it — the prefix match is startsWith)
  //   note:  a short saved-tabs message, then the canonical payload inside a
  //          ```json fence. The fence keeps the bytes intact through the
  //          render composer (fence-aware hazard-fencing passes it verbatim)
  //          and makes extraction deterministic.
  // RECENCY: Workflowy `created` (preferred over `modified` — Dan's ruling),
  // joined onto the render rows server-side from the /nodes-export cache.
  // LAST-USED DOCK: page-world localStorage (beside the anchor-drawer /
  // slice-apply opts precedent keys) — ephemeral by design, deliberately NOT
  // the extension settings blob.

  const SAVED_TABS_DOCK_RUN_PREFIX = 'Saved Tabs Export';
  const SAVED_TABS_RECENT_RUN_LIMIT = 10;

  // @beacon[
  //   id=saved-tabs@last-dock-storage,
  //   slice_labels=nexus--explorer,
  //   kind=span,
  //   comment=Last-used Anchor Dock memory for the Saved-Tabs dock routes: ONE localStorage key (glimpse_saved_tabs_last_dock — page-world localStorage beside the anchor-drawer/slice-apply opts precedent; deliberately NOT the extension settings blob) + tolerant read/write helpers storing {uuid, name, saved_at}. Ephemeral by design (Dan: fine if lost); the storage object is injected for unit tests and defaults to localStorage.,
  // ]
  const SAVED_TABS_LAST_DOCK_KEY = 'glimpse_saved_tabs_last_dock';

  // Read the remembered last-used dock. Tolerant: absent / corrupt JSON /
  // a record without a usable uuid all return null — the caller turns that
  // into the actionable "pick a dock first" message, never a throw.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.savedTabsReadLastDock-572b,
  //   role=__lambdao_1.savedTabsReadLastDock,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function savedTabsReadLastDock(storage) {
    try {
      const raw = (storage || localStorage).getItem(SAVED_TABS_LAST_DOCK_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return null;
      const uuid = (typeof parsed.uuid === 'string') ? parsed.uuid.trim() : '';
      if (!uuid) return null;
      return {
        uuid: uuid,
        name: (typeof parsed.name === 'string') ? parsed.name : '',
        saved_at: (typeof parsed.saved_at === 'string') ? parsed.saved_at : '',
      };
    } catch (e) {
      return null;
    }
  }

  // Remember `dock` ({uuid, name}) as the last-used dock. Best-effort like
  // the precedent keys (a storage failure returns false; the UI says so).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.savedTabsWriteLastDock-hvxy,
  //   role=__lambdao_1.savedTabsWriteLastDock,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function savedTabsWriteLastDock(storage, dock) {
    const uuid = (dock && typeof dock.uuid === 'string') ? dock.uuid.trim() : '';
    if (!uuid) return false;
    const value = {
      uuid: uuid,
      name: (dock && typeof dock.name === 'string') ? dock.name : '',
      saved_at: new Date().toISOString(),
    };
    try {
      (storage || localStorage).setItem(SAVED_TABS_LAST_DOCK_KEY, JSON.stringify(value));
      return true;
    } catch (e) {
      return false;
    }
  }
  // @beacon-close[
  //   id=saved-tabs@last-dock-storage,
  // ]

  // Timestamped export filename (the sliceGroupsExportFilename idiom):
  // glimpse-saved-tabs-YYYYMMDD-HHMMSS.json — local time, zero-padded. The
  // FILE route downloads exactly the clipboard route's bytes under this name.
  function savedTabsExportFilename() {
    const d = new Date();
    const p = (n) => String(n).padStart(2, '0');
    return 'glimpse-saved-tabs-'
      + d.getFullYear() + p(d.getMonth() + 1) + p(d.getDate()) + '-'
      + p(d.getHours()) + p(d.getMinutes()) + p(d.getSeconds()) + '.json';
  }

  // Strip the leading decoration a dock-run AP name may carry before the
  // identification prefix is matched: an optional [ap:CORE] bracket and the
  // leading emoji/pictograph run (Dan: "strip leading emojis before
  // matching"), in EITHER order (loop both strippers to a fixed point), then
  // trim. PURE; text after the prefix is deliberately preserved (Dan: "let
  // me append text after the prefix").
  function savedTabsStripNameDecoration(name) {
    let s = String(name == null ? '' : name);
    const apBracket = /^\s*\[ap:[0-9A-Za-z_-]+\]\s*/;
    // Extended_Pictographic + skin-tone modifiers + VS16/ZWJ + whitespace.
    // Deliberately NOT \p{Emoji_Component}: that class includes digits and
    // would eat a leading timestamp ("2026-09-14 …").
    const emojiRun = /^[\p{Extended_Pictographic}\p{Emoji_Modifier}\uFE0F\u200D\s]+/u;
    let prev = null;
    while (prev !== s) {
      prev = s;
      s = s.replace(apBracket, '');
      s = s.replace(emojiRun, '');
    }
    return s.trim();
  }

  // @beacon[
  //   id=saved-tabs@pick-recent-dock-runs,
  //   role=function savedTabsPickRecentDockRuns(rows, limit),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs dock-scan kernel (PURE): render_slice_modal rows of the remembered dock -> its DIRECT children (depth===1) whose name matches the 'Saved Tabs Export' prefix after savedTabsStripNameDecoration, newest-first by Workflowy `created` (preferred over `modified`; undated rows sort last, stable in document order), capped at ~10. Works at the DOCK level — never remembers an AP.,
  // ]
  function savedTabsPickRecentDockRuns(rows, limit) {
    const list = Array.isArray(rows) ? rows : [];
    const max = (typeof limit === 'number' && limit > 0)
      ? limit : SAVED_TABS_RECENT_RUN_LIMIT;
    const matches = [];
    for (const r of list) {
      if (!r || typeof r !== 'object') continue;
      if (r.depth !== 1) continue;  // DIRECT children of the dock only
      const uuid = (typeof r.uuid === 'string') ? r.uuid.trim() : '';
      if (!uuid) continue;
      const stripped = savedTabsStripNameDecoration(r.name);
      if (!stripped.startsWith(SAVED_TABS_DOCK_RUN_PREFIX)) continue;
      matches.push({
        uuid: uuid,
        name: String(r.name == null ? '' : r.name),
        created: (typeof r.created === 'number' && Number.isFinite(r.created))
          ? r.created : null,
        modified: (typeof r.modified === 'number' && Number.isFinite(r.modified))
          ? r.modified : null,
      });
    }
    // Recency: prefer `created` (Dan's ruling); fall back to `modified` when
    // created is absent; neither sorts LAST. Array.prototype.sort is stable,
    // so equal/undated runs keep document order.
    const ts = (m) => (m.created != null
      ? m.created
      : ((m.modified != null) ? m.modified : -Infinity));
    matches.sort((a, b) => ts(b) - ts(a));
    return matches.slice(0, max);
  }

  // E3 adapter for the dock route's BARE-payload rescue ([ap:DW0GV8] §3):
  // the candidate top-level bare JSON values ([...] or {...}) inside a
  // dock-run AP's COMPOSED markdown, in document order — the client port of
  // the E1 estate parser's bare-value scan (glimpse_estate_payload
  // ._scan_bare_json_values), bounded at the same 24 candidates.
  // String-aware balanced scan: a bracket inside a JSON string never moves
  // the depth; an opener whose value never balances is skipped (the scan
  // resumes one char later). PURE — it only LOCATES candidate bytes; the
  // GRAMMAR they must satisfy lives in the ONE tolerant parser
  // (parseSavedTabsImport), never here.
  function savedTabsBareJsonCandidates(text) {
    const out = [];
    const n = text.length;
    for (let i = 0; i < n && out.length < 24; i++) {
      const open = text[i];
      if (open !== '[' && open !== '{') continue;
      const close = (open === '[') ? ']' : '}';
      let depth = 0;
      let inStr = false;
      let esc = false;
      for (let j = i; j < n; j++) {
        const ch = text[j];
        if (inStr) {
          if (esc) esc = false;
          else if (ch === '\\') esc = true;
          else if (ch === '"') inStr = false;
          continue;
        }
        if (ch === '"') { inStr = true; continue; }
        if (ch === open) depth++;
        else if (ch === close) {
          depth--;
          if (depth === 0) { out.push(text.slice(i, j + 1)); i = j; break; }
        }
      }
    }
    return out;
  }

  // @beacon[
  //   id=saved-tabs@extract-payload-from-markdown,
  //   role=function savedTabsExtractPayloadFromMarkdown(markdown),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Extract the canonical saved-tabs payload from a dock-run AP's COMPOSED markdown (the raw_root render the cache path returns) — the TOLERANT grammar (E3, [ap:DW0GV8] §3 — the SAME grammar the paste import and the E1 estate parser glimpse_estate_payload use): (1) the FIRST ```json fenced block, inner bytes verbatim (fence-aware CommonMark-ish scan mirroring the server's hazard-fencer: closing fence = same char, length >= opening; the composer passes existing fences through verbatim — hazard-fencing is fence-aware, heading-rewrite only touches #-lines outside fences — so the payload bytes survive the round trip); (2) ELSE the note's text as a BARE payload — the first balanced bare JSON value (savedTabsBareJsonCandidates) that the ONE existing tolerant parser (parseSavedTabsImport) ACCEPTS, strict parse first then ONE U+00A0→space retry (the Workflowy note-editor paste mangling, Ledger ST-007), returned in the form that parses so the listing path re-parses byte-cleanly; (3) null when NOTHING parseable exists — the caller surfaces an actionable message and applies NOTHING.,
  // ]
  function savedTabsExtractPayloadFromMarkdown(markdown) {
    if (typeof markdown !== 'string' || !markdown) return null;
    const lines = markdown.split('\n');
    const openRe = /^ {0,3}(`{3,}|~{3,})[ \t]*json[ \t]*$/i;
    const closeRe = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;
    for (let i = 0; i < lines.length; i++) {
      const m = openRe.exec(lines[i]);
      if (!m) continue;
      const fenceChar = m[1][0];
      const fenceLen = m[1].length;
      const inner = [];
      for (let j = i + 1; j < lines.length; j++) {
        const cm = closeRe.exec(lines[j]);
        if (cm && cm[1][0] === fenceChar && cm[1].length >= fenceLen) {
          return inner.join('\n');
        }
        inner.push(lines[j]);
      }
      // Unterminated fence — not a well-formed payload block. E3: fall
      // THROUGH to the bare rescue below instead of giving up here.
    }
    // (2) BARE rescue (E3) — no well-formed fenced block exists, so the
    // note's own text is tried as the payload: each balanced bare JSON
    // candidate rides the EXISTING tolerant parser (parseSavedTabsImport —
    // the ONE grammar, no second parser), strict first, then ONE
    // U+00A0→space retry (ST-007). The first candidate it ACCEPTS wins and
    // is returned in the form that parses (verbatim when strict succeeds,
    // the repaired text when the retry fired) so the listing path's own
    // parseSavedTabsImport re-parses byte-cleanly.
    const candidates = savedTabsBareJsonCandidates(markdown);
    for (let k = 0; k < candidates.length; k++) {
      const candidate = candidates[k];
      try {
        parseSavedTabsImport(candidate);
        return candidate;
      } catch (e) { /* not a saved-tabs payload — try the ST-007 repair */ }
      if (candidate.indexOf('\u00A0') !== -1) {
        const repaired = candidate.replace(/\u00A0/g, ' ');
        try {
          parseSavedTabsImport(repaired);
          return repaired;
        } catch (e) { /* still not a payload — move to the next candidate */ }
      }
    }
    return null;
  }

  // @beacon[
  //   id=saved-tabs@recent-dock-scan,
  //   role=async function requestSavedTabsRecentDockRuns(),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs "most recent from the last-used Anchor Dock" SCAN (read-only): savedTabsReadLastDock -> requestSliceModalRender(makeRawRootRenderSpec(dock, headings_only)) — the EXISTING cache-render wire action through the client's ONE spec factory, nothing painted, no DOM scraping — -> savedTabsPickRecentDockRuns over the reply's rows (which carry the server-joined created/modified stamps). Actionable {ok:false,error} on no remembered dock / transport failure / unresolvable dock; {ok:true,dock,runs} otherwise (runs may be empty — the caller says so).,
  // ]
  async function requestSavedTabsRecentDockRuns() {
    const dock = savedTabsReadLastDock(localStorage);
    if (!dock) {
      return {
        ok: false,
        error: 'no last-used Anchor Dock remembered \u2014 pick one first '
          + '(Tabs drawer \u2192 Saved tabs \u2192 Pick dock).',
      };
    }
    let res = null;
    try {
      res = await requestSliceModalRender(
        makeRawRootRenderSpec(dock.uuid, { headings_only: true, sort_by: 'none' }),
        { renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS }
      );
    } catch (e) {
      return {
        ok: false,
        error: 'dock scan failed: ' + ((e && e.message) ? e.message : String(e)),
      };
    }
    if (!res || res.success !== true || !Array.isArray(res.rows)) {
      const detail = (res && res.error)
        ? String(res.error)
        : 'server unavailable, timed out, or the dock UUID no longer resolves '
          + 'in the nodes cache (pick the dock again)';
      return {
        ok: false,
        error: 'dock scan failed: ' + detail
          + ' \u2014 dock "' + (dock.name || dock.uuid) + '".',
      };
    }
    return {
      ok: true,
      dock: dock,
      runs: savedTabsPickRecentDockRuns(res.rows, SAVED_TABS_RECENT_RUN_LIMIT),
    };
  }

  // Fetch ONE dock run's payload bytes: a raw_root cache render of the AP
  // (full document — the note carries the payload as a ```json block or a
  // bare JSON array), then savedTabsExtractPayloadFromMarkdown (the E3
  // tolerant grammar). Read-only; nothing painted.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestSavedTabsDockRunPayload-dhlh,
  //   role=__lambdao_1.requestSavedTabsDockRunPayload,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  async function requestSavedTabsDockRunPayload(runUuid) {
    let res = null;
    try {
      res = await requestSliceModalRender(
        makeRawRootRenderSpec(runUuid, {}),
        { renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS }
      );
    } catch (e) {
      return {
        ok: false,
        error: 'loading the run failed: ' + ((e && e.message) ? e.message : String(e)),
      };
    }
    if (!res || res.success !== true || typeof res.markdown !== 'string') {
      const detail = (res && res.error)
        ? String(res.error)
        : 'server unavailable, timed out, or the run UUID no longer resolves '
          + 'in the nodes cache';
      return { ok: false, error: 'loading the run failed: ' + detail + '.' };
    }
    const text = savedTabsExtractPayloadFromMarkdown(res.markdown);
    if (text == null) {
      return {
        ok: false,
        error: 'that Anchor Point carries no parseable saved-tabs payload '
          + '(expected the canonical dock-run format \u2014 a ```json block '
          + 'or the bare JSON array) \u2014 nothing was applied.',
      };
    }
    return { ok: true, text: text };
  }

  // @beacon[
  //   id=saved-tabs@open-dock-picker,
  //   role=async function openSavedTabsDockPicker(opts),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs Anchor-Dock PICKER (read-only, 3b): requestAnchorListForWidget — the Anchors drawer's OWN server-computed nested inventory (list_anchors_for_widget; NO parallel inventory, NO new server surface) — rendered in the SAME nested DFS order/indent as the Anchors drawer; click a Dock to remember it as the last-used dock (savedTabsWriteLastDock → localStorage), the scan target of the "Latest from dock" import route and the save target once dock-save ships. Show/hide-local toggle mirrors the Anchors-drawer precedent. Rows paint ⭐ from the server-supplied is_favorite (kept OUT of nameStr, which the tooltip/status/last-used text reuse); the Favorites only ON/OFF toggle re-requests with favorites_only — the picker's default lives HERE, once: OFF (full inventory — the picker selects ANY Dock; the Anchors drawer is the shortlist browser), and the server-composed favorites_notice paints verbatim when present.,
  // ]
  async function openSavedTabsDockPicker(opts) {
    const o = opts || {};
    closeSavedTabsPopup();
    setSavedTabsStatus('Loading Anchor Docks\u2026', true);
    // The picker's favoritesOnly default lives HERE, once (the
    // Anchors drawer's single-default precedent): OFF — the
    // picker selects ANY Dock to save as a tab, so it keeps the full
    // inventory by default (its pre-favorites behaviour, purely additive);
    // the in-popup toggle narrows to the ⭐ shortlist. (The Anchors drawer,
    // the shortlist browser, defaults TRUE instead.)
    const favoritesOnly = !!o.favoritesOnly;
    const res = await requestAnchorListForWidget({
      showLocalAnchors: !!o.showLocalAnchors,
      favoritesOnly: favoritesOnly,
      treeView: true,
      includeRawText: false,
    });
    if (!res || res.success !== true) {
      const msg = (res && res.error) ? res.error : 'server unavailable or timed out';
      setSavedTabsStatus('Dock picker failed: ' + msg, false);
      return;
    }
    showSavedTabsDockPickerPopup(res, !!o.showLocalAnchors, favoritesOnly);
  }

  // The dock-picker popup (showSavedTabsExportPopup chrome; rows in the
  // server's nested DFS order with the Anchors drawer's indent idiom).
  // Click a row = remember that dock. Display: name + first 8 chars of the
  // UUID (optional per the contract, included for disambiguation). Rows
  // paint ⭐ from the server-supplied is_favorite; the header carries the
  // show-local toggle AND a Favorites only ON/OFF toggle (both re-request
  // carrying EACH OTHER's state, the Unit-4 J6 mutual-preservation fix);
  // the server-composed favorites_notice paints verbatim when present.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.showSavedTabsDockPickerPopup-lknn,
  //   role=__lambdao_1.showSavedTabsDockPickerPopup,
  //   slice_labels=saved-tabs,
  //   kind=ast,
  // ]
  function showSavedTabsDockPickerPopup(res, showLocalAnchors, favoritesOnly) {
    closeSavedTabsPopup();

    const backdrop = document.createElement('div');
    backdrop.id = 'glimpse-saved-tabs-backdrop';
    backdrop.className = 'nx-backdrop';
    backdrop.addEventListener('click', closeSavedTabsPopup);

    const pop = document.createElement('div');
    pop.id = 'glimpse-saved-tabs-popup';
    // "The Rail": the dialog wears the deck's surface (glimpse-ui.css .nx-dialog)
    // and follows its theme; the DOM skeleton below is unchanged.
    pop.className = 'nx-dialog nx-float';
    try { pop.setAttribute('data-theme', (typeof GlimpseUI !== 'undefined' && GlimpseUI.themeName) ? GlimpseUI.themeName() : 'light'); } catch (e) { /* ignore */ }
    pop.style.width = '780px';
    pop.addEventListener('click', (ev) => ev.stopPropagation());

    const header = document.createElement('div');
    header.className = 'nx-dialog-head';
    const title = document.createElement('div');
    title.className = 'nx-dialog-title';
    title.textContent = 'Saved tabs \u2014 pick the last-used Anchor Dock';
    const headerControls = document.createElement('span');
    headerControls.className = 'nx-actions';
    const showLocalActive = !!showLocalAnchors;
    const favoritesOnlyActive = !!favoritesOnly;
    const showLocalBtn = document.createElement('button');
    showLocalBtn.textContent = 'Local';
    showLocalBtn.title = 'Include local (hidden) Docks — the Anchors drawer’s Local toggle.';
    showLocalBtn.className = 'nx-btn' + (showLocalActive ? ' is-on' : '');
    showLocalBtn.addEventListener('click', () => {
      closeSavedTabsPopup();
      // Carry the current favorites state so the two toggles never reset
      // each other (the Unit-4 J6 fix: either one re-requests with BOTH
      // flags explicit).
      openSavedTabsDockPicker({ showLocalAnchors: !showLocalActive, favoritesOnly: favoritesOnlyActive });
    });
    // Favorites only / All toggle. Same close-and-re-request idiom as the
    // show-local toggle above (itself the Anchors drawer's favorites-toggle
    // precedent): flips favorites_only on a fresh request, carrying the
    // show-local state so the two toggles never reset each other. NOT
    // persisted (the show-local precedent); the picker defaults OFF — the
    // full inventory (it selects ANY Dock; the Anchors drawer is the
    // shortlist browser). Server needs nothing: favorites_only:true already
    // returns the shortlist plus favorites_fallback + favorites_notice.
    const favoritesBtn = document.createElement('button');
    favoritesBtn.textContent = 'Favorites';
    favoritesBtn.title = 'Toggle between the ⭐ favorites shortlist and the full Dock inventory. Not saved; the picker opens on the full inventory by default.';
    favoritesBtn.className = 'nx-btn' + (favoritesOnlyActive ? ' is-on' : '');
    favoritesBtn.addEventListener('click', () => {
      closeSavedTabsPopup();
      openSavedTabsDockPicker({ favoritesOnly: !favoritesOnlyActive, showLocalAnchors: showLocalActive });
    });
    const closeBtn = document.createElement('button');
    closeBtn.textContent = '\u2715';
    closeBtn.title = 'Close (Esc)';
    closeBtn.className = 'nx-iconbtn nx-dialog-close';
    closeBtn.addEventListener('click', closeSavedTabsPopup);
    headerControls.appendChild(showLocalBtn);
    headerControls.appendChild(favoritesBtn);
    headerControls.appendChild(closeBtn);
    header.appendChild(title);
    header.appendChild(headerControls);
    pop.appendChild(header);

    const remembered = savedTabsReadLastDock(localStorage);
    const hint = document.createElement('div');
    hint.textContent = 'Click a Dock to remember it as the last-used dock '
      + '(this browser\u2019s localStorage \u2014 ephemeral, not an extension setting). '
      + 'The import dialog\u2019s "Latest from dock" scans its children for the newest '
      + '"' + SAVED_TABS_DOCK_RUN_PREFIX + '" AP.'
      + (remembered
        ? '  Currently remembered: ' + (remembered.name || remembered.uuid)
          + ' (' + remembered.uuid.slice(0, 8) + ').'
        : '');
    hint.className = 'nx-dialog-hint';
    pop.appendChild(hint);

    // Server-composed favorites notice (the zero-favorites fallback
    // sentence, which names the tag to use — the Anchors drawer's J6 paint).
    // Painted verbatim: the server owns the vocabulary (favorite_tag_hint),
    // the client classifies nothing. Absent on a null notice or a
    // pre-Unit-4 daemon reply: no line.
    const favoritesNotice = (res && typeof res.favorites_notice === 'string')
      ? res.favorites_notice.trim() : '';
    if (favoritesNotice) {
      const notice = document.createElement('div');
      notice.textContent = favoritesNotice;
      notice.className = 'nx-dialog-info';
      pop.appendChild(notice);
    }

    const body = document.createElement('div');
    body.style.flex = '1 1 auto';
    body.style.overflowY = 'auto';
    body.style.maxHeight = '56vh';
    body.style.padding = '4px';
    body.style.background = 'rgba(255,255,255,0.03)';
    body.style.border = '1px solid rgba(255,255,255,0.12)';
    body.style.borderRadius = '4px';
    pop.appendChild(body);

    // The SAME nested view/order the Anchors drawer gives: the
    // server-computed anchor_tree, walked DFS with the 16px-per-depth indent
    // (the drawer's idiom), rows clickable to SELECT (not open).
    const addRows = (children, depth) => {
      if (!Array.isArray(children)) return;
      children.forEach((node) => {
        const id = String((node && node.id) || '');
        const nameStr = String((node && node.name) || '(unnamed)')
          + ((node && node.is_local) ? '  [local]' : '');
        const row = document.createElement('div');
        row.className = 'nx-dialog-row is-center' + (id ? ' is-clickable' : '');
        row.style.paddingLeft = (6 + (depth * 16)) + 'px';
        const nameEl = document.createElement('span');
        // ⭐ paints before [local] (the server compact render's ⭐-before-Ⓛ
        // order, the Anchors drawer precedent) and stays OUT of
        // nameStr — that string is reused by the row tooltip and the
        // last-used status text below, where a star would leak. is_favorite
        // is absent on a pre-Unit-4 daemon reply, which simply paints no star.
        nameEl.textContent = String((node && node.name) || '(unnamed)')
          + ((node && node.is_favorite) ? ' ⭐' : '')
          + ((node && node.is_local) ? '  [local]' : '');
        nameEl.style.fontSize = '11px';
        nameEl.className = 'nx-dialog-label nx-dialog-text' + ((node && node.is_local) ? ' is-local' : '');
        nameEl.title = id ? ('Click to make this your last-used Saved-Tabs dock: ' + nameStr) : nameStr;
        row.appendChild(nameEl);
        const uuidEl = document.createElement('span');
        uuidEl.textContent = id.slice(0, 8);
        uuidEl.className = 'nx-mono nx-dialog-sub';
        row.appendChild(uuidEl);
        if (id) {
          row.addEventListener('click', () => {
            const ok = savedTabsWriteLastDock(localStorage, { uuid: id, name: String((node && node.name) || '') });
            closeSavedTabsPopup();
            setSavedTabsStatus(ok
              ? 'Last-used dock: ' + nameStr + ' (' + id.slice(0, 8) + ') \u2014 '
                + '"Latest from dock" import will scan it.'
              : 'Could not remember the dock (localStorage write failed).', ok);
          });
        } else {
          row.style.opacity = '0.6';
        }
        body.appendChild(row);
        if (node && node.children && node.children.length) addRows(node.children, depth + 1);
      });
    };
    if (res && res.anchor_tree && Array.isArray(res.anchor_tree.children)) {
      addRows(res.anchor_tree.children, 0);
    } else if (res && Array.isArray(res.sessions)) {
      // Flat fallback shape (the Anchors drawer tolerates it too).
      (res.sessions || []).forEach((s) => {
        addRows([{ id: (s && (s.id || s.uuid || s.node_id)) || '', name: (s && s.name) || '', is_local: !!(s && s.is_local), is_favorite: !!(s && s.is_favorite) }], 0);
      });
    }
    if (!body.children.length) {
      const empty = document.createElement('div');
      empty.textContent = '(no Anchor Docks returned by the server)';
      empty.className = 'nx-empty';
      body.appendChild(empty);
    }

    glimpseFloatLayer().appendChild(backdrop);
    glimpseFloatLayer().appendChild(pop);
    savedTabsPopupEscHandler = (ev) => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeSavedTabsPopup(); }
    };
    document.addEventListener('keydown', savedTabsPopupEscHandler, true);
  }

  // @beacon[
  //   id=saved-tabs@file-import,
  //   role=function openSavedTabsFileImport(opts),
  //   slice_labels=nexus--explorer,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs FILE-import route (3a): the slice-groups Import Shift+click file-picker idiom (transient input[type=file] + FileReader) feeding the SAME dialog and the SAME tolerant parseSavedTabsImport as the paste route — by default the file's bytes prefill the textarea and auto-list; an opts.onText/onError callback pair lets the already-open dialog read a file inline instead. One payload format everywhere: a file exported by the Export popup's Shift+click (the ONE serializer's bytes) re-imports here verbatim.,
  // ]
  function openSavedTabsFileImport(opts) {
    const o = (opts && typeof opts === 'object') ? opts : {};
    const fail = (msg) => {
      if (typeof o.onError === 'function') { try { o.onError(msg); return; } catch (e) { /* ignore */ } }
      setSavedTabsStatus(msg, false);
    };
    try {
      const inp = document.createElement('input');
      inp.type = 'file';
      inp.accept = '.json,application/json';
      inp.style.display = 'none';
      inp.addEventListener('change', () => {
        const file = inp.files && inp.files[0];
        if (!file) {
          try { document.body.removeChild(inp); } catch (e) { /* ignore */ }
          return;
        }
        const reader = new FileReader();
        reader.onload = () => {
          const text = String(reader.result || '');
          try { document.body.removeChild(inp); } catch (e) { /* ignore */ }
          if (typeof o.onText === 'function') {
            try { o.onText(text, file.name); } catch (e) { /* ignore */ }
            return;
          }
          openSavedTabsImportDialog({
            prefillText: text,
            prefillSource: 'file "' + file.name + '"',
            autoList: true,
          });
        };
        reader.onerror = () => {
          try { document.body.removeChild(inp); } catch (e) { /* ignore */ }
          fail('File import failed: could not read "' + file.name + '".');
        };
        reader.readAsText(file);
      });
      document.body.appendChild(inp);
      inp.click();
    } catch (e) {
      fail('File import failed: ' + ((e && e.message) ? e.message : String(e)));
    }
  }
  // ── END SAVED TABS ───────────────────────────────────────────────────────

  // ── Anchor views: persist / copy / export / import / status ──────────────
  // Parallel to the slice-group helpers above but for anchor views. Stored
  // in chrome.storage.local under ANCHOR_VIEWS_LOCAL_KEY via the SW message
  // kind 'set_anchor_views'. No active-view pointer is needed.

  // Trigger a browser download of `text` as `filename` (Dan, 2026). Backs the
  // Export button's Shift+click file-export path: Blob + object URL + a
  // transient <a download>, revoked right after the click.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.downloadTextFile,
  //   role=function downloadTextFile(text, filename),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Trigger a browser file download of a text blob (Blob+objectURL+transient <a download>); backs the Export button's Shift+click file-export path,
  // ]
  function downloadTextFile(text, filename) {
    const blob = new Blob([text], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename || 'export.json';
    a.style.display = 'none';
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      try { URL.revokeObjectURL(url); } catch (e) { /* ignore */ }
      try { document.body.removeChild(a); } catch (e) { /* ignore */ }
    }, 0);
  }

  // U7 ([ap:256S33]): the durable READ twin of persistExpandGroups — a
  // Promise wrapper over the same bridge idiom (postMessage with a
  // correlationId + a transient sw-to-page listener + a timeout, exactly like
  // requestSavedTabsCollection). Asks the SW's 'get_expand_groups' handler for
  // the CURRENT expand_groups/active_group from chrome.storage via
  // loadExtensionSettings() (the ONE merge authority, incl. its sync-migration
  // fallback — no new merge logic anywhere). Deliberately NOT sourced from the
  // in-memory extensionSettings mirror: the mirror is written by two
  // unsequenced paths (persistExpandGroups' synchronous self-update and the
  // late storage.onChanged broadcast echo adopted by adoptExtensionSettings),
  // so it can be transiently REVERTED — and the server's
  // get_slice_group_config read-modify-write merge base must be the durable
  // store every writer completes into, no matter which tab the broker routes
  // the read to. Resolves the bridge response payload
  // { ok, expand_groups?, active_group?, error? } — never throws; ok:false
  // means the caller fails loudly (NEVER a mirror fallback for group state).
  // The 10s timeout stays below the server's own 15s get_slice_group_config
  // transport timeout so the loud failure reply arrives before the server
  // gives up.
  function requestDurableExpandGroups() {
    return new Promise((resolve) => {
      const corr = 'getexp-' + Date.now().toString(36) + '-'
        + Math.random().toString(36).slice(2, 8);
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve({ ok: false, error: 'no response from the extension (timed out)' });
      }, 10000);
      function onResp(ev) {
        if (ev.source !== window) return;
        const m = ev.data;
        if (!m || m[BRIDGE_SENTINEL] !== true || m.direction !== 'sw-to-page') return;
        if (m.correlationId !== corr) return;
        const p = m.payload || {};
        if (p.type !== 'bridge_response') return;
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
        resolve(p);
      }
      try {
        window.addEventListener('message', onResp);
        window.postMessage({
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'get_expand_groups',
          correlationId: corr,
          payload: {},
        }, '*');
      } catch (e) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          try { window.removeEventListener('message', onResp); } catch (e2) { /* ignore */ }
          resolve({ ok: false, error: String(e) });
        }
      }
    });
  }

  // Persist the canonical expand_groups array + active_group id. Normalizes
  // through the shared helper first (so ids are back-filled and active_group
  // always resolves), updates extensionSettings in place, then persists the
  // defs to chrome.storage.LOCAL via the dedicated 'set_expand_groups' SW
  // handler (NOT the 8192-byte-capped sync SETTINGS blob) and round-trips the
  // ack so the widget can show a loud save-status line.
  // @beacon[
  //   id=auto-beacon@persistExpandGroups,
  //   role=function persistExpandGroups(groups, activeId),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Persist the whole expand_groups array + active_group id (normalized first) over the set_extension_setting bridge and update extensionSettings in place so F8 reacts on the next press,
  // ]
  function persistExpandGroups(groups, activeId) {
    let normGroups = groups;
    let normActive = activeId;
    try {
      if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.normalizeExpandGroups) {
        normGroups = GlimpseHotkeys.normalizeExpandGroups(groups);
        normActive = GlimpseHotkeys.resolveActiveGroupId(activeId, normGroups);
      }
    } catch (e) { /* fall back to raw inputs */ }
    if (!extensionSettings || typeof extensionSettings !== 'object') {
      extensionSettings = {};
    }
    extensionSettings.expand_groups = normGroups;
    extensionSettings.active_group = normActive;
    // Persist to chrome.storage.LOCAL via the dedicated 'set_expand_groups' SW
    // handler (NOT the sync 'set_extension_settings' path). Slice-group defs
    // were moved out of the 8192-byte-capped sync SETTINGS blob so a long tag
    // list no longer silently fails to persist (the old bug: the write failed
    // on quota, but this call was fire-and-forget so nobody saw it, and the
    // tags reverted to blank on the next storage re-read). We now round-trip
    // the SW ack via a correlationId and surface the outcome in the widget's
    // slice-group save-status line. It is still ATOMIC (one get->set of the
    // local key), so the active_group write can't clobber the expand_groups
    // write.
    const corr = 'expgrp-' + Date.now().toString(36) + '-'
      + Math.random().toString(36).slice(2, 8);
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
      showSliceGroupSaveStatus(false, 'no response from the extension (timed out)');
    }, 8000);
    function onResp(ev) {
      if (ev.source !== window) return;
      const m = ev.data;
      if (!m || m[BRIDGE_SENTINEL] !== true || m.direction !== 'sw-to-page') return;
      if (m.correlationId !== corr) return;
      const p = m.payload || {};
      if (p.type !== 'bridge_response') return;
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try { window.removeEventListener('message', onResp); } catch (e) { /* ignore */ }
      if (p.ok) showSliceGroupSaveStatus(true);
      else showSliceGroupSaveStatus(false, p.error || 'unknown error');
    }
    try {
      window.addEventListener('message', onResp);
      window.postMessage({
        [BRIDGE_SENTINEL]: true,
        direction: 'page-to-sw',
        kind: 'set_expand_groups',
        correlationId: corr,
        payload: { patch: { expand_groups: normGroups, active_group: normActive } },
      }, '*');
    } catch (e) {
      if (!settled) {
        settled = true;
        clearTimeout(timer);
        try { window.removeEventListener('message', onResp); } catch (e2) { /* ignore */ }
        showSliceGroupSaveStatus(false, String(e));
      }
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] persistExpandGroups failed:`, e);
    }
  }

  // Return a deep-ish copy of the current groups array (id/name kept, prefixes
  // copied) so edits never mutate the in-memory settings until we persist.
  // @beacon[
  //   id=auto-beacon@currentExpandGroupsCopy,
  //   role=function currentExpandGroupsCopy(),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Return a defensive copy of the current normalized expand groups (prefixes sliced) so drawer edits never mutate in-memory settings before persist,
  // ]
  function currentExpandGroupsCopy() {
    let groups = [];
    try {
      if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.normalizeExpandGroups) {
        groups = GlimpseHotkeys.normalizeExpandGroups(
          extensionSettings && extensionSettings.expand_groups);
      } else if (extensionSettings && Array.isArray(extensionSettings.expand_groups)) {
        groups = extensionSettings.expand_groups;
      }
    } catch (e) { /* ignore */ }
    return groups.map((g) => ({
      id: g.id, name: g.name,
      prefixes: Array.isArray(g.prefixes) ? g.prefixes.slice() : [],
      // root_uuid MUST be carried through here. This helper sits between
      // storage and BOTH the commit path (commitRoot) and the render path
      // (the Slices drawer). Omitting it made a pasted root UUID vanish
      // on blur: it persisted to storage fine (sanitizeExpandGroup preserves
      // it), but the table repainted from this root_uuid-less copy and the
      // field went empty. Mirror sanitizeExpandGroup's '' back-fill.
      root_uuid: (typeof g.root_uuid === 'string') ? g.root_uuid : '',
      // description: same rule as root_uuid above — carry it through every
      // copy or an edit to name/prefixes/root would repaint the table from a
      // description-less copy and wipe the just-saved description. Mirror
      // sanitizeExpandGroup's '' back-fill.
      description: (typeof g.description === 'string') ? g.description : '',
      // default_sort_*: same preservation invariant as root_uuid/description.
      // Any group edit rewrites the whole array through persistExpandGroups;
      // if these fields are omitted from the defensive copy, an unrelated edit
      // would silently erase the saved per-slice default sort.
      default_sort_by: (
        g.default_sort_by === 'created' || g.default_sort_by === 'modified' || g.default_sort_by === 'none'
      ) ? g.default_sort_by : 'none',
      default_sort_direction: (g.default_sort_direction === 'desc') ? 'desc' : 'asc',
    }));
  }

  // @beacon[
  //   id=auto-beacon@currentActiveGroupId,
  //   role=function currentActiveGroupId(),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Resolve the current active-group id from extensionSettings via the shared helper (normalize + resolve-by-id), with a raw-field fallback,
  // ]
  function currentActiveGroupId() {
    try {
      if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.activeExpandPrefixesFromSettings) {
        const groups = GlimpseHotkeys.normalizeExpandGroups(
          extensionSettings && extensionSettings.expand_groups);
        return GlimpseHotkeys.resolveActiveGroupId(
          extensionSettings && extensionSettings.active_group, groups);
      }
    } catch (e) { /* ignore */ }
    return extensionSettings && extensionSettings.active_group;
  }

  // (Re)render the groups table body from current settings. Built as plain
  // rows of inputs; each input commits on change/blur by rewriting the whole
  // array via persistExpandGroups, then re-rendering. Small N (a handful of
  // groups), so full re-render on every edit is simplest and plenty fast.
  // Inject the one-time CSS keyframes for the slice-group row 'acted-on' glow.
  // ===========================================================================
  // NESTED SLICE-GROUP DISPLAY (Dan, 2026) -- the flat 25+ row list became
  // unmanageable, so the group NAME is now reinterpreted as a PIPE-DELIMITED
  // PATH that renders as a collapsible category tree. THIS IS A PURE DISPLAY
  // CONVENTION -- storage is UNCHANGED (still the flat expand_groups array in
  // chrome.storage.local; the server never reads the path structure). Syntax:
  //   * LEAF (a real slice group): 'nexus|glimpse|extension' -> nested under
  //     categories nexus > glimpse; leaf name shown = last segment. A trailing
  //     '[n]' on the LAST segment sets the leaf's order among its siblings.
  //   * EXPANDER (a category definition): a LEADING '[n]' marks the whole row
  //     as a category header, NOT a real slice group -- e.g. '[2]nexus' or
  //     '[1]nexus|glimpse'. The [n] is the order of that category's terminal
  //     segment among ITS siblings. Its stored prefixes/tags are hidden while
  //     it is an expander (rename off the leading [n] and they reappear).
  // Sibling order at every level: index asc (negatives first, gaps fine);
  // unindexed sorts LAST, alphabetical; ties -> alpha then stable (array order).
  // Duplicate expander rows for one path: descendants attach to the SMALLEST
  // index; the rest render as empty headers (the visible 'delete me' signal).
  // ===========================================================================

  // Per-path EXPANSION state for the category tree (session-lived; a path in
  // the set is EXPANDED). Default = COLLAPSED (path absent) -- Dan wants the
  // tree to START fully collapsed so you zoom into just what you want, instead
  // of all 25+ groups exploded down to the deepest nesting on load.
  const sliceGroupExpandedPaths = new Set();

  // Parse a group NAME into { isExpander, segments (clean names), index }.
  // Leading [int] => expander/category row (index = terminal segment order).
  // Else a leaf; a trailing [int] on the last segment = that leaf's order.
  // An unparseable-integer bracket is NOT special (treated as literal text), so
  // '[foo]nexus' is just a normal group literally named '[foo]nexus'.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.parseSliceGroupName,
  //   role=function parseSliceGroupName(name),
  //   slice_labels=nexus--config,slices,
  //   kind=ast,
  //   comment=Parse a slice-group name into {isExpander,segments,index}: leading [n] => category/expander row (terminal order), else leaf with optional trailing [n] order on the last segment; pure display convention over the unchanged flat storage,
  // ]
  function parseSliceGroupName(name) {
    const raw = (typeof name === 'string') ? name : '';
    const lead = raw.match(/^\s*\[(-?\d+)\]\s*/);
    if (lead) {
      const rest = raw.slice(lead[0].length);
      const segments = rest.split('|').map((s) => s.trim());
      if (segments.length === 0 || (segments.length === 1 && segments[0] === '')) {
        // '[2]' with no path -> not a usable expander; keep it a plain group.
        return { isExpander: false, segments: [raw.trim()], index: null };
      }
      return { isExpander: true, segments: segments, index: parseInt(lead[1], 10) };
    }
    const parts = raw.split('|').map((s) => s.trim());
    let index = null;
    const last = parts.length ? parts[parts.length - 1] : '';
    const tm = last.match(/\[(-?\d+)\]\s*$/);
    if (tm) {
      index = parseInt(tm[1], 10);
      parts[parts.length - 1] = last.slice(0, tm.index).trim();
    }
    return { isExpander: false, segments: parts, index: index };
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.sliceGroupDisplayName,
  //   role=function sliceGroupDisplayName(name),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Compact-surface display name for a slice group: the SEMANTIC short name (final pipe segment, trailing [n] order index stripped) derived via the ONE grammar parser (parseSliceGroupName), so the dock status footer and the Apply toast read 'extension' instead of 'nexus|glimpse|extension [2]'. Display-only -- the authoritative render_scope keeps the full stored name; falls back to the trimmed raw name when no leaf can be derived (so malformed names still paint honestly).,
  // ]
  function sliceGroupDisplayName(name) {
    const raw = (typeof name === 'string') ? name : '';
    try {
      const p = parseSliceGroupName(raw);
      if (p && Array.isArray(p.segments) && p.segments.length) {
        const leaf = String(p.segments[p.segments.length - 1] || '').trim();
        if (leaf) return leaf;
      }
    } catch (e) { /* fall through to the raw name */ }
    return raw.trim();
  }

  // ── Slice-group APPLY options dialog (Dan, 2026) ───────────────────────
  // Persisted, GLOBAL (not per-group, not synced across machines) Apply-time
  // knobs behind the single per-row APPLY button. One tiny localStorage
  // record; read on dialog open, written on checkbox change. Semantics map
  // 1:1 onto the spec fields the shared apply path already threads:
  //   matchTitleBody (default false) -> matchScope 'name' (trailing tag region) vs 'name_and_note'
  //   descendThroughDocks (def true) -> descendPolicy 'all' vs 'stop_at_child_anchors'
  const SLICE_APPLY_OPTS_KEY = 'glimpse_slice_apply_options';
  function _readSliceApplyOptions() {
    const out = { matchTitleBody: false, descendThroughDocks: true };
    try {
      const raw = localStorage.getItem(SLICE_APPLY_OPTS_KEY);
      if (!raw) return out;
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.matchTitleBody === 'boolean') out.matchTitleBody = parsed.matchTitleBody;
        if (typeof parsed.descendThroughDocks === 'boolean') out.descendThroughDocks = parsed.descendThroughDocks;
      }
    } catch (e) { /* ignore — fall back to defaults */ }
    return out;
  }
  function _saveSliceApplyOptions(patch) {
    try {
      const next = _readSliceApplyOptions();
      if (patch && typeof patch === 'object') {
        if (typeof patch.matchTitleBody === 'boolean') next.matchTitleBody = patch.matchTitleBody;
        if (typeof patch.descendThroughDocks === 'boolean') next.descendThroughDocks = patch.descendThroughDocks;
      }
      localStorage.setItem(SLICE_APPLY_OPTS_KEY, JSON.stringify(next));
    } catch (e) { /* ignore — persistence is best-effort */ }
  }

  // ONE-TIME repair for the just-shipped coupling bug: the previous Anchors
  // popup wrote its traversal toggle into SLICE_APPLY_OPTS_KEY. On first load
  // after this fix, preserve that value as the Anchor popup's preference, then
  // restore the slice Apply traversal preference to its default (descend=true).
  // Presence of ANCHOR_POPUP_OPTS_KEY is the migration marker; after this one
  // pass the two settings are read and written independently forever.
  try {
    if (localStorage.getItem(ANCHOR_POPUP_OPTS_KEY) == null) {
      const contaminatedSliceOpts = _readSliceApplyOptions();
      localStorage.setItem(ANCHOR_POPUP_OPTS_KEY, JSON.stringify({
        descendThroughDocks: !!contaminatedSliceOpts.descendThroughDocks,
      }));
      if (contaminatedSliceOpts.descendThroughDocks === false) {
        _saveSliceApplyOptions({ descendThroughDocks: true });
      }
    }
  } catch (e) { /* ignore -- defaults remain safe */ }

  // Published handle consumed by the ONE early popup-keyboard dispatcher in
  // initializeUuidHoverHelper. `var` is intentional: it is safely hoisted
  // across this large IIFE and is null whenever the dialog is closed.
  var sliceApplyDialogState = null;

  // Close the open drawer after a slice Apply/Copy or an Anchor Dock open
  // fires: what you want next is the Reader, unobstructed. (A widget-era name:
  // tests pin its call order ahead of applySliceGroupIntoDock.)
  function _minimizeUuidNavigatorWidget() {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) GlimpseUI.closeDrawer(); } catch (e) { /* ignore — cosmetic */ }
  }

  // The Apply popover's 'Copy search terms' flow: the requestCompileSliceSearch
  // round-trip, the MANY/ROOT refusals and the clipboard fallback. `flash(txt)`
  // is supplied by the caller so feedback lands where the action was taken.
  function _copySliceGroupSearchString(gid, flash) {
    requestCompileSliceSearch(gid).then((res) => {
      if (!res || res.success !== true) {
        if (res && res.too_many_variants) {
          flash('MANY');
          try {
            console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Copy slice search refused: ${res.error || 'too many tag variants'}`);
            showDockToast(res.error || 'Too many tag variants to express as one Workflowy search.', 7000);
          } catch (e) { /* ignore */ }
          return;
        }
        if (res && res.variant_incomplete) {
          flash('ROOT');
          try {
            console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Copy slice search refused (variant-incomplete): ${res.error || 'no root UUID / cache miss'}`);
            showDockToast(res.error || 'Set the slice group\u2019s Root UUID (and refresh the cache) to copy a variant-complete search.', 7000);
          } catch (e) { /* ignore */ }
          return;
        }
        surfaceRenderFailure(res, { flash, fallbackMessage: 'Copy slice search failed (server unavailable or error).' });
        return;
      }
      const expr = (typeof res.expression === 'string') ? res.expression : '';
      if (!expr) {
        flash('\u2014');  // em-dash: nothing to copy
        try { showDockToast('This slice group has no search terms to copy.', 3500); } catch (e) { /* ignore */ }
        return;
      }
      const done = (ok) => {
        flash(ok ? '\u2713' : 'ERR');
        if (ok) {
          try { showDockToast('Copied slice-group search terms.', 2500); } catch (e) { /* ignore */ }
        } else {
          try { showDockToast('Could not copy the slice-group search terms.', 4000); } catch (e) { /* ignore */ }
        }
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(expr).then(
          () => done(true),
          () => fallbackCopy(expr, done)
        );
      } else {
        fallbackCopy(expr, done);
      }
    });
  }

  // Append one category EXPANDER header row (colSpan, indented by depth). A
  // real (stored) expander shows a dim/gray editable box holding the full path
  // string + a delete; a synthetic auto-vivified category (referenced by
  // descendants, no expander row of its own) shows just a dim italic label.
  // A duplicate (non-canonical) expander renders empty with a warning note.
  // `item` is a flattened display item from buildSliceGroupDisplayItems.
  // @carto-group id=client-group-8 label="Client group eight"

  // ── GENERIC NESTED DISPLAY BUILDER (Dan, 2026) ─────────────────────────
  // Extracted from buildSliceGroupDisplayItems so BOTH slice groups and
  // anchor views share the SAME nesting logic — no duplicated tree-walk that
  // can drift. The builder is parameterized by:
  //   * items       — the flat array of stored objects (slice groups or anchor
  //                   views). Each must have a `name` string.
  //   * parseName   — a function (name) -> { isExpander, segments, index }.
  //                   Slice groups and anchor views share the SAME path syntax
  //                   (pipe | = nesting; [n] = order), so both pass
  //                   parseSliceGroupName. Kept as a parameter for clarity.
  //   * expandedPaths — a Set of path-key strings; a path present is EXPANDED.
  //                     Slice groups pass sliceGroupExpandedPaths; anchor views
  //                     pass their own Set.
  //   * expandAll   — when true, ignore expandedPaths and show everything.
  // Returns a flat array of { kind:'leaf'|'expander', depth, name, group, ...
  // } in display order. Collapsed categories omit their descendants. Sibling
  // order: index asc (negatives first, gaps fine); unindexed last, alpha tie.
  // @beacon[
  //   id=auto-beacon@buildNestedDisplayItems,
  //   role=function buildNestedDisplayItems(items, parseName, expandedPaths, expandAll),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=GENERIC nested-display tree builder shared by slice groups AND anchor views. Walks the flat array, interprets each name as a pipe-delimited path via parseName, auto-vivifies intermediate category nodes, attaches leaves to their PARENT (not the leaf segment itself), and flattens to display order honoring per-path collapse. The ONE place nested-path display logic lives so the two sections can never drift.,
  // ]
  function buildNestedDisplayItems(items, parseName, expandedPaths, expandAll) {
    const makeNode = (nm, path) => ({
      name: nm, path: path, pathKey: path.join('|'),
      expanderDefs: [], leaves: [], children: new Map(),
    });
    const root = makeNode('', []);
    const walkCreate = (segs) => {
      let node = root;
      for (let i = 0; i < segs.length; i++) {
        const seg = segs[i];
        if (!node.children.has(seg)) {
          node.children.set(seg, makeNode(seg, node.path.concat([seg])));
        }
        node = node.children.get(seg);
      }
      return node;
    };
    items.forEach((g) => {
      const p = parseName(g.name);
      if (p.isExpander) {
        walkCreate(p.segments).expanderDefs.push({ group: g, index: p.index });
      } else if (p.segments.length <= 1) {
        root.leaves.push({ group: g, index: p.index, name: p.segments[0] || g.name });
      } else {
        const parent = walkCreate(p.segments.slice(0, p.segments.length - 1));
        parent.leaves.push({ group: g, index: p.index, name: p.segments[p.segments.length - 1] });
      }
    });

    const out = [];
    const emit = (node, depth) => {
      const entries = [];
      node.leaves.forEach((lf) => {
        entries.push({ kind: 'leaf', index: lf.index, name: lf.name, group: lf.group });
      });
      node.children.forEach((child) => {
        if (child.expanderDefs.length > 0) {
          let minIdx = null;
          child.expanderDefs.forEach((d) => {
            if (d.index != null && (minIdx === null || d.index < minIdx)) minIdx = d.index;
          });
          let canonAssigned = false;
          child.expanderDefs.forEach((d) => {
            const isCanon = (!canonAssigned && d.index === minIdx);
            if (isCanon) canonAssigned = true;
            entries.push({ kind: 'expander', index: d.index, name: child.name,
              group: d.group, childNode: isCanon ? child : null, duplicate: !isCanon,
              pathStr: child.pathKey });
          });
        } else {
          entries.push({ kind: 'expander', index: null, name: child.name,
            group: null, childNode: child, synthetic: true, pathStr: child.pathKey });
        }
      });
      entries.sort((a, b) => {
        const ai = (a.index == null) ? Infinity : a.index;
        const bi = (b.index == null) ? Infinity : b.index;
        if (ai !== bi) return ai - bi;
        const an = (a.name || '').toLowerCase();
        const bn = (b.name || '').toLowerCase();
        if (an < bn) return -1;
        if (an > bn) return 1;
        return 0;
      });
      entries.forEach((e) => {
        if (e.kind === 'leaf') {
          out.push({ kind: 'leaf', group: e.group, name: e.name, depth: depth });
        } else {
          const collapsed = (!expandAll && e.childNode) ? !expandedPaths.has(e.childNode.pathKey) : false;
          out.push({ kind: 'expander', name: e.name, group: e.group, depth: depth,
            childNode: e.childNode, duplicate: !!e.duplicate, synthetic: !!e.synthetic,
            collapsed: collapsed, pathStr: e.pathStr });
          if (e.childNode && !collapsed) emit(e.childNode, depth + 1);
        }
      });
    };
    emit(root, 0);
    return out;
  }

  // Build the ordered, FLATTENED display list for the nested slice-group view
  // from the (unchanged) flat array. Delegates to the SHARED generic builder
  // so the nesting logic is identical to anchor views.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildSliceGroupDisplayItems,
  //   role=function buildSliceGroupDisplayItems(groups),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Build the ordered flattened display list (leaf + expander items with depth) for the nested slice-group tree from the flat array; delegates to the SHARED buildNestedDisplayItems so the nesting logic is identical to anchor views; honors per-path collapse; sibling order by bracket index (unindexed last, alpha tie),
  // ]
  function buildSliceGroupDisplayItems(groups, expandAll) {
    return buildNestedDisplayItems(groups, parseSliceGroupName, sliceGroupExpandedPaths, expandAll);
  }

  // Build the dynamic 'your current arrangement' explanation into `container`:
  // one monospace line per row (full stored string, [n] token highlighted
  // green), indented by depth, with a plain-language reason for its position.
  // Walks the full tree (expandAll=true) so collapsed categories still explain.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildSliceGroupExplainer,
  //   role=function buildSliceGroupExplainer(container),
  //   slice_labels=nexus--config,
  //   kind=ast,
  //   comment=Render the live slice-group help-panel explanation: per-row full path string with the [n] order token highlighted green + an amber plain-language reason (order n / no index -> last / duplicate / auto-created),
  // ]
  function buildSliceGroupExplainer(container) {
    const items = buildSliceGroupDisplayItems(currentExpandGroupsCopy(), true);
    if (!items.length) {
      const empty = document.createElement('div');
      empty.textContent = '(no slice groups yet)';
      empty.style.color = '#888';
      empty.style.fontStyle = 'italic';
      empty.style.fontSize = '11px';
      container.appendChild(empty);
      return;
    }
    const mk = (txt, color, bold) => {
      const s = document.createElement('span');
      s.textContent = txt;
      if (color) s.style.color = color;
      if (bold) s.style.fontWeight = 'bold';
      return s;
    };
    items.forEach((item) => {
      const line = document.createElement('div');
      line.style.padding = '1px 0';
      line.style.paddingLeft = (item.depth * 18) + 'px';
      line.style.fontSize = '11px';
      line.style.fontFamily = 'monospace';
      line.style.whiteSpace = 'nowrap';

      const isExp = (item.kind === 'expander');
      const nameStr = item.group ? item.group.name : item.name;
      const nameColor = isExp ? '#9aa' : '#7ec87e';
      let before = nameStr;
      let token = '';
      let after = '';
      let idxVal = null;
      if (item.group) {
        if (isExp) {
          const m = nameStr.match(/^(\s*)(\[-?\d+\])([\s\S]*)$/);
          if (m) { before = m[1]; token = m[2]; after = m[3]; idxVal = parseInt(m[2].slice(1, -1), 10); }
        } else {
          const m = nameStr.match(/^([\s\S]*?)(\[-?\d+\])(\s*)$/);
          if (m) { before = m[1]; token = m[2]; after = m[3]; idxVal = parseInt(m[2].slice(1, -1), 10); }
        }
      }
      if (token) {
        if (before) line.appendChild(mk(before, nameColor));
        line.appendChild(mk(token, '#8f8', true));
        if (after) line.appendChild(mk(after, nameColor));
      } else {
        line.appendChild(mk(nameStr, nameColor));
      }

      let reason;
      if (isExp) {
        if (item.synthetic) reason = '   \u2190 category (no [n] row \u2192 sorts last)';
        else if (item.duplicate) reason = '   \u2190 duplicate header \u2192 empty (delete or renumber)';
        else reason = '   \u2190 category, order ' + idxVal;
      } else if (idxVal === null) {
        reason = '   \u2190 slice group (no [n] \u2192 sorts last, alphabetical)';
      } else {
        reason = '   \u2190 slice group, order ' + idxVal;
      }
      line.appendChild(mk(reason, '#c8a86a'));
      container.appendChild(line);
    });
  }

  // Does this note carry the Cartographer Markdown identity block (an
  // `MD_PATH:` line at/near the very top of the note)? Such a note belongs to
  // an actual Markdown heading/subsection; every other node (source-code
  // AST/BEACON nodes, span beacons, plain Workflowy notes) returns false.
  //
  // This is a BROWSER-LOCAL UI classifier only — it does NOT compose or render
  // Markdown (the docked modal's Markdown is composed server-side by the
  // canonical Python composer; the browser just renders the returned string).
  // Its two live callers are UI decisions: F12+4 "materialize" menu
  // eligibility (childless + has-note + MD heading) and classifyDockRowKind's
  // flat-list row icon. There is no Python twin to keep in sync.
  //
  // We test the RAW note (extractNodeNote's textContent) and only look near
  // the top, stopping at the first `---` so an `MD_PATH:` substring in body
  // content can't false-positive.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.noteLooksLikeMarkdownAstNode-hzee,
  //   role=__lambdao_1.noteLooksLikeMarkdownAstNode,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function noteLooksLikeMarkdownAstNode(rawNote) {
    if (typeof rawNote !== 'string' || !rawNote) return false;
    const lines = rawNote.split(/\r?\n/);
    const scan = Math.min(lines.length, 12);
    for (let i = 0; i < scan; i++) {
      const s = lines[i].trim();
      if (s === 'MD_PATH:' || s.startsWith('MD_PATH:')) return true;
      // Stop scanning once we pass the leading metadata region into real
      // content (the first `---` separator ends the identity block).
      if (s === '---') break;
    }
    return false;
  }

  function escapeHtmlForPreview(text) {
    return GlimpseMd.escapeHtml(text);
  }

  // Maximum size (in characters) of the composed Markdown handed to
  // marked.parse() for the whole-section preview. marked itself is fast,
  // but rendering a multi-megabyte string into popup.innerHTML builds a
  // huge DOM and can hitch the browser. This cap keeps every render snappy;
  // sections larger than this are truncated with a footer note.
  //
  // User-configurable via extensionSettings.md_preview_max_chars (default
  // 200000). Read live through getMdPreviewMaxChars() so a change in the
  // options page takes effect on the very next render without a reload.
  // Raised from 200000 → 2000000 (June 2026) so very large files preview in
  // full out of the box; still overridable via the options page field.
  // ─────────────────────────────────────────────────────────────────────
  // TIMESTAMP SORT (Dan, 2026) — dock ribbon widget state.
  // The dock can reorder the rendered pseudo-document by node timestamp:
  //   'none'     -> natural document order (current behavior; default)
  //   'created'  -> sort by each LEAF's createdAt (append-log view)
  //   'modified' -> sort each branch by max(modifiedAt) on the branch
  // direction 'asc' | 'desc'. These are forwarded to the server composer on
  // every render request (snapshot + single) and shared by GLIMPSE. The state
  // is PER-TAB + page-lived (the in-memory dockedModalRenderState module var; Aug-2026 de-storage), NOT synced
  // extension settings (July-2026 de-globalization). Changing either re-runs
  // prepareDockedServerRender so the snapshot cache (which pre-renders all rows
  // under one order) is rebuilt under the new order.
  // SORT/SINCE/HEADINGS accessors: read the PER-TAB modal state ONLY. These are
  // transitory, per-tab, session-lived view knobs (they die on reload, differ
  // per tab), so they are DELIBERATELY NOT tied to any cross-tab / cross-machine
  // global — a synced global for a per-tab transient view state never made
  // sense. The chrome.storage.SYNC md_preview_sort_by/_dir/_since/_headings_only
  // fallback + the manual dual-writes to it were REMOVED (July 2026,
  // de-globalization). When this tab hasn't set a field yet, the hardcoded
  // default below applies (a fresh tab starts at natural sort / no since /
  // headings off). This single indirection is what makes BOTH the ribbon UI
  // and every render request reflect per-tab state (they all read here).
  // @carto-group id=client-group-9 label="Client group nine"

  // @beacon[
  //   id=auto-beacon@__lambdao_1.MD_PREVIEW_MAX_CHARS_DEFAULT@1-w0jg,
  //   role=__lambdao_1.MD_PREVIEW_MAX_CHARS_DEFAULT@1,
  //   slice_labels=nexus--md-preview,nexus--config,
  //   kind=ast,
  //   comment=Dock timestamp-sort control state accessors: read the modal render-parameter state (the in-memory dockedModalRenderState via getTabModalState; Aug-2026 de-storage -- no longer sessionStorage) -> sort_by (none|created|modified) + sort_dir (asc|desc), normalized, hardcoded defaults for a fresh tab. Per-tab + session-lived (NOT synced extension settings, since July-2026 de-globalization). Forwarded to the server composer on every modal render and shared with GLIMPSE markdown mode.,
  // ]
  function getMdPreviewSortBy() {
    const v = getTabModalState().sort_by;
    return (v === 'created' || v === 'modified') ? v : 'none';
  }
  function getMdPreviewSortDir() {
    const v = getTabModalState().sort_dir;
    return (v === 'desc') ? 'desc' : 'asc';
  }

  // HEADINGS-ONLY + `since` dock ribbon state (Dan, 2026) — the two knobs added
  // alongside the sort widget. Both persist in extension_settings exactly like
  // md_preview_sort_by/_dir, are forwarded on EVERY modal render (DOM + slice),
  // and ride the SAME shared server-side composer/prune the GLIMPSE tool uses.
  //   • headings_only: boolean. Drops every note body (titles-only view).
  //   • since: a free-text token ('1w'/'3d'/'12h'/... or 'curated'). Empty =
  //     off. The SERVER is the AUTHORITY on validity (it re-parses via the one
  //     pure grammar parse_since_window and enforces curated-slice-only,
  //     replying with a since_error the ribbon surfaces).
  //     getMdPreviewSince returns the raw trimmed token; the client only does a
  //     thin non-authoritative SHAPE precheck for the live-typing hint (see
  //     sinceShapeState).
  function getMdPreviewHeadingsOnly() {
    return !!getTabModalState().headings_only;
  }
  // THE JS since token codec + wire helpers. SinceCodec owns the human/API
  // token grammar only. Interior wire/spec/render-scope values are object/null;
  // sinceFromWire rejects strings rather than parsing them as a convenience.
  const SinceCodec = Object.freeze({
    splitTokenAndChronology(token) {
      const raw = String(token || '').trim();
      const at = raw.indexOf('@');
      const base = (at >= 0 ? raw.slice(0, at) : raw).trim().toLowerCase();
      let axis = 'created';
      let direction = 'asc';
      if (at >= 0) {
        const parts = raw.slice(at + 1).trim().toLowerCase().split(/\s+/).filter(Boolean);
        if (parts[0] === 'modified' || parts[0] === 'created') axis = parts[0];
        if (parts[1] === 'desc' || parts[1] === 'asc') direction = parts[1];
      }
      return { base, axis, direction };
    },
    appendChronologySuffix(token, spec) {
      if (!spec || spec.form === 'item_count') return token;
      const axis = (spec.axis === 'modified') ? 'modified' : 'created';
      const direction = (spec.direction === 'desc') ? 'desc' : 'asc';
      return (axis === 'created' && direction === 'asc') ? token : `${token}@${axis} ${direction}`;
    },
    fromTokenResult(token) {
      const parsed = SinceCodec.splitTokenAndChronology(token);
      const tok = parsed.base;
      if (!tok) return { spec: null, error: null };
      // [ap:TVIIBN] 4d(a): the keyword decides WHAT is selected -- 'last N' /
      // 'newest N' keep the N NEWEST (Dan's ruling; the server selection field
      // 'newest'), 'bottom N' keeps the POSITIONAL tail (selection 'bottom').
      // The axis/direction suffix stays inert for item_count.
      const mCount = tok.match(/^(last|newest|bottom)\s+(\d+)(?:\s+items?)?$/i);
      if (mCount) {
        const n = parseInt(mCount[2], 10);
        const selection = /^bottom$/i.test(mCount[1]) ? 'bottom' : 'newest';
        return n > 0
          ? { spec: { form: 'item_count', count: n, selection: selection, axis: 'created', direction: 'asc' }, error: null }
          : { spec: null, error: 'Malformed `since` item-count token.' };
      }
      if (/^(last|newest|bottom)\b/i.test(tok)) {
        return { spec: null, error: 'Malformed `since` item-count token.' };
      }
      if (tok === 'curated') {
        return { spec: { form: 'curated', axis: parsed.axis, direction: parsed.direction }, error: null };
      }
      const mWin = tok.match(/^(\d+(?:\.\d+)?)([smhdw]?)$/i);
      if (!mWin) return { spec: null, error: 'Malformed `since` window token.' };
      const n = parseFloat(mWin[1]);
      if (!(n > 0)) return { spec: null, error: 'Malformed `since` window token.' };
      const unit = (mWin[2] || 'd').toLowerCase();
      const mult = unit === 's' ? 1 : unit === 'm' ? 60 : unit === 'h' ? 3600 : unit === 'w' ? 604800 : 86400;
      return { spec: { form: 'window', window_seconds: Math.round(n * mult), axis: parsed.axis, direction: parsed.direction }, error: null };
    },
    fromToken(token) {
      return SinceCodec.fromTokenResult(token).spec;
    },
    toToken(spec) {
      if (!spec || typeof spec !== 'object') return '';
      if (spec.form === 'item_count') {
        // [ap:TVIIBN] 4d(a): the positional tail spells 'bottom N'; the newest
        // selection keeps the established 'last N' display spelling.
        if (spec.selection === 'bottom') return 'bottom ' + (spec.count != null ? spec.count : '');
        return 'last ' + (spec.count != null ? spec.count : '');
      }
      if (spec.form === 'curated') return SinceCodec.appendChronologySuffix('curated', spec);
      if (spec.form === 'window' && spec.window_seconds != null) return SinceCodec.appendChronologySuffix(spec.window_seconds + 's', spec);
      return '';
    },
  });

  function sinceFromWire(v) {
    if (v == null) return null;
    if (typeof v === 'string') throw new Error('since wire value must be an object or null, not a string');
    if (!v || typeof v !== 'object') return null;
    const form = v.form;
    if (form !== 'window' && form !== 'item_count' && form !== 'curated') return null;
    const axis = (v.axis === 'modified') ? 'modified' : 'created';
    const direction = (v.direction === 'desc') ? 'desc' : 'asc';
    if (form === 'window') {
      const ws = Number.isInteger(v.window_seconds) && v.window_seconds > 0 ? v.window_seconds : null;
      return ws == null ? null : { form, window_seconds: ws, axis, direction };
    }
    if (form === 'item_count') {
      const count = Number.isInteger(v.count) && v.count > 0 ? v.count : null;
      if (count == null) return null;
      // [ap:TVIIBN] 4d(a) WIRE BACK-COMPAT: an old item_count object with no
      // `selection` field keeps its POSITIONAL meaning ('bottom') -- the
      // selection is an ADDED field, never a re-reading of existing blobs.
      const selection = (v.selection === 'newest' || v.selection === 'bottom') ? v.selection : 'bottom';
      return { form, count, selection, axis, direction };
    }
    return { form, axis, direction };
  }

  // @beacon[
  //   id=glimpse-md-dock@require-since-from-wire,
  //   role=function requireSinceFromWire(v, context),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Strict client adoption wrapper over the ONE since wire decoder. sinceFromWire remains the sole object/null wire decoder; this helper adds fail-closed adoption semantics by rejecting malformed non-null wire objects with a contextual error instead of letting adoption sites silently degrade the view knob.,
  // ]
  function requireSinceFromWire(v, context) {
    const spec = sinceFromWire(v);
    if (v != null && spec == null) {
      throw new Error(`${context}: invalid \`since\` wire object`);
    }
    return spec;
  }

  // @beacon[
  //   id=glimpse-md-dock@surface-since-adoption-error,
  //   role=function surfaceSinceAdoptionError(error, context),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Single yellow-bar surfacing path for invalid server-echo `since` adoption. Stashes the contextual error in dockedServerSinceError and repaints applyDockedServerWarning/status footer; deliberately does NOT use a toast-only path, so malformed interior wire shape is visible and fail-closed.,
  // ]
  function surfaceSinceAdoptionError(error, context) {
    const msg = error && error.message ? error.message : String(error || 'Invalid `since` wire object.');
    dockedServerSinceError = msg;
    dockedSinceEmptyWindow = false;
    try { console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ${context}:`, error); } catch (e) { /* ignore */ }
    try { applyDockedServerWarning(); } catch (e) { /* ignore */ }
    try { if (typeof dockedStatusFooterRefresh === 'function') dockedStatusFooterRefresh(); } catch (e) { /* ignore */ }
  }

  function getMdPreviewSince() {
    try { return sinceFromWire(getTabModalState().since); }
    catch (e) {
      const msg = e && e.message ? e.message : String(e || 'Invalid `since` wire object.');
      dockedServerSinceError = 'getMdPreviewSince: ' + msg;
      dockedSinceEmptyWindow = false;
      try { console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] getMdPreviewSince:`, e); } catch (e2) { /* ignore */ }
      try { applyDockedServerWarning(); } catch (e2) { /* ignore */ }
      return null;
    }
  }

  function sinceToDisplayToken(v) {
    try { return SinceCodec.toToken(sinceFromWire(v)); }
    catch (e) {
      const msg = e && e.message ? e.message : String(e || 'Invalid `since` wire object.');
      dockedServerSinceError = 'sinceToDisplayToken: ' + msg;
      dockedSinceEmptyWindow = false;
      try { console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] sinceToDisplayToken:`, e); } catch (e2) { /* ignore */ }
      try { applyDockedServerWarning(); } catch (e2) { /* ignore */ }
      return '';
    }
  }

  // Thin, NON-AUTHORITATIVE shape precheck for the `since` token, used ONLY to
  // paint the live-typing hint/warning as the user edits the field. It is a
  // PURE VIEW over SinceCodec.fromTokenResult -- no token grammar lives here.
  // The codec is the single owner of token parsing; this helper only maps the
  // parsed object's form to the ribbon hint labels.
  // @beacon[
  //   id=glimpse-md-dock@since-shape-state,
  //   role=function sinceShapeState(rawToken),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Thin NON-AUTHORITATIVE client shape precheck for the dock ribbon `since` token, used ONLY to paint the live-typing mode/validity hint. It is a pure view over SinceCodec.fromTokenResult and contains NO token grammar of its own; the codec is the single owner of the human-token grammar. Returns 'empty' | 'ok-window' | 'ok-count' | 'ok-curated' | 'bad'.,
  // ]
  function sinceShapeState(rawToken) {
    const result = SinceCodec.fromTokenResult(rawToken);
    if (result.error) return 'bad';
    const spec = result.spec;
    if (!spec) return 'empty';
    return ({
      window: 'ok-window',
      item_count: 'ok-count',
      curated: 'ok-curated',
    }[spec.form]) || 'bad';
  }

  const MD_PREVIEW_MAX_CHARS_DEFAULT = 2000000;
  function getMdPreviewMaxChars() {
    const n = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_max_chars))
      ? Number(extensionSettings.md_preview_max_chars)
      : MD_PREVIEW_MAX_CHARS_DEFAULT;
    // Floor at a small sane value so a tiny/garbage setting can't disable the
    // preview entirely; no hard ceiling (Dan intentionally previews very large
    // files).
    return Math.max(1000, Math.round(n));
  }


  // NO-OP STUB (Dan, June 2026): the floating popup was removed, so there is
  // nothing to hide here anymore. Kept as a stub because several call sites
  // (the dock ON/OFF toggle, the Ctrl+F1 close handler, the selection
  // listener) still call hideMarkdownPreview() to ensure the (former) popup
  // is not showing. Those calls are now harmless no-ops. The legacy floating
  // popup builder/renderer were deleted in the July 2026 sole-renderer
  // cleanup, so the popup DOM (mdPreviewPopupEl) is never created; the
  // defensive guard below is retained only in case some future path sets it.
  function hideMarkdownPreview() {
    if (mdPreviewPopupEl) {
      // Defensive: if some legacy path ever created the element, still hide it.
      mdPreviewPopupEl.style.display = 'none';
      mdPreviewPopupEl.innerHTML = '';
    }
    mdPreviewLastNodeUuid = null;
  }

  // ════════════════════════════════════════════════════════════════════════
  // DOCKED SPLIT-PANEL MARKDOWN PREVIEW (Dan, June 2026)
  // ════════════════════════════════════════════════════════════════════════
  //
  // An alternative to the floating popup, enabled via the 'Dock: RIGHT'
  // widget toggle (persisted as extensionSettings.md_preview_docked). Instead
  // of a half-viewport popup anchored above/below the focused node, this is a
  // FULL-viewport-height panel pinned to the right edge, split vertically into
  // two regions by a draggable splitter:
  //
  //   ┌─ width ribbon: [−] [width] [+]  ·  ↻ refresh  ·  ✕ close ─┐
  //   ├─ [yellow warning bar, only if not scrolled to bottom] ────┤
  //   ├─ LIST region: flat, indented, raw-text, one row per visible ┤
  //   │           node; arrow-up/down + click select a row (no edit) │
  //   ├──────────── draggable horizontal splitter ─────────────┤
  //   └─ RENDER region: rendered Markdown for the SELECTED row's     ┘
  //               visible subtree (server-composed via the Python composer)
  //
  // The panel does NOT reflow Workflowy; it simply overlays the right portion
  // of the screen (position:fixed). The left portion still shows the tree so
  // the user can keep arrowing in Workflowy itself. The flat list is a pure
  // read-only mirror of the visible DOM — no expand/collapse, no graph state.
  // To change what's in play, the user expands/collapses in Workflowy and
  // hits the panel's ↻ refresh button.

  const DOCK_MIN_WIDTH = 320;
  const DEFAULT_DOCK_WIDTH = 640;
  const DEFAULT_DOCK_LIST_FRACTION = 0.4; // top list region share of height
  // Splitter drag floor: the tree list may shrink to ~1 row (Dan) so a tiny
  // 1-2-node tree stops wasting vertical space the rendered Markdown can use.
  const DOCK_LIST_MIN_PX = 28;
  const DEFAULT_DOCK_TOP_OFFSET_PX = 100; // clears Workflowy's search box
  const DOCK_MIN_HEIGHT = 200;
  const DEFAULT_DOCK_HEIGHT = 400;
  const DOCK_POSITIONS = ['right', 'left', 'top', 'bottom'];

  function getDockPosition() {
    const p = extensionSettings && typeof extensionSettings.md_preview_dock_position === 'string'
      ? extensionSettings.md_preview_dock_position.toLowerCase()
      : 'right';
    return DOCK_POSITIONS.includes(p) ? p : 'right';
  }

  // True when the panel is docked to a VERTICAL edge (left/right) — width is
  // the adjustable dimension. Horizontal docking (top/bottom) uses height.
  function isDockVertical() {
    const pos = getDockPosition();
    return pos === 'right' || pos === 'left';
  }

  function getDockWidthPx() {
    const w = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_width_px))
      ? Number(extensionSettings.md_preview_dock_width_px)
      : DEFAULT_DOCK_WIDTH;
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    return Math.max(DOCK_MIN_WIDTH, Math.min(w, vw - 60));
  }

  function getDockHeightPx() {
    const h = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_height_px))
      ? Number(extensionSettings.md_preview_dock_height_px)
      : DEFAULT_DOCK_HEIGHT;
    const vh = window.innerHeight || document.documentElement.clientHeight || 800;
    return Math.max(DOCK_MIN_HEIGHT, Math.min(h, vh - 60));
  }

  function getDockListFraction() {
    const f = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_list_fraction))
      ? Number(extensionSettings.md_preview_dock_list_fraction)
      : DEFAULT_DOCK_LIST_FRACTION;
    // Read-side guard only: the REAL lower bound is the DOCK_LIST_MIN_PX pixel
    // floor enforced at drag time. Kept tiny so a small-but-valid persisted
    // fraction survives a reload instead of snapping back up to a % minimum.
    return Math.max(0.02, Math.min(f, 0.88));
  }

  // Top offset (px) for the docked panel. Pushes the whole panel DOWN from the
  // top of the viewport so it clears Workflowy's own search box (into which the
  // user pastes boolean tag queries) — otherwise the panel covers the search
  // box and the query text can't be seen. User-configurable in the options
  // page; defaults to 100px to be safe. Clamped to a sane range.
  function getDockTopOffsetPx() {
    const v = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_top_offset_px))
      ? Number(extensionSettings.md_preview_dock_top_offset_px)
      : DEFAULT_DOCK_TOP_OFFSET_PX;
    const vh = window.innerHeight || document.documentElement.clientHeight || 800;
    // Never push the panel so far down that it has almost no height left.
    return Math.max(0, Math.min(v, Math.max(0, vh - 120)));
  }

  // Apply the configured top offset (idempotent). Delegates to the unified
  // geometry function so all edge styles stay in sync.
  function applyDockTopOffset() {
    applyDockGeometry();
  }

  // FULL teardown: hide AND clear all state (root, rows, selection, freeze).
  // Used only when we genuinely want a clean slate. Most user-facing hides now
  // go through hideDockedMarkdownPanelVisualOnly so state (esp. a frozen view)
  // survives a hide → show cycle.
  // @beacon[
  //   id=glimpse-md-dock@hide-panel-full-teardown,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Full dock teardown (Ctrl+F1 / clean slate): hides the panel and clears ALL dock state — root, rows, selection, freeze, frozen-render cache, and render provenance (resets dockedRenderSource to 'dom' + clears dockedSliceContext; one of the three provenance write sites). Persists md_preview_docked = false. Distinct from hideDockedMarkdownPanelVisualOnly, which preserves state across a hide->show cycle.,
  // ]
  function hideDockedMarkdownPanel() {
    if (dockedPanelEl) {
      dockedPanelEl.style.display = 'none';
    }
    dockedRootUuid = null;
    dockedListRows = [];
    dockedSelectedIndex = -1;
    dockedFrozen = false;
    dockedFrozenRenderCache = null;
    // PROVENANCE: a full teardown returns to the default DOM source (third and
    // last write site for dockedRenderSource — see its transition-discipline note).
    dockedRenderSource = 'dom';
    dockedSliceContext = null;
    dockedRenderScope = null;  // drop the adopted server render_scope with the scope identity
    dockedSliceRows = null;
    dockedSliceRenderMode = null;
    dockedSliceSnapshot = null;
    applyFreezeUi();
    persistMdPreviewSetting('md_preview_docked', false);
  }

  // VISUAL-ONLY hide: just collapse the panel out of view, preserving ALL
  // state — the current root, the flat list rows, the selected row, and most
  // importantly any FROZEN snapshot. Re-showing restores exactly what was
  // there. The hidden state is persisted (md_preview_dock_hidden) so it also
  // survives a page reload. This is what the Reader's Close action uses.
  function hideDockedMarkdownPanelVisualOnly() {
    if (dockedPanelEl) {
      dockedPanelEl.style.display = 'none';
    }
    persistMdPreviewSetting('md_preview_dock_hidden', true);
    persistMdPreviewSetting('md_preview_docked', false);
  }

  // Re-show a visually-hidden panel, restoring its preserved state. If there is
  // no preserved root yet (never opened this session), fall back to opening
  // fresh from the currently-focused node.
  // Render the dock's EMPTY-STATE: a visible panel with a clear prompt and no
  // root/selection. Used at page load before the user has actively selected a
  // node, so we never auto-root at the fallback 'Home' node (see
  // userHasSelectedAModalNode). Clears any stale list/render/warning so the
  // panel reads cleanly as 'waiting for a selection'.
  function showDockedEmptyState() {
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    panel.style.display = 'flex';
    persistMdPreviewSetting('md_preview_dock_hidden', false);
    dockedRootUuid = null;
    dockedListRows = [];
    dockedSelectedIndex = -1;
    if (dockedListEl) dockedListEl.innerHTML = '';
    if (dockedWarnEl) { dockedWarnEl.style.display = 'none'; dockedWarnEl.textContent = ''; }
    if (dockedRenderEl) {
      // The empty state says what the Reader is and where to start (R2's words, glimpse-ui-help.js;
      // {hotkey} is the palette's current binding). The old one-line prompt is the fallback.
      const help = (typeof GlimpseUiHelp !== 'undefined' && GlimpseUiHelp) ? GlimpseUiHelp : null;
      const emptyMd = (help && typeof help.readerEmpty === 'string')
        ? help.readerEmpty.replace('{hotkey}', (hotkeyConfig && hotkeyConfig.command_palette) || 'Ctrl+Shift+K')
        : '_Please click or select a node in Workflowy to display it here._';
      dockedRenderEl.innerHTML = composedMarkdownToHtml(emptyMd);
      dockedRenderEl.scrollTop = 0;
    }
    // Empty-state: the pane no longer holds good content, so a subsequent
    // cold-socket render IS allowed to paint the 'unavailable' message.
    dockedPaneHasGoodContent = false;
    setDockedRenderedSource('');
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.showDockedMarkdownPanelPreserved-uh8f,
  //   role=__lambdao_1.showDockedMarkdownPanelPreserved,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function showDockedMarkdownPanelPreserved() {
    persistMdPreviewSetting('md_preview_dock_hidden', false);
    if (!dockedPanelEl || !dockedRootUuid) {
      // GATE (Dan, 2026-06-22): only auto-root at a fallback node once the user
      // has made a genuine selection THIS page load. On a fresh load the
      // fallback (resolveCurrentPreviewNode) returns the top-level 'Home' node,
      // which is the wrong root and triggers a spurious 'cannot match root
      // UUID' warning. Until a real selection arrives, show the empty-state
      // prompt instead. (A genuine click/focusin sets the flag via
      // showDockedMarkdownPanel and routes through the normal path, not here.)
      if (!userHasSelectedAModalNode) {
        showDockedEmptyState();
        return;
      }
      const focusEl = resolveCurrentPreviewNode();
      if (focusEl) showDockedMarkdownPanel(focusEl);
      else showDockedEmptyState();
      return;
    }
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    applyFreezeUi();
    panel.style.display = 'flex';
    // Re-render the currently-selected row from whatever state we preserved
    // (frozen snapshot if frozen, else a live walk).
    renderDockedMarkdownForSelection();
  }

  // Reflect current freeze state in the ribbon button label + the note bar.
  // @beacon[
  //   id=glimpse-md-dock@apply-freeze-ui,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Reflect freeze + render-provenance state in the Reader's freeze button label/tooltip and the freeze note bar. SLICE mode (dockedRenderSource==='slice') relabels to 'Frozen (slice)' and paints R2's shorter slice notice (GlimpseUiHelp.strings.sliceNotice; the older sentence is the fallback); the button stays a TRUE toggle in every mode (unfreeze in slice mode is the deliberate exit). Pure UI; reads dockedFrozen + dockedRenderSource, mutates only the button + note DOM.,
  // ]
  function applyFreezeUi() {
    // SLICE mode is frozen-by-construction. The freeze button remains a TRUE
    // TOGGLE in every mode (clicking it always unfreezes) — in SLICE mode that
    // toggle is precisely the deliberate exit back to live DOM. We only relabel
    // it so the user understands WHY it is frozen and what unfreezing does.
    const inSlice = (dockedRenderSource === 'slice');
    if (dockedFreezeBtnEl) {
      dockedFreezeBtnEl.textContent = inSlice
        ? '\uD83D\uDD12 Frozen (slice)'
        : (dockedFrozen ? '\uD83D\uDD12 Frozen' : '\uD83D\uDD13 Freeze');
      dockedFreezeBtnEl.title = inSlice
        ? 'A slice is applied (a complete, server-rendered, cache-sourced document). '
          + 'Clicking around / editing in Workflowy does NOT disturb it. Press \u21bb Refresh '
          + 'to RE-APPLY the slice (after refreshing the nodes cache) and pull in your edits. '
          + 'Click here to UNFREEZE \u2014 this exits slice mode back to the live Workflowy view '
          + '(the current render stays on screen until your next Workflowy click or Refresh).'
        : 'Freeze the panel: stop tracking Workflowy and browse a captured in-memory snapshot. '
          + 'Collapse/scroll/edit freely in Workflowy while frozen; unfreeze to resync.';
      dockedFreezeBtnEl.style.color = dockedFrozen ? '#9ecbff' : '#e8eaed';
      dockedFreezeBtnEl.style.background = dockedFrozen
        ? 'rgba(102,179,255,0.22)' : 'rgba(255,255,255,0.06)';
    }
    if (dockedFreezeNoteEl) {
      dockedFreezeNoteEl.style.display = dockedFrozen ? 'block' : 'none';
      const sliceNotice = (typeof GlimpseUiHelp !== 'undefined' && GlimpseUiHelp && GlimpseUiHelp.strings && typeof GlimpseUiHelp.strings.sliceNotice === 'string')
        ? GlimpseUiHelp.strings.sliceNotice
        : ('\uD83D\uDD12 Slice applied \u2014 a complete, cache-sourced document; Workflowy clicks do not disturb it. '
          + 'To pull in edits: refresh the nodes cache, then \u21bb Refresh. Unfreeze returns to the live view.');
      dockedFreezeNoteEl.textContent = inSlice
        ? sliceNotice
        : '\uD83D\uDD12 Frozen \u2014 browsing a snapshot. Collapse, scroll or edit freely in Workflowy; unfreeze to resync.';
    }
    // FIX 1 desync fix (Dan repro, this session): freeze/unfreeze flips whether
    // sort + `since` are ALLOWED (sortSinceAllowedNow reads dockedFrozen /
    // dockedRenderSource). Those widgets' enabled state is painted by
    // dockedSortWidgetRefresh / dockedSinceHeadingsRefresh, NOT by this
    // function -- so without repainting them here they stayed stuck in their
    // pre-freeze (disabled) state even though the lock icon flipped on. Since
    // applyFreezeUi is the ONE place called on EVERY freeze-state change (both
    // toggleDockFreeze branches + the slice-apply/teardown paths), repainting
    // the sort/since widgets here makes their enabled state track the freeze
    // state by construction and can never desync again. No-op until the panel
    // is built (the refresh hooks are null then).
    try { if (typeof dockedSortWidgetRefresh === 'function') dockedSortWidgetRefresh(); } catch (e) { /* ignore */ }
    try { if (typeof dockedSinceHeadingsRefresh === 'function') dockedSinceHeadingsRefresh(); } catch (e) { /* ignore */ }
    // SCOPED LIGHTNING ROD (ap:LRSCOPE): the [Scoped|Global] toggle is only
    // available while frozen, so re-sync its enabled state + label here (the
    // ONE place called on EVERY freeze-state change), exactly like the
    // sort/since widgets above. No-op until the lightning ribbon row is built.
    try { if (typeof dockedLightningScopedRefresh === 'function') dockedLightningScopedRefresh(); } catch (e) { /* ignore */ }
    // 🏷️ Tags… button: re-sync on freeze/provenance changes (the button is
    // gated on canMultiSelect which depends on provenance + frozen state).
    try { if (typeof dockedTagMutationBtnRefresh === 'function') dockedTagMutationBtnRefresh(); } catch (e) { /* ignore */ }
  }

  // Build the in-memory render snapshot for every current list row, so that
  // while frozen each row renders from memory (immune to the user collapsing
  // or scrolling the live Workflowy tree). Keyed by uuid. We snapshot the
  // rendered SECTION text per row using the same walk the live path uses; the
  // marked.parse() to HTML still happens at display time (cheap, and keeps the
  // snapshot compact).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildFrozenSnapshot-h3cg,
  //   role=__lambdao_1.buildFrozenSnapshot,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function buildFrozenSnapshot() {
    const cache = new Map();
    // SERVER-ONLY (Dan, July 2026 — sole-renderer cleanup): the frozen cache is
    // built EXCLUSIVELY from the server all-rows snapshot (dockedServerRender
    // Cache, populated by prepareDockedServerRender or by the freeze-time
    // snapshot fetch in toggleDockFreeze). The Python composer is the sole
    // renderer; there is no local composition twin to fall back to anymore.
    // For any row the server snapshot lacks (cold socket at freeze time, or a
    // row the server could not render), we store a clear server-unavailable
    // message rather than composing locally. "Frozen never round-trips" still
    // holds (every entry is from memory); only the CONTENT of an unavailable
    // row changes from a divergent local render to an honest error.
    const serverCache = (dockedServerRenderCache instanceof Map) ? dockedServerRenderCache : null;
    const unavailableMsg = '⚠ GLIMPSE server unavailable — this row could not be '
      + 'rendered (the Markdown modal renders on the server). Unfreeze, reconnect / '
      + 'wait for the broker, then Refresh to populate the frozen snapshot.';
    dockedListRows.forEach((row) => {
      if (!row || !row.el || !row.uuid) return;
      // KEY FIX: the server snapshot cache is universally keyed by the
      // (uuid, ancestor_path, occurrence) TRIPLE (render_keyed_by='row'),
      // NOT by bare uuid.  Use the SAME dockedServerRowKey() indirection the
      // unfrozen snapshot path uses, or every lookup misses and every row
      // gets the 'unavailable' error entry.
      var _rk = dockedServerRowKey(row);
      if (serverCache && serverCache.has(_rk)) {
        const sr = serverCache.get(_rk) || {};
        if (sr.markdown && sr.markdown.trim()) {
          cache.set(_rk, {
            mode: 'markdown',
            name: extractNodeName(row.el) || '',
            text: sr.markdown,
            truncated: !!sr.truncated,
          });
          return;
        }
        // server returned empty for this row -> fall through to the error entry
      }
      // No server-composed markdown for this row: store the honest error (the
      // 'plain' mode renders snap.note as prewrapped text — see the frozen
      // branch in renderDockedMarkdownForSelection).
      cache.set(_rk, {
        mode: 'plain',
        name: extractNodeName(row.el) || '',
        astQualname: '',
        note: unavailableMsg,
      });
    });
    dockedFrozenRenderCache = cache;
  }

  // Toggle freeze. On freeze: snapshot the current rows' rendered content into
  // memory so navigation no longer touches the live DOM. On unfreeze: drop the
  // snapshot and re-root/refresh from the live tree so tracking resumes.
  // @beacon[
  //   id=glimpse-md-dock@toggle-freeze,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=True-toggle freeze handler. FREEZE: build the in-memory all-rows render snapshot (paying one server snapshot render in above-threshold 'single' mode) so frozen navigation never round-trips, honoring sorted rows. UNFREEZE: drop the snapshot; if we were in SLICE mode, return provenance to 'dom' + clear dockedSliceContext and LEAVE the rendered slice on screen (no re-render — this is the deliberate slice exit; one of the three provenance write sites); otherwise resume live DOM tracking via refreshDockedMarkdownPanel.,
  // ]
  async function toggleDockFreeze() {
    if (!dockedPanelEl) return;
    dockedFrozen = !dockedFrozen;
    if (dockedFrozen) {
      // FIX 2 (Dan, this session): the ABOVE-THRESHOLD DOM freeze no longer
      // pre-renders ALL rows into a snapshot (that all-rows compose is exactly
      // what hung 10-15s+ and then timed out into per-row 'server unavailable'
      // — symptoms #4/#5). Instead we enter FROZEN-DOM-SINGLE mode: CAPTURE the
      // current visible tree into a stable in-memory tree and route each frozen
      // row click through the EXISTING single-render path against THAT captured
      // tree (one ~0.5s render per clicked row; DOM mutation after freeze is
      // irrelevant because the tree is cached). Freeze is now INSTANT.
      //
      // The BELOW-THRESHOLD path is unchanged: its all-rows snapshot cache is
      // already populated (prepareDockedServerRender), so buildFrozenSnapshot
      // just reuses it — no round trip, no hang. Only the large-DOM 'single'
      // path (which is where the hang lived) gets the new treatment.
      if (dockedServerRenderMode === 'single' && !(dockedServerRenderCache instanceof Map)) {
        const projectEl = dockedRootUuid
          ? document.querySelector(`div[projectid="${dockedRootUuid}"]`)
          : null;
        let visibleTree = dockedServerSingleTree;
        let capturedRootUuid = dockedServerSingleRootUuid || dockedRootUuid || '';
        if (!visibleTree && projectEl) {
          try {
            const p = serializeVisibleTreeForModal(projectEl);
            visibleTree = { root: p.root, children: p.children };
            capturedRootUuid = (p.root && p.root.id) || capturedRootUuid;
          } catch (e) { visibleTree = null; }
        }
        if (visibleTree) {
          // ENTER FROZEN-DOM-SINGLE: stash the captured tree; frozen row clicks
          // render one row at a time from it. NO all-rows snapshot fetch.
          dockedFrozenSingleActive = true;
          dockedFrozenSingleTree = visibleTree;
          dockedFrozenSingleRootUuid = capturedRootUuid;
          dockedFrozenSingleRows = null;
          // FIX 2 corollary (⑥b): fetch the cheap ROWS-ONLY ordering for the
          // captured tree so the top-half list is server-authoritative (it
          // matches the render tree the per-row single renders resolve against)
          // and each row carries its (uuid, ancestor_path, occurrence) triple.
          // This is O(N) server-side (NO per-row compose), so it does NOT
          // reintroduce the freeze hang — it is the whole reason freeze is now
          // instant. Fetched UNCONDITIONALLY (sorted or not): the rows_only
          // response always returns the captured tree's ordering, so a later
          // sort<->none toggle just re-fetches. (In practice FIX 1 means sort
          // is 'none' at freeze time — the user freezes, THEN sorts — so this
          // first fetch is usually the document-order rows.)
          {
            const rowsResult = await requestMarkdownModalRender({
              rootUuid: capturedRootUuid,
              visibleTree,
              mode: 'rows_only',
            });
            if (!dockedFrozen) { applyDockedServerWarning(); return; }
            if (rowsResult && rowsResult.success && Array.isArray(rowsResult.rows)) {
              dockedFrozenSingleRows = rowsResult.rows;
              dockedServerCacheStale = !!rowsResult.cache_stale;
              dockedServerRootMatched = rowsResult.root_matched !== false;
            }
          }
          // Rebuild the frozen top-half list: from the sorted rows if we got
          // them, else the plain captured-tree order (already in dockedListRows
          // from the live walk). Preserve the current selection by uuid. In
          // BOTH cases we then render the selected row from the CAPTURED tree
          // (renderSelection=true) — unlike the snapshot path (which rendered
          // via the pre-built snapshot afterward), frozen-single has no
          // snapshot, so the row must be rendered on demand here.
          const selUuidBefore = (dockedListRows[dockedSelectedIndex] || {}).uuid || null;
          if (applyFrozenSingleSortedRows(projectEl)) {
            let idx = 0;
            if (selUuidBefore) {
              const f = dockedListRows.findIndex(r => r.uuid === selUuidBefore);
              if (f >= 0) idx = f;
            }
            setDockedSelection(idx, true);
          } else {
            // Unsorted frozen-single: keep the existing list; just re-render the
            // current selection from the captured tree.
            renderDockedMarkdownForSelection();
          }
          applyFreezeUi();
          applyDockedServerWarning();
          return;  // FROZEN-DOM-SINGLE established; skip the buildFrozenSnapshot path
        }
        // No visible tree to capture (cold DOM): fall through to the legacy
        // buildFrozenSnapshot path, which stores an honest per-row error.
      }
      // SORTED LIST: if a sort is active and the server returned ordered rows,
      // reorder the flat list to match the sorted bottom half BEFORE snapshotting
      // it, so the frozen top-half list and the frozen render agree. (No-op when
      // unsorted.) Preserve the current selection by uuid across the reorder.
      {
        const projectElForSort = dockedRootUuid
          ? document.querySelector(`div[projectid="${dockedRootUuid}"]`)
          : null;
        const selUuidBefore = (dockedListRows[dockedSelectedIndex] || {}).uuid || null;
        if (applySortedServerRows(projectElForSort)) {
          let idx = 0;
          if (selUuidBefore) {
            const f = dockedListRows.findIndex(r => r.uuid === selUuidBefore);
            if (f >= 0) idx = f;
          }
          setDockedSelection(idx, false);
        }
      }
      buildFrozenSnapshot();
      applyFreezeUi();
      applyDockedServerWarning();
    } else {
      dockedFrozenRenderCache = null;
      // FIX 2: leaving freeze drops the FROZEN-DOM-SINGLE captured tree + its
      // sorted rows so a later live DOM render never renders against a stale
      // captured tree.
      dockedFrozenSingleActive = false;
      dockedFrozenSingleTree = null;
      dockedFrozenSingleRootUuid = '';
      dockedFrozenSingleRows = null;
      // MOD #2: drop the below-threshold snapshot-input tree too, so a later
      // live DOM render / a stale render_spec="modal" read never composes from
      // a captured tree that no longer reflects the dock.
      dockedServerSnapshotTree = null;
      dockedServerSnapshotRootUuid = '';
      // UNFREEZE is the deliberate exit from SLICE mode. When we were showing a
      // cache-sourced slice, dropping freeze returns provenance to DOM but does
      // NOT re-render: per spec we leave the rendered slice on screen as a
      // static document. The user's NEXT live Workflowy bullet click (now that
      // we are unfrozen + 'dom') re-roots and re-walks normally, and Refresh
      // re-walks the DOM from dockedRootUuid. There is no slice to resync, and
      // dockedRootUuid is null after an Apply, so there is nothing to re-walk
      // anyway — honor 'leave it as-is'.
      const wasSlice = (dockedRenderSource === 'slice');
      dockedRenderSource = 'dom';
      dockedSliceContext = null;
      dockedRenderScope = null;  // drop the adopted server render_scope with the scope identity
      // Drop the slice tree-view state (rows / render mode / snapshot) so a
      // later DOM render never sees stale slice rows. The rendered content +
      // the dockedListRows themselves are LEFT on screen per spec (unfreeze
      // from slice does not re-render); they simply become an inert DOM-mode
      // list until the next live Workflowy click / Refresh re-roots.
      dockedSliceRows = null;
      dockedSliceRenderMode = null;
      dockedSliceSnapshot = null;
      applyFreezeUi();
      // FIX 1: now that we are unfrozen + DOM, a chronological sort / `since` is
      // no longer coherent — force them back to none/cleared and repaint the
      // (now-disabled) widgets, so nothing rides into the live DOM render.
      resetSortSinceForUnfrozenDom();
      if (wasSlice) return;
      // Resume live tracking: re-walk the current root (which may have changed
      // in the DOM while frozen) and re-render. If the root is gone from the
      // DOM, refreshDockedMarkdownPanel surfaces the appropriate warning.
      if (dockedRootUuid) refreshDockedMarkdownPanel();
    }
  }

  // Shared helper: is this projectEl a Cartographer MARKDOWN FILE node?
  // Reuses classifyF12Target ('file' classification) plus the Path:/Root:
  // header → .md/.markdown check (the same logic showMarkdownPreview uses for
  // its file-node whole-file preview). Returns true only for file nodes whose
  // Path:/Root: value (or, as a fallback, visible name) ends in .md/.markdown.
  function isMarkdownFileNode(projectEl, rawNote) {
    const nodeName = extractNodeName(projectEl) || '';
    const isFile = (typeof classifyF12Target === 'function')
      && classifyF12Target(nodeName, rawNote) === 'file';
    if (!isFile) return false;
    let pathValue = '';
    const noteLines = String(rawNote || '').split('\n');
    for (let i = 0; i < noteLines.length; i++) {
      const stripped = noteLines[i].trim();
      if (stripped.indexOf('Path:') === 0) { pathValue = stripped.slice('Path:'.length).trim(); break; }
      if (stripped.indexOf('Root:') === 0) { pathValue = stripped.slice('Root:'.length).trim(); break; }
    }
    pathValue = pathValue.replace(/^['"]|['"]$/g, '').toLowerCase();
    const nameLower = nodeName.trim().toLowerCase();
    const looksMd = (s) => /\.(md|markdown)$/.test(s);
    return looksMd(pathValue) || looksMd(nameLower);
  }

  // Classify a node for the flat-list left-margin icon:
  //   'mdfile' → Markdown FILE node            (\ud83d\udcd8 markdown-file icon)
  //   'mdnode' → in-file Markdown heading node  (bullet glyph)
  //   'none'   → anything else                  (no icon)
  // A legitimate Markdown heading node is identified by its note carrying the
  // Cartographer MD_PATH metadata (noteLooksLikeMarkdownAstNode). Non-Markdown
  // nodes (source-code AST nodes, plain Workflowy nodes) get no icon.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.classifyDockRowKind-bnra,
  //   role=__lambdao_1.classifyDockRowKind,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function classifyDockRowKind(projectEl, rawNote) {
    if (isMarkdownFileNode(projectEl, rawNote)) return 'mdfile';
    if (noteLooksLikeMarkdownAstNode(rawNote)) return 'mdnode';
    return 'none';
  }

  // Best-effort resolution of the Workflowy node the user currently has in
  // focus, used to open the docked panel immediately when dock mode is turned
  // on (rather than waiting for the next node click). Resolution order:
  //   1. The DOM-focused element's enclosing div[projectid] (the row the user
  //      is actively editing / has the caret in).
  //   2. The last mouse position's enclosing div[projectid].
  //   3. The currently zoomed-in project root (div.project.root[projectid]).
  //   4. The first div[projectid] in the document (last resort).
  function resolveCurrentPreviewNode() {
    try {
      const active = document.activeElement;
      if (active && active.closest) {
        const fromActive = active.closest('div[projectid]');
        if (fromActive) return fromActive;
      }
    } catch (e) { /* no-op */ }
    try {
      if (lastMousePos) {
        const atMouse = document.elementFromPoint(lastMousePos.x, lastMousePos.y);
        const fromMouse = atMouse && atMouse.closest && atMouse.closest('div[projectid]');
        if (fromMouse) return fromMouse;
      }
    } catch (e) { /* no-op */ }
    const zoomedRoot = document.querySelector('div.project.root[projectid]');
    if (zoomedRoot) return zoomedRoot;
    return document.querySelector('div[projectid]');
  }

  // @carto-group id=client-group-3 label="Group number three"

  // Build (once) the docked panel DOM. Subsequent calls return the cached
  // element. The panel's own clicks are isolated from the selection listener
  // (which would otherwise re-target/hide the preview on internal clicks).
  // "The Rail" (designer F): the ribbon-era dock DOM is gone. GlimpseUI builds
  // the deck (rail + drawer + Reader) and this binder points the dock's module
  // element variables at the Reader's elements, so every painter below
  // (displaySliceInDock, renderDockedList, applyDockedServerWarning,
  // showSliceSyncStatus, applyFreezeUi's note, the readback) works unchanged.
  // The ribbon's five refresh closures all collapse into one Reader repaint.
  let dockedLeafCountValue = null;   // the `bottom N` value shown as a Reader chip

  // @beacon[
  //   id=glimpse-ui@reader-snapshot,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Builds the read-only state snapshot GlimpseUI paints the Reader chrome from (provenance, freeze, rows/selection, render_scope, per-tab view knobs, find state, size/leaf chips, tag-mutation gate). Pure read of module state; called by glimpseUiReaderRefresh on every repaint chokepoint.,
  // ]
  function glimpseUiReaderSnapshot() {
    const rows = Array.isArray(dockedListRows) ? dockedListRows : [];
    const sel = (dockedSelectedIndex >= 0 && dockedSelectedIndex < rows.length) ? rows[dockedSelectedIndex] : null;
    const rootRow = rows.length ? rows[0] : null;
    const isFrozenDom = !!(dockedRenderSource === 'dom' && dockedFrozen && frozenDomCapturedTree());
    let canMutate = false;
    if (dockedRenderSource === 'slice' || isFrozenDom) {
      dockedSelectedIndices.forEach((i) => { const r = rows[i]; if (r && r.uuid) canMutate = true; });
    }
    const isTextView = (dockedRenderContentFormat === 'raw_text') || (dockedSourceViewMode === 'source');
    const hasText = !!(dockedRenderedSource && dockedRenderedSource.trim());
    const findActive = isTextView && hasText;
    const sinceVal = getMdPreviewSince();
    return {
      open: isDockedPanelShown(), frozen: !!dockedFrozen, source: dockedRenderSource, rootUuid: dockedRootUuid,
      rootName: rootRow ? String(rootRow.text || rootRow.name || '').trim() : '',
      rows, selectedIndex: dockedSelectedIndex, selectedUuid: sel ? (sel.uuid || null) : null,
      selectedCount: dockedSelectedIndices ? dockedSelectedIndices.size : 0,
      renderScope: dockedRenderScope,
      sortBy: getMdPreviewSortBy(), sortDir: getMdPreviewSortDir(), headingsOnly: getMdPreviewHeadingsOnly(),
      since: sinceVal, sinceToken: SinceCodec.toToken(sinceVal), sortSinceAllowed: sortSinceAllowedNow(),
      copyIdMode: !!dockedCopyIdMode, sourceViewMode: dockedSourceViewMode, contentFormat: dockedRenderContentFormat,
      sizeLabel: hasText ? formatDockSizeLabel(dockedRenderedSource) : '', leafCount: dockedLeafCountValue,
      find: {
        active: findActive, hasRegex: !!dockedSourceSearchRegex, count: dockedSourceSearchCount,
        current: dockedSourceSearchCurrent, error: dockedSourceSearchError,
        navOk: findActive && !!dockedSourceSearchRegex && dockedSourceSearchCount > 0,
      },
      canMutateTags: canMutate,
    };
  }

  function glimpseUiReaderRefresh() {
    try {
      if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) GlimpseUI.updateReader(glimpseUiReaderSnapshot());
    } catch (e) { /* never let a repaint break a render path */ }
  }

  // A view-knob change (sort / direction / headings / since) from the Reader's
  // View popover: repaint, then re-render through the provenance-correct path
  // (frozen DOM -> the pinned captured tree; DOM root or slice -> Refresh).
  function glimpseUiAfterViewChange() {
    glimpseUiReaderRefresh();
    if (dockedFrozen && dockedRenderSource === 'dom') { refreshFrozenDomAfterViewChange(); return; }
    if (dockedRootUuid || dockedRenderSource === 'slice') refreshDockedMarkdownPanel();
  }

  // Slice-group import shared by the Slices drawer (clipboard or file): parse,
  // confirm the REPLACE, persist through the one durable funnel.
  function importSliceGroupsFromText(text, source) {
    let parsed;
    try { parsed = parseSliceGroupsImport(text); }
    catch (e) { return { ok: false, error: (e && e.message) ? e.message : 'invalid JSON' }; }
    let normCount = parsed.groups.length;
    try {
      if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.normalizeExpandGroups) {
        normCount = GlimpseHotkeys.normalizeExpandGroups(parsed.groups).length;
      }
    } catch (e) { /* raw count */ }
    const existing = currentExpandGroupsCopy();
    const proceed = window.confirm(
      'Import ' + normCount + ' slice group' + (normCount === 1 ? '' : 's') + ' from ' + source
      + '?\n\nThis REPLACES your current ' + existing.length + ' slice group' + (existing.length === 1 ? '' : 's') + ' on THIS machine.');
    if (!proceed) return { ok: true, cancelled: true, count: 0 };
    persistExpandGroups(parsed.groups, parsed.active);
    return { ok: true, count: normCount };
  }

  // @beacon[
  //   id=glimpse-ui@build-api,
  //   slice_labels=nexus--md-preview,nexus--explorer,
  //   kind=ast,
  //   comment=The ONE object the presentation layer (glimpse-ui.js / glimpse-ui-drawers.js) may call: request helpers, state accessors and persistence of the client, each delegating to the existing plumbing (applySliceGroupIntoDock, toggleDockFreeze, requestAnchorListForWidget, persistExpandGroups, ...). Add a method here rather than letting the UI reach into module state.,
  // ]
  function buildGlimpseUiApi() {
    const wsOpen = () => !!(ws && ws.readyState === WebSocket.OPEN);
    return {
      fallbackCopy,
      settings: () => extensionSettings,
      persistSetting: persistMdPreviewSetting,
      dockTopOffset: getDockTopOffsetPx, dockWidth: getDockWidthPx, dockHeight: getDockHeightPx,
      applyListFraction: applyDockListFraction,
      hotkeys: () => hotkeyConfig,
      fmt: { sliceGroupDisplayName, sinceToDisplayToken, sinceShapeState },
      state: glimpseUiReaderSnapshot,
      // Reader
      openReader: () => { try { hideMarkdownPreview(); } catch (e) { /* ignore */ } showDockedMarkdownPanelPreserved(); },
      closeReader: hideDockedMarkdownPanelVisualOnly,
      clearReader: hideDockedMarkdownPanel,
      toggleFreeze: () => { toggleDockFreeze(); },
      refresh: () => { if (dockedRootUuid || dockedRenderSource === 'slice') refreshDockedMarkdownPanel(); },
      syncView: () => {
        if (dockedRenderSource === 'slice' && __activeSliceWatcher && typeof __activeSliceWatcher.startSync === 'function') __activeSliceWatcher.startSync('button');
        else showDockToast('Nothing to sync: apply a slice with expand/collapse ops first.', 3000);
      },
      setSort: (mode) => { if (!sortSinceAllowedNow()) return; setTabModalState({ sort_by: mode }); glimpseUiAfterViewChange(); },
      toggleSortDir: () => {
        if (!sortSinceAllowedNow() || getMdPreviewSortBy() === 'none') return;
        setTabModalState({ sort_dir: (getMdPreviewSortDir() === 'desc') ? 'asc' : 'desc' }); glimpseUiAfterViewChange();
      },
      toggleHeadings: () => { setTabModalState({ headings_only: !getMdPreviewHeadingsOnly() }); glimpseUiAfterViewChange(); },
      commitSince: (v) => {
        if (!sortSinceAllowedNow()) return { ok: false, error: 'freeze to use' };
        const parsed = SinceCodec.fromTokenResult(String(v || '').trim());
        if (parsed.error) {
          dockedServerSinceError = parsed.error; dockedSinceEmptyWindow = false;
          try { applyDockedServerWarning(); } catch (e) { /* ignore */ }
          glimpseUiReaderRefresh();
          return { ok: false, error: parsed.error };
        }
        setTabModalState({ since: parsed.spec });
        dockedServerSinceError = ''; dockedSinceEmptyWindow = false;
        glimpseUiAfterViewChange();
        return { ok: true };
      },
      setSourceView: (mode) => { dockedSourceViewMode = (mode === 'source') ? 'source' : 'rendered'; repaintDockedBottomPane(); glimpseUiReaderRefresh(); },
      applyFind: (q, opts) => applyDockSourceSearch(q, opts),
      navigateFind: (dir) => navigateDockSourceSearch(dir),
      selectRow: (i) => setDockedSelection(i, true),
      copyMarkdown: copyDockedAsMarkdown,
      selectAllCopy: selectAllAndCopyDocked,
      copyFocus: copyGlimpseFocusForSelectedRow,
      copySelectedId: () => { const r = dockedListRows[dockedSelectedIndex]; if (r && r.uuid) copyNodeIdSearchString(r.uuid); },
      toggleCopyId: () => { dockedCopyIdMode = !dockedCopyIdMode; refreshCopyIdBtnUi(); },
      openTags: () => { try { openTagMutationPopup(); } catch (e) { /* ignore */ } },
      // Lightning Rod
      lightning: (mode, query, matchScope, scoped) => { _lightningBoxScope = matchScope || 'name'; return triggerLightningRod(mode, query, matchScope, scoped); },
      dynSlice: () => triggerDynamicSliceGroup(),
      // Anchors
      listAnchors: (opts) => requestAnchorListForWidget(Object.assign({ treeView: true, includeRawText: false }, opts || {})),
      renderAnchor: (uuid) => _renderAnchorFromPopup(uuid),
      toggleFavorite: (uid, desired, families) => requestAnchorDockUpdate(families ? { dockHandle: uid, favorite: desired, families } : { dockHandle: uid, favorite: desired }),
      readAnchorOpts: _readAnchorPopupOptions, saveAnchorOpts: _saveAnchorPopupOptions,
      // Slices
      groups: currentExpandGroupsCopy, activeGroupId: currentActiveGroupId, persistGroups: persistExpandGroups,
      buildSliceTree: (groups) => buildNestedDisplayItems(groups, parseSliceGroupName, new Set(), true),
      parseName: parseSliceGroupName, displayName: sliceGroupDisplayName,
      applyGroup: (gid, opts) => applySliceGroupIntoDock(gid, opts),
      copySearch: (gid, flash) => _copySliceGroupSearchString(gid, flash),
      readApplyOpts: _readSliceApplyOptions, saveApplyOpts: _saveSliceApplyOptions,
      exportJson: buildSliceGroupsExportJson, exportFilename: sliceGroupsExportFilename, downloadText: downloadTextFile,
      importSliceGroups: importSliceGroupsFromText, explainer: buildSliceGroupExplainer,
      genGroupId: () => { try { if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.genGroupId) return GlimpseHotkeys.genGroupId(); } catch (e) { /* ignore */ } return genId('grp-'); },
      setThisTabAsDefault,
      setSliceApplyDialogState: (st) => { sliceApplyDialogState = st || null; },
      // Tabs
      getAlias: getEndpointAlias,
      getEndpointId: () => { try { return getEndpointId(); } catch (e) { return null; } },
      isDefaultTab: () => { let my = null; try { my = getEndpointId(); } catch (e) { my = null; } return !!my && brokerDefaultEndpointId === my; },
      toggleDefaultTab,
      markAliasEdited: () => { endpointAliasBoxEdited = true; },
      commitAlias: (inputEl, explicit) => commitEndpointAliasBox(inputEl, explicit === true),
      bindAliasInput: (inputEl) => { endpointAliasInputEl = inputEl; try { syncEndpointAliasBox(); } catch (e) { /* ignore */ } },
      savedTabsExport: () => Promise.resolve(openSavedTabsExportPopup()).catch((e) => setSavedTabsStatus('Export failed: ' + ((e && e.message) ? e.message : String(e)), false)),
      savedTabsImport: (shift) => {
        try { if (shift) openSavedTabsFileImport(); else openSavedTabsImportDialog(); }
        catch (e) { setSavedTabsStatus('Import failed: ' + ((e && e.message) ? e.message : String(e)), false); }
      },
      savedTabsPickDock: () => Promise.resolve(openSavedTabsDockPicker()).catch((e) => setSavedTabsStatus('Dock picker failed: ' + ((e && e.message) ? e.message : String(e)), false)),
      // Jobs / cache
      refreshCache: () => {
        if (!wsOpen()) { showDockToast('⚠ Not connected (cannot refresh the cache).', 4000); return; }
        ws.send(JSON.stringify({ action: 'refresh_nodes_export_cache' }));
        if (uuidNavigatorOutputEl) { uuidNavigatorOutputEl.textContent = 'Refreshing /nodes-export cache...'; armRefreshCacheStatusWatchdog('manual refresh button'); }
      },
      setCacheSkip: (enabled) => {
        if (!wsOpen()) { showDockToast('⚠ Not connected (cannot set the skip window).', 4000); return false; }
        ws.send(JSON.stringify({ action: 'set_cache_refresh_skip', enabled: !!enabled, duration_seconds: 60 }));
        return true;
      },
      setCacheSkipState: (active, deadlineMs) => { cacheRefreshSkipActiveForStatus = !!active; cacheRefreshSkipDeadlineMsForStatus = deadlineMs || 0; },
      clearJobHistory: () => {
        if (!wsOpen()) { if (cartoJobsEl) cartoJobsEl.textContent = 'WebSocket not connected (cannot clear job history).'; return; }
        try { ws.send(JSON.stringify({ action: 'carto_clear_job_history' })); if (cartoJobsEl) cartoJobsEl.textContent = 'Clearing terminal CARTO job history...'; }
        catch (err) { console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_clear_job_history send failed:`, err); }
      },
      copyJobStatus: (done) => {
        const lines = Array.isArray(lastRenderedCartoStatusLines) ? lastRenderedCartoStatusLines : [];
        const text = lines.length ? lines.join('\n') : 'No active CARTO jobs.';
        if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(() => done(true), () => fallbackCopy(text, done));
        else fallbackCopy(text, done);
      },
      bindJobsHost: (hostEl) => { cartoJobsEl = hostEl; },
      resolveUuidPath: (uuid) => { uuidNavigatorFullMode = true; requestUuidPath(uuid); },
      extractUuid: extractUuidFromText,
      // root titles for the Slice groups drawer's definition line (null when the daemon does not answer)
      resolveNodeTitles: (uuids) => requestResolveNodeTitles(uuids),
      wsOpen,
    };
  }

  // @beacon[
  //   id=glimpse-md-dock@ensure-panel,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Mounts the deck (GlimpseUI.mount with the api object) once and binds the dock's module element variables (dockedPanelEl = the deck body, dockedListEl = the outline, dockedRenderEl = the document pane, dockedWarnEl / _sliceSyncStatusEl / dockedFreezeNoteEl / dockedStatusFooterEl = the notices and footer) plus the sink that turns legacy widget status writes into Activity entries; the five ribbon refresh closures all become one Reader repaint. Everything visible is built by glimpse-ui.js; nothing here draws.,
  // ]
  function ensureDockedMarkdownPanel() {
    if (dockedPanelEl) return dockedPanelEl;
    const r = GlimpseUI.mount(buildGlimpseUiApi());
    dockedPanelEl = r.body;
    dockedListEl = r.outline;
    dockedRenderEl = r.render;
    dockedWarnEl = r.warn;
    _sliceSyncStatusEl = r.sync;
    dockedFreezeNoteEl = r.freezeNote;
    dockedStatusFooterEl = r.foot;
    uuidNavigatorEl = r.deck;          // the selection listener ignores clicks inside the deck
    uuidNavigatorOutputEl = r.sink;    // legacy status writers -> the Activity log
    const refresh = () => glimpseUiReaderRefresh();
    dockedSortWidgetRefresh = refresh;
    dockedSinceHeadingsRefresh = refresh;
    dockedLightningScopedRefresh = () => { refresh(); try { if (GlimpseUI.rod) GlimpseUI.rod.refresh(); } catch (e) { /* ignore */ } };
    dockedTagMutationBtnRefresh = refresh;
    dockedStatusFooterRefresh = refresh;
    refresh();
    return dockedPanelEl;
  }

  // THE unified geometry function: the deck owns its geometry, so this hands
  // off to GlimpseUI.applyLayout (dock side, size, outline orientation).
  // Replaces the old applyDockWidth(), kept below as a thin alias for its call sites.
  function applyDockGeometry() {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) GlimpseUI.applyLayout(); } catch (e) { /* ignore */ }
  }

  // Alias for existing call sites.
  function applyDockWidth() { applyDockGeometry(); }

  function applyDockListFraction() {
    if (!dockedListEl) return;
    const frac = getDockListFraction();
    // List region uses a flex-basis derived from the fraction of available
    // content height; render region flexes to fill the rest.
    dockedListEl.style.flex = `0 0 ${(frac * 100).toFixed(1)}%`;
  }

  // Walk the VISIBLE DOM subtree under projectEl and build a flat, ordered
  // list of { uuid, depth, text }. depth is relative to the root (0). text is
  // the raw node name (including trailing tags) exactly as the DOM shows it.
  // Visibility semantics: collapsed nodes have no rendered children and are
  // naturally absent. Off-bottom virtualized nodes are likewise absent
  // (covered by the warning bar).
  // @carto-group id=client-group-10 label="Client group ten"

  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildFlatVisibleNodeList-4rko,
  //   role=__lambdao_1.buildFlatVisibleNodeList,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function buildFlatVisibleNodeList(projectEl) {
    const rows = [];
    function visit(el, depth) {
      const uuid = el.getAttribute('projectid') || extractItemIdFromDomNode(el) || '';
      const text = (extractNodeName(el) || '').trim();
      const rawNote = extractNodeNote(el) || '';
      // Left-margin icon class: 'mdfile' → \ud83d\udcd8, 'mdnode' → bullet,
      // 'none' → no icon.
      const kind = classifyDockRowKind(el, rawNote);
      // Does this node have COLLAPSED children (children exist but are not
      // rendered because the node is collapsed)? Used to pick the
      // collapsed-vs-leaf bullet glyph for Markdown nodes. detectCollapsed-
      // Children encapsulates the DOM heuristic (confirmed against live DOM).
      const collapsed = detectCollapsedChildren(el);
      // Skip the root itself from the indented list body? No — include it as
      // depth 0 so the user sees where the slice is rooted.
      rows.push({ uuid, depth, text, el, kind, collapsed });
      const childrenContainer = el.querySelector(':scope > .children');
      if (!childrenContainer) return;
      const childEls = childrenContainer.querySelectorAll(':scope > div[projectid]');
      for (let i = 0; i < childEls.length; i++) {
        visit(childEls[i], depth + 1);
      }
    }
    visit(projectEl, 0);
    return rows;
  }

  // Heuristic: does this Workflowy row have children that are currently
  // COLLAPSED (i.e., children exist on the item but are not rendered in the
  // DOM because the node is collapsed)? This drives the collapsed-vs-leaf
  // bullet glyph in the flat list.
  //
  // PLACEHOLDER PENDING DOM CONFIRMATION: Workflowy's exact collapsed-state
  // markers vary; this checks the most common signals. It is intentionally
  // conservative — if we cannot positively determine collapsed-with-children,
  // we return false (treat as leaf) so we never show a misleading ▸. Will be
  // tightened once the console probe confirms the real class/attribute.
  function detectCollapsedChildren(el) {
    // "Does this node have HIDDEN descendants?" Drives the special list
    // bullet. We use Workflowy's own DATA MODEL as the authoritative,
    // timing-independent source of truth, because the DOM-side halo class
    // ('bullet--show-halo') is painted lazily by Workflowy — it can be absent
    // at the instant we walk the DOM and only appear once the node becomes
    // active. The model never lies: if WF says the node has more children
    // than we actually rendered as rows in the DOM, the remainder are hidden
    // (fully collapsed, OR partially shown under a tag filter — both count).
    if (!el) return false;
    try {
      // Count children we actually rendered as DOM rows under this node.
      var cc = el.querySelector(':scope > .children');
      var renderedKids = cc ? cc.querySelectorAll(':scope > div[projectid]').length : 0;
      // Ask the WF model how many children the node REALLY has.
      var uuid = el.getAttribute('projectid');
      if (uuid && typeof WF !== 'undefined' && WF && typeof WF.getItemById === 'function') {
        var item = WF.getItemById(uuid);
        if (item && typeof item.getChildren === 'function') {
          var kids = item.getChildren();
          var modelKids = (kids && typeof kids.length === 'number') ? kids.length : 0;
          if (modelKids > renderedKids) return true; // some children are hidden
          if (modelKids > 0) return false;           // all children are shown
        }
      }
      // Fallbacks when the WF model is unavailable: trust Workflowy's own
      // halo bullet modifier, then the 'collapsed' row class.
      var bulletEl = el.querySelector(':scope > .name .bullet, :scope > .bullet');
      if (bulletEl && /\bbullet--show-halo\b/i.test(bulletEl.className || '')) return true;
      if (/\bcollapsed\b/i.test(el.className || '')) return true;
      return false;
    } catch (e) {
      return false; // conservative: never show a misleading hidden-descendants glyph
    }
  }

  // Delegate row painting to the shared owner; selection and DOM enrichment
  // stay host-owned, with the same row references and click callback.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDockedList-oxcg,
  //   role=__lambdao_1.renderDockedList,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Delegates row painting to GlimpseMd.renderRowList with the dock's list/sort/selection/click/emoji state; shared painter preserves DOM and _rowEl effects.,
  // ]
  function renderDockedList() {
    if (!dockedListEl) return;
    GlimpseMd.renderRowList(dockedListEl, dockedListRows, {
      sortBy: getMdPreviewSortBy(), sortDir: getMdPreviewSortDir(),
      selected: dockedSelectedIndices, primary: dockedSelectedIndex,
      onClick: handleDockRowClick, markdownEmoji: MARKDOWN_EMOJI,
    });
  }

  // Set the selected list row, update marker/highlight, scroll it into view,
  // and (when renderSelection) re-render the bottom region for that row's
  // visible subtree.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.setDockedSelection-kkji,
  //   role=__lambdao_1.setDockedSelection,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Selects a dock list row and (when renderSelection) re-renders the bottom pane. Bumps the shared monotonic dockedRenderGeneration on a genuine row change so any in-flight reply for the previous selection is discarded -- one of the render-intent claim sites of the ONE shared supersession clock (see dockedRenderGeneration). Tagged f8-expand for the async-render-correctness slice.,
  // ]
  function setDockedSelection(index, renderSelection) {
    if (!dockedListRows.length) return;
    const clamped = Math.max(0, Math.min(index, dockedListRows.length - 1));
    // ISSUE-2 GUARD: if the selection is moving to a DIFFERENT row, the pane no
    // longer holds good content for the (new) selection. Clear the stamp so a
    // failed render of the NEW row correctly shows the server-unavailable
    // error, even though the previous row's good content is still painted (the
    // single-mode path leaves it in place to avoid a flash). A re-select of the
    // SAME row keeps the stamp (the good view is still valid for it).
    {
      const newRow = dockedListRows[clamped];
      const newUuid = (newRow && newRow.uuid) || null;
      if (newUuid !== dockedRenderedGoodUuid) {
        dockedRenderedGoodUuid = null;
      }
    }
    // STEP-2: a new selection is a new render intent. Bump the generation so
    // any in-flight reply for the PREVIOUS selection is discarded when it
    // lands (it captured the old generation). Bump only on a genuine change so
    // a re-select of the same row does not needlessly invalidate a good reply.
    if (clamped !== dockedSelectedIndex) {
      dockedRenderGeneration++;
      mdTrace('setSelection.changed_genBump', { from: dockedSelectedIndex, to: clamped, newGen: dockedRenderGeneration });
    }
    dockedSelectedIndex = clamped;
    // PHASE 1 MULTI-SELECT: a plain single-select (this path) COLLAPSES any
    // active multi-selection to exactly the clamped row. Modified clicks go
    // through handleDockRowClick, which manages dockedSelectedIndices itself
    // and then repaints markers via updateDockRowMarkers WITHOUT calling this.
    // So reaching setDockedSelection always means 'single-select this row'.
    dockedSelectedIndices = new Set([clamped]);
    dockedMultiAnchorIndex = clamped;
    dockedListRows.forEach((row, idx) => {
      if (!row._rowEl) return;
      const isSel = idx === clamped;
      row._rowEl.classList.toggle('selected', isSel);
      const marker = row._rowEl.querySelector('.glimpse-md-dock-marker');
      if (marker) marker.textContent = isSel ? '\u25CF' : '\u00A0';
      if (isSel && typeof row._rowEl.scrollIntoView === 'function') {
        row._rowEl.scrollIntoView({ block: 'nearest' });
      }
    });
    if (renderSelection) {
      renderDockedMarkdownForSelection();
      // 'Copy ID' toggle (Dan, 2026): when ON, ALSO copy this row's node search
      // string `id:<uuid>` to the clipboard. Purely ADDITIVE and gated behind
      // the toggle -- the render path above is untouched. Placed here (not in
      // the row click handler) so BOTH click and arrow-key selection copy, and
      // it reads the SAME selected row (dockedListRows[dockedSelectedIndex]),
      // whose .uuid is populated identically for DOM, sorted-server, and slice
      // rows. The UUID is occurrence-invariant, so no row-triple detail is
      // needed -- the bare node uuid is exactly what `id:<uuid>` search wants.
      if (dockedCopyIdMode) {
        const idRow = dockedListRows[dockedSelectedIndex];
        const idUuid = (idRow && idRow.uuid) || null;
        if (idUuid) {
          try { copyNodeIdSearchString(idUuid); } catch (e) { /* non-fatal */ }
        }
      }
      // Re-evaluate the scroll-to-bottom warning for the NEW selection. This is
      // the trigger the frozen mode relies on (clicking a descendant row in the
      // modal's top-half list re-renders the bottom AND re-checks completeness);
      // in unfrozen mode it also refines the warning as the selection marches
      // between rows. updateDockedWarning re-runs detectScrollBottomRequirement
      // and then applies the provable-completeness suppression for this row.
      const selRow = dockedListRows[dockedSelectedIndex];
      const projectEl = (selRow && selRow.el)
        || (dockedRootUuid && document.querySelector(`div[projectid="${dockedRootUuid}"]`))
        || null;
      try { updateDockedWarning(projectEl); } catch (e) { /* non-fatal */ }
    }
    // Re-sync the 🏷️ Tags… button enable state (selection changed).
    try { if (typeof dockedTagMutationBtnRefresh === 'function') dockedTagMutationBtnRefresh(); } catch (e) { /* ignore */ }
  }

  // PHASE 1 MULTI-SELECT (ap:MULTISEL) -- repaint every row's selection marker
  // + highlight from dockedSelectedIndices (the full selection set), with the
  // PRIMARY row (dockedSelectedIndex) scrolled into view. Used by the modified-
  // click paths (which manage the set directly) INSTEAD of setDockedSelection's
  // single-row marker loop. Purely cosmetic; no render side effects.
  // @beacon[
  //   id=glimpse-md-dock@update-dock-row-markers,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Repaint the docked tree-view selection markers/highlight from the multi-select set dockedSelectedIndices (Phase 1 ap:MULTISEL), primary row scrolled into view. The set-aware twin of setDockedSelection's single-row marker loop; used by the Ctrl/Cmd-toggle + Shift-range click paths.,
  // ]
  function updateDockRowMarkers() {
    dockedListRows.forEach((row, idx) => {
      if (!row._rowEl) return;
      const isSel = dockedSelectedIndices.has(idx);
      const isPrimary = idx === dockedSelectedIndex;
      row._rowEl.classList.toggle('selected', isSel);
      const marker = row._rowEl.querySelector('.glimpse-md-dock-marker');
      // Primary row: filled dot; other selected rows: hollow dot; unselected:
      // blank. This makes the marching cursor / range anchor visible amid the
      // set without a new CSS class.
      if (marker) {
        marker.textContent = isPrimary ? '\u25CF' : (isSel ? '\u25CB' : '\u00A0');
      }
      if (isPrimary && typeof row._rowEl.scrollIntoView === 'function') {
        row._rowEl.scrollIntoView({ block: 'nearest' });
      }
    });
    // Re-sync the 🏷️ Tags… button enable state (selection set changed).
    try { if (typeof dockedTagMutationBtnRefresh === 'function') dockedTagMutationBtnRefresh(); } catch (e) { /* ignore */ }
  }

  // PHASE 1 MULTI-SELECT (ap:MULTISEL) -- the docked tree-view row-click router.
  // Interprets the click's modifier keys:
  //   * plain click             -> single-select (delegates to
  //     setDockedSelection, byte-for-byte the pre-multi-select behavior).
  //   * Ctrl/Cmd-click (SLICE or FROZEN-DOM)  -> TOGGLE this row in/out of the
  //     selection set.
  //   * Shift-click (SLICE or FROZEN-DOM)     -> contiguous RANGE from the
  //     anchor origin to this row (current render order), replacing the set.
  // Multi-select is SLICE-MODE or FROZEN-DOM-MODE: both carry the occurrence-
  // exact (uuid, ancestor_path, occurrence) triple the server needs to build
  // the covering subtree. In UNFROZEN DOM mode a modified click falls back to
  // a plain single-select (the live DOM is not a stable scope). When a toggle
  // empties the set, we fall back to a plain single-select of the clicked row
  // (never render 'nothing').
  // @beacon[
  //   id=glimpse-md-dock@handle-dock-row-click,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Docked tree-view row-click router for Phase 1 multi-select (ap:MULTISEL): plain click -> single-select via setDockedSelection; Ctrl/Cmd-click -> toggle row in/out of dockedSelectedIndices; Shift-click -> contiguous range from dockedMultiAnchorIndex. Multi-select is SLICE-mode OR FROZEN-DOM-mode (rows carry the occurrence-exact triple); unfrozen-DOM modified clicks degrade to single-select. Dispatches renderDockedMultiSelection (slice) or renderFrozenDomMultiSelection (frozen-DOM) when >1 selected, else the normal single-row render.,
  // ]
  function handleDockRowClick(idx, e) {
    if (!dockedListRows.length) return;
    const clamped = Math.max(0, Math.min(idx, dockedListRows.length - 1));
    const isSliceMode = (dockedRenderSource === 'slice');
    // FROZEN-DOM multi-select: the frozen captured tree is a stable scope the
    // server can re-project from (via _glimpse_dispatch_dom_capture), so
    // multi-select is valid here too. The frozenDomCapturedTree() check is
    // the GUARDRAIL A gate: it returns non-null only when the dock is frozen
    // AND a captured tree exists (below-threshold snapshot tree or
    // above-threshold frozen-single tree).
    const isFrozenDomMode = !!(
      dockedRenderSource === 'dom'
      && dockedFrozen
      && typeof frozenDomCapturedTree === 'function'
      && frozenDomCapturedTree()
    );
    const canMultiSelect = isSliceMode || isFrozenDomMode;
    const wantToggle = !!(e && (e.ctrlKey || e.metaKey));
    const wantRange = !!(e && (e.shiftKey));

    // Non-multi-select mode, or an unmodified click: single-select (unchanged path).
    if (!canMultiSelect || (!wantToggle && !wantRange)) {
      setDockedSelection(clamped, true);
      return;
    }

    if (wantRange) {
      // Contiguous range from the anchor origin (default the current primary
      // row) to the clicked row, inclusive, in render order. Replaces the set.
      const anchor = (dockedMultiAnchorIndex >= 0 && dockedMultiAnchorIndex < dockedListRows.length)
        ? dockedMultiAnchorIndex
        : (dockedSelectedIndex >= 0 ? dockedSelectedIndex : clamped);
      const lo = Math.min(anchor, clamped);
      const hi = Math.max(anchor, clamped);
      const next = new Set();
      for (let i = lo; i <= hi; i++) next.add(i);
      dockedSelectedIndices = next;
      // Primary becomes the clicked end; anchor origin is PRESERVED for a
      // subsequent shift-click to re-range from the same origin.
      dockedSelectedIndex = clamped;
    } else {
      // Ctrl/Cmd toggle: flip this row's membership. The clicked row becomes
      // the new anchor origin + primary (whether it was added or is the
      // remaining focus after a removal).
      if (dockedSelectedIndices.has(clamped)) {
        dockedSelectedIndices.delete(clamped);
        // If we emptied the set, fall back to a plain single-select so we
        // never render 'nothing'.
        if (dockedSelectedIndices.size === 0) {
          setDockedSelection(clamped, true);
          return;
        }
        // Keep a sensible primary: the clicked row was removed, so move the
        // primary to the highest remaining selected index (a stable choice).
        if (dockedSelectedIndex === clamped) {
          dockedSelectedIndex = Math.max(...dockedSelectedIndices);
        }
        dockedMultiAnchorIndex = dockedSelectedIndex;
      } else {
        dockedSelectedIndices.add(clamped);
        dockedSelectedIndex = clamped;
        dockedMultiAnchorIndex = clamped;
      }
    }

    // A new selection intent -> bump the shared supersession clock so any
    // in-flight render for the previous selection is discarded on arrival.
    dockedRenderGeneration++;
    updateDockRowMarkers();

    if (dockedSelectedIndices.size > 1) {
      if (isSliceMode) {
        renderDockedMultiSelection();
      } else {
        // FROZEN-DOM multi-select covering render: the frozen captured tree
        // + the selected rows' triples are sent to the server via
        // requestMarkdownModalRender(mode='rows'), which delegates to
        // _glimpse_dispatch_dom_capture. Does NOT touch dockedSliceContext,
        // does NOT adopt a render_scope, does NOT shrink the top-half list.
        renderFrozenDomMultiSelection();
      }
    } else {
      // Exactly one selected -> the normal single-row render (keeps the
      // primary in sync + reuses the per-row snapshot/on-demand path). We do
      // NOT call setDockedSelection (it would reset the set); render directly.
      renderDockedMarkdownForSelection();
    }
  }

  // PHASE 1 MULTI-SELECT (ap:MULTISEL) -- render the MINIMAL COVERING SUBTREE
  // over the current multi-selection into the bottom pane. Builds a mode='rows'
  // focus from the selected dockedListRows' occurrence-exact triples, folds it
  // into a variant of the dock's STORED render_spec (the server-adopted scope),
  // and issues a FULL-DOCUMENT render (requestSliceModalRender) -- the server
  // returns the covering-subtree markdown (all-or-nothing exact-or-error). The
  // top-half list is left intact (multi-select never shrinks it). Guarded by
  // the render generation so a stale reply is dropped.
  // @beacon[
  //   id=glimpse-md-dock@render-dock-multi-selection,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Phase 1 multi-select (ap:MULTISEL) covering-subtree renderer: builds a mode='rows' focus from the selected dock rows' occurrence-exact triples, folds it into a copy of the stored dockedSliceContext.render_spec, and fires a full-document requestSliceModalRender so the server composes the minimal covering subtree. Render-generation guarded; slice_row_stale surfaces the re-apply message. Leaves the top-half list intact.,
  // ]
  function renderDockedMultiSelection() {
    if (!dockedRenderEl) return;
    if (dockedRenderSource !== 'slice') return;  // slice-mode only
    const baseSpec = dockedSliceContext && dockedSliceContext.render_spec;
    if (!baseSpec || typeof baseSpec !== 'object') {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] multi-select render: no `
        + 'stored render_spec on dockedSliceContext; cannot project the '
        + 'covering subtree. Re-apply the slice.');
      return;
    }
    // Build the rows focus from the selected rows (shared helper).
    const rowsFocus = buildRowsFocusFromDockSelection();
    if (!rowsFocus) {
      // Degenerate (shouldn't happen -- the caller gates on size > 1); fall
      // back to the single-row render rather than a pointless round trip.
      renderDockedMarkdownForSelection();
      return;
    }
    // A spec VARIANT carrying the rows focus. We deep-ish copy the stored spec
    // and override focus; VIEW knobs (sort/since/headings) are read fresh from
    // the dock by requestSliceModalRender, exactly like the per-row path.
    const rowsSpec = Object.assign({}, baseSpec, {
      focus: rowsFocus,
    });
    const reqGeneration = dockedRenderGeneration;
    requestSliceModalRender(rowsSpec, {}).then((res) => {
      if (reqGeneration !== dockedRenderGeneration) return;  // superseded
      // slice_row_stale is a SUCCESS-shaped reply (success:true) with its own
      // re-apply message -- keep its dedicated branch FIRST.
      if (res && res.success === true && res.slice_row_stale) {
        if (dockedRenderEl) {
          dockedRenderEl.innerHTML = composedMarkdownToHtml(
            '*' + (res.error || 'A selected row is stale. Re-apply the slice.') + '*'
          );
        }
        setDockedRenderedSource('');
        setDockedLeafCount(null);
        return;
      }
      // WSLIVE Stage-4 gap fix: surface a null (transport) OR any structured
      // failure (notably a code:'unknown_endpoint' ghost) into the render pane
      // with the SPECIFIC actionable message -- previously only the null case
      // was handled and a success:false reply blanked the pane.
      if (surfaceRenderFailure(res, {
        renderEl: dockedRenderEl,
        fallbackMessage: 'Could not render the selected rows (server unavailable or error). Try again.',
      })) {
        return;
      }
      // The covering-subtree markdown is a whole document; leaf-count 'bottom N'
      // is meaningless for a multi-cover, so clear the label.
      setDockedLeafCount(null);
      applyDockedServerMarkdown(res.markdown || '', !!res.truncated);
    });
  }

  // PHASE 1 MULTI-SELECT (ap:MULTISEL) -- the FROZEN-DOM twin of
  // renderDockedMultiSelection. Renders the MINIMAL COVERING SUBTREE over
  // the current multi-selection from the EPHEMERAL captured tree the dock
  // pinned at freeze, instead of re-projecting from the /nodes-export cache.
  // Sends the captured tree + a mode='rows' focus to the server via
  // requestMarkdownModalRender(mode='rows'), which delegates to
  // _glimpse_dispatch_dom_capture (the SAME composer the render_spec="modal"
  // agent read uses). The server validates each selected row against the
  // sorted captured forest (all-or-nothing exact-or-error), routes through
  // the shared materializer's _multi_focus_render_forest_with_origin, and
  // returns the covering-subtree markdown.
  //
  // ARCHITECTURAL GUARDRAILS (per GPT-5.5 audit + Opus 4.8 refinements):
  //   * Does NOT touch dockedSliceContext or RenderProjectionSpec (dom_capture
  //     is ephemeral; the captured tree is never folded into a durable spec).
  //   * Does NOT adopt a render_scope or call displaySliceInDock/
  //     displayScopedDomCaptureInDock (those would mutate provenance).
  //   * Does NOT rebuild dockedListRows from the reply (the top-half list is
  //     left intact; multi-select never shrinks it).
  //   * Sort/since/headings are read from the CURRENT dock state so the
  //     occurrence triples resolve against the SAME sort the row list was
  //     built under (GUARDRAIL B).
  //   * The captured tree is sourced from frozenDomCapturedTree(), which
  //     abstracts below-threshold (snapshot tree) vs above-threshold
  //     (frozen-single tree) (GUARDRAIL A).
  // @beacon[
  //   id=glimpse-md-dock@render-frozen-dom-multi-selection,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Frozen-DOM multi-select covering-subtree renderer: builds a mode='rows' focus from the selected dock rows' occurrence-exact triples, sends the EPHEMERAL frozen captured tree through requestMarkdownModalRender(mode='rows') to _glimpse_dispatch_dom_capture, and paints the returned covering Markdown while leaving the top-half list and all provenance state untouched. This is the DOM-capture twin of renderDockedMultiSelection, deliberately NOT a RenderProjectionSpec/dockedSliceContext path.,
  // ]
  function renderFrozenDomMultiSelection() {
    if (!dockedRenderEl) return;
    // GUARDRAIL A: source the tree from the universal frozen-DOM captured-tree
    // accessor, which returns non-null for BOTH below-threshold (snapshot tree)
    // and above-threshold (frozen-single tree) frozen DOM views.
    const captured = frozenDomCapturedTree();
    if (!captured || !captured.tree) {
      if (dockedRenderEl) {
        dockedRenderEl.innerHTML = composedMarkdownToHtml(
          '*No frozen captured tree available. Freeze the dock first, then select rows.*'
        );
      }
      return;
    }
    // Build the rows focus from the selected rows (shared helper).
    const rowsFocus = buildRowsFocusFromDockSelection();
    if (!rowsFocus) {
      // Degenerate (shouldn't happen -- the caller gates on size > 1); fall
      // back to the single-row render.
      renderDockedMarkdownForSelection();
      return;
    }
    const reqGeneration = dockedRenderGeneration;
    requestMarkdownModalRender({
      rootUuid: captured.rootUuid || '',
      visibleTree: captured.tree,
      mode: 'rows',
      focus: rowsFocus,
    }).then((res) => {
      // Supersession: drop a reply if the user moved on / unfroze.
      if (reqGeneration !== dockedRenderGeneration) return;
      // GUARDRAIL B: surface ANY failure (transport, ghost, structured error)
      // via the shared failure helper so the user sees the actionable message.
      if (surfaceRenderFailure(res, {
        renderEl: dockedRenderEl,
        fallbackMessage: 'Could not render the selected rows (server unavailable or error). Try again.',
      })) {
        return;
      }
      // The covering-subtree markdown is a whole document; leaf-count 'bottom N'
      // is meaningless for a multi-cover, so clear the label.
      setDockedLeafCount(null);
      // Paint the bottom pane. Do NOT touch dockedListRows, dockedSliceContext,
      // dockedRenderScope, or any provenance state.
      applyDockedServerMarkdown(res.markdown || '', !!res.truncated);
    });
  }

  // Render the bottom region: the rendered Markdown for the SELECTED row's
  // currently-visible subtree. The Markdown is composed on the SERVER (the
  // canonical Python composer) and rendered to HTML here via marked.parse.
  // Falls back to plain text for non-Markdown nodes.
  // Delegate composed Markdown rendering to the shared owner, binding the
  // dock's presentation/search state. Shared by live and frozen render paths.
  // @beacon[
  //   id=carto-rev-md-modal@composed-md-to-html,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Thin dock delegate to GlimpseMd.toHtml: binds dockedSourceViewMode and dockedSourceSearchRegex and copies callback count/current into the dock find UI state. Shared module owns marked/KaTeX rendering and source/fallback HTML; live and frozen callers remain unchanged.,
  // ]
  function composedMarkdownToHtml(composed) {
    return GlimpseMd.toHtml(composed, {
      view: dockedSourceViewMode,
      findRegex: dockedSourceSearchRegex,
      onSearchState: ({ count, current }) => {
        dockedSourceSearchCount = count;
        dockedSourceSearchCurrent = current;
      },
    });
  }

  // CONTENT-FORMAT dispatcher (Dan, Aug 2026 — Lightning Rod). The docked pane
  // renders EITHER Markdown (marked.parse) OR RAW TEXT (escaped <pre>), and the
  // DECISION is the SERVER's, carried in render_scope.content_format ('markdown'
  // | 'raw_text') — the client NEVER guesses. This is the first time a cache
  // render returns text-not-Markdown (a Lightning Rod GATHER's tag outline);
  // every node-tree render stays 'markdown'. dockedRenderContentFormat holds
  // the CURRENT dock's format (set by displaySliceInDock from the adopted
  // scope) so per-row snapshot/single paints match it. Routing raw_text through
  // the SAME <pre> idiom composedMarkdownToHtml already uses as its plain
  // fallback keeps ONE plain-text rendering path.
  let dockedRenderContentFormat = 'markdown';
  function composedContentToHtml(content, contentFormat) {
    const fmt = (contentFormat || dockedRenderContentFormat || 'markdown');
    if (fmt === 'raw_text') {
      // SOURCE VIEW (Dan, 2026): route through the SAME <pre> choke the
      // source-view branch uses, so find-in-source highlighting applies to
      // native raw_text paints (the Lightning Rod gather outline) for free.
      return dockedSourceHtml(content || '');
    }
    return composedMarkdownToHtml(content || '');
  }

  // ════════════════════════════════════════════════════════════════════════
  // SOURCE VIEW MODE + FIND-IN-SOURCE (Dan, 2026)
  // ════════════════════════════════════════════════════════════════════════
  // A strictly CLIENT-side presentation feature on the dock's bottom pane.
  // The server still composes and returns the SAME Markdown string; NOTHING
  // upstream of composedMarkdownToHtml changes (no RenderProjectionSpec /
  // render_scope / wire field). The row pinned to the TOP of the bottom pane
  // (built in ensureDockedMarkdownPanel, between the splitter and the render
  // region) offers:
  //   • a [Rendered|Source] toggle — Source paints the identical composer
  //     string as escaped plain text (the SAME <pre> idiom the raw_text
  //     content format has always used), never through marked.parse;
  //   • a find-in-source box — the smart-grammar JS mini-twin of the
  //     server's build_search_predicate (lightning_rod_search.py), but
  //     HIGHLIGHT-only: bare terms, "quoted phrases", and * / ? globs are
  //     highlighted in-place; AND/OR structure is irrelevant to highlighting
  //     and NEGATED terms (- / !) are ignored in v1 (meaningless for
  //     highlight-in-place).
  // The effective text-view gate is (dockedRenderContentFormat === 'raw_text'
  // || dockedSourceViewMode === 'source') — so the gather outline (native
  // raw_text) gets the search box for free and the toggle is a harmless
  // no-op there (both presentations are the same <pre>). ALL text painting
  // (the source branch above AND the content-format dispatcher) routes
  // through the ONE choke point dockedSourceHtml, so highlighting applies
  // uniformly and re-applies automatically on every subsequent paint (row
  // click / Refresh / Apply / push).

  let dockedSourceViewMode = 'rendered';        // 'rendered' | 'source'
  let dockedSourceSearchRegex = null;           // combined highlight RegExp (gi) or null
  let dockedSourceSearchQuery = '';             // last applied query text
  let dockedSourceSearchError = '';             // bad-query message or ''
  let dockedSourceSearchCount = 0;              // matches in the current render
  let dockedSourceSearchCurrent = -1;           // index of the --current match
  // Element refs wired by ensureDockedMarkdownPanel.
  let dockedSourceSearchInputEl = null;
  let dockedSourceSearchPrevBtnEl = null;
  let dockedSourceSearchNextBtnEl = null;
  let dockedSourceSearchCountEl = null;

  // @beacon[
  //   id=md-dock@source-view-compile-search,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Thin dock query-compiler delegate to GlimpseMd.compileSourceSearch; the shared owner preserves the positive-term smart-highlight grammar and blank/malformed results.,
  // ]
  function compileDockSourceSearch(query) {
    return GlimpseMd.compileSourceSearch(query);
  }

  // @beacon[
  //   id=md-dock@source-view-html-choke,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Thin dock text-view delegate to GlimpseMd.sourceHtml: binds the current find regex and copies callback count/current into the dock nav state; the shared owner alone escapes text and builds pre/find marks.,
  // ]
  function dockedSourceHtml(text) {
    return GlimpseMd.sourceHtml(text, {
      findRegex: dockedSourceSearchRegex,
      onSearchState: ({ count, current }) => {
        dockedSourceSearchCount = count;
        dockedSourceSearchCurrent = current;
      },
    });
  }

  // Apply (or clear) the find-in-source query: compile, record, re-paint.
  // opts.nav (Enter/Shift+Enter path) additionally jumps one match after the
  // repaint. A malformed query surfaces via the count label (never throws).
  function applyDockSourceSearch(query, opts) {
    const compiled = compileDockSourceSearch(query);
    if (!compiled.ok) {
      dockedSourceSearchError = compiled.error || 'bad query';
      refreshDockSourceSearchUi();
      return;
    }
    dockedSourceSearchError = '';
    dockedSourceSearchQuery = (query || '').trim();
    dockedSourceSearchRegex = compiled.regex;
    // Re-paint so highlights apply/clear in whatever text view is showing; in
    // RENDERED markdown mode the recorded regex simply rides along until the
    // next source/raw_text paint (or a toggle) picks it up.
    repaintDockedBottomPane();
    if (opts && opts.nav && dockedSourceSearchCount > 0) {
      navigateDockSourceSearch(opts.nav > 0 ? 1 : -1);
    }
  }

  // Move the --current highlight to the next/previous match (wrap-around)
  // and scroll it into view inside the bottom pane.
  function navigateDockSourceSearch(dir) {
    if (!dockedRenderEl || !dockedSourceSearchRegex || dockedSourceSearchCount <= 0) return;
    let idx = dockedSourceSearchCurrent + (dir || 1);
    if (idx < 0) idx = dockedSourceSearchCount - 1;
    if (idx >= dockedSourceSearchCount) idx = 0;
    dockedSourceSearchCurrent = idx;
    const marks = dockedRenderEl.querySelectorAll('mark.glimpse-dock-src-hit');
    marks.forEach((mEl) => mEl.classList.remove('glimpse-dock-src-hit--current'));
    const curEl = marks[idx];
    if (curEl) {
      curEl.classList.add('glimpse-dock-src-hit--current');
      try { curEl.scrollIntoView({ block: 'center' }); }
      catch (e) { try { curEl.scrollIntoView(); } catch (e2) { /* ignore */ } }
    }
    refreshDockSourceSearchUi();
  }

  // Repaint the find-in-source row's gating/count state. Called from
  // setDockedRenderedSource (the every-paint hook, char-count precedent) and
  // from the toggle/apply/nav paths. Cheap; pure DOM state read + label sync.
  function refreshDockSourceSearchUi() {
    const isTextView = (dockedRenderContentFormat === 'raw_text')
      || (dockedSourceViewMode === 'source');
    const hasText = !!(dockedRenderedSource && dockedRenderedSource.trim());
    const active = isTextView && hasText;
    if (dockedSourceSearchInputEl) {
      dockedSourceSearchInputEl.disabled = !active;
      dockedSourceSearchInputEl.style.opacity = active ? '1' : '0.45';
      dockedSourceSearchInputEl.style.cursor = active ? 'text' : 'not-allowed';
    }
    const navOk = active && !!dockedSourceSearchRegex && dockedSourceSearchCount > 0;
    [dockedSourceSearchPrevBtnEl, dockedSourceSearchNextBtnEl].forEach((b) => {
      if (!b) return;
      b.disabled = !navOk;
      b.style.opacity = navOk ? '1' : '0.4';
      b.style.cursor = navOk ? 'pointer' : 'default';
    });
    if (dockedSourceSearchCountEl) {
      if (!active) {
        dockedSourceSearchCountEl.textContent = '';
        dockedSourceSearchCountEl.style.color = '#8a9099';
      } else if (dockedSourceSearchError) {
        dockedSourceSearchCountEl.textContent = '\u26A0 ' + dockedSourceSearchError;
        dockedSourceSearchCountEl.style.color = '#e8c84d';
      } else if (!dockedSourceSearchRegex) {
        dockedSourceSearchCountEl.textContent = '';
        dockedSourceSearchCountEl.style.color = '#8a9099';
      } else if (dockedSourceSearchCount === 0) {
        dockedSourceSearchCountEl.textContent = '0 matches';
        dockedSourceSearchCountEl.style.color = '#8a9099';
      } else {
        dockedSourceSearchCountEl.textContent = (dockedSourceSearchCurrent + 1)
          + '/' + dockedSourceSearchCount;
        dockedSourceSearchCountEl.style.color = '#9ecbff';
      }
    }
    glimpseUiReaderRefresh();
  }

  // @beacon[
  //   id=md-dock@source-view-repaint,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Instant LOCAL re-paint of the dock bottom pane from the held dockedRenderedSource through composedContentToHtml (current content_format honored) -- the Source/Rendered toggle's apply step and the find-in-source re-highlight step. NO server round trip, NO render-generation claim (synchronous; an in-flight reply that lands afterward paints through the current mode, correct by construction); preserves scrollTop. Cluster siblings: compileDockSourceSearch / dockedSourceHtml / applyDockSourceSearch / navigateDockSourceSearch / refreshDockSourceSearchUi.,
  // ]
  function repaintDockedBottomPane() {
    if (!dockedRenderEl) return;
    const scroll = dockedRenderEl.scrollTop;
    const src = dockedRenderedSource;
    if (src && src.trim()) {
      dockedRenderEl.innerHTML = composedContentToHtml(src, dockedRenderContentFormat);
    } else {
      dockedRenderEl.innerHTML = '';
    }
    dockedRenderEl.scrollTop = scroll;
    refreshDockSourceSearchUi();
  }

  // Format a character count as a compact KB label for the ribbon. Uses the
  // UTF-8 byte length (the meaningful 'size' of the text), 1 KB = 1024 bytes.
  function formatDockSizeLabel(text) {
    const s = text || '';
    let bytes;
    try {
      bytes = (typeof TextEncoder !== 'undefined')
        ? new TextEncoder().encode(s).length
        : s.length;
    } catch (e) {
      bytes = s.length;
    }
    const kb = bytes / 1024;
    // Sub-10 KB shows one decimal; larger rounds to whole KB. Empty shows 0.
    const num = kb === 0 ? '0' : (kb < 10 ? kb.toFixed(1) : Math.round(kb).toString());
    return `${num} KB`;
  }

  // Record the exact SOURCE text now shown in the bottom render region and
  // refresh the ribbon char-count label. Called from every branch of
  // renderDockedMarkdownForSelection (including the empty/blank branches, with
  // '') so the label and the 'Copy MD' button always reflect what's visible.
  function setDockedRenderedSource(text) {
    dockedRenderedSource = text || '';
    if (dockedCharCountEl) {
      dockedCharCountEl.textContent = formatDockSizeLabel(dockedRenderedSource);
    }
    // SOURCE VIEW (Dan, 2026): this is the every-paint hook -- keep the
    // find-in-source row's gating + count label in sync with what just
    // rendered (char-count label precedent, one line).
    try { refreshDockSourceSearchUi(); } catch (e) { /* ignore */ }
  }

  // Paint the ribbon LEAF COUNT label (Feature 1): the since="bottom N" value
  // for the currently-selected row (leaves from that row down to
  // end-of-render; [ap:TVIIBN] 4d(a): the positional tail is spelled
  // 'bottom N' -- 'last N' now means the N NEWEST everywhere, so the ribbon's
  // keep-this-row-and-everything-below-it suggestion MUST say bottom).
  // Pass a non-negative number to show `bottom N`; pass null/undefined/negative
  // (an unresolvable or stale focus, a non-slice render, or a whole-document
  // view we don't want to advertise) to CLEAR the label so it never shows a
  // wrong/stale number. The server is the single computation source
  // (leaf_count_from_row over the final render tree); this only displays it.
  function setDockedLeafCount(n) {
    dockedLeafCountValue = (typeof n === 'number' && isFinite(n) && n >= 0) ? n : null;
    glimpseUiReaderRefresh();
    if (!dockedLeafCountEl) return;
    if (typeof n === 'number' && isFinite(n) && n >= 0) {
      dockedLeafCountEl.textContent = `bottom ${n}`;
    } else {
      dockedLeafCountEl.textContent = '';
    }
  }

  // @beacon[
  //   id=glimpse-md-dock@show-dock-toast,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=The ONE dock toast authority: every client-side confirmation or warning goes through GlimpseUI.toast, the deck's toast stack (at most three at once, click to dismiss, auto-timeout, a ⚠ prefix styles a warning). Pure client UI state; no persistence.,
  // ]
  function showDockToast(message, ms) {
    try { if (typeof GlimpseUI !== 'undefined' && GlimpseUI.isMounted()) GlimpseUI.toast(message, ms); } catch (e) { /* non-fatal */ }
  }

  // ---------------------------------------------------------------------------
  // SHARED render/action FAILURE SURFACING (WSLIVE Stage-4 gap fix, Dan 2026).
  //
  // The server/broker now emit SPECIFIC, ACTIONABLE failure replies -- most
  // importantly the endpoint-liveness ghost reply
  //   { success:false, code:'unknown_endpoint', error:'...re-register...retry' }
  // (STEP 1 / STEP 3 / AMENDMENT A). But several browser call sites still
  // collapsed EVERY non-success into a generic 'server unavailable or error'
  // toast, a bare 'ERR' flash, or (worse) fell through to rendering empty
  // content -- exactly the opaque/silent failure the endpoint-liveness work
  // exists to eliminate. This ONE helper is the single place that turns a
  // render/action reply into the right user-facing message, so every caller
  // surfaces the server's actionable text identically.
  //
  // Contract (mirrors the three failure modes the callers already distinguish):
  //   * res == null            -> genuine TRANSPORT failure (cold socket /
  //                               reconnect failed / 12s reply timeout). The
  //                               request never got a reply. Message: transport
  //                               unavailable, retry.
  //   * res.code ==            -> endpoint-liveness GHOST. The tab's endpoint
  //     'unknown_endpoint'        was dropped (MV3 SW reconnect) and has been
  //                               asked to re-register in the background; the
  //                               user should simply RETRY in a moment. We
  //                               prefer res.error (the server's own actionable
  //                               wording) and fall back to a clear default.
  //   * res.success !== true   -> any OTHER structured failure: surface
  //                               res.error verbatim (it is already actionable
  //                               -- e.g. 'No slice group available', a slice
  //                               projection invariant, a malformed query),
  //                               falling back to the caller's fallbackMessage.
  //
  // Returns TRUE iff a failure was surfaced (so the caller can early-return),
  // FALSE when res is a success the caller should proceed to render. It NEVER
  // itself renders content -- it only shows a toast (and, when a dock render
  // element is supplied, paints the message into the bottom pane so a
  // per-row/covering render does not silently blank). This is UI propagation
  // ONLY: no protocol, routing, retry, or broker behavior is touched here.
  // @beacon[
  //   id=glimpse-md-dock@surface-render-failure,
  //   role=ƒ surfaceRenderFailure(res, opts): the single UI helper that turns a render/action reply into the right user-facing failure message,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=The ONE place that converts a dock render/action reply into a user-facing failure, so every caller surfaces the server's actionable text identically instead of a bare 'ERR' flash or a silent blank. Distinguishes the three failure modes the endpoint-liveness work defined: res==null -> TRANSPORT failure (no reply / cold socket / timeout); res.code=='unknown_endpoint' -> endpoint-liveness GHOST (tab dropped on an MV3 SW reconnect, already asked to re-register in the background -> retry), preferring the server's own res.error; res.success!==true -> any other structured failure surfaced verbatim (fallback to the caller's fallbackMessage). Returns true iff a failure was surfaced (caller early-returns), false on a success to render. UI propagation ONLY: shows a toast, optionally paints the message into the supplied dock render element and clears the source/leaf-count -- it NEVER renders content and touches no protocol/routing/retry/broker behavior.,
  // ]
  function surfaceRenderFailure(res, opts) {
    const o = (opts && typeof opts === 'object') ? opts : {};
    // A success reply the caller should render -> not a failure.
    if (res && res.success === true) return false;
    // slice_row_stale is a SUCCESS-shaped reply (success:true) the callers
    // already handle specially; if a caller routes it here defensively, treat
    // it as 'not our failure' so their existing stale branch owns it.
    if (res && res.success === true && res.slice_row_stale) return false;

    const fallback = (typeof o.fallbackMessage === 'string' && o.fallbackMessage)
      ? o.fallbackMessage
      : 'Render failed (server unavailable or error).';
    const prefix = (typeof o.prefix === 'string') ? o.prefix : '\u26A0 ';
    const ms = (Number.isFinite(o.ms) && o.ms > 0) ? o.ms : 6000;

    let message;
    if (!res) {
      // Transport failure: no reply at all.
      message = 'GLIMPSE server unavailable (no reply). It may be reconnecting '
        + '\u2014 wait a moment and try again.';
    } else if (String(res.code || '') === 'unknown_endpoint') {
      // Endpoint-liveness ghost: the server already asked the tab to
      // re-register; the user just needs to retry. Prefer the server's own
      // actionable wording.
      message = res.error
        || 'This tab\u2019s endpoint was dropped during a service-worker '
         + 'reconnect and has been asked to re-register. Try again in a moment.';
    } else {
      // Any other structured failure: the server's error is already actionable.
      message = res.error || res.message || fallback;
    }

    // Optional flash hook (e.g. a button label swap) so existing button UX is
    // preserved; the toast carries the actual message.
    try { if (typeof o.flash === 'function') o.flash('ERR'); } catch (e) { /* ignore */ }
    try { showDockToast(prefix + message, ms); } catch (e) { /* non-fatal */ }
    // When a render element is supplied, paint the message into the bottom pane
    // so a per-row / covering render surfaces the failure instead of blanking.
    if (o.renderEl) {
      try {
        o.renderEl.innerHTML = composedMarkdownToHtml('*' + prefix + message + '*');
        o.renderEl.scrollTop = 0;
      } catch (e) { /* non-fatal */ }
      try { if (typeof setDockedRenderedSource === 'function') setDockedRenderedSource(''); } catch (e) { /* ignore */ }
      try { if (typeof setDockedLeafCount === 'function') setDockedLeafCount(null); } catch (e) { /* ignore */ }
    }
    return true;
  }

  // ---------------------------------------------------------------------------
  // 'Copy ID' toggle (Dan, 2026) — copy a node's Workflowy search string.
  //
  // When dockedCopyIdMode is ON, selecting a tree-view row (click or arrow)
  // ALSO copies the string `id:<uuid>` — the node's Workflowy SEARCH STRING —
  // to the clipboard, and flashes a showDockToast confirming it. Pasting that
  // string into Workflowy's search box reveals/locates the node (an
  // undocumented Workflowy feature). We copy the full search string (not the
  // bare UUID) so a single paste Just Works, teaching the feature by doing.
  //
  // Reuses the SAME navigator.clipboard -> fallbackCopy path every other copy
  // action in this file uses (copyDockedAsMarkdown, the UUID widget, etc.), so
  // there is one clipboard idiom. This is the ONLY behavior added on selection;
  // the row's normal render path is left entirely unchanged (this rides on top
  // of it, gated behind the toggle).
  // ---------------------------------------------------------------------------
  // @beacon[
  //   id=glimpse-md-dock@copy-node-id-search-string,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Docked Markdown modal 'Copy ID' feature: copy a tree-view row's Workflowy SEARCH STRING `id:<uuid>` to the clipboard (via the shared navigator.clipboard->fallbackCopy path) and flash a showDockToast telling the user to paste it into Workflowy's search box to reveal the node. Invoked (toggle-gated on dockedCopyIdMode) from setDockedSelection so both click and arrow-key selection copy; the full search string is copied (not the bare UUID) so a single paste locates the node.,
  // ]
  function copyNodeIdSearchString(uuid) {
    if (!uuid) return;
    const searchString = `id:${uuid}`;
    const flash = (ok) => {
      showDockToast(
        ok
          ? `Copied \u201C${searchString}\u201D \u2014 paste into Workflowy search to reveal this node`
          : 'Copy failed',
        4000,
      );
    };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(searchString).then(() => flash(true), () => fallbackCopy(searchString, flash));
      } else {
        fallbackCopy(searchString, flash);
      }
    } catch (e) {
      fallbackCopy(searchString, flash);
    }
  }

  // Build the FULL RenderProjectionSpec blob for the docked modal's CURRENT
  // cache-sourced view, with the selected row folded in as spec.focus.
  //
  // ONE SOURCE OF TRUTH (Aug 2026): this helper is used by BOTH
  // (1) the MCP-initiated get_current_modal_render_spec WS leaf query
  //     (glimpse(render_spec='modal')), and
  // (2) the ribbon '\u2318 focus' copy button (fallback pasted blob).
  // Keeping these two consumers on one helper prevents drift between "server
  // asks the tab" and "human copies the blob". It reads ONLY in-memory dock
  // state: dockedSliceContext.render_spec (the server-adopted scope) +
  // dockedListRows[dockedSelectedIndex] (the occurrence-exact row identity).
  // No compute, no nested round trip, no renderer; the Python composer remains
  // the sole renderer when the server re-projects this spec.
  // Universal FROZEN-DOM captured-tree accessor (render_spec="modal" DOM-frozen
  // mod #3). ONE conceptual source for 'the pinned tree the dock is currently
  // frozen over in DOM mode', regardless of the below/above-threshold split:
  //   • above-threshold freeze -> dockedFrozenSingleTree (FROZEN-DOM-SINGLE),
  //   • below-threshold freeze -> dockedServerSnapshotTree (the snapshot INPUT
  //     tree stashed at prepare time, mod #2).
  // INVARIANT: if (dockedFrozen && dockedRenderSource==='dom') then this
  // returns a non-null {tree, rootUuid} (the threshold governs ONLY row-click
  // timing, NEVER whether a frozen tree exists). Returns null when not
  // frozen-DOM or (defensively) no tree was captured. The captured tree is an
  // EPHEMERAL client input, NOT a durable server scope -- it deliberately
  // stays OUT of the RenderProjectionSpec system.
  // @beacon[
  //   id=glimpse-md-dock@current-render-spec-with-focus,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=ONE shared client helper that builds the full render_spec blob for the dock's current cache-sourced view, merging dockedSliceContext.render_spec (the server-adopted scope) with the currently-selected row as spec.focus. Used by BOTH the get_current_modal_render_spec WS leaf query (render_spec='modal') and the '⌖ focus' copy button (fallback paste blob), so the two surfaces cannot drift. Pure in-memory state read; no rendering, no WS round-trip; the server re-projects through the Python composer.,
  // ]
  function frozenDomCapturedTree() {
    if (!dockedFrozen || dockedRenderSource !== 'dom') return null;
    if (dockedFrozenSingleActive && dockedFrozenSingleTree) {
      return {
        tree: dockedFrozenSingleTree,
        rootUuid: dockedFrozenSingleRootUuid || dockedRootUuid || '',
      };
    }
    if (dockedServerSnapshotTree) {
      return {
        tree: dockedServerSnapshotTree,
        rootUuid: dockedServerSnapshotRootUuid || dockedRootUuid || '',
      };
    }
    // Option-B fallback (mod #2): a frozen-DOM state with no retained tree
    // (cold-socket freeze, or an older path). Best-effort re-serialize the
    // current live DOM at the known root so render_spec="modal" still has a
    // tree to compose from. This is the documented costlier fallback; the
    // preferred path (retained snapshot/single tree) covers the common cases.
    try {
      const projectEl = dockedRootUuid
        ? document.querySelector(`div[projectid="${dockedRootUuid}"]`)
        : null;
      if (projectEl) {
        const p = serializeVisibleTreeForModal(projectEl);
        return {
          tree: { root: p.root, children: p.children },
          rootUuid: (p.root && p.root.id) || dockedRootUuid || '',
        };
      }
    } catch (e) { /* fall through to null */ }
    return null;
  }

  // Build a canonical {mode:'rows', rows:[...]} focus from the current
  // multi-selection, or null when fewer than 2 usable rows are selected.
  // THE shared rows-focus builder: consumed by renderDockedMultiSelection
  // (slice), renderFrozenDomMultiSelection (frozen-DOM), and
  // currentDockSelectedFocus (render_spec="modal" / ⌘ focus copy). Pure read
  // of dockedListRows + dockedSelectedIndices; no side effects.
  function buildRowsFocusFromDockSelection() {
    if (!dockedSelectedIndices || dockedSelectedIndices.size < 2) return null;
    const idxs = Array.from(dockedSelectedIndices).sort((a, b) => a - b);
    const rows = [];
    idxs.forEach((i) => {
      const r = (Array.isArray(dockedListRows) && i >= 0 && i < dockedListRows.length)
        ? dockedListRows[i] : null;
      if (!r || !r.uuid) return;
      rows.push({
        uuid: String(r.uuid),
        ancestor_path: Array.isArray(r.ancestor_path) ? r.ancestor_path.map((p) => String(p)) : [],
        occurrence: (function () { try { return parseInt(r.occurrence, 10) || 0; } catch (e) { return 0; } })(),
      });
    });
    if (rows.length < 2) return null;
    return { mode: 'rows', rows: rows };
  }

  // Build the currently-selected row as a canonical {mode,uuid,ancestor_path,
  // occurrence} focus dict, or null when no row is selected (= whole scope).
  // Shared by BOTH the cache_render_spec and dom_captured_tree payload kinds.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.currentDockSelectedFocus-13po,
  //   role=__lambdao_1.currentDockSelectedFocus,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function currentDockSelectedFocus() {
    // PHASE 1 MULTI-SELECT (ap:MULTISEL): when >1 rows are selected, emit a
    // mode='rows' focus (the covering-subtree selection) so render_spec="modal"
    // and the '⌘ focus' copy faithfully reproduce exactly what the human is
    // looking at -- the minimal covering subtree over the selected rows. A
    // single (or zero) selection still emits the mode='row' focus (or null),
    // byte-for-byte the pre-multi-select behavior.
    var rowsFocus = buildRowsFocusFromDockSelection();
    if (rowsFocus) return rowsFocus;
    const row = (Array.isArray(dockedListRows)
      && dockedSelectedIndex >= 0
      && dockedSelectedIndex < dockedListRows.length)
      ? dockedListRows[dockedSelectedIndex] : null;
    if (row && row.uuid) {
      return {
        mode: 'row',
        uuid: String(row.uuid || ''),
        ancestor_path: Array.isArray(row.ancestor_path) ? row.ancestor_path.map((p) => String(p)) : [],
        occurrence: (function () { try { return parseInt(row.occurrence, 10) || 0; } catch (e) { return 0; } })(),
      };
    }
    return null;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.currentDockRenderSpecWithSelectedFocus-6cir,
  //   role=__lambdao_1.currentDockRenderSpecWithSelectedFocus,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function currentDockRenderSpecWithSelectedFocus() {
    try {
      // ── SLICE (cache-sourced) path: the durable RenderProjectionSpec scope.
      if (dockedRenderSource === 'slice'
          && dockedSliceContext
          && dockedSliceContext.render_spec
          && typeof dockedSliceContext.render_spec === 'object') {
        // Deep-ish copy so we never mutate the live stored spec when we fold
        // in the focus field. render_spec is a flat object of scalars + the
        // opaque lightning selection + (optionally) focus; a shallow spread +
        // fresh focus object is sufficient.
        const specOut = Object.assign({}, dockedSliceContext.render_spec);
        specOut.focus = currentDockSelectedFocus();  // null = whole scope
        return {
          success: true,
          modal_payload_kind: 'cache_render_spec',
          render_spec: specOut,
        };
      }

      // ── DOM-FROZEN path (render_spec="modal" DOM-frozen mods #1/#3): an
      // EPHEMERAL captured tree, NOT a cache scope. Return it as its OWN
      // TAGGED payload kind so the server composes from the pinned tree the
      // dock's render path already uses (matches-what-I'm-looking-at by
      // construction). We do NOT infer this from the ABSENCE of a render_spec
      // (mod #1): the payload kind is explicit.
      const captured = frozenDomCapturedTree();
      if (captured && captured.tree) {
        return {
          success: true,
          modal_payload_kind: 'dom_captured_tree',
          captured_tree: captured.tree,
          root_uuid: captured.rootUuid || '',
          focus: currentDockSelectedFocus(),  // null = whole captured tree
          // The dock's CURRENT view knobs (per-tab session state), so the
          // re-projection matches exactly what the human is looking at. The
          // agent MAY override these via the ov_* args on the server side.
          sort_by: getMdPreviewSortBy() || 'none',
          sort_direction: getMdPreviewSortDir() || 'asc',
          since: getMdPreviewSince(),
          headings_only: !!getMdPreviewHeadingsOnly(),
        };
      }

      // ── UNFROZEN DOM (mod #8): defer for v1 with a helpful 'freeze first'.
      if (dockedRenderSource === 'dom') {
        return {
          success: false,
          error: 'The docked Markdown modal is DOM-sourced but NOT frozen, so '
            + 'its current tree is not reproducible. Freeze the dock first '
            + '(the \uD83D\uDD12 Freeze button) to pin the current view, then '
            + 'retry render_spec="modal".',
        };
      }

      // ── Nothing to reproduce.
      return {
        success: false,
        error: 'The docked Markdown modal is not currently showing a '
          + 'cache-sourced render or a frozen DOM view. Apply a slice (or push '
          + 'a scope), or freeze a DOM view, then retry render_spec="modal".',
      };
    } catch (e) {
      return { success: false, error: (e && e.message) ? e.message : String(e) };
    }
  }

  // Saved Tabs (Tier-0) EXPORT — the page-world half of the cross-tab collect.
  // The SW surveys every Workflowy tab (chrome.tabs.query + chrome.tabs.
  // sendMessage) and asks each one for its stored modal render spec; this
  // responder answers from the ONE shared builder the ⚡/⌖ focus button and
  // the render_spec='modal' WS leaf query use (currentDockRenderSpecWith-
  // SelectedFocus) — so the exported blob is BYTE-IDENTICAL to the ⚡ button's
  // clipboard output and cannot drift from it. Only the cache_render_spec
  // payload kind carries an exportable spec: the stored render_spec blob is
  // forwarded VERBATIM (never re-minted, re-prefixed or normalized — all three
  // group_id flavors round-trip byte-exact). A dom_captured_tree (frozen DOM)
  // or a refusal is reported AS-IS so the widget can LIST the tab as not-
  // exportable with its reason ([ap:2JBVUY] Ask 1 — never silently dropped).
  // The reply also carries this tab's endpoint identity (endpoint_id keys the
  // export rows; alias may be empty — the row rides anyway). Extension-
  // INTERNAL plumbing: this never touches the broker WebSocket nor the
  // protected render_slice_modal / apply_slice_in_dock server wire.
  // @beacon[
  //   id=saved-tabs@spec-request-responder,
  //   role=function handleSavedTabsSpecRequest(payload),
  //   slice_labels=nexus--md-preview,saved-tabs,
  //   kind=ast,
  //   comment=Page-world responder for the SW's cross-tab Saved-Tabs export survey: answer with currentDockRenderSpecWithSelectedFocus()'s stored render_spec blob VERBATIM (cache_render_spec only; frozen-DOM/refusals reported as-is for the not-exportable list) plus this tab's endpoint_id/alias, over the page-to-sw bridge — never the server wire,
  // ]
  function handleSavedTabsSpecRequest(payload) {
    const requestId = (payload && payload.request_id) ? String(payload.request_id) : '';
    if (!requestId) return;
    let result;
    try {
      const built = currentDockRenderSpecWithSelectedFocus();
      if (built && built.success === true
          && built.modal_payload_kind === 'cache_render_spec'
          && built.render_spec && typeof built.render_spec === 'object') {
        result = {
          ok: true,
          modal_payload_kind: 'cache_render_spec',
          render_spec: built.render_spec,  // VERBATIM — the stored blob
        };
      } else if (built && built.success === true) {
        // Frozen-DOM capture (ephemeral tree): report the kind, NOT the tree —
        // the payload format has no slot for it and the SW does not need it.
        result = { ok: true, modal_payload_kind: String(built.modal_payload_kind || '') };
      } else {
        result = {
          ok: false,
          error: (built && built.error) ? String(built.error) : 'render-spec builder returned no result',
        };
      }
    } catch (e) {
      result = { ok: false, error: (e && e.message) ? e.message : String(e) };
    }
    try {
      window.postMessage({
        [BRIDGE_SENTINEL]: true,
        direction: 'page-to-sw',
        kind: 'saved_tabs_spec_response',
        payload: {
          request_id: requestId,
          endpoint_id: getEndpointId(),
          alias: getEndpointAlias() || '',
          result,
        },
      }, '*');
    } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs spec response failed:`, e);
    }
  }

  // Saved Tabs (Tier-2) DRIVE receiver — this new tab's half of the §6
  // protocol (spec [ap:7S217K], unit T2A). One combined frame from the SW
  // drive: alias + spec. The normative steps: (1) a non-empty alias →
  // setEndpointAlias FIRST — it re-registers with the broker immediately and
  // retitles the tab (P4/G3); an EMPTY alias skips the alias-set (D3).
  // (2) Admission through savedTabsValidateEntrySpec — the SAME kernel as
  // single-entry import (exact group_id pre-validation against this tab's
  // chrome.storage.local mirror); a refusal responds {ok:false} and surfaces
  // locally. (3) Apply through the ONE shared funnel applySliceGroupIntoDock
  // with applySavedTabsEntry's receiver-identical opts (P5) — the spec rides
  // by OBJECT IDENTITY and is never mutated or re-keyed here (A1/G4; the
  // funnel's own normalization is going THROUGH the protected system,
  // [ap:HVAWAF]); the render generation is deliberately NOT claimed here —
  // displaySliceInDock claims at paint and force-freezes the modal by
  // construction (G5), a full-document paint with any saved row-focus
  // dropped. (4) On settle: respond {ok:true} iff res.success === true, else
  // {ok:false, error} — render failures already routed through the funnel's
  // ONE loud sink exactly as in the single-entry import. (5) The response
  // rides the page→SW bridge (the saved_tabs_spec_response precedent) and is
  // ALWAYS sent — bounded by the apply's own long render timeout plus the
  // socket-death settle (P7); the SW's apply cap backstops this tab dying.
  // @beacon[
  //   id=saved-tabs@drive-apply-receiver,
  //   role=handleSavedTabsDriveApply(payload): apply ONE drive-delivered entry (alias + spec) in this freshly created tab,
  //   slice_labels=nexus--md-preview,saved-tabs,
  //   kind=ast,
  //   comment=Saved-Tabs Tier-2 drive receiver (page world, spec [ap:7S217K] §6): non-empty alias -> setEndpointAlias FIRST (re-registers + retitles immediately, P4/G3); admission via savedTabsValidateEntrySpec (the SAME kernel as single-entry import — exact group_id pre-validation); apply through the ONE shared funnel applySliceGroupIntoDock with applySavedTabsEntry's receiver-identical opts (spec untouched by object identity — A1/G4, [ap:HVAWAF]; generation unclaimed — displaySliceInDock claims at paint and force-freezes, G5); a NAME-ONLY frame (spec null + non-empty alias, follow-up 2) stops after the alias-set and answers ok:true with nothing applied; the terminal saved_tabs_drive_apply_response rides the page-to-sw bridge and is ALWAYS sent (bounded by the long render timeout + the socket-death settle, P7); failures loud via the funnel's ONE sink + the Saved-Tabs status line,
  // ]
  async function handleSavedTabsDriveApply(payload) {
    const p = (payload && typeof payload === 'object') ? payload : {};
    const driveId = (p.drive_id != null) ? p.drive_id : null;
    const entryIndex = (p.entry_index != null) ? p.entry_index : null;
    let responded = false;
    const respond = (isOk, error) => {
      if (responded) return;
      responded = true;
      try {
        window.postMessage({
          [BRIDGE_SENTINEL]: true,
          direction: 'page-to-sw',
          kind: 'saved_tabs_drive_apply_response',
          payload: (error != null)
            ? { drive_id: driveId, entry_index: entryIndex, ok: isOk, error: String(error) }
            : { drive_id: driveId, entry_index: entryIndex, ok: isOk },
        }, '*');
      } catch (e) {
        console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs drive apply response failed:`, e);
      }
    };
    try {
      // STEP 1 — alias FIRST (G3): a non-empty alias is set before the apply
      // begins; setEndpointAlias re-registers with the broker immediately
      // (P4). An EMPTY alias skips the alias-set — the tab stays unnamed
      // (D3; the drive's progress row is labeled by the fallback).
      if (typeof p.alias === 'string' && p.alias.length > 0) {
        try {
          setEndpointAlias(p.alias);
        } catch (e) {
          // A failed alias-set must not silently drop the entry: surface it
          // locally and CONTINUE — the render is the entry's substance (the
          // tab lands unnamed, T3-class; never a false success — A9).
          console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] saved-tabs drive alias set failed:`, e);
          setSavedTabsStatus('\u26A0 drive: alias set failed ('
            + ((e && e.message) ? e.message : String(e)) + ') — applying anyway', false);
        }
      }
      // NAME-ONLY entry (follow-up 2, Dan, [ap:DLGU66]): no spec object, but a
      // saved name — the alias step above WAS the whole job. Apply nothing
      // (no render, no admission, no focus) and answer ok:true. A spec-less
      // entry WITHOUT a name falls through to admission and fails as before.
      if ((!p.spec || typeof p.spec !== 'object')
          && typeof p.alias === 'string' && p.alias.length > 0) {
        setSavedTabsStatus('\uD83C\uDFF7\uFE0F Named this tab "' + p.alias + '" from the saved-tabs '
          + 'drive \u2014 it has no saved specification, so nothing was applied.', true);
        respond(true);
        return;
      }
      // STEP 2 — admission: the SAME kernel as single-entry import (exact
      // group_id pre-validation against this tab's chrome.storage.local
      // mirror). The payload spec rides BY OBJECT IDENTITY into it (A1/G4).
      const check = savedTabsValidateEntrySpec({ spec: p.spec });
      if (!check.ok) {
        setSavedTabsStatus('\u26A0 ' + check.error, false);
        respond(false, check.error);
        return;
      }
      const spec = check.spec;
      // STEP 3 — the ONE shared apply funnel with the receiver-identical opts
      // of the single-entry import (P5): the view knobs come from the spec
      // itself, the generous long-render timeout applies, and the generation
      // stays unclaimed (the paint claims it and force-freezes — G5).
      const res = await applySliceGroupIntoDock(check.gid, {
        sortBy: (spec.sort_by === null || spec.sort_by === undefined)
          ? null
          : ((typeof spec.sort_by === 'string' && spec.sort_by) ? spec.sort_by : 'none'),
        sortDir: (typeof spec.sort_direction === 'string' && spec.sort_direction)
          ? spec.sort_direction : 'asc',
        since: (spec.since != null ? sinceFromWire(spec.since) : null),
        headingsOnly: !!spec.headings_only,
        descendPolicy: (String(spec.descend_policy || '').trim().toLowerCase() === 'stop_at_child_anchors')
          ? 'stop_at_child_anchors' : 'all',
        rootUuid: check.rid,
        matchScope: (typeof spec.match_scope === 'string') ? spec.match_scope : 'name',
        lightning: check.lightning,
        renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS,
        fallbackMessage: 'Saved-tabs drive apply failed (server unavailable or error).',
      });
      // STEP 4 — the terminal answer on settle (A9: the response only ever
      // echoes what the apply reported). Render failures already surfaced
      // through the funnel's ONE loud sink, exactly as in the single-entry
      // import.
      if (res && res.success === true) {
        // E2: RE-SELECT the saved row focus (if any) — read VERBATIM from
        // the RAW drive-frame spec (the wire carries it untouched; no wire
        // change) through the SAME shared helper the import routes use.
        // Fail SOFT: a missing saved row keeps the full document + a loud
        // status line; the terminal response still echoes the APPLY's
        // success (A9) — the drive never fails an entry over focus.
        const focusRes = restoreSavedTabsRowFocus(p.spec && p.spec.focus);
        if (focusRes.status === 'restored') {
          setSavedTabsStatus('\u2713 Applied from the saved-tabs drive — the '
            + 'saved row focus was re-selected (' + focusRes.count
            + (focusRes.count === 1 ? ' row).' : ' rows).'), true);
        } else if (focusRes.status === 'stale') {
          setSavedTabsStatus('\u26A0 Applied from the saved-tabs drive — '
            + 'saved focus row(s) no longer present — showing the full '
            + 'document.', false);
        } else {
          setSavedTabsStatus('\u2713 Applied from the saved-tabs drive — the '
            + 'modal shows the FULL document.', true);
        }
        respond(true);
      } else {
        const detail = (res && res.error)
          ? String(res.error)
          : 'render timed out or returned no result (try Refresh, or check the MCP server log).';
        setSavedTabsStatus('\u26A0 Drive apply failed: ' + detail, false);
        respond(false, detail);
      }
    } catch (e) {
      // STEP 4 (throw path) — the response is ALWAYS sent (§6 step 4).
      const detail = (e && e.message) ? e.message : String(e);
      try {
        setSavedTabsStatus('\u26A0 Drive apply failed: ' + detail, false);
      } catch (e2) { /* the status line is best-effort; the response is not */ }
      respond(false, detail);
    }
  }

  // @beacon[
  //   id=glimpse-md-dock@copy-glimpse-focus,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Feature 2 dock affordance ('GLIMPSE what the modal is showing right now'): copy the FULL render_spec blob (scope + selected-row focus) as compact JSON to the clipboard, so the human hands it to an agent verbatim as workflowy_glimpse(render_spec=<blob>) to render EXACTLY this row's option-Y view server-side. Uses the SAME currentDockRenderSpecWithSelectedFocus() helper as the render_spec='modal' WS leaf query, preventing copy-vs-query drift. This closes the old scope gap from the bare focus triple: the blob carries group_id/root_uuid/match_scope/etc. AND the focus field. Reuses the shared navigator.clipboard->fallbackCopy idiom + showDockToast. Only meaningful for a cache-sourced SLICE render (dockedRenderSource==='slice'); in DOM mode it toasts guidance instead. One-shot (not a toggle).,
  // ]
  function copyGlimpseFocusForSelectedRow() {
    // render_spec reproduction is only well-defined for a cache-sourced slice
    // render: the copied blob carries BOTH the server-side scope
    // (group_id/root_uuid/match_scope/etc.) and the selected-row focus. A live
    // DOM render has no server-side scope to reproduce against, and a bare
    // live-DOM GLIMPSE has no render_spec focus to apply -- so guide the user
    // instead of copying a blob that would do nothing.
    if (dockedRenderSource !== 'slice') {
      showDockToast(
        'GLIMPSE render_spec is available for an APPLIED slice (or a pushed raw '
        + 'dump) \u2014 apply a slice first, then copy the render spec.',
        5000,
      );
      return;
    }
    // FULL RENDER-SPEC blob (scope + focus), NOT a bare triple (Dan, Aug 2026
    // \u2014 the render_spec unification). Built by the ONE shared helper so the
    // fallback paste path and the render_spec='modal' WS query cannot drift.
    const built = currentDockRenderSpecWithSelectedFocus();
    if (!built || built.success !== true || !built.render_spec) {
      showDockToast(
        (built && built.error)
          ? built.error.replace('then retry render_spec="modal".', 'then copy a row\u2019s focus.')
          : 'No cache-sourced scope to copy \u2014 apply a slice (or push a scope) first.',
        4500,
      );
      return;
    }
    const json = JSON.stringify(built.render_spec);
    const flash = (ok) => {
      showDockToast(
        ok
          ? 'Copied GLIMPSE render spec \u2014 hand it to your agent as the '
            + 'workflowy_glimpse `render_spec` arg (it carries the slice + focus).'
          : 'Copy failed',
        5000,
      );
    };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(json).then(() => flash(true), () => fallbackCopy(json, flash));
      } else {
        fallbackCopy(json, flash);
      }
    } catch (e) {
      fallbackCopy(json, flash);
    }
  }

  // Reflect the 'Copy ID' toggle's ON/OFF state in its ribbon button label +
  // color (mirrors the headings-only toggle idiom). No-op until the button
  // exists. Kept as a named closure-free helper so both the click handler and
  // the initial build can call it.
  function refreshCopyIdBtnUi() {
    glimpseUiReaderRefresh();
    if (!dockedCopyIdBtnEl) return;
    dockedCopyIdBtnEl.textContent = dockedCopyIdMode
      ? '\uD83C\uDD94 Copy ID: ON'
      : '\uD83C\uDD94 Copy ID: OFF';
    dockedCopyIdBtnEl.style.background = dockedCopyIdMode
      ? 'rgba(102,179,255,0.30)'
      : 'rgba(255,255,255,0.06)';
    dockedCopyIdBtnEl.style.color = dockedCopyIdMode ? '#f5f6f8' : '#cdd2d8';
    dockedCopyIdBtnEl.style.fontWeight = dockedCopyIdMode ? '600' : '400';
  }

  // ---------------------------------------------------------------------------
  // TIER-2 GUI-sync STATUS PILL (the flashing live-GUI-sync countdown).
  // A PERSISTENT, wrapping, optionally-flashing status banner anchored to the
  // dock, distinct from showDockToast (which is transient, single-line, and
  // auto-hides). Used ONLY by the active slice watcher to show the 'GUI not
  // yet synced -- scroll within Ns' countdown + 'Pending slice ops: N'. It is
  // deliberately a SEPARATE surface from the Refresh/scroll-to-bottom MODAL-
  // completeness warning (which means the OPPOSITE thing about the modal); do
  // not conflate the two.
  // ---------------------------------------------------------------------------
  let _sliceSyncStatusEl = null;
  let _sliceSyncFlashTimer = null;
  function showSliceSyncStatus(message, opts) {
    // _sliceSyncStatusEl is the dedicated IN-FLOW row created in the panel
    // assembly (no longer an absolute overlay that covered the ribbon). If the
    // panel hasn't been built yet there is nothing to show.
    if (!_sliceSyncStatusEl) return;
    const flashing = !!(opts && opts.flashing);
    try {
      _sliceSyncStatusEl.textContent = message;
      _sliceSyncStatusEl.style.display = 'block';
      // Flash by toggling opacity on a ~600ms cadence while active.
      if (_sliceSyncFlashTimer) { clearInterval(_sliceSyncFlashTimer); _sliceSyncFlashTimer = null; }
      if (flashing) {
        let on = true;
        _sliceSyncStatusEl.style.opacity = '1';
        _sliceSyncFlashTimer = setInterval(() => {
          if (!_sliceSyncStatusEl) return;
          on = !on;
          _sliceSyncStatusEl.style.opacity = on ? '1' : '0.45';
        }, 600);
      } else {
        _sliceSyncStatusEl.style.opacity = '1';
      }
    } catch (e) { /* non-fatal */ }
  }
  function hideSliceSyncStatus() {
    try {
      if (_sliceSyncFlashTimer) { clearInterval(_sliceSyncFlashTimer); _sliceSyncFlashTimer = null; }
      if (_sliceSyncStatusEl) _sliceSyncStatusEl.style.display = 'none';
    } catch (e) { /* ignore */ }
  }

  // Copy the current bottom-region SOURCE (Markdown, or the plain note for the
  // non-md fallback) to the clipboard. Shared by the ribbon 'Copy MD' button
  // and the 'Select all' button. onDone(ok) is optional (used by Copy MD to
  // flash its label). Reuses the navigator.clipboard → fallbackCopy path so it
  // works across browsers / insecure contexts.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.copyDockedAsMarkdown-t4fl,
  //   role=__lambdao_1.copyDockedAsMarkdown,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function copyDockedAsMarkdown(onDone) {
    const text = dockedRenderedSource || '';
    const done = (ok) => { if (typeof onDone === 'function') { try { onDone(ok); } catch (e) {} } };
    if (!text) { done(false); return; }
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => done(true), () => fallbackCopy(text, done));
      } else {
        fallbackCopy(text, done);
      }
    } catch (e) {
      fallbackCopy(text, done);
    }
  }

  // Visually select ALL text in the rendered bottom region (so the user sees a
  // highlight), then copy the Markdown SOURCE to the clipboard and show a
  // confirming toast. The visual selection is rendered text; the CLIPBOARD
  // gets the faithful Markdown source (headings '#', code fences, etc.) via
  // copyDockedAsMarkdown — NOT the plain rendered text a manual Ctrl+C would
  // yield.
  function selectAllAndCopyDocked() {
    try {
      if (dockedRenderEl && window.getSelection) {
        const sel = window.getSelection();
        sel.removeAllRanges();
        const range = document.createRange();
        range.selectNodeContents(dockedRenderEl);
        sel.addRange(range);
      }
    } catch (e) { /* selection is best-effort; copy still proceeds */ }
    copyDockedAsMarkdown((ok) => {
      showDockToast(ok ? 'Copied to clipboard as markdown' : 'Copy failed', 3000);
    });
  }

  // ─────────────────────────────────────────────────────────────────────────
  // SERVER-RENDER plumbing for the docked Markdown modal (Dan, July 2026).
  // The browser serializes its VISIBLE tree and the SERVER composes the
  // Markdown STRING(s) (canonical, zoom-proof classification). The browser
  // renders the returned string with composedMarkdownToHtml (unchanged).
  // ─────────────────────────────────────────────────────────────────────────

  // Serialize the VISIBLE DOM subtree under projectEl into the nested
  // { root:{id,name,note}, children:[...] } payload the server composer
  // expects, AND accumulate the total visible text size (sum of name+note
  // lengths) used to pick the pre-render-all vs render-on-demand strategy.
  // Mirrors buildFlatVisibleNodeList's visibility semantics (collapsed +
  // off-bottom-virtualized nodes are naturally absent). Returns
  // { root, children, totalChars }.
  // @beacon[
  //   id=glimpse-md-dock@serialize-visible-tree,
  //   slice_labels=nexus--md-preview,live-dom,
  //   kind=ast,
  //   comment=Serialize the docked modal's VISIBLE DOM subtree into the nested {root,children} payload the server composer consumes, accumulating total visible name+note char size for the pre-render-threshold decision.,
  // ]
  function serializeVisibleTreeForModal(projectEl) {
    let totalChars = 0;
    function build(el) {
      const uuid = el.getAttribute('projectid') || extractItemIdFromDomNode(el) || '';
      const name = (extractNodeName(el) || '').trim();
      const note = extractNodeNote(el) || '';
      totalChars += name.length + note.length;
      const node = { id: uuid, name, note, children: [] };
      const childrenContainer = el.querySelector(':scope > .children');
      if (childrenContainer) {
        const childEls = childrenContainer.querySelectorAll(':scope > div[projectid]');
        for (let i = 0; i < childEls.length; i++) {
          node.children.push(build(childEls[i]));
        }
      }
      return node;
    }
    const rootNode = build(projectEl);
    return {
      root: { id: rootNode.id, name: rootNode.name, note: rootNode.note },
      children: rootNode.children,
      totalChars,
    };
  }

  // Resolve the docked-modal pre-render threshold (chars) from settings.
  function getModalPrerenderMaxChars() {
    const v = Number(extensionSettings.md_modal_prerender_max_chars);
    return Number.isFinite(v) ? Math.max(0, Math.round(v)) : 100000;
  }

  // Handle the server's render_markdown_modal_result by resolving the pending
  // promise keyed on request_id. Dispatched from the WS onmessage switch.
  function handleRenderMarkdownModalResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingModalRenders.get(rid);
    if (!pending) return;
    pendingModalRenders.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------------------
  // APPLY SLICE (Tier 1) â€” render a slice group's docked-modal view from the
  // server's CACHE projection (NOT the live virtualized DOM). Browser-initiated
  // correlated request (client-minted request_id), same rail as the docked
  // modal render + the copy button. The SERVER runs the whole no-DOM pipeline
  // (build_slice_subtree_from_cache -> build_expansion_plan ->
  // apply_expansion_plan_to_subtree -> the SAME shared composer) and returns
  // ONE Markdown STRING that is COMPLETE BY CONSTRUCTION, so we paint it into
  // the dock and suppress the scroll-to-bottom warning (cache_sourced). See
  // _handle_render_slice_modal in server.py.
  // @beacon[
  //   id=slice-groups@request-render-slice-modal,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire a render_slice_modal WS request (client-minted request_id + this tab's endpoint_id + the group_id, plus the dock's current sort_by/sort_direction) and resolve with the server's cache-projected slice render {success, markdown, cache_sourced, node_count, warnings}, or null on cold-socket/timeout. Mirrors requestCompileSliceSearch / requestMarkdownModalRender exactly. The server composes the Markdown (single source of truth); the client only paints the returned string into the dock.,
  // ]
  const pendingSliceModalRenders = new Map();  // request_id -> { resolve, timer }
  let sliceModalReqCounter = 0;

  // ── Apply-slice tree-view state (Dan, July 2026) ─────────────────────────
  // When a slice is applied, the dock's top-half list is populated from the
  // SERVER's ordered rows (each carrying the (uuid, ancestor_path, occurrence)
  // identity triple). dockedSliceRenderMode is 'snapshot' (server pre-rendered
  // every row's option-Y view, keyed by row-key -> instant clicks) or 'single'
  // (large slice -> request one row's view on demand via render_slice_row).
  // dockedSliceSnapshot is the row-key -> {markdown, truncated} map (snapshot
  // mode only). These are populated by displaySliceInDock and consumed by the
  // slice branch of renderDockedMarkdownForSelection. All null/empty outside
  // slice mode.
  let dockedSliceRows = null;          // Array<{uuid, depth, name, ancestor_path, occurrence}> | null
  let dockedSliceRenderMode = null;    // 'snapshot' | 'single' | null
  let dockedSliceSnapshot = null;      // Map<rowKey, {markdown, truncated}> | null

  // Build the stable row-key STRING from a row's (uuid, ancestor_path,
  // occurrence) triple. MUST match the server's _slice_row_key byte-for-byte
  // (same \x1f separators + layout) so a snapshot lookup and a re-projected
  // server render agree. uuid alone is not unique once a timestamp sort
  // re-emits a straddled ancestor, hence the triple.
  // @beacon[
  //   id=slice-groups@slice-row-key-js,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Browser twin of the server's _slice_row_key. Builds the stable string key for a tree-view row's (uuid, ancestor_path, occurrence) identity triple, MUST stay byte-for-byte identical to the Python side (same \x1f separators + layout) so a snapshot lookup (dockedSliceSnapshot keyed by this) and a re-projected server render agree. Cross-language contract point -- change both together.,
  // ]
  function sliceRowKey(row) {
    if (!row) return '';
    const uuid = String(row.uuid || '');
    const path = Array.isArray(row.ancestor_path) ? row.ancestor_path : [];
    let occ = 0;
    try { occ = parseInt(row.occurrence, 10) || 0; } catch (e) { occ = 0; }
    const pathStr = path.map((p) => String(p)).join('\x1f');
    return `${uuid}\x1f|${pathStr}\x1f#${occ}`;
  }

  // Snapshot-cache key for a DOM-mode row. When the server keyed the snapshot
  // by the row-identity triple ('row' -- the SORTED DOM case, where uuid is
  // not unique), use sliceRowKey; otherwise (the unsorted case) the key is the
  // bare uuid. Mirrors the server's render_keyed_by choice in
  // compose_markdown_modal_snapshot so lookups never collide under sorting.
  function dockedServerRowKey(row) {
    if (!row) return '';
    return (dockedServerRenderKeyedBy === 'row') ? sliceRowKey(row) : String(row.uuid || '');
  }

  // @beacon[
  //   id=slice-groups@compute-cache-render-timeout,
  //   role=function computeCacheRenderTimeoutMs(rowCount),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Shared generated timeout policy for cache-backed row renders. Grows from the interactive floor using the already-known final row count, caps at the established 180s long-render ceiling, and never inspects opaque LensSpec atoms; socket-close cleanup remains the immediate failure detector.,
  // ]
  function computeCacheRenderTimeoutMs(rowCount) {
    const n = Number.isFinite(Number(rowCount))
      ? Math.max(0, Math.floor(Number(rowCount))) : 0;
    const generated = 15000 + (1500 * n);
    return Math.min(
      CACHE_RENDER_LONG_TIMEOUT_MS,
      Math.max(INTERACTIVE_WS_REPLY_TIMEOUT_MS, generated),
    );
  }

  // @beacon[
  //   id=slice-groups@request-render-slice-row,
  //   role=async function requestSliceRowRender(spec, row, opts),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire an occurrence-exact render_slice_row re-projection from the stored RenderProjectionSpec. The opaque scope (including a canonical render_lens recipe) and row focus ride in one render_spec blob; the request uses the shared row-count-generated cache timeout with an optional bounded override, while socket death still settles immediately through failAllPendingSliceRenders.,
  // ]
  async function requestSliceRowRender(spec, row, opts) {
    // The SOLE calling convention is a single RenderProjectionSpec object +
    // the clicked `row`. Unpack the spec's SCOPE fields (group_id / root_uuid /
    // lightning / match_scope / descend_policy) into the locals the body reads,
    // so the per-row re-projection reuses the EXACT scope the full-document
    // render used (the occurrence-exact invariant). The VIEW knobs (sort /
    // since / headings_only) are read from the CURRENT dock state on the row
    // path, NOT from the spec, so a row click reflects the dock's current
    // sort/since/headings as ONE coherent set. A non-spec 1st arg is a
    // programming error: log and bail rather than silently mis-render.
    if (!spec || typeof spec !== 'object' || typeof spec.kind !== 'string') {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] requestSliceRowRender: `
        + 'expected a RenderProjectionSpec object (with a string .kind) as the '
        + '1st arg; got:', spec);
      return null;
    }
    const groupId = spec.group_id || null;
    const rootUuid = spec.root_uuid || null;
    const lightning = (spec.lightning && typeof spec.lightning === 'object' && spec.lightning.mode)
      ? spec.lightning : null;
    const matchScope = (String(spec.match_scope || '').trim().toLowerCase() === 'name')
      ? 'name' : 'name_and_note';
    const _specDescendPolicy = (String(spec.descend_policy || '').trim().toLowerCase() === 'stop_at_child_anchors')
      ? 'stop_at_child_anchors' : 'all';
    // SERVER-SIDE SCOPE: rootUuid (optional) re-projects the SAME scope this
    // dock was rendered from -- a bare RAW-DUMP root (groupId null), or a
    // slice override root (groupId present). MUST match what the full-document
    // render used, or the row's (uuid, ancestor_path, occurrence) triple would
    // resolve against a different tree (exact-or-stale would then fire). Absent
    // => the group's default root (plain slice).
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;
    }
    const _knownRowCount = (opts && Number.isFinite(opts.rowCount))
      ? opts.rowCount
      : (Array.isArray(dockedSliceRows) ? dockedSliceRows.length : 0);
    const _rowRenderTimeoutMs = (opts && Number.isFinite(opts.renderTimeoutMs) && opts.renderTimeoutMs > 0)
      ? Math.min(CACHE_RENDER_LONG_TIMEOUT_MS, Math.max(INTERACTIVE_WS_REPLY_TIMEOUT_MS, opts.renderTimeoutMs))
      : computeCacheRenderTimeoutMs(_knownRowCount);
    return new Promise((resolve) => {
      const rid = `slicerow-${Date.now()}-${++sliceModalReqCounter}`;
      const timer = setTimeout(() => {
        pendingSliceModalRenders.delete(rid);
        resolve(null);
      }, _rowRenderTimeoutMs);
      pendingSliceModalRenders.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      // VIEW KNOBS on the row path come from the CURRENT dock state (a row
      // click reflects the dock's current sort/since/headings as ONE coherent
      // set), NOT from the spec. The SCOPE identity (kind/group/root/lightning/
      // match_scope/descend_policy) comes from the spec and MUST match the
      // full-document render so the clicked row's (uuid, ancestor_path,
      // occurrence) triple resolves against the identical tree.
      const _rowSortBy = (typeof getMdPreviewSortBy === 'function') ? getMdPreviewSortBy() : null;
      const _rowSortDir = (typeof getMdPreviewSortDir === 'function') ? getMdPreviewSortDir() : 'asc';
      const _rowHeadingsOnly = (typeof getMdPreviewHeadingsOnly === 'function') && getMdPreviewHeadingsOnly();
      const _rowSince = (typeof getMdPreviewSince === 'function') ? getMdPreviewSince() : null;
      const _frameLightning = (lightning && typeof lightning === 'object' && lightning.mode)
        ? buildLightningFrame(lightning) : null;
      // ROW FOCUS as a RENDER PRIMITIVE. The clicked row's occurrence-exact
      // identity triple is the render primitive render_spec.focus (a
      // {mode:'row', uuid, ancestor_path, occurrence} dict INSIDE the ONE
      // opaque render_spec blob), NOT a flat frame field -- so focus
      // round-trips and is reusable like every other scope/view knob, which is
      // what lets an agent GLIMPSE 'what the modal is showing right now'
      // faithfully.
      const _focus = row ? {
        mode: 'row',
        uuid: String(row.uuid || ''),
        ancestor_path: Array.isArray(row.ancestor_path) ? row.ancestor_path.map((p) => String(p)) : [],
        occurrence: (function () { try { return parseInt(row.occurrence, 10) || 0; } catch (e) { return 0; } })(),
      } : null;
      // THE FRAME. Only the transport ENVELOPE (action / request_id /
      // endpoint_id) is flat; the WHOLE request -- INCLUDING the row focus --
      // rides in ONE nested render_spec blob, the SOLE scope/view contract on
      // the wire. (The action name still selects the per-row REPLY; the server
      // derives row-mode from render_spec.focus.)
      const frame = {
        action: 'render_slice_row',
        request_id: rid,
        endpoint_id: endpointId,
      };
      frame.render_spec = {
        kind: (typeof spec.kind === 'string' && spec.kind) ? spec.kind : 'raw_root',
        group_id: groupId || null,
        group_name: (typeof spec.group_name === 'string' ? spec.group_name : null),
        root_uuid: (typeof rootUuid === 'string' && rootUuid.trim()) ? rootUuid.trim() : null,
        lightning: _frameLightning,
        // Row focus -- the render primitive that makes this a per-row render.
        focus: _focus,
        match_scope: matchScope,
        descend_policy: _specDescendPolicy,
        sort_by: (typeof _rowSortBy === 'string' && _rowSortBy) ? _rowSortBy : 'none',
        sort_direction: (typeof _rowSortDir === 'string' && _rowSortDir) ? _rowSortDir : 'asc',
        since: _rowSince,
        headings_only: !!_rowHeadingsOnly,
        as_markdown: (typeof spec.as_markdown === 'boolean') ? spec.as_markdown : true,
        content_format: (typeof spec.content_format === 'string' && spec.content_format) ? spec.content_format : 'markdown',
        tree_mode: (typeof spec.tree_mode === 'string' && spec.tree_mode) ? spec.tree_mode : 'render_tree',
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingSliceModalRenders.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // Build the canonical OPAQUE lightning selection block for a slice/row/push
  // frame. Copies ONLY the per-mode fields that are present, plus match_scope,
  // so ALL FOUR lightning modes (gather / render_tags / render_search /
  // render_symbols) round-trip verbatim -- no mode is special-cased, and
  // render_symbols' symbols/root_uuids/favor are no longer dropped by a
  // hand-enumerated {mode,tags,query,query_mode} packing (the seam the (B)
  // refactor closed). Fields absent on the source object are simply omitted.
  // @beacon[
  //   id=slice-groups@build-lightning-frame,
  //   role=function buildLightningFrame(lightning),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=SINGLE SOURCE OF TRUTH for the on-the-wire lightning selection block carried on render_slice_modal / render_slice_row / apply_slice_in_dock frames. Emits the opaque per-mode selection, including render_lens{lens,query,query_mode,match_scope}; LensSpec is copied verbatim and never interpreted client-side. Used by requestSliceModalRender + requestSliceRowRender so Refresh, row focus, readback, and push cannot drop mode-specific fields.,
  // ]
  function buildLightningFrame(lightning) {
    const src = (lightning && typeof lightning === 'object') ? lightning : {};
    const out = { mode: String(src.mode || '') };
    // render_tags: prefix-family tag stems.
    if (Array.isArray(src.tags)) out.tags = src.tags;
    // render_tags postfix policy (ap:IMPPTX): 'none' (default) or 'slice'
    // (the full Stage-1 funnel). Copied verbatim when present; absent ==
    // 'none'. Round-tripped on Refresh / per-row frames exactly like tags.
    if (typeof src.postfix_policy === 'string' && src.postfix_policy) out.postfix_policy = src.postfix_policy;
    // render_lens: recursive LensSpec is deliberately opaque client-side.
    // Preserve the server-adopted canonical recipe by object identity/shape;
    // never enumerate, normalize, or re-key its nested fields in JavaScript.
    if (String(src.mode || '') === 'render_lens' && Object.prototype.hasOwnProperty.call(src, 'lens')) {
      out.lens = src.lens;
      if (Object.prototype.hasOwnProperty.call(src, 'query')) out.query = src.query;
    }
    // render_search/render_lens: query + mode.
    if (typeof src.query === 'string') out.query = src.query;
    if (typeof src.query_mode === 'string' && src.query_mode) out.query_mode = src.query_mode;
    // render_symbols (DYNAMIC TAG-FREE BEACON SLICE): the symbol list, the
    // scoping roots (its own rooting -- projection root = their LCA; NOT a
    // top-level frame root_uuid), and the UUID-vs-symbol resolver preference.
    if (Array.isArray(src.symbols)) out.symbols = src.symbols;
    if (Array.isArray(src.root_uuids)) out.root_uuids = src.root_uuids;
    if (typeof src.favor === 'string' && src.favor) out.favor = src.favor;
    // SELECTION scope: title-only vs title+body. MUST match the full-document
    // render so a per-row re-projection filters the identical predicate-tree
    // (else the row identity triple resolves against a different tree ->
    // exact-or-stale). Default 'name_and_note'.
    out.match_scope = (String(src.match_scope || '').trim().toLowerCase() === 'name')
      ? 'name' : 'name_and_note';
    return out;
  }

  // ==========================================================================
  // RenderProjectionSpec builders. These construct the ONE normalized
  // client-side spec object that every cache-projected dock render flows
  // through (Apply button, server push, Lightning Rod, Refresh, per-row). Field
  // names are the SAME snake_case spelling used on the wire and in the server's
  // render_scope echo, so a spec round-trips with no translation churn (one
  // spelling across the wire and render_scope). The callers
  // (requestSliceModalRender / requestSliceRowRender / applySliceGroupIntoDock
  // / adoptRenderScope / refreshDockedMarkdownPanel / triggerLightningRod) all
  // build and consume these.
  //
  // Two orthogonal axes kept strictly separate (never conflate):
  //   * match_scope   -- SELECTION predicate (WHERE to look for a tag/text hit)
  //   * descend_policy -- TRAVERSAL boundary (HOW FAR to walk; Phase-1)
  // descend_policy lives at the TOP LEVEL of the spec, NEVER inside a Lightning
  // Rod `selection` (which is about WHAT matches).

  // The canonical default view/knob set for a fresh spec. Callers spread this
  // and override only what differs, so no call site guesses a default.
  const RENDER_SPEC_DEFAULTS = Object.freeze({
    kind: 'raw_root',
    root_uuid: null,
    group_id: null,
    group_name: null,
    lightning: null,
    match_scope: 'name',
    descend_policy: 'all',
    // [ap:EPR86W] part a: the depth leg of the traversal pair (the JS twin of
    // the Python RenderProjectionSpec.recursive). True (default) = the
    // ordinary unbounded walk; false = a RAW-ROOT render of the scope root +
    // its DIRECT children only (descend_policy moot, exactly as on peek).
    // Carried through normalizeRenderScopeToSpec so a Refresh / per-row
    // re-projection reuses the SAME traversal; a raw-root-only knob today.
    recursive: true,
    sort_by: 'none',        // wire spelling ('none' | 'created' | 'modified')
    sort_direction: 'asc',
    since: null,
    // [ap:TVIIBN] 4d(a): the recency basis of a 'newest' item_count selection
    // ('created'|'modified'|null; null = the server resolves: sort axis when
    // a timestamp, else modified). Carried through normalizeRenderScopeToSpec
    // so a Refresh / per-row re-projection reuses the SAME basis.
    recent_by: null,
    headings_only: false,
    as_markdown: true,
    content_format: 'markdown',
    tree_mode: 'render_tree',
  });

  // Sort is kind-aware. JavaScript null / omitted is meaningful only for
  // slice-associated REQUEST specs, where it means "inherit the group's saved
  // default sort" at the server resolve-point. The string 'none' is explicit
  // document order and must never be confused with null.
  // @beacon[
  //   id=cache-render-spec@normalize-spec-sort-by,
  //   role=function normalizeSpecSortBy(rawSortBy, kind),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Client-side SGSORT sort normalizer, the JS twin of the Python RenderProjectionSpec kind-aware sort rule. Requires kind to be known before sort coercion: null/omitted survives only for slice/slice_override request specs (inherit the group's saved default at the server resolve-point), raw_root/lightning collapse null to the explicit 'none' document-order sentinel, and the string 'none' remains distinct from null. Used by the spec builders and normalizeRenderScopeToSpec so Apply/push/request frames preserve the no-cracks null-vs-'none' boundary across the client wire.,
  // ]
  function normalizeSpecSortBy(rawSortBy, kind) {
    const k = String(kind || '').trim().toLowerCase();
    if (rawSortBy == null) {
      return (k === 'slice' || k === 'slice_override') ? null : 'none';
    }
    const sb = String(rawSortBy).trim().toLowerCase();
    return (sb === 'none' || sb === 'created' || sb === 'modified') ? sb : 'none';
  }

  // Coerce loose view fields onto the canonical vocabulary (lenient, safe
  // fallback -- an unknown value degrades to its default, mirroring the
  // server-side normalizer). `kind` MUST be decided before this runs so sort_by
  // can preserve null only for slice/slice_override request specs.
  // `defaultMatchScope` is the fallback when match_scope is absent/unrecognized:
  // 'name' (the default) for the tag-search surfaces (slice/group renders,
  // render_tags/gather), 'name_and_note' for free-text search (render_search).
  function _normSpecViewFields(opts, kind, defaultMatchScope) {
    const o = (opts && typeof opts === 'object') ? opts : {};
    const ms = String(o.match_scope || '').trim().toLowerCase();
    const dp = String(o.descend_policy || '').trim().toLowerCase();
    const sd = String(o.sort_direction || '').trim().toLowerCase();
    const fallbackMs = (String(defaultMatchScope || '').trim().toLowerCase() === 'name_and_note')
      ? 'name_and_note' : 'name';
    // [ap:TVIIBN] 4d(a): the recency basis -- lenient like the other knobs
    // (anything but the two axes degrades to null = the resolve-at-apply rule).
    const rb = String(o.recent_by == null ? '' : o.recent_by).trim().toLowerCase();
    return {
      match_scope: (ms === 'name' || ms === 'name_and_note') ? ms : fallbackMs,
      descend_policy: (dp === 'stop_at_child_anchors') ? 'stop_at_child_anchors' : 'all',
      // [ap:EPR86W] part a: the depth leg (JS twin of the Python normalizer's
      // lenient reading -- anything but an explicit false is the unbounded
      // default, so an older echo/blob without the key round-trips as true).
      recursive: (o.recursive === false) ? false : true,
      sort_by: normalizeSpecSortBy(o.sort_by, kind),
      sort_direction: (sd === 'desc') ? 'desc' : 'asc',
      since: sinceFromWire(o.since),
      recent_by: (rb === 'created' || rb === 'modified') ? rb : null,
      headings_only: !!o.headings_only,
    };
  }

  // A plain SLICE (group at its own stored root) or a SLICE_OVERRIDE (group
  // tags/policy scoped to an override root, when rootUuid is supplied).
  function makeSliceRenderSpec(groupId, opts) {
    const rootUuid = (opts && opts.root_uuid) ? String(opts.root_uuid) : null;
    const kind = rootUuid ? 'slice_override' : 'slice';
    const v = _normSpecViewFields(opts, kind, 'name');
    return Object.assign({}, RENDER_SPEC_DEFAULTS, v, {
      kind: kind,
      group_id: groupId != null ? String(groupId) : null,
      group_name: (opts && opts.group_name) ? String(opts.group_name) : null,
      root_uuid: rootUuid,
      lightning: null,
    });
  }

  // A bare RAW-DUMP root (no group, no membership; every descendant admitted).
  // descend_policy may be 'stop_at_child_anchors' here (the one place it is a
  // first-class projection knob today).
  function makeRawRootRenderSpec(rootUuid, opts) {
    const kind = 'raw_root';
    const v = _normSpecViewFields(opts, kind, 'name');
    return Object.assign({}, RENDER_SPEC_DEFAULTS, v, {
      kind: kind,
      group_id: null,
      group_name: null,
      root_uuid: rootUuid != null ? String(rootUuid) : null,
      lightning: null,
    });
  }

  // A LIGHTNING ROD selection. `lightning` is the opaque, mode-shaped selection
  // (built via buildLightningFrame at frame time); it is stored on the spec but
  // NEVER carries traversal flags. root_uuid scopes gather/render_tags/
  // render_search; render_symbols roots via its own selection.root_uuids.
  function makeLightningRenderSpec(rootUuid, lightning, opts) {
    const kind = 'lightning_rod';
    // Tag-search modes (gather / render_tags) default to name-only (trailing
    // tag region); the free-text mode (render_search) keeps name_and_note --
    // its match_scope selects a FIELD, not tag semantics.
    const _lmode = (lightning && typeof lightning === 'object')
      ? String(lightning.mode || '').trim().toLowerCase() : '';
    const v = _normSpecViewFields(
      opts, kind, (_lmode === 'render_search') ? 'name_and_note' : 'name'
    );
    return Object.assign({}, RENDER_SPEC_DEFAULTS, v, {
      kind: kind,
      group_id: null,
      group_name: null,
      root_uuid: rootUuid != null ? String(rootUuid) : null,
      lightning: (lightning && typeof lightning === 'object') ? lightning : null,
    });
  }

  // @beacon[
  //   id=cache-render-spec@normalize-render-scope-to-spec,
  //   role=function normalizeRenderScopeToSpec(scope),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=CLIENT-side reconstruction of a RenderProjectionSpec from the SERVER's authoritative render_scope echo -- the single fan-in that makes the client half of the shared-object architecture work. adoptRenderScope calls this and stores the result as the SOLE field of dockedSliceContext (dockedSliceContext.render_spec), so the client Refresh (refreshDockedMarkdownPanel) and per-row re-render (requestSliceRowRender) reuse the EXACT scope the server just rendered -- kind / group_id / group_name / root_uuid / opaque lightning selection / match_scope / descend_policy / recursive ([ap:EPR86W] part a: the depth leg of the traversal pair; false = the scope root + its DIRECT children only, raw-root-only today) / sort / since / recent_by ([ap:TVIIBN] 4d(a): the recency basis of a 'newest' item_count selection; null = the server resolves it) / headings_only / content_format / tree_mode. This IS the client's scope handle: there are no separate scalar mirrors beside it. Derives kind from scope.kind, falling back to the (lightning|group_id+root_uuid|group_id|else) presence truth table for a partial/older scope; preserves the opaque lightning selection verbatim (never interprets it -- the server routes by selection.mode). Tolerant of missing fields (each falls back to RENDER_SPEC_DEFAULTS). This is the JS twin of the Python RenderProjectionSpec normalizers; the small make{Slice,RawRoot,Lightning}RenderSpec factories (used by the human Apply / Lightning ribbon spec-build sites) sit just above and ride under this block. descend_policy and recursive round-trip through here, so Refresh/per-row preserve them for free.,
  // ]
  function normalizeRenderScopeToSpec(scope) {
    const s = (scope && typeof scope === 'object') ? scope : {};
    let kind = String(s.kind || '').trim().toLowerCase();
    if (['raw_root', 'slice', 'slice_override', 'lightning_rod'].indexOf(kind) === -1) {
      // Derive from presence, mirroring the server truth table.
      if (s.lightning || s.selection) kind = 'lightning_rod';
      else if (s.group_id && s.root_uuid) kind = 'slice_override';
      else if (s.group_id) kind = 'slice';
      else kind = 'raw_root';
    }
    // A lightning render_scope carries the opaque selection under `selection`
    // (behavioral) -- preserve it verbatim onto spec.lightning.
    const lightning = (kind === 'lightning_rod')
      ? ((s.selection && typeof s.selection === 'object') ? s.selection
         : ((s.lightning && typeof s.lightning === 'object') ? s.lightning : null))
      : null;
    // Fallback only when the echo omits match_scope: name-only for the
    // tag-search surfaces, name_and_note for free-text search (render_search).
    const _selMode = (lightning && typeof lightning === 'object')
      ? String(lightning.mode || '').trim().toLowerCase() : '';
    const v = _normSpecViewFields(
      s, kind, (kind === 'lightning_rod' && _selMode === 'render_search') ? 'name_and_note' : 'name'
    );
    return Object.assign({}, RENDER_SPEC_DEFAULTS, v, {
      kind: kind,
      group_id: (s.group_id != null) ? String(s.group_id) : null,
      group_name: (s.group_name != null) ? String(s.group_name) : null,
      root_uuid: (s.root_uuid != null) ? String(s.root_uuid) : null,
      lightning: lightning,
      as_markdown: (s.as_markdown === undefined) ? true : !!s.as_markdown,
      content_format: (String(s.content_format || '').trim().toLowerCase() === 'raw_text') ? 'raw_text' : 'markdown',
      tree_mode: (String(s.tree_mode || '').trim().toLowerCase() === 'root_only') ? 'root_only' : 'render_tree',
    });
  }

  // Resolve the pending render_slice_modal promise keyed on request_id.
  function handleRenderSliceModalResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingSliceModalRenders.get(rid);
    if (!pending) return;
    pendingSliceModalRenders.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=slice-groups@fail-pending-slice-renders,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=G3 liveness cleanup: settle EVERY in-flight render_slice_modal / render_slice_row promise on transport death (page-world BridgeSocket ws.onclose). Resolves each pending waiter with null -- the SAME 'render failed' signal the 180s leak-cap timeout and a cold-socket send use -- so the failure flows through the ONE existing G2 sink (the caller's `!res` branch: the push receiver's dock toast, the APPLY button's flash('ERR')) instead of hanging until a wall-clock timeout. GENERATION-AGNOSTIC by design: the transport is gone, so ALL pending renders are moot regardless of dockedRenderGeneration -- settle them all to avoid a promise/timer leak. NEVER-REJECT: resolve(null) (not reject) keeps the contract every caller already handles (a rejection would need new try/catch at each await site); the timers are cleared here so no stale resolve(null) fires later.,
  // ]
  function failAllPendingSliceRenders(reason) {
    let n = 0;
    try {
      pendingSliceModalRenders.forEach((pending) => {
        n += 1;
        try { if (pending && pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
        // resolve(null) == the canonical 'render did not complete' signal the
        // whole slice path already understands (cold-socket send, 180s leak-cap
        // timeout). Transport-gone is just another way to reach it -- routed
        // through the same G2 caller-side failure branch. NOT reject(): every
        // await site handles a null resolve, none expects a throw.
        try { if (pending && typeof pending.resolve === 'function') pending.resolve(null); } catch (e) { /* ignore */ }
      });
    } catch (e) { /* ignore */ }
    pendingSliceModalRenders.clear();
    // SCOPED LIGHTNING ROD liveness (ap:LRHAND3 REMAINS 3): the Scoped
    // render_lightning_dom_capture round-trip has its OWN small pending map
    // (pendingScopedLightning), so a socket drop mid-scoped-render must settle
    // it here too -- otherwise it hangs the full 12s timeout. resolve(null) is
    // the SAME 'render did not complete' signal its caller (triggerLightningRod's
    // Scoped fork) already handles via the `!sres || sres.success !== true`
    // branch -> a dock toast. (pendingScopedLightning is a module-level map in
    // this same IIFE closure; it is defined later in source but exists by the
    // time any socket close fires.)
    try {
      if (typeof pendingScopedLightning !== 'undefined' && pendingScopedLightning) {
        pendingScopedLightning.forEach((pending) => {
          n += 1;
          try { if (pending && pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
          try { if (pending && typeof pending.resolve === 'function') pending.resolve(null); } catch (e) { /* ignore */ }
        });
        pendingScopedLightning.clear();
      }
    } catch (e) { /* ignore */ }
    // Q4 mutate_node_tags liveness: the batch tag-mutation round-trip has its
    // OWN small pending map (pendingMutateNodeTags), so a socket drop mid-batch
    // must settle it here too -- otherwise it hangs the full 180s cap.
    // resolve(null) is the SAME 'request did not complete' signal its caller
    // already handles. (pendingMutateNodeTags is a module-level map in this
    // same IIFE closure; it is defined later in source but exists by the time
    // any socket close fires.)
    try {
      if (typeof pendingMutateNodeTags !== 'undefined' && pendingMutateNodeTags) {
        pendingMutateNodeTags.forEach((pending) => {
          n += 1;
          try { if (pending && pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
          try { if (pending && typeof pending.resolve === 'function') pending.resolve(null); } catch (e) { /* ignore */ }
        });
        pendingMutateNodeTags.clear();
      }
    } catch (e) { /* ignore */ }
    // MergeSliceGroups liveness: the merge round-trip has its OWN small pending
    // map (pendingMergeSliceGroups), so a socket drop mid-merge must settle it
    // here too -- otherwise it hangs until its (long) timeout. resolve(null) is
    // the SAME 'request did not complete' signal. (Defined later in this same
    // IIFE closure; the typeof guard handles that.)
    try {
      if (typeof pendingMergeSliceGroups !== 'undefined' && pendingMergeSliceGroups) {
        pendingMergeSliceGroups.forEach((pending) => {
          n += 1;
          try { if (pending && pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
          try { if (pending && typeof pending.resolve === 'function') pending.resolve(null); } catch (e) { /* ignore */ }
        });
        pendingMergeSliceGroups.clear();
      }
    } catch (e) { /* ignore */ }
    // AnchorDockUpdate liveness: the star-toggle round-trip has its OWN small
    // pending map (pendingAnchorDockUpdate), so a socket drop mid-toggle must
    // settle it here too -- otherwise it hangs until its 30s timeout.
    // resolve(null) is the SAME 'request did not complete' signal its caller
    // (the Anchors drawer's star toggle) already handles. (Defined later in this same
    // IIFE closure; the typeof guard handles that.)
    try {
      if (typeof pendingAnchorDockUpdate !== 'undefined' && pendingAnchorDockUpdate) {
        pendingAnchorDockUpdate.forEach((pending) => {
          n += 1;
          try { if (pending && pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
          try { if (pending && typeof pending.resolve === 'function') pending.resolve(null); } catch (e) { /* ignore */ }
        });
        pendingAnchorDockUpdate.clear();
      }
    } catch (e) { /* ignore */ }
    if (n) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] failAllPendingSliceRenders: settled ${n} pending render(s) as failed`
        + (reason ? ` (${reason})` : ''));
    }
  }

  // @beacon[
  //   id=slice-groups@request-slice-modal-render,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire a render_slice_modal WS request (the Apply-slice FULL-DOCUMENT render). SPEC-ONLY signature: the SOLE arg is a RenderProjectionSpec (+ an optional { renderTimeoutMs } opts bag); a non-spec 1st arg is a loud fail-fast (no positional fallback). The spec is unpacked at the top into the SAME locals the body uses -- group_id + this tab's endpoint_id are sent on the frame, and the spec's view fields drive the sort. SORT PRECEDENCE (now entirely spec-expressed): the spec's sort_by/sort_direction map onto the internal explicit-sortOverride branch, which ALWAYS wins over the internal forceDefaultSort (fixed false for a spec) and never reads/mutates the global md_preview_sort_* store -- so the agent/server push honors the GLIMPSE call's sort, and the human APPLY button expresses its 'default view' intent by BUILDING a spec with sort_by:'none'. The spec's `since` is forwarded verbatim ('' => no since on this render); the global dock since is never inherited here. The server RE-PROJECTS the slice from cache (build_stage1_base_tree) and returns the composed Markdown + tree-view rows + Tier-2 live-GUI-sync fields; resolves with the reply dict or null on cold-socket/timeout. Rides the generic request_id rail (handleRenderSliceModalResult resolves render_slice_modal_result AND render_slice_row_result).,
  // ]
  async function requestSliceModalRender(spec, opts) {
    // SPEC-ONLY signature (Phase D). The SOLE calling convention is a single
    // RenderProjectionSpec object as the 1st arg + an optional { renderTimeoutMs }
    // opts bag as the 2nd. We UNCONDITIONALLY unpack the spec into the SAME
    // local variable names the untouched body below uses -- groupId / rootUuid /
    // lightning / matchScope / _specHeadingsOnly / _specDescendPolicy plus the
    // derived sortOverride + forceDefaultSort=false -- so the entire
    // battle-tested render/sort/since machinery runs verbatim. The spec's own
    // sort_by/sort_direction/since express an EXPLICIT render intent, so they
    // map onto the `sortOverride` slot (the 'explicit, do-NOT-inherit-the-
    // global-dock-sort' precedence branch -- the push semantics), and
    // forceDefaultSort is FIXED false (a spec never wants the Apply-button
    // default-sort behavior; it says precisely what to render -- the Apply
    // button expresses its 'default sort' intent by BUILDING a spec with
    // sort_by:'none'). HEADINGS-ONLY likewise comes from the spec; the dock
    // toggle is read only at the caller's spec-BUILD time, never here. LOUD
    // FAIL-FAST: a non-spec 1st arg is a programming error (there is no
    // positional fallback anymore) -- we log and bail rather than silently
    // mis-render.
    if (!spec || typeof spec !== 'object' || typeof spec.kind !== 'string') {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] requestSliceModalRender: `
        + 'expected a RenderProjectionSpec object (with a string .kind) as the '
        + '1st arg; got:', spec);
      return null;
    }
    const renderTimeoutMs = (opts && Number.isFinite(opts.renderTimeoutMs))
      ? opts.renderTimeoutMs : undefined;
    // A lightning / raw-root spec has no group_id; a slice/override does.
    const groupId = spec.group_id || null;
    const rootUuid = spec.root_uuid || null;
    const lightning = (spec.lightning && typeof spec.lightning === 'object' && spec.lightning.mode)
      ? spec.lightning : null;
    const matchScope = (String(spec.match_scope || '').trim().toLowerCase() === 'name')
      ? 'name' : 'name_and_note';
    const _specDescendPolicy = (String(spec.descend_policy || '').trim().toLowerCase() === 'stop_at_child_anchors')
      ? 'stop_at_child_anchors' : 'all';
    // HEADINGS-ONLY comes from the SPEC. Coerce to a concrete boolean so the
    // frame builder below sends it verbatim (the spec always carries
    // headings_only; RENDER_SPEC_DEFAULTS defaults false).
    const _specHeadingsOnly = !!spec.headings_only;
    // Spec view fields -> the explicit sortOverride branch (never inherits the
    // global dock sort). sort_by uses the wire spelling ('none' means natural
    // order); we pass it through so the server renders exactly what the spec
    // says. since '' => no since on this render. forceDefaultSort is FIXED
    // false: a spec is always an explicit render intent.
    const forceDefaultSort = false;
    const sortOverride = {
      sortBy: (spec.sort_by === null || spec.sort_by === undefined)
        ? null
        : ((typeof spec.sort_by === 'string' && spec.sort_by) ? spec.sort_by : 'none'),
      sortDir: (typeof spec.sort_direction === 'string' && spec.sort_direction) ? spec.sort_direction : 'asc',
      since: sinceFromWire(spec.since),
    };
    // SERVER-SIDE SCOPE (the (group_id, root_uuid) truth table -- SAME as the
    // GLIMPSE tool). groupId is the slice lens; rootUuid (optional 4th arg) is
    // EITHER a bare RAW-DUMP root (groupId null -> the zero-token 'show me this
    // anchor' push) OR an OVERRIDE root for a slice (groupId + rootUuid -> the
    // group's tags/policy scoped to rootUuid instead of its default root). The
    // server resolves the same truth table; here we just forward whichever
    // scope arg(s) are present. rootUuid absent => byte-for-byte prior
    // behavior (slice at the group's default root).
    // Same hardened cold-SW readiness model as the modal render / copy button:
    // wake the SW and await a live socket before deciding transport is down.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    // ⭐ RENDER-ROUND-TRIP TIMEOUT (Dan, Aug 2026 -- the render_symbols push
    // 'silent empty dock' fix, [ap:TMO20S-B]). The interactive default is the
    // shared INTERACTIVE_WS_REPLY_TIMEOUT_MS (30s, raised from 12s -- see the
    // constant's beacon at the top of the file; a genuinely dead socket still
    // fails reasonably fast via failAllPendingSliceRenders on ws.onclose).
    // BUT a large render_symbols push resolves ~50 symbols + prerenders every
    // row's option-Y view server-side, which takes ~a MINUTE -- far past 12s.
    // Before this param, that inner round-trip hit the 12s setTimeout ->
    // resolve(null) -> applySliceGroupIntoDock saw null -> flash('ERR') (no
    // button, so INVISIBLE) -> displaySliceInDock never ran -> the dock stayed
    // SILENTLY EMPTY. This was the second, distinct bug after the outer
    // ack-on-receipt (20s) timeout was fixed: the SAME ~minute of work simply
    // blew a SMALLER, always-present ceiling. The push path now passes a
    // generous timeout (it is already decoupled from the MCP ack, and the human
    // just watches the dock fill). Absent/invalid => the shared
    // INTERACTIVE_WS_REPLY_TIMEOUT_MS interactive default, so no existing
    // caller changes.
    const _renderTimeoutMs = (Number.isFinite(renderTimeoutMs) && renderTimeoutMs > 0)
      ? renderTimeoutMs : INTERACTIVE_WS_REPLY_TIMEOUT_MS;
    return new Promise((resolve) => {
      const rid = `slicemodal-${Date.now()}-${++sliceModalReqCounter}`;
      // G3 TIMEOUT ROLE (reframed): this setTimeout is NO LONGER the primary
      // failure detector -- it is a GENEROUS ABSOLUTE LEAK-CAP. Real transport
      // death (socket close) is now caught PROMPTLY and deterministically by
      // failAllPendingSliceRenders on ws.onclose, which settles this exact
      // promise the instant the BridgeSocket dies. So a live-but-slow render
      // is bounded by the interactive 12s default (or the push's generous
      // 180s), while a dead socket no longer WAITS for this timer at all. If
      // this timer ever does fire, it means the socket stayed OPEN yet the
      // server never replied within the cap (INTERACTIVE_WS_REPLY_TIMEOUT_MS)
      // -- a genuine leak backstop, not a
      // 'the transport is down' verdict. It resolves(null) -- the ONE unified
      // 'render did not complete' signal every caller's G2 failure branch
      // already handles (identical to the onclose cleanup + a cold-socket
      // send), so all four failure modes converge on the same sink.
      const timer = setTimeout(() => {
        pendingSliceModalRenders.delete(rid);
        resolve(null);
      }, _renderTimeoutMs);
      pendingSliceModalRenders.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      // SORT ON APPLY (Dan, July 2026 — symptom #6b fix). The APPLY button
      // builds a spec with sort_by='none' so the FIRST render of a freshly-
      // applied slice ALWAYS uses the DEFAULT (natural / 'none') order (that
      // spec value lands in sortOverride, taking the hasOverride branch below).
      // Rationale: the persisted dock sort is a leftover global that could
      // linger as e.g. 'created' and produced the stale/inverted first render
      // Dan saw (you then had to click the sort button to force the correct
      // re-projection). We are moving toward per-slice-group sort; until that
      // exists, Apply just uses the default. Manual Refresh + the sort widget
      // build a spec whose sort_by is the persisted dock sort instead.
      // (forceDefaultSort is now a fixed-false internal local -- a spec is
      // always an explicit render intent -- so its 'none' branch below is a
      // preserved-but-inert legacy fallback, kept byte-for-byte.)
      // SORT RESOLUTION (precedence): an EXPLICIT sortOverride wins over both
      // forceDefaultSort and the global dock sort. This is the top of the
      // eventual explicit-override > slice-group-default > global-fallback
      // chain: the agent/server push (via applySliceGroupIntoDock) passes an
      // explicit {sortBy,sortDir} so the GLIMPSE call's sort is honored WITHOUT
      // reading or mutating the global md_preview_sort_* store. Since every
      // caller now supplies a spec, hasOverride is effectively always true and
      // sortOverride drives the sort; the forceDefaultSort branch below is a
      // preserved-but-inert legacy fallback (forceDefaultSort is fixed false).
      const hasOverride = sortOverride && typeof sortOverride === 'object'
        && Object.prototype.hasOwnProperty.call(sortOverride, 'sortBy');
      const sortBy = hasOverride
        ? sortOverride.sortBy
        : (forceDefaultSort
          ? 'none'
          : ((typeof getMdPreviewSortBy === 'function') ? getMdPreviewSortBy() : null));
      const sortDir = hasOverride
        ? ((typeof sortOverride.sortDir === 'string' && sortOverride.sortDir) ? sortOverride.sortDir : 'asc')
        : (forceDefaultSort
          ? 'asc'
          : ((typeof getMdPreviewSortDir === 'function') ? getMdPreviewSortDir() : 'asc'));
      // SERVER-SIDE SCOPE root: the optional root_uuid (raw-dump root when
      // group_id is null; override root when a group is also present). Empty
      // string when absent (a plain slice at the group's default root).
      const _frameRoot = (typeof rootUuid === 'string' && rootUuid.trim()) ? rootUuid.trim() : '';
      // LIGHTNING ROD (the 4th scope cell): the opaque selection block, built
      // by the SINGLE buildLightningFrame source of truth so render_symbols'
      // symbols/root_uuids/favor round-trip identically to render_tags/
      // render_search' tags/query. null for a slice / raw-dump render.
      const _frameLightning = (lightning && typeof lightning === 'object' && lightning.mode)
        ? buildLightningFrame(lightning) : null;
      // `since` (Dan, 2026): forward the dock `since` token EXCEPT on APPLY,
      // OR — when an explicit sortOverride is supplied — forward the OVERRIDE's
      // explicit `since` (the agent/server push path). The push carries its own
      // sort AND since explicitly and NEVER inherits the dock global for
      // either. When the override omits `since` (or passes ''), no since is
      // sent (a clean whole-slice render). This is the wiring that lets
      // glimpse(push_to_modal=True, since='1w', sort_by='created') actually
      // apply the recent-tail filter to the pushed slice.
      let _frameSince = null;
      if (hasOverride) {
        _frameSince = sinceFromWire(sortOverride.since);
      }
      // Apply forces the DEFAULT (natural, sort='none') first render. Post-
      // DECOUPLE a `since` no longer REQUIRES a presentation sort (the SINCE
      // object carries its own axis), so sending it on Apply would no longer
      // trip a server error -- but we still keep Apply as the clean WHOLE-slice
      // 'default view' (the user then refines with the ribbon), matching the
      // established 'Apply == default view' semantics applied to sort above.
      // When an EXPLICIT sortOverride is supplied (the agent/server push via
      // applySliceGroupIntoDock), the caller is NOT the dock UI, so we must NOT
      // inherit the dock's global `since` token either -- same de-globalization
      // principle applied to sort above. The push renders exactly the requested
      // slice at the requested sort; a future explicit push `since` would be
      // passed the same way (via the override), not read from the global store.
      if (!forceDefaultSort && !hasOverride) {
        const _sliceSince = (typeof getMdPreviewSince === 'function') ? getMdPreviewSince() : null;
        if (_sliceSince) _frameSince = _sliceSince;
      }
      // THE FRAME. Only the transport ENVELOPE is flat (action / request_id /
      // endpoint_id); the WHOLE request rides in ONE nested render_spec blob --
      // the SOLE scope/view contract on the wire. The server
      // (normalize_from_modal_frame) reads ONLY this blob.
      const frame = {
        action: 'render_slice_modal',
        request_id: rid,
        endpoint_id: endpointId,
      };
      // OPAQUE WIRE: the WHOLE request as ONE nested render_spec object -- the
      // SOLE scope/view contract on the wire. Built from the RESOLVED values
      // just computed (sortBy/sortDir/_frameSince reflect the override/dock
      // precedence; _frameRoot/_frameLightning the resolved scope;
      // match_scope/descend_policy/headings_only from the spec), so it is the
      // single authoritative description of the render. lightning is the SAME
      // opaque selection object built by buildLightningFrame.
      // PHASE 1 MULTI-SELECT (ap:MULTISEL): forward the spec's FOCUS verbatim.
      // For an ordinary APPLY / Refresh the spec carries no focus (undefined)
      // -> null -> whole document (byte-for-byte prior behavior). For a
      // multi-select covering render the spec carries focus={mode:'rows',
      // rows:[...]}, and the server's full-document branch materializes the
      // minimal covering subtree from it. (A single-row {mode:'row'} focus is
      // also honored -- it drives the per-row option-Y render on this action.)
      const _frameFocus = (spec.focus && typeof spec.focus === 'object' && spec.focus.mode)
        ? spec.focus : null;
      frame.render_spec = {
        kind: (typeof spec.kind === 'string' && spec.kind) ? spec.kind : 'raw_root',
        group_id: groupId || null,
        group_name: (typeof spec.group_name === 'string' ? spec.group_name : null),
        root_uuid: _frameRoot || null,
        lightning: _frameLightning,
        focus: _frameFocus,
        match_scope: matchScope,
        descend_policy: _specDescendPolicy,
        sort_by: (sortBy === null || sortBy === undefined) ? null : (sortBy || 'none'),
        sort_direction: sortDir || 'asc',
        since: _frameSince,
        headings_only: !!_specHeadingsOnly,
        as_markdown: (typeof spec.as_markdown === 'boolean') ? spec.as_markdown : true,
        content_format: (typeof spec.content_format === 'string' && spec.content_format) ? spec.content_format : 'markdown',
        tree_mode: (typeof spec.tree_mode === 'string' && spec.tree_mode) ? spec.tree_mode : 'render_tree',
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingSliceModalRenders.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  //
  // sortBy: 'none' | 'created' | 'modified' (explicit; NOT read from the global
  //         md_preview_sort_* store here -- callers decide).
  // sortDir: 'asc' | 'desc'.
  // headingsOnly: OPTIONAL explicit boolean. When the caller PASSES it (the
  //         server push forwards the MCP arg), it is used verbatim and NO
  //         dock toggle is read. When ABSENT (the human APPLY button), it
  //         falls back to the current dock toggle -- byte-for-byte the button's
  //         prior behavior (APPLY has always rendered with the current headings
  //         toggle). This is the applySliceGroupIntoDock end of the
  //         headings_only unification: the value is a normal spec field.
  // fallbackMessage: OPTIONAL user-facing failure fallback when the server
  //         returns no structured error (e.g. anchor-view callers can say
  //         'Apply anchor view failed...' instead of the generic view text).
  // hooks: { onFlash?(txt), onGlow?(gid) } -- optional UI feedback (button only).
  // @beacon[
  //   id=slice-groups@apply-slice-into-dock,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=SHARED cache-scope apply orchestration: render any cache-projected scope into the docked modal through ONE RenderProjectionSpec path (requestSliceModalRender -> captureSinceFieldsFromResult -> displaySliceInDock, forwarding Tier-2 live-GUI-sync fields when applicable). Handles slice groups (group_id), slice overrides (group_id + root_uuid), raw-root dumps (root_uuid only), anchor views (raw_root + descend_policy='stop_at_child_anchors'), and Lightning Rod selections. The human slice APPLY button, anchor-view APPLY rows, and agent/server push all funnel through this one function. Sort/since/headings are EXPLICIT per-render args (never read from global dock state when supplied), and UI feedback is injected via optional hooks. Returns the server result (or null) so callers can branch on success.,
  // ]
  async function applySliceGroupIntoDock(groupId, opts) {
    const o = opts || {};
    const sortBy = (o.sortBy === null || o.sortBy === undefined)
      ? null
      : ((typeof o.sortBy === 'string' && o.sortBy) ? o.sortBy : 'none');
    const sortDir = (typeof o.sortDir === 'string' && o.sortDir) ? o.sortDir : 'asc';
    // `since` is an EXPLICIT override too. The render spec stores object/null;
    // no dock-global since is inherited here.
    const since = (o.since == null) ? null : sinceFromWire(o.since);
    // ROOT_UUID scope (the (group_id, root_uuid) truth table): a bare RAW-DUMP
    // root when groupId is null (the zero-token 'show me this anchor' push), or
    // an OVERRIDE root when groupId is also present (the group's lens scoped to
    // rootUuid instead of its stored default root). Forwarded to
    // requestSliceModalRender AND captured into the dock meta so a later
    // Refresh (re-apply) reuses the SAME scope. Absent => the group's default
    // root (byte-for-byte prior behavior).
    const rootUuid = (typeof o.rootUuid === 'string') ? o.rootUuid.trim() : '';
    // LIGHTNING ROD scope (Dan, Aug 2026): a temporary in-memory selection
    // {mode, tags?, query?, query_mode?} pushed by the agent via
    // lightning_rod(push_to_modal=true). Group-less by definition (gid is
    // null), scoped to rootUuid. Forwarded to requestSliceModalRender's 5th
    // arg so the SERVER injects the predicate at the one projection point --
    // the SAME shared apply pipeline, differing ONLY in this scope arg.
    // null/absent => a slice / raw-dump push (byte-for-byte prior behavior).
    const lightning = (o.lightning && typeof o.lightning === 'object' && o.lightning.mode)
      ? o.lightning : null;
    // SELECTION scope (Title vs Title+Body). An EXPLICIT per-render arg (the
    // APPLY-button row toggle passes it; the agent push forwards the GLIMPSE
    // call's match_scope). For a NON-lightning slice/override it is forwarded
    // as requestSliceModalRender's trailing top-level matchScope; for a
    // lightning push it already rides inside o.lightning.match_scope. Default
    // 'name_and_note' = byte-for-byte prior behavior.
    const matchScope = (String(o.matchScope || '').trim().toLowerCase() === 'name')
      ? 'name' : 'name_and_note';
    const descendPolicy = (String(o.descendPolicy || '').trim().toLowerCase() === 'stop_at_child_anchors')
      ? 'stop_at_child_anchors' : 'all';
    // [ap:EPR86W] part a: the depth leg of the traversal pair (the JS twin of
    // the server push funnel's recursive). false = the scope root + its
    // DIRECT children only; absent/true = the unbounded historical walk.
    const recursive = (o.recursive === false) ? false : true;
    // RENDER-ROUND-TRIP TIMEOUT override ([ap:TMO20S-B]). The push path passes
    // a generous value (a large render_symbols slice takes ~a minute to
    // resolve+prerender server-side); absent/invalid => requestSliceModalRender
    // uses its 12s interactive default, so the APPLY button / Refresh are
    // byte-for-byte unchanged.
    const renderTimeoutMs = (Number.isFinite(o.renderTimeoutMs) && o.renderTimeoutMs > 0)
      ? o.renderTimeoutMs : undefined;
    // G1 RENDER GENERATION (the shared supersession clock). An async caller
    // (the apply_slice_in_dock push receiver) CLAIMS a generation at INTENT
    // time (++dockedRenderGeneration) BEFORE this ~minute-long render and
    // passes it here as opts.renderGeneration. We thread it, unchanged, into
    // the displaySliceInDock meta so the ONE central validate site can drop a
    // superseded paint. ABSENT (the human APPLY button / Refresh, which are
    // synchronous gestures) => displaySliceInDock claims a fresh generation
    // itself at paint time -- byte-for-byte the prior behavior for those
    // callers (no claim here, no early bail below).
    const renderGeneration = (typeof o.renderGeneration === 'number') ? o.renderGeneration : null;
    // HEADINGS-ONLY (part of the spec now). EXPLICIT-else-DOCK: when the caller
    // provided o.headingsOnly (a boolean) it is honored verbatim (the server
    // push forwards the MCP arg here -- NEVER inheriting client state);
    // when the caller omitted it (the human APPLY button), fall back to the
    // current dock toggle so APPLY renders with the headings the user currently
    // has on -- byte-for-byte its prior behavior.
    const headingsOnly = (typeof o.headingsOnly === 'boolean')
      ? o.headingsOnly
      : ((typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false);
    const hooks = (o.hooks && typeof o.hooks === 'object') ? o.hooks : {};
    const flash = (txt) => { try { if (typeof hooks.onFlash === 'function') hooks.onFlash(txt); } catch (e) { /* ignore */ } };
    const glow = (gid) => { try { if (typeof hooks.onGlow === 'function') hooks.onGlow(gid); } catch (e) { /* ignore */ } };
    const fallbackMessage = (typeof o.fallbackMessage === 'string' && o.fallbackMessage)
      ? o.fallbackMessage
      : 'Apply view failed (server unavailable or error).';

    // Build ONE RenderProjectionSpec and hand it to requestSliceModalRender.
    // Every scope + view field this function resolved above becomes a field on
    // the spec: identity/traversal (kind derived from group/root/lightning
    // presence + match_scope; descend_policy is an EXPLICIT per-render traversal
    // knob — slice rows pass 'all', anchor-view rows pass
    // 'stop_at_child_anchors') and the EXPLICIT view knobs (sort/since/headings).
    // requestSliceModalRender unpacks the spec's view fields onto its
    // explicit-sortOverride branch (never inherits the global dock sort) and
    // sends frame.headings_only verbatim. The renderTimeoutMs rides in the
    // 2nd (opts) arg.
    const _applySpec = {
      kind: groupId
        ? (rootUuid ? 'slice_override' : 'slice')
        : (lightning ? 'lightning_rod' : 'raw_root'),
      group_id: groupId || null,
      group_name: null,
      root_uuid: rootUuid || null,
      lightning: lightning,
      match_scope: matchScope,
      descend_policy: descendPolicy,
      recursive: recursive,
      sort_by: sortBy,
      sort_direction: sortDir,
      since: since,
      headings_only: headingsOnly,
    };
    const res = await requestSliceModalRender(
      _applySpec,
      (renderTimeoutMs !== undefined) ? { renderTimeoutMs } : undefined,
    );
    // Reset/observe the `since` state exactly like the old inline Apply chain.
    captureSinceFieldsFromResult(res);
    if (!res || res.success !== true) {
      // WSLIVE Stage-4 gap fix: surface the SPECIFIC server reply (especially a
      // code:'unknown_endpoint' ghost -> 're-register; retry') instead of only
      // flashing 'ERR'. The helper shows the actionable toast and also drives
      // the button label swap via the flash hook, preserving prior button UX.
      // (The onFlash hook already special-cases 'ERR' into its own generic
      // toast; passing the flash hook here means BOTH fire -- the helper's
      // specific toast replaces the previous generic-only behavior, and the
      // button still flashes 'ERR'. The button hook's own generic toast is
      // harmless duplication in the rare non-ghost case and is retained to
      // avoid changing the button-hook contract in this UI-only pass.)
      surfaceRenderFailure(res, { flash, fallbackMessage });
      return res || null;
    }
    // G1 EARLY BAIL (Seam 2) -- the SAME validate invariant applied at the
    // natural second checkpoint. Mirrors the DOM single-path, which re-checks
    // its reqGeneration right after its await returns. When this render was
    // CLAIMED at intent time (renderGeneration != null) and a NEWER intent has
    // since superseded it, short-circuit HERE -- before displaySliceInDock --
    // so a known-stale render neither paints nor even reaches the paint
    // chokepoint. This is a cheap consistency guard, not a patch: the final
    // authoritative drop still happens inside displaySliceInDock (which
    // re-validates the same generation), so correctness does not depend on
    // this early return; it only avoids the wasted downstream work of a render
    // we already know is superseded. Synchronous callers (renderGeneration ==
    // null) never hit this -- byte-for-byte prior behavior.
    if (renderGeneration != null && renderGeneration !== dockedRenderGeneration) {
      return res;
    }
    try {
      displaySliceInDock(res.markdown, {
        // G1: forward the CLAIMED render generation (or null for a synchronous
        // caller). displaySliceInDock's central guard validates it: a
        // superseded push is dropped there before painting/arming the watcher;
        // a null (button/Refresh) claims a fresh generation at paint time.
        renderGeneration,
        // SERVER-AUTHORITATIVE render_scope (Option Y) -- displaySliceInDock
        // adopts this verbatim as ground truth (kind/group/root + the opaque
        // lightning `selection` + resolved sort/since/headings), not a client
        // re-derivation. As of the (B) opaque-selection refactor there is NO
        // back-compat synth fallback (synthesizeRenderScopeFromMeta was
        // removed); the server always emits render_scope, so the scattered
        // meta fields below are now purely informational carry-through, not a
        // reconstruction source. Forwarding render_scope is what makes the dock
        // reflect EXACTLY what the server rendered.
        render_scope: res.render_scope,
        group_id: groupId,
        // SERVER-SIDE SCOPE root (raw-dump root or slice override root),
        // captured so the dock's Refresh (re-apply) reuses the SAME scope --
        // critical for a bare root_uuid push, which has no group_id to re-
        // resolve from. Absent for a plain slice (dock re-applies by group).
        root_uuid: rootUuid || null,
        // SELECTION scope captured into the dock meta so a later Refresh /
        // per-row re-projection reuses the SAME title-only-vs-title+body
        // membership (adoptRenderScope also captures it from the server's
        // render_scope echo, which is the authoritative source; this is the
        // back-compat fallback for a mid-rollout server, mirroring root_uuid).
        match_scope: matchScope,
        // LIGHTNING scope note: displaySliceInDock/adoptRenderScope reconstruct
        // the lightning selection from res.render_scope (kind='lightning_rod'
        // + selection_kind + tags/query), so Refresh/per-row re-projection
        // reuse the SAME predicate -- no need to pass `lightning` in meta here.
        group_name: res.group_name,
        node_count: res.node_count,
        rows: res.rows,
        renders: res.renders,
        render_mode: res.render_mode,
        // RENDERED sort/since so displaySliceInDock records the PER-TAB modal
        // state and the ribbon reflects it. Prefer the sort the SERVER echoed
        // (ground truth of what it rendered); fall back to what we requested.
        // `since` is what we passed (the server does not echo it distinctly);
        // '' means "no since on this render" -> clears the per-tab override.
        sort_by: (res.sort_by !== undefined && res.sort_by !== null) ? res.sort_by : sortBy,
        sort_direction: (res.sort_direction !== undefined && res.sort_direction !== null) ? res.sort_direction : sortDir,
        since: since,
        // TIER-2 live-GUI-sync fields (must be forwarded or the watcher can't
        // issue WF.search / fire the pending expand/collapse ops).
        search_string_to_issue: res.search_string_to_issue,
        pending_expand_ids: res.pending_expand_ids,
        pending_collapse_ids: res.pending_collapse_ids,
        pending_collapse_gated_by: res.pending_collapse_gated_by,
      });
    } catch (e) {
      try { showDockToast('\u26a0 ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) { /* ignore */ }
      flash('ERR');
      return res;
    }
    flash('\u2713');
    glow(groupId);
    return res;
  }
  // @beacon-close[
  //   id=slice-groups@apply-slice-into-dock,
  // ]

  // @carto-group id=client-group-11 label="Client group eleven"

  // @beacon[
  //   id=lightning-rod@resolve-root-uuid,
  //   role=function resolveLightningRodRootUuid(),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Resolve the root UUID a Lightning Rod ribbon action should scope to = whatever the docked modal is CURRENTLY rooted at, regardless of provenance. SLICE mode (Apply/push/prior Lightning Rod) has dockedRootUuid=null, so read the adopted render_scope's root_uuid (dockedRenderScope || dockedSliceContext); DOM mode uses dockedRootUuid. Returns '' when neither is set (nothing displayed yet) so the caller shows the 'select a node first' toast. The Lightning Rod ribbon has NO paste-a-UUID field BY DESIGN -- it always acts on the current modal root.,
  // ]
  function resolveLightningRodRootUuid() {
    // "What root is the dock CURRENTLY showing?" is ONE question with one
    // answer regardless of provenance, so resolve it from the richest
    // available source in PRIORITY ORDER rather than branching on
    // dockedRenderSource (which caused a gap: a Scoped dom_capture render sets
    // dockedRenderSource='dom' AND dockedRootUuid=null, so the old
    // slice-vs-dom branch fell through to the null dockedRootUuid and wrongly
    // reported 'select a node first' -- breaking a SECOND Scoped/gather op over
    // a prior Scoped result).
    //   1. dockedRootUuid          -- a live-DOM pinned root (unfrozen DOM).
    //   2. dockedRenderScope.root_uuid -- the server-authoritative adopted
    //      scope root, set on EVERY successful cache/capture render (a durable
    //      slice/raw AND an ephemeral dom_capture Scoped render alike).
    //   3. dockedFrozenSingleRootUuid -- the frozen-DOM-single pin (belt-and-
    //      suspenders; the dom_capture path always sets this to the same root).
    // Returns '' only when NOTHING is displayed yet -> the caller shows the
    // 'select a node first' toast. The ribbon has NO paste-a-UUID field BY
    // DESIGN -- it always acts on the current modal root.
    if (typeof dockedRootUuid === 'string' && dockedRootUuid.trim()) {
      return dockedRootUuid.trim();
    }
    const rs = dockedRenderScope;
    if (rs && typeof rs.root_uuid === 'string' && rs.root_uuid.trim()) {
      return rs.root_uuid.trim();
    }
    if (typeof dockedFrozenSingleRootUuid === 'string' && dockedFrozenSingleRootUuid.trim()) {
      return dockedFrozenSingleRootUuid.trim();
    }
    return '';
  }

  // @beacon[
  //   id=lightning-rod@render-spec-into-dock,
  //   role=async function _renderLightningSpecIntoDock(spec, rootUuid),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=SHARED render-into-dock tail for a Lightning Rod spec: requestSliceModalRender -> captureSinceFieldsFromResult -> surfaceRenderFailure -> displaySliceInDock with the standard group-less meta block (group_id:null, the lightning root, empty sync bundle). Extracted from triggerLightningRod's Global fork so the dynamic-slice-group dialog submit can reuse it byte-for-byte (STAGE-0 DOCTRINE: a duplicated pure block is the only Stage-0 crack).,
  // ]
  async function _renderLightningSpecIntoDock(spec, rootUuid) {
    let res;
    try {
      res = await requestSliceModalRender(spec);
    } catch (e) {
      try { showDockToast('\u26A1 Lightning Rod failed: ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) { /* ignore */ }
      return;
    }
    try { captureSinceFieldsFromResult(res); } catch (e) { /* ignore */ }
    if (surfaceRenderFailure(res, {
      prefix: '\u26A1 ',
      ms: 5000,
      fallbackMessage: 'Lightning Rod render failed (server unavailable or error).',
    })) {
      return;
    }
    try {
      displaySliceInDock(res.markdown, {
        render_scope: res.render_scope,
        group_id: null,
        root_uuid: rootUuid,
        group_name: res.group_name,
        node_count: res.node_count,
        rows: res.rows,
        renders: res.renders,
        render_mode: res.render_mode,
        sort_by: (res.sort_by !== undefined && res.sort_by !== null) ? res.sort_by : 'none',
        sort_direction: (res.sort_direction !== undefined && res.sort_direction !== null) ? res.sort_direction : 'asc',
        since: null,
        search_string_to_issue: res.search_string_to_issue,
        pending_expand_ids: res.pending_expand_ids,
        pending_collapse_ids: res.pending_collapse_ids,
        pending_collapse_gated_by: res.pending_collapse_gated_by,
      });
    } catch (e) {
      try { showDockToast('\u26A1 ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) { /* ignore */ }
    }
  }

  // @beacon[
  //   id=lightning-rod@trigger,
  //   role=async function triggerLightningRod(mode, query, matchScope, scoped),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire a Lightning Rod from the dock ribbon. mode is 'gather' | 'render_tags' | 'render_search'; the single text box feeds BOTH render modes (render_search verbatim as `query`, render_tags split on whitespace/commas into `tags`); matchScope ('name'|'name_and_note') rides inside the opaque lightning selection. Roots at resolveLightningRodRootUuid() (the current modal root; NO paste-a-UUID field). scoped (the 4th arg, ap:LRSCOPE/ap:LRHAND2) selects between TWO forks: (GLOBAL, scoped falsy) the original path -- build a kind='lightning_rod' RenderProjectionSpec and requestSliceModalRender -> displaySliceInDock, walking the WHOLE cache root; (SCOPED, scoped truthy) confine the search to the dock's CURRENT frozen artifact via requestScopedLightningDomCapture, producing an EPHEMERAL kind='dom_capture' result routed through displaySliceInDock -> the crack-closer -> displayScopedDomCaptureInDock (one-way door; the durable slice/raw origin is discarded, re-Apply to return). Scoped requires dockedFrozen; it sends the pinned captured tree (DOM-frozen) OR the durable base_render_spec + wasSlice (slice-frozen, server projects+filters), plus the optional occurrence-exact selected-row focus as the DOMAIN re-root pre-step (distinct from plain row-click navigation). Global is byte-for-byte the prior behavior.,
  // ]
  async function triggerLightningRod(mode, query, matchScope, scoped) {
    const rootUuid = resolveLightningRodRootUuid();
    if (!rootUuid) {
      try {
        showDockToast(
          '\u26A1 Select a node to display in this modal before running a Lightning Rod.',
          5000,
        );
      } catch (e) { /* ignore */ }
      return;
    }
    const m = String(mode || '').trim().toLowerCase();
    // SELECTION-stage scope (Title vs Title+Body) from the ribbon toggle. Rides
    // INSIDE the lightning object so it flows through the SAME frame the mode/
    // tags/query do; the server (build_tag_predicate / build_search_predicate /
    // gather_tags_in_subtree) honors it for all three modes. When not supplied,
    // the default is name-only for the tag-search modes (gather/render_tags) and
    // name_and_note for the free-text mode (render_search) -- matching the
    // server's per-mode defaults.
    const _msRaw = String(matchScope || '').trim().toLowerCase();
    const ms = (_msRaw === 'name' || _msRaw === 'name_and_note')
      ? _msRaw
      : ((m === 'render_search') ? 'name_and_note' : 'name');
    const lightning = { mode: m, tags: [], query: '', query_mode: 'smart', match_scope: ms };
    if (m === 'render_search') {
      const q = (typeof query === 'string') ? query.trim() : '';
      if (!q) {
        try { showDockToast('\u26A1 Enter a search first.', 3000); } catch (e) { /* ignore */ }
        return;
      }
      // Pass the box VERBATIM -- the server's build_search_predicate is the
      // same smart/regex parser the agent programs against; documenting the
      // grammar in the README (not the UI) is deliberate.
      lightning.query = q;
    } else if (m === 'render_tags') {
      const q = (typeof query === 'string') ? query.trim() : '';
      if (!q) {
        try { showDockToast('\u26A1 Enter one or more tags first.', 3000); } catch (e) { /* ignore */ }
        return;
      }
      // Split the box into tag stems on whitespace and/or commas; '#'-optional
      // (the server's build_tag_predicate normalizes). Prefix-family matching
      // is smart about postfixes server-side -- the box is just the stems.
      lightning.tags = q.split(/[\s,]+/).map((t) => t.trim()).filter(Boolean);
      if (!lightning.tags.length) {
        try { showDockToast('\u26A1 Enter one or more tags first.', 3000); } catch (e) { /* ignore */ }
        return;
      }
    }

    // ========================================================================
    // SCOPED FORK (ap:LRSCOPE / ap:LRHAND2): when [Scoped] is ON, the Lightning
    // Rod is CONFINED to the dock's CURRENT frozen artifact instead of walking
    // the whole cache root (the Global path below). It produces an EPHEMERAL
    // kind='dom_capture' result (a one-way door: the durable slice/raw origin
    // is discarded; re-Apply the slice to return to the durable curate loop).
    // The reply routes through displaySliceInDock, whose crack-closer redirects
    // a dom_capture scope to displayScopedDomCaptureInDock (NEVER a durable
    // spec). Scoped is only meaningful when the dock is FROZEN; the ribbon
    // greys/forces-Global otherwise, but we guard here too (belt-and-braces).
    // ========================================================================
    if (scoped) {
      if (!dockedFrozen) {
        try { showDockToast('\u26A1 Scoped Lightning Rod needs a frozen view. Freeze the dock first (or use Global).', 4000); } catch (e) { /* ignore */ }
        return;
      }
      // The optional occurrence-exact row focus: when a row is selected, the
      // Scoped domain is THAT row's subtree (the server re-roots to it BEFORE
      // filtering). No row selected -> filter the whole current artifact. This
      // is the DOMAIN-NARROWING consumer of the focus triple (distinct from
      // plain row-click navigation, which is untouched -- ap:LRHAND2).
      let _focus = null;
      try {
        if (typeof currentDockSelectedFocus === 'function') _focus = currentDockSelectedFocus();
      } catch (e) { _focus = null; }

      const _reqOpts = {
        lightning: lightning,
        rootUuid: rootUuid,
        focus: _focus,
        asMarkdown: true,
        headingsOnly: (typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false,
        sortBy: (typeof getMdPreviewSortBy === 'function') ? (getMdPreviewSortBy() || null) : null,
        sortDirection: (typeof getMdPreviewSortDir === 'function') ? (getMdPreviewSortDir() || 'asc') : 'asc',
        since: (typeof getMdPreviewSince === 'function') ? getMdPreviewSince() : null,
      };

      // Source shape: DOM-frozen carries the pinned captured tree; a frozen
      // slice carries its durable base_render_spec (the server projects it to a
      // tree, then filters). dockedRenderSource distinguishes them.
      if (dockedRenderSource === 'slice') {
        const _spec = (dockedSliceContext && dockedSliceContext.render_spec) ? dockedSliceContext.render_spec : null;
        if (!_spec) {
          try { showDockToast('\u26A1 Scoped Lightning Rod: no slice scope to filter. Re-apply the slice and retry.', 4000); } catch (e) { /* ignore */ }
          return;
        }
        _reqOpts.baseRenderSpec = _spec;
      } else {
        const _cap = (typeof frozenDomCapturedTree === 'function') ? frozenDomCapturedTree() : null;
        if (!_cap || !_cap.tree) {
          try { showDockToast('\u26A1 Scoped Lightning Rod: no frozen DOM tree captured. Re-freeze the dock and retry.', 4000); } catch (e) { /* ignore */ }
          return;
        }
        _reqOpts.capturedTree = _cap.tree;
        if (!_reqOpts.rootUuid && _cap.rootUuid) _reqOpts.rootUuid = _cap.rootUuid;
      }

      let sres;
      try {
        sres = await requestScopedLightningDomCapture(_reqOpts);
      } catch (e) {
        try { showDockToast('\u26A1 Scoped Lightning Rod failed: ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) { /* ignore */ }
        return;
      }
      try { captureSinceFieldsFromResult(sres); } catch (e) { /* ignore */ }
      // WSLIVE Stage-4 gap fix: route through the shared surfacer so a
      // code:'unknown_endpoint' ghost (or any structured failure) shows its
      // specific actionable message with the \u26A1 prefix. (This path already
      // surfaced res.error; the helper unifies the wording + ghost handling.)
      if (surfaceRenderFailure(sres, {
        prefix: '\u26A1 ',
        ms: 5000,
        fallbackMessage: 'Scoped Lightning Rod render failed (server unavailable or error).',
      })) {
        return;
      }
      try {
        // Route through displaySliceInDock -> the crack-closer sees
        // render_scope.kind==='dom_capture' and redirects to
        // displayScopedDomCaptureInDock (ephemeral; never a durable spec).
        // filtered_forest + rows + wasSlice ride in meta.
        displaySliceInDock(sres.markdown, {
          render_scope: sres.render_scope,
          filtered_forest: sres.filtered_forest,
          rows: sres.rows,
          root_uuid: _reqOpts.rootUuid,
          node_count: sres.node_count,
          wasSlice: !!sres.was_slice,
        });
      } catch (e) {
        try { showDockToast('\u26A1 ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) { /* ignore */ }
      }
      return;
    }

    // SHARED PIPELINE: build the spec and delegate to the shared tail
    // (_renderLightningSpecIntoDock). The spec is group-less (kind
    // 'lightning_rod', group_id null), scoped to the current modal root,
    // carries the opaque lightning selection, and takes headings_only from
    // the CURRENT dock toggle. sort_by 'none'/'asc' yields natural order; since
    // null (a fresh selection has no recent-tail filter). match_scope rides
    // INSIDE the lightning selection.
    const _lrSpec = (typeof makeLightningRenderSpec === 'function')
      ? makeLightningRenderSpec(rootUuid, lightning, {
          sort_by: 'none',
          sort_direction: 'asc',
          since: null,
          headings_only: (typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false,
        })
      : {
          kind: 'lightning_rod', group_id: null, group_name: null,
          root_uuid: rootUuid, lightning: lightning,
          match_scope: ms, descend_policy: 'all',
          sort_by: 'none', sort_direction: 'asc', since: null,
          headings_only: (typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false,
        };
    _renderLightningSpecIntoDock(_lrSpec, rootUuid);
  }

  // ---------------------------------------------------------------------------
  // Dynamic Slice Group dialog (human-originated twin of the agent's
  // lightning_rod(mode='render_tags', postfix_policy='slice', push_to_modal)
  // path). Lets the human in the docked modal render a dynamic slice group
  // rooted at the ONE selected row, without persisting a named slice group.
  // ---------------------------------------------------------------------------

  // ---------------------------------------------------------------------------
  // Dynamic Slice Group — recent entries cache (localStorage, totally decoupled).
  // Stores the ~10 most recent dynamic slice group definitions so the user can
  // click to pre-populate the dialog. Key: 'glimpse_dyn_slice_recent'.
  // ---------------------------------------------------------------------------
  var _DYN_SLICE_RECENT_KEY = 'glimpse_dyn_slice_recent';
  var _DYN_SLICE_RECENT_MAX = 10;

  function _getDynSliceRecent() {
    try {
      var raw = localStorage.getItem(_DYN_SLICE_RECENT_KEY);
      if (!raw) return [];
      var arr = JSON.parse(raw);
      return Array.isArray(arr) ? arr : [];
    } catch (e) { return []; }
  }

  function _saveDynSliceRecent(entry) {
    try {
      var arr = _getDynSliceRecent();
      // Dedupe by root_uuid + sorted tags (same root + same tags = same entry).
      var dedupeKey = String(entry.root_uuid || '') + '|' + (entry.tags || []).slice().sort().join(',');
      arr = arr.filter(function (e) {
        var eKey = String(e.root_uuid || '') + '|' + (e.tags || []).slice().sort().join(',');
        return eKey !== dedupeKey;
      });
      arr.unshift(entry);
      if (arr.length > _DYN_SLICE_RECENT_MAX) arr = arr.slice(0, _DYN_SLICE_RECENT_MAX);
      localStorage.setItem(_DYN_SLICE_RECENT_KEY, JSON.stringify(arr));
    } catch (e) { /* non-fatal */ }
  }

  // @beacon[
  //   id=lightning-rod@trigger-dynamic-slice-group,
  //   role=async function triggerDynamicSliceGroup(),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Trigger for the Dynamic Slice Group dialog. If exactly one row is selected, opens the dialog normally with that row as the root. If multiple rows are selected (or zero), opens the dialog with the main fields DISABLED — only the recent entries list is interactive, so the user can pick a recent definition to pre-populate and re-enable the fields.,
  // ]
  async function triggerDynamicSliceGroup() {
    // Try to resolve a single selected row.
    var row = null;
    if (dockedSelectedIndices && dockedSelectedIndices.size === 1) {
      var idx = Array.from(dockedSelectedIndices)[0];
      row = (idx >= 0 && idx < dockedListRows.length) ? dockedListRows[idx] : null;
    } else if (dockedSelectedIndices && dockedSelectedIndices.size === 0
               && dockedSelectedIndex >= 0 && dockedSelectedIndex < dockedListRows.length) {
      row = dockedListRows[dockedSelectedIndex];
    }
    // Multi-select (size > 1) or no usable row: open dialog with row=null
    // (fields disabled; recent entries enabled).
    if (!row || !row.uuid) {
      if (dockedSelectedIndices && dockedSelectedIndices.size > 1) {
        // Multi-select: open the dialog so the user can pick a recent entry.
        openDynamicSliceGroupDialog(null);
        return;
      }
      // Zero rows: also open the dialog (recent entries may still be usable).
      openDynamicSliceGroupDialog(null);
      return;
    }
    openDynamicSliceGroupDialog(row);
  }

  // @beacon[
  //   id=lightning-rod@open-dynamic-slice-group-dialog,
  //   role=function openDynamicSliceGroupDialog(row),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=The Dynamic slice dialog, built in the deck's dialog language (GlimpseUI.el/btn/iconBtn; .nx-dialog in glimpse-ui.css; themed through data-theme). When row is non-null, the root UUID + name are shown read-only and all fields are enabled. When row is null (multi-select or no selection), the fields are DISABLED and only the Recent list at the bottom is interactive — clicking a recent entry pre-populates the fields, updates the root box, and re-enables everything. On Render: builds a lightning {mode:'render_tags', tags, postfix_policy:'slice', match_scope} spec, saves the definition to localStorage (_saveDynSliceRecent), builds a RenderProjectionSpec via makeLightningRenderSpec, and delegates to _renderLightningSpecIntoDock. Esc = Cancel, Enter = Render.,
  // ]
  function openDynamicSliceGroupDialog(row) {
    closeDynamicSliceGroupDialog();
    const UI = (typeof GlimpseUI !== 'undefined') ? GlimpseUI : null;
    if (!UI) return;
    const { el, btn, iconBtn } = UI;

    // State: the current root UUID + name (a Recent entry click may swap them).
    let currentRootUuid = (row && row.uuid) ? String(row.uuid) : '';
    let currentRootName = (row && row.text) ? String(row.text).slice(0, 80) : '(no root selected)';
    let fieldsEnabled = !!(row && row.uuid); // disabled when row is null
    let sortDir = 'asc';

    const backdrop = el('div', 'nx-backdrop');
    backdrop.id = 'glimpse-dynslice-backdrop';
    backdrop.addEventListener('click', closeDynamicSliceGroupDialog);
    const pop = el('div', 'nx-dialog nx-float');
    pop.id = 'glimpse-dynslice-popup';
    pop.setAttribute('data-theme', UI.themeName());
    pop.style.width = '480px';
    pop.addEventListener('click', (ev) => ev.stopPropagation());
    pop.addEventListener('keydown', (ev) => ev.stopPropagation());
    pop.addEventListener('keyup', (ev) => ev.stopPropagation());

    const head = el('div', 'nx-dialog-head');
    head.appendChild(el('div', 'nx-dialog-title', 'Dynamic slice'));
    head.appendChild(iconBtn('x', 'Close (Esc)', () => closeDynamicSliceGroupDialog(), 'nx-dialog-close'));
    pop.appendChild(head);
    pop.appendChild(el('div', 'nx-dialog-hint', 'A one-off slice over the root below: the tags are matched beneath it with the slice postfix policy and the result renders in the Reader. Nothing is saved as a slice group; the definition lands in Recent.'));

    const rootBox = el('div', 'nx-dialog-rootbox');
    rootBox.appendChild(el('div', 'nx-drawer-section', 'Root'));
    const nameDiv = el('div', 'nx-dialog-label', currentRootName);
    const uuidDiv = el('div', 'nx-dialog-root', currentRootUuid || '(none — pick a recent entry below)');
    rootBox.appendChild(nameDiv);
    rootBox.appendChild(uuidDiv);
    pop.appendChild(rootBox);

    const fields = el('div', 'nx-dialog-fields');
    const mk = (labelText, control) => { fields.appendChild(el('label', '', labelText)); fields.appendChild(control); return control; };
    const tagsInput = mk('Tags', el('input', 'nx-input'));
    tagsInput.type = 'text';
    tagsInput.placeholder = '#tag-a, tag-b, comm-jim …';
    tagsInput.title = 'Tag prefixes, comma-separated; the leading # is optional.';
    const sortWrap = el('div', 'nx-drawer-tools');
    sortWrap.style.padding = '0';
    const sortSelect = el('select', 'nx-select');
    [['none', 'Document order'], ['created', 'Created'], ['modified', 'Modified']].forEach(([v, l]) => {
      const o = el('option', '', l); o.value = v; sortSelect.appendChild(o);
    });
    sortSelect.value = 'none';
    sortSelect.style.flex = '1 1 auto';
    const sortDirBtn = iconBtn('up', 'Toggle ascending (oldest first) / descending (newest first).', () => {
      sortDir = (sortDir === 'asc') ? 'desc' : 'asc';
      sortDirBtn.innerHTML = UI.icon(sortDir === 'desc' ? 'down' : 'up');
    });
    sortWrap.appendChild(sortSelect);
    sortWrap.appendChild(sortDirBtn);
    mk('Sort', sortWrap);
    const sinceInput = mk('since', el('input', 'nx-input'));
    sinceInput.type = 'text';
    sinceInput.placeholder = '1w · 3d · last 10 …';
    sinceInput.title = 'Optional recent-tail filter: a time window (1w, 3d, 12h) or an item count (last 10 / newest 10 / bottom 10). “curated” needs a persisted slice group.';
    pop.appendChild(fields);
    const sinceHint = el('div', 'nx-pop-hint');
    sinceHint.style.padding = '0 0 0 100px';
    const refreshSinceHint = () => {
      const v = sinceInput.value.trim();
      sinceHint.className = 'nx-pop-hint';
      if (!v) { sinceHint.textContent = 'off'; return; }
      if (/^curated/i.test(v)) { sinceHint.textContent = '⚠ curated needs a persisted slice group — not available for a dynamic slice'; sinceHint.classList.add('is-warn'); return; }
      const shape = sinceShapeState(v);
      if (shape === 'bad') { sinceHint.textContent = '⚠ bad token'; sinceHint.classList.add('is-warn'); }
      else if (shape === 'ok-count') { sinceHint.textContent = '→ item count (last / newest / bottom N)'; sinceHint.classList.add('is-ok'); }
      else if (shape === 'ok-window') { sinceHint.textContent = '→ time window'; sinceHint.classList.add('is-ok'); }
      else if (shape === 'ok-curated') { sinceHint.textContent = '⚠ curated needs a persisted slice group'; sinceHint.classList.add('is-warn'); }
      else sinceHint.textContent = 'off';
    };
    sinceInput.addEventListener('input', refreshSinceHint);
    refreshSinceHint();
    pop.appendChild(sinceHint);
    const errDiv = el('div', 'nx-dialog-err');
    errDiv.style.display = 'none';
    pop.appendChild(errDiv);
    const showErr = (m) => { errDiv.textContent = m; errDiv.style.display = 'block'; };

    const foot = el('div', 'nx-dialog-foot');
    foot.appendChild(el('span', 'nx-spacer'));
    foot.appendChild(btn('Cancel', 'Close without rendering (Esc)', () => closeDynamicSliceGroupDialog(), 'is-ghost'));
    const submitBtn = btn('Render', 'Render this dynamic slice into the Reader (Enter)', () => doSubmit(), 'is-primary', 'zap');
    foot.appendChild(submitBtn);
    pop.appendChild(foot);

    // Recent entries (localStorage, a decoupled convenience cache).
    const recent = _getDynSliceRecent();
    if (recent.length > 0) {
      pop.appendChild(el('div', 'nx-drawer-section', 'Recent'));
      const list = el('div', 'nx-dialog-list');
      list.style.maxHeight = '180px';
      recent.forEach((entry) => {
        const sortPart = entry.sort_by ? (entry.sort_by + (entry.sort_direction === 'desc' ? ' desc' : '')) : 'doc';
        const r = el('div', 'nx-dialog-row is-clickable');
        const text = el('div', 'nx-dialog-text');
        text.appendChild(el('div', 'nx-dialog-label', String(entry.root_name || '(unknown)')));
        text.appendChild(el('div', 'nx-dialog-detail',
          [(entry.tags || []).map((t) => '#' + t).join(' '), sortPart, entry.since_token || ''].filter(Boolean).join('  ·  ')));
        r.appendChild(text);
        r.title = 'Root: ' + (entry.root_name || '') + '\nUUID: ' + (entry.root_uuid || '') + '\nTags: ' + (entry.tags || []).join(', ')
          + '\nSort: ' + sortPart + (entry.since_token ? '\nSince: ' + entry.since_token : '');
        r.addEventListener('click', (ev) => {
          ev.stopPropagation();
          currentRootUuid = String(entry.root_uuid || '');
          currentRootName = String(entry.root_name || '(unknown)').slice(0, 80);
          nameDiv.textContent = currentRootName;
          uuidDiv.textContent = currentRootUuid || '(none)';
          tagsInput.value = (entry.tags || []).join(', ');
          sortSelect.value = entry.sort_by || 'none';
          sortDir = entry.sort_direction || 'asc';
          sortDirBtn.innerHTML = UI.icon(sortDir === 'desc' ? 'down' : 'up');
          sinceInput.value = entry.since_token || '';
          refreshSinceHint();
          setFieldsEnabled(true);
        });
        list.appendChild(r);
      });
      pop.appendChild(list);
    }

    function setFieldsEnabled(enabled) {
      fieldsEnabled = enabled;
      [tagsInput, sortSelect, sortDirBtn, sinceInput, submitBtn].forEach((c) => { c.disabled = !enabled; });
      fields.style.opacity = enabled ? '1' : '0.5';
    }
    setFieldsEnabled(fieldsEnabled);

    function doSubmit() {
      if (!fieldsEnabled) return;
      if (!currentRootUuid) { showErr('No root selected — select a row or pick a recent entry.'); return; }
      // 1. Normalize tags.
      const seen = {};
      const tags = [];
      tagsInput.value.split(/[\s,]+/).map((t) => t.trim().replace(/^#/, '')).filter((t) => t.length > 0)
        .forEach((t) => { if (!seen[t]) { seen[t] = true; tags.push(t); } });
      if (!tags.length) { showErr('Enter at least one tag prefix.'); return; }
      // 2. Parse since.
      let sinceWire = null;
      const sinceTok = sinceInput.value.trim();
      if (sinceTok) {
        if (/^curated/i.test(sinceTok)) { showErr('“curated” needs a persisted slice group — not available for a dynamic slice.'); return; }
        const parsed = SinceCodec.fromTokenResult(sinceTok);
        if (parsed.error) { showErr(parsed.error); return; }
        sinceWire = parsed.spec;
      }
      // 3. Save to the recent-entries cache.
      _saveDynSliceRecent({
        root_uuid: currentRootUuid, root_name: currentRootName, tags,
        sort_by: sortSelect.value, sort_direction: sortDir, since_token: sinceTok, match_scope: _lightningBoxScope,
      });
      // 4. The opaque lightning selection; 5. the spec through the existing factory.
      const lightning = { mode: 'render_tags', tags, postfix_policy: 'slice', match_scope: _lightningBoxScope };
      const headingsOnly = (typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false;
      const spec = (typeof makeLightningRenderSpec === 'function')
        ? makeLightningRenderSpec(currentRootUuid, lightning, { sort_by: sortSelect.value, sort_direction: sortDir, since: sinceWire, headings_only: headingsOnly })
        : { kind: 'lightning_rod', group_id: null, group_name: null, root_uuid: currentRootUuid, lightning,
            match_scope: _lightningBoxScope, descend_policy: 'all', sort_by: sortSelect.value, sort_direction: sortDir,
            since: sinceWire, headings_only: headingsOnly };
      // 6. Close the dialog; fire the shared tail.
      closeDynamicSliceGroupDialog();
      _renderLightningSpecIntoDock(spec, currentRootUuid);
    }
    tagsInput.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); doSubmit(); } });
    sinceInput.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); doSubmit(); } });

    glimpseFloatLayer().appendChild(backdrop);
    glimpseFloatLayer().appendChild(pop);
    // Robust Escape: document-level capture-phase handler.
    _dynSliceEscHandler = (ev) => {
      if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeDynamicSliceGroupDialog(); }
    };
    document.addEventListener('keydown', _dynSliceEscHandler, true);
    if (fieldsEnabled) { try { tagsInput.focus(); tagsInput.select(); } catch (e) { /* ignore */ } }
  }

  // Esc-key handler for the open dynamic-slice-group dialog (removed on close).
  var _dynSliceEscHandler = null;

  // Close any open dynamic-slice-group dialog + its backdrop + its Esc handler.
  function closeDynamicSliceGroupDialog() {
    ['glimpse-dynslice-popup', 'glimpse-dynslice-backdrop'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el && el.parentNode) el.parentNode.removeChild(el);
    });
    if (_dynSliceEscHandler) {
      try { document.removeEventListener('keydown', _dynSliceEscHandler, true); } catch (e) { /* ignore */ }
      _dynSliceEscHandler = null;
    }
  }

  // ---------------------------------------------------------------------------
  // TIER-2 — ACTIVE SLICE WATCHER (deferred-on-scroll live-GUI sync).
  //
  // After an Apply-slice, the dock MODAL is correct (cache-sourced) but the
  // live Workflowy GUI is NOT yet in the sliced shape. This watcher reissues
  // the slice's membership SEARCH (so the GUI shows the slice), then fires each
  // server-supplied pending expand/collapse op by UUID AS its row materializes
  // during the user's natural reading-scroll -- no F8 press, no auto-scroll
  // (the WF.VirtualScrolling auto-pump is DISQUALIFIED -- it crashes the app).
  //
  // Seed: the proven WS-1.6 probe (MutationObserver + scroll listener -> rAF
  // -> WF.collapseItem once -> self-disconnect; flash-free on fast scroll).
  // Extended for: BOTH directions, MULTIPLE scattered targets, EXPAND-CASCADE
  // (the pending set is dynamic -- expanding a node materializes descendants
  // that may THEMSELVES be pending), and -- the asymmetric-merge requirement --
  // CONTRACTION GATING: a collapse with a non-empty gated_by list does NOT
  // fire until EVERY expansion in that list has fired (else it would collapse a
  // node whose subtree the expansion has not yet rehydrated, or the expand-
  // cascade would re-open it). A collapse with gated_by=[] fires freely in any
  // scroll order (the order-independent case the original packet proved).
  //
  // The watcher safety set (all required before any op fires):
  //   (a) QUERY-BOUND: tear down if WF.currentSearchQuery() != install query
  //       (the decisive disarm -- kills the 'apply, walk away, clear search,
  //       later scroll silently mutates the un-sliced view' hazard).
  //   (b) TAB-BOUND: only fire when document.visibilityState === 'visible'.
  //   (c) USER-INTENT KEYPRESS: Escape / Ctrl+Space / typing+arrows tear it
  //       down (Ctrl+Space is the canonical re-expand-a-parent hazard; tearing
  //       down on the keypress kills it BEFORE the children materialize).
  //   (d) NEW SEARCH / NEW SLICE: a fresh installActiveSliceWatcher disarms the
  //       prior one (single global watcher).
  //   (e) FIRE-ONCE per target (idempotent; deleted from pending on fire).
  //   (f) RE-CHECK WF.getItemById(target) resolves before firing.
  //   (g) COLLAPSE only when isExpanded (no-op guard).
  //   + CONFIGURABLE TIMEOUT (slice_watcher_timeout_seconds, default 30s):
  //     after it elapses ALL pending triggers are disarmed.
  // ---------------------------------------------------------------------------
  let __activeSliceWatcher = null; // { teardown() } | null -- single global.

  // @beacon[
  //   id=slice-groups@active-slice-watcher,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=TIER-2 deferred-on-scroll live-GUI-sync watcher installed after an Apply-slice. Reissues the slice membership search, then fires each server pending expand/collapse op by UUID as its row materializes during natural reading-scroll (MutationObserver + scroll listener, rAF-coalesced). EXPAND fires freely (additive; recursive expandSubtreeSafeById -> cascade re-scan catches newly-materialized targets). COLLAPSE fires only when its gated_by expansion ancestors have ALL fired (asymmetric-merge gating; gated_by=[] fires freely). Full safety set after Sync starts: query-bound/tab-bound/keypress-disarm/new-slice-disarm/fire-once/getItemById-recheck/isExpanded-guard + configurable timeout (slice_watcher_timeout_seconds, default 30s, started by the Sync button -- NOT at Apply). While dormant before Sync, modal reading/navigation keypresses do NOT tear down the stored sync plan. Single global watcher; a new install tears down the prior one. Updates the dock status with a flashing GUI-sync countdown and a pending-ops remaining count.,
  // ]
  function installActiveSliceWatcher(meta) {
    // (d) New install disarms any prior watcher (single global watcher).
    if (__activeSliceWatcher) {
      try { __activeSliceWatcher.teardown('superseded'); } catch (e) { /* ignore */ }
      __activeSliceWatcher = null;
    }
    if (!meta || typeof meta !== 'object') { return; }

    const expandIds = Array.isArray(meta.pending_expand_ids) ? meta.pending_expand_ids.map(String) : [];
    const collapseIds = Array.isArray(meta.pending_collapse_ids) ? meta.pending_collapse_ids.map(String) : [];
    const gatedByRaw = (meta.pending_collapse_gated_by && typeof meta.pending_collapse_gated_by === 'object')
      ? meta.pending_collapse_gated_by : {};
    const searchString = (typeof meta.search_string_to_issue === 'string') ? meta.search_string_to_issue : '';

    // ====================================================================
    // STEP 1 (UNCONDITIONAL): issue the membership search so the live
    // Workflowy main pane SURFACES the slice. This is Apply-slice live-GUI
    // SETUP, NOT watcher work, so it must run regardless of whether there
    // are any Tier-2 expand/collapse ops to fire.
    //
    // BUG FIX (Dan, July 2026): this WF.search call previously sat AFTER the
    // `if (!expandIds.length && !collapseIds.length) return;` early-return,
    // so a PLAIN membership slice (no --expand/--suppress/--deprecated nodes
    // => both op lists empty) bailed BEFORE issuing the search, leaving the
    // main pane untouched on Apply. Issuing the search here (decoupled from
    // op-watching) fixes that: the GUI always shows the slice on Apply; the
    // observer machinery below is the only thing gated on having ops.
    // ====================================================================
    let installQuery = null;
    if (!searchString) {
      // Without a search string we cannot make the GUI show the slice; the
      // modal above is already correct, so just skip live-GUI sync. This is the
      // DELIBERATELY-UNMOORED path (raw dump / descend_policy / too-many-
      // variants / lightning): displaySliceInDock has already surfaced the
      // yellow bar for the slice cases the user might expect to sync, so this
      // is a clean, expected skip -- not a silent failure.
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Active slice watcher: no search_string_to_issue; skipping live-GUI sync (unmoored render).`);
      return;
    }
    if (typeof WF === 'undefined' || !WF || typeof WF.search !== 'function') {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Active slice watcher: WF.search unavailable; skipping live-GUI sync.`);
      return;
    }
    try {
      WF.search(searchString);
      installQuery = (typeof WF.currentSearchQuery === 'function') ? WF.currentSearchQuery() : searchString;
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Active slice watcher: WF.search threw:`, e);
      return;
    }

    // STEP 2: with the slice now surfaced in the GUI, decide whether to ARM
    // the deferred-on-scroll watcher. A slice with NO expand/collapse ops
    // (e.g. all members already at the right shape -- the common plain
    // membership slice) needs the search issued (done above) but NO watcher:
    // there is nothing to fire as the user scrolls. Return cleanly here.
    if (!expandIds.length && !collapseIds.length) { return; }

    // gated_by normalized to a Map<collapseUuid, Set<expandUuid>>.
    const gatedBy = new Map();
    collapseIds.forEach((cid) => {
      const list = Array.isArray(gatedByRaw[cid]) ? gatedByRaw[cid].map(String) : [];
      gatedBy.set(cid, new Set(list));
    });

    const pendingExpand = new Set(expandIds);
    const pendingCollapse = new Set(collapseIds);
    const firedExpand = new Set();   // expansions already executed (gate keys).
    let torn = false;
    let __initialSweepTimer = null;  // (vestigial; always null) cleared in teardown.

    // DORMANT-UNTIL-SYNC (Dan, July 2026). After Apply the watcher is ARMED but
    // DORMANT: WF.search is issued so the main pane shows the slice, and the
    // plan + observers are captured, but NOTHING fires and NO countdown runs
    // until the user clicks the explicit ⟳ Sync view button. `syncStarted` is
    // the gate: scan() is a no-op while it is false, so the MutationObserver
    // and the scroll/visibility triggers all stay inert until Sync. This is the
    // literal realization of "nothing happens in the main view until I click
    // Sync." startSync() flips it true, starts the countdown + timeout, and
    // runs the first scan; thereafter the observers fire the rest as rows
    // materialize.
    let syncStarted = false;
    let startedAt = null;            // set at startSync (NOT at arm).
    let expireTimer = null;          // started at startSync (NOT at arm).
    // Timeout (clamped [5, 600]s; default 30).
    let timeoutS = 30;
    try {
      const raw = Number(extensionSettings.slice_watcher_timeout_seconds);
      if (Number.isFinite(raw)) timeoutS = Math.max(5, Math.min(600, Math.round(raw)));
    } catch (e) { /* default */ }

    function remaining() { return pendingExpand.size + pendingCollapse.size; }

    function updateStatus() {
      const n = remaining();
      try {
        if (!syncStarted) {
          // DORMANT: armed after Apply, but waiting for the user to click Sync
          // view. The countdown has NOT started; nothing has fired in the main
          // pane. Tell the user the control to press.
          if (n > 0) {
            showSliceSyncStatus(`Slice ready -- click ⟳ Sync view to shape the live Workflowy pane (${n} op${n === 1 ? '' : 's'} pending). The modal above is already correct.`, { flashing: false });
          } else {
            hideSliceSyncStatus();
          }
          return;
        }
        // SYNC STARTED: countdown from startedAt.
        const elapsed = (((typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now()) - startedAt) / 1000;
        const left = Math.max(0, Math.ceil(timeoutS - elapsed));
        // Flashing GUI-sync countdown -- scoped to the LIVE GUI, NOT the modal
        // (which is already correct). Distinct from the Refresh/scroll-to-bottom
        // MODAL-completeness warning (do not conflate).
        if (n > 0 && left > 0) {
          showSliceSyncStatus(`Syncing GUI -- scroll down within ${left}s to settle the rest (the modal above is already correct). Pending slice ops: ${n} remaining.`, { flashing: true });
        } else {
          hideSliceSyncStatus();
        }
      } catch (e) { /* status is best-effort */ }
    }

    // NOTE (symptom #6 root cause, Dan, July 2026): the watcher originally
    // gated every fire on isRendered(uuid) -- the row had to be MATERIALIZED in
    // the virtualized DOM before the op fired. That model was inherited from
    // the collapse-on-scroll probe, where the trigger WAS "row scrolled into
    // view." It is WRONG for shaping the slice: WF.expandItem / WF.collapseItem
    // operate on the WORKFLOWY MODEL by UUID and do NOT require the row to be
    // in the DOM (verified live: WF.getItemById(id) + WF.expandItem(item)
    // flips isExpanded false->true and the child becomes visible, even under
    // an active slice search and even for offscreen rows). The isRendered gate
    // therefore (a) needlessly DEFERRED every op until a scroll/mutation
    // happened to materialize the row -- on a small/quiet tree that never
    // happened, so ops sat pending until timeout (the reported symptom), and
    // (b) produced the long 'SKIP (not rendered)' retry-spam. FIX: fire by
    // model (WF.getItemById) with NO render gate. The expand-first ordering +
    // the gated-collapse rule (firedExpand) still hold; they are model-level
    // invariants, independent of DOM visibility. (isRendered + its
    // WF.getItemDOMElement probe -- now removed/deprecated in WF anyway -- are
    // GONE; the watcher no longer touches the DOM to decide when to fire.)

    // DOM-PRESENCE PREDICATE (Dan, July 2026). The single, empirically-
    // validated, synchronous truth for 'is this node operable right now?'.
    // Workflowy REMOVES a node's row element from the DOM whenever the node is
    // out of view -- confirmed by live probe for BOTH a manually-collapsed
    // ancestor AND a search-excluded node (querySelector_found:false, while the
    // model still resolves). So a present `div[projectid="<uuid>"]` element
    // means the row is genuinely rendered + operable (a model expand/collapse
    // will durably stick); absent means it is not yet materialized (leave the
    // op pending for the scroll/MutationObserver trigger). No offsetParent /
    // visibility check is needed: there is no 'in DOM but hidden' state for an
    // out-of-view row -- it is simply gone.
    function isRowMaterialized(uuid) {
      try { return !!document.querySelector(`div[projectid="${uuid}"]`); } catch (e) { return false; }
    }

    function fireExpand(uuid) {
      if (torn || !pendingExpand.has(uuid)) { return; }
      const _present = isRowMaterialized(uuid);
      let _it = null; try { _it = WF.getItemById(uuid); } catch (e) {}
      let _exp = null; try { _exp = (_it && typeof _it.isExpanded === 'function') ? _it.isExpanded() : null; } catch (e) {}
      // (f) DOM-PRESENCE GATE (Dan, July 2026 -- the deterministic fix). Fire an
      // expand ONLY when this node's row is CURRENTLY MATERIALIZED in the
      // Workflowy DOM. Empirically established (two live probes: parent-collapse
      // AND search-hidden) that a node's `div[projectid="<uuid>"]` element is
      // REMOVED from the DOM whenever the node is out of view -- so DOM presence
      // is a single, method-independent, SYNCHRONOUS truth for 'is this node
      // operable right now?'. A model-level WF.expandItem on an OFF-SCREEN node
      // does NOT durably stick (Workflowy re-asserts collapsed state when it
      // later materializes that row), which is why we must gate on presence.
      // When the row is NOT present we LEAVE the target PENDING (do NOT delete)
      // so the MutationObserver/scroll trigger fires it the moment it
      // materializes. This replaces the old blind model-fire + the bounded
      // initial-settle timer with an event-driven, heuristic-free rule.
      if (!isRowMaterialized(uuid)) { return; }        // not in view yet -> stay pending.
      let item = null;
      try { item = WF.getItemById(uuid); } catch (e) { pendingExpand.delete(uuid); return; }
      if (!item) { pendingExpand.delete(uuid); return; }   // genuinely gone from the model.
      // Expansion is additive + always safe to fire (Change 2 guarantees no
      // expansion sits under a contraction). Recursive open so the whole
      // region surfaces; the cascade re-scan in scan() then catches any newly-
      // revealed pending targets (dynamic pending set). The row is present
      // (gate above), so the model op STICKS.
      try { expandSubtreeSafeById(uuid, Object.assign({}, DEFAULT_NEXUS_EXPAND_OPTIONS, { log: false })); } catch (e) { }
      let _expAfter = null; try { _expAfter = (item && typeof item.isExpanded === 'function') ? item.isExpanded() : null; } catch (e) {}
      pendingExpand.delete(uuid);
      firedExpand.add(uuid);                    // (e) fire-once; unlocks gates.
    }

    function collapseGatesSatisfied(uuid) {
      const gates = gatedBy.get(uuid);
      if (!gates || gates.size === 0) return true;   // ungated -> fire freely.
      for (const g of gates) { if (!firedExpand.has(g)) return false; }
      return true;                                   // every gate expansion fired.
    }

    function fireCollapse(uuid) {
      if (torn || !pendingCollapse.has(uuid)) { return; }
      const _cpresent = isRowMaterialized(uuid);
      const _gates = collapseGatesSatisfied(uuid);
      let _cit = null; try { _cit = WF.getItemById(uuid); } catch (e) {}
      let _cexp = null; try { _cexp = (_cit && typeof _cit.isExpanded === 'function') ? _cit.isExpanded() : null; } catch (e) {}
      // GATING (the asymmetric-merge requirement): a nested collapse must not
      // fire while it still has an un-fired expansion ancestor (else it would
      // collapse a region the expansion is about to re-open). This is a MODEL-
      // level invariant via firedExpand -- independent of DOM visibility.
      if (!collapseGatesSatisfied(uuid)) return;     // stay pending; re-checked next pass.
      // (f) DOM-PRESENCE GATE (same rule as fireExpand): only collapse a node
      // whose row is CURRENTLY MATERIALIZED. If it is not in the DOM it is
      // either (i) already hidden because its gating expansion's region has not
      // surfaced it / an ancestor is collapsed -> nothing to do anyway, or
      // (ii) just below the fold -> the scroll trigger will fire it when it
      // materializes. Either way LEAVE it PENDING (do NOT delete). This keeps
      // the collapse from acting on an off-screen node where the op may not
      // durably stick, exactly mirroring the expand gate.
      if (!isRowMaterialized(uuid)) { return; }        // not in view yet -> stay pending.
      let item = null;
      try { item = WF.getItemById(uuid); } catch (e) { pendingCollapse.delete(uuid); return; }
      if (!item) { pendingCollapse.delete(uuid); return; }   // genuinely gone from the model.
      // Row is present (gate above), so the model op STICKS.
      // (g) only collapse if currently expanded (no-op guard).
      try {
        if (typeof item.isExpanded === 'function' && item.isExpanded() === true) {
          const _ok = collapseSubtreeRootById(uuid);
          let _cexpAfter = null; try { _cexpAfter = (typeof item.isExpanded === 'function') ? item.isExpanded() : null; } catch (e) {}
        } else {
        }
      } catch (e) { }
      pendingCollapse.delete(uuid);            // (e) fire-once.
    }

    function afterFire() {
      updateStatus();
      if (remaining() === 0) {
        try { hideSliceSyncStatus(); } catch (e) { /* ignore */ }
        try { showDockToast('Live Workflowy GUI synced to the applied slice.', 4000); } catch (e) { /* ignore */ }
        teardown('all-fired');
      }
    }

    function scan(reason) {
      if (torn) { return; }
      // DORMANT-UNTIL-SYNC gate: do nothing to the live pane until the user has
      // clicked Sync view (startSync sets syncStarted). This is what keeps Apply
      // from auto-firing ops -- the initial pass, MutationObserver, scroll, and
      // visibility triggers all reach here and bail until Sync.
      if (!syncStarted) { return; }
      // (a) query-bound self-destruct.
      let nowQ = installQuery;
      try { nowQ = (typeof WF.currentSearchQuery === 'function') ? WF.currentSearchQuery() : installQuery; } catch (e) { /* keep */ }
      if (nowQ !== installQuery) { teardown('query-changed'); return; }
      // (b) tab-bound: don't mutate a backgrounded tab.
      if (typeof document !== 'undefined' && document.visibilityState && document.visibilityState !== 'visible') { return; }

      // EXPAND FIRST (so gates unlock), then COLLAPSE. Expand-cascade: expanding
      // can materialize new pending targets, so we loop until a full pass fires
      // nothing new (bounded by the finite pending set).
      let progressed = true;
      let guard = 0;
      while (progressed && !torn && guard < 64) {
        progressed = false;
        guard += 1;
        const beforeE = pendingExpand.size;
        for (const uuid of Array.from(pendingExpand)) fireExpand(uuid);
        if (pendingExpand.size !== beforeE) progressed = true;  // cascade may reveal more.
      }
      // Collapses: gated ones only fire once their expansion ancestors are in
      // firedExpand (which the loop above just populated).
      for (const uuid of Array.from(pendingCollapse)) fireCollapse(uuid);

      if (reason !== 'rAF-tick') updateStatus();
      if (remaining() === 0) afterFire();
    }

    // rAF-coalesce the MutationObserver to stay flash-free on fast scroll.
    let rafPending = false;
    function scheduleScan(reason) {
      if (rafPending || torn) return;
      rafPending = true;
      const run = () => { rafPending = false; scan(reason); };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run); else setTimeout(run, 16);
    }

    const mo = new MutationObserver(() => scheduleScan('mutation'));
    try { mo.observe(document.body, { childList: true, subtree: true }); } catch (e) { /* ignore */ }

    const onScroll = () => scheduleScan('scroll');
    try { window.addEventListener('scroll', onScroll, true); } catch (e) { /* ignore */ }

    const onVisibility = () => scheduleScan('visibility');
    try { document.addEventListener('visibilitychange', onVisibility); } catch (e) { /* ignore */ }

    // (c) Disarm on user-intent keypresses ONLY AFTER Sync has started. While
    // dormant (after Apply, before the user clicks ⟳ Sync view), the watcher is
    // just a stored sync plan + surfaced search; the user may spend minutes
    // reading the modal, clicking rows, and using arrows/typing in the dock UI.
    // Those modal-navigation gestures must NOT destroy the pending sync plan.
    // Once Sync starts, however, Escape / Ctrl+Space / typing+arrows still mean
    // the user has taken over the live pane, so teardown remains correct.
    const onKeydown = (ev) => {
      if (torn || !syncStarted) return;
      const k = ev.key;
      if (k === 'Escape' || (ev.ctrlKey && (k === ' ' || k === 'Spacebar'))) { teardown('user-keypress'); return; }
      const navOrType = (k && k.length === 1) || k === 'ArrowUp' || k === 'ArrowDown' || k === 'ArrowLeft' || k === 'ArrowRight' || k === 'Enter' || k === 'Backspace' || k === 'Delete' || k === 'Tab';
      if (navOrType) teardown('user-keypress');
    };
    try { document.addEventListener('keydown', onKeydown, true); } catch (e) { /* ignore */ }

    // startSync(): the user clicked ⟳ Sync view. THIS is when the watcher comes
    // alive. It is idempotent (a second Sync click just re-runs scan, useful to
    // catch rows that have since scrolled into view). It (1) flips syncStarted
    // so scan() stops being a no-op; (2) starts the countdown + 30s expire
    // timer NOW (not at Apply), so the "scroll within Ns" window is measured
    // from the user's deliberate start; (3) runs the first gated scan, firing
    // every pending op whose row is materialized; the MutationObserver/scroll
    // triggers then fire the rest as the user scrolls.
    function startSync(reason) {
      if (torn) { return; }
      if (!syncStarted) {
        syncStarted = true;
        startedAt = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
        expireTimer = setTimeout(() => {
          try { hideSliceSyncStatus(); } catch (e) { /* ignore */ }
          if (remaining() > 0) {
            try { showDockToast(`GUI not fully synced (${remaining()} op(s) unfired) -- click Sync view again or scroll to finish. The modal above is correct.`, 6000); } catch (e) { /* ignore */ }
          }
          teardown('timeout');
        }, timeoutS * 1000);
      } else {
      }
      updateStatus();
      scan(reason || 'button');
    }

    function teardown(reason) {
      if (torn) return;
      torn = true;
      // Disarm reasons (query-changed / user-keypress / superseded) hide the
      // flashing countdown; the all-fired/timeout paths already hid it before
      // calling teardown, so this is idempotent.
      try { hideSliceSyncStatus(); } catch (e) { /* ignore */ }
      try { mo.disconnect(); } catch (e) { /* ignore */ }
      try { window.removeEventListener('scroll', onScroll, true); } catch (e) { /* ignore */ }
      try { document.removeEventListener('visibilitychange', onVisibility); } catch (e) { /* ignore */ }
      try { document.removeEventListener('keydown', onKeydown, true); } catch (e) { /* ignore */ }
      try { clearTimeout(expireTimer); } catch (e) { /* ignore */ }
      try { if (__initialSweepTimer) clearInterval(__initialSweepTimer); } catch (e) { /* ignore */ }
      __initialSweepTimer = null;
      if (__activeSliceWatcher && __activeSliceWatcher.__id === installQuery) __activeSliceWatcher = null;
      console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Active slice watcher torn down (${reason}); ${remaining()} op(s) left unfired.`);
    }

    // Expose `rescan` so the explicit 'Sync view' button can re-run the SAME
    // gated pass on demand (fire everything now-materialized; leave the rest
    // pending). Synchronous scan (not scheduleScan) so the button's effect is
    // immediate. No-op once torn down.
    // `startSync` is the Sync-view entry point (begin everything now). `rescan`
    // is kept as an alias so any caller using the old name still works; both
    // route through startSync (idempotent).
    function rescan(reason) { startSync(reason || 'button'); }
    __activeSliceWatcher = { teardown: teardown, startSync: startSync, rescan: rescan, __id: installQuery };

    // DORMANT after Apply: do NOT scan/fire here. We only paint the dormant
    // status ("click Sync view") -- the search has been issued so the main pane
    // shows the slice, but NO expand/collapse fires until the user clicks Sync
    // view (startSync). The MutationObserver/scroll/visibility triggers are
    // installed above but their scan() bails on the syncStarted gate until then.
    updateStatus();

    // INITIAL SETTLE SWEEP (Dan, July 2026 — symptom #6 fix).
    // WF.search(searchString) above re-renders the Workflowy main pane
    // ASYNCHRONOUSLY, so the single rAF scheduleScan('initial') can race the
    // search and find NOTHING materialized yet (isRendered=false for every
    // target). On a LARGE tree, Workflowy's post-search virtualization churn
    // (plus the user's reading-scroll) keeps emitting mutation/scroll events,
    // so scan() runs again and catches the now-rendered rows. But on a SMALL /
    // quiet tree there is no scroll and no further mutation, so scan() is never
    // re-invoked and already-visible expand/collapse targets sit PENDING until
    // the 30s timeout — exactly the reported symptom (ops never fire when their
    // nodes were already in view at arm time). Fix: re-run scan() a BOUNDED
    // number of times over the first ~2s so the targets fire as soon as the
    // search-rendered rows materialize, with NO dependence on a scroll/mutation
    // event. Self-terminating: stops the instant all ops fire (remaining()===0)
    // or the watcher tears down, and is cleared in teardown() on every exit
    // path. Every fire path is idempotent (pendingExpand/pendingCollapse
    // deletion), so the extra sweeps cannot double-fire. ~12 sweeps × 160ms ≈
    // 2s, well under the 30s timeout. (The one-shot F8 path executeF8Expansion
    // Plan fires everything immediately and is NOT deferred/scroll-driven, so
    // it does not have — and does not need — this sweep.)
    // (NO bounded initial-settle timer anymore -- heuristic removed, Dan July
    // 2026. The scan('initial') above fires whatever WF.search has ALREADY
    // materialized in this synchronous turn; anything not yet in view waits for
    // the explicit 'Sync view' button or a scroll/MutationObserver materialize
    // event. __initialSweepTimer stays null so the teardown clearInterval is a
    // harmless no-op.)
    __initialSweepTimer = null;

    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Active slice watcher armed: ${pendingExpand.size} expand + ${pendingCollapse.size} collapse op(s), ${timeoutS}s timeout.`);
  }

  // The server-authoritative render_scope the LAST successful cache-projected
  // render echoed (Option Y). null until a slice/root render has landed. This
  // is the single normalized ground-truth object for what is CURRENTLY shown:
  // adoptRenderScope writes it; the footer composes its status string FROM its
  // normalized structured fields (kind/group/root/sort/since/headings -- there
  // is no pre-baked display_label). Scope
  // IDENTITY (group_id/root_uuid) also mirrors into dockedSliceContext (the
  // re-render's scope handle) and the view params mirror into the per-tab
  // render state (dockedModalRenderState via setTabModalState), so every
  // existing reader keeps working unchanged -- adoptRenderScope is the ONE
  // fan-out point.
  let dockedRenderScope = null;

  // @beacon[
  //   id=slice-groups@adopt-render-scope,
  //   role=function adoptRenderScope(scope),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=THE single client-side fan-out for a server-echoed render_scope (Option Y, Dan's 'server is the one choke point' model). Called by displaySliceInDock on EVERY successful cache-projected render, regardless of which SURFACE triggered it (a Reader control -> usually a no-op adopt of the client's own values; an MCP glimpse(push_to_modal=true) call -> a real update that repaints the Reader chrome). It (1) stores the whole scope in dockedRenderScope (footer display source), (2) mirrors scope IDENTITY into dockedSliceContext (the re-render/per-row scope handle: group_id + root_uuid), and (3) mirrors the VIEW params (sort_by/sort_direction/since/headings_only) into the per-tab render state via setTabModalState so the Reader's View popover and chips repaint to match. Adoption is fail-closed for invalid server-echo `since`: the scope is decoded before any state mutation, and a malformed/string wire value surfaces through the yellow bar and aborts adoption, preserving last-known-good state. Otherwise the since field's existing draft guard (refreshSinceHeadingsUi skips overwriting sinceInput while it is focused) is preserved so a reply landing mid-type never stomps the user's keystrokes. Pure UI/state fan-out; no I/O, no server round-trip.,
  // ]
  function adoptRenderScope(scope) {
    if (!scope || typeof scope !== 'object') return;
    let _adoptSince;
    let _adoptSpec;
    try {
      _adoptSince = requireSinceFromWire(scope.since, 'adoptRenderScope');
      _adoptSpec = normalizeRenderScopeToSpec(scope);
    } catch (e) {
      surfaceSinceAdoptionError(e, 'adoptRenderScope');
      return;
    }
    dockedRenderScope = scope;

    // (2) Scope IDENTITY -> dockedSliceContext (the re-render + per-row handle).
    // dockedSliceContext now holds EXACTLY ONE field: render_spec, the whole
    // normalized RenderProjectionSpec the server just rendered (kind /
    // root_uuid / group_id / group_name / opaque lightning selection /
    // match_scope / descend_policy / sort / since / headings / content_format /
    // tree_mode). It is the SOLE scope handle every re-projection reads --
    // Refresh (refreshDockedMarkdownPanel) and per-row (requestSliceRowRender)
    // hand it straight to requestSliceModalRender/requestSliceRowRender, which
    // unpack it. This is the completed unification: NO scattered scalar mirrors
    // (group_id / root_uuid / lightning / match_scope) sit beside it anymore --
    // those were removed in Phase D once every reader (incl. the Lightning Rod
    // root resolver + the footer display) was migrated to read render_spec /
    // dockedRenderScope. The opaque lightning `selection` is preserved verbatim
    // INSIDE render_spec.lightning by normalizeRenderScopeToSpec (the client
    // never interprets it for routing -- the server routes by selection.mode).
    // normalizeRenderScopeToSpec is a sibling top-level function that never
    // returns null for an object scope, so render_spec is always a real spec
    // here (the guard above already rejected a non-object scope).
    dockedSliceContext = {
      render_spec: _adoptSpec,
    };

    // (3) VIEW params -> per-tab render state (dockedModalRenderState). We
    // record what the server ACTUALLY rendered with, so the ribbon reflects
    // ground truth. An absent/invalid field leaves that key unchanged
    // (undefined is skipped by setTabModalState). `since`: an explicit empty
    // string clears the override (null); a non-empty token records it.
    const _stMode = (scope.sort_by === 'created' || scope.sort_by === 'modified')
      ? scope.sort_by : (scope.sort_by === 'none' ? 'none' : undefined);
    const _stDir = (scope.sort_direction === 'asc' || scope.sort_direction === 'desc')
      ? scope.sort_direction : undefined;
    // `since` echoed back from the server is object-or-null wire shape.
    const _stSince = _adoptSince;
    const _stHeadings = (typeof scope.headings_only === 'boolean') ? scope.headings_only : undefined;
    const _patch = {};
    if (_stMode !== undefined) _patch.sort_by = _stMode;
    if (_stDir !== undefined) _patch.sort_dir = _stDir;
    if (_stSince !== undefined) _patch.since = _stSince;
    if (_stHeadings !== undefined) _patch.headings_only = _stHeadings;
    if (Object.keys(_patch).length) setTabModalState(_patch);

    // Repaint every consumer from the now-current state. The since field's
    // own draft guard lives inside refreshSinceHeadingsUi (activeElement !==
    // sinceInput), so a mid-type user is never stomped.
    try { if (typeof dockedSortWidgetRefresh === 'function') dockedSortWidgetRefresh(); } catch (e) { /* ignore */ }
    try { if (typeof dockedSinceHeadingsRefresh === 'function') dockedSinceHeadingsRefresh(); } catch (e) { /* ignore */ }
    try { if (typeof dockedStatusFooterRefresh === 'function') dockedStatusFooterRefresh(); } catch (e) { /* ignore */ }
  }

  // (synthesizeRenderScopeFromMeta REMOVED, Aug 2026 -- the (B) opaque-selection
  // refactor's NO-LEGACY-MIRRORS cleanup.) The server now ALWAYS emits
  // render_scope on every cache-projected render reply / push ack, so the
  // legacy synth path was dead detritus -- and worse, it never carried the
  // opaque lightning `selection`, so it could only ever fabricate a WRONG scope
  // for a Lightning Rod render. The single call site (in displaySliceInDock)
  // now adopts meta.render_scope verbatim, or nothing (a benign ribbon no-op)
  // if it is somehow absent; it never fabricates.

  // @beacon[
  //   id=lightning-rod@display-scoped-dom-capture-in-dock,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=SCOPED LIGHTNING ROD (ap:LRSCOPE) EPHEMERAL display path — the destination of the crack-closer branch in displaySliceInDock for a kind='dom_capture' render_scope. It does NOT adoptRenderScope / normalizeRenderScopeToSpec / set dockedSliceContext.render_spec (that is exactly the launder the crack-closer prevents). Instead it RE-PINS the server-filtered forest as the dock's FROZEN-DOM-SINGLE captured tree (dockedRenderSource='dom', dockedFrozen=true, dockedFrozenSingleActive=true, dockedFrozenSingleTree/Rows set from meta.filtered_forest/rows), so EVERY downstream operation (per-row single render, sort/since via refreshFrozenDomAfterViewChange, frozenDomCapturedTree, resolveLightningRodRootUuid's DOM branch) is handled by the EXISTING frozen-DOM machinery with NO new per-consumer branching. This is the Lightning-within-Lightning wholesale forest replacement: the next Scoped run filters THIS pinned forest. Paints row 0's markdown immediately (raw_text for a gather outline, else marked); suppresses the scroll warning (complete by construction). Ephemeral by construction — nothing durable is stored, so it can never be Refreshed/re-projected as a cache scope.,
  // ]
  function displayScopedDomCaptureInDock(markdown, meta) {
    const md = (typeof markdown === 'string') ? markdown : '';
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    panel.style.display = 'flex';
    persistMdPreviewSetting('md_preview_dock_hidden', false);

    const _scope = (meta && typeof meta.render_scope === 'object') ? meta.render_scope : {};
    let _scopeSince;
    try { _scopeSince = requireSinceFromWire(_scope.since, 'displayScopedDomCaptureInDock'); }
    catch (e) { surfaceSinceAdoptionError(e, 'displayScopedDomCaptureInDock'); return; }
    const _rows = (meta && Array.isArray(meta.rows)) ? meta.rows : [];
    const _forest = (meta && Array.isArray(meta.filtered_forest)) ? meta.filtered_forest : [];
    // SINGLE-REAL-ROOT INVARIANT (ap:LRHAND2 CORRECTION #1, hardened) — the
    // client mirror of the server-side assert. Every root in this application
    // is EXACTLY ONE real, non-empty UUID; a modal artifact is only ever
    // entered by clicking one real node (Workflowy's phantom 'home' is not a
    // node and is not clickable). So the pinned captured tree is:
    //   * 0 roots            -> a VALID empty match: _capturedTree stays null;
    //                           we paint an explicit 'no matches' empty view.
    //   * exactly 1 real root -> the only valid tree; passes through.
    //   * >1 roots OR an empty-id root -> IMPOSSIBLE by construction; it can
    //                           only mean an upstream bug -> THROW LOUDLY.
    // We must NEVER manufacture the phantom-empty-id 'home' container (the old
    // soft-wrap did exactly that and failed SILENTLY). Empty-UUID-as-home is a
    // deliberate v1 non-goal at EVERY layer, client included.
    let _capturedTree = null;
    if (_forest.length > 1) {
      throw new Error(
        'Scoped Lightning Rod returned a multi-root forest (' + _forest.length
        + ' roots) — impossible by construction (a modal artifact is always '
        + 'single-rooted). This indicates an upstream bug.'
      );
    }
    if (_forest.length === 1) {
      const r = _forest[0];
      const _rid = String((r && (r.id || r.uuid)) || '').trim();
      if (!_rid) {
        throw new Error(
          "Scoped Lightning Rod returned a root with an empty UUID (the phantom "
          + "Workflowy 'home' node) — never a valid render root. Upstream bug."
        );
      }
      _capturedTree = { root: { id: _rid, name: r.name, note: r.note }, children: r.children || [] };
    }
    const _rootUuid = String((_scope && _scope.root_uuid) || (meta && meta.root_uuid) || '');

    // EPHEMERAL PROVENANCE (the whole point): DOM source + frozen, so this is
    // a frozen DOM view whose tree happens to be server-filtered. We do NOT
    // set dockedSliceContext / dockedRenderScope to a durable spec -- a
    // dom_capture is not re-projectable from the cache. dockedRootUuid stays
    // null (the frozen-DOM-single path reads dockedFrozenSingleRootUuid).
    dockedRootUuid = null;
    dockedSelectedIndex = -1;
    dockedFrozen = true;
    dockedFrozenRenderCache = null;
    dockedRenderSource = 'dom';
    // Clear any durable slice context so no stale spec lingers to be re-applied.
    dockedSliceContext = null;
    dockedRenderScope = _scope;   // footer/ribbon display only (never a spec)
    dockedSliceRenderMode = null;
    dockedSliceSnapshot = null;

    // FROZEN-DOM-SINGLE: pin the filtered forest as the captured tree so row
    // clicks / sort / since all render from IT (never the live DOM).
    dockedFrozenSingleActive = !!_capturedTree;
    dockedFrozenSingleTree = _capturedTree;
    dockedFrozenSingleRootUuid = _rootUuid;
    dockedFrozenSingleRows = _rows.length ? _rows : null;
    dockedServerSnapshotTree = null;
    dockedServerSnapshotRootUuid = '';

    // CONTENT FORMAT: obey the server (a gather outline is raw_text).
    dockedRenderContentFormat = (_scope && _scope.content_format === 'raw_text')
      ? 'raw_text' : 'markdown';

    // Repaint the ribbon widgets from the scope's view knobs (sort/since/
    // headings) WITHOUT going through adoptRenderScope's durable-spec store.
    try {
      const _patch = {};
      if (_scope.sort_by === 'created' || _scope.sort_by === 'modified') _patch.sort_by = _scope.sort_by;
      else if (_scope.sort_by === 'none') _patch.sort_by = 'none';
      if (_scope.sort_direction === 'asc' || _scope.sort_direction === 'desc') _patch.sort_dir = _scope.sort_direction;
      _patch.since = _scopeSince;
      if (typeof _scope.headings_only === 'boolean') _patch.headings_only = _scope.headings_only;
      if (Object.keys(_patch).length && typeof setTabModalState === 'function') setTabModalState(_patch);
    } catch (e) { /* ignore */ }

    try { if (typeof applyFreezeUi === 'function') applyFreezeUi(); } catch (e) { /* ignore */ }

    // Top-half list from the server rows (each carrying the identity triple).
    dockedListRows = _rows.map((sr) => ({
      uuid: String(sr.uuid || ''),
      depth: (typeof sr.depth === 'number') ? sr.depth : 0,
      text: (sr.name != null ? String(sr.name) : ''),
      el: null,
      kind: 'none',
      collapsed: false,
      // TIMELINE/HOVER (Feature 1+2): node's own created/modified epoch-secs
      // (null here unless the dom-capture rows path is later fed the cache).
      created: (typeof sr.created === 'number') ? sr.created : null,
      modified: (typeof sr.modified === 'number') ? sr.modified : null,
      ancestor_path: Array.isArray(sr.ancestor_path) ? sr.ancestor_path : [],
      occurrence: (function () { try { return parseInt(sr.occurrence, 10) || 0; } catch (e) { return 0; } })(),
    }));
    try { renderDockedList(); } catch (e) { /* ignore */ }

    // NOTE (gather): a Scoped gather now arrives with a single synthetic
    // scope-root row (the server emits it, mirroring the Global ⚡ Gather
    // cell), so the top-half list shows the gathered scope root instead of a
    // confusing blank pane. No special-casing needed here -- it flows through
    // the normal _rows mapping above like any other row set.

    // A dom_capture render is complete by construction (the captured tree is
    // self-contained) -> suppress the scroll warning. BUT when this Scoped run
    // was fired over an APPLIED SLICE (meta.wasSlice), paint the YELLOW BAR
    // (not just the toast): running a Lightning Rod on a slice COLLAPSED the
    // durable slice into an ephemeral frozen view that will NOT pick up
    // Workflowy edits on Refresh -- the user must re-Apply the slice to return
    // to the durable curate-and-refresh loop. A plain frozen-DOM Scoped needs
    // no bar (there was no durable slice to collapse). (ap:LRHAND3 REMAINS 2.)
    var _wasSlice = !!(meta && meta.wasSlice);
    if (dockedWarnEl) {
      if (_wasSlice) {
        dockedWarnEl.textContent = '\u26A0 You ran a Lightning Rod on an applied '
          + 'slice. This collapsed the slice into a frozen in-memory view of the '
          + 'results \u2014 it will NOT pick up Workflowy edits on \u21BB Refresh. '
          + 'Re-apply the slice to curate-and-refresh.';
        dockedWarnEl.style.display = 'block';
      } else {
        dockedWarnEl.style.display = 'none';
        dockedWarnEl.textContent = '';
      }
    }

    // Paint row 0 (the full filtered document) immediately.
    if (dockedRenderEl) {
      dockedRenderEl.innerHTML = (dockedRenderContentFormat === 'raw_text')
        ? composedContentToHtml(md, 'raw_text')
        : composedMarkdownToHtml(md || '_(no matches in this view)_');
      dockedRenderEl.scrollTop = 0;
    }
    dockedPaneHasGoodContent = !!md;
    setDockedRenderedSource(md);
    if (dockedListRows.length) {
      try { setDockedSelection(0, false); } catch (e) { /* ignore */ }
    }

    const _sel = (_scope && _scope.selection && _scope.selection.mode) ? String(_scope.selection.mode) : 'scoped';
    const _n = (meta && typeof meta.node_count === 'number') ? meta.node_count : null;
    try {
      showDockToast(
        `⚡ Scoped Lightning Rod (${_sel}) — filtered the current view`
        + (_n != null ? ` to ${_n} node${_n === 1 ? '' : 's'}` : '')
        + '. This is an ephemeral view of the frozen tree (not a re-applyable slice).'
      );
    } catch (e) { /* ignore */ }
    // NO installActiveSliceWatcher: a dom_capture is unmoored (no membership
    // search to shape the live pane), exactly like a Lightning Rod render.
  }

  // Paint a server-rendered slice Markdown STRING into the docked panel as a
  // standalone, FROZEN document. We reuse the freeze machinery so the live
  // DOM-driven selection/refresh path does not immediately overwrite the
  // cache-sourced render: the slice is a self-contained pseudo-document, not a
  // view of the currently-expanded tree. Because the render is cache-sourced
  // (complete by construction), the scroll-to-bottom warning is SUPPRESSED.
  // @beacon[
  //   id=slice-groups@display-slice-in-dock,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Display an Apply-slice server render in the dock as a standalone, cache-sourced, inherently-FROZEN document. Sets render PROVENANCE to 'slice' (+ dockedSliceContext={group_id,group_name} so a SLICE-mode Refresh re-applies the same slice), force-FREEZES (dockedRootUuid stays null -- a slice is NOT a DOM view, so live Workflowy clicks must not re-walk it), and POPULATES the top-half tree-view from the server's ordered rows (each carrying the (uuid, ancestor_path, occurrence) identity triple) instead of blanking it. Records the slice render mode -- 'snapshot' (server pre-rendered every row's option-Y view, kept in dockedSliceSnapshot keyed by sliceRowKey -> instant row clicks) or 'single' (large slice -> requestSliceRowRender on demand). Paints the full-document markdown (row 0's view) immediately, selects row 0 without re-rendering, and SUPPRESSES the scroll warning (cache_sourced; wired through selectionProvablyComplete). Sets dockedPaneHasGoodContent + the rendered source for char-count/Copy-MD.,
  // ]
  function displaySliceInDock(markdown, meta) {
    // ═══════════════════════════════════════════════════════════════════════
    // G1 — SHARED RENDER-GENERATION GUARD (the ONE supersession clock).
    // ═══════════════════════════════════════════════════════════════════════
    // The slice/push paint path is a first-class participant in the SAME
    // monotonic dockedRenderGeneration counter the DOM-render path already
    // rides (prepareDockedServerRender / renderDockedMarkdownForSelection).
    // This is the ONE central VALIDATE site for every slice paint: the human
    // APPLY button, the slice Refresh, and the agent/server push all funnel
    // their actual paint through here.
    //
    // CLAIM-ON-INTENT / VALIDATE-BEFORE-PAINT (Dan-approved centralization):
    //   * meta.renderGeneration PRESENT  -> this render was CLAIMED at intent
    //     time by an async caller (the push receiver ++'d the counter BEFORE
    //     its ~minute-long detached render). If a NEWER intent has since
    //     claimed the counter, THIS render is superseded: drop it SILENTLY and
    //     return BEFORE painting or arming the watcher. Watcher-disarm falls
    //     out for free -- a superseded push can never reach
    //     installActiveSliceWatcher, so it cannot arm a stale watcher over the
    //     newer render (the single __activeSliceWatcher global already tears
    //     down the prior watcher on each successful install).
    //   * meta.renderGeneration ABSENT   -> a SYNCHRONOUS caller (older path /
    //     a caller that did not claim). Claim a fresh generation right here so
    //     this paint becomes the current one, then proceed. This keeps every
    //     synchronous caller correct with no per-call-site ++ sprinkling.
    // Most-recent-intent-wins, exactly like the DOM path.
    const _incomingGen = (meta && typeof meta.renderGeneration === 'number')
      ? meta.renderGeneration : null;
    if (_incomingGen != null) {
      if (_incomingGen !== dockedRenderGeneration) {
        // Superseded by a newer render intent -> drop silently. No paint, no
        // watcher, no state mutation.
        return;
      }
    } else {
      // Synchronous caller: claim NOW so this becomes the current generation.
      dockedRenderGeneration++;
    }

    // ★ THE CRACK-CLOSER (ap:LRSCOPE) — ARTIFACT-PROVENANCE CHOKE POINT.
    // displaySliceInDock is the DURABLE-cache painter: it sets
    // dockedRenderSource='slice' and adoptRenderScope()s meta.render_scope,
    // which normalizeRenderScopeToSpec()s it into a DURABLE
    // dockedSliceContext.render_spec. An EPHEMERAL 'dom_capture' scope
    // (a Scoped Lightning Rod over a frozen DOM view) carries a root_uuid but
    // no group_id/lightning-as-durable, so normalizeRenderScopeToSpec would
    // MISCLASSIFY it as raw_root -- laundering an ephemeral DOM-derived result
    // into a durable cache spec (Refresh/per-row would then re-project the
    // WRONG thing from the cache). So we branch ONCE, HERE, on the artifact's
    // OWN declared provenance (mirroring the server's modal_payload_kind tagged
    // union): a dom_capture render is routed to the EPHEMERAL display path and
    // NEVER touches normalizeRenderScopeToSpec / dockedSliceContext. This is
    // the single centralized provenance adapter the spec mandates -- do NOT
    // scatter `if (kind==='dom_capture')` across the other consumers; they all
    // read the durable-vs-ephemeral answer from the state this one branch sets.
    const _rscope = (meta && typeof meta.render_scope === 'object') ? meta.render_scope : null;
    if (_rscope && String(_rscope.kind || '') === 'dom_capture') {
      displayScopedDomCaptureInDock(markdown, meta);
      return;
    }

    const md = (typeof markdown === 'string') ? markdown : '';
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    panel.style.display = 'flex';
    persistMdPreviewSetting('md_preview_dock_hidden', false);

    // A slice render is a standalone, cache-sourced, inherently-FROZEN
    // document. FREEZE so the normal DOM-selection path
    // (showDockedMarkdownPanel / outside node focus) does not re-root and
    // overwrite it. dockedRootUuid stays null: a slice is NOT a DOM view, so a
    // Workflowy bullet click must not re-walk it; Refresh re-applies the slice
    // by provenance instead (see refreshDockedMarkdownPanel).
    dockedRootUuid = null;
    dockedSelectedIndex = -1;
    dockedFrozen = true;
    dockedFrozenRenderCache = null;
    // PROVENANCE: this is a cache-sourced slice render, not a DOM view. Record
    // SLICE mode + the group identity so a SLICE-mode Refresh can re-apply the
    // exact same slice (re-projected from the current nodes cache + the group's
    // live config + the dock's current sort). Apply on ANOTHER group simply
    // overwrites this context with the new group's. Cleared only on unfreeze /
    // full teardown (see the dockedRenderSource transition-discipline note).
    dockedRenderSource = 'slice';

    // CONTENT FORMAT (Dan, Aug 2026 — Lightning Rod). Read the SERVER's
    // decision on how to paint the ONE rendered string from the render_scope:
    // 'raw_text' (a Lightning Rod gather's tag outline) vs 'markdown' (every
    // node-tree render, incl. slice / raw dump / lightning render_tags|search).
    // The client NEVER guesses; it obeys this field. Default 'markdown' keeps
    // every existing (non-lightning) render byte-for-byte unchanged.
    const _scopeForFmt = (meta && meta.render_scope) ? meta.render_scope : null;
    dockedRenderContentFormat = (_scopeForFmt && _scopeForFmt.content_format === 'raw_text')
      ? 'raw_text' : 'markdown';

    // ADOPT THE SERVER-AUTHORITATIVE render_scope (Option Y, Dan's 'server is
    // the one choke point' model). This is the SINGLE fan-out: adoptRenderScope
    // stores dockedRenderScope, mirrors scope IDENTITY into dockedSliceContext
    // (the re-apply/per-row handle: group_id + root_uuid), mirrors the VIEW
    // params (sort/since/headings) into the per-tab render state, and repaints
    // the ribbon widgets + since field + status footer -- so the ribbon
    // reflects EXACTLY what the server rendered, regardless of whether this
    // render was triggered by a ribbon click (usually a no-op adopt) or an MCP
    // glimpse(push_to_modal=true) call (a real update). displaySliceInDock is
    // only reached AFTER a successful render, so we always adopt RENDERED (not
    // merely requested) ground truth.
    // NO LEGACY MIRRORS (Aug 2026, the (B) opaque-selection refactor). The
    // server ALWAYS emits render_scope now (every _handle_render_slice_modal
    // success reply + every _glimpse_push_slice_to_modal ack carry it, incl.
    // the opaque `selection` for a Lightning Rod render). So we adopt the
    // server's render_scope VERBATIM -- the single ground truth. We do NOT
    // fabricate a fallback: the deleted synthesizeRenderScopeFromMeta never
    // handled the lightning `selection`, so on a (hypothetical) render_scope-
    // less reply it would have produced a WRONG kind/selection. If render_scope
    // is ever genuinely absent (a stale mid-rollout server), adoptRenderScope
    // early-returns on the non-object and simply leaves the ribbon/footer
    // unchanged -- a benign no-op, NOT a fabricated scope. (GPT-5.5 caution 4:
    // delete the synth path since replies always include render_scope; do not
    // fail loud here because a missing scope only degrades the ribbon display,
    // never the render itself.)
    adoptRenderScope((meta && meta.render_scope) ? meta.render_scope : null);

    try { if (typeof applyFreezeUi === 'function') applyFreezeUi(); } catch (e) { /* ignore */ }

    // NAVIGABLE TREE-VIEW (Dan, July 2026): populate the top-half list from the
    // SERVER's ordered slice rows instead of blanking it. Each row carries the
    // (uuid, ancestor_path, occurrence) identity triple. We store the rows into
    // dockedListRows (so renderDockedList / setDockedSelection / keyboard nav
    // all work unchanged) plus dockedSliceRows (for the slice renderer), and
    // record the render mode + snapshot map. row.el stays null (no live DOM
    // backing -- the slice is cache-sourced); the slice branch of
    // renderDockedMarkdownForSelection never touches row.el.
    const sliceRows = (meta && Array.isArray(meta.rows)) ? meta.rows : [];
    dockedSliceRows = sliceRows;
    dockedSliceRenderMode = (meta && meta.render_mode === 'snapshot') ? 'snapshot' : 'single';
    dockedSliceSnapshot = null;
    if (dockedSliceRenderMode === 'snapshot' && meta && meta.renders && typeof meta.renders === 'object') {
      const m = new Map();
      Object.keys(meta.renders).forEach((k) => {
        const r = meta.renders[k] || {};
        // Carry leaf_count_from_row (Feature 1) into the snapshot so a
        // small-slice row click (instant lookup, no round trip) can paint the
        // ribbon 'last N' label exactly as the single-mode per-row reply does.
        m.set(k, {
          markdown: r.markdown || '',
          truncated: !!r.truncated,
          leaf_count_from_row: (typeof r.leaf_count_from_row === 'number') ? r.leaf_count_from_row : null,
        });
      });
      dockedSliceSnapshot = m;
    }
    // Map server rows into the dockedListRows shape (uuid/depth/text + the
    // triple fields + a kind for the icon). No el (cache-sourced).
    dockedListRows = sliceRows.map((sr) => ({
      uuid: String(sr.uuid || ''),
      depth: (typeof sr.depth === 'number') ? sr.depth : 0,
      text: (sr.name != null ? String(sr.name) : ''),
      el: null,
      kind: 'none',
      collapsed: false,
      // TIMELINE/HOVER (Feature 1+2): node's own created/modified epoch-secs
      // (server-joined from the cache in _build_modal_rows). Presentation-only.
      created: (typeof sr.created === 'number') ? sr.created : null,
      modified: (typeof sr.modified === 'number') ? sr.modified : null,
      ancestor_path: Array.isArray(sr.ancestor_path) ? sr.ancestor_path : [],
      occurrence: (function () { try { return parseInt(sr.occurrence, 10) || 0; } catch (e) { return 0; } })(),
    }));
    try { renderDockedList(); } catch (e) { /* ignore */ }

    // Suppress the scroll-to-bottom warning: a cache-sourced slice is complete
    // by construction (nothing is virtualized away). This is the third,
    // independent 'provably complete' reason alongside the freeze + following-
    // node proofs in updateDockedWarning/selectionProvablyComplete.
    //
    // EXCEPTION -- TOO-MANY-TAG-VARIANTS (middle-segment wildcard, Dan July
    // 2026): the RENDER is still complete + correct (membership was computed
    // server-side over the cache, independent of any search string), BUT the
    // live-Workflowy-GUI SYNC cannot happen: with the middle-segment wildcard,
    // expressing membership as a Workflowy search would need more deprecated-
    // variant negations than Workflowy's wildcard-less search can hold (see the
    // server cap in compile_slice_search_expression). The server therefore sent
    // search_too_many_variants=true and an EMPTY search_string_to_issue, so
    // installActiveSliceWatcher below will cleanly skip live-GUI sync. We
    // REPURPOSE the yellow bar (normally the scroll-to-bottom sync warning) to
    // say exactly that -- a real problem worthy of the bar (the live GUI will
    // NOT be shaped to the slice), distinct from the informational zombie-prune
    // toast. The modal document itself is fully correct and complete.
    // UNMOORED SIGNAL (Dan, Aug 2026 -- the live_gui_sync_supported unification).
    // The SERVER now emits ONE authoritative top-level flag on render_scope:
    // live_gui_sync_supported (+ live_gui_sync_skipped_reason naming WHY). It is
    // False whenever this render's shape CANNOT be reproduced in the live
    // Workflowy main pane -- and there are now SEVERAL reasons, not just the
    // too-many-variants one this bar originally handled:
    //   * 'descend_policy'    -> descend_policy='stop_at_child_anchors' (there is
    //                            no Workflowy 'search but stop at child anchors');
    //   * 'too_many_variants' -> the membership search exceeds Workflowy's
    //                            wildcard-less term cap (the original case);
    //   * 'raw_dump'          -> a bare root_uuid dump has no membership tags,
    //                            so there is no search to shape the pane;
    //   * 'lightning'         -> a Lightning Rod selection is always unmoored.
    // Previously ONLY 'too_many_variants' painted the bar; the descend_policy
    // and raw-dump cases silently skipped sync with NO user-visible indication
    // (installActiveSliceWatcher just console.warn'd). We now surface EVERY
    // deliberately-unmoored render on the SAME yellow bar with a reason-specific
    // message, so the user always knows the live pane was NOT reshaped. The
    // rendered document itself is ALWAYS complete + correct (the flag is purely
    // about live-pane sync, never about the render). We read the server flag
    // when present and fall back to the legacy search_too_many_variants boolean
    // for a mid-rollout server that predates the unified flag.
    const _rs = (meta && typeof meta.render_scope === 'object') ? meta.render_scope : null;
    const _syncSupported = _rs ? (_rs.live_gui_sync_supported !== false) : true;
    const _legacyTooMany = !!(meta && meta.search_too_many_variants);
    // Reason precedence: prefer the server's explicit reason; else infer
    // too_many_variants from the legacy boolean. 'lightning' and 'raw_dump' are
    // EXPECTED, quiet unmoored states (a Lightning Rod / raw anchor dump is
    // never meant to reshape the pane), so we do NOT nag the bar for them --
    // only the SLICE cases the user might expect to sync ('descend_policy',
    // 'too_many_variants') get the warning. This keeps the bar meaningful.
    let _syncReason = _rs && typeof _rs.live_gui_sync_skipped_reason === 'string'
      ? _rs.live_gui_sync_skipped_reason : '';
    if (!_syncReason && _legacyTooMany) _syncReason = 'too_many_variants';
    const _unmooredWorthWarning = (!_syncSupported || _legacyTooMany)
      && (_syncReason === 'descend_policy' || _syncReason === 'too_many_variants');
    if (dockedWarnEl) {
      if (_unmooredWorthWarning) {
        if (_syncReason === 'descend_policy') {
          dockedWarnEl.textContent = '\u26A0 This view stops at child anchors, which Workflowy\u2019s '
            + 'search cannot express (there is no \u201Csearch but don\u2019t descend into sub-anchors\u201D '
            + 'operator). The rendered view below is complete and correct \u2014 only the live Workflowy '
            + 'pane was NOT reshaped to match it.';
        } else {
          dockedWarnEl.textContent = '\u26A0 This slice has too many deprecated tag variants to '
            + 'synchronize with Workflowy\u2019s search (Workflowy has no tag wildcard, so every '
            + 'middle-segment variant would need its own search term). The rendered slice below '
            + 'is complete and correct \u2014 only the live Workflowy pane was NOT reshaped to match it.';
        }
        dockedWarnEl.style.display = 'block';
      } else {
        dockedWarnEl.style.display = 'none';
        dockedWarnEl.textContent = '';
      }
    }

    // INITIAL VIEW = row 0 (the slice root / full document). The full-document
    // markdown the server already sent IS row 0's view (the root row's option-Y
    // view is the whole tree), so paint it directly and select row 0 WITHOUT
    // re-rendering (renderSelection=false) to avoid a redundant round trip.
    if (dockedRenderEl) {
      // Paint per the SERVER's content_format: raw_text (gather outline) as an
      // escaped <pre>; markdown (every other render) through marked. The
      // '_(empty slice)_' placeholder is markdown, so only substitute it in
      // the markdown branch (an empty gather renders as empty raw text).
      dockedRenderEl.innerHTML = (dockedRenderContentFormat === 'raw_text')
        ? composedContentToHtml(md, 'raw_text')
        : composedMarkdownToHtml(md || '_(empty slice)_');
      dockedRenderEl.scrollTop = 0;
    }
    dockedPaneHasGoodContent = !!md;
    setDockedRenderedSource(md);
    if (dockedListRows.length) {
      try { setDockedSelection(0, false); } catch (e) { /* ignore */ }
    }

    // Display the SEMANTIC short name (final pipe segment, [n] index
    // stripped) -- the full stored path name stays authoritative in meta.
    const gname = sliceGroupDisplayName(meta && meta.group_name) || 'slice';
    const ncount = (meta && typeof meta.node_count === 'number') ? meta.node_count : null;
    const statusLead = (_rs && _rs.kind === 'raw_root')
      ? 'Rendered subtree'
      : `Applied \u201c${gname}\u201d`;
    // PHASE-4 DIVERGENCE NOTE (Dan, July 2026). The server's cache-projected
    // render drops the childless zombie leaves that a collapsed suppress/
    // deprecated node leaves behind (WF.collapseItem hides a node's DESCENDANTS
    // but keeps the node itself, and there is no expand/collapse DOM op that
    // removes the node -- so the LIVE Workflowy expansion state, and any
    // live-DOM GLIMPSE/F8 that must mirror it, still shows those leaves). This
    // is the ONE sanctioned place the cache-projected modal/GLIMPSE render
    // DIVERGES from the live Workflowy view, and it is exactly what makes a
    // slice actually shrink when you deprecate/suppress in bulk. We surface it
    // as an INFORMATIONAL toast note (a GOOD outcome -- the slice got smaller),
    // NOT via the yellow warning bar (applyDockedServerWarning is reserved for
    // real problems: since-errors, root mismatch, cache staleness), and NOT by
    // touching dockedWarnEl (which displaySliceInDock deliberately clears,
    // since a cache-sourced slice is complete by construction).
    const prunedZombies = (meta && typeof meta.pruned_collapsed_zombie_count === 'number')
      ? meta.pruned_collapsed_zombie_count
      : 0;
    try {
      showDockToast(
        statusLead
        + (ncount != null ? ` (${ncount} node${ncount === 1 ? '' : 's'})` : '')
        + ' \u2014 server-rendered, scroll-free.'
        + (prunedZombies > 0
            ? ` Dropped ${prunedZombies} collapsed suppressed/deprecated `
              + `leaf${prunedZombies === 1 ? '' : 's'} from this render `
              + '(cache render diverges from the live Workflowy view here \u2014 '
              + 'the live GUI still shows them as collapsed bullets).'
            : '')
      );
    } catch (e) { /* ignore */ }

    // TIER-2: install the live-GUI-sync watcher. The modal above is already
    // correct (cache-sourced); this reissues the slice search and fires each
    // pending expand/collapse op as the user scrolls the live GUI, with nested
    // collapses gated on their expansion ancestors (asymmetric-merge). No-op
    // when the server sent no pending ops / no search string. Best-effort: a
    // failure here must never break the (already-correct) modal render.
    try { installActiveSliceWatcher(meta); } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] installActiveSliceWatcher failed (modal unaffected):`, e);
    }
  }

  // ---------------------------------------------------------------------------
  // F8 SLICE-GROUP COPY BUTTON — server-compiled Workflowy search string.
  // Browser-initiated correlated request (client-minted request_id, same rail
  // as the docked modal). The SERVER is the single compiler+settings reader:
  // it does a NESTED get_slice_group_config read back to THIS tab, then
  // compiles #P -#P--deprecated OR ... and replies. We just paste the result.
  // ---------------------------------------------------------------------------
  const pendingSliceSearches = new Map();  // request_id -> { resolve, timer }
  let sliceSearchReqCounter = 0;
  const pendingAnchorListRequests = new Map();  // request_id -> { resolve, timer }
  let anchorListReqCounter = 0;
  const pendingMutateNodeTags = new Map();  // request_id -> { resolve, timer }
  let mutateNodeTagsReqCounter = 0;
  // Q4 batch Workflowy tag mutation runs TENS OF SECONDS server-side (~1 op/sec
  // of get_node+update_node per operation; a 50-op batch ~= 50-100s), so it gets
  // its OWN 180s-class timeout -- deliberately NOT the shared 30s
  // INTERACTIVE_WS_REPLY_TIMEOUT_MS (do NOT change that shared value; the push
  // path's 180000 leak-cap is the precedent for this class).
  const MUTATE_NODE_TAGS_TIMEOUT_MS = 180000;

  // Resolve the pending compile_slice_search promise keyed on request_id.
  function handleCompileSliceSearchResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingSliceSearches.get(rid);
    if (!pending) return;
    pendingSliceSearches.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestCompileSliceSearch-yv4v,
  //   role=__lambdao_1.requestCompileSliceSearch,
  //   slice_labels=slices,
  //   kind=ast,
  // ]
  async function requestCompileSliceSearch(groupId) {
    // Same hardened cold-SW readiness model as the modal render: wake the SW
    // and await a live socket before deciding transport is down.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    return new Promise((resolve) => {
      const rid = `slicesearch-${Date.now()}-${++sliceSearchReqCounter}`;
      const timer = setTimeout(() => {
        pendingSliceSearches.delete(rid);
        resolve(null);
      }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingSliceSearches.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'compile_slice_search',
        request_id: rid,
        group_id: groupId || null,
        // Target THIS tab for the server's nested settings read, so it gets
        // the freshest in-memory config (the very group just edited/clicked).
        endpoint_id: endpointId,
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingSliceSearches.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // ── resolve_node_titles ("The Rail, side by side") ──────────────────────
  // The Slice groups drawer asks the daemon for the TITLES of its groups' root nodes (each
  // root's cached name with its trailing tags stripped by the daemon's one vetted splitter),
  // one browser-originated correlated request per render. A daemon that does not know the
  // action never answers: the promise resolves null after the interactive timeout and the
  // drawer keeps showing the 8-hex handle alone. Mirrors requestCompileSliceSearch.
  const pendingNodeTitleLookups = new Map();
  let nodeTitleReqCounter = 0;
  function handleResolveNodeTitlesResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingNodeTitleLookups.get(rid);
    if (!pending) return;
    pendingNodeTitleLookups.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }
  async function requestResolveNodeTitles(uuids) {
    const list = Array.isArray(uuids) ? uuids.map((u) => String(u || '').trim()).filter(Boolean) : [];
    if (!list.length) return null;
    let ready = false;
    try { ready = await ensureSocketReady(4000); } catch (e) { ready = !!(ws && ws.readyState === WebSocket.OPEN); }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) return null;
    return new Promise((resolve) => {
      const rid = `nodetitles-${Date.now()}-${++nodeTitleReqCounter}`;
      const timer = setTimeout(() => { pendingNodeTitleLookups.delete(rid); resolve(null); }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingNodeTitleLookups.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      try {
        ws.send(JSON.stringify({ action: 'resolve_node_titles', request_id: rid, endpoint_id: endpointId, uuids: list }));
      } catch (e) {
        pendingNodeTitleLookups.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // Resolve the pending mutate_node_tags promise keyed on request_id.
  function handleMutateNodeTagsResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingMutateNodeTags.get(rid);
    if (!pending) return;
    pendingMutateNodeTags.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // Resolve the pending merge_slice_groups promise keyed on request_id.
  // @beacon[
  //   id=merge@handle-merge-slice-groups-result,
  //   slice_labels=nexus--tags,
  //   kind=ast,
  //   comment=Resolve the pending merge_slice_groups promise keyed on request_id (the handleMutateNodeTagsResult analog). The reply carries the full merge report (root, tag counts, Q4 mutation ledger, verification block, persistence record) from the server handler.,
  // ]
  function handleMergeSliceGroupsResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingMergeSliceGroups.get(rid);
    if (!pending) return;
    pendingMergeSliceGroups.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=lightning-rod@request-mutate-node-tags,
  //   slice_labels=nexus--tags,
  //   kind=ast,
  //   comment=Q4 Lightning Rod batch tag-mutation wire helper (the section-9 wire contract). CALLED BY _submitTagMutation (the dock 🏷️ Tags… popup submit) -- the older "NO UI affordance calls this yet" note is stale. Fire a mutate_node_tags WS request {action, request_id, endpoint_id, v:1, operations:[{handle, operation:'add'|'remove', tags:[...]} | {handle, operation:'rename', old_tag, new_tag}]} (client-minted request_id) and resolve with the server's mutate_node_tags_result ledger, or null on cold-socket/timeout. OWN 180s timeout class (a batch runs tens of seconds) -- deliberately NOT the shared 30s INTERACTIVE_WS_REPLY_TIMEOUT_MS. Socket-drop settling rides failAllPendingSliceRenders (G3). The server handler runs the SAME WorkflowyTagMutationSpec.from_wire grammar core + _lightning_rod_mutate_tags orchestrator as the MCP boundary. The dock already has everything a future UI needs to harvest handles: occurrence-exact row UUID triples + multi-select (dockedSelectedIndices / handleDockRowClick / updateDockRowMarkers).,
  // ]
  async function requestMutateNodeTags(operations) {
    // Same hardened cold-SW readiness model as the modal render / compile search.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    return new Promise((resolve) => {
      const rid = `mutatetags-${Date.now()}-${++mutateNodeTagsReqCounter}`;
      const timer = setTimeout(() => {
        pendingMutateNodeTags.delete(rid);
        resolve(null);
      }, MUTATE_NODE_TAGS_TIMEOUT_MS);
      pendingMutateNodeTags.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'mutate_node_tags',
        request_id: rid,
        v: 1,
        operations: operations,
        endpoint_id: endpointId,
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingMutateNodeTags.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // =========================================================================
  // AnchorDockUpdate -- the Anchors-modal star toggle (JS parity functions)
  // =========================================================================

  // Per-request pending map + counter (same pattern as pendingMutateNodeTags).
  const pendingAnchorDockUpdate = new Map();  // request_id -> { resolve, timer }
  let anchorDockUpdateReqCounter = 0;
  // One attribute write is one GET + at most one write server-side, so this
  // is the shared 30s INTERACTIVE class -- deliberately NOT the 180s batch
  // class mutate_node_tags uses.
  const ANCHOR_DOCK_UPDATE_TIMEOUT_MS = INTERACTIVE_WS_REPLY_TIMEOUT_MS;

  // Resolve the pending anchor_dock_update promise keyed on request_id.
  // @beacon[
  //   id=anchor-widget@handle-anchor-dock-update-result,
  //   slice_labels=nexus--explorer,nexus--anchors,
  //   kind=ast,
  //   comment=Resolve the pending anchor_dock_update promise keyed on request_id (the handleMutateNodeTagsResult analog). The reply carries the canonical _anchor_dock_update_impl result (success, no_op, favorite, local, attributes, families_updated, tags, warnings) or a structured error (error_code + extra for dock_families_ambiguous).,
  // ]
  function handleAnchorDockUpdateResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingAnchorDockUpdate.get(rid);
    if (!pending) return;
    pendingAnchorDockUpdate.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=anchor-widget@request-anchor-dock-update,
  //   slice_labels=nexus--explorer,nexus--anchors,
  //   kind=ast,
  //   comment=Fire an anchor_dock_update WS request (the section-9 wire contract) and resolve with the server's anchor_dock_update_result, or null on cold-socket/timeout. Carries INTENT ONLY: {action, request_id, endpoint_id, v:1, dock_handle, favorite?|local?, families?}. The client composes NO tag, resolves NO handle, picks NO postfix word. OWN pending map (pendingAnchorDockUpdate) + the shared 30s interactive timeout class; socket-drop settling rides failAllPendingSliceRenders. The server handler runs AnchorDockUpdateSpec.from_wire (transport shell only) + the ONE canonical _anchor_dock_update_impl seam the MCP anchor.dock.update tool uses.,
  // ]
  async function requestAnchorDockUpdate(args) {
    const a = args || {};
    // Same hardened cold-SW readiness model as the modal render / compile search.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    const timeoutMs = (typeof a.timeoutSeconds === 'number' && a.timeoutSeconds > 0)
      ? (a.timeoutSeconds * 1000)
      : ANCHOR_DOCK_UPDATE_TIMEOUT_MS;
    return new Promise((resolve) => {
      const rid = `anchordockupdate-${Date.now()}-${++anchorDockUpdateReqCounter}`;
      const timer = setTimeout(() => {
        pendingAnchorDockUpdate.delete(rid);
        resolve(null);
      }, timeoutMs);
      pendingAnchorDockUpdate.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'anchor_dock_update',
        request_id: rid,
        v: 1,
        dock_handle: a.dockHandle,
        endpoint_id: endpointId,
      };
      if (typeof a.favorite === 'boolean') frame.favorite = a.favorite;
      if (typeof a.local === 'boolean') frame.local = a.local;
      if (a.families !== undefined && a.families !== null) frame.families = a.families;
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingAnchorDockUpdate.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // =========================================================================
  // MergeSliceGroups -- JS parity functions
  // =========================================================================

  // JS TWIN of Python _normalize_group_refs (merge_slice_groups_spec.py).
  // Groups is a list of 2+ items: a STRING is a named group (id-or-name);
  // an OBJECT {root_uuid, tags} is a dynamic group definition. Returns
  // { groups, error } — never throws.
  // @beacon[
  //   id=merge@normalize-merge-slice-groups-args,
  //   slice_labels=nexus--tags,
  //   kind=ast,
  //   comment=THE ONE client-side group-refs normalizer (the JS twin of Python _normalize_group_refs in merge_slice_groups_spec.py). Mirrors the Python checks: groups is a list of 2+ items; STRING items are named groups (id-or-name); OBJECT items are dynamic definitions with root_uuid + tags ('#'-stripped, de-duped, '--' postfix tails rejected). Returns {groups, error} — never throws. The server's from_wire remains the authoritative boundary; this is the client pre-flight twin (dual-normalizer doctrine).,
  // ]
  function normalizeMergeSliceGroupsArgs(raw) {
    if (!raw || typeof raw !== 'object') {
      return { groups: null, error: 'args must be an object.' };
    }
    var rawGroups = raw.groups;
    if (!Array.isArray(rawGroups) || rawGroups.length < 2) {
      return { groups: null, error: 'groups must be a list of at least 2 items.' };
    }
    var refs = [];
    for (var idx = 0; idx < rawGroups.length; idx++) {
      var item = rawGroups[idx];
      if (typeof item === 'string') {
        var handle = item.trim();
        if (!handle) {
          return { groups: null, error: 'groups[' + idx + ']: string handle must be non-empty.' };
        }
        refs.push({ kind: 'named', handle: handle, root_uuid: null, tags: [] });
      } else if (item && typeof item === 'object' && !Array.isArray(item)) {
        var extra = Object.keys(item).filter(function (k) { return k !== 'root_uuid' && k !== 'tags'; });
        if (extra.length > 0) {
          return { groups: null, error: 'groups[' + idx + ']: unknown field(s): ' + extra.join(', ') };
        }
        var r = String(item.root_uuid || '').trim();
        if (!r) {
          return { groups: null, error: 'groups[' + idx + ']: dynamic group requires a non-empty root_uuid.' };
        }
        var rawTags = item.tags;
        if (rawTags == null) {
          return { groups: null, error: 'groups[' + idx + ']: dynamic group requires a tags field.' };
        }
        var tokens;
        if (typeof rawTags === 'string') {
          tokens = rawTags.split(',').map(function (t) { return t.trim(); }).filter(function (t) { return t; });
        } else if (Array.isArray(rawTags)) {
          tokens = rawTags.map(function (t) { return String(t).trim(); }).filter(function (t) { return t; });
        } else {
          return { groups: null, error: 'groups[' + idx + '].tags must be a string or list.' };
        }
        var normTags = [];
        var seen = {};
        for (var ti = 0; ti < tokens.length; ti++) {
          var s = tokens[ti].replace(/^#/, '').trim();
          if (!s) continue;
          if (/\s/.test(s) || s.indexOf('#') >= 0) {
            return { groups: null, error: 'groups[' + idx + '].tags: invalid tag token "' + tokens[ti] + '".' };
          }
          if (s.indexOf('--') >= 0) {
            return { groups: null, error: 'groups[' + idx + '].tags: tag "' + tokens[ti] + '" carries a \'--\' postfix tail; pass plain base stems.' };
          }
          if (!seen[s]) {
            seen[s] = true;
            normTags.push(s);
          }
        }
        if (normTags.length === 0) {
          return { groups: null, error: 'groups[' + idx + '].tags must yield at least one non-empty tag stem.' };
        }
        refs.push({ kind: 'dynamic', handle: null, root_uuid: r, tags: normTags });
      } else {
        return { groups: null, error: 'groups[' + idx + ']: must be a string (named group) or object (dynamic group).' };
      }
    }
    // Validate mode + tag at the client boundary too (mirrors the spec).
    var mode = String(raw.mode || '').trim().toLowerCase();
    if (mode !== 'union' && mode !== 'intersection') {
      return { groups: null, error: 'mode must be \'union\' or \'intersection\'.' };
    }
    var tag = String(raw.tag || '').trim().replace(/^#/, '').trim();
    if (!tag) {
      return { groups: null, error: 'tag is required (exactly one base tag).' };
    }
    if (/\s/.test(tag) || tag.indexOf('#') >= 0) {
      return { groups: null, error: 'tag must be a single token with no internal whitespace or \'#\'.' };
    }
    if (tag.indexOf('--') >= 0) {
      return { groups: null, error: 'tag carries a \'--\' postfix tail; pass a plain base tag.' };
    }
    return { groups: refs, mode: mode, tag: tag, error: null };
  }

  // The makeTagMutationSpec analog: mint the normalized client-side merge spec.
  // @beacon[
  //   id=merge@make-merge-slice-groups-spec,
  //   slice_labels=nexus--tags,slices,
  //   kind=ast,
  //   comment=Mint the normalized client-side merge spec object (the JS twin of MergeSliceGroupsSpec). { groups, mode, tag } — frozen-by-convention. Consumed by requestMergeSliceGroups.,
  // ]
  function makeMergeSliceGroupsSpec(args) {
    var norm = normalizeMergeSliceGroupsArgs(args);
    if (norm.error) return { spec: null, error: norm.error };
    return { spec: { groups: norm.groups, mode: norm.mode, tag: norm.tag }, error: null };
  }

  // Per-request pending map + counter (same pattern as pendingMutateNodeTags).
  var pendingMergeSliceGroups = new Map();
  var mergeSliceGroupsReqCounter = 0;

  // requestMergeSliceGroups — the wire helper (the requestMutateNodeTags analog).
  // Timeout: args.timeout_seconds is an optional caller-declared wait deadline
  // (set near the UI button -- "how long are you willing to wait?"); it rides
  // the frame as INTERIM transport metadata (REMOVED on the async-job migration).
  // Fallback when undeclared: a conservative estimate (the true A8 value, 2.0 s
  // x planned op count, is only known server-side after planning).
  // Socket-drop settling rides failAllPendingSliceRenders (the same shared drain).
  // NO client-side persistence (A9): the server handler persists via
  // create_slice_group; the reply carries the persistence record.
  // @beacon[
  //   id=merge@request-merge-slice-groups,
  //   slice_labels=nexus--tags,slices,
  //   kind=ast,
  //   comment=THE wire helper for merge_slice_groups (the requestMutateNodeTags analog). Sends {action:'merge_slice_groups', request_id, endpoint_id, v:1, groups, mode, tag} with CANONICAL group refs (named = bare string; dynamic = {root_uuid, tags}) -- the Python _normalize_group_refs grammar, NOT the internal normalized refs. Timeout: args.timeout_seconds (an optional caller-declared wait deadline, e.g. set near a UI button) rides the frame as INTERIM transport metadata (NOT a spec field; REMOVED on the async-CARTO-job migration); fallback = conservative estimate (2.0 s x groups.length*20, 30 s floor; the true A8 value is server-side). Socket-drop settling rides failAllPendingSliceRenders. NO client-side persistence (A9): the server handler persists via create_slice_group; the reply carries the persistence record. NO UI affordance calls this in v1 (exactly how requestMutateNodeTags shipped).,
  // ]
  async function requestMergeSliceGroups(args) {
    var specR = makeMergeSliceGroupsSpec(args);
    if (specR.error) return { success: false, error: specR.error };
    var spec = specR.spec;
    // Timeout: the CALLER may declare its own wait deadline (args.timeout_seconds,
    // e.g. set near a UI button: "how long are you willing to wait?"). It rides
    // the wire frame as LIGHTWEIGHT INTERIM transport metadata (like
    // request_id/endpoint_id -- NOT a spec field) and is SLATED FOR REMOVAL once
    // merge_slice_groups becomes an async CARTO job (the workflowy_etch_async
    // precedent): waiting then is job polling, not a request deadline. FALLBACK
    // when the caller declares nothing: the interim estimate below (the true A8
    // value, 2.0 s x planned op count, is only known server-side after planning).
    var callerTimeoutS = Number(args && args.timeout_seconds);
    var hasCallerTimeout = isFinite(callerTimeoutS) && callerTimeoutS > 0;
    var plannedOpCount = spec.groups.length * 20; // interim estimate; server computes the real one
    var timeoutMs = hasCallerTimeout
      ? Math.max(30000, Math.round(callerTimeoutS * 1000))
      : Math.max(30000, 2000 * plannedOpCount);
    var ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return { success: false, error: 'WebSocket not available.' };
    }
    return new Promise((resolve) => {
      const rid = `mergeslice-${Date.now()}-${++mergeSliceGroupsReqCounter}`;
      const timer = setTimeout(() => {
        pendingMergeSliceGroups.delete(rid);
        resolve({ success: false, error: 'merge_slice_groups request timed out.' });
      }, timeoutMs);
      pendingMergeSliceGroups.set(rid, { resolve, timer });
      var endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      var frame = {
        action: 'merge_slice_groups',
        request_id: rid,
        v: 1,
        // CANONICAL wire grammar (the Python _normalize_group_refs shape):
        // a named group is a bare STRING; a dynamic group is {root_uuid, tags}.
        // The internal {kind, handle, ...} refs are client-side only (audit M2:
        // sending them made every browser-originated call fail deserialization).
        groups: spec.groups.map(function (r) {
          return r.kind === 'named' ? r.handle : { root_uuid: r.root_uuid, tags: r.tags };
        }),
        mode: spec.mode,
        tag: spec.tag,
        endpoint_id: endpointId,
      };
      // Interim caller-declared wait deadline (see the timeout note above);
      // included only when the caller actually declared one.
      if (hasCallerTimeout) frame.timeout_seconds = callerTimeoutS;
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingMergeSliceGroups.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve({ success: false, error: 'failed to send merge_slice_groups frame.' });
      }
    });
  }

  // JS TWIN of Python _coerce_tag_list (lightning_rod_tag_mutation_spec.py).
  // Accepts a string or array; trims; strips a leading '#'; drops empties;
  // rejects internal whitespace or embedded '#' (throw-free: returns
  // { tags, error } so the popup paints the message inline).
  function _coerceTagMutationTagList(value) {
    if (value == null) return { tags: [], error: null };
    var rawItems;
    if (typeof value === 'string') {
      // A comma-separated string (from the popup's text input): split on commas.
      rawItems = value.split(',');
    } else if (Array.isArray(value)) {
      rawItems = value;
    } else {
      return { tags: [], error: 'tags must be a string or list of strings' };
    }
    var out = [];
    var seen = {};
    for (var i = 0; i < rawItems.length; i++) {
      var s = String(rawItems[i] || '').trim();
      if (!s) continue;
      s = s.replace(/^#+/, '').trim();
      if (!s) continue;
      // Reject internal whitespace or embedded '#'.
      if (/\s/.test(s) || s.indexOf('#') >= 0) {
        return { tags: [], error: 'invalid tag token "' + rawItems[i] + '"; pass one tag per token (no spaces or embedded #)' };
      }
      if (!seen[s]) {
        seen[s] = true;
        out.push(s);
      }
    }
    return { tags: out, error: null };
  }

  // JS TWIN of Python _normalize_operations — THE ONE client-side operations
  // grammar normalizer. Mirrors the Python checks 1:1:
  //   * operations is a non-empty list of {handle, operation, tags? | old_tag?+new_tag?} objects
  //   * operation is 'add' | 'remove' | 'rename'
  //   * per-verb allowed fields (unknown fields rejected)
  //   * handle required non-empty
  //   * DUPLICATE HANDLES REJECTED
  //   * add/remove need non-empty tags; rename needs old_tag+new_tag (first token each)
  // Returns { operations, error } — never throws.
  // @beacon[
  //   id=lightning-rod@normalize-tag-mutation-operations,
  //   slice_labels=nexus--tags,
  //   kind=ast,
  //   comment=THE ONE client-side operations-grammar normalizer (the JS twin of Python _normalize_operations in lightning_rod_tag_mutation_spec.py). Mirrors the Python checks 1:1: non-empty list, per-verb allowed fields, handle required, duplicate handles rejected, add/remove need tags, rename needs old_tag+new_tag. Returns {operations, error} — never throws. Consumed by makeTagMutationSpec + buildTagMutationSpecFromDockSelection (the dock funnel). The server's from_wire remains the authoritative boundary; this is the client pre-flight twin (dual-normalizer doctrine, same as the render-spec precedent).,
  // ]
  function normalizeTagMutationOperations(rawOps) {
    if (!Array.isArray(rawOps) || rawOps.length === 0) {
      return { operations: null, error: 'operations must be a non-empty list of {handle, operation, tags? | old_tag?+new_tag?} objects.' };
    }
    var ops = [];
    var seenHandles = {};
    for (var idx = 0; idx < rawOps.length; idx++) {
      var op = rawOps[idx];
      if (!op || typeof op !== 'object') {
        return { operations: null, error: 'operations[' + idx + '] must be an object.' };
      }
      var verb = String(op.operation || '').trim().toLowerCase();
      if (!verb) {
        return { operations: null, error: 'operations[' + idx + '].operation is required (\'add\' | \'remove\' | \'rename\').' };
      }
      if (verb !== 'add' && verb !== 'remove' && verb !== 'rename') {
        return { operations: null, error: 'operations[' + idx + '].operation ' + JSON.stringify(op.operation) + ' is unknown; use \'add\', \'remove\', or \'rename\'.' };
      }
      // Check for unknown fields per verb.
      var allowedFields;
      if (verb === 'add' || verb === 'remove') {
        allowedFields = { handle: 1, operation: 1, tags: 1 };
      } else {
        allowedFields = { handle: 1, operation: 1, old_tag: 1, new_tag: 1 };
      }
      for (var k in op) {
        if (op.hasOwnProperty(k) && !allowedFields[k]) {
          return { operations: null, error: 'operations[' + idx + '] has unknown field(s): ' + k };
        }
      }
      var handle = String(op.handle || '').trim();
      if (!handle) {
        return { operations: null, error: 'operations[' + idx + '].handle is required (a Workflowy UUID or [ap:CORE] anchor-point handle).' };
      }
      if (seenHandles[handle]) {
        return { operations: null, error: 'duplicate operation for handle ' + JSON.stringify(handle) + '; pass each handle once.' };
      }
      seenHandles[handle] = true;
      if (verb === 'add' || verb === 'remove') {
        var coerceR = _coerceTagMutationTagList(op.tags);
        if (coerceR.error) {
          return { operations: null, error: 'operations[' + idx + ']: ' + coerceR.error };
        }
        if (coerceR.tags.length === 0) {
          return { operations: null, error: 'operations[' + idx + '].tags must be a non-empty list.' };
        }
        ops.push({ input_index: idx, handle: handle, operation: verb, tags: coerceR.tags, old_tag: null, new_tag: null });
      } else { // rename
        var oldR = _coerceTagMutationTagList(op.old_tag);
        var newR = _coerceTagMutationTagList(op.new_tag);
        if (oldR.error) return { operations: null, error: 'operations[' + idx + ']: ' + oldR.error };
        if (newR.error) return { operations: null, error: 'operations[' + idx + ']: ' + newR.error };
        if (oldR.tags.length === 0) {
          return { operations: null, error: 'operations[' + idx + '].old_tag is required for rename.' };
        }
        if (newR.tags.length === 0) {
          return { operations: null, error: 'operations[' + idx + '].new_tag is required for rename.' };
        }
        ops.push({ input_index: idx, handle: handle, operation: verb, tags: [], old_tag: oldR.tags[0], new_tag: newR.tags[0] });
      }
    }
    return { operations: ops, error: null };
  }

  // The make{Slice,RawRoot,Lightning}RenderSpec analog: mint the normalized
  // client-side mutation spec object (the JS twin of WorkflowyTagMutationSpec).
  // { mode:'mutate_node_tags', operations:[…] } — frozen-by-convention.
  function makeTagMutationSpec(rawOps) {
    var norm = normalizeTagMutationOperations(rawOps);
    if (norm.error) return { spec: null, error: norm.error };
    return { spec: { mode: 'mutate_node_tags', operations: norm.operations }, error: null };
  }

  // THE DOCK FUNNEL (the buildRowsFocusFromDockSelection analog for mutation):
  // read dockedSelectedIndices (sorted ascending = render order) → harvest
  // each row's uuid (SKIP rows without one) → DEDUPE by uuid (first occurrence
  // wins) → build one raw op per uuid with the popup's single verb+fields →
  // normalize via makeTagMutationSpec. Returns { spec, error, harvested, skipped }.
  function buildTagMutationSpecFromDockSelection(verb, fields) {
    var harvested = 0;
    var skipped = 0;
    var seenUuids = {};
    var rawOps = [];
    if (!dockedSelectedIndices || dockedSelectedIndices.size === 0) {
      return { spec: null, error: 'No rows selected.', harvested: 0, skipped: 0 };
    }
    var idxs = Array.from(dockedSelectedIndices).sort(function (a, b) { return a - b; });
    for (var i = 0; i < idxs.length; i++) {
      var idx = idxs[i];
      var r = (Array.isArray(dockedListRows) && idx >= 0 && idx < dockedListRows.length)
        ? dockedListRows[idx] : null;
      if (!r || !r.uuid) { skipped++; continue; }
      if (seenUuids[r.uuid]) continue; // dedupe (first occurrence wins)
      seenUuids[r.uuid] = true;
      harvested++;
      if (verb === 'add' || verb === 'remove') {
        rawOps.push({ handle: String(r.uuid), operation: verb, tags: fields.tags });
      } else { // rename
        rawOps.push({ handle: String(r.uuid), operation: 'rename', old_tag: fields.old_tag, new_tag: fields.new_tag });
      }
    }
    if (harvested === 0) {
      return { spec: null, error: 'No rows with a UUID were selected.', harvested: 0, skipped: skipped };
    }
    var result = makeTagMutationSpec(rawOps);
    return { spec: result.spec, error: result.error, harvested: harvested, skipped: skipped };
  }

  // Esc-key handler for the open tag-mutation popup (removed on close).
  var _tagMutationPopupEscHandler = null;

  // Close any open tag-mutation popup + its backdrop + its Esc handler.
  function closeTagMutationPopup() {
    ['glimpse-tagmutation-popup', 'glimpse-tagmutation-backdrop'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el && el.parentNode) el.parentNode.removeChild(el);
    });
    if (_tagMutationPopupEscHandler) {
      try { document.removeEventListener('keydown', _tagMutationPopupEscHandler, true); } catch (e) { /* ignore */ }
      _tagMutationPopupEscHandler = null;
    }
  }

  // The async submit handler for the tag-mutation popup. Harvests UUIDs,
  // normalizes, fires the wire helper, surfaces results, and refreshes.
  // @beacon[
  //   id=lightning-rod@submit-tag-mutation,
  //   slice_labels=nexus--tags,nexus--md-preview,
  //   kind=ast,
  //   comment=The async submit handler for the dock-UI batch tag mutation popup. Fires the shipped requestMutateNodeTags wire helper (the section-9 frame, 180s timeout class), surfaces the result as a toast (committed/noop/failed or batch-abort error) + console ledger, and runs a provenance-aware post-mutation refresh: SLICE provenance auto-Refresh via refreshDockedMarkdownPanel (the server eagerly patches the /nodes-export cache, so the re-projection reflects tag changes including membership/policy effects); frozen-DOM provenance toasts a pinned-view note (does NOT fake freshness). This is the ONE place the mutate_node_tags wire round-trip meets the dock UI.,
  // ]
  async function _submitTagMutation(verb, fields, harvestResult) {
    // Close the popup.
    closeTagMutationPopup();
    // Disable the ribbon button while the batch runs.
    if (dockedTagMutationBtnEl) {
      dockedTagMutationBtnEl.textContent = '\u23F3 Tags\u2026';
      dockedTagMutationBtnEl.disabled = true;
      dockedTagMutationBtnEl.style.opacity = '0.5';
    }
    // Build the toast preamble.
    var verbLabel = (verb === 'add') ? 'Adding' : (verb === 'remove') ? 'Removing' : 'Renaming';
    var tagDesc;
    if (verb === 'rename') {
      tagDesc = fields.old_tag + ' \u2192 ' + fields.new_tag;
    } else {
      tagDesc = fields.tags.join(', ');
    }
    var nodeCount = harvestResult.harvested;
    var toastMs = 4000;
    if (nodeCount > 40) {
      toastMs = 8000;
      showDockToast(verbLabel + ' ' + tagDesc + ' on ' + nodeCount + ' node(s)\u2026 (this may take a while \u2014 ~' + Math.round(nodeCount * 1.5) + 's)', toastMs);
    } else {
      showDockToast(verbLabel + ' ' + tagDesc + ' on ' + nodeCount + ' node(s)\u2026', toastMs);
    }
    // Fire the wire helper. Strip the normalized operations to WIRE FORMAT
    // (the server's from_wire rejects unknown fields like input_index/
    // old_tag:null/new_tag:null that the client-side normalizer includes).
    var wireOps = harvestResult.spec.operations.map(function (op) {
      if (op.operation === 'add' || op.operation === 'remove') {
        return { handle: op.handle, operation: op.operation, tags: op.tags };
      } else { // rename
        return { handle: op.handle, operation: op.operation, old_tag: op.old_tag, new_tag: op.new_tag };
      }
    });
    var res = null;
    try {
      res = await requestMutateNodeTags(wireOps);
    } catch (e) {
      res = null;
    }
    // Re-enable the ribbon button.
    if (dockedTagMutationBtnEl) {
      dockedTagMutationBtnEl.textContent = '\uD83C\uDFF7\uFE0F Tags\u2026';
      dockedTagMutationBtnEl.disabled = false;
      dockedTagMutationBtnEl.style.opacity = '';
      try { if (typeof dockedTagMutationBtnRefresh === 'function') dockedTagMutationBtnRefresh(); } catch (e2) { /* ignore */ }
    }
    // Surface the result.
    if (res == null) {
      // Transport failure.
      surfaceRenderFailure(res, { fallbackMessage: 'Tag mutation unavailable \u2014 retry.' });
      return;
    }
    if (res.success === false) {
      // Batch abort (e.g., unresolved handle).
      var errMsg = res.error || 'Tag mutation failed.';
      try { showDockToast('\u26A0 ' + errMsg, 6000); } catch (e) { /* ignore */ }
      try { console.warn('[GLIMPSE Cache v' + GLIMPSE_VERSION + '] Tag mutation batch abort:', res); } catch (e) { /* ignore */ }
      return;
    }
    // Success or partial success.
    var sum = res.summary || {};
    var committed = sum.committed || 0;
    var noop = sum.noop || 0;
    var failed = sum.commit_failures || 0;
    var pref = (res.partial_success) ? '\u26A0 ' : '\u2705 ';
    var msg = pref + 'committed ' + committed + ' \u00b7 noop ' + noop + (failed > 0 ? ' \u00b7 failed ' + failed : '');
    if (res.partial_success && Array.isArray(res.results)) {
      for (var ri = 0; ri < res.results.length; ri++) {
        if (res.results[ri] && res.results[ri].commit_error) {
          msg += ' \u2014 first error: ' + res.results[ri].commit_error;
          break;
        }
      }
      try { console.warn('[GLIMPSE Cache v' + GLIMPSE_VERSION + '] Tag mutation partial:', res.results); } catch (e) { /* ignore */ }
    }
    try { showDockToast(msg, 5000); } catch (e) { /* ignore */ }
    // Provenance-aware post-mutation refresh.
    var nodesChanged = Array.isArray(res.nodes_changed) ? res.nodes_changed.length : 0;
    if (nodesChanged > 0) {
      if (dockedRenderSource === 'slice') {
        // Slice provenance: auto-Refresh (the server's update_node eagerly
        // patches THIS instance's /nodes-export cache, so the re-projection
        // reflects the tag change \u2014 including membership/policy effects).
        try { refreshDockedMarkdownPanel(); } catch (e) { /* ignore */ }
      } else if (dockedRenderSource === 'dom' && dockedFrozen) {
        // Frozen-DOM provenance: the pinned captured tree does NOT pick up
        // edits. Do NOT fake freshness: toast the summary + the note.
        try { showDockToast('Frozen view is pinned \u2014 unfreeze and re-freeze to see updated tags.', 5000); } catch (e) { /* ignore */ }
      }
    }
  }

  // Open the tag-mutation dialog (built on GlimpseUI's dialog surface).
  function openTagMutationPopup() {
    closeTagMutationPopup();
    const UI = (typeof GlimpseUI !== 'undefined') ? GlimpseUI : null;
    if (!UI) return;
    const { el, btn, iconBtn, seg } = UI;
    // Pre-harvest to show the count in the header + detect zero-usable.
    let uuidCount = 0;
    let skippedCount = 0;
    if (dockedSelectedIndices && dockedListRows) {
      const seen = {};
      dockedSelectedIndices.forEach((idx) => {
        const r = (idx >= 0 && idx < dockedListRows.length) ? dockedListRows[idx] : null;
        if (!r || !r.uuid) { skippedCount++; return; }
        if (seen[r.uuid]) return;
        seen[r.uuid] = true;
        uuidCount++;
      });
    }

    const backdrop = el('div', 'nx-backdrop');
    backdrop.id = 'glimpse-tagmutation-backdrop';
    backdrop.addEventListener('click', closeTagMutationPopup);
    const pop = el('div', 'nx-dialog nx-float');
    pop.id = 'glimpse-tagmutation-popup';
    pop.setAttribute('data-theme', UI.themeName());
    pop.style.width = '440px';
    pop.addEventListener('click', (ev) => ev.stopPropagation());
    pop.addEventListener('keydown', (ev) => ev.stopPropagation());
    pop.addEventListener('keyup', (ev) => ev.stopPropagation());

    const head = el('div', 'nx-dialog-head');
    head.appendChild(el('div', 'nx-dialog-title', 'Tags · ' + uuidCount + ' node' + (uuidCount === 1 ? '' : 's') + ' selected'
      + (skippedCount > 0 ? ' (' + skippedCount + ' skipped — no UUID)' : '')));
    head.appendChild(iconBtn('x', 'Close (Esc)', () => closeTagMutationPopup(), 'nx-dialog-close'));
    pop.appendChild(head);

    const mount = () => {
      glimpseFloatLayer().appendChild(backdrop);
      glimpseFloatLayer().appendChild(pop);
      _tagMutationPopupEscHandler = (ev) => {
        if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closeTagMutationPopup(); }
      };
      document.addEventListener('keydown', _tagMutationPopupEscHandler, true);
    };

    if (uuidCount === 0) {
      pop.appendChild(el('div', 'nx-dialog-hint', 'Select rows in an applied slice or a frozen view (Ctrl/⌘-click, Shift-click) to batch-edit their tags.'));
      const foot0 = el('div', 'nx-dialog-foot');
      foot0.appendChild(el('span', 'nx-spacer'));
      foot0.appendChild(btn('Close', '', () => closeTagMutationPopup(), 'is-ghost'));
      pop.appendChild(foot0);
      mount();
      return;
    }

    pop.appendChild(el('div', 'nx-dialog-hint', 'One batch over the selected rows: the server edits each node’s trailing tag region and patches its cache; an applied slice refreshes itself afterwards.'));
    let currentVerb = 'add';
    const verbRow = el('div', 'nx-drawer-tools');
    verbRow.style.padding = '0';
    const verbSeg = seg([{ value: 'add', label: 'Add' }, { value: 'remove', label: 'Remove' }, { value: 'rename', label: 'Rename' }], currentVerb, (v) => {
      currentVerb = v;
      verbSeg.querySelectorAll('button').forEach((b) => b.classList.toggle('is-on', b.textContent.toLowerCase() === v));
      swapFields();
    });
    verbRow.appendChild(verbSeg);
    pop.appendChild(verbRow);

    const fields = el('div', 'nx-dialog-fields');
    pop.appendChild(fields);
    const errDiv = el('div', 'nx-dialog-err');
    errDiv.style.display = 'none';
    pop.appendChild(errDiv);
    const showErr = (m) => { errDiv.textContent = m; errDiv.style.display = 'block'; };
    const mkInput = (labelText, placeholder) => {
      fields.appendChild(el('label', '', labelText));
      const inp = el('input', 'nx-input');
      inp.type = 'text';
      inp.placeholder = placeholder;
      inp.addEventListener('keydown', (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); doSubmit(); } });
      fields.appendChild(inp);
      return inp;
    };
    function swapFields() {
      fields.innerHTML = '';
      errDiv.style.display = 'none';
      if (currentVerb === 'add' || currentVerb === 'remove') {
        const inp = mkInput('Tags', 'e.g. nexus--tags, comm-jim (# optional)');
        inp.focus();
      } else {
        const oldInp = mkInput('Rename', 'old tag');
        mkInput('to', 'new tag');
        oldInp.focus();
      }
    }
    swapFields();

    const foot = el('div', 'nx-dialog-foot');
    foot.appendChild(el('span', 'nx-spacer'));
    foot.appendChild(btn('Cancel', 'Close without changing anything (Esc)', () => closeTagMutationPopup(), 'is-ghost'));
    foot.appendChild(btn('Apply', 'Run the batch on the selected nodes (Enter)', () => doSubmit(), 'is-primary', 'tag'));
    pop.appendChild(foot);

    function getFields() {
      const inputs = fields.querySelectorAll('input');
      if (currentVerb === 'add' || currentVerb === 'remove') {
        const coerceR = _coerceTagMutationTagList(inputs.length ? inputs[0].value : '');
        if (coerceR.error) return { error: coerceR.error };
        if (coerceR.tags.length === 0) return { error: 'Enter at least one tag.' };
        return { tags: coerceR.tags, error: null };
      }
      const oldR = _coerceTagMutationTagList(inputs.length >= 1 ? inputs[0].value : '');
      if (oldR.error) return { error: oldR.error };
      if (oldR.tags.length === 0) return { error: 'Enter the old tag to rename.' };
      const newR = _coerceTagMutationTagList(inputs.length >= 2 ? inputs[1].value : '');
      if (newR.error) return { error: newR.error };
      if (newR.tags.length === 0) return { error: 'Enter the new tag name.' };
      return { old_tag: oldR.tags[0], new_tag: newR.tags[0], error: null };
    }
    function doSubmit() {
      const f = getFields();
      if (f.error) { showErr(f.error); return; }
      const harvestResult = buildTagMutationSpecFromDockSelection(currentVerb, f);
      if (harvestResult.error) { showErr(harvestResult.error); return; }
      _submitTagMutation(currentVerb, f, harvestResult);
    }
    mount();
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.handleAnchorListForWidgetResult-3mlf,
  //   role=__lambdao_1.handleAnchorListForWidgetResult,
  //   slice_labels=nexus--anchors,
  //   kind=ast,
  // ]
  function handleAnchorListForWidgetResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingAnchorListRequests.get(rid);
    if (!pending) return;
    pendingAnchorListRequests.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=anchor-widget@request-anchor-list-for-widget,
  //   role=async function requestAnchorListForWidget(),
  //   slice_labels=nexus--explorer,nexus--anchors,
  //   kind=ast,
  //   comment=Client half of the Anchors drawer's list round-trip: mints request_id + endpoint_id, sends action=list_anchors_for_widget (with tree_view / show_local_anchors / include_raw_text / favorites_only flags), and resolves the correlated list_anchors_for_widget_result. Mirrors requestCompileSliceSearch; the server owns anchor enumeration. favorites_only rides beside show_local_anchors; the server treats an absent/false flag as the full inventory, so the Saved-Tabs Dock picker (which omits it) keeps seeing every Dock while the Anchors popup sends true for the favorites shortlist.,
  // ]
  async function requestAnchorListForWidget(opts) {
    // Small correlated browser->server round-trip, mirroring the slice search
    // button. The server delegates to the SAME list_anchors code path; this
    // client only formats/displays the returned anchor list/tree.
    const o = opts || {};
    const showLocalAnchors = !!o.showLocalAnchors;
    const favoritesOnly = !!o.favoritesOnly;
    const treeView = o.treeView !== false; // default true for the drawer
    const includeRawText = o.includeRawText !== false; // default true
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;
    }
    return new Promise((resolve) => {
      const rid = `anchorlist-${Date.now()}-${++anchorListReqCounter}`;
      const timer = setTimeout(() => {
        pendingAnchorListRequests.delete(rid);
        resolve(null);
      }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingAnchorListRequests.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'list_anchors_for_widget',
        request_id: rid,
        endpoint_id: endpointId,
        tree_view: treeView,
        show_local_anchors: showLocalAnchors,
        include_raw_text: includeRawText,
        favorites_only: favoritesOnly,
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingAnchorListRequests.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // ---------------------------------------------------------------------------
  // SCOPED LIGHTNING ROD round-trip (ap:LRSCOPE / ap:LRHAND2) — the client wire
  // for firing a Lightning Rod CONFINED to the dock's current frozen artifact
  // (rather than the Global path that walks the whole cache root).
  //
  // TWO SUB-CASES, ONE action ('render_lightning_dom_capture'), ONE reply
  // ('render_lightning_dom_capture_result'), ONE pending map — mirroring the
  // small self-contained requestCompileSliceSearch round-trip (client-minted
  // request_id, this tab's endpoint_id, ensureSocketReady, 12s timeout; the
  // broker echoes request_id so the reply returns to ONLY this tab):
  //   * DOM-frozen  -> send {captured_tree} (the pinned frozen forest).
  //   * slice-frozen-> send {base_render_spec} (the durable slice spec) + NO
  //                    captured_tree + wasSlice=true, so the server projects
  //                    the base slice to a tree, filters IT, and the reply
  //                    carries wasSlice so the client paints the collapse
  //                    warning bar. (Slice-base branch — session 3 step 5.)
  // Both replies are kind='dom_capture' ephemeral artifacts; the caller routes
  // them through displaySliceInDock, whose crack-closer redirects a
  // dom_capture scope to displayScopedDomCaptureInDock (NEVER a durable spec).
  // ---------------------------------------------------------------------------
  // @beacon[
  //   id=lightning-rod@request-scoped-dom-capture,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire a render_lightning_dom_capture WS request (the client half of the Scoped Lightning Rod). Mirrors requestCompileSliceSearch's small self-contained round-trip (client-minted request_id, this tab's endpoint_id, ensureSocketReady, 12s timeout, single pending map pendingScopedLightning). Sends ONE of two payload shapes: DOM-frozen carries capturedTree (the pinned frozen forest from frozenDomCapturedTree().tree); slice-frozen carries baseRenderSpec (the durable dockedSliceContext.render_spec) + wasSlice=true and NO capturedTree, so the server projects the base slice to a tree then filters it. Forwards the opaque lightning selection, the optional occurrence-exact row focus (for the domain re-root pre-step), and the dock's current view knobs (as_markdown/headings_only/sort_by/sort_direction/since). Resolves with the reply dict (kind='dom_capture' ephemeral artifact) or null on cold-socket/timeout; the caller routes it through displaySliceInDock -> the crack-closer -> displayScopedDomCaptureInDock.,
  // ]
  const pendingScopedLightning = new Map();  // request_id -> { resolve, timer }
  let scopedLightningReqCounter = 0;

  // Resolve the pending render_lightning_dom_capture promise keyed on request_id.
  function handleRenderLightningDomCaptureResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingScopedLightning.get(rid);
    if (!pending) return;
    pendingScopedLightning.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  async function requestScopedLightningDomCapture(opts) {
    const o = opts || {};
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    return new Promise((resolve) => {
      const rid = `scopedlr-${Date.now()}-${++scopedLightningReqCounter}`;
      const timer = setTimeout(() => {
        pendingScopedLightning.delete(rid);
        resolve(null);
      }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingScopedLightning.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'render_lightning_dom_capture',
        request_id: rid,
        endpoint_id: endpointId,
        lightning: o.lightning || null,
        root_uuid: o.rootUuid || '',
        // View knobs from the dock's current per-tab state.
        as_markdown: (o.asMarkdown === undefined) ? true : !!o.asMarkdown,
        headings_only: !!o.headingsOnly,
        sort_by: o.sortBy || null,
        sort_direction: o.sortDirection || 'asc',
        since: sinceFromWire(o.since),
      };
      // Optional occurrence-exact row focus -> the server's domain re-root
      // pre-step (prune to that row's subtree BEFORE filtering).
      if (o.focus && typeof o.focus === 'object') frame.focus = o.focus;
      // EXACTLY ONE of the two source shapes:
      if (o.baseRenderSpec) {
        // Slice-frozen: server projects the base slice, then filters it.
        frame.base_render_spec = o.baseRenderSpec;
        frame.was_slice = true;
      } else {
        // DOM-frozen: the pinned captured forest travels on the frame.
        frame.captured_tree = o.capturedTree || null;
      }
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingScopedLightning.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // ---------------------------------------------------------------------------
  // F8 SERVER-DRIVEN EXPANSION PLAN (Dan, 2026 — the live F8 keypress rewire).
  //
  // F8 is now a THIN CLIENT: it serializes the visible DOM subtree, sends it to
  // the server (action=f8_expansion_plan), and MECHANICALLY EXECUTES the
  // returned {collapse_suppressed, collapse_deprecated, expand} UUID sets. ALL
  // slice-membership / suppress / deprecated / auto-expand POLICY lives on the
  // server (f8_slice_policy.py, the ONE Python source of truth). There is NO
  // client-side policy and NO fallback path — if the round-trip fails, F8 fails
  // loudly (a console error + a transient hover note), exactly per the
  // "one source of truth, no fallback" architecture decision. Mirrors the
  // requestCompileSliceSearch round-trip (client-minted request_id, this tab's
  // endpoint_id for the server's nested settings read, ensureSocketReady, 12s
  // timeout); the broker echoes request_id back so the reply returns to ONLY
  // this tab.
  // ---------------------------------------------------------------------------
  const pendingF8Plans = new Map();  // request_id -> { resolve, timer }
  let f8PlanReqCounter = 0;

  // Resolve the pending f8_expansion_plan promise keyed on request_id.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.handleF8ExpansionPlanResult-pdd3,
  //   role=__lambdao_1.handleF8ExpansionPlanResult,
  //   slice_labels=live-dom,
  //   kind=ast,
  // ]
  function handleF8ExpansionPlanResult(message) {
    const rid = message && message.request_id;
    if (rid == null) return;
    const pending = pendingF8Plans.get(rid);
    if (!pending) return;
    pendingF8Plans.delete(rid);
    try { if (pending.timer) clearTimeout(pending.timer); } catch (e) { /* ignore */ }
    try { pending.resolve(message); } catch (e) { /* ignore */ }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.requestF8ExpansionPlan-01zu,
  //   role=__lambdao_1.requestF8ExpansionPlan,
  //   slice_labels=slices,live-dom,
  //   kind=ast,
  // ]
  async function requestF8ExpansionPlan(visibleTree, groupId, searchString) {
    // Same hardened cold-SW readiness model as the modal render / copy button:
    // wake the SW and await a live socket before deciding transport is down.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      return null;  // genuine transport failure
    }
    return new Promise((resolve) => {
      const rid = `f8plan-${Date.now()}-${++f8PlanReqCounter}`;
      const timer = setTimeout(() => {
        pendingF8Plans.delete(rid);
        resolve(null);
      }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingF8Plans.set(rid, { resolve, timer });
      let endpointId = null;
      try { endpointId = getEndpointId(); } catch (e) { endpointId = null; }
      const frame = {
        action: 'f8_expansion_plan',
        request_id: rid,
        // Target THIS tab for the server's nested get_slice_group_config read.
        endpoint_id: endpointId,
        // Optional: when present the server prefers this group. Default null --
        // manual F8 no longer uses the active-group concept; instead it passes
        // the live search string below and the server derives the base prefixes
        // from it (the search box IS what produced the visible tree).
        group_id: groupId || null,
        // MANUAL-F8 OVERRIDE: the live Workflowy search query (or null when no
        // search is active). The server parses it into base slice prefixes
        // (postfix-stripped, de-duped); null => no base prefixes (global-never-
        // expand still applies). See _handle_f8_expansion_plan.
        search_string: (typeof searchString === 'string' && searchString.trim()) ? searchString : null,
        visible_tree: visibleTree || null,
      };
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
        pendingF8Plans.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // Collapse the subtree rooted at a UUID (the symmetric counterpart of
  // expandSubtreeSafeById's WF.expandItem). DEFENSIVE: the in-page Workflowy
  // global historically exposes WF.collapseItem(item) as the twin of
  // WF.expandItem(item), but the extension has never USED it before, so we
  // probe for it and FAIL LOUDLY (console error + return false) if it is
  // missing rather than silently no-op'ing — that loud failure is exactly the
  // signal Dan asked for to confirm the method name on the first live F8 test.
  // Unlike expand (which recurses to open every descendant), a single
  // WF.collapseItem on the plan's TOPMOST collapse target hides its whole
  // subtree in one call — which is precisely what the server's topmost-only
  // collapse sets intend.
  // @beacon[
  //   id=f8policy@collapse-subtree-root-by-id,
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=Defensive collapse helper for the F8 plan: resolves a UUID to a WF item and calls WF.collapseItem(item) if that API exists, else logs a loud console error and returns false (no silent no-op). Counterpart to expandSubtreeSafeById; collapsing a topmost target hides its whole subtree in one call.,
  // ]
  function collapseSubtreeRootById(id) {
    if (!id) return false;
    let item = null;
    try {
      item = WF.getItemById(id);
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 collapse: WF.getItemById threw for ${id}:`, e);
      return false;
    }
    if (!item) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 collapse: no WF item for ${id}`);
      return false;
    }
    if (typeof WF === 'undefined' || !WF || typeof WF.collapseItem !== 'function') {
      console.error(
        `[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 collapse: WF.collapseItem is not available — `
        + 'the F8 plan asked to collapse a node but this Workflowy build exposes no '
        + 'collapse API by that name. The plan\'s expand targets still ran; collapse '
        + 'targets were skipped. Confirm the correct collapse method name and update '
        + 'collapseSubtreeRootById.',
      );
      return false;
    }
    try {
      WF.collapseItem(item);
      return true;
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 collapse: WF.collapseItem threw for ${id}:`, e);
      return false;
    }
  }

  // Execute a server-returned F8 expansion plan over the live DOM, in the
  // mandated order: EXPAND → collapse_suppressed → collapse_deprecated (Dan,
  // July 2026, asymmetric-merge change). The client realizes the UUID sets
  // ONLY — it makes no policy decisions (the server already resolved cross-set
  // conflicts: Change 2 drops any expand target nested under a contraction, so
  // no expansion ever sits under a collapse). Expands reuse expandSubtreeSafeById
  // (recursive open) so a slice region is fully surfaced; collapses use the
  // single-call collapseSubtreeRootById (topmost-within-region target hides its
  // whole subtree).
  //
  // WHY EXPAND-FIRST NOW: under the new asymmetry a CONTRACTION may sit UNDER
  // an EXPANSION (expand a broad region, then suppress a few pockets inside it).
  // If collapse ran first and expand second, the recursive expand would re-open
  // the very pocket the collapse just hid. Expanding FIRST lays down the full
  // region; the subsequent collapses then carve out exactly the suppressed/
  // deprecated pockets and stick. A contraction with no expansion ancestor is
  // order-independent (nothing re-opens it). (This is the one-shot ordering;
  // the deferred scroll-into-view trigger model — expansions immediately,
  // contractions gated on their expansion ancestor completing — is a separate
  // future change and does not affect this one-shot path.)
  // @beacon[
  //   id=f8policy@execute-expansion-plan,
  //   slice_labels=slices,live-dom,
  //   kind=ast,
  //   comment=Mechanically apply a server F8 plan to the live DOM: expand (via expandSubtreeSafeById) FIRST, then collapse_suppressed then collapse_deprecated (via collapseSubtreeRootById), in that order. Expand-first so a contraction nested inside an expansion region survives (expanding first then collapsing the pocket sticks; the reverse would re-open it). Pure realizer of the returned UUID sets; no client-side policy. Logs any plan warnings.,
  // ]
  function executeF8ExpansionPlan(plan) {
    if (!plan || typeof plan !== 'object') return;
    const collapseSuppressed = Array.isArray(plan.collapse_suppressed) ? plan.collapse_suppressed : [];
    const collapseDeprecated = Array.isArray(plan.collapse_deprecated) ? plan.collapse_deprecated : [];
    const expand = Array.isArray(plan.expand) ? plan.expand : [];
    const warnings = Array.isArray(plan.warnings) ? plan.warnings : [];

    // Wrap the whole plan in one WF.editGroup when available so the batch of
    // expand/collapse mutations round-trips as a single Workflowy edit
    // (matching how the marker-tag toggle batches its WF.setItemName edit).
    // EXPAND FIRST, then collapse the (possibly nested) pockets.
    const applyAll = () => {
      expand.forEach((id) => expandSubtreeSafeById(id, DEFAULT_NEXUS_EXPAND_OPTIONS));
      collapseSuppressed.forEach((id) => collapseSubtreeRootById(id));
      collapseDeprecated.forEach((id) => collapseSubtreeRootById(id));
    };
    try {
      if (typeof WF !== 'undefined' && WF && typeof WF.editGroup === 'function') {
        WF.editGroup(applyAll);
      } else {
        applyAll();
      }
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 plan execution failed:`, e);
    }

    if (warnings.length) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 plan warnings:`, warnings);
    }
    console.log(
      `[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 plan executed: `
      + `collapse_suppressed=${collapseSuppressed.length}, `
      + `collapse_deprecated=${collapseDeprecated.length}, expand=${expand.length}.`,
    );
  }

  //
  // Build the NAME string for an F8 node so the server's tag parser
  // (extract_name_tags, which whitespace-splits and keeps '#'-prefixed tokens)
  // ALWAYS sees the node's tags as clean, space-separated '#tag' tokens.
  //
  // WHY THIS EXISTS (the bug it fixes): the docked-modal serializer uses
  // extractNodeName -> nameContainer.textContent. Workflowy renders a tag as a
  // <span class="contentTag" data-val="#tag">#<span class="contentTagText">tag
  // </span>...</span> widget; textContent does NOT guarantee a space between
  // the base name and the tag pill (nor between adjacent pills), so the tag can
  // arrive GLUED to the preceding word (e.g. "...organization# nexus--skills--
  // expand"). extract_name_tags then fails to recognize it as a '#'-token and
  // the node's slice/auto-expand tags are LOST -> F8 returns expand=0 even
  // though the tag is right there. The old client engine never hit this because
  // rowHasNexusExpandTag reads .contentTag data-val DIRECTLY. We do the same
  // here: take the plain base text, then HARVEST the authoritative tag tokens
  // from the .contentTag widgets' data-val (the exact source the proven F8
  // matcher used) and re-append them space-separated. Robust no matter how
  // textContent mangles spacing, and it reuses Workflowy's own tag contract.
  // @carto-group id=client-group-12 label="Client group twelve"

  // @beacon[
  //   id=f8policy@extract-name-with-tags-for-f8,
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=Build an F8 node's NAME string with its tags guaranteed space-separated and '#'-prefixed, by harvesting .contentTag data-val (the authoritative tag source rowHasNexusExpandTag uses) and appending them to the plain base text. Fixes the textContent tag-gluing bug where server-side extract_name_tags lost glued/'#'-less tags and F8 returned expand=0.,
  // ]
  function extractNodeNameWithTagsForF8(el) {
    const plain = (extractNodeName(el) || '').trim();
    // Collect the authoritative tag tokens from the rendered tag widgets.
    const tags = [];
    try {
      const tagEls = el.querySelectorAll(':scope > .name .contentTag');
      for (const tagEl of tagEls) {
        let val = (tagEl.getAttribute('data-val') || tagEl.textContent || '').trim();
        if (!val) continue;
        if (!val.startsWith('#')) val = `#${val}`;
        // Guard against a tag widget whose data-val is just '#'.
        if (val.length > 1) tags.push(val);
      }
    } catch (e) { /* non-fatal: fall back to whatever plain text holds */ }
    if (!tags.length) {
      // No rendered tag widgets (older/plain-text structures). The plain text
      // already contains any '#tag' tokens as written; return it as-is.
      return plain;
    }
    // Strip any tag tokens already embedded in the plain text so we don't
    // double-count them, then re-append the authoritative space-separated set.
    // We only strip tokens that EXACTLY equal one of the harvested tags (so we
    // never mangle base prose that merely contains a '#'); gluing is handled by
    // splitting on whitespace and dropping exact-match tag tokens.
    const tagSet = new Set(tags);
    const baseTokens = plain.split(/\s+/).filter((tok) => tok && !tagSet.has(tok));
    const base = baseTokens.join(' ');
    return (base ? `${base} ` : '') + tags.join(' ');
  }

  // Rewrite every node's NAME in an already-built tree to the tag-faithful
  // form (re-harvesting .contentTag data-val by UUID lookup) so the server's
  // extract_name_tags reliably sees slice/auto-expand tags. The proven GLIMPSE
  // extractors (extractSearchResults / extractChildren) use plain textContent
  // names (which can GLUE a tag pill to the preceding word); this post-pass
  // replaces those names without disturbing the (canonical) tree STRUCTURE the
  // extractors produced.
  // @beacon[
  //   id=f8policy@retag-tree-names-for-f8,
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=In-place post-pass over an extractSearchResults/extractChildren tree: for each node, look up its live DOM element by projectid and replace its name with extractNodeNameWithTagsForF8(el) so glued/'#'-less tags survive into the server's extract_name_tags. Structure (ids, parent nesting) is left exactly as the proven extractor produced it.,
  // ]
  function retagF8TreeNames(nodes) {
    if (!Array.isArray(nodes)) return;
    nodes.forEach((node) => {
      if (!node || !node.id) return;
      try {
        const el = document.querySelector(`div[projectid="${node.id}"]`);
        if (el) node.name = extractNodeNameWithTagsForF8(el);
      } catch (e) { /* leave the plain name if lookup fails */ }
      if (Array.isArray(node.children) && node.children.length) {
        retagF8TreeNames(node.children);
      }
    });
  }

  // Serialize the VISIBLE DOM subtree into the nested
  // { success, root:{id,name,note}, children:[...] } payload the F8 server
  // handler consumes.
  //
  // CRITICAL (the search-mode edge-mismatch fix): this DELEGATES to the SAME
  // proven extraction GLIMPSE uses (extractSearchResults when a Workflowy
  // search/tag filter is active, else extractChildren), then re-roots exactly
  // like extractDOMTree. Both of these correctly produce CANONICAL parent
  // nesting:
  //   * extractChildren walks real :scope > .children containers.
  //   * extractSearchResults reconstructs each matched node's TRUE ancestor
  //     chain by climbing real DOM ancestors (parentElement.closest), so the
  //     resulting parent_id edges match the /nodes-export cache.
  // The earlier hand-rolled ':scope > .children' walk did NOT do this: under
  // an active tag search Workflowy roots the rendered project at the top-level
  // "Home" node (whose projectid is EMPTY/None and which is absent from the
  // cache), and the naive child walk produced a tree whose edges diverged from
  // the canonical cache tree -> false visible_tree_cache_mismatch + a wrong
  // root. (Confirmed live: F8 DIAG showed rootId=None rootName="Home",
  // searchActive=true.) Delegating to the GLIMPSE path fixes both the root and
  // the ancestry. We then post-pass the names tag-faithfully (the GLIMPSE
  // extractors use plain textContent, which can glue tags) via retagF8TreeNames.
  // @beacon[
  //   id=f8policy@serialize-visible-tree-for-f8,
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=F8 visible-DOM serializer. Delegates to the proven GLIMPSE extraction (extractSearchResults under active search, else extractChildren) rooted like extractDOMTree, so parent nesting is CANONICAL and matches the /nodes-export cache even in search mode (fixes the rootId=None 'Home' + edge-mismatch bug). Then runs retagF8TreeNames so the server's extract_name_tags sees tag-faithful names. Returns {success, root:{id,name,note}, children}.,
  // ]
  function serializeVisibleTreeForF8(projectEl) {
    // Normalize the root id. Workflowy's synthetic "Home" mainTreeRoot wrapper
    // has NO real UUID; its projectid attribute comes through as the literal
    // string "None" (or "null"/"undefined"), NOT empty. Map those sentinels to
    // '' so the root is honestly "no id" -- the server then treats it as a
    // transparent container and roots at the real UUID-bearing child (e.g.
    // "🗡️ Workflowy Root"). We never walk ABOVE the visible root; we just skip a
    // no-UUID wrapper. (The server _node_id normalizer is the authoritative
    // backstop; this keeps the wire payload + diagnostics clean too.)
    const rawRootId = projectEl.getAttribute('projectid') || extractItemIdFromDomNode(projectEl) || '';
    const rootId = ['none', 'null', 'undefined'].includes(String(rawRootId).trim().toLowerCase())
      ? ''
      : rawRootId;
    const searchActive = (typeof isSearchActive === 'function') ? isSearchActive() : false;
    // Use the SAME proven extractors GLIMPSE uses (plain-name variant; we
    // retag below). These produce canonical ancestry in BOTH modes.
    const children = searchActive
      ? extractSearchResults(projectEl, false)
      : extractChildren(projectEl, false);
    // Tag-faithful name post-pass over the canonical tree (root + all nodes).
    retagF8TreeNames(children);
    const rootName = extractNodeNameWithTagsForF8(projectEl);
    const rootNote = extractNodeNote(projectEl) || '';
    return {
      success: true,
      root: { id: rootId, name: rootName, note: rootNote },
      children: children,
    };
  }

  // Resolve the DOM root F8 should operate on. IMPORTANT: this must be the
  // currently-ZOOMED Workflowy root, NOT the focused/hovered/preview node.
  //
  // BUG THIS PREVENTS (Dan live test): runF8Expansion originally reused the
  // Markdown modal's resolveCurrentPreviewNode(), which prefers the focused
  // element / last mouse-hovered node. If the user hovered the collapsed
  // #...--expand node and pressed F8, that node became the serialized ROOT.
  // The server's Phase 2 deliberately discards root_id from every operation set
  // ("root is anchor, not op target"), so the node was correctly detected as
  // auto-expand and then immediately discarded -> expand=0. The old F8 engine
  // scanned the whole visible DOM, so the server path must root at the zoomed
  // view just like GLIMPSE's extractDOMTree('__current_zoom__') path.
  // @beacon[
  //   id=f8policy@resolve-f8-visible-root,
  //   slice_labels=live-dom,
  //   kind=ast,
  //   comment=Resolve the DOM root for server-driven F8: prefer div.project.root[projectid] (the currently zoomed Workflowy root), falling back to the first visible project row. Deliberately does NOT use resolveCurrentPreviewNode, because rooting at the hovered/focused #...--expand node makes Phase 2 discard that node as root and yields expand=0.,
  // ]
  function resolveF8VisibleRootNode() {
    const zoomRoot = document.querySelector('div.project.root[projectid]');
    if (zoomRoot) return zoomRoot;
    return document.querySelector('div[projectid]');
  }

  // The live F8 keypress action: serialize the currently-ZOOMED visible
  // subtree, round-trip to the server for the expansion plan, then execute it.
  // Roots at resolveF8VisibleRootNode() (same mental root as GLIMPSE), NOT the
  // focused/hovered modal preview node. Serializes with serializeVisibleTreeForF8
  // (tag-faithful), and sends it. No fallback: on transport failure or a
  // server-reported validation error we surface the problem loudly (console + a
  // transient hover note) rather than silently running the old client-side
  // expander.
  // @beacon[
  //   id=f8policy@run-f8-expansion,
  //   slice_labels=slices,live-dom,
  //   kind=ast,
  //   comment=Top-level F8 keypress entry point (server-driven): resolve the currently-zoomed Workflowy root (resolveF8VisibleRootNode), serialize its visible DOM subtree tag-faithfully (serializeVisibleTreeForF8), await ensureSocketReady, request the server expansion plan (requestF8ExpansionPlan), and execute it (executeF8ExpansionPlan). Fail-loud, no client-side policy, no fallback.,
  // ]
  async function runF8Expansion() {
    const rootEl = resolveF8VisibleRootNode();
    if (!rootEl) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8: no visible zoom/root node found to expand.`);
      return;
    }
    let payload = null;
    try {
      // Tag-faithful serializer (NOT the modal's) so the server's
      // extract_name_tags reliably sees slice/auto-expand tags even when
      // Workflowy's textContent glues a tag pill to the preceding word.
      payload = serializeVisibleTreeForF8(rootEl);
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8: failed to serialize visible tree:`, e);
      return;
    }
    // DIAGNOSTIC (informational): log the root the serializer picked + a
    // compact flattened view of the serialized tree (each node's id, name,
    // and its DOM-derived parent), plus whether Workflowy search is active.
    // This lets us compare the DOM serialization directly against the
    // server's cache-parent diagnostic to find any nesting divergence.
    try {
      const searchActive = (typeof isSearchActive === 'function') ? isSearchActive() : null;
      const flat = [];
      (function walk(node, parentId, depth) {
        if (!node) return;
        flat.push({ id: node.id, parent: parentId, depth, name: node.name });
        (node.children || []).forEach((ch) => walk(ch, node.id, depth + 1));
      })(payload.root ? { id: payload.root.id, name: payload.root.name, children: payload.children } : null, null, 0);
      console.log(
        `[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 DIAG (client): searchActive=${searchActive} `
        + `rootId=${payload.root && payload.root.id} rootName=${JSON.stringify(payload.root && payload.root.name)} `
        + `serializedNodeCount=${flat.length}`,
      );
      // Per-node serialized-tree dump is VERBOSE console spam (hundreds of
      // lines on a large slice). Gate it behind an opt-in flag so the default
      // F8 keypress logs only the one-line summary above. Enable on demand via
      //   window.__GLIMPSE_F8_DIAG_VERBOSE = true;
      // (or set GLIMPSE_F8_DIAG_VERBOSE in the closure) before pressing F8.
      const _f8DiagVerbose = (typeof window !== 'undefined' && window.__GLIMPSE_F8_DIAG_VERBOSE === true)
        || (typeof GLIMPSE_F8_DIAG_VERBOSE !== 'undefined' && GLIMPSE_F8_DIAG_VERBOSE === true);
      if (_f8DiagVerbose) {
        console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 DIAG (client) serialized tree (id | parent | depth | name):`);
        flat.slice(0, 80).forEach((r) => {
          console.log(`   ${r.id} | ${r.parent} | d${r.depth} | ${JSON.stringify(r.name)}`);
        });
        if (flat.length > 80) console.log(`   ... (${flat.length - 80} more)`);
      }
    } catch (e) { /* diagnostic best-effort */ }
    // MANUAL-F8 OVERRIDE (Dan, July 2026): read the LIVE Workflowy search
    // string and send it to the server so the slice's base prefixes are derived
    // from the search box (what actually produced this visible tree) -- NOT from
    // any stored/active slice group. This is the fix for the active-group vs.
    // search-box divergence that collapsed source under a single-tag group.
    // null/empty => no search active => server uses NO base prefixes (global-
    // never-expand still applies). WF.currentSearchQuery() is the authoritative
    // live query; fall back to null on any failure (server treats null as 'no
    // search'). We do NOT pass a group_id (the active-group concept is retiring).
    let searchString = null;
    try {
      if (typeof WF !== 'undefined' && WF && typeof WF.currentSearchQuery === 'function') {
        const q = WF.currentSearchQuery();
        searchString = (typeof q === 'string' && q.trim()) ? q : null;
      }
    } catch (e) { searchString = null; }
    let result = null;
    try {
      result = await requestF8ExpansionPlan(payload, null, searchString);
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8: expansion-plan request threw:`, e);
      result = null;
    }
    // DIAGNOSTIC (informational): dump the server's edge diagnostic so we can
    // see exactly which DOM edges (if any) diverge from the cache parent_id.
    try {
      if (result && result.edge_diagnostic) {
        const ed = result.edge_diagnostic;
        const em = ed.edge_mismatches || [];
        const ms = ed.missing || [];
        console.log(
          `[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 DIAG (server): checked=${ed.checked} `
          + `edge_mismatches=${em.length} missing=${ms.length} `
          + `rootId=${ed.root_id} rootName=${JSON.stringify(ed.root_name)}`,
        );
        if (em.length) {
          console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 DIAG (server) EDGE MISMATCHES:`);
          em.slice(0, 25).forEach((row) => {
            console.warn(
              `   node=${row.node} ${JSON.stringify(row.node_name)} | `
              + `DOM parent=${row.dom_parent} ${JSON.stringify(row.dom_parent_name)} | `
              + `CACHE parent=${row.cache_parent} ${JSON.stringify(row.cache_parent_name)}`,
            );
          });
        }
        if (ms.length) {
          console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 DIAG (server) MISSING (UUID not in cache):`, ms.slice(0, 25));
        }
      }
    } catch (e) { /* diagnostic best-effort */ }
    // DEFINITIVE DIAGNOSTIC (temporary -- F8 over-collapse hunt): print the
    // server's plan_diag (resolved group/prefixes/global + the NAMED collapse
    // and expand targets) to the page console. This is the smoking-gun view:
    // it names exactly which node each collapse target is. Remove once the
    // over-collapse cause is confirmed (paired with server.py plan_diag).
    try {
      if (result && result.plan_diag) {
        const pd = result.plan_diag;
        console.log(
          `[GLIMPSE Cache v${GLIMPSE_VERSION}] F8 PLAN-DIAG (server): `
          + `group=${JSON.stringify(pd.group_name)} (${pd.group_id}) `
          + `active_prefixes=${JSON.stringify(pd.active_prefixes)} `
          + `auto=${JSON.stringify(pd.auto_expand_postfix)} `
          + `suppress=${JSON.stringify(pd.suppress_postfix)} `
          + `deprecated=${JSON.stringify(pd.deprecated_postfix)} `
          + `global_never_expand=${JSON.stringify(pd.global_never_expand)}`,
        );
        ['collapse_suppressed', 'collapse_deprecated', 'expand'].forEach((bucket) => {
          const rows = (pd[bucket] || []);
          rows.forEach((r) => {
            console.log(`   [${bucket}] ${r.uuid} | ${JSON.stringify(r.name)}`);
          });
        });
      }
    } catch (e) { /* diagnostic best-effort */ }
    if (!result) {
      // Genuine transport failure (cold socket / timeout). Fail loud, no
      // fallback (per the one-source-of-truth architecture decision).
      const msg = 'F8: GLIMPSE server unavailable (could not compute the expansion plan). '
        + 'Reconnect / wait for the broker and press F8 again.';
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ${msg}`);
      try { showTransientHoverText(rootEl, msg, 6000); } catch (e) { /* best-effort */ }
      return;
    }
    if (result.success !== true) {
      // Server-reported failure (e.g. Phase-0 visible_tree_cache_mismatch).
      // Surface it loudly; the user refreshes the nodes cache and retries.
      const detail = result.message || result.error || 'unknown error';
      const msg = `F8: server could not compute the expansion plan (${detail}).`;
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ${msg}`, result);
      try { showTransientHoverText(rootEl, msg, 7000); } catch (e) { /* best-effort */ }
      return;
    }
    executeF8ExpansionPlan(result);
  }

  // Fire a render_markdown_modal request and return a Promise that resolves
  // with the server result (or null on cold socket / timeout). Copies the
  // requestBulkF12p3Verdict promise/correlation pattern, but mints a
  // CLIENT-side request_id (the broker echoes it back so the reply returns to
  // this tab). mode is 'snapshot' (all rows) or 'single' (one focus_leaf row).
  // STEP-1 ARCHITECTURE FIX (Dan, 2026-06-22): use the SAME hardened cold-
  // service-worker readiness model as F12/F9 (ensureSocketReady) instead of
  // the old fail-fast `ws.readyState !== OPEN -> null` check. The page-side
  // BridgeSocket is only a MIRROR of the MV3 service worker's real socket; a
  // momentarily CLOSED/CONNECTING mirror does NOT mean the broker/server are
  // down — the SW can wake + reconnect within a beat (and background.js even
  // queues outbound frames during the cold window). The previous immediate
  // `resolve(null)` is exactly what painted a spurious 'GLIMPSE server
  // unavailable' in the dock while a sibling action (e.g. refresh-cache) that
  // DID await readiness worked fine. So: await ensureSocketReady FIRST; only a
  // genuine reconnect failure (or a real send throw / 12s reply timeout) now
  // resolves null. Returns null ONLY on a true transport failure; a server
  // that REPLIES carries its own success/cache_stale/root_matched fields.
  // @beacon[
  //   id=glimpse-md-dock@request-server-render,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Fire a render_markdown_modal WS request (client-minted request_id) and resolve with the server-composed Markdown result, or null on cold-socket/timeout so the caller can show the server-unavailable error in the dock. Supports DOM modal modes snapshot (all rows), rows_only (server-authored row list for captured tree), single (one focus_leaf row), and rows (frozen-DOM multi-select covering render with focus={mode:'rows'}).,
  // ]
  async function requestMarkdownModalRender(opts) {
    const o = opts || {};
    mdTrace('reqRender.enter', { reqMode: o.mode || 'single', focusLeaf: o.focusLeaf || null });
    // Wake the SW + await a live socket (up to ~4s) before deciding it is down.
    let ready = false;
    try {
      ready = await ensureSocketReady(4000);
    } catch (e) {
      ready = !!(ws && ws.readyState === WebSocket.OPEN);
    }
    mdTrace('reqRender.ensureSocketReady', { ready });
    if (!ready || !ws || ws.readyState !== WebSocket.OPEN) {
      // Genuine transport failure: the reconnect did not establish a live
      // socket within the window. Caller treats null as 'transport down'.
      mdTrace('reqRender.transportDown_returnNull', { reqMode: o.mode || 'single' });
      return null;
    }
    return new Promise((resolve) => {
      const rid = `mdmodal-${Date.now()}-${++modalRenderReqCounter}`;
      const timer = setTimeout(() => {
        mdTrace('reqRender.timeout12s_resolveNull', { rid, reqMode: o.mode || 'single' });
        pendingModalRenders.delete(rid);
        resolve(null);
      }, INTERACTIVE_WS_REPLY_TIMEOUT_MS);
      pendingModalRenders.set(rid, { resolve, timer });
      const frame = {
        action: 'render_markdown_modal',
        request_id: rid,
        root_uuid: o.rootUuid || '',
        mode: o.mode || 'single',
        visible_tree: o.visibleTree || null,
      };
      if (o.mode === 'single') {
        frame.focus_leaf = o.focusLeaf || '';
        // OCCURRENCE-EXACT focus (sorted DOM): root-first ancestor chain up to
        // (not incl.) focus_leaf, so the server builds the option-Y path for
        // THIS occurrence rather than an ambiguous parent-chain walk. Only sent
        // when present (the sorted path); absent => server uses the legacy walk.
        if (Array.isArray(o.focusAncestorPath)) {
          frame.focus_ancestor_path = o.focusAncestorPath;
        }
        // OCCURRENCE-EXACT focus (sorted DOM): the clicked row's occurrence
        // ordinal, so the server resolves the EXACT index path among repeated
        // (uuid, ancestor_path) re-emissions (symptom-#5 fix). Only sent when
        // a finite number is supplied; absent => server defaults to 0 (correct
        // on the unsorted path where uuid is unique).
        if (Number.isFinite(o.focusOccurrence)) {
          frame.focus_occurrence = o.focusOccurrence;
        }
      } else if (o.mode === 'rows') {
        // MULTI-SELECT (frozen DOM): forward the canonical rows-focus object
        // {mode:'rows', rows:[{uuid, ancestor_path, occurrence}, ...]} so the
        // server's _glimpse_dispatch_dom_capture composes the minimal covering
        // subtree from the captured tree. The captured tree is sent as
        // visible_tree (the existing DOM-modal payload field); the focus lives
        // in its own field so the server's mode='rows' branch can route it
        // straight to _glimpse_dispatch_dom_capture.
        if (o.focus && typeof o.focus === 'object' && o.focus.mode === 'rows') {
          frame.focus = o.focus;
        }
      }
      const mc = getMdPreviewMaxChars();
      if (Number.isFinite(mc)) frame.max_chars = mc;
      // TIMESTAMP SORT: forward the current dock sort selection so the server
      // composer reorders identically for snapshot + single (and matches
      // GLIMPSE). 'none' is sent as no sort_by (server treats absent/None as
      // unsorted = current behavior).
      const _sortBy = getMdPreviewSortBy();
      if (_sortBy === 'created' || _sortBy === 'modified') {
        frame.sort_by = _sortBy;
        frame.sort_direction = getMdPreviewSortDir();
      }
      // HEADINGS-ONLY + `since` (Dan, 2026): forward the two dock ribbon knobs
      // on every DOM-modal render, exactly like the sort above. headings_only
      // is generic; `since` is validated + applied SERVER-side (it needs a
      // sort, and 'curated' is slice-only -> the server replies since_error,
      // surfaced by the ribbon). Sent verbatim; the server owns validity.
      if (getMdPreviewHeadingsOnly()) frame.headings_only = true;
      const _since = getMdPreviewSince();
      if (_since) frame.since = _since;
      try {
        ws.send(JSON.stringify(frame));
        mdTrace('reqRender.sent', { rid, reqMode: o.mode || 'single' });
      } catch (e) {
        mdTrace('reqRender.sendThrew_resolveNull', { rid, err: (e && e.message) || String(e) });
        pendingModalRenders.delete(rid);
        try { clearTimeout(timer); } catch (e2) { /* ignore */ }
        resolve(null);
      }
    });
  }

  // Render a server-composed Markdown string (or the empty/no-content case)
  // into the bottom region, applying the truncation footer + Copy-MD source
  // sync exactly like the local path. Shared by the cache-hit, single-render,
  // and frozen-from-server code paths.
  // @beacon[
  //   id=md-dock@apply-server-markdown,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=THE success-paint primitive for the docked modal: renders a server-composed Markdown STRING into the bottom pane (truncation footer + Copy-MD source sync), sets dockedRenderedGoodUuid + dockedPaneHasGoodContent so a later transport failure preserves last-known-good, and returns true iff it painted non-empty. The single place 'good content is now on screen' is recorded; shared by the slice-snapshot, DOM-snapshot, DOM-single, and frozen code paths. Beaconed for the async-render-correctness slice (it is the paint half of the render-generation model + the intended success sink alongside renderDockedSelectionLocal).,
  // ]
  function applyDockedServerMarkdown(markdown, truncated) {
    if (!dockedRenderEl) return;
    let composed = markdown || '';
    if (composed && truncated) {
      composed += '\n\n---\n\n*… preview truncated (exceeds '
        + getMdPreviewMaxChars().toLocaleString()
        + ' chars; raise the limit in the options page, or collapse subtrees to narrow it).*';
    }
    if (composed && composed.trim()) {
      dockedRenderEl.innerHTML = composedMarkdownToHtml(composed);
      dockedRenderEl.scrollTop = 0;
      setDockedRenderedSource(composed);
      // ISSUE-2 GUARD: record that the pane now holds GOOD content for the
      // currently-selected row, so a later late/null reply for this same row
      // does not wipe it with the server-unavailable error.
      {
        const selRow = dockedListRows[dockedSelectedIndex];
        dockedRenderedGoodUuid = (selRow && selRow.uuid) || null;
      }
      // The pane now holds good content: transport failures must preserve it.
      dockedPaneHasGoodContent = true;
      mdTrace('applyServerMd.paintedGood', { len: composed.length, truncated: !!truncated });
      return true;
    }
    mdTrace('applyServerMd.emptyComposed_returnFalse');
    return false;
  }

  // Show / hide the modal's server-render warning bar (reuses the docked
  // warning element). RED for a root-UUID mismatch (cannot render at all),
  // YELLOW for cache staleness (rendered best-effort, classification may be
  // approximate). Cleared when neither condition holds. Independent of the
  // scroll-to-bottom virtualization warning (updateDockedWarning), which still
  // runs; whichever sets the bar last wins, and we only set it when we have a
  // server signal to show.
  function applyDockedServerWarning() {
    if (!dockedWarnEl) return;
    // HIGHEST PRIORITY: a `since` validation refusal. The server declined to
    // render (invalid since/sort/slice combination), so this must be shown
    // over the staleness/root bars -- the user needs to fix the combination
    // before anything renders. Learn-by-doing: the message names the rule.
    if (dockedServerSinceError) {
      mdTrace('serverWarn.sinceError_shown');
      dockedWarnEl.textContent = '\u26A0 ' + dockedServerSinceError;
      dockedWarnEl.style.display = 'block';
      return true;
    }
    // INFORMATIONAL: a valid EMPTY `since` window (nothing newer than the
    // pivot / curation cursor caught up). Not an error -- render is empty by
    // design -- but tell the user why the document is blank.
    if (dockedSinceEmptyWindow) {
      mdTrace('serverWarn.sinceEmptyWindow_shown');
      dockedWarnEl.textContent = '\u2139\uFE0F `since` window is empty \u2014 nothing falls within '
        + 'it (for "curated", the curation cursor has caught up). Widen the '
        + 'window, clear `since`, or curate more.';
      dockedWarnEl.style.display = 'block';
      return true;
    }
    if (!dockedServerRootMatched) {
      mdTrace('serverWarn.rootMismatch_shown');
      dockedWarnEl.textContent = '\u26D4 The server could not match this modal root UUID in '
        + 'the nodes cache (cannot match root UUID). Refresh the nodes cache, or re-root the modal.';
      dockedWarnEl.style.display = 'block';
      return true;
    }
    if (dockedServerCacheStale) {
      mdTrace('serverWarn.cacheStale_shown');
      dockedWarnEl.textContent = '\u26A0 Workflowy was edited since the last cache refresh; '
        + 'classification may be approximate \u2014 freeze + refresh the modal, or refresh the '
        + 'nodes cache for exact results.';
      dockedWarnEl.style.display = 'block';
      return true;
    }
    return false;
  }

  // Capture the `since` validation/empty-window signal from ANY modal render
  // reply (DOM or slice; snapshot, single, or apply). Centralized so every
  // reply path updates the two module flags identically:
  //   • On a since_error refusal (success:false + since_error): stash the
  //     human error string -> applyDockedServerWarning paints the yellow bar
  //     (top priority) and the render is (correctly) not shown.
  //   • On any other reply: clear the error, and record empty_window (a valid
  //     empty result) so applyDockedServerWarning shows the informational note.
  // Also repaints the footer so its `since` mode text stays honest. Returns
  // true iff a since_error was captured (caller may early-out on refusal).
  // @beacon[
  //   id=glimpse-md-dock@capture-since-fields,
  //   role=function captureSinceFieldsFromResult(result),
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Centralized capture of the `since` validation/empty-window signal from ANY docked-modal render reply (DOM or slice; snapshot, single, apply, refresh). On a since_error refusal (success:false + since_error) it stashes the human error string into dockedServerSinceError so applyDockedServerWarning paints the yellow bar at TOP priority (the render was refused -- supersedes the staleness/root bars); otherwise it clears the error and records empty_window (a VALID empty result -> an informational note, not an error). Also repaints the fine-print footer. Returns true iff a since_error was captured so callers can early-out (avoid the local-render fallback that would show stale content instead of teaching the invalid combination).,
  // ]
  function captureSinceFieldsFromResult(result) {
    const hasSinceError = !!(result && result.since_error);
    dockedServerSinceError = hasSinceError
      ? String(result.error || 'Invalid `since` combination.')
      : '';
    dockedSinceEmptyWindow = !!(result && result.empty_window);
    try { if (typeof dockedStatusFooterRefresh === 'function') dockedStatusFooterRefresh(); } catch (e) { /* ignore */ }
    return hasSinceError;
  }

  // Rebuild dockedListRows from the SERVER-supplied rows whenever the server
  // returned any, so the top-half flat tree list mirrors the SAME document the
  // bottom half renders. Returns true iff it rebuilt the list from server rows
  // (caller then need not / should not re-render from the DOM walk).
  //
  // PHASE 0 (Dan 2026 -- pre-multi-select row-identity consolidation): this
  // function used to be gated on `getMdPreviewSortBy() !== 'none'` and named
  // applySortedServerRows -- it adopted server rows ONLY under a timestamp
  // sort, and the UNSORTED case kept a browser DOM-walk list. That two-regime
  // seam is retired: the server now emits `rows` (via the shared row-identity
  // authority _build_modal_rows) for EVERY snapshot, sorted or not, so the
  // client adopts them universally. The sort GATE is therefore GONE; we adopt
  // whenever dockedServerRows is present. The DOM walk (buildFlatVisibleNodeList)
  // survives ONLY as the cold-socket / no-server-rows fallback. A thin
  // applySortedServerRows alias is kept below so existing call sites (incl. the
  // frozen-single path) need no churn.
  //
  // The server rows carry the occurrence-exact identity triple + {depth, name}
  // (order + structure). The per-row icon `kind`, the has-hidden-children halo
  // `collapsed`, and the scroll-proof `el` anchor remain BROWSER-LOCAL and are
  // re-derived from the LIVE DOM keyed by uuid (child visibility is a DOM
  // concern). A server row whose uuid is not in the DOM (a straddled ancestor
  // off-screen, or a node the intersection-prune dropped under staleness)
  // simply gets kind 'none' / no halo / no `el` -- harmless, purely cosmetic.
  // NOTE repeated ancestors: the trie-merge re-emits a straddled ancestor, so
  // the SAME uuid can appear in MULTIPLE server rows; selection is index-based
  // and lookups use the (uuid, ancestor_path, occurrence) triple, so duplicates
  // are fine.
  // @beacon[
  //   id=glimpse-md-dock@apply-server-rows,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Phase 0 universal row adoption: whenever the server returned ordered rows (now EVERY snapshot, sorted or not), rebuild the docked top-half flat list from them -- the ONE server-authored occurrence-exact (uuid, ancestor_path, occurrence) row contract -- instead of the browser DOM walk; re-derives the browser-local per-row icon kind + hidden-children halo + el anchor from the live DOM keyed by uuid. Returns false only when there are NO server rows (cold socket), where the caller falls back to buildFlatVisibleNodeList. Supersedes the old sort-gated applySortedServerRows (kept as a thin alias).,
  // ]
  function applyServerRenderRows(projectEl) {
    if (!Array.isArray(dockedServerRows) || !dockedServerRows.length) return false;
    // Index the live DOM walk by uuid for kind/collapsed/el carry-over. (First
    // occurrence wins; that is sufficient for the cosmetic icon/halo + the
    // scroll-proof `el` anchor.)
    const domByUuid = new Map();
    try {
      const domRows = projectEl ? buildFlatVisibleNodeList(projectEl) : [];
      domRows.forEach((r) => { if (r && r.uuid && !domByUuid.has(r.uuid)) domByUuid.set(r.uuid, r); });
    } catch (e) { /* best-effort: fall back to bare server rows */ }
    dockedListRows = dockedServerRows.map((sr) => {
      const dom = domByUuid.get(sr.uuid) || null;
      return {
        uuid: sr.uuid,
        depth: (typeof sr.depth === 'number') ? sr.depth : (dom ? dom.depth : 0),
        text: (sr.name != null ? String(sr.name) : (dom ? dom.text : '')),
        el: dom ? dom.el : null,
        kind: dom ? dom.kind : 'none',
        collapsed: dom ? dom.collapsed : false,
        // TIMELINE/HOVER (Feature 1+2): node's own created/modified epoch-secs
        // (server-joined from the /nodes-export cache). Presentation-only row
        // metadata for the hover tooltip + leaf-driven day-change separators;
        // never part of selection/occurrence identity.
        created: (typeof sr.created === 'number') ? sr.created : null,
        modified: (typeof sr.modified === 'number') ? sr.modified : null,
        // Carry the (uuid, ancestor_path, occurrence) identity triple so a
        // SORTED DOM row click looks up the snapshot by the row-key (uuid is
        // NOT unique once the trie-merge re-emits a straddled ancestor) and the
        // single-mode path requests the EXACT occurrence. Absent on the
        // unsorted DOM-walk list (where uuid is unique), which is correct.
        ancestor_path: Array.isArray(sr.ancestor_path) ? sr.ancestor_path : [],
        occurrence: (function () { try { return parseInt(sr.occurrence, 10) || 0; } catch (e) { return 0; } })(),
      };
    });
    renderDockedList();
    return true;
  }

  // Backward-compatible alias (Phase 0). Historically the sort-gated adopter;
  // now a pass-through to the universal applyServerRenderRows so every existing
  // call site (the prepare/refresh/show paths + the frozen-single reorder
  // block) keeps working unchanged while adopting server rows in BOTH orders.
  function applySortedServerRows(projectEl) {
    return applyServerRenderRows(projectEl);
  }

  // FIX 2 corollary (⑥b): the FROZEN-DOM-SINGLE twin of applySortedServerRows.
  // When a sort is active in FROZEN-DOM-SINGLE mode, rebuild the top-half flat
  // list from the server-supplied ordered rows for the CAPTURED tree
  // (dockedFrozenSingleRows), so the frozen top list matches the sorted bottom
  // pane and each row carries its (uuid, ancestor_path, occurrence) triple for
  // the occurrence-exact per-row single render. Cosmetic icon `kind` / halo /
  // `el` are opportunistically carried from the live DOM keyed by uuid (may be
  // absent while frozen — harmless; the frozen-single render path does NOT
  // depend on `el`). Returns true iff it rebuilt the list; false (no-op) when
  // unsorted / no rows, so the caller keeps the plain captured-tree order.
  // @beacon[
  //   id=glimpse-md-dock@apply-frozen-single-sorted-rows,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=FROZEN-DOM-SINGLE twin of applySortedServerRows (FIX 2 corollary). Rebuilds the docked top-half list from the server rows-only ordering of the captured frozen tree so a frozen sort's top list mirrors the bottom pane; carries the (uuid, ancestor_path, occurrence) triple for occurrence-exact per-row single renders. No-op (false) when unsorted / no rows.,
  // ]
  function applyFrozenSingleSortedRows(projectEl) {
    // NOTE: NOT gated on an active sort. The rows_only server response ALWAYS
    // returns rows for the captured tree (sorted OR document order), so we
    // apply them whenever present — that is what makes a sort<->none toggle in
    // frozen-single mode always yield a correct top-half list.
    if (!Array.isArray(dockedFrozenSingleRows) || !dockedFrozenSingleRows.length) return false;
    const domByUuid = new Map();
    try {
      const domRows = projectEl ? buildFlatVisibleNodeList(projectEl) : [];
      domRows.forEach((r) => { if (r && r.uuid && !domByUuid.has(r.uuid)) domByUuid.set(r.uuid, r); });
    } catch (e) { /* best-effort: fall back to bare server rows */ }
    dockedListRows = dockedFrozenSingleRows.map((sr) => {
      const dom = domByUuid.get(sr.uuid) || null;
      return {
        uuid: sr.uuid,
        depth: (typeof sr.depth === 'number') ? sr.depth : (dom ? dom.depth : 0),
        text: (sr.name != null ? String(sr.name) : (dom ? dom.text : '')),
        el: dom ? dom.el : null,
        kind: dom ? dom.kind : 'none',
        collapsed: dom ? dom.collapsed : false,
        // TIMELINE/HOVER (Feature 1+2): node's own created/modified epoch-secs.
        created: (typeof sr.created === 'number') ? sr.created : null,
        modified: (typeof sr.modified === 'number') ? sr.modified : null,
        ancestor_path: Array.isArray(sr.ancestor_path) ? sr.ancestor_path : [],
        occurrence: (function () { try { return parseInt(sr.occurrence, 10) || 0; } catch (e) { return 0; } })(),
      };
    });
    renderDockedList();
    return true;
  }

  // FIX 2 corollary (⑥b): re-fetch the ROWS-ONLY ordering for the captured
  // frozen tree when the sort / `since` changes WHILE in FROZEN-DOM-SINGLE
  // mode, then rebuild the top list + re-render the selected row. This is the
  // frozen-single analogue of the DOM path's 'sort change -> refreshDocked
  // MarkdownPanel'. It is O(N) server-side (rows-only, no per-row compose), so
  // it never reintroduces the freeze hang. Best-effort + non-throwing.
  //
  // GENERALIZED (render_spec="modal" DOM-frozen mod #4): renamed from
  // refreshFrozenSingleAfterSortChange. A frozen-DOM view change (sort / since
  // / headings) must NEVER re-walk the live DOM (refreshDockedMarkdownPanel) --
  // that would destroy the frozen state and, worse, compose from a DIFFERENT
  // tree than the one the dock is pinned over. So this composes/rows-only from
  // the PINNED captured tree for EITHER frozen-DOM sub-mode:
  //   • above-threshold (already FROZEN-DOM-SINGLE): use its captured tree;
  //   • below-threshold (snapshot): PROMOTE it into frozen-single mode using
  //     the retained snapshot-INPUT tree (frozenDomCapturedTree()), so the new
  //     sort/since is honored by on-demand per-row renders from that same tree
  //     (the snapshot map does not re-sort). This is the ONE frozen-DOM view-
  //     change path (mod #4).
  async function refreshFrozenDomAfterViewChange() {
    // Promote a below-threshold frozen-DOM dock into frozen-single mode so the
    // captured tree drives the render (never the live DOM).
    if (!dockedFrozenSingleActive) {
      const captured = frozenDomCapturedTree();
      if (!captured || !captured.tree) return;  // not frozen-DOM: nothing to do
      dockedFrozenSingleActive = true;
      dockedFrozenSingleTree = captured.tree;
      dockedFrozenSingleRootUuid = captured.rootUuid || '';
      dockedFrozenSingleRows = null;
    }
    if (!dockedFrozenSingleActive || !dockedFrozenSingleTree) return;
    const projectEl = dockedFrozenSingleRootUuid
      ? document.querySelector(`div[projectid="${dockedFrozenSingleRootUuid}"]`)
      : (dockedRootUuid ? document.querySelector(`div[projectid="${dockedRootUuid}"]`) : null);
    const selUuidBefore = (dockedListRows[dockedSelectedIndex] || {}).uuid || null;
    // Re-fetch rows-only for the captured tree under the NEW sort/since (the
    // server returns document-order rows when the sort is 'none', so a
    // sort<->none toggle is handled by the same fetch — no special case). A
    // since_error refusal (bad token) paints the yellow bar and leaves the
    // current view. This is O(N) server-side (no per-row compose) — no hang.
    const rowsResult = await requestMarkdownModalRender({
      rootUuid: dockedFrozenSingleRootUuid || dockedRootUuid || '',
      visibleTree: dockedFrozenSingleTree,
      mode: 'rows_only',
    });
    // If the user unfroze while this was in flight, drop it.
    if (!dockedFrozen || !dockedFrozenSingleActive) { applyDockedServerWarning(); return; }
    if (captureSinceFieldsFromResult(rowsResult)) { applyDockedServerWarning(); return; }
    if (rowsResult && rowsResult.success && Array.isArray(rowsResult.rows)) {
      dockedFrozenSingleRows = rowsResult.rows;
      dockedServerCacheStale = !!rowsResult.cache_stale;
      dockedServerRootMatched = rowsResult.root_matched !== false;
    }
    let idx = 0;
    if (applyFrozenSingleSortedRows(projectEl)) {
      if (selUuidBefore) {
        const f = dockedListRows.findIndex(r => r.uuid === selUuidBefore);
        if (f >= 0) idx = f;
      }
      setDockedSelection(idx, true);
    } else {
      setDockedSelection(dockedSelectedIndex >= 0 ? dockedSelectedIndex : 0, true);
    }
    applyDockedServerWarning();
  }

  // (Historical name: refreshFrozenSingleAfterSortChange -- all call sites now
  // call refreshFrozenDomAfterViewChange directly after the mod #4 generalization.)

  // Prepare the server-render strategy for the CURRENT docked root. Called on
  // root-set and on Refresh. Serializes the visible tree, measures it, and:
  //   • total <= threshold  -> ask the server for a SNAPSHOT (all rows),
  //     cache it (dockedServerRenderMode='snapshot'); row clicks are instant.
  //   • total >  threshold  -> mode='single'; each selection does one server
  //     round trip (handled in renderDockedMarkdownForSelection).
  //   • cold socket / null  -> mode='local'; renderDockedSelectionLocal shows
  //     a clear server-unavailable error in the dock (no local composition).
  // Returns a Promise resolving when the strategy is established (so callers
  // can render the initial selection afterward). Best-effort + non-throwing.
  // @beacon[
  //   id=glimpse-md-dock@prepare-server-render,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Per-root-set/refresh: measure the visible tree and choose snapshot (pre-render all rows, cached) vs single (render-on-demand) vs local (cold-socket fallback); records cache_stale/root_matched for the warning bars. RENDER-GENERATION PARTICIPANT: bumps the shared monotonic dockedRenderGeneration on each prepare intent and gates its own snapshot install on it, so a superseded prepare cannot clobber a newer root's strategy. This is the DOM-render half of the ONE shared supersession clock the slice/push paint path also rides (see dockedRenderGeneration + displaySliceInDock). Tagged f8-expand so it surfaces in the async-render-correctness slice.,
  // ]
  async function prepareDockedServerRender(projectEl) {
    dockedServerRenderCache = null;
    dockedServerRenderMode = 'local';
    // Clear any prior sorted tree-view rows; repopulated below ONLY if the
    // server returns them (sort active + snapshot mode). When they stay null
    // the list falls back to the DOM walk (the unsorted/default path).
    dockedServerRows = null;
    dockedServerCacheStale = false;
    dockedServerRootMatched = true;
    // ISSUE-2 GUARD: a root-set / Refresh re-establishes the render strategy
    // from scratch, so the pane no longer holds good content we should protect.
    // Clearing here is what makes Refresh able to surface the server-
    // unavailable error when the socket is down (it is the users explicit
    // re-sync gesture and SHOULD stomp).
    dockedRenderedGoodUuid = null;
    // STEP-2: a prepare (root-set / refresh) is a new render intent. Bump the
    // generation and capture it, so a SUPERSEDED prepare (root changed while
    // this one's snapshot was in flight) cannot install a stale snapshot cache
    // / strategy over the newer root's.
    dockedRenderGeneration++;
    const prepGeneration = dockedRenderGeneration;
    if (!projectEl) return;
    let payload;
    try {
      payload = serializeVisibleTreeForModal(projectEl);
    } catch (e) {
      dockedServerRenderMode = 'local';
      return;
    }
    const rootUuid = (payload.root && payload.root.id) || (projectEl.getAttribute('projectid') || '');
    const threshold = getModalPrerenderMaxChars();
    const visibleTree = { root: payload.root, children: payload.children };
    if (payload.totalChars <= threshold) {
      // Below threshold: pre-render ALL rows once, cache them.
      const result = await requestMarkdownModalRender({
        rootUuid, visibleTree, mode: 'snapshot',
      });
      // STALE-PREPARE GATE: if a newer prepare started while this snapshot was
      // in flight, discard this result — the newer prepare owns the strategy.
      if (prepGeneration !== dockedRenderGeneration) return;
      // Capture `since` validation/empty-window from the reply (success OR the
      // since_error refusal) before branching, so the yellow bar reflects it.
      captureSinceFieldsFromResult(result);
      if (result && result.success && result.renders) {
        const cache = new Map();
        Object.keys(result.renders).forEach((uuid) => {
          const r = result.renders[uuid] || {};
          cache.set(uuid, { markdown: r.markdown || '', truncated: !!r.truncated });
        });
        dockedServerRenderCache = cache;
        dockedServerRenderMode = 'snapshot';
        // MOD #2 (render_spec="modal" DOM-frozen): retain the EXACT tree this
        // snapshot map was built from, so a later freeze pins THIS tree (the
        // one the render path used) rather than a fresh live-DOM re-serialize.
        dockedServerSnapshotTree = visibleTree;
        dockedServerSnapshotRootUuid = rootUuid;
        // How the server keyed `renders`: 'row' (triple key, sorted) or 'uuid'
        // (unsorted). Drives dockedServerRowKey so lookups never collide.
        dockedServerRenderKeyedBy = (result.render_keyed_by === 'row') ? 'row' : 'uuid';
        // SORTED TREE-VIEW ROWS: present only when a sort is active. When
        // absent (unsorted path, older server, or cold socket) we leave
        // dockedServerRows null so renderDockedList uses the DOM walk.
        dockedServerRows = Array.isArray(result.rows) ? result.rows : null;
        dockedServerCacheStale = !!result.cache_stale;
        dockedServerRootMatched = result.root_matched !== false;
        mdTrace('prepare.snapshotOk', {
          rows: cache.size,
          cacheStale: dockedServerCacheStale,
          rootMatched: dockedServerRootMatched,
          staleCount: Array.isArray(result.stale_nodes) ? result.stale_nodes.length : 0,
          staleSample: Array.isArray(result.stale_nodes) ? result.stale_nodes.slice(0, 10) : [],
        });
      } else {
        dockedServerRenderMode = 'local'; // cold socket / failure
        mdTrace('prepare.snapshotFail_modeLocal', { isNull: !result, success: result ? result.success : null });
      }
    } else {
      // Above threshold: render-on-demand per selection. We still do ONE
      // probe-less setup here (no all-rows render); the staleness/root signals
      // arrive with each single render. Stash the serialized tree so each
      // selection render can reuse it without re-walking the DOM.
      dockedServerRenderMode = 'single';
      dockedServerSingleTree = visibleTree;
      dockedServerSingleRootUuid = rootUuid;
      // Above-threshold has no snapshot tree; clear the below-threshold stash
      // so frozenDomCapturedTree() never returns a stale mismatched tree.
      dockedServerSnapshotTree = null;
      dockedServerSnapshotRootUuid = '';
      mdTrace('prepare.aboveThreshold_modeSingle', { totalChars: payload.totalChars, threshold });
    }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDockedMarkdownForSelection-japs,
  //   role=__lambdao_1.renderDockedMarkdownForSelection,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Renders the selected row's option-Y view across all sources (slice snapshot, slice single, frozen snapshot, DOM snapshot, DOM single). Captures the shared dockedRenderGeneration per async request (reqGeneration) and drops any reply whose generation is no longer current -- the DOM-render half of the ONE shared supersession clock the slice/push paint path also rides. Tagged f8-expand for the async-render-correctness slice.,
  // ]
  function renderDockedMarkdownForSelection() {
    if (!dockedRenderEl) return;
    // LEAF COUNT (Feature 1): clear the 'last N' label at the start of EVERY
    // render so it never lingers from a previous row / a previous render mode.
    // Only the slice paint branches below repaint it (it is a slice-only
    // feature: DOM renders leave it cleared).
    setDockedLeafCount(null);
    const row = dockedListRows[dockedSelectedIndex];
    if (!row) { dockedRenderEl.innerHTML = ''; setDockedRenderedSource(''); return; }

    // SLICE MODE (Apply-slice): rows are cache-sourced (no live DOM `el`), so
    // we never touch the DOM paths below. A row's option-Y view comes from
    // either the pre-rendered SNAPSHOT (small slice -> instant lookup by the
    // (uuid, ancestor_path, occurrence) row-key) or an on-demand server
    // render_slice_row (large slice). EXACT-TRIPLE-OR-STALE: a stale row (the
    // slice changed shape and the nodes cache was not refreshed) surfaces an
    // actionable 're-apply' message rather than a wrong node.
    if (dockedRenderSource === 'slice') {
      const key = sliceRowKey(row);
      if (dockedSliceRenderMode === 'snapshot' && dockedSliceSnapshot) {
        const snap = dockedSliceSnapshot.get(key);
        if (snap) {
          // Paint per the dock's content_format: a Lightning Rod GATHER's one
          // (root) row is raw_text (the tag outline), every other slice row is
          // markdown. applyDockedServerMarkdown always renders markdown, so
          // raw_text goes through the content dispatcher instead.
          if (dockedRenderContentFormat === 'raw_text') {
            if (dockedRenderEl) {
              dockedRenderEl.innerHTML = composedContentToHtml(snap.markdown, 'raw_text');
              dockedRenderEl.scrollTop = 0;
            }
            setDockedRenderedSource(snap.markdown || '');
            dockedPaneHasGoodContent = !!(snap.markdown && snap.markdown.trim());
          } else {
            applyDockedServerMarkdown(snap.markdown, snap.truncated);
          }
          // LEAF COUNT (Feature 1): paint 'last N' for this row from the
          // pre-computed snapshot value (server-side leaf_count_from_row).
          setDockedLeafCount(snap.leaf_count_from_row);
        } else {
          // Row-key miss in the snapshot (should not happen -- the snapshot is
          // built from these exact rows). Treat as stale rather than blank.
          if (dockedRenderEl) {
            dockedRenderEl.innerHTML = composedMarkdownToHtml(
              '*This applied slice no longer matches its snapshot. Re-apply the slice.*'
            );
          }
          setDockedRenderedSource('');
          setDockedLeafCount(null);
        }
        return;
      }
      // SINGLE mode (large slice): request just this row's view on demand,
      // guarded by the render generation so a stale reply (user moved on) is
      // dropped. Leave current content in place until the reply lands.
      // ── Pass the STORED render spec (SCOPE) to the row render
      //    so the per-row re-projection reuses the EXACT identity/traversal the
      //    full-document render used ──────────────────────────────────────
      // The row's (uuid, ancestor_path, occurrence) triple must resolve against
      // the IDENTICAL projected tree the full render produced, or exact-or-
      // stale fires. That scope (kind / group_id / root_uuid / lightning
      // selection / match_scope / descend_policy) is EXACTLY the ONE stored
      // render spec captured by adoptRenderScope -- so we hand IT straight to
      // requestSliceRowRender. render_spec is the SOLE scope handle: it is
      // built (by adoptRenderScope -> normalizeRenderScopeToSpec, which never
      // returns null) on EVERY successful cache render, so whenever the dock is
      // in slice mode it is always present. The VIEW knobs (sort/since/headings)
      // are NOT part of this hand-off: the row function reads them fresh from
      // the dock (Dan's consistency ruling -- a row click reflects the dock's
      // current view knobs as one coherent set). LOUD FAIL-FAST: if render_spec
      // is somehow absent we bail rather than reconstruct a scope from scalar
      // mirrors (those mirrors no longer exist -- render_spec is the one truth).
      const _rowSpec = dockedSliceContext && dockedSliceContext.render_spec;
      if (!_rowSpec || typeof _rowSpec !== 'object') {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] per-row render: no stored `
          + 'render_spec on dockedSliceContext; cannot re-project this row. '
          + 'Re-apply the slice.');
        return;
      }
      const reqGeneration = dockedRenderGeneration;
      requestSliceRowRender(_rowSpec, row).then((res) => {
        if (reqGeneration !== dockedRenderGeneration) return;  // superseded
        // slice_row_stale is a SUCCESS-shaped reply (success:true) with its own
        // re-apply message -- keep its dedicated branch FIRST so the general
        // failure surfacer never intercepts it.
        if (res && res.success === true && res.slice_row_stale) {
          if (dockedRenderEl) {
            dockedRenderEl.innerHTML = composedMarkdownToHtml(
              '*' + (res.error || 'This applied slice is stale. Re-apply the slice.') + '*'
            );
          }
          setDockedRenderedSource('');
          setDockedLeafCount(null);
          return;
        }
        // WSLIVE Stage-4 gap fix: a null reply (transport) OR any structured
        // failure (notably a code:'unknown_endpoint' ghost from the per-row
        // re-projection's nested config read) is now surfaced with the
        // SPECIFIC actionable message and painted into the render pane --
        // instead of the previous null-only check that let a success:false
        // reply fall through to applyDockedServerMarkdown(res.markdown || '')
        // and silently blank the bottom pane.
        if (surfaceRenderFailure(res, {
          renderEl: dockedRenderEl,
          fallbackMessage: 'Could not render this row (server unavailable or error). Try again.',
        })) {
          return;
        }
        applyDockedServerMarkdown(res.markdown || '', !!res.truncated);
        // LEAF COUNT (Feature 1): 'last N' from the server's per-row reply
        // (leaf_count_from_row over the same final render tree).
        setDockedLeafCount(res.leaf_count_from_row);
      });
      return;
    }

    // ── FIX 2: FROZEN-DOM-SINGLE (Dan, this session) ────────────────────────
    // A real frozen state for a LARGE DOM tree: instead of a pre-rendered
    // all-rows snapshot (the compose that hung), each row click renders ONE
    // row on demand from the STABLE tree captured at freeze time
    // (dockedFrozenSingleTree). This branch MUST run BEFORE the frozen-
    // snapshot-cache branch below (that cache is empty in this mode) AND
    // BEFORE the `!row.el` guard (a frozen click after the live DOM collapsed
    // has a stale/null row.el, which is exactly why we render from the cached
    // tree, not the DOM). One ~0.5s server render per clicked row against the
    // stable captured tree; DOM mutation after freeze is irrelevant.
    if (dockedFrozen && dockedFrozenSingleActive && dockedFrozenSingleTree) {
      const leafUuid = row.uuid || '';
      const reqGeneration = dockedRenderGeneration;
      requestMarkdownModalRender({
        rootUuid: dockedFrozenSingleRootUuid || dockedRootUuid || '',
        visibleTree: dockedFrozenSingleTree,
        mode: 'single',
        focusLeaf: leafUuid,
        // OCCURRENCE-EXACT (frozen + sorted large tree): send the row's
        // (ancestor_path, occurrence) triple so the server resolves the EXACT
        // occurrence in the captured tree. Absent/empty on the unsorted frozen
        // list (uuid unique in the captured tree) -> server defaults to 0.
        focusAncestorPath: Array.isArray(row.ancestor_path) ? row.ancestor_path : null,
        focusOccurrence: (function () {
          try { return parseInt(row.occurrence, 10); } catch (e) { return NaN; }
        })(),
      }).then((result) => {
        // Supersession: drop a reply if the user moved on / unfroze.
        if (reqGeneration !== dockedRenderGeneration) return;
        // `since` refusal (only reachable when frozen sort/since active): show
        // the yellow bar, do NOT paint stale content.
        if (captureSinceFieldsFromResult(result)) { applyDockedServerWarning(); return; }
        if (!result || result.success === false) {
          // Transport failure: renderDockedSelectionLocal preserves last-known-
          // good (no destructive wipe over a good frozen render).
          renderDockedSelectionLocal(null, '');
          return;
        }
        dockedServerCacheStale = !!result.cache_stale;
        dockedServerRootMatched = result.root_matched !== false;
        if (result.unmatched_focus_leaf && (!result.markdown || !result.markdown.trim())) {
          if (dockedRenderEl) {
            const msg = result.error
              || 'The server could not match the node you clicked in the nodes '
               + 'cache. Refresh the nodes cache, then re-freeze.';
            dockedRenderEl.innerHTML = composedMarkdownToHtml('\u26a0 ' + msg);
            dockedRenderEl.scrollTop = 0;
            setDockedRenderedSource('\u26a0 ' + msg);
          }
          applyDockedServerWarning();
          return;
        }
        const shown = applyDockedServerMarkdown(result.markdown, result.truncated);
        if (!shown) renderDockedSelectionLocal(null, '');
        // Warning bar: server signals first, else the frozen warning stays as
        // captured (updateDockedWarning is a no-op while frozen unless Refresh).
        applyDockedServerWarning();
      });
      return;
    }

    // FROZEN: render from the in-memory snapshot taken at freeze time, never
    // from the live DOM (the row.el may now be stale/collapsed/detached).
    if (dockedFrozen && dockedFrozenRenderCache) {
      // KEY FIX: frozen cache is now keyed by the SAME triple key
      // (dockedServerRowKey) the snapshot was built with, not bare uuid.
      const snap = dockedFrozenRenderCache.get(dockedServerRowKey(row));
      if (!snap) { dockedRenderEl.innerHTML = ''; setDockedRenderedSource(''); return; }
      let html;
      let sourceText;
      if (snap.mode === 'markdown') {
        let composed = snap.text;
        if (!composed || !composed.trim()) composed = (snap.name || '');
        if (snap.truncated) {
          composed += '\n\n---\n\n*\u2026 preview truncated (section exceeds '
            + getMdPreviewMaxChars().toLocaleString() + ' chars; raise the limit in the options page, or collapse subtrees to narrow it).*';
        }
        html = composedMarkdownToHtml(composed);
        sourceText = composed;
      } else {
        const titleText = snap.astQualname || snap.name || '';
        const titleHtml = titleText
          ? `<div class="glimpse-md-preview-title"><strong>${escapeHtmlForPreview(titleText)}</strong></div>`
          : '';
        const bodyHtml = (snap.note && snap.note.trim())
          ? `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(snap.note)}</pre>`
          : '';
        html = titleHtml + bodyHtml;
        // Plain fallback: copy the title + note as plain text source.
        sourceText = [titleText, (snap.note || '').trim()].filter(Boolean).join('\n\n');
      }
      dockedRenderEl.innerHTML = html;
      dockedRenderEl.scrollTop = 0;
      setDockedRenderedSource(sourceText);
      return;
    }

    // SNAPSHOT mode is an INSTANT cache lookup keyed purely by uuid and needs
    // no DOM `el` -- so resolve it BEFORE the `!row.el` guard below. This
    // matters for the timestamp-sorted list: a server row can be a straddled
    // ancestor whose uuid is not in the live visible DOM (so row.el is null),
    // yet its option-Y markdown IS in the snapshot cache. Looking it up here
    // renders it correctly instead of blanking the pane. (Unsorted/normal rows
    // always have an el, so this is a pure superset of the prior behavior.)
    if (dockedServerRenderMode === 'snapshot' && dockedServerRenderCache) {
      const snapEarly = dockedServerRenderCache.get(dockedServerRowKey(row));
      if (snapEarly && applyDockedServerMarkdown(snapEarly.markdown, snapEarly.truncated)) {
        return;
      }
      // Cache miss -> fall through; if there is no el we blank below, else the
      // (duplicate) snapshot branch further down handles the local fallback.
    }

    if (!row.el) { dockedRenderEl.innerHTML = ''; setDockedRenderedSource(''); return; }
    const projectEl = row.el;
    const rawNote = extractNodeNote(projectEl) || '';

    // SERVER-RENDER (Dan, July 2026 — modal centralization). The Python
    // composer is the SOLE renderer; on a cold socket / server error the
    // dispatch below calls renderDockedSelectionLocal, which paints a clear
    // server-unavailable message (there is no local composition fallback).
    //   • 'snapshot' (below threshold): the all-rows cache was pre-fetched at
    //     root-set/refresh; this row is an INSTANT cache lookup, no round trip.
    //   • 'single' (above threshold): fire ONE server render for this row's
    //     option-Y view; render it when it resolves. If it runs long, nudge
    //     the user to freeze. On null (cold socket) fall back to local.
    //   • 'local': cold socket / server unavailable → renderDockedSelectionLocal
    //     paints a clear server-unavailable error (no local composition).
    if (dockedServerRenderMode === 'snapshot' && dockedServerRenderCache) {
      const snap = dockedServerRenderCache.get(dockedServerRowKey(row));
      if (snap && applyDockedServerMarkdown(snap.markdown, snap.truncated)) {
        return;
      }
      // Cache miss for this row (e.g. row added after the snapshot): fall
      // through to renderDockedSelectionLocal (server-unavailable error)
      // rather than render blank.
    } else if (dockedServerRenderMode === 'single') {
      const leafUuid = projectEl.getAttribute('projectid') || row.uuid || '';
      const visibleTree = dockedServerSingleTree
        || (function () {
          try {
            const p = serializeVisibleTreeForModal(projectEl);
            return { root: p.root, children: p.children };
          } catch (e) { return null; }
        })();
      if (visibleTree) {
        // STEP-2: capture the render GENERATION this request is fired under.
        // When the reply lands we act ONLY if the generation still matches —
        // this discards EVERY stale reply (the user moved to another row, or a
        // newer render for this row superseded it), for both the success AND
        // failure branches. Replaces the old dockedSelectedIndex check, which
        // could false-match after a re-prep (same index, different intent) and
        // which did not guard the success paint at all.
        const reqGeneration = dockedRenderGeneration;
        const t0 = Date.now();
        // Leave the current content in place (avoids a flash); the reply
        // updates it. A long render triggers the freeze nudge.
        requestMarkdownModalRender({
          rootUuid: dockedServerSingleRootUuid || (dockedRootUuid || ''),
          visibleTree,
          mode: 'single',
          focusLeaf: leafUuid,
          // OCCURRENCE-EXACT (sorted DOM only): pass the row's ancestor_path so
          // the server builds the option-Y focus path directly for THIS
          // occurrence instead of an ambiguous parent-chain walk. Absent on the
          // unsorted path (row has no ancestor_path), where uuid is unique.
          focusAncestorPath: Array.isArray(row.ancestor_path) ? row.ancestor_path : null,
          // ...and the row's occurrence ordinal, so the server resolves the
          // EXACT index path among repeated (uuid, ancestor_path) re-emissions
          // (symptom-#5 fix). NaN/absent on the unsorted path -> server uses 0.
          focusOccurrence: (function () {
            try { return parseInt(row.occurrence, 10); } catch (e) { return NaN; }
          })(),
        }).then((result) => {
          // STALE-REPLY GATE: drop any reply whose generation is no longer
          // current (success, failure, null, or timeout alike). A late reply
          // can therefore never clobber a newer view or paint a stale error.
          if (reqGeneration !== dockedRenderGeneration) {
            mdTrace('single.reply.staleGen_dropped', { reqGeneration, hadResult: !!result });
            return;
          }
          mdTrace('single.reply.arrived', {
            reqGeneration,
            isNull: !result,
            success: result ? result.success : null,
            cacheStale: result ? !!result.cache_stale : null,
            rootMatched: result ? (result.root_matched !== false) : null,
            unmatched: result ? !!result.unmatched_focus_leaf : null,
            staleCount: (result && Array.isArray(result.stale_nodes)) ? result.stale_nodes.length : 0,
            staleSample: (result && Array.isArray(result.stale_nodes)) ? result.stale_nodes.slice(0, 10) : [],
            mdLen: (result && result.markdown) ? result.markdown.length : 0,
          });
          // Capture `since` validation/empty-window from EVERY reply (success
          // or refusal). On a since_error refusal we must NOT fall back to the
          // local render (that would show stale content instead of teaching
          // the invalid combination) -- paint the yellow bar and stop.
          if (captureSinceFieldsFromResult(result)) {
            mdTrace('single.reply.sinceError_showBar');
            applyDockedServerWarning();
            return;
          }
          if (!result || result.success === false) {
            // Cold socket / server error → local fallback for this row.
            mdTrace('single.reply.nullOrFail_callRenderLocal');
            renderDockedSelectionLocal(projectEl, rawNote);
            return;
          }
          dockedServerCacheStale = !!result.cache_stale;
          dockedServerRootMatched = result.root_matched !== false;
          // UNMATCHED FOCUS LEAF (Dan): the server could NOT match the clicked
          // node in the nodes cache (it was intersection-pruned out of the
          // render tree), so it returns success:true but empty markdown + an
          // actionable message in result.error. Do NOT fall back to the local
          // twin (that would silently render the very node the server said it
          // can't match) — show the message in the render pane and the stale
          // warning bar, then stop.
          if (result.unmatched_focus_leaf && (!result.markdown || !result.markdown.trim())) {
            if (dockedRenderEl) {
              const msg = result.error
                || 'The server could not match the node you just clicked in the nodes '
                 + 'cache. Please refresh the nodes cache (and freeze the modal after '
                 + 'refreshing to avoid this in future).';
              dockedRenderEl.innerHTML = composedMarkdownToHtml('⚠ ' + msg);
              dockedRenderEl.scrollTop = 0;
              setDockedRenderedSource('⚠ ' + msg);
            }
            applyDockedServerWarning();
            return;
          }
          const shown = applyDockedServerMarkdown(result.markdown, result.truncated);
          if (!shown) renderDockedSelectionLocal(projectEl, rawNote);
          // Elapsed wall-time for THIS render round trip (drives the perf nudge
          // below). Declared here because the block references `elapsed`; a
          // prior refactor dropped the declaration and threw ReferenceError on
          // every single-mode reply tail.
          const elapsed = Date.now() - t0;
          // WARNING-BAR PRIORITY ON THE ASYNC PATH (Dan, 2026-06-22 — ISSUE 1).
          // The single-mode reply resolves ASYNCHRONOUSLY, AFTER setDockedSelection
          // already ran updateDockedWarning (with its provable-completeness
          // suppression). Without re-running that suppression here, this late
          // callback would re-show / leave a scroll-to-bottom warning that the
          // completeness proof had just cleared — the regression that made the
          // scroll warning appear even when the selected subtree is provably
          // fully visible. So apply the bar in strict priority order:
          //   1) server warnings (root mismatch / cache stale) win, else
          //   2) the scroll-to-bottom virtualization warning UNLESS the rendered
          //      subtree is provably complete (updateDockedWarning suppresses it
          //      via selectionProvablyComplete — a browser-only DOM proof, see
          //      that function), else
          //   3) the perf nudge (long render), else nothing.
          const higherPriorityWarning = applyDockedServerWarning();
          if (!higherPriorityWarning) {
            // Re-evaluate the scroll warning WITH the completeness suppression.
            try { updateDockedWarning(projectEl); } catch (e) { /* non-fatal */ }
            const scrollWarnShown = !!(dockedWarnEl && dockedWarnEl.style.display !== 'none');
            if (!scrollWarnShown && elapsed > 1000 && !dockedFrozen && dockedWarnEl) {
              dockedWarnEl.textContent = '⏱ Rendering this large document on each click is '
                + 'slow — freeze the modal to speed this up (frozen clicks render from '
                + 'memory), or lower the Markdown preview character limit in the options page.';
              dockedWarnEl.style.display = 'block';
            }
          }
        });
        return;
      }
      // Could not serialize → fall through to local.
    }
    // dockedServerRenderMode === 'local' (or a fall-through above): show the
    // server-unavailable error via renderDockedSelectionLocal.
    renderDockedSelectionLocal(projectEl, rawNote);
    return;
  }

  // SERVER-UNAVAILABLE renderer (Dan, July 2026 — sole-renderer cleanup).
  // The docked Markdown modal renders EXCLUSIVELY on the server now (the
  // canonical, zoom-proof Python composer _build_markdown_preview_from_tree,
  // reached via requestMarkdownModalRender -> compose_markdown_modal_view /
  // _snapshot). There is no second in-browser renderer: when the WebSocket /
  // broker is unavailable we surface a clear, actionable message in the dock
  // rather than silently degrading to a divergent local composition. This
  // function (still named renderDockedSelectionLocal so its three call sites
  // in renderDockedMarkdownForSelection stay valid) is the ONE place that
  // paints that error. The former JS composition twin (collectVisibleMarkdown
  // Tree + findModalRenderAnchor + the sentinel/heading/fence helpers) was
  // deleted in this pass; do NOT reintroduce a local renderer here.
  //
  // ═══════════════════════════════════════════════════════════════════════
  // TRANSPORT/RENDER SEAM FIX (Opus 4.8 + Dan, 2026 — the root-cause fix).
  // ═══════════════════════════════════════════════════════════════════════
  // The mdTrace capture PROVED the spontaneous-wipe chain: a render request
  // (snapshot OR single) is in flight; the MV3 service-worker socket cycles
  // OPEN→CLOSED→OPEN (NORMAL — it does this constantly); the in-flight reply
  // is orphaned across the cycle and hits the 12s timeout → resolve(null);
  // by the time that STALE timeout fires, dockedRenderedGoodUuid has been
  // cleared by intervening activity, so the old per-uuid guard did NOT match,
  // and the pane was WIPED with 'server unavailable' — over content that was
  // rendering perfectly. (Observed: rid fired at gen=25 timing out at gen=29.)
  //
  // WebSocket unavailable policy: be stronger than you are. Say the simple truth.
  //
  // Show the WebSocket/broker-unavailable message only on cold start, when the
  // render pane is blank and there is no last-known-good document.
  //
  // After the first good server render, do NOT report later transport failures
  // in the render pane. Keep the last good document. A real outage then shows
  // up as "the modal does not update", not as an error painted over content.
  // This is intentional: repeated attempts to report every transient MV3 /
  // WebSocket failure produced false-positive wipes.
  // ═══════════════════════════════════════════════════════════════════════
  // @beacon[
  //   id=md-dock@render-selection-local,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=THE transport-failure sink for the docked modal (misnamed 'local' -- there is NO local composition since the server became the sole renderer). Rule: if dockedPaneHasGoodContent it is a pure no-op (last-known-good is sacred -- suppresses spontaneous MV3/WebSocket-blip wipes); only on a genuine COLD START (pane never rendered) does it paint the actionable 'GLIMPSE server unavailable' message. This is the DOM-path error sink the G2 unified-error-sink work must fold together with the slice/push failure modes. Beaconed for the async-render-correctness slice.,
  // ]
  function renderDockedSelectionLocal(/* projectEl, rawNote */) {
    if (!dockedRenderEl) return;
    mdTrace('renderLocal.enter', { paneHasGood: !!dockedPaneHasGoodContent });
    // NON-DESTRUCTIVE: if the pane already holds ANY good rendered content,
    // a transport/timeout failure is a pure no-op. Last-known-good is sacred.
    if (dockedPaneHasGoodContent) {
      mdTrace('renderLocal.noOp_preserveLastGood');
      return;
    }
    // COLD START ONLY: the pane has never rendered anything; show the
    // actionable message so the user isn't staring at a blank dock.
    mdTrace('renderLocal.coldStart_paintingUnavailable');
    const msg = 'GLIMPSE server unavailable — the Markdown modal renders on the '
      + 'server. Reconnect / wait for the broker, then click the row again (or '
      + 'press Refresh).';
    dockedRenderEl.innerHTML = composedMarkdownToHtml('⚠ ' + msg);
    dockedRenderEl.scrollTop = 0;
    setDockedRenderedSource('⚠ ' + msg);
    dockedRenderedGoodUuid = null;
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Provable-completeness suppression of the scroll-to-bottom warning
  // (Dan, June 2026)
  // ─────────────────────────────────────────────────────────────────────────
  //
  // The yellow warning exists because Workflowy virtualizes large outlines:
  // nodes BELOW the viewport may not be in the DOM until you scroll down, so a
  // DOM-walked slice could be silently truncated at the bottom. But there is a
  // case where truncation is PROVABLY impossible: when the rendered selection
  // is some node N whose SUBTREE is what we display, and the underlying list
  // (the live Workflowy DOM when unfrozen, or the frozen snapshot rows when
  // frozen) contains AT LEAST ONE node AFTER N's entire subtree — a following
  // sibling of N, or a following sibling of any ancestor of N (a 'promoted'
  // node that comes after the whole subtree). If such a node exists, we are
  // literally looking at content past the end of what N's subtree renders, so
  // nothing below could be missing — the warning is irrelevant and we hide it.
  //
  // This NEVER forces the warning ON; it only adds a second, independent reason
  // to hide it. Final logic: showWarning = possible_truncation && !provableComplete.

  // FROZEN case: scan the cached flat DFS list for a row after N's subtree.
  // N's subtree is the contiguous run of rows after N's index whose depth >
  // N.depth; it ends at the first row with depth <= N.depth. If such a row
  // exists, a node follows the subtree → completeness proven.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.frozenSubtreeHasFollowingNode-2mbq,
  //   role=__lambdao_1.frozenSubtreeHasFollowingNode,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function frozenSubtreeHasFollowingNode(selectedIndex) {
    if (selectedIndex < 0 || selectedIndex >= dockedListRows.length) return false;
    const baseDepth = dockedListRows[selectedIndex].depth;
    for (let i = selectedIndex + 1; i < dockedListRows.length; i++) {
      if (dockedListRows[i].depth <= baseDepth) return true; // node past the subtree
    }
    return false; // subtree runs to the end of the captured list
  }

  // UNFROZEN case: walk the live Workflowy DOM. N's subtree is N's
  // div[projectid] plus its descendants under :scope > .children. A node
  // 'after the subtree' is a following div[projectid] sibling of N, or of any
  // ANCESTOR div[projectid] of N (within that ancestor's own .children
  // container). If any such following sibling exists in the DOM, the DOM
  // extends past N's subtree, so N's subtree DOM cannot be bottom-truncated.
  // Fast and transitory (no caching) per Dan: the DOM is small and already
  // walked routinely. Defensive against the (rare) detached/odd-DOM shape.
  function domSubtreeHasFollowingNode(projectEl) {
    try {
      let node = projectEl;
      // THE ONE ALGORITHM (Dan, WS-1.12): walk the TOTAL visible Workflowy DOM,
      // not the modal's rooted slice. Stand at the clicked node N; at each
      // level look for a following node (a later sibling that IS, or CONTAINS,
      // a div[projectid]). If none at this level, climb to the enclosing parent
      // node and look again at THAT level (a 'promoted' following node). The
      // existence of ANY rendered node after N's entire subtree — at sibling
      // OR any promoted level — proves Workflowy rendered PAST N's subtree, so
      // N's subtree cannot be bottom-truncated and the scroll warning is a
      // false positive.
      //
      // CRITICAL FIX: we deliberately do NOT stop the climb at the docked modal
      // root. The previous code broke the climb the instant node === the modal
      // root — but the modal root IS the clicked node, and the following node
      // that proves completeness lives ABOVE it in ancestry and AFTER it in
      // document order (it is, by definition, outside the clicked subtree).
      // Breaking at the modal root forbade the walk from ever reaching exactly
      // the nodes that constitute the proof, so leaf/last-child roots always
      // false-warned even though the total visible DOM clearly had following
      // content. The climb now continues to the top of the visible Workflowy
      // DOM; it returns false ONLY when N's subtree genuinely runs to the end
      // of the rendered DOM with nothing after it (the legitimate warn case).
      while (node && node.getAttribute && node.getAttribute('projectid')) {
        let sib = node.nextElementSibling;
        while (sib) {
          if (sib.matches && sib.matches('div[projectid]')) return true;
          if (sib.querySelector && sib.querySelector('div[projectid]')) return true;
          sib = sib.nextElementSibling;
        }
        // Climb to the enclosing parent node: up out of this .children
        // container to the owning div[projectid]. We do NOT stop at the modal
        // root — promoted following nodes live above it (see CRITICAL FIX).
        const childrenContainer = node.parentElement;
        const parentNode = childrenContainer && childrenContainer.closest
          ? childrenContainer.closest('div[projectid]')
          : null;
        if (!parentNode || parentNode === node) break;
        node = parentNode;
      }
    } catch (e) { /* fail open: treat as 'no following node' (warning stays) */ }
    return false;
  }

  // Unified completeness proof for the CURRENT selection, dispatching on mode.
  // Returns true when we can PROVE the rendered subtree is not bottom-truncated
  // (a node follows it), in which case the scroll warning is suppressed.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.selectionProvablyComplete-29w2,
  //   role=__lambdao_1.selectionProvablyComplete,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function selectionProvablyComplete() {
    // CACHE-SOURCED SLICE (Dan, July 2026): a slice render is projected from
    // the /nodes-export cache, so it is COMPLETE BY CONSTRUCTION -- nothing is
    // virtualized away and there is no live-DOM scroll position that could
    // truncate it. This is the THIRD independent 'provably complete' reason
    // (alongside the frozen-snapshot following-node proof and the unfrozen DOM
    // following-node proof). Wiring it HERE (rather than displaySliceInDock
    // hiding the bar directly) means updateDockedWarning can never re-show the
    // scroll warning for a slice on a later row click. Note slice mode also
    // sets dockedFrozen, so this MUST precede the frozen branch below (whose
    // frozenSubtreeHasFollowingNode reads a frozen-render cache that slice mode
    // does not populate).
    if (dockedRenderSource === 'slice') return true;
    const row = dockedListRows[dockedSelectedIndex];
    if (!row) return false;
    if (dockedFrozen) {
      return frozenSubtreeHasFollowingNode(dockedSelectedIndex);
    }
    // Unfrozen: prefer the selected row's live element; fall back to the
    // docked root element. The DOM walk is the one true proof (see
    // domSubtreeHasFollowingNode): it walks the TOTAL visible Workflowy DOM and
    // succeeds iff any rendered node follows the clicked subtree at sibling or
    // any promoted level.
    const projectEl = row.el
      || (dockedRootUuid && document.querySelector(`div[projectid="${dockedRootUuid}"]`));
    if (!projectEl) return false;
    return domSubtreeHasFollowingNode(projectEl);
  }

  // Reuse the GLIMPSE virtualization guard to drive the yellow warning bar:
  // if the user is not scrolled to the bottom, below-viewport nodes may be
  // missing from the DOM walk, so warn (the SAME condition GLIMPSE checks) —
  // UNLESS we can prove the rendered subtree is complete (a node follows it),
  // in which case truncation is impossible and we suppress the warning.
  //
  // FROZEN-STATE FREEZE (Dan, June 2026): while the panel is FROZEN, the
  // warning's presence/absence is itself frozen — captured at freeze time (or
  // at the last Refresh) and left UNTOUCHED as the user clicks rows in the
  // top-half treeview. This is because, when frozen, the live DOM the warning
  // check reads is stale (the user may have collapsed/scrolled Workflowy
  // freely), so re-checking on every row click wrongly re-shows the warning
  // even though Refresh already established that scrolling wasn't needed.
  // Therefore: when frozen, this function is a NO-OP unless the caller is the
  // Refresh path (allowWhileFrozen=true), which is the only place that should
  // re-evaluate while frozen (erring toward showing — no perfect algorithm
  // needed there). Unfreezing reverts to normal behavior via the unfreeze
  // refresh in toggleDockFreeze.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.updateDockedWarning-ki2s,
  //   role=__lambdao_1.updateDockedWarning,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  // ]
  function updateDockedWarning(projectEl, allowWhileFrozen) {
    if (!dockedWarnEl) return;
    // While frozen, leave the warning bar exactly as it is (frozen state)
    // unless this is the Refresh path explicitly allowing a re-check.
    if (dockedFrozen && !allowWhileFrozen) return;
    let truncated = false;
    try {
      const check = detectScrollBottomRequirement(projectEl);
      truncated = !!(check && check.possible_truncation);
    } catch (e) { truncated = false; }
    // Provable-completeness override: if a node follows the rendered subtree
    // (in the DOM when unfrozen, or the frozen rows when frozen), there can be
    // nothing missing below — hide the warning regardless of scroll position.
    const truncatedBeforeProof = truncated;
    if (truncated) {
      try {
        if (selectionProvablyComplete()) truncated = false;
      } catch (e) { /* keep truncated as-is on any error */ }
    }
    if (truncated) {
      mdTrace('scrollWarn.shown', { truncatedBeforeProof, provedComplete: false });
      dockedWarnEl.textContent = '\u26A0 Workflowy is not scrolled to the bottom — nodes below the '
        + 'viewport may be missing from this list (Workflowy virtualizes large outlines). '
        + 'Scroll to the bottom in Workflowy, then press \u21bb Refresh.';
      dockedWarnEl.style.display = 'block';
    } else {
      if (truncatedBeforeProof) mdTrace('scrollWarn.suppressedByProof');
      dockedWarnEl.style.display = 'none';
    }
  }

  // Re-sync the dock. Dispatches on render PROVENANCE:
  //   SLICE mode -> RE-APPLY the same slice: re-project from the CURRENT nodes
  //     cache + the group's live config + the dock's current sort, and repaint.
  //     (This is how the user pulls in edits made while curating against a
  //     frozen slice: refresh the nodes cache, then Refresh -> deprecated nodes
  //     vanish, etc.) Note dockedRootUuid is null in slice mode, so the DOM
  //     path below is never reached for a slice.
  //   DOM mode -> re-walk the visible tree under dockedRootUuid and RESET the
  //     bottom view to the ROOT (index 0). We deliberately do NOT preserve the
  //     previously-selected tree-view row: across a re-walk (esp. with sorting)
  //     the same uuid can shift occurrence, so restoring by uuid risks an
  //     unexpected jump to a different node. Reset-to-root is the safe,
  //     predictable 'clear the bottom and re-render' behavior (Dan).
  // @beacon[
  //   id=glimpse-md-dock@refresh-panel,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Dock Refresh (ribbon ↻), the user's explicit re-sync gesture. Dispatches on render provenance: SLICE mode RE-APPLIES the same slice (requestSliceModalRender(dockedSliceContext.group_id) -> displaySliceInDock), re-projecting from the current nodes cache + group config + dock sort so edits made while curating a frozen slice are pulled in (deprecated nodes vanish, etc.); DOM mode re-walks the visible tree under dockedRootUuid and RESETS the bottom view to the root (index 0), deliberately NOT chasing the previously-selected row (occurrence can shift under sorting). Frozen-DOM rebuilds the in-memory snapshot and serves from it (no round trip).,
  // ]
  function refreshDockedMarkdownPanel() {
    // SLICE PROVENANCE: Refresh == re-apply the same scope from cache. SCOPE =
    // the (group_id, root_uuid) captured at Apply/push time: a group id (plain
    // slice), a root_uuid (bare RAW-DUMP push), or both (slice+override). At
    // least one must be present to re-project; a bare root push has NO group_id
    // so we must NOT bail on a missing group_id -- we re-apply by root instead.
    if (dockedRenderSource === 'slice') {
      // Reuse the STORED render spec for IDENTITY + TRAVERSAL, overlay CURRENT
      // dock state for the VIEW knobs.
      // Refresh is the user's explicit re-sync gesture. The SCOPE it re-
      // projects (kind / group_id / root_uuid / lightning selection /
      // match_scope / descend_policy) is EXACTLY what was rendered -- so it
      // comes verbatim from the ONE stored render spec (dockedSliceContext.
      // render_spec, populated by adoptRenderScope from the server's
      // authoritative render_scope). The VIEW knobs (sort / sort_direction /
      // since / headings_only), by contrast, are read FRESH from the current
      // dock state, because the whole point of Refresh is 'pull in my current
      // toggles' (toggle headings or change the sort, then Refresh -> see it).
      // This is the audit's core invariant made concrete: reuse the stored
      // spec, override ONLY the view fields. We overlay the dock knobs onto a
      // COPY of the stored spec and hand that single object to
      // requestSliceModalRender -- no scalar reconstruction, one spec object.
      // Identity/traversal source: the ONE stored render_spec. It is built (by
      // adoptRenderScope -> normalizeRenderScopeToSpec, which never returns
      // null) on EVERY successful cache render, so whenever the dock is in
      // slice mode it is always present. LOUD FAIL-FAST: if it is somehow
      // absent we bail rather than reconstruct a scope from scalar mirrors
      // (those mirrors no longer exist -- render_spec is the one truth).
      const _baseSpec = dockedSliceContext && dockedSliceContext.render_spec;
      if (!_baseSpec || typeof _baseSpec !== 'object') {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Refresh: no stored `
          + 'render_spec on dockedSliceContext; cannot re-apply the slice.');
        return;
      }
      // At least one scope handle must exist to re-project (a bare raw-dump
      // push has no group_id but has a root_uuid; a lightning dock has
      // neither but has a lightning selection).
      if (!_baseSpec.group_id && !_baseSpec.root_uuid && !_baseSpec.lightning) return;
      // Overlay CURRENT dock view knobs (the Refresh feature): sort/since/
      // headings come from the live per-tab modal state, NOT the stored spec's
      // (possibly stale) view values. Identity/traversal are preserved from
      // the base spec untouched.
      const _refreshSpec = Object.assign({}, _baseSpec, {
        sort_by: (typeof getMdPreviewSortBy === 'function') ? getMdPreviewSortBy() : 'none',
        sort_direction: (typeof getMdPreviewSortDir === 'function') ? getMdPreviewSortDir() : 'asc',
        since: (typeof getMdPreviewSince === 'function') ? getMdPreviewSince() : null,
        headings_only: (typeof getMdPreviewHeadingsOnly === 'function') ? !!getMdPreviewHeadingsOnly() : false,
      });
      const gid = _refreshSpec.group_id || null;
      const rootScope = _refreshSpec.root_uuid ? String(_refreshSpec.root_uuid) : '';
      const _refreshOpts = (
        _refreshSpec.lightning
        && String(_refreshSpec.lightning.mode || '') === 'render_lens'
      ) ? { renderTimeoutMs: CACHE_RENDER_LONG_TIMEOUT_MS } : undefined;
      requestSliceModalRender(_refreshSpec, _refreshOpts).then((res) => {
        // `since` validation/empty-window capture (slice Refresh). On a
        // since_error refusal (e.g. a bad token or a curated-without-slice
        // request) the
        // server returns success:false + since_error; show the yellow bar
        // (learn-by-doing) instead of only a transient toast.
        if (captureSinceFieldsFromResult(res)) {
          try { applyDockedServerWarning(); } catch (e) { /* ignore */ }
          return;
        }
        if (!res || res.success !== true) {
          const emsg = (res && res.error)
            ? String(res.error)
            : 'Re-apply slice failed (server unavailable or error).';
          try { showDockToast('\u26a0 ' + emsg, 5000); } catch (e) { /* ignore */ }
          return;
        }
        try {
          displaySliceInDock(res.markdown, {
            // SERVER-AUTHORITATIVE render_scope (Option Y): a slice-mode Refresh
            // adopts the freshly re-projected scope ground truth too, so the
            // ribbon/footer reflect exactly what the re-apply rendered.
            render_scope: res.render_scope,
            group_id: gid,
            // Re-capture the SAME scope root so subsequent Refreshes / per-row
            // re-projections keep working (esp. for a bare RAW-DUMP push, whose
            // only re-apply handle IS this root).
            root_uuid: rootScope || null,
            group_name: res.group_name,
            node_count: res.node_count,
            rows: res.rows,
            renders: res.renders,
            render_mode: res.render_mode,
            // TIER-2 live-GUI-sync fields (Dan, July 2026 BUG FIX): same fix as
            // the Apply call site -- forward the server's search_string_to_issue
            // + pending op ids so a slice-mode Refresh re-issues the membership
            // search and re-arms the watcher (previously dropped here too). For
            // a raw dump these are empty -> no watcher (nothing to sync).
            search_string_to_issue: res.search_string_to_issue,
            pending_expand_ids: res.pending_expand_ids,
            pending_collapse_ids: res.pending_collapse_ids,
            pending_collapse_gated_by: res.pending_collapse_gated_by,
          });
          // A VALID empty `since` window is success:true with empty markdown;
          // displaySliceInDock cleared the bar, so re-show the informational
          // empty-window note (no-op when since is off / non-empty).
          if (dockedSinceEmptyWindow) { try { applyDockedServerWarning(); } catch (e) { /* ignore */ } }
        } catch (e) {
          try { showDockToast('\u26a0 ' + (e && e.message ? e.message : String(e)), 5000); } catch (e2) {}
        }
      });
      return;
    }
    if (!dockedRootUuid) return;
    const projectEl = document.querySelector(`div[projectid="${dockedRootUuid}"]`);
    if (!projectEl) {
      // Root scrolled out of / removed from the DOM; keep the panel but warn.
      if (dockedWarnEl) {
        dockedWarnEl.textContent = '\u26A0 The pinned root node is not currently in the Workflowy DOM. '
          + 'Scroll it back into view (or re-focus it) and press \u21bb Refresh.';
        dockedWarnEl.style.display = 'block';
      }
      return;
    }
    // RESET-TO-ROOT (Dan): Refresh in DOM mode does not chase the previously
    // selected row; it re-walks and re-anchors at the root. (We intentionally
    // no longer capture/restore prevUuid — see the function docstring.)
    dockedListRows = buildFlatVisibleNodeList(projectEl);
    renderDockedList();
    // FROZEN re-capture (Dan, June 2026): if we are frozen, Refresh must also
    // REBUILD the in-memory render snapshot from the freshly-walked rows.
    // Otherwise the top-half tree list updates (it reads dockedListRows) but
    // the bottom-half rendered content stays stuck on the OLD snapshot taken
    // at the original freeze moment — and new/reordered rows whose uuid isn't
    // in the stale cache render blank. "Refresh while frozen" means exactly
    // "re-snapshot the current view", so rebuild the cache here. (When NOT
    // frozen there is no snapshot; renderDockedMarkdownForSelection walks the
    // live DOM directly, so nothing to rebuild.)
    if (dockedFrozen) {
      buildFrozenSnapshot();
    }
    // Refresh is the ONE path allowed to re-evaluate the warning while frozen
    // (allowWhileFrozen=true). The subsequent setDockedSelection below calls
    // updateDockedWarning WITHOUT the flag, so while frozen it no-ops and leaves
    // this freshly-computed state intact (the frozen state until the next
    // Refresh / unfreeze).
    updateDockedWarning(projectEl, true);
    // RESET TO ROOT: always re-anchor at index 0 (the docked root), never the
    // previously-clicked descendant row.
    const newIndex = 0;
    // Refresh is the user's re-sync gesture: re-establish the SERVER-RENDER
    // strategy (the visible tree / its size may have changed) BEFORE rendering
    // the restored selection. While FROZEN, refreshDockedMarkdownPanel already
    // rebuilt the local frozen snapshot above and renderDockedMarkdownForSelection
    // serves from it (no server round trip) -- so we skip the server prepare
    // when frozen, honoring "frozen never round-trips".
    if (dockedFrozen) {
      setDockedSelection(newIndex, true);
      return;
    }
    setDockedSelection(newIndex, false);
    prepareDockedServerRender(projectEl).then(() => {
      // SORTED LIST: if a timestamp sort is active and the server returned
      // ordered rows, rebuild the top-half list from them (the DOM-walk list
      // we built above is in document order and does not match the sorted
      // bottom half). Re-anchor at row 0 (the root) of the sorted list.
      if (applySortedServerRows(projectEl)) {
        setDockedSelection(0, false);
      }
      applyDockedServerWarning();
      renderDockedMarkdownForSelection();
    });
  }

  // Public entry: show (or re-root) the docked panel at projectEl. Called by
  // showMarkdownPreview when dock mode is enabled. Re-rooting on every node
  // focus would be jarring while arrowing inside the panel, so we only re-root
  // when the focused Workflowy node differs from the current docked root.
  // @beacon[
  //   id=glimpse-md-dock@show-panel,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Public entry for dock mode: ensures the panel, applies persisted width/split, and (re)roots the flat node list + rendered markdown at the focused Workflowy node; routed to from showMarkdownPreview when md_preview_docked is set,
  // ]
  function showDockedMarkdownPanel(projectEl) {
    if (!projectEl) return;
    const uuid = projectEl.getAttribute('projectid');
    if (!uuid) return;
    // A real node is being shown (this entry is only reached from
    // showMarkdownPreview, i.e. a genuine user click/focusin on a Workflowy
    // node). Record that a selection has happened this page load so the dock
    // may auto-root on fallback paths from now on (see
    // userHasSelectedAModalNode + showDockedMarkdownPanelPreserved).
    userHasSelectedAModalNode = true;
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    applyFreezeUi();
    panel.style.display = 'flex';
    // A node click that re-shows the panel also clears the persisted
    // visually-hidden flag (we are visibly showing it again).
    persistMdPreviewSetting('md_preview_dock_hidden', false);
    // FROZEN: do not re-root or re-walk on outside node focus. The panel keeps
    // its captured snapshot until the user unfreezes. (This is the whole point
    // of freeze: collapse/scroll freely in Workflowy without disturbing it.)
    if (dockedFrozen) return;
    if (uuid !== dockedRootUuid) {
      dockedRootUuid = uuid;
      dockedListRows = buildFlatVisibleNodeList(projectEl);
      renderDockedList();
      // NOTE (WS-1.12 fix): do NOT evaluate the scroll-to-bottom warning here.
      // At this point no row is selected yet (dockedSelectedIndex is still -1),
      // so selectionProvablyComplete() short-circuits to false (no selection to
      // prove complete) and the completeness suppression CANNOT run. Calling
      // updateDockedWarning now therefore paints a FALSE 'scroll to the bottom'
      // warning that nothing later clears in the snapshot path. The warning is
      // instead evaluated AFTER selection, in the .then below, exactly mirroring
      // the single-mode reply path's priority logic. (The earlier theory that
      // this was a 'promoted-depth following node' DOM-walk bug was a red
      // herring: the real cause is evaluating the proof before there is a
      // selection. Confirmed via mdTrace: scrollWarn.shown fired at selIdx=-1
      // with NO scrollProof.enter, i.e. domSubtreeHasFollowingNode never ran.)
      //
      // Establish the SERVER-RENDER strategy for this root (snapshot vs single
      // vs local) BEFORE rendering the initial selection, then render it once
      // the strategy is known. Best-effort: if prepare fails/cold-sockets it
      // leaves mode='local' and the initial render shows the server-
      // unavailable error via renderDockedSelectionLocal.
      //
      // Superseding (rapid re-root before the prepare resolves) is handled by
      // the render-generation machinery: prepareDockedServerRender bumps the
      // generation and gates its own strategy install, and the single-mode
      // path in renderDockedMarkdownForSelection discards stale replies by
      // generation. The snapshot path is an instant cache lookup keyed by the
      // current selection's uuid. So this deferred render is correct for the
      // newest root without any additional guard here. (Earlier bogus wipes /
      // one-click-behind behavior were caused by the content-bridge treating
      // generic SW acks as WebSocket CLOSED — fixed in content-bridge.js — not
      // by this path.)
      setDockedSelection(0, false);
      prepareDockedServerRender(projectEl).then(() => {
        // SORTED LIST: when a timestamp sort is active and the server returned
        // ordered rows, rebuild the top-half list from them so it mirrors the
        // sorted bottom half (the DOM-walk list built above is in document
        // order). Re-anchor the selection at row 0 of the sorted list.
        if (applySortedServerRows(projectEl)) {
          setDockedSelection(0, false);
        }
        renderDockedMarkdownForSelection();
        // Evaluate the warning bar AFTER selection + render, with a valid
        // selection, so the completeness proof can actually run. Priority
        // mirrors the single-mode path: server warnings (root mismatch /
        // cache stale) win; otherwise the scroll-to-bottom warning, which
        // updateDockedWarning suppresses via selectionProvablyComplete when a
        // node follows the rendered subtree.
        const higherPriorityWarning = applyDockedServerWarning();
        if (!higherPriorityWarning) {
          try { updateDockedWarning(projectEl); } catch (e) { /* non-fatal */ }
        }
      });
    }
  }

  function showMarkdownPreview(projectEl) {
    // FLOATING POPUP REMOVED (Dan, June 2026; dead code deleted July 2026). The
    // docked split-panel modal fully replaces the legacy cursor-anchored
    // floating popup. showMarkdownPreview is now an UNCONDITIONAL router into
    // the docked panel: every node click/focus that reaches here opens (or
    // re-roots) the dock. The old popup body and its helpers
    // (__dead_showMarkdownPreview_legacy_popup, ensureMarkdownPreviewPopup, and
    // the in-file section walker collectVisibleMarkdownSection) were deleted in
    // the July 2026 sole-renderer cleanup. hideMarkdownPreview remains as a
    // no-op stub (kept only so its remaining callers don't break).
    if (!projectEl) {
      return;
    }
    showDockedMarkdownPanel(projectEl);
    return;
  }

  // @beacon[
  //   id=glimpse-md-preview@selection-listener,
  //   role=markdown-preview-selection-listener,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Capture-phase click/focusin listener that drives markdown preview popup visibility based on which Workflowy element the user is interacting with,
  // ]
  function initializeMarkdownPreview() {
    function handleSelectionEvent(evt) {
      // The preview surface is active when EITHER the floating MD-preview
      // toggle is ON, OR dock mode is enabled. Dock mode is self-sufficient:
      // turning on 'Dock: RIGHT' should show the panel on the next node focus
      // even if the floating 'MD preview' toggle is OFF.
      // The preview is "active" (so node clicks/arrows drive it) when ANY of:
      //   - the floating MD-preview toggle is ON, or
      //   - dock MODE is on (md_preview_docked), or
      //   - the docked panel is currently SHOWN on screen.
      // The last condition is what makes "click a node → it becomes the modal
      // root" keep working even after the persisted dock flag has been toggled
      // around — the visible panel itself is the source of truth.
      const dockedActive = !!(extensionSettings && extensionSettings.md_preview_docked)
        || isDockedPanelShown();
      if (!markdownPreviewEnabled && !dockedActive) return;
      const target = evt.target;
      if (!target || !(target instanceof Element)) {
        return;
      }
      const docked = dockedActive;
      // Ignore events originating inside the popup itself.
      if (mdPreviewPopupEl && mdPreviewPopupEl.contains(target)) {
        return;
      }
      // Ignore events originating inside the docked panel itself (its own
      // ribbon/list/render handle their own interactions).
      if (dockedPanelEl && dockedPanelEl.contains(target)) {
        return;
      }
      // Ignore events originating inside any GLIMPSE widget chrome
      // (UUID Navigator, F12 popup, hover tooltip, etc.).
      if (
        (uuidNavigatorEl && uuidNavigatorEl.contains(target)) ||
        (typeof f12PopupEl !== 'undefined' && f12PopupEl && f12PopupEl.contains(target)) ||
        (typeof uuidTooltipEl !== 'undefined' && uuidTooltipEl && uuidTooltipEl.contains(target))
      ) {
        return;
      }
      const projectEl = target.closest('div[projectid]');
      if (!projectEl) {
        // Click landed outside any Workflowy node. In DOCK mode the panel is
        // persistent (closed only via its ✕ button or Ctrl+F1), so a stray
        // outside click must NOT tear it down. In floating mode, hide.
        if (!docked) hideMarkdownPreview();
        return;
      }
      // If the click landed inside the node's NOTE area: in floating mode hide
      // the popup (Workflowy expands the note natively, making the popup
      // redundant). In dock mode, leave the persistent panel as-is.
      const notesContainer = projectEl.querySelector(':scope > .notes');
      if (notesContainer && notesContainer.contains(target)) {
        if (!docked) hideMarkdownPreview();
        return;
      }
      showMarkdownPreview(projectEl);
    }

    // Capture-phase so we run before Workflowy's own handlers and before
    // any stopPropagation() in event-handler chains can hide events from
    // us.
    document.addEventListener('click', handleSelectionEvent, true);
    document.addEventListener('focusin', handleSelectionEvent, true);

    // User-customizable close shortcut for MD preview popup. Escape is not
    // used because Workflowy consumes Escape inside its focused editor
    // before our handlers can reliably intercept it. Default:
    // Ctrl+F1.
    function isMdPreviewCloseShortcut(evt) {
      const binding = hotkeyConfig.markdown_preview_close || 'Ctrl+F1';
      if (matchesHotkey(evt, binding)) return true;

      // Keyboard-layout compatibility for a customized slash binding: on
      // some layouts/browsers Ctrl+Shift+/ reports event.key as '?' rather
      // than '/'. Treat '/' and '?' as equivalent ONLY for this exact
      // binding shape.
      const compact = String(binding || '').replace(/\s+/g, '').toLowerCase();
      const key = String(evt && evt.key || '').toLowerCase();
      if ((compact === 'ctrl+shift+/' || compact === 'ctrl+shift+?') &&
          evt && evt.ctrlKey === true && evt.shiftKey === true &&
          evt.altKey === false && evt.metaKey === false &&
          (key === '/' || key === '?')) {
        return true;
      }
      return false;
    }
    window.addEventListener('keydown', (evt) => {
      if (!isMdPreviewCloseShortcut(evt)) return;
      const popupOpen = mdPreviewPopupEl && mdPreviewPopupEl.style.display !== 'none';
      const dockOpen = dockedPanelEl && dockedPanelEl.style.display !== 'none';
      if (!popupOpen && !dockOpen) return;
      evt.preventDefault();
      evt.stopPropagation();
      evt.stopImmediatePropagation();
      if (popupOpen) hideMarkdownPreview();
      if (dockOpen) hideDockedMarkdownPanel();
    }, true);

    // Reposition the DOCKED panel on window RESIZE: re-apply its width and
    // list-fraction so the viewport-geometry change is honored (its
    // top/right/bottom pins handle height automatically). The legacy floating
    // popup had its own resize-reposition tail here; that popup was deleted in
    // the July 2026 sole-renderer cleanup, so only the docked-panel branch
    // remains.
    function reposition() {
      if (dockedPanelEl && dockedPanelEl.style.display !== 'none') {
        applyDockWidth();
        applyDockListFraction();
      }
    }
    window.addEventListener('resize', reposition);
  }
  // @beacon-close[
  //   id=glimpse-md-preview@module,
  // ]

  // @beacon[
  //   id=glimpse-loading@standalone-dom-bootstrap,
  //   role=standalone client DOM-ready bootstrap,
  //   slice_labels=nexus-loading-flow,
  //   kind=span,
  //   show_span=true,
  //   comment=Main standalone-client entrypoint: wait for DOM readiness, then initialize websocket connectivity plus UUID/F12/mutation helpers,
  // ]
  // Wait for DOM to be ready, then connect and initialize helpers
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      console.log('[GLIMPSE Cache] DOM ready, connecting...');
      connectWebSocket();
      requestHotkeyConfig();
      initializeUuidHoverHelper();
      initializeUuidNavigator();
      initializeMutationNotifications();
      initializeMarkdownPreview();
      startModalKeepalive();
    });
  } else {
    console.log('[GLIMPSE Cache] DOM already ready, connecting...');
    connectWebSocket();
    requestHotkeyConfig();
    initializeUuidHoverHelper();
    initializeUuidNavigator();
    initializeMutationNotifications();
    initializeMarkdownPreview();
    startModalKeepalive();
  }
  
  console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] ✅ Standalone client loaded`);
  // @beacon-close[
  //   id=glimpse-loading@standalone-dom-bootstrap,
  // ]
  
})();
