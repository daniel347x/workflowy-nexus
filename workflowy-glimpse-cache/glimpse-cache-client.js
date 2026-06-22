/**
 * Workflowy GLIMPSE Cache - Standalone WebSocket Client
 * 
 * Injected directly into Workflowy desktop app (Electron).
 * No Chrome extension APIs - pure WebSocket + DOM extraction.
 */

(function() {
  'use strict';

  // @beacon[
  //   id=auto-beacon@__lambdao_1.GLIMPSE_VERSION@1-6n9o,
  //   role=__lambdao_1.GLIMPSE_VERSION@1,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  const GLIMPSE_VERSION = '3.41.0';
  console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Standalone client initializing...`);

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
  // @beacon[
  //   id=auto-beacon@__lambdao_1.BRIDGE_SENTINEL@1-875c,
  //   role=__lambdao_1.BRIDGE_SENTINEL@1,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  const BRIDGE_SENTINEL = '__glimpse_bridge__';

  // @beacon[
  //   id=auto-beacon@__lambdao_1.BridgeSocket-orob,
  //   role=__lambdao_1.BridgeSocket,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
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
          if (typeof this.onopen === 'function') {
            try { this.onopen({}); } catch (e) { console.error('[GLIMPSE Cache] onopen threw:', e); }
          }
        } else if (payload.event === 'close') {
          this.readyState = WebSocket.CLOSED;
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

  // @beacon[
  //   id=auto-beacon@__lambdao_1.matchesHotkey-8w6o,
  //   role=function matchesHotkey(event, binding),
  //   slice_labels=nexus--glimpse-extension,f12-popup,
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
  //   slice_labels=nexus--glimpse-extension,f12-popup,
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
  //   slice_labels=nexus--glimpse-extension,f12-popup,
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


  // @beacon[
  //   id=auto-beacon@__lambdao_1.adoptExtensionSettings-y85j,
  //   role=function adoptExtensionSettings(incoming),
  //   slice_labels=nexus--glimpse-extension,nexus--config,nexus--note-sessions,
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
    // Re-render the widget's groups table so it reflects current settings.
    // No-op until the table body exists (widget built). getExpandTagPrefixes()
    // already reads the freshly-merged extensionSettings, so F8 itself needs
    // no extra wiring.
    try {
      if (typeof renderExpandGroupsTable === 'function') renderExpandGroupsTable();
    } catch (e) { /* ignore */ }
    // The global_tags list may have just changed (options-page edit broadcast
    // here, or initial load); refresh the read-only 'Global tags' view region
    // so it always reflects current settings. No-op until the region exists.
    try {
      if (typeof applyGlobalTagsSectionVisibility === 'function') applyGlobalTagsSectionVisibility();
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
  //   slice_labels=nexus--glimpse-extension,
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
  //   role=ƒ function getExpandTagPrefixes(),
  //   slice_labels=nexus--glimpse-extension,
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
  //   role=ƒ function tagTokenMatchesExpandPrefix(token),
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  //   comment=Test whether one tag token begins with any configured F8 expand prefix (strips a leading '#' before comparing),
  // ]
  function tagTokenMatchesExpandPrefix(token) {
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
  //   role=ƒ function nameHasNexusExpandTag(nameText),
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  //   comment=Plain-text-name check for F8 expansion: true when any whitespace-split tag token matches a configured expand prefix,
  // ]
  function nameHasNexusExpandTag(nameText) {
    if (!nameText) return false;
    const parts = nameText.split(/\s+/);
    return parts.some(p => p.startsWith('#') && tagTokenMatchesExpandPrefix(p));
  }

  // [DEPRECATED] kept for backwards compatibility if referenced elsewhere
  // prior nameHasNexusTag behavior: expansion only
  // @beacon[
  //   id=extract-node-name@222246,
  //   role=ƒ function nameHasNexusTag(nameText),
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function nameHasNexusTag(nameText) {
    return nameHasNexusExpandTag(nameText);
  }

  // Robust check: does this row have any Workflowy tag whose value starts with "#nexus--"?
  // We look both at the plain text (for older structures) and at the .contentTag
  // elements Workflowy uses for clickable tags (data-val="#tag")...
// @beacon[
//   id=extract-node-name@22225,
//   role=ƒ function rowHasNexusExpandTag(row),
//   slice_labels=nexus--glimpse-extension,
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
  //   role=ƒ function findVisibleNexusExpandNodes(),
  //   slice_labels=nexus--glimpse-extension,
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
//   role=ƒ function pruneNestedNexusRoots(nodes),
//   slice_labels=nexus--glimpse-extension,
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
//   role=ƒ function expandAllVisibleNexusRoots(options),
//   slice_labels=nexus--glimpse-extension,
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
  // @beacon[
  //   id=auto-beacon@getMarkerTags,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  //   comment=Live-read the user-configurable F10 marker-tag list from extensionSettings; falls back to the shipped default,
  // ]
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
  // @beacon[
  //   id=auto-beacon@toggleMarkerTagOnItem,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  //   comment=Add/remove a marker tag on an item's trailing tag region via WF.setItemName; preserves base text and all other tags,
  // ]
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
  //   slice_labels=nexus--glimpse-extension,f12-popup,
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

  function ensureMarkerPickerPopup() {
    if (markerPickerEl) return markerPickerEl;
    const el = document.createElement('div');
    el.id = 'glimpse-marker-picker-popup';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.minWidth = '240px';
    el.style.maxWidth = '420px';
    el.style.padding = '8px 10px';
    el.style.background = 'rgba(17, 17, 17, 0.96)';
    el.style.color = '#fff';
    el.style.fontSize = '12px';
    el.style.lineHeight = '1.4';
    el.style.border = '1px solid rgba(102, 179, 255, 0.35)';
    el.style.borderRadius = '8px';
    el.style.boxShadow = '0 8px 24px rgba(0, 0, 0, 0.45)';
    el.style.pointerEvents = 'auto';
    el.style.display = 'none';
    el.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    document.body.appendChild(el);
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
  //   slice_labels=nexus--glimpse-extension,f12-popup,
  //   kind=ast,
  //   comment=Inline numbered picker popup for choosing which marker tag F10 should toggle when 2+ are configured (keys 1-9 and 0 for the 10th; click for any),
  // ]
  function showMarkerTagPickerPopup(projectEl, item, markers) {
    hideUuidTooltip();
    const popup = ensureMarkerPickerPopup();
    popup.innerHTML = '';
    markerPickerState = { projectEl, item, markers };

    const title = document.createElement('div');
    title.textContent = 'F10 · Toggle marker tag';
    title.style.fontWeight = '600';
    title.style.marginBottom = '6px';
    popup.appendChild(title);

    markers.forEach((marker, i) => {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'center';
      row.style.gap = '8px';
      row.style.padding = '6px 4px';
      row.style.borderRadius = '6px';
      row.style.marginBottom = '2px';
      row.style.cursor = 'pointer';
      row.style.background = 'rgba(255, 255, 255, 0.03)';
      row.addEventListener('mouseenter', () => { row.style.background = 'rgba(102, 179, 255, 0.12)'; });
      row.addEventListener('mouseleave', () => { row.style.background = 'rgba(255, 255, 255, 0.03)'; });
      row.addEventListener('click', (evt) => {
        evt.stopPropagation();
        const item2 = markerPickerState && markerPickerState.item;
        hideMarkerPickerPopup();
        if (item2) toggleMarkerTagOnItem(item2, marker);
      });

      const keyEl = document.createElement('div');
      // Keys 1-9 select the first nine; 0 selects the tenth. Beyond ten, the
      // entry is click-only (no number shown).
      let keyLabel = '';
      if (i < 9) keyLabel = String(i + 1);
      else if (i === 9) keyLabel = '0';
      else keyLabel = '·';
      keyEl.textContent = keyLabel;
      keyEl.style.minWidth = '16px';
      keyEl.style.fontWeight = '700';
      keyEl.style.color = '#66b3ff';

      const labelEl = document.createElement('div');
      labelEl.textContent = '#' + marker;
      labelEl.style.fontSize = '12px';

      row.appendChild(keyEl);
      row.appendChild(labelEl);
      popup.appendChild(row);
    });

    const footer = document.createElement('div');
    footer.textContent = markers.length <= 10
      ? 'Press the number or click · ESC cancels'
      : 'Press 1-9 / 0 for first ten, or click any · ESC cancels';
    footer.style.marginTop = '6px';
    footer.style.fontSize = '10px';
    footer.style.color = '#999';
    popup.appendChild(footer);

    const rect = projectEl.getBoundingClientRect();
    const top = window.scrollY + (lastMousePos ? lastMousePos.y : rect.bottom) + 18;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : rect.left) + 12;
    popup.style.top = `${top}px`;
    popup.style.left = `${left}px`;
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-md-header-path,f12-popup,
  //   kind=span,
  //   comment=F9 duplicate-sibling MD_PATH picker UI + selection->explicit-line re-dispatch (Option C client completion),
  // ]
  let ambiguousMdPickerEl = null;
  let ambiguousMdPickerState = null;

  function ensureAmbiguousMdPickerPopup() {
    if (ambiguousMdPickerEl) return ambiguousMdPickerEl;
    const el = document.createElement('div');
    el.id = 'glimpse-ambiguous-md-picker-popup';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.minWidth = '320px';
    el.style.maxWidth = '560px';
    el.style.padding = '8px 10px';
    el.style.background = 'rgba(17, 17, 17, 0.96)';
    el.style.color = '#fff';
    el.style.fontSize = '12px';
    el.style.lineHeight = '1.4';
    el.style.border = '1px solid rgba(255, 179, 102, 0.45)';
    el.style.borderRadius = '8px';
    el.style.boxShadow = '0 8px 24px rgba(0, 0, 0, 0.45)';
    el.style.pointerEvents = 'auto';
    el.style.display = 'none';
    el.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    document.body.appendChild(el);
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
    hideAmbiguousMdPickerPopup();
    dispatchAmbiguousMdSelection(candidate);
    return true;
  }

  // Render the picker. candidates = [{occurrence, line, hint}], document order.
  function showAmbiguousMdPickerPopup(candidates, filePath, nodeId) {
    hideUuidTooltip();
    const popup = ensureAmbiguousMdPickerPopup();
    popup.innerHTML = '';
    ambiguousMdPickerState = { candidates, filePath, nodeId };

    const title = document.createElement('div');
    title.textContent = 'F9 \u2014 multiple headings share this path; pick one';
    title.style.fontWeight = '600';
    title.style.marginBottom = '6px';
    popup.appendChild(title);

    candidates.forEach((cand, i) => {
      const row = document.createElement('div');
      row.style.display = 'flex';
      row.style.alignItems = 'baseline';
      row.style.gap = '8px';
      row.style.padding = '6px 4px';
      row.style.borderRadius = '6px';
      row.style.marginBottom = '2px';
      row.style.cursor = 'pointer';
      row.style.background = 'rgba(255, 255, 255, 0.03)';
      row.addEventListener('mouseenter', () => { row.style.background = 'rgba(255, 179, 102, 0.12)'; });
      row.addEventListener('mouseleave', () => { row.style.background = 'rgba(255, 255, 255, 0.03)'; });
      row.addEventListener('click', (evt) => {
        evt.stopPropagation();
        const cand2 = ambiguousMdPickerState && Array.isArray(ambiguousMdPickerState.candidates)
          ? ambiguousMdPickerState.candidates[i]
          : null;
        hideAmbiguousMdPickerPopup();
        if (cand2) dispatchAmbiguousMdSelection(cand2);
      });

      const keyEl = document.createElement('div');
      let keyLabel = '';
      if (i < 9) keyLabel = String(i + 1);
      else if (i === 9) keyLabel = '0';
      else keyLabel = '\u2022';
      keyEl.textContent = keyLabel;
      keyEl.style.minWidth = '16px';
      keyEl.style.fontWeight = '700';
      keyEl.style.color = '#ffb366';

      const labelEl = document.createElement('div');
      // Show the disk line and a one-line hint (FILEBASE or first content line).
      const lineStr = (typeof cand.line === 'number' && cand.line > 0) ? `line ${cand.line}` : 'line ?';
      const hint = (cand.hint || '').toString().trim();
      labelEl.textContent = hint ? `${lineStr}  \u2014  ${hint}` : lineStr;
      labelEl.style.fontSize = '12px';
      labelEl.style.whiteSpace = 'nowrap';
      labelEl.style.overflow = 'hidden';
      labelEl.style.textOverflow = 'ellipsis';
      labelEl.style.maxWidth = '500px';

      row.appendChild(keyEl);
      row.appendChild(labelEl);
      popup.appendChild(row);
    });

    const footer = document.createElement('div');
    footer.textContent = candidates.length <= 10
      ? 'Press the number or click \u2014 ESC cancels'
      : 'Press 1-9 / 0 for first ten, or click any \u2014 ESC cancels';
    footer.style.marginTop = '6px';
    footer.style.fontSize = '10px';
    footer.style.color = '#999';
    popup.appendChild(footer);

    const top = window.scrollY + (lastMousePos ? lastMousePos.y : 120) + 18;
    const left = window.scrollX + (lastMousePos ? lastMousePos.x : 120) + 12;
    popup.style.top = `${top}px`;
    popup.style.left = `${left}px`;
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
  //   slice_labels=nexus--glimpse-extension,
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
  //   slice_labels=nexus--glimpse-extension,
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
  //   slice_labels=nexus--glimpse-extension,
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
  //   slice_labels=nexus--glimpse-extension,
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
//   slice_labels=f9-f12-handlers,nexus--glimpse-extension,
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

  // @beacon[
  //   id=auto-beacon@__lambdao_1.extractVisibleActionTree-9at3,
  //   role=__lambdao_1.extractVisibleActionTree,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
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
  //   role=__lambdao_1.extractNodeName,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function extractNodeName(element) {
    // @beacon[
    //   id=extract-node-name@glimpse-ext,
    //   role=🔱 extract-node-name,
    //   slice_labels=nexus--glimpse-extension,
    //   kind=span,
    //   comment=Extract node name text from Workflowy DOM element,
    // ]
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
    // @beacon-close[
    //   id=extract-node-name@glimpse-ext,
    // ]
    // SPAN DEMO END
    const nameContainer = element.querySelector(':scope > .name > .content > .innerContentContainer');
    return nameContainer ? nameContainer.textContent.trim() : 'Untitled';
  }
  
// @beacon[
//   id=extract-node-note@glimpse-ext,
//   role=ƒ function extractNodeNote(element),
//   slice_labels=nexus--glimpse-extension,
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
  //   role=ƒ function dewhitenText(text),
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function dewhitenText(text) {
    if (!text || typeof text !== 'string') return text;
    return text.replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  }

  // Markup-preserving variants for GLIMPSE JSON (do not strip HTML tags).
// @beacon[
//   id=auto-beacon@extractNodeNameHtml,
//   role=ƒ function extractNodeNameHtml(element),
//   slice_labels=nexus--glimpse-extension,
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
  //   role=ƒ function extractNodeNoteHtml(element),
  //   slice_labels=nexus--glimpse-extension,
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
  //   slice_labels=nexus--glimpse-extension,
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
//   slice_labels=nexus--glimpse-extension,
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
  
// @beacon[
//   id=auto-beacon@countNodesRecursive,
//   role=ƒ function countNodesRecursive(nodes),
//   slice_labels=nexus--glimpse-extension,
//   kind=ast,
// ]
  function countNodesRecursive(nodes) {
    let count = nodes.length;
    nodes.forEach(node => {
      if (node.children && node.children.length > 0) {
        count += countNodesRecursive(node.children);
      }
    });
    return count;
  }
  
  // @beacon[
  //   id=auto-beacon@__lambdao_1.calculateDepth-0q5d,
  //   role=__lambdao_1.calculateDepth,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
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
  
  // @beacon[
  //   id=auto-beacon@__lambdao_1.printTree-qrlj,
  //   role=__lambdao_1.printTree,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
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
  // @beacon[
  //   id=auto-beacon@connectWebSocket-fh7i,
   //   role=connectWebSocket,
  //   slice_labels=ra-websocket,nexus--config,nexus-loading-flow,
  //   kind=ast,
  // ]
  // ─────────────────────────────────────────────────────────────────────────
  // Broker endpoint identity (per-tab). The broker addresses logical Workflowy
  // tabs by endpoint_id; each tab owns a stable-per-tab id in sessionStorage
  // (survives reloads in this tab, unique vs other tabs, gone when tab closes)
  // plus an optional human alias the user can set in the UI to target this tab
  // by name (e.g. "spine"). tab_marker distinguishes physically-different tabs
  // that may share a CLONED sessionStorage after a tab-duplicate, so the broker
  // can detect and signal that collision.
  // ─────────────────────────────────────────────────────────────────────────
  const ENDPOINT_ID_KEY = 'glimpse_endpoint_id';
  const ENDPOINT_ALIAS_KEY = 'glimpse_endpoint_alias';

  // @beacon[
  //   id=auto-beacon@__lambdao_1.genId-vo2v,
  //   role=__lambdao_1.genId,
  //   slice_labels=nexus--glimpse-extension,ra-websocket,nexus--broker,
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
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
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
  //   slice_labels=nexus--glimpse-extension,ra-websocket,nexus--broker,
  //   kind=ast,
  // ]
  function regenerateEndpointId() {
    const id = genId('tab-');
    try { sessionStorage.setItem(ENDPOINT_ID_KEY, id); } catch (e) { /* ignore */ }
    return id;
  }

  function getEndpointAlias() {
    try { return sessionStorage.getItem(ENDPOINT_ALIAS_KEY) || null; } catch (e) { return null; }
  }

  // @beacon[
  //   id=broker-ext@set-endpoint-alias,
  //   role=setEndpointAlias(): set this tab's human alias (UI-facing) and re-register,
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function setEndpointAlias(alias) {
    try {
      if (alias) sessionStorage.setItem(ENDPOINT_ALIAS_KEY, alias);
      else sessionStorage.removeItem(ENDPOINT_ALIAS_KEY);
    } catch (e) { /* ignore */ }
    registerBrokerEndpoint();  // push the change to the broker immediately
    // Reflect the alias change in the browser tab title (if the feature is
    // enabled). Setting the alias renames the tab to 'Workflowy - <alias>';
    // clearing it releases the title back to Workflowy's own management.
    applyTabTitleFromAlias();
  }
  // Expose alias setter for the options/UI layer.
  try { self.glimpseSetEndpointAlias = setEndpointAlias; } catch (e) { /* ignore */ }

  // ─────────────────────────────────────────────────────────────────────────
  // Default GLIMPSE tab (Dan, June 2026)
  // ─────────────────────────────────────────────────────────────────────────
  //
  // A per-broker ROUTING PREFERENCE: the user presses 'Set default' in ONE
  // tab's UUID Explorer widget to make untargeted GLIMPSEs (target_tab omitted)
  // land on THAT tab even when several tabs are connected — instead of the
  // broker returning a multi-tab 'ambiguous' error. The broker holds the
  // designation IN MEMORY (transient; tied to this tab's endpoint_id) and
  // broadcasts 'default_endpoint_changed' to every tab so each widget can show
  // the right button state. Pressing 'Set default' on the tab that is ALREADY
  // the default clears it (toggle).
  //
  // brokerDefaultEndpointId mirrors the broker's current default for THIS
  // browser's view; defaultTabBtnEl is the button whose label we keep in sync.
  let brokerDefaultEndpointId = null;
  let defaultTabBtnEl = null;
  // Header-strip default-tab STAR (Dan, July 2026). A tiny gold/gray star in
  // the always-visible UUID Explorer header (immediately left of the collapse
  // arrow) so the user can see AND set whether THIS tab is the default GLIMPSE
  // target without expanding the UUID-handling section. Gold ⭐ = default; gray
  // ☆ = not default. Click sets THIS tab as default (set-only, never clears;
  // clicking the gold star is a no-op). Kept in sync by renderDefaultTabBtnLabel.
  let defaultTabStarEl = null;

  // Render the 'Set default' / 'Default tab ✓' button label from the current
  // broker default vs this tab's own endpoint_id. Safe to call before the
  // button exists (no-op until initializeUuidNavigator builds it).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDefaultTabBtnLabel-oe1q,
  //   role=__lambdao_1.renderDefaultTabBtnLabel,
  //   slice_labels=nexus--glimpse-extension,nexus--broker,
  //   kind=ast,
  // ]
  function renderDefaultTabBtnLabel() {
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
  //   role=setThisTabAsDefault(): set THIS tab as the broker's default GLIMPSE target (set-only),
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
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
  //   role=__lambdao_1.applyDefaultTabState,
  //   slice_labels=nexus--glimpse-extension,nexus--broker,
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
  //   role=toggleDefaultTab(): set/clear THIS tab as the broker's default GLIMPSE target,
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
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

  // Re-assert the desired title if something (Workflowy) changed it. Guarded
  // so we never write a value equal to the current one (no observer loop).
  function _enforceTabTitle() {
    if (!_tabTitleDesired) return;
    try {
      if (document.title !== _tabTitleDesired) {
        document.title = _tabTitleDesired;
      }
    } catch (e) { /* ignore */ }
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
  //   role=__lambdao_1.applyTabTitleFromAlias,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function applyTabTitleFromAlias() {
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
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function registerBrokerEndpoint() {
    try {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      ws.send(JSON.stringify({
        action: 'endpoint_register',
        endpoint_id: getEndpointId(),
        alias: getEndpointAlias(),
        title: (typeof document !== 'undefined' ? document.title : null),
        url: (typeof location !== 'undefined' ? location.href : null),
        tab_marker: TAB_MARKER,
      }));
    } catch (e) {
      console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] registerBrokerEndpoint failed:`, e);
    }
  }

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
      //   slice_labels=f9-f12-handlers,ra-websocket,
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
            const reply = {
              action: 'get_extension_settings_result',
              success: true,
              note_session_tags: hashed(nsTags),
              global_tags: hashed(globalTags),
              default_note_sessions_parent:
                (typeof extensionSettings.default_note_sessions_parent === 'string'
                  ? extensionSettings.default_note_sessions_parent.trim()
                  : '') || null,
              request_id: request.request_id,
            };
            ws.send(JSON.stringify(reply));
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
          } else if (request.action === 'bulk_generate_markdown_result') {
            handleBulkGenerateMarkdownResult(request);
          } else if (request.action === 'classify_bulk_materialize_result') {
            // F12+4 bulk eligibility verdict (the FIRST server-queried menu-
            // visibility decision). Resolve the pending popup promise keyed by
            // node_id so showF12ActionPopup can enable/append the '4' row.
            handleClassifyBulkMaterializeResult(request);
          } else if (request.action === 'bulk_materialize_markdown_result') {
            handleBulkMaterializeMarkdownResult(request);
          } else if (request.action === 'expand_nexus_roots') {
            // Agent-triggered: expand all visible #nexus-- roots
            const opts = request.options || {};
            expandAllVisibleNexusRoots(opts);
            ws.send(JSON.stringify({
              success: true,
              action: 'expand_nexus_roots_result',
              expanded: true
            }));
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
            // No further action required; the next carto_list_jobs poll will update the UI.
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
        ws = null;
        try {
          // eslint-disable-next-line no-undef
          window.ws = null;
        } catch (e) {
          // Ignore if window not available.
        }
        isConnecting = false;
        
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
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,f9-f12-handlers,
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

  // UUID Navigator widget state
  let uuidNavigatorEl = null;
  let uuidNavigatorInputEl = null;
  let uuidNavigatorOutputEl = null;
  let uuidNavigatorToggleEl = null;
  // Initialized to TRUE because the widget RENDERS FULL/EXPANDED at initial
  // page load (the default markup is the full widget). Previously this started
  // false while the DOM was visually expanded, so the FIRST click of the
  // collapse toggle did `expanded = !false = true` -- i.e. it "expanded" the
  // already-expanded widget (a visible 1px re-render nudge) instead of
  // minimizing, forcing a SECOND click to actually minimize. Starting true
  // makes the flag honest about the load-time visual state, so the first
  // toggle click correctly flips true->false and minimizes immediately.
  let uuidNavigatorExpanded = true;
  // True only when the WHOLE widget is collapsed to just its header (set by
  // applyUuidNavigatorMinimizeState). Drives the click-anywhere-to-expand
  // behavior; distinct from uuidNavigatorExpanded. (It stays false at initial
  // load -- the widget is full, not minimized -- which is correct.)
  let uuidNavigatorMinimized = false;
  // The 'UUID Explorer' title <span>; remembered so the minimize logic can
  // hide it when collapsed (leaving just the default-tab star + re-expand arrow
  // in the tiny remaining strip).
  let uuidNavigatorTitleEl = null;
  // Container for async CARTO_REFRESH job summaries (F12)
  let cartoJobsEl = null;
  // Polling interval handle for CARTO job status
  let cartoJobsInterval = null;
  // Snapshot of the CARTO status line(s) currently displayed in the widget,
  // assembled from the STRUCTURED job data by handleCartoJobsResult (NOT
  // scraped from the DOM, so it's always clean multi-line text). The widget's
  // 'Copy status' button copies exactly this. Updated on every poll render so
  // a click always copies what is on screen at that instant.
  let lastRenderedCartoStatusLines = [];
  // Watchdog for /nodes-export cache refresh status. If the terminal
  // result WebSocket message is dropped/missed, do not leave the widget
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
  //   role=ensureUuidTooltipElement,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function ensureUuidTooltipElement() {
    if (uuidTooltipEl) return uuidTooltipEl;
    const el = document.createElement('div');
    el.id = 'glimpse-uuid-tooltip';
    el.style.position = 'absolute';
    el.style.zIndex = '9999';
    el.style.padding = '4px 8px';
    el.style.background = 'rgba(0, 0, 0, 0.85)';
    el.style.color = '#fff';
    el.style.fontSize = '11px';
    el.style.borderRadius = '4px';
    el.style.pointerEvents = 'none';
    el.style.maxWidth = '800px';
    el.style.maxHeight = '80vh'; // Use viewport height (allows up to 80% of screen)
    el.style.overflowY = 'auto';
    el.style.whiteSpace = 'pre-wrap';
    el.style.wordWrap = 'break-word';
    el.style.overflow = 'hidden';
    el.style.textOverflow = 'ellipsis';
    el.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    el.style.boxShadow = '0 2px 6px rgba(0,0,0,0.4)';
    el.style.display = 'none';
    document.body.appendChild(el);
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
      
      // Add hanging indent styling (matches UUID Explorer)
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,f12-popup,
  //   kind=ast,
  // ]
  function ensureF12ActionPopup() {
    if (f12PopupEl) return f12PopupEl;
    const el = document.createElement('div');
    el.id = 'glimpse-f12-popup';
    el.style.position = 'absolute';
    el.style.zIndex = '10000';
    el.style.minWidth = '280px';
    el.style.maxWidth = '420px';
    el.style.padding = '8px 10px';
    el.style.background = 'rgba(17, 17, 17, 0.96)';
    el.style.color = '#fff';
    el.style.fontSize = '12px';
    el.style.lineHeight = '1.4';
    el.style.border = '1px solid rgba(102, 179, 255, 0.35)';
    el.style.borderRadius = '8px';
    el.style.boxShadow = '0 8px 24px rgba(0, 0, 0, 0.45)';
    el.style.pointerEvents = 'auto';
    el.style.display = 'none';
    el.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    document.body.appendChild(el);
    f12PopupEl = el;
    return el;
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.hideF12ActionPopup-g2d0,
  //   role=function hideF12ActionPopup(),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,f12-popup,
  //   kind=ast,
  // ]
  function hideF12ActionPopup() {
    if (f12PopupEl) {
      f12PopupEl.style.display = 'none';
    }
    f12PopupState = null;
  }

  // @beacon[
  //   id=glimpse-path@noteHasPathOrRootHeader,
  //   role=function noteHasPathOrRootHeader(noteText),
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Detect whether a Workflowy note carries Path:/Root: Cartographer headers,
  // ]
  function noteHasPathOrRootHeader(noteText) {
    return String(noteText || '')
      .split('\n')
      .some((line) => {
        const stripped = line.trim();
        return stripped.startsWith('Path:') || stripped.startsWith('Root:');
      });
  }

  // @beacon[
  //   id=glimpse-path@getCartographerHeaderInfo,
  //   role=function getCartographerHeaderInfo(noteText),
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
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
  //   role=function dispatchF12RefreshAction(state, cartoAsync),
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
  //   comment=Route extension-side F12 actions to file vs folder refresh requests based on classified Path:/Root: semantics,
  // ]
  function dispatchF12RefreshAction(state, cartoAsync) {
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
    ws.send(JSON.stringify(payload));

    let message = 'Starting refresh...';
    if (state.targetType === 'folder') {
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,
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
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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

  // @beacon[
  //   id=glimpse-path@getF12ActionOptions,
  //   role=function getF12ActionOptions(state),
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,f12-popup,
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
      return [buildMaterializeOption(state)];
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
        baseNodeActions.push(buildMaterializeOption(state));
      }
      return baseNodeActions;
    }

    // Build the single F12+4 materialize/explode option object (key '4').
    // Shared by BOTH the synthetic 'materialize' target (raw, not-yet-mapped
    // childless note node) AND the 'node' target append-path (an already-
    // mapped childless Markdown heading leaf). Returns ONE option object;
    // callers wrap it in an array or push it onto the node-action list.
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

      // Shared sender: emit the materialize_markdown_file frame. keepGenerated
      // is honored by the server ONLY in the markdown-inside-markdown
      // (is_temporary) regime; it is harmless/ignored otherwise.
      const sendMaterialize = (keepGenerated) => {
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
        ws.send(JSON.stringify(frame));
        showTransientHoverText(state.projectEl, materializeHoverText, 8000);
      };
      // Expose for the second-stage Save/Delete popup (md-in-md case).
      state.sendMaterialize = sendMaterialize;

      return {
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
            sendMaterialize(false);
          }
        },
      };
    }

    return [];
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.executeF12PopupAction-b3zu,
  //   role=function executeF12PopupAction(selectionKey),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,f12-popup,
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

  // @beacon[
  //   id=glimpse-path@showF12ActionPopup,
  //   role=function nodeHasAnyChildren(projectEl),
  //   slice_labels=f9-f12-handlers,nexus--glimpse-extension,nexus-path-resolution-logic,carto-rev-markdown-materialize,f12-popup,
  //   kind=ast,
  //   comment=Top-level F12 popup entrypoint that classifies the current node using Path:/Root: semantics before presenting actions | F12+4 eligibility check: does a Workflowy node have ANY children (visible OR hidden/collapsed)? Mirrors the canonical hidden-children detection in extractChildren() (visible child row, OR .collapsed class, OR an expand-toggle icon). F12+4 (materialize note -> .md) requires a CHILDLESS node so the auto-F12+1 reconcile is a pure create; the server re-checks authoritatively against the cache as belt-and-suspenders.,
  // ]
  // F12+4 eligibility helper: does this node have ANY children (visible OR
  // hidden/collapsed)? Mirrors the canonical hidden-children detection in
  // extractChildren(): a node has children iff it has a visible rendered child
  // row, OR it is collapsed, OR it shows an expand toggle. F12+4 (materialize
  // note -> .md) requires a CHILDLESS node so the auto-F12+1 reconcile is a
  // pure create. The server re-checks this authoritatively against the cache.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,
  //   kind=ast,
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
    f12PopupState = state;

    // Full popup (re)render. Factored into a closure so the async bulk-F12+4
    // verdict can append a '4' row and re-render in place without rebuilding
    // the whole show path. Rebuilds title + subtitle + rows + footer from the
    // current state.actions + bulkPlaceholder flag.
    const renderPopup = () => {
      popup.innerHTML = '';
      const title = document.createElement('div');
      title.textContent =
        bulkPlaceholder
          ? 'F12 · Bulk Markdown explode'
          : targetType === 'folder'
            ? 'F12 · Folder actions'
            : targetType === 'file'
              ? 'F12 · File actions'
              : targetType === 'materialize'
                ? (state.isMarkdownExplode
                    ? 'F12 · Explode Markdown note'
                    : 'F12 · Materialize Markdown')
                : 'F12 · Node actions';
      title.style.fontWeight = '600';
      title.style.marginBottom = '4px';

      const subtitle = document.createElement('div');
      subtitle.textContent = name || 'Untitled';
      subtitle.style.fontSize = '11px';
      subtitle.style.color = '#9ecbff';
      subtitle.style.marginBottom = '8px';
      subtitle.style.whiteSpace = 'nowrap';
      subtitle.style.overflow = 'hidden';
      subtitle.style.textOverflow = 'ellipsis';

      popup.appendChild(title);
      popup.appendChild(subtitle);

      if (bulkPlaceholder && (!state.actions || !state.actions.length)) {
        // Placeholder shown while the bulk eligibility verdict is in flight.
        const pending = document.createElement('div');
        pending.textContent = 'Checking F12+4 eligibility…';
        pending.style.fontSize = '11px';
        pending.style.color = '#bbb';
        pending.style.marginBottom = '6px';
        popup.appendChild(pending);
      }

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
      const actionKeyHint = (Array.isArray(state.actions) && state.actions.length)
        ? state.actions.map((a) => a.key).join(' / ')
        : '1 / 2 / 3';
      footer.textContent = `Press ${actionKeyHint} or click · ESC cancels`;
      footer.style.marginTop = '6px';
      footer.style.fontSize = '10px';
      footer.style.color = '#999';
      popup.appendChild(footer);
    };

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
        state.actions.sort((a, b) => String(a.key).localeCompare(String(b.key)));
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
        // Stale-guard: only act if THIS node's popup is still the live one.
        if (!f12PopupState || f12PopupState.uuid !== uuid) return;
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
        if (!f12PopupState || f12PopupState.uuid !== uuid) return;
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Correlation map for the F12+4 bulk eligibility round-trip. Keyed by node_id -> {resolve, timer}. requestBulkMaterializeVerdict registers an entry and sends classify_bulk_materialize; handleClassifyBulkMaterializeResult resolves it. This is the FIRST server-queried F12 menu-visibility check; all other menu items remain client-side.
  // ]
  const pendingBulkMaterializeVerdicts = new Map();

  // @beacon[
  //   id=glimpse-path@handleClassifyBulkMaterializeResult,
  //   role=function handleClassifyBulkMaterializeResult(message),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Resolve the pending F12+4 bulk eligibility promise for message.node_id with the server verdict {show,mode,visible_option_enabled,all_option_enabled,...}.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=span,
  //   show_span=false,
  //   comment=Correlation map for the BULK F12+3 eligibility round-trip. Keyed by node_id -> {resolve, timer}. requestBulkF12p3Verdict registers an entry and sends classify_bulk_f12p3; handleClassifyBulkF12p3Result resolves it. Twin of the F12+4 pendingBulkMaterializeVerdicts map.
  // ]
  const pendingBulkF12p3Verdicts = new Map();

  // @beacon[
  //   id=glimpse-path@handleClassifyBulkF12p3Result,
  //   role=function handleClassifyBulkF12p3Result(message),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Resolve the pending BULK F12+3 eligibility promise for message.node_id with the server verdict {show,mode,reason,classification}. Twin of handleClassifyBulkMaterializeResult.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Fire the BULK F12+3 eligibility query (classify_bulk_f12p3) and return a Promise that resolves with the server verdict (or null on timeout). Unlike the F12+4 twin it needs NO child-visibility booleans (F12+3 bulk has no availability submenu). The server walks the cache ancestor chain (zoom-proof). Used on F12-popup open.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Fire the F12+4 bulk eligibility query (classify_bulk_materialize) and return a Promise that resolves with the server verdict (or null on timeout). The server walks the cache ancestor chain (zoom-proof) using the client-reported visible/hidden child booleans. Used on F12-popup open.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Return {hasVisible, hasHidden} for a node's children from the DOM. hasVisible = >=1 rendered child row. hasHidden = node is collapsed OR shows an expand toggle (children exist but are not rendered). The server cannot know visible-vs-hidden (it's pure DOM/expansion state), so the client must report it for the F12+4 bulk sub-option enable/disable decision.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Send the F12+4 bulk execution frame (bulk_materialize_markdown). walkMode 'visible' attaches the client visible-DOM subtree payload (extractVisibleActionTree); 'all' sends only the root UUID so the server walks the cache (incl. hidden). Carries persist_files + the live DOM ancestor chain + default_markdown_folder, mirroring the single-node F12+4 payload.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Second-stage BULK F12+3 sub-popup. Two choices: (1) recurse VISIBLE only and (2) recurse ALL incl. hidden. SIMPLER than the F12+4 bulk sub-popup -- NO persist checkbox (F12+3 just regenerates existing on-disk Markdown files in place; there is no temp/persist regime). Reuses f12PopupState.actions + executeF12PopupAction so the existing 1/2/ESC keydown handler drives it.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Send the BULK F12+3 execution frame (bulk_generate_markdown). walkMode 'visible' attaches the client visible-DOM subtree payload (extractVisibleActionTree); 'all' sends only the root UUID so the server walks the cache (incl. hidden). No persist/ancestor/default-folder fields needed -- F12+3 regenerates files already mapped on disk. Twin shape of dispatchF12BulkMaterialize minus the F12+4-only fields.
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

  // @beacon[
  //   id=glimpse-path@handleBulkGenerateMarkdownResult,
  //   role=function handleBulkGenerateMarkdownResult(message),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-full,
  //   kind=ast,
  //   comment=Feedback handler for the BULK F12+3 execution result: reports file_count / launched job count (and any errors) via the CARTO jobs widget status line; the N per-file F12+3 jobs each show their own status line as usual. Twin of handleBulkMaterializeMarkdownResult.
  // ]
  function handleBulkGenerateMarkdownResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_generate_markdown_result:`, message);
    if (!message) return;
    if (!message.success) {
      if (cartoJobsEl) {
        cartoJobsEl.textContent = `Bulk F12+3 failed: ${message.error || 'Unknown error'}`;
      }
      return;
    }
    const n = message.file_count || 0;
    const launched = message.launched || 0;
    const errs = (message.errors && message.errors.length) ? ` (${message.errors.length} error(s))` : '';
    if (cartoJobsEl) {
      if (n === 0) {
        cartoJobsEl.textContent = 'Bulk F12+3: no Markdown FILE nodes found under this node.';
      } else {
        cartoJobsEl.textContent = `Bulk F12+3: launched ${launched}/${n} F12+3 job(s)${errs}.`;
      }
    }
  }

  // @beacon[
  //   id=glimpse-path@handleBulkMaterializeMarkdownResult,
  //   role=function handleBulkMaterializeMarkdownResult(message),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Feedback handler for the F12+4 bulk execution result: reports leaf_count / launched job count (and any errors) via the CARTO jobs widget status line; the N per-leaf F12+1 jobs each show their own status line as usual.
  // ]
  function handleBulkMaterializeMarkdownResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_materialize_markdown_result:`, message);
    if (!message) return;
    if (!message.success) {
      if (cartoJobsEl) {
        cartoJobsEl.textContent = `Bulk F12+4 failed: ${message.error || 'Unknown error'}`;
      }
      return;
    }
    const n = message.leaf_count || 0;
    const launched = message.launched || 0;
    const errs = (message.errors && message.errors.length) ? ` (${message.errors.length} error(s))` : '';
    if (cartoJobsEl) {
      if (n === 0) {
        cartoJobsEl.textContent = 'Bulk F12+4: no qualifying Markdown leaves found under this node.';
      } else {
        cartoJobsEl.textContent = `Bulk F12+4: launched ${launched}/${n} F12+1 job(s)${errs}.`;
      }
    }
  }

  // @beacon[
  //   id=glimpse-path@showF12BulkMaterializePopup,
  //   role=function showF12BulkMaterializePopup(state, verdict),
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
  //   kind=ast,
  //   comment=Second-stage F12+4 BULK sub-popup. Two primary choices: (1) recurse VISIBLE only (enabled iff verdict.visible_option_enabled) and (2) recurse ALL incl. hidden (always enabled in bulk). Plus a two-line 'Persist backing .md files' checkbox (default OFF) whose sub-line states it ONLY applies to Markdown-in-Markdown leaves (a leaf already inside a mapped .md); plain Workflowy nodes are unmapped and always produce a kept .md so the toggle is a no-op for them. Reuses f12PopupState.actions + executeF12PopupAction so the existing 1/2/ESC keydown handler drives it. The checkbox state is read live at dispatch time.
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
  //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,nexus-path-resolution-logic,f12-popup,carto-rev-markdown-materialize,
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
        onSelect: () => state.sendMaterialize(false),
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
        onSelect: () => state.sendMaterialize(true),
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
  //   role=__lambdao_1.copyUuidForElement,
  //   slice_labels=nexus--glimpse-extension,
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
  //   role=__lambdao_1.buildMarkdownPathFromDom,
  //   slice_labels=nexus--glimpse-extension,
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

  // Resolve a Cartographer FILE/FOLDER/ROOT node's absolute on-disk path by
  // walking UP the DOM ancestor chain, collecting relative Path: segments
  // until an absolute base (an absolute Path: or a Root:) is found, then
  // joining base + reversed(relative chain).
  //
  // JS twin of the CORE of resolve_cartographer_path_from_node
  // (src/workflowy_mcp/client/api_client_nexus.py) — keep behavior-equivalent
  // for the common portability case (absolute Root: at the repo root +
  // relative Path: descendants). Intentionally OMITTED vs the Python twin:
  // the existence-checked filesystem fallbacks (node_name_segments /
  // drop_root_basename_segment) — a browser cannot stat the disk, so we cannot
  // verify candidate paths. Those fallbacks only fire on rare
  // wrong-segment-in-note glitches; for the normal case the primary join here
  // matches the Python result exactly. Returns the absolute path string, or
  // null if no absolute base was found in the ancestor chain.
  // @beacon[
  //   id=glimpse-path@resolveCartographerAbsPathFromDom,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,nexus-path-resolution-logic,
  //   kind=ast,
  //   comment=Modal/GLIMPSE twin of resolve_cartographer_path_from_node core: walk DOM ancestors composing Path:/Root: into an absolute on-disk path for the abs-path leader; no disk-existence fallbacks (browser cannot stat),
  // ]
  function resolveCartographerAbsPathFromDom(el) {
    if (!el) return null;

    // Pull the first Path:/Root: header value off a node's note, mirroring the
    // strict Python contract (header is ONLY the very first line; first token
    // must be exactly 'Path:' or 'Root:'). Returns { kind:'Path'|'Root', val }
    // or null.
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

    // Absolute-path detection mirroring Python _looks_absolute_path: a Windows
    // drive (C:\ / C:/), a UNC path (\\server), or a POSIX root (/...).
    function looksAbsolute(p) {
      const s = String(p || '');
      return /^[A-Za-z]:[\\/]/.test(s) || /^\\\\/.test(s) || /^\//.test(s);
    }

    const relChain = [];        // relative Path: segments, leaf-most first
    let baseAbs = null;         // first absolute base encountered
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

    if (baseAbs == null) return null;

    // PORTABILITY INVARIANT (mirrors Python): when a Root: is available AND we
    // have a relative chain, relative Path: values are repo-root-relative, so
    // join against rootAbs (NOT an intermediate absolute folder Path:) to
    // avoid duplicated segments. When there is no relative chain, baseAbs is
    // already the correct on-disk path (legacy absolute-Path: file nodes).
    let joinBase = baseAbs;
    if (rootAbs && relChain.length) joinBase = rootAbs;

    // Pick the separator from the base so Windows paths stay backslash-style.
    const sep = (joinBase.indexOf('\\') >= 0 || /^[A-Za-z]:/.test(joinBase)) ? '\\' : '/';
    let abs = joinBase.replace(/[\\/]+$/, '');
    for (let i = relChain.length - 1; i >= 0; i--) {
      const seg = relChain[i].replace(/[\\/]+$/, '').replace(/^[\\/]+/, '');
      if (seg) abs += sep + seg.replace(/[\\/]/g, sep);
    }
    return abs;
  }

  // Resolve a Cartographer FILE node's REPO-ROOT-RELATIVE path (NOT absolute)
  // by walking UP the DOM ancestor chain, exactly like
  // resolveCartographerAbsPathFromDom, but returning only the part BELOW the
  // repo root:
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
  // path instead of the bare file UUID. Reuses the SAME header-parse + walk
  // semantics as resolveCartographerAbsPathFromDom (its sibling above) — keep
  // the two behavior-equivalent for the walk; they differ ONLY in what they
  // return (absolute on-disk path vs repo-relative path / basename).
  // @beacon[
  //   id=glimpse-path@resolveCartographerRelPathFromDom,
  //   slice_labels=nexus--glimpse-extension,nexus-path-resolution-logic,ra-carto-jobs,
  //   kind=ast,
  //   comment=Sibling of resolveCartographerAbsPathFromDom: same DOM-ancestor Path:/Root: walk but returns the REPO-ROOT-RELATIVE path (root prefix omitted) for the CARTO jobs file= status tail; bare basename when the file node has its own absolute Path: and no relative chain; null when no Cartographer header is found.,
  // ]
  function resolveCartographerRelPathFromDom(el) {
    if (!el) return null;

    // Identical header parse to resolveCartographerAbsPathFromDom: the first
    // line of a node's note, first token exactly 'Path:' or 'Root:'.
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

  // Build verbose Markdown path (with UUIDs under each node) from DOM hierarchy
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildFullMarkdownPathFromDom-ybrl,
  //   role=__lambdao_1.buildFullMarkdownPathFromDom,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function buildFullMarkdownPathFromDom(el) {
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
      lines.push(`\`${node.uuid}\``);
      lines.push('');
    });

    lines.push('--> Use Leaf UUID:');
    lines.push(`\`${uuid}\``);

    return lines.join('\n');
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
  //   role=__lambdao_1.isValidUuid,
  //   slice_labels=nexus--glimpse-extension,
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
  //   role=__lambdao_1.extractUuidFromText,
  //   slice_labels=nexus--glimpse-extension,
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

  // UUID Navigator widget

  function generateRandomHash(length = 6) {
    const chars = 'abcdefghijklmnopqrstuvwxyz0123456789';
    let result = '';

    if (window.crypto && window.crypto.getRandomValues) {
      const arr = new Uint32Array(length);
      window.crypto.getRandomValues(arr);
      for (let i = 0; i < length; i++) {
        result += chars[arr[i] % chars.length];
      }
    } else {
      for (let i = 0; i < length; i++) {
        result += chars[Math.floor(Math.random() * chars.length)];
      }
    }

    return result;
  }

  // UUID Navigator widget
  // @beacon[
  //   id=auto-beacon@initializeUuidNavigator-i8gn,
  //   role=initializeUuidNavigator,
  //   slice_labels=ra-websocket,
  //   kind=ast,
  // ]
  // How far (px) to nudge the minimized widget in from the right edge so it
  // clears Workflowy's permanent bottom-right hover button. (Next week: expose
  // as a configurable extension setting.)
  const UUIDNAV_MINIMIZED_RIGHT_OFFSET_PX = 100;

  // Apply the current expanded/collapsed state to the WHOLE widget. When
  // collapsed (uuidNavigatorExpanded === false), hide every child of the
  // container EXCEPT the header row, collapse the container to fit just the
  // header, and offset it in from the right edge. When expanded, restore the
  // full widget chrome and original right offset. Idempotent.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.applyUuidNavigatorMinimizeState-jtop,
  //   role=__lambdao_1.applyUuidNavigatorMinimizeState,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function applyUuidNavigatorMinimizeState() {
    const container = uuidNavigatorEl;
    if (!container) return;
    const minimized = !uuidNavigatorExpanded;
    uuidNavigatorMinimized = minimized;
    const children = Array.from(container.children);
    children.forEach((child) => {
      const isHeader = child.getAttribute && child.getAttribute('data-glimpse-uuidnav-header') === '1';
      if (isHeader) {
        child.style.display = 'flex';
        // No bottom margin when minimized so the chrome is as compact as the
        // header itself.
        child.style.marginBottom = minimized ? '0' : '4px';
        // When minimized, hide the 'UUID Explorer' title text so the tiny
        // remaining strip shows just the default-tab STAR (gold \u2b50 / gray
        // \u2606) next to the re-expand arrow. The star is kept current by
        // renderDefaultTabBtnLabel() on every broker default_endpoint_changed
        // broadcast, so the miniaturized remainder reflects the active-tab
        // status live, exactly like the expanded header + the section button.
        // The whole strip remains clickable to re-expand (the star itself is
        // NOT separately clickable in this state -- its click handler still
        // calls setThisTabAsDefault, but visually the user just sees the strip
        // re-expand via the toggle; per Dan we deliberately keep the
        // re-expand-on-click behavior intact).
        if (uuidNavigatorTitleEl) {
          uuidNavigatorTitleEl.style.display = minimized ? 'none' : '';
        }
        return;
      }
      // Remember the element's original display once, so we can restore it.
      if (child._glimpseOrigDisplay === undefined) {
        child._glimpseOrigDisplay = child.style.display || '';
      }
      child.style.display = minimized ? 'none' : child._glimpseOrigDisplay;
    });
    if (minimized) {
      // Shrink to fit the header and pull in from the right edge to clear
      // Workflowy's own permanent hover button in the bottom-right corner.
      container.style.width = 'auto';
      container.style.maxWidth = 'max-content';
      container.style.right = `${UUIDNAV_MINIMIZED_RIGHT_OFFSET_PX}px`;
    } else {
      // Restore the full widget footprint and original position.
      container.style.width = '760px';
      container.style.maxWidth = '760px';
      container.style.right = '16px';
    }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.initializeUuidNavigator-as01,
  //   role=__lambdao_1.initializeUuidNavigator,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function initializeUuidNavigator() {
    if (uuidNavigatorEl) return;

    const container = document.createElement('div');
    container.id = 'glimpse-uuid-navigator';
    container.style.position = 'fixed';
    container.style.right = '16px';
    container.style.bottom = '16px';
    container.style.zIndex = '9999';
    container.style.background = 'rgba(0, 0, 0, 0.8)';
    container.style.color = '#fff';
    container.style.padding = '8px';
    container.style.borderRadius = '6px';
    container.style.fontSize = '11px';
    container.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    container.style.width = '760px';
    container.style.maxWidth = '760px';
    container.style.boxShadow = '0 2px 8px rgba(0,0,0,0.5)';

    const header = document.createElement('div');
    header.style.display = 'flex';
    header.style.alignItems = 'center';
    header.style.justifyContent = 'space-between';
    header.style.marginBottom = '4px';
    // Tag the header so the full-widget-minimize logic can keep it visible
    // while hiding every other child of the container.
    header.setAttribute('data-glimpse-uuidnav-header', '1');

    const title = document.createElement('span');
    title.textContent = 'UUID Explorer';
    // Remembered so applyUuidNavigatorMinimizeState can HIDE the title text
    // when the whole widget is minimized -- leaving the tiny remaining strip
    // as just the default-tab star + the re-expand arrow (the star is the
    // useful at-a-glance signal there; the long title is noise once collapsed).
    uuidNavigatorTitleEl = title;

    const toggle = document.createElement('button');
    toggle.textContent = '▾';
    toggle.style.background = 'transparent';
    toggle.style.border = 'none';
    toggle.style.color = '#fff';
    toggle.style.cursor = 'pointer';
    toggle.style.fontSize = '11px';

    toggle.addEventListener('click', () => {
      uuidNavigatorExpanded = !uuidNavigatorExpanded;
      toggle.textContent = uuidNavigatorExpanded ? '▾' : '▸';
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = uuidNavigatorExpanded ? 'block' : 'none';
      }
      // FULL-WIDGET MINIMIZE (Dan, June 2026): when collapsed, hide the ENTIRE
      // widget chrome except the header row, and nudge the widget ~100px in
      // from the right edge so it clears Workflowy's own permanent bottom-right
      // hover button. Restored on expand. (Next week: make the offset a setting.)
      applyUuidNavigatorMinimizeState();
    });

    // Default-tab STAR — lives in the always-visible header strip, immediately
    // to the LEFT of the collapse toggle arrow. Shows whether THIS tab is the
    // default GLIMPSE target (gold ⭐) or not (gray ☆) WITHOUT needing to open
    // the UUID-handling section, and clicking the gray star sets this tab as
    // the default (set-only; gold is a no-op). renderDefaultTabBtnLabel() keeps
    // its glyph/color in sync with the broker's default_endpoint_changed
    // broadcasts (the same liveness path that drives the section button).
    const defaultStar = document.createElement('span');
    defaultTabStarEl = defaultStar;
    defaultStar.textContent = '\u2606';
    defaultStar.style.fontSize = '13px';
    defaultStar.style.lineHeight = '1';
    defaultStar.style.marginRight = '6px';
    defaultStar.style.color = '#ffd479';
    defaultStar.style.opacity = '0.55';
    defaultStar.style.cursor = 'pointer';
    defaultStar.style.userSelect = 'none';
    defaultStar.title = 'Click to make THIS tab the default target for '
      + "GLIMPSEs that don't specify target_tab.";
    defaultStar.addEventListener('click', (evt) => {
      evt.stopPropagation();
      setThisTabAsDefault();
    });

    // Right-aligned group keeps the star sitting immediately to the LEFT of the
    // collapse toggle, rather than the header's space-between spreading them
    // apart (title pinned left; star + toggle pinned right, adjacent).
    const headerRight = document.createElement('span');
    headerRight.style.display = 'inline-flex';
    headerRight.style.alignItems = 'center';
    headerRight.appendChild(defaultStar);
    headerRight.appendChild(toggle);

    header.appendChild(title);
    header.appendChild(headerRight);

    // Initial render so the star reflects any default already known at build
    // time (e.g. a default_endpoint_changed broadcast that arrived before the
    // widget DOM existed and only set brokerDefaultEndpointId).
    try { renderDefaultTabBtnLabel(); } catch (e) { /* ignore */ }

    const row = document.createElement('div');
    uuidInputRowEl = row;
    row.style.display = 'flex';
    row.style.gap = '4px';
    row.style.marginBottom = '4px';
    // Allow the buttons to wrap onto multiple lines gracefully when shown on a
    // narrow widget, rather than overflowing; the row is hidden by default so
    // this only matters when the user toggles it open.
    row.style.flexWrap = 'wrap';

    const input = document.createElement('input');
    input.type = 'text';
    input.placeholder = 'Paste UUID...';
    input.style.flex = '1 1 auto';
    input.style.fontSize = '11px';
    input.style.padding = '2px 4px';
    // Explicit dark-on-white so the text is never invisible: the widget
    // container sets color:#fff, which inputs inherit, making typed text
    // white-on-white in some browser/theme combos. Pin it.
    input.style.color = '#000';
    input.style.background = '#fff';

    // The only UUID-Navigator action button: "Go". Always uses the full
    // ancestor-path view (uuidNavigatorFullMode = true). The previous
    // compact-mode "Go" button and the deprecated "hash" button have been
    // removed — the compact view turned out not to be useful in practice
    // and the hash button was a relic of an earlier workflow where Dan
    // hand-authored beacon ids.
    const goFullBtn = document.createElement('button');
    goFullBtn.textContent = 'Show Path';
    goFullBtn.style.fontSize = '11px';
    goFullBtn.addEventListener('click', () => {
      const value = input.value.trim();
      if (!value) return;
      
      if (!isValidUuid(value)) {
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'Invalid UUID format';
        }
        uuidNavigatorExpanded = true;
        if (uuidNavigatorToggleEl) {
          uuidNavigatorToggleEl.textContent = '▾';
        }
        return;
      }
      
      uuidNavigatorFullMode = true;
      requestUuidPath(value);
    });

    const pasteBtn = document.createElement('button');
    pasteBtn.textContent = 'Paste';
    pasteBtn.style.fontSize = '11px';
    pasteBtn.addEventListener('click', async () => {
      try {
        const text = await navigator.clipboard.readText();
        const extracted = extractUuidFromText(text);
        
        if (!extracted) {
          if (uuidNavigatorOutputEl) {
            uuidNavigatorOutputEl.style.display = 'block';
            uuidNavigatorOutputEl.textContent = 'Invalid UUID pasted from clipboard';
          }
          uuidNavigatorExpanded = true;
          if (uuidNavigatorToggleEl) {
            uuidNavigatorToggleEl.textContent = '▾';
          }
          return;
        }
        
        input.value = extracted;
        uuidNavigatorFullMode = true;
        requestUuidPath(extracted);
      } catch (err) {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Paste failed:`, err);
      }
    });

    const copyBtn = document.createElement('button');
    copyBtn.textContent = 'Copy Path';
    copyBtn.style.fontSize = '11px';
    copyBtn.addEventListener('click', () => {
      const value = input.value.trim();
      if (!value) return;

      if (!isValidUuid(value)) {
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'Invalid UUID format';
        }
        uuidNavigatorExpanded = true;
        if (uuidNavigatorToggleEl) {
          uuidNavigatorToggleEl.textContent = '▾';
        }
        return;
      }

      if (!ws || ws.readyState !== WebSocket.OPEN) {
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'WebSocket not connected (cannot resolve path to copy).';
        }
        return;
      }

      copyPathAfterNextUuidResult = true;
      uuidNavigatorFullMode = true;
      requestUuidPath(value);
    });

    const copyUuidBtn = document.createElement('button');
    copyUuidBtn.textContent = 'Copy UUID';
    copyUuidBtn.style.fontSize = '11px';
    copyUuidBtn.addEventListener('click', () => {
      const value = input.value.trim();
      if (!value) return;
      
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(value).catch((err) => {
          console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Copy UUID failed:`, err);
          fallbackCopy(value, () => {});
        });
      } else {
        fallbackCopy(value, () => {});
      }
    });
    
    const clearBtn = document.createElement('button');
    clearBtn.textContent = 'Clear';
    clearBtn.style.fontSize = '11px';
    clearBtn.addEventListener('click', () => {
      input.value = '';
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.textContent = '';
      }
    });

    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        const value = input.value.trim();
        if (value) {
          uuidNavigatorFullMode = true;
          requestUuidPath(value);
        }
      }
    });

    input.addEventListener('paste', (e) => {
      const clipboard = e.clipboardData || window.clipboardData;
      if (!clipboard) return;
      const data = clipboard.getData('text');
      if (!data) return;
      
      e.preventDefault();
      const extracted = extractUuidFromText(data);
      
      if (!extracted) {
        input.value = data.trim();
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'Invalid UUID format';
        }
        uuidNavigatorExpanded = true;
        if (uuidNavigatorToggleEl) {
          uuidNavigatorToggleEl.textContent = '▾';
        }
        return;
      }
      
      input.value = extracted;
      uuidNavigatorFullMode = true;
      requestUuidPath(extracted);
    });

    // ---------------------------------------------------------------------
    // Tab alias control (Dan, June 2026) — lives at the RIGHT end of the
    // button row (UUID field stays long; the alias is short by design).
    //
    // A human-friendly name for THIS Workflowy tab (browser endpoint), e.g.
    // 'spine'. When several Workflowy tabs are connected to the broker, an
    // agent targets one by passing target_tab='spine' to the glimpse tool;
    // the broker resolves the alias to this tab's endpoint. With a single tab
    // open, an alias is unnecessary (the broker auto-selects the only tab).
    // Aliases may be a multi-word PHRASE with spaces (e.g. 'my big project'):
    // the broker matches the alias as a WHOLE STRING (exact equality), never
    // splitting it into tokens, so internal spaces are fine. Only leading/
    // trailing whitespace is trimmed on commit. setEndpointAlias() writes
    // sessionStorage and re-registers the endpoint immediately; the box is
    // pre-populated from getEndpointAlias() so the current alias shows.
    // ---------------------------------------------------------------------
    const aliasInput = document.createElement('input');
    aliasInput.type = 'text';
    aliasInput.placeholder = 'tab alias';
    aliasInput.title = 'Human-friendly name for THIS Workflowy tab, so an agent can GLIMPSE it by passing target_tab="<alias>". May be a phrase with spaces (e.g. "spine" or "my big project"); it is matched as a whole string. Leave blank if you only use one tab.';
    // Wide enough to show a short phrase (aliases may now contain spaces),
    // while still far shorter than the UUID field so the row stays balanced.
    // Narrowed 150->100px (Dan, July 2026) to relieve top-row button-text
    // wrapping; later widened 100->200px now that the alias controls live on
    // their own dedicated second row (no longer competing for top-row space).
    aliasInput.style.flex = '0 0 200px';
    aliasInput.style.width = '200px';
    aliasInput.style.fontSize = '11px';
    aliasInput.style.padding = '2px 4px';
    // Explicit dark-on-white so typed text is never invisible (the widget
    // container's color:#fff would otherwise make it white-on-white).
    aliasInput.style.color = '#000';
    aliasInput.style.background = '#fff';
    try {
      const _currentAlias = getEndpointAlias();
      if (_currentAlias) aliasInput.value = _currentAlias;
    } catch (e) { /* ignore */ }

    // Commit the alias (trimmed) to this tab's endpoint. Empty string clears
    // it. setEndpointAlias() handles the sessionStorage write AND the broker
    // re-registration, so there's nothing else to do here.
    function commitAliasFromInput() {
      const value = aliasInput.value.trim();
      try {
        setEndpointAlias(value || null);
      } catch (e) {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] setEndpointAlias failed:`, e);
      }
    }

    const aliasSetBtn = document.createElement('button');
    aliasSetBtn.textContent = 'Set alias';
    aliasSetBtn.style.fontSize = '11px';
    aliasSetBtn.addEventListener('click', commitAliasFromInput);

    // 'Set default' / 'Default tab ✓' toggle button. Makes THIS tab the
    // default target for GLIMPSEs that omit target_tab (even with several tabs
    // open). The label is kept in sync across all tabs by the broker's
    // 'default_endpoint_changed' broadcast (see applyDefaultTabState). Stored
    // in a module ref so the broadcast handler can relabel it; rendered once
    // here for the initial (pre-broadcast) state.
    const defaultTabBtn = document.createElement('button');
    defaultTabBtn.style.fontSize = '11px';
    defaultTabBtnEl = defaultTabBtn;
    defaultTabBtn.addEventListener('click', toggleDefaultTab);
    renderDefaultTabBtnLabel();

    // Enter commits; blur commits too, so the user never has to click Set.
    aliasInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        commitAliasFromInput();
        aliasInput.blur();
      }
    });
    aliasInput.addEventListener('blur', commitAliasFromInput);

    row.appendChild(input);
    row.appendChild(pasteBtn);
    row.appendChild(goFullBtn);
    row.appendChild(copyBtn);
    row.appendChild(copyUuidBtn);
    row.appendChild(clearBtn);

    // Second row of the UUID-tools section: the tab-alias controls live on
    // their own line (instead of wrapping unpredictably off the end of the
    // first row). aliasRow shares the toggleable section's show/hide state
    // with `row` (see applyUuidInputRowVisibility / uuidInputRowSecondaryEl).
    const aliasRow = document.createElement('div');
    uuidInputRowSecondaryEl = aliasRow;
    aliasRow.style.display = 'flex';
    aliasRow.style.gap = '4px';
    aliasRow.style.marginBottom = '4px';
    aliasRow.style.flexWrap = 'wrap';
    aliasRow.style.alignItems = 'center';
    aliasRow.appendChild(aliasInput);
    aliasRow.appendChild(aliasSetBtn);
    aliasRow.appendChild(defaultTabBtn);

    const refreshBtn = document.createElement('button');
    refreshBtn.textContent = 'Refresh cache';
    refreshBtn.style.background = 'transparent';
    refreshBtn.style.border = 'none';
    refreshBtn.style.color = '#ccc';
    refreshBtn.style.cursor = 'pointer';
    refreshBtn.style.fontSize = '10px';
    refreshBtn.style.padding = '0';
    refreshBtn.style.margin = '0 0 4px 0';
    refreshBtn.addEventListener('click', () => {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'WebSocket not connected (cannot refresh cache).';
        }
        return;
      }
      const payload = { action: 'refresh_nodes_export_cache' };
      console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Sending refresh_nodes_export_cache request`);
      ws.send(JSON.stringify(payload));
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = 'block';
        uuidNavigatorOutputEl.textContent = 'Refreshing /nodes-export cache...';
        armRefreshCacheStatusWatchdog('manual refresh button');
      }
    });

    // ---------------------------------------------------------------------
    // Cache-refresh skip toggle (Dan, May 2026)
    //
    // When ON, server-side pre+post /nodes-export cache refreshes are
    // bypassed for the duration of the timer (default 60s). Use this when
    // firing 3+ F12+1 ops in parallel on non-overlapping files to avoid
    // serializing them on the 60s Workflowy rate-limit between refreshes.
    //
    // Default: OFF (safeties ON). Auto-reverts to OFF when the timer
    // expires. Click while ON to cancel early. Server state also resets
    // to OFF on MCP restart, which is the desired safe default.
    // ---------------------------------------------------------------------
    const skipToggleBtn = document.createElement('button');
    let skipToggleActive = false;
    let skipToggleCountdownInterval = null;
    let skipToggleDeadlineMs = 0;
    const SKIP_TOGGLE_DURATION_SEC = 60;

    function renderSkipToggleLabel() {
      if (!skipToggleActive) {
        skipToggleBtn.textContent = '\u{1F6AB} Skip refresh: OFF';
        skipToggleBtn.style.color = '#ccc';
        return;
      }
      const remainingMs = Math.max(0, skipToggleDeadlineMs - Date.now());
      const remainingSec = Math.ceil(remainingMs / 1000);
      skipToggleBtn.textContent = `\u{1F6AB} Skip refresh: ON (${remainingSec}s)`;
      skipToggleBtn.style.color = '#ff9966';
      if (remainingMs <= 0) {
        // Local auto-revert (server has also auto-expired by now).
        skipToggleActive = false;
        cacheRefreshSkipActiveForStatus = false;
        cacheRefreshSkipDeadlineMsForStatus = 0;
        if (skipToggleCountdownInterval) {
          clearInterval(skipToggleCountdownInterval);
          skipToggleCountdownInterval = null;
        }
        renderSkipToggleLabel();
      }
    }

    skipToggleBtn.style.background = 'transparent';
    skipToggleBtn.style.border = 'none';
    skipToggleBtn.style.cursor = 'pointer';
    skipToggleBtn.style.fontSize = '10px';
    skipToggleBtn.style.padding = '0';
    skipToggleBtn.style.margin = '0 0 4px 8px';
    renderSkipToggleLabel();

    skipToggleBtn.addEventListener('click', () => {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        if (uuidNavigatorOutputEl) {
          uuidNavigatorOutputEl.style.display = 'block';
          uuidNavigatorOutputEl.textContent = 'WebSocket not connected (cannot set skip toggle).';
        }
        return;
      }

      const newEnabled = !skipToggleActive;
      const payload = {
        action: 'set_cache_refresh_skip',
        enabled: newEnabled,
        duration_seconds: SKIP_TOGGLE_DURATION_SEC,
      };
      console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] Sending set_cache_refresh_skip:`, payload);
      ws.send(JSON.stringify(payload));

      // Optimistically update local UI state; the server will confirm via
      // set_cache_refresh_skip_result but the UX is snappier this way.
      skipToggleActive = newEnabled;
      if (newEnabled) {
        skipToggleDeadlineMs = Date.now() + SKIP_TOGGLE_DURATION_SEC * 1000;
        cacheRefreshSkipActiveForStatus = true;
        cacheRefreshSkipDeadlineMsForStatus = skipToggleDeadlineMs;
        if (skipToggleCountdownInterval) {
          clearInterval(skipToggleCountdownInterval);
        }
        skipToggleCountdownInterval = setInterval(renderSkipToggleLabel, 1000);
      } else {
        skipToggleDeadlineMs = 0;
        cacheRefreshSkipActiveForStatus = false;
        cacheRefreshSkipDeadlineMsForStatus = 0;
        if (skipToggleCountdownInterval) {
          clearInterval(skipToggleCountdownInterval);
          skipToggleCountdownInterval = null;
        }
      }
      renderSkipToggleLabel();
    });

    // ---------------------------------------------------------------------
    // Markdown Preview toggle REMOVED (Dan, July 2026)
    //
    // The 'MD preview' toggle button used to live here. It originally armed a
    // floating single-node NOTE-preview popup, but that floating popup was
    // deleted in June 2026 (showMarkdownPreview now unconditionally routes
    // into the docked modal). After that, the toggle had NO observable effect:
    // node clicks only reach the preview logic when the dock is already active
    // (dock mode on, or the dock panel shown), so flipping markdownPreviewEnabled
    // ON vs OFF produced identical behavior. It was purely confusing chrome, so
    // the button (and its label/handler) were removed.
    //
    // markdownPreviewEnabled is intentionally LEFT DECLARED below (permanently
    // false now that nothing flips it). The selection listener's guard
    // (`if (!markdownPreviewEnabled && !dockedActive) return;`) therefore
    // reduces to `if (!dockedActive) return;` — exactly the prior
    // toggle-OFF behavior — so removing the button changes nothing functionally.
    // ---------------------------------------------------------------------

    // ---------------------------------------------------------------------
    // 'Dock → right' toggle. Flips the MD preview between the legacy
    // floating-anchored popup (above/below the focused node) and a docked,
    // full-viewport-height panel pinned to the RIGHT edge of the screen. The
    // docked panel splits vertically into a flat node LIST (top) and the
    // rendered Markdown for the selected row (bottom), with a draggable
    // splitter between them. The dock preference is persisted in
    // extensionSettings.md_preview_docked so it survives reloads.
    // ---------------------------------------------------------------------
    const mdDockToggleBtn = document.createElement('button');
    mdDockToggleBtnEl = mdDockToggleBtn; // module ref so ✕ / show paths can sync it

    mdDockToggleBtn.style.background = 'transparent';
    mdDockToggleBtn.style.border = 'none';
    mdDockToggleBtn.style.cursor = 'pointer';
    mdDockToggleBtn.style.fontSize = '10px';
    mdDockToggleBtn.style.padding = '0';
    mdDockToggleBtn.style.margin = '0 0 4px 8px';
    // Initial label reflects whether the docked panel is currently SHOWN.
    setDockToggleLabel(isDockedPanelShown());

    // The toggle is a true ON/OFF for the docked modal, driven by the LABEL's
    // current state (read at click time), per Dan's spec:
    //   - If currently OFF → flip label to ON and SHOW the modal immediately
    //     (from the focused node / preserved state), without waiting for a
    //     Workflowy node click.
    //   - If currently ON → flip label to OFF and HIDE the modal (visual-only,
    //     preserving any frozen view). This is a second way to close it (the
    //     ✕ button is the other; both keep the label in sync).
    // Reading the label at click time (rather than a possibly-stale settings
    // flag) also fixes the old 'click once, pause, click again' desync.
    mdDockToggleBtn.addEventListener('click', () => {
      const currentlyOn = dockToggleLabelSaysOn();
      const next = !currentlyOn;
      setDockToggleLabel(next);
      persistMdPreviewSetting('md_preview_docked', next);
      hideMarkdownPreview(); // always hide the floating popup when toggling
      if (next) {
        showDockedMarkdownPanelPreserved();
      } else {
        hideDockedMarkdownPanelVisualOnly();
      }
    });

    // ---------------------------------------------------------------------
    // 'UUID tools: shown/hidden' toggle (Dan, July 2026). Shows/hides the wide
    // UUID input row (UUID box + Paste/Show Path/Copy Path/Copy UUID/Clear +
    // tab-alias controls). That row's buttons wrap on narrower widths and
    // inflate the widget height, so it defaults to HIDDEN and is revealed on
    // demand. Pure in-page visibility toggle (no persistence).
    // ---------------------------------------------------------------------
    const uuidRowToggleBtn = document.createElement('button');
    uuidRowToggleBtnEl = uuidRowToggleBtn;
    uuidRowToggleBtn.style.background = 'transparent';
    uuidRowToggleBtn.style.border = 'none';
    uuidRowToggleBtn.style.cursor = 'pointer';
    uuidRowToggleBtn.style.fontSize = '10px';
    uuidRowToggleBtn.style.padding = '0';
    // 12px right margin so its label doesn't run into the next toggle
    // ('Refresh cache'), which only has left padding.
    uuidRowToggleBtn.style.margin = '0 12px 4px 8px';
    uuidRowToggleBtn.title = 'Show/hide the UUID tools row (UUID box, Paste / Show Path / Copy Path / Copy UUID / Clear, and tab alias controls).';
    uuidRowToggleBtn.addEventListener('click', () => {
      uuidInputRowVisible = !uuidInputRowVisible;
      applyUuidInputRowVisibility();
    });
    // Initial label (row starts hidden).
    applyUuidInputRowVisibility();

    // ---------------------------------------------------------------------
    // 'Groups: shown/hidden' toggle (Dan, July 2026). Shows/hides the entire
    // F8 expand-group manager section (header row + table) below. Lives in
    // this same text-toggle row as Refresh cache / Skip refresh / Dock. The
    // section defaults to HIDDEN so the widget stays compact; clicking flips
    // it. Pure in-page visibility toggle (no persistence) — the group DATA is
    // unaffected, only whether the editor is on screen.
    // ---------------------------------------------------------------------
    const groupsToggleBtn = document.createElement('button');
    expandGroupsToggleBtnEl = groupsToggleBtn;
    groupsToggleBtn.style.background = 'transparent';
    groupsToggleBtn.style.border = 'none';
    groupsToggleBtn.style.cursor = 'pointer';
    groupsToggleBtn.style.fontSize = '10px';
    groupsToggleBtn.style.padding = '0';
    groupsToggleBtn.style.margin = '0 0 4px 8px';
    groupsToggleBtn.title = 'Show/hide the F8 expand-group manager (named prefix groups, one active at a time).';
    groupsToggleBtn.addEventListener('click', () => {
      expandGroupsSectionVisible = !expandGroupsSectionVisible;
      applyExpandGroupsSectionVisibility();
    });
    // Initial label (section starts hidden).
    applyExpandGroupsSectionVisibility();

    // ---------------------------------------------------------------------
    // 'Global tags' view button (Dan, 2026) — sits immediately to the RIGHT
    // of the expand-group view toggle. Reveals a read-only multiline region
    // showing the ACTIVE global tags the note-session system knows about, so
    // they can be scanned without opening the options page. Read-only for v1
    // (editing parity with Options is a nice-to-have, not required). The data
    // model is a flat list now but shaped so named tag GROUPS can layer on
    // later (the F8 expand_groups precedent) without re-architecting.
    // ---------------------------------------------------------------------
    const globalTagsToggleBtn = document.createElement('button');
    globalTagsToggleBtnEl = globalTagsToggleBtn;
    globalTagsToggleBtn.style.background = 'transparent';
    globalTagsToggleBtn.style.border = 'none';
    globalTagsToggleBtn.style.cursor = 'pointer';
    globalTagsToggleBtn.style.fontSize = '10px';
    globalTagsToggleBtn.style.padding = '0';
    globalTagsToggleBtn.style.margin = '0 0 4px 12px';
    globalTagsToggleBtn.title = 'Show/hide the global tags the note-session system knows about (read-only view; edit them in the extension options).';
    globalTagsToggleBtn.addEventListener('click', () => {
      globalTagsSectionVisible = !globalTagsSectionVisible;
      applyGlobalTagsSectionVisibility();
    });

    // The expandable read-only region: a small label + a textarea that we keep
    // disabled (scan-only) and fill from extensionSettings.global_tags.
    const globalTagsRegion = document.createElement('div');
    globalTagsRegionEl = globalTagsRegion;
    globalTagsRegion.style.marginTop = '2px';
    globalTagsRegion.style.display = 'none';
    const globalTagsLabel = document.createElement('div');
    globalTagsLabel.style.fontSize = '10px';
    globalTagsLabel.style.color = '#aaa';
    globalTagsLabel.textContent = 'Global tags (note-session system knows about):';
    const globalTagsArea = document.createElement('textarea');
    globalTagsAreaEl = globalTagsArea;
    globalTagsArea.readOnly = true;
    globalTagsArea.spellcheck = false;
    globalTagsArea.rows = 3;
    globalTagsArea.style.width = '100%';
    globalTagsArea.style.boxSizing = 'border-box';
    globalTagsArea.style.marginTop = '2px';
    globalTagsArea.style.fontSize = '10px';
    globalTagsArea.style.fontFamily = 'monospace';
    globalTagsArea.style.background = 'rgba(255,255,255,0.04)';
    globalTagsArea.style.color = '#ccc';
    globalTagsArea.style.border = '1px solid rgba(255,255,255,0.12)';
    globalTagsArea.style.borderRadius = '3px';
    globalTagsArea.style.resize = 'vertical';
    globalTagsRegion.appendChild(globalTagsLabel);
    globalTagsRegion.appendChild(globalTagsArea);
    // Initial label + content (region starts hidden).
    applyGlobalTagsSectionVisibility();

    const output = document.createElement('pre');
    output.style.margin = '0';
    output.style.marginTop = '4px';
    output.style.maxHeight = '160px';
    output.style.overflowY = 'auto';
    output.style.whiteSpace = 'pre-wrap';
    output.style.wordWrap = 'break-word';
    output.style.wordBreak = 'break-word';
    output.style.paddingLeft = '4px';
    // Ensure the rendered path text is manually selectable for partial copy
    output.style.userSelect = 'text';
    output.style.webkitUserSelect = 'text';
    output.style.MozUserSelect = 'text';
    output.style.display = 'none';

    // ---------------------------------------------------------------------
    // F8 EXPAND-GROUP MANAGER (Dan, July 2026)
    //
    // Primary surface for creating/selecting/editing the named prefix groups
    // that F8 acts on (exactly one active at a time). A header row with an
    // 'Add group' button, then a compact table: active-radio | name |
    // prefixes | delete. The radio picks the active group (F8 uses its
    // prefixes immediately, no reload). renderExpandGroupsTable() fills the
    // tbody from current settings and is re-run after every mutation; it is
    // also called once more after initial settings adoption (see the
    // settings-broadcast listener) so a freshly-loaded default appears.
    // @beacon[
    //   id=expand-groups@uuid-widget-ui,
    //   slice_labels=nexus--glimpse-extension,nexus--config,
    //   kind=span,
    //   comment=F8 expand-tag-prefix GROUP manager UI (selector + editable table) in the UUID Explorer widget,
    // ]
    const groupsHeaderRow = document.createElement('div');
    expandGroupsHeaderRowEl = groupsHeaderRow;
    groupsHeaderRow.style.display = 'flex';
    groupsHeaderRow.style.alignItems = 'center';
    groupsHeaderRow.style.justifyContent = 'space-between';
    groupsHeaderRow.style.marginTop = '4px';

    const groupsHeader = document.createElement('div');
    groupsHeader.style.fontSize = '10px';
    groupsHeader.style.color = '#aaa';
    groupsHeader.textContent = 'F8 expand groups (active = radio)';

    const addGroupBtn = document.createElement('button');
    addGroupBtn.textContent = '+ Add group';
    addGroupBtn.title = 'Create a new (empty) expand group';
    addGroupBtn.style.background = 'transparent';
    addGroupBtn.style.border = 'none';
    addGroupBtn.style.color = '#9cf';
    addGroupBtn.style.cursor = 'pointer';
    addGroupBtn.style.fontSize = '10px';
    addGroupBtn.style.padding = '0';
    addGroupBtn.style.margin = '0';
    addGroupBtn.addEventListener('click', () => {
      const next = currentExpandGroupsCopy();
      let newId = 'grp-new';
      try {
        if (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.genGroupId) {
          newId = GlimpseHotkeys.genGroupId();
        } else if (typeof genId === 'function') {
          newId = genId('grp-');
        }
      } catch (e) { /* ignore */ }
      next.push({ id: newId, name: 'new group', prefixes: [] });
      // Keep the current active group active (don't steal activation on add).
      persistExpandGroups(next, currentActiveGroupId());
      renderExpandGroupsTable();
    });

    groupsHeaderRow.appendChild(groupsHeader);
    groupsHeaderRow.appendChild(addGroupBtn);

    const groupsTable = document.createElement('table');
    expandGroupsTableEl = groupsTable;
    groupsTable.style.width = '100%';
    groupsTable.style.borderCollapse = 'collapse';
    groupsTable.style.marginTop = '2px';
    groupsTable.style.fontSize = '10px';
    groupsTable.style.color = '#ccc';

    const groupsThead = document.createElement('thead');
    const headTr = document.createElement('tr');
    // Columns: reorder (↑↓) | active radio | Name | Tag prefixes | copy | delete.
    ['', '', 'Name', 'Tag prefixes (comma-separated)', '', ''].forEach((label, idx) => {
      const th = document.createElement('th');
      th.textContent = label;
      th.style.textAlign = (idx === 2 || idx === 3) ? 'left' : 'center';
      th.style.fontWeight = 'normal';
      th.style.color = '#888';
      th.style.padding = '1px 4px';
      headTr.appendChild(th);
    });
    groupsThead.appendChild(headTr);
    groupsTable.appendChild(groupsThead);

    const groupsTbody = document.createElement('tbody');
    groupsTable.appendChild(groupsTbody);
    expandGroupsTableBodyEl = groupsTbody;
    // Initial fill (settings may already be loaded; if not, the post-adoption
    // re-render in the settings listener will populate/refresh it).
    try { renderExpandGroupsTable(); } catch (e) { /* ignore */ }
    // Now that the section elements exist, apply the (default-hidden)
    // visibility state so the section starts collapsed and the toggle label
    // is correct.
    applyExpandGroupsSectionVisibility();
    // @beacon-close[
    //   id=expand-groups@uuid-widget-ui,
    // ]

    // @beacon[
    //   id=carto-jobs@uuid-widget-ui,
    //   slice_labels=ra-carto-jobs,
    //   kind=span,
    //   comment=CARTO_REFRESH job list UI (header + rows) in UUID Explorer widget,
    // ]
    const jobsHeaderRow = document.createElement('div');
    jobsHeaderRow.style.display = 'flex';
    jobsHeaderRow.style.alignItems = 'center';
    jobsHeaderRow.style.justifyContent = 'space-between';
    jobsHeaderRow.style.marginTop = '4px';

    const jobsHeader = document.createElement('div');
    jobsHeader.style.fontSize = '10px';
    jobsHeader.style.color = '#aaa';
    jobsHeader.textContent = 'CARTO jobs (async F12 / batch)';

    const clearJobsBtn = document.createElement('button');
    clearJobsBtn.textContent = 'Clear job history';
    clearJobsBtn.title = 'Delete non-active CARTO job history, including failed/warning jobs. Running jobs are preserved.';
    clearJobsBtn.style.background = 'transparent';
    clearJobsBtn.style.border = 'none';
    clearJobsBtn.style.color = '#aaa';
    clearJobsBtn.style.cursor = 'pointer';
    clearJobsBtn.style.fontSize = '10px';
    clearJobsBtn.style.padding = '0';
    clearJobsBtn.style.margin = '0';
    clearJobsBtn.addEventListener('click', () => {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        if (cartoJobsEl) {
          cartoJobsEl.textContent = 'WebSocket not connected (cannot clear job history).';
        }
        return;
      }
      try {
        ws.send(JSON.stringify({ action: 'carto_clear_job_history' }));
        if (cartoJobsEl) {
          cartoJobsEl.textContent = 'Clearing terminal CARTO job history...';
        }
      } catch (err) {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] carto_clear_job_history send failed:`, err);
      }
    });

    // 'Copy status' button (Dan, July 2026). One-click copy of the CARTO jobs
    // status line(s) CURRENTLY displayed in the widget, assembled from the
    // structured job data (lastRenderedCartoStatusLines) rather than scraped
    // from the DOM — so the clipboard gets clean, newline-joined text, never
    // run-on. Sidesteps the drag-to-select race against the ~1s re-render: the
    // user just clicks once and pastes. Copies exactly what is on screen at
    // click time (including the 'No active CARTO jobs.' empty state).
    const copyStatusBtn = document.createElement('button');
    copyStatusBtn.textContent = 'Copy status';
    copyStatusBtn.title = 'Copy the CARTO job status line(s) currently shown here to the clipboard (clean text, ready to paste).';
    copyStatusBtn.style.background = 'transparent';
    copyStatusBtn.style.border = 'none';
    copyStatusBtn.style.color = '#aaa';
    copyStatusBtn.style.cursor = 'pointer';
    copyStatusBtn.style.fontSize = '10px';
    copyStatusBtn.style.padding = '0';
    copyStatusBtn.style.margin = '0';
    copyStatusBtn.addEventListener('click', () => {
      const lines = Array.isArray(lastRenderedCartoStatusLines)
        ? lastRenderedCartoStatusLines
        : [];
      const text = lines.length ? lines.join('\n') : 'No active CARTO jobs.';
      const flash = (ok) => {
        const prev = copyStatusBtn.textContent;
        copyStatusBtn.textContent = ok ? '✓ Copied' : 'Copy failed';
        setTimeout(() => { copyStatusBtn.textContent = prev; }, 1200);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(
          () => flash(true),
          () => fallbackCopy(text, flash),
        );
      } else {
        fallbackCopy(text, flash);
      }
    });

    // Group the two right-side buttons so the header's space-between keeps the
    // 'CARTO jobs' label on the left and BOTH buttons together on the right.
    const jobsHeaderBtns = document.createElement('div');
    jobsHeaderBtns.style.display = 'flex';
    jobsHeaderBtns.style.alignItems = 'center';
    jobsHeaderBtns.style.gap = '10px';
    jobsHeaderBtns.appendChild(copyStatusBtn);
    jobsHeaderBtns.appendChild(clearJobsBtn);

    jobsHeaderRow.appendChild(jobsHeader);
    jobsHeaderRow.appendChild(jobsHeaderBtns);

    const jobsContainer = document.createElement('div');
    jobsContainer.id = 'glimpse-carto-jobs';
    jobsContainer.style.marginTop = '2px';
    jobsContainer.style.fontSize = '10px';
    jobsContainer.style.color = '#ccc';
    jobsContainer.style.maxHeight = '80px';
    jobsContainer.style.overflowY = 'auto';
    jobsContainer.textContent = 'No active CARTO jobs.';

    container.appendChild(header);
    container.appendChild(row);
    container.appendChild(aliasRow);
    container.appendChild(uuidRowToggleBtn);
    container.appendChild(refreshBtn);
    container.appendChild(skipToggleBtn);
    container.appendChild(mdDockToggleBtn);
    container.appendChild(groupsToggleBtn);
    container.appendChild(globalTagsToggleBtn);
    container.appendChild(groupsHeaderRow);
    container.appendChild(groupsTable);
    container.appendChild(globalTagsRegion);
    container.appendChild(jobsHeaderRow);
    container.appendChild(jobsContainer);
    container.appendChild(output);

    // When MINIMIZED, clicking anywhere on the (tiny) widget expands it — a
    // much larger, friendlier click target than the small toggle glyph. We do
    // this by programmatically clicking the existing toggle button (reusing its
    // handler verbatim, including its glyph swap) only when currently
    // minimized. Capture phase so it runs before inner handlers; we let the
    // event continue normally otherwise. When already expanded, this does
    // nothing (so normal interactions with the input/buttons are unaffected).
    container.addEventListener('click', (evt) => {
      // Only act when the widget is ACTUALLY minimized (body hidden), tracked
      // by uuidNavigatorMinimized. NOTE: at initial load the widget renders
      // full even though uuidNavigatorExpanded===false, so we must NOT key off
      // that flag alone (doing so would misfire on the first click and
      // accidentally minimize the full widget).
      if (!uuidNavigatorMinimized) return;
      // Don't double-fire if the click already landed on the toggle itself
      // (its own handler will run).
      if (uuidNavigatorToggleEl && (evt.target === uuidNavigatorToggleEl
          || (uuidNavigatorToggleEl.contains && uuidNavigatorToggleEl.contains(evt.target)))) {
        return;
      }
      evt.preventDefault();
      evt.stopPropagation();
      if (uuidNavigatorToggleEl) uuidNavigatorToggleEl.click();
    }, true);

    document.body.appendChild(container);

    uuidNavigatorEl = container;
    uuidNavigatorInputEl = input;
    uuidNavigatorOutputEl = output;
    uuidNavigatorToggleEl = toggle;
    cartoJobsEl = jobsContainer;
    // @beacon-close[
    //   id=carto-jobs@uuid-widget-ui,
    // ]
  }

  // @beacon[
  //   id=auto-beacon@requestUuidPath-vj86,
  //   role=requestUuidPath,
  //   slice_labels=ra-websocket,
  //   kind=ast,
  // ]
  function requestUuidPath(targetUuid) {
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      if (uuidNavigatorOutputEl) {
        uuidNavigatorOutputEl.style.display = 'block';
        uuidNavigatorOutputEl.textContent = 'WebSocket not connected (GLIMPSE server unavailable).';
      }
      uuidNavigatorExpanded = true;
      if (uuidNavigatorToggleEl) {
        uuidNavigatorToggleEl.textContent = '▾';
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
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }
  }

  // Render a given Markdown path into the UUID Navigator output area
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderUuidNavigatorPath-6epl,
  //   role=__lambdao_1.renderUuidNavigatorPath,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function renderUuidNavigatorPath(text) {
    if (!uuidNavigatorOutputEl) return;

    uuidNavigatorOutputEl.style.display = 'block';
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }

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
  // UUID Explorer: when Copy Path is clicked, first re-run the full Go lookup,
  // then copy the freshly-rendered path when uuid_path_result arrives.
  let copyPathAfterNextUuidResult = false;

  // @beacon[
  //   id=auto-beacon@__lambdao_1.copyUuidNavigatorOutputToClipboard-38kh,
  //   role=__lambdao_1.copyUuidNavigatorOutputToClipboard,
  //   slice_labels=nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function copyUuidNavigatorOutputToClipboard() {
    if (!uuidNavigatorOutputEl) return;

    let text = '';
    if (uuidNavigatorOutputEl.childNodes && uuidNavigatorOutputEl.childNodes.length > 0) {
      // We rendered one logical line per div with a hanging indent; rebuild the
      // clipboard text as those lines joined with real newlines so the path
      // structure is preserved outside the widget.
      text = Array.from(uuidNavigatorOutputEl.childNodes)
        .map((node) => node.textContent)
        .join('\n');
    } else if (uuidNavigatorOutputEl.textContent) {
      text = uuidNavigatorOutputEl.textContent;
    }

    if (!text) return;

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).catch((err) => {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] UUID Navigator copy path failed:`, err);
        fallbackCopy(text, () => {});
      });
    } else {
      fallbackCopy(text, () => {});
    }
  }

  // @beacon[
  //   id=f9-open-result-handler@glimpse-ext,
  //   role=handleOpenNodeInWindsurfResult,
  //   slice_labels=ra-websocket,f9-f12-handlers,nexus--glimpse-extension,nexus-md-header-path,f12-popup,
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
  //   role=handleUuidPathResult,
  //   slice_labels=ra-websocket,f9-f12-handlers,nexus--glimpse-extension,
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
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }

    if (!message.success) {
      copyPathAfterNextUuidResult = false;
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
    if (copyPathAfterNextUuidResult) {
      copyPathAfterNextUuidResult = false;
      copyUuidNavigatorOutputToClipboard();
    }
  }

  // @beacon[
  //   id=auto-beacon@handleRefreshCacheStatus-fxm12,
  //   role=handleRefreshCacheStatus,
  //   slice_labels=ra-websocket,f9-f12-handlers,nexus--glimpse-extension,ra-workflowy-cache,
  //   kind=ast,
  //   comment=Cache-refresh STATUS handler (queued/running). Receives {action:'refresh_nodes_export_cache_status'} pushes from server during F12+3 step [1] preflight + step [4] quiescence wait. UI lifecycle: shows 'Refreshing /nodes-export cache...' in widget. NOTE: previously had a misplaced beacon block (id=...handleRefreshCacheResult-ppk6) anchored here — that beacon was for handleRefreshCacheResult below; corrected May 2026.,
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
      uuidNavigatorOutputEl.style.display = 'block';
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

    uuidNavigatorOutputEl.style.display = 'block';
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }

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
  //   role=handleRefreshCacheResult,
  //   slice_labels=ra-websocket,f9-f12-handlers,nexus--glimpse-extension,ra-workflowy-cache,
  //   kind=ast,
  //   comment=Cache-refresh RESULT handler (final completion). Receives {action:'refresh_nodes_export_cache_result'} after server-side cache settles. UI lifecycle: 'Cache refreshed successfully. nodes=N'. HYPOTHESIS (unverified): if this never fires after F12+3, the widget would show 'in progress' indefinitely — worth checking against the F12+3 timeout symptom Dan reports.,
  // ]
  function handleRefreshCacheResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] refresh_nodes_export_cache_result:`, message);
    if (!uuidNavigatorOutputEl) return;

    uuidNavigatorOutputEl.style.display = 'block';
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }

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
  //   role=handleBulkApplyVisibleResult,
  //   slice_labels=ra-websocket,f9-f12-handlers,ra-bulk-visible-apply,nexus--glimpse-extension,ra-carto-jobs,
  //   kind=ast,
  //   comment=Bulk-apply RESULT handler. Receives {action:'bulk_apply_visible_nodes_result'} after _start_carto_bulk_visible_apply_job returns its job_id. UI lifecycle: 'Bulk apply queued: <job_id>'. This is the QUEUE acknowledgment only — actual completion would be reported separately via handleCartoJobsResult polling. HYPOTHESIS (unverified): the persistent 'in progress' widget state during F12+3 timeout may originate from continuing carto_list_jobs polls finding the job in 'running' state, not from this handler.,
  // ]
  function handleBulkApplyVisibleResult(message) {
    console.log(`[GLIMPSE Cache v${GLIMPSE_VERSION}] bulk_apply_visible_nodes_result:`, message);
    if (!uuidNavigatorOutputEl) return;

    uuidNavigatorOutputEl.style.display = 'block';
    uuidNavigatorExpanded = true;
    if (uuidNavigatorToggleEl) {
      uuidNavigatorToggleEl.textContent = '▾';
    }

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

  // Render CARTO_REFRESH jobs into the UUID widget (best-effort)
  // @beacon[
  //   id=auto-beacon@handleCartoJobsResult-cjr1,
  //   role=handleCartoJobsResult,
  //   slice_labels=ra-websocket,f9-f12-handlers,ra-bulk-visible-apply,ra-carto-jobs,nexus--glimpse-extension,
  //   kind=ast,
  //   comment=CARTO jobs polling RESULT handler. Renders active CARTO_REFRESH + CARTO_BULK_APPLY jobs in the widget with status/progress (X/Y files, phase, node counters). HYPOTHESIS (unverified, worth checking): this is a candidate UI source for the F12+3 'still running' false positive — if MCP appears to hang and the JSON job file isn't transitioned to status='completed', this handler would keep rendering the job as active until MCP restarts; the falsely-reports-failure symptom on MCP restart could originate here when a subsequent poll sees a 'failed' or absent job.,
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

    if (active.length === 0) {
      cartoJobsEl.textContent = 'No active CARTO jobs.';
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
      // ORDERING (Dan): the rendered tail is `file=... | nodes:... | phase=...`.
      // `file=` is unshifted to the very front below (fixed-position filename).
      // The node COUNTERS go SECOND, and `phase=` trails LAST. Rationale: the
      // node counters are the most volatile part (they tick up every second),
      // so pinning them to second position keeps everything to their left
      // (status, root, count, file=) stable while the line only grows rightward
      // from the counters onward. To achieve `[file, nodes, phase]` we push
      // `phase` first, then UNSHIFT `nodes` ahead of it, then (in the file=
      // block below) UNSHIFT `file` ahead of both.
      const extraBits = [];
      if (phase && phase !== 'refresh') {
        extraBits.push(`phase=${phase}`);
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
      // (they'd have to paste it into the UUID Explorer to learn which file it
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
        // tail order: `nodes:... | file=... | phase=...`.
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

  // @beacon[
  //   id=auto-beacon@initializeUuidHoverHelper-n238,
  //   role=function initializeUuidHoverHelper(),
  //   slice_labels=ra-websocket,nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function initializeUuidHoverHelper() {
    // Track cursor position on every mousemove
    document.addEventListener('mousemove', (event) => {
      lastMousePos = {x: event.clientX, y: event.clientY};
      hideUuidTooltip(); // Hide tooltip when cursor moves
    });

    // When the F12 popup OR the marker-tag picker popup is open, intercept
    // action keys on keydown so Workflowy's contenteditable does not also type
    // the digit into the node.
    // @beacon[
    //   id=f12-popup@keydown-dispatch,
    //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,f12-popup,
    //   kind=span,
    //   show_span=true,
    //   comment=Capture-phase keydown listener that drives an ALREADY-OPEN popup: Escape closes (hideF12ActionPopup / hideMarkerPickerPopup); digit keys route to executeF12PopupAction (1-9 for the F12 action popup) or executeMarkerPickerSelection (0-9 for the F10 marker-tag picker); preventDefault + stopImmediatePropagation stop Workflowy's contenteditable from also typing the digit into the node. This is the literal keyboard entry point that consumes keys while a popup is visible (distinct from the keyup branch that OPENS the F12 popup on Ctrl+F12 - see f12-popup@keyup-open).,
    // ]
    document.addEventListener('keydown', (event) => {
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

      if (/^[1-9]$/.test(event.key)) {
        const handled = executeF12PopupAction(event.key);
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

    // F2, F3, F4, F8, F9, F10, and F12 keyup handlers
    document.addEventListener('keyup', (event) => {
      if (f12PopupState) {
        if (event.key === 'Escape') {
          event.preventDefault();
          hideF12ActionPopup();
          return;
        }
        if (/^[1-9]$/.test(event.key)) {
          const handled = executeF12PopupAction(event.key);
          if (handled) {
            event.preventDefault();
            return;
          }
        }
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

      // Expand all visible #nexus-- roots. Default F8.
      if (matchesHotkey(event, hotkeyConfig.expand_nexus_roots)) {
        event.preventDefault();
        expandAllVisibleNexusRoots(DEFAULT_NEXUS_EXPAND_OPTIONS);
      }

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
      //   slice_labels=nexus--glimpse-extension,f9-f12-handlers,f12-popup,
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
  //   slice_labels=ra-websocket,nexus--glimpse-extension,
  //   kind=ast,
  // ]
  function initializeMutationNotifications() {
    const pending = new Set();
    let debounceTimer = null;
    const DEBOUNCE_MS = 800;

    // @beacon[
    //   id=auto-beacon@initializeMutationNotifications.scheduleNotify-tmwo,
    //   role=initializeMutationNotifications.scheduleNotify,
    //   slice_labels=ra-websocket,
    //   kind=ast,
    // ]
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
  // available viewport space. Activated by the "MD preview" toggle button
  // in the UUID Explorer widget.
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
  let dockedSplitterEl = null;     // draggable horizontal splitter
  let dockedRootUuid = null;       // UUID the panel is currently rooted at
  let dockedListRows = [];         // [{ uuid, depth, text, el }] for the flat list
  let dockedSelectedIndex = -1;    // currently-selected row in the flat list

  // ── Freeze mode (Dan, June 2026) ──────────────────────────────────
  // When frozen, the panel STOPS tracking the Workflowy tree entirely: it no
  // longer re-roots on outside node clicks, and each row's rendered Markdown
  // is served from an in-memory snapshot taken at freeze time — NOT a fresh DOM
  // walk. This lets the user collapse/scroll/edit freely in Workflowy (even
  // away from the bottom, even collapsing the whole tree) while still browsing
  // the captured pseudo-file in the panel. Unfreezing resumes live tracking.
  let dockedFrozen = false;
  // uuid -> { text, truncated } snapshot of collectVisibleMarkdownSection at
  // freeze time, so frozen row navigation renders from memory.
  let dockedFrozenRenderCache = null;
  // ── SERVER-RENDER state (Dan, July 2026 — modal centralization) ──────────
  // The docked modal now composes its Markdown on the SERVER (the canonical,
  // zoom-proof Python composer). dockedServerRenderCache holds the
  // below-threshold all-rows snapshot ({uuid -> {markdown, truncated}})
  // fetched once per root-set/refresh; row clicks are then instant cache
  // lookups. dockedServerRenderMode records which strategy is active for the
  // current root: 'snapshot' (cache populated), 'single' (above threshold ->
  // one server round trip per selection), or 'local' (cold socket / server
  // unavailable -> fall back to the local collectVisibleMarkdownTree twin).
  let dockedServerRenderCache = null;   // Map<uuid, {markdown, truncated}> | null
  let dockedServerRenderMode = 'local'; // 'snapshot' | 'single' | 'local'
  let dockedServerCacheStale = false;   // server reported DOM/cache divergence
  let dockedServerRootMatched = true;   // server matched the modal root in cache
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
  let dockedFreezeBtnEl = null;    // ribbon freeze toggle button (label updates)
  let dockedFreezeNoteEl = null;   // small note shown under the ribbon when frozen
  let dockedCharCountEl = null;    // ribbon (far left): size of bottom render, in KB
  let dockedCopyBtnEl = null;      // ribbon: 'Copy MD' button (copies the source below)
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
  let mdDockToggleBtnEl = null;    // the widget's 'Dock: ON/OFF' toggle button

  // Is the docked panel currently visible on screen?
  // @beacon[
  //   id=auto-beacon@__lambdao_1.isDockedPanelShown-2cw7,
  //   role=__lambdao_1.isDockedPanelShown,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
  //   slice_labels=ra-websocket,nexus--broker,nexus--glimpse-extension,nexus--md-preview,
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

  // Set the widget Dock toggle's label + color to reflect ON/OFF. ON means the
  // docked modal is (or is about to be) shown; OFF means hidden.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.setDockToggleLabel-ao23,
  //   role=__lambdao_1.setDockToggleLabel,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function setDockToggleLabel(on) {
    if (!mdDockToggleBtnEl) return;
    mdDockToggleBtnEl.textContent = on ? '\u{1F4CC} Dock: ON' : '\u{1F4CC} Dock: OFF';
    mdDockToggleBtnEl.style.color = on ? '#9ecbff' : '#ccc';
  }

  // Read the toggle's CURRENT label state (the single source of truth used at
  // click time, per Dan's spec). True iff the label currently says ON.
  function dockToggleLabelSaysOn() {
    return !!(mdDockToggleBtnEl && /Dock:\s*ON/i.test(mdDockToggleBtnEl.textContent || ''));
  }

  // Persist a single MD-preview-related extension setting to chrome.storage
  // (via the SW bridge) AND update the in-memory copy immediately so the UI
  // reacts on the very next render without waiting for the broadcast echo.
  // Mirrors the write path the options page uses; key lives alongside the
  // other extension_settings keys (md_preview_width_px, etc.).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.persistMdPreviewSetting-827x,
  //   role=__lambdao_1.persistMdPreviewSetting,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,nexus--config,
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
  // F8 expand-GROUP persistence + widget rendering (Dan, July 2026)
  //
  // The UUID Explorer widget hosts the primary group editor: a compact table
  // (one row per group: active-radio | name | prefixes | delete) plus an
  // 'Add group' button. Editing a name or prefixes, toggling active, adding,
  // or deleting a group writes the WHOLE expand_groups array + active_group id
  // back through the same set_extension_setting bridge persistMdPreviewSetting
  // uses, and updates the in-memory copy immediately so F8 reacts on the very
  // next press without waiting for the broadcast echo.
  // ---------------------------------------------------------------------------
  // Module refs + visibility state for the UUID input ROW (the wide row with
  // the UUID box, Paste/Show Path/Copy Path/Copy UUID/Clear, and the tab
  // alias controls). That row's buttons wrap on narrower widths, inflating
  // the widget height, so a toggle button in the text-toggle row can hide it.
  // Default HIDDEN to keep the widget compact; the toggle reveals it.
  let uuidInputRowEl = null;
  // Second row of the same toggleable section: the tab-alias controls, moved
  // onto their own line so they don't wrap off the end of the first row.
  // Shares the section's visibility state with uuidInputRowEl.
  let uuidInputRowSecondaryEl = null;
  let uuidRowToggleBtnEl = null;
  let uuidInputRowVisible = false;

  // Apply the current show/hide state to BOTH UUID-tools rows and sync the
  // toggle button label. Safe to call before the elements exist (no-op).
  function applyUuidInputRowVisibility() {
    if (uuidInputRowEl) {
      uuidInputRowEl.style.display = uuidInputRowVisible ? 'flex' : 'none';
    }
    if (uuidInputRowSecondaryEl) {
      uuidInputRowSecondaryEl.style.display = uuidInputRowVisible ? 'flex' : 'none';
    }
    if (uuidRowToggleBtnEl) {
      uuidRowToggleBtnEl.textContent = uuidInputRowVisible
        ? '\u{1F50D} UUID tools: shown'
        : '\u{1F50D} UUID tools: hidden';
      uuidRowToggleBtnEl.style.color = uuidInputRowVisible ? '#9ecbff' : '#ccc';
    }
  }

  // Module ref to the groups table body so we can re-render after a mutation.
  let expandGroupsTableBodyEl = null;
  // Module refs + visibility state for the whole expand-group SECTION (header
  // row + table), so a toggle button in the refresh-cache row can show/hide it
  // (the section is otherwise tall enough to bloat the widget). The toggle
  // button itself is built earlier in source order than the section, so these
  // refs are assigned when the section is constructed and read by the toggle
  // handler at click time. Default HIDDEN to keep the widget compact on load.
  let expandGroupsHeaderRowEl = null;
  let expandGroupsTableEl = null;
  let expandGroupsToggleBtnEl = null;
  let expandGroupsSectionVisible = false;

  // Refs + visibility state for the read-only 'Global tags' view region (the
  // note-session global-tag scanner button, sibling of the Groups toggle).
  let globalTagsToggleBtnEl = null;
  let globalTagsRegionEl = null;
  let globalTagsAreaEl = null;
  let globalTagsSectionVisible = false;

  // Apply the show/hide state to the global-tags region, refresh its label,
  // and (re)fill the read-only textarea from the live extensionSettings.
  // global_tags (kept fresh by adoptExtensionSettings). Safe to call before
  // the elements exist (no-op) and before settings load (renders empty).
  function applyGlobalTagsSectionVisibility() {
    if (globalTagsRegionEl) {
      globalTagsRegionEl.style.display = globalTagsSectionVisible ? 'block' : 'none';
    }
    if (globalTagsToggleBtnEl) {
      globalTagsToggleBtnEl.textContent = globalTagsSectionVisible
        ? '\u{1F3F7}\uFE0F Global tags: shown'
        : '\u{1F3F7}\uFE0F Global tags: hidden';
      globalTagsToggleBtnEl.style.color = globalTagsSectionVisible ? '#9ecbff' : '#ccc';
    }
    if (globalTagsAreaEl) {
      let tags = [];
      try {
        tags = Array.isArray(extensionSettings && extensionSettings.global_tags)
          ? extensionSettings.global_tags
          : [];
      } catch (e) { tags = []; }
      // Stored canonical ('#'-less); show them with a leading '#' for scanning.
      const hashed = tags.map((t) => (typeof t === 'string' && t.length && !t.startsWith('#')) ? `#${t}` : t);
      globalTagsAreaEl.value = hashed.length
        ? hashed.join('\n')
        : '(none configured — add them in the extension options)';
    }
  }

  // Apply the current show/hide state to the expand-group section and sync the
  // toggle button label. Safe to call before the elements exist (no-op).
  function applyExpandGroupsSectionVisibility() {
    if (expandGroupsHeaderRowEl) {
      expandGroupsHeaderRowEl.style.display = expandGroupsSectionVisible ? 'flex' : 'none';
    }
    if (expandGroupsTableEl) {
      expandGroupsTableEl.style.display = expandGroupsSectionVisible ? 'table' : 'none';
    }
    if (expandGroupsToggleBtnEl) {
      expandGroupsToggleBtnEl.textContent = expandGroupsSectionVisible
        ? '\u{1F5C2}\uFE0F Groups: shown'
        : '\u{1F5C2}\uFE0F Groups: hidden';
      expandGroupsToggleBtnEl.style.color = expandGroupsSectionVisible ? '#9ecbff' : '#ccc';
    }
  }

  // Persist the canonical expand_groups array + active_group id. Normalizes
  // through the shared helper first (so ids are back-filled and active_group
  // always resolves), updates extensionSettings in place, then sends each key
  // over the bridge (set_extension_setting handles one key per message).
  // @beacon[
  //   id=auto-beacon@persistExpandGroups,
  //   role=ƒ function persistExpandGroups(groups, activeId),
  //   slice_labels=nexus--glimpse-extension,nexus--config,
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
    try {
      // ATOMIC two-key write. We MUST use the plural 'set_extension_settings'
      // (one get->set of the whole settings object) rather than two separate
      // singular 'set_extension_setting' messages: two singular writes race in
      // the SW (each reads the pre-write object, the second clobbers the
      // first), which made a newly-added group flash in and immediately revert
      // because the active_group write reverted the expand_groups write.
      window.postMessage({
        [BRIDGE_SENTINEL]: true,
        direction: 'page-to-sw',
        kind: 'set_extension_settings',
        payload: { patch: { expand_groups: normGroups, active_group: normActive } },
      }, '*');
    } catch (e) {
      console.warn(`[GLIMPSE Cache v${GLIMPSE_VERSION}] persistExpandGroups failed:`, e);
    }
  }

  // Return a deep-ish copy of the current groups array (id/name kept, prefixes
  // copied) so edits never mutate the in-memory settings until we persist.
  // @beacon[
  //   id=auto-beacon@currentExpandGroupsCopy,
  //   role=ƒ function currentExpandGroupsCopy(),
  //   slice_labels=nexus--glimpse-extension,nexus--config,
  //   kind=ast,
  //   comment=Return a defensive copy of the current normalized expand groups (prefixes sliced) so widget edits never mutate in-memory settings before persist,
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
    }));
  }

  // @beacon[
  //   id=auto-beacon@currentActiveGroupId,
  //   role=ƒ function currentActiveGroupId(),
  //   slice_labels=nexus--glimpse-extension,nexus--config,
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
  // @beacon[
  //   id=auto-beacon@renderExpandGroupsTable,
  //   role=ƒ function renderExpandGroupsTable(),
  //   slice_labels=nexus--glimpse-extension,nexus--config,
  //   kind=ast,
  //   comment=(Re)render the UUID-Explorer expand-group editor table (active radio | name | prefixes | delete) from current settings; re-run after every mutation and after settings adoption,
  // ]
  function renderExpandGroupsTable() {
    if (!expandGroupsTableBodyEl) return;
    const groups = currentExpandGroupsCopy();
    const activeId = currentActiveGroupId();
    expandGroupsTableBodyEl.innerHTML = '';

    groups.forEach((g, idx) => {
      const tr = document.createElement('tr');

      // Reorder controls (↑ / ↓). Swap this group with its neighbor in the
      // array (array order == display order == F8 evaluation/display order),
      // then persist the whole array (preserving the active group) and
      // re-render. ↑ disabled on the first row, ↓ on the last. Plain buttons
      // rather than HTML5 drag-and-drop: native DnD fights Workflowy's own
      // bullet-drag handlers and the row's text inputs, whereas a swap is
      // trivial and robust for a short list.
      const tdReorder = document.createElement('td');
      tdReorder.style.textAlign = 'center';
      tdReorder.style.padding = '1px 2px';
      tdReorder.style.whiteSpace = 'nowrap';

      function makeReorderBtn(glyph, title, targetIdx, enabled) {
        const b = document.createElement('button');
        b.textContent = glyph;
        b.title = title;
        b.style.background = 'transparent';
        b.style.border = 'none';
        b.style.fontSize = '11px';
        b.style.padding = '0 1px';
        b.style.cursor = enabled ? 'pointer' : 'default';
        b.style.color = enabled ? '#9cf' : '#555';
        if (!enabled) {
          b.disabled = true;
        } else {
          b.addEventListener('click', () => {
            const next = currentExpandGroupsCopy();
            if (targetIdx < 0 || targetIdx >= next.length) return;
            const tmp = next[idx];
            next[idx] = next[targetIdx];
            next[targetIdx] = tmp;
            persistExpandGroups(next, currentActiveGroupId());
            renderExpandGroupsTable();
          });
        }
        return b;
      }

      tdReorder.appendChild(makeReorderBtn('\u25B2', 'Move group up', idx - 1, idx > 0));
      tdReorder.appendChild(makeReorderBtn('\u25BC', 'Move group down', idx + 1, idx < groups.length - 1));
      tr.appendChild(tdReorder);

      // Active radio. Name attr shared so only one can be checked at a time.
      const tdActive = document.createElement('td');
      tdActive.style.textAlign = 'center';
      tdActive.style.padding = '1px 4px';
      const radio = document.createElement('input');
      radio.type = 'radio';
      radio.name = 'glimpse-active-expand-group';
      radio.checked = (g.id === activeId);
      radio.title = 'Make this the active F8 group';
      radio.style.cursor = 'pointer';
      radio.addEventListener('change', () => {
        if (radio.checked) {
          persistExpandGroups(currentExpandGroupsCopy(), g.id);
          renderExpandGroupsTable();
        }
      });
      tdActive.appendChild(radio);
      tr.appendChild(tdActive);

      // Name input.
      const tdName = document.createElement('td');
      tdName.style.padding = '1px 4px';
      const nameInput = document.createElement('input');
      nameInput.type = 'text';
      nameInput.value = g.name;
      nameInput.placeholder = 'group name';
      nameInput.style.width = '180px';
      nameInput.style.fontSize = '11px';
      nameInput.style.padding = '2px 4px';
      nameInput.style.color = '#000';
      nameInput.style.background = '#fff';
      function commitName() {
        const next = currentExpandGroupsCopy();
        const target = next.find((x) => x.id === g.id);
        if (!target) return;
        const v = nameInput.value.trim();
        target.name = v || 'group';
        persistExpandGroups(next, currentActiveGroupId());
        // No full re-render on name commit (would steal focus mid-typing on
        // blur chains); the in-memory value is already updated.
      }
      nameInput.addEventListener('blur', commitName);
      nameInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { commitName(); nameInput.blur(); }
      });
      tdName.appendChild(nameInput);
      tr.appendChild(tdName);

      // Prefixes input (comma-separated; parsed/sanitized on commit).
      const tdPrefixes = document.createElement('td');
      tdPrefixes.style.padding = '1px 4px';
      const prefInput = document.createElement('input');
      prefInput.type = 'text';
      let prefStr = '';
      try {
        prefStr = (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.formatExpandTagPrefixes)
          ? GlimpseHotkeys.formatExpandTagPrefixes(g.prefixes)
          : g.prefixes.join(', ');
      } catch (e) { prefStr = g.prefixes.join(', '); }
      prefInput.value = prefStr;
      prefInput.placeholder = 'wfy-, other-prefix';
      prefInput.title = 'Comma-separated tag prefixes (with or without #). A visible node expands on F8 when any of its tags begins with any prefix here.';
      prefInput.style.width = '240px';
      prefInput.style.fontSize = '11px';
      prefInput.style.padding = '2px 4px';
      prefInput.style.color = '#000';
      prefInput.style.background = '#fff';
      function commitPrefixes() {
        const next = currentExpandGroupsCopy();
        const target = next.find((x) => x.id === g.id);
        if (!target) return;
        let parsed;
        try {
          parsed = (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.parseExpandTagPrefixes)
            ? GlimpseHotkeys.parseExpandTagPrefixes(prefInput.value)
            : prefInput.value.split(',').map((s) => s.trim().replace(/^#/, '')).filter(Boolean);
        } catch (e) {
          parsed = prefInput.value.split(',').map((s) => s.trim().replace(/^#/, '')).filter(Boolean);
        }
        target.prefixes = parsed;
        persistExpandGroups(next, currentActiveGroupId());
        // Reflect the sanitized/canonical form back into the field.
        try {
          prefInput.value = (typeof GlimpseHotkeys !== 'undefined' && GlimpseHotkeys.formatExpandTagPrefixes)
            ? GlimpseHotkeys.formatExpandTagPrefixes(parsed)
            : parsed.join(', ');
        } catch (e) { /* ignore */ }
      }
      prefInput.addEventListener('blur', commitPrefixes);
      prefInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { commitPrefixes(); }
      });
      tdPrefixes.appendChild(prefInput);
      tr.appendChild(tdPrefixes);

      // CPY button: copy this group's prefixes to the clipboard as a Workflowy
      // boolean-OR tag search string, e.g.
      //   ['nexus--overview', 'nexus--topic-research-notes']
      //   -> '# nexus--overview OR #nexus--topic-research-notes'
      // so the user can paste it straight into Workflowy's search box to
      // surface every node carrying any of the group's tags. Each prefix is
      // '#'-prefixed (the stored form is '#'-less) and joined with ' OR '.
      const tdCopy = document.createElement('td');
      tdCopy.style.textAlign = 'center';
      tdCopy.style.padding = '1px 4px';
      const copyGroupBtn = document.createElement('button');
      copyGroupBtn.textContent = 'CPY';
      copyGroupBtn.title = "Copy this group's tags as a Workflowy boolean-OR search string (e.g. #a OR #b)";
      copyGroupBtn.style.fontSize = '10px';
      copyGroupBtn.style.cursor = 'pointer';
      copyGroupBtn.style.background = 'transparent';
      copyGroupBtn.style.border = 'none';
      copyGroupBtn.style.color = '#9cf';
      copyGroupBtn.addEventListener('click', () => {
        // Side effect (Dan, July 2026): clicking CPY also makes THIS group the
        // active F8 group, on the theory that the group you're copying a
        // search string for is the group you're about to work in. This is a
        // local state op independent of clipboard success, so do it first and
        // re-render the table (which re-checks this row's active radio). The
        // re-render rebuilds the row, but the clipboard write below already
        // captured boolStr by closure, so it completes fine.
        persistExpandGroups(currentExpandGroupsCopy(), g.id);
        renderExpandGroupsTable();
        const prefixes = Array.isArray(g.prefixes) ? g.prefixes : [];
        const boolStr = prefixes
          .map((p) => '#' + String(p).replace(/^#/, ''))
          .join(' OR ');
        if (!boolStr) return;
        const flash = (ok) => {
          copyGroupBtn.textContent = ok ? '\u2713' : 'ERR';
          setTimeout(() => { copyGroupBtn.textContent = 'CPY'; }, 1200);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(boolStr).then(
            () => flash(true),
            () => fallbackCopy(boolStr, flash)
          );
        } else {
          fallbackCopy(boolStr, flash);
        }
      });
      tdCopy.appendChild(copyGroupBtn);
      tr.appendChild(tdCopy);

      // Delete button.
      const tdDel = document.createElement('td');
      tdDel.style.textAlign = 'center';
      tdDel.style.padding = '1px 4px';
      const delBtn = document.createElement('button');
      delBtn.textContent = '✕';
      delBtn.title = 'Delete this group';
      delBtn.style.fontSize = '11px';
      delBtn.style.cursor = 'pointer';
      delBtn.style.background = 'transparent';
      delBtn.style.border = 'none';
      delBtn.style.color = '#ff9966';
      delBtn.addEventListener('click', () => {
        const next = currentExpandGroupsCopy().filter((x) => x.id !== g.id);
        // persistExpandGroups normalizes: if we just deleted the last group, a
        // fresh 'default' is recreated; active_group is re-resolved if the
        // deleted group was active.
        persistExpandGroups(next, currentActiveGroupId());
        renderExpandGroupsTable();
      });
      tdDel.appendChild(delBtn);
      tr.appendChild(tdDel);

      expandGroupsTableBodyEl.appendChild(tr);
    });
  }

  // JS port of WorkFlowyClientNexus._strip_cartographer_metadata_from_note_for_preview
  // (src/workflowy_mcp/client/api_client_nexus.py). Removes the three
  // Cartographer-generated metadata blocks (MD_PATH, AST_QUALNAME, BEACON)
  // from a Workflowy note. SPAN TEXT and slurped comments / docstrings are
  // preserved as content. This must stay behavior-equivalent to the Python
  // helper; if you change one, change the other. Keep the same block
  // recognition (MD_PATH:, AST_QUALNAME:, BEACON (...) header or @beacon[
  // opener), the same explicit `---` separator semantics, and the same
  // fallback that stops the BEACON consume when a non-canonical line is
  // hit.
  // @beacon[
  //   id=glimpse-md-preview@strip-metadata,
  //   role=markdown-preview-strip-cartographer-metadata,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=JS port of the server-side _strip_cartographer_metadata_from_note_for_preview - mirrors MD_PATH/AST_QUALNAME/BEACON block stripping while preserving SPAN TEXT and slurped comments,
  // ]
  function stripCartographerMetadataFromNote(note) {
    if (typeof note !== 'string' || !note) return '';
    const lines = note.split(/\r?\n/);
    const out = [];
    let i = 0;
    const n = lines.length;
    while (i < n) {
      const s = lines[i].trim();

      // Markdown heading identity block at note top.
      if (s === 'MD_PATH:' || s.startsWith('MD_PATH:')) {
        i += 1;
        while (i < n) {
          if (lines[i].trim() === '---') {
            i += 1;
            break;
          }
          i += 1;
        }
        continue;
      }

      // Python/JS/TS AST identity line.
      if (s.startsWith('AST_QUALNAME:')) {
        i += 1;
        if (i < n && lines[i].trim() === '---') {
          i += 1;
        }
        continue;
      }

      // BEACON metadata block rendered into Workflowy notes.
      if (s.startsWith('BEACON (') || s.startsWith('@beacon[')) {
        i += 1;
        let foundSep = false;
        const allowedPrefixes = [
          'id:', 'role:', 'slice_labels:', 'kind:', 'show_span:',
          'comment:', 'comments:',
        ];
        while (i < n) {
          const t = lines[i].trim();
          if (t === '---') {
            i += 1;
            foundSep = true;
            break;
          }
          // Fallback for code AST notes with no explicit separator:
          // consume canonical beacon key lines + blank padding, then stop.
          const isBlank = !t;
          const isAllowed = allowedPrefixes.some((p) => t.startsWith(p));
          if (!isBlank && !isAllowed) {
            break;
          }
          i += 1;
        }
        if (foundSep) {
          // Drop at most one blank line after generated metadata.
          if (i < n && !lines[i].trim()) {
            i += 1;
          }
        }
        continue;
      }

      out.push(lines[i]);
      i += 1;
    }

    // Trim only outer blank lines created by stripping metadata.
    while (out.length && !out[0].trim()) out.shift();
    while (out.length && !out[out.length - 1].trim()) out.pop();
    return out.join('\n');
  }

  // Decide whether a node's note should be rendered as Markdown or shown as
  // plain text. Only nodes that carry the Cartographer Markdown identity
  // block (an `MD_PATH:` line at/near the very top of the note) represent
  // actual Markdown headings/subsections; those get marked.parse(). Every
  // other node — source-code AST/BEACON nodes (Python/JS/TS/etc.), span
  // beacons with code SPAN TEXT, and plain Workflowy notes — is shown as
  // plain prewrapped text, because running source code or arbitrary prose
  // through a Markdown renderer misinterprets `#` comments, underscores,
  // angle brackets, numbered lines, etc.
  //
  // We test the RAW note (before stripping) and only look near the top,
  // since stripCartographerMetadataFromNote() removes the MD_PATH block and
  // an `MD_PATH:` substring could otherwise appear incidentally in body
  // content.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.noteLooksLikeMarkdownAstNode-hzee,
  //   role=__lambdao_1.noteLooksLikeMarkdownAstNode,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  // Extract the Markdown heading-path lines from a Cartographer MD_PATH
  // identity block. The block looks like:
  //   MD_PATH:
  //   # Top Heading
  //   ## Mid Heading
  //   ### Current Heading
  //   ---
  //   <body...>
  // Returns the array of heading lines (['# Top Heading', '## Mid Heading',
  // ...]) between the MD_PATH: marker and the first '---'. Returns [] if no
  // MD_PATH block is present at the top of the note. (extractNodeNote
  // returns textContent, so the '#' chars come through clean even though
  // Workflowy wraps deeper '##'/'###' prefixes in tag-pill HTML in the DOM.)
  function extractMdPathHeadingLines(rawNote) {
    if (typeof rawNote !== 'string' || !rawNote) return [];
    const lines = rawNote.split(/\r?\n/);
    let i = 0;
    const n = lines.length;
    // Skip leading blank lines to find the MD_PATH: marker at the top.
    while (i < n && !lines[i].trim()) i += 1;
    if (i >= n) return [];
    const first = lines[i].trim();
    if (first !== 'MD_PATH:' && !first.startsWith('MD_PATH:')) return [];
    i += 1;
    const headings = [];
    while (i < n) {
      const s = lines[i].trim();
      if (s === '---') break;
      if (s) headings.push(s);
      i += 1;
    }
    return headings;
  }

  // Extract the AST qualified name from a Cartographer AST identity line.
  // The block looks like:
  //   AST_QUALNAME: WorkFlowyClientNexus._get_nexus_dir
  //   BEACON (AST)
  //   ...
  // Returns the qualname string ('WorkFlowyClientNexus._get_nexus_dir') or
  // null if no AST_QUALNAME line is present near the top of the note.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.extractAstQualname-oqfh,
  //   role=__lambdao_1.extractAstQualname,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function extractAstQualname(rawNote) {
    if (typeof rawNote !== 'string' || !rawNote) return null;
    const lines = rawNote.split(/\r?\n/);
    const scan = Math.min(lines.length, 12);
    for (let i = 0; i < scan; i++) {
      const s = lines[i].trim();
      if (s.startsWith('AST_QUALNAME:')) {
        const v = s.slice('AST_QUALNAME:'.length).trim();
        return v || null;
      }
      if (s === '---') break;
    }
    return null;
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
  // @beacon[
  //   id=auto-beacon@__lambdao_1.MD_PREVIEW_MAX_CHARS_DEFAULT@1-w0jg,
  //   role=__lambdao_1.MD_PREVIEW_MAX_CHARS_DEFAULT@1,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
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

  // Walk the VISIBLE Workflowy subtree under projectEl (pre-order, document
  // order) and assemble the contiguous Markdown section it represents:
  // the focused heading + its body, then each visible descendant heading +
  // its body, etc. Crucially, this relies on Workflowy only rendering the
  // .children of EXPANDED nodes into the DOM — so the preview shows exactly
  // the section depth the user has chosen to expand. Collapse a subtree in
  // Workflowy and its content drops out of the preview; expand it and the
  // content appears. This turns the expansion state into a feature.
  //
  // No-duplication rule: each node contributes ONLY its own deepest MD_PATH
  // heading line (the current heading), NOT the inherited ancestor path.
  // The focused node's full ancestor breadcrumb is shown once at the top of
  // the modal by the caller; descendants contribute just their own single
  // heading at its native level, so the result reads like the original
  // source file with each heading appearing exactly once.
  //
  // Returns { text, truncated }.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.collectVisibleMarkdownSection-qn7o,
  //   role=__lambdao_1.collectVisibleMarkdownSection,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function collectVisibleMarkdownSection(projectEl, includeRootHeadingPath) {
    const parts = [];
    let total = 0;
    let truncated = false;
    // Capture the (user-configurable) cap once for this walk so the tight
    // recursion doesn't re-read settings per node.
    const MAX = getMdPreviewMaxChars();

    function deepestHeadingLine(rawNote) {
      const lines = extractMdPathHeadingLines(rawNote);
      return lines.length ? lines[lines.length - 1] : '';
    }

    function appendPart(text) {
      if (!text) return;
      if (total >= MAX) { truncated = true; return; }
      let chunk = text;
      if (total + chunk.length > MAX) {
        chunk = chunk.slice(0, MAX - total);
        truncated = true;
      }
      parts.push(chunk);
      total += chunk.length;
    }

    // Visit one node: emit its heading line + its stripped body. For the
    // root we optionally emit the FULL ancestor heading path (breadcrumb);
    // for descendants we emit only the single deepest heading line.
    function visit(el, isRoot) {
      if (total >= MAX) { truncated = true; return; }
      const raw = extractNodeNote(el) || '';
      const body = stripCartographerMetadataFromNote(raw);
      let headingBlock;
      if (isRoot && includeRootHeadingPath) {
        headingBlock = extractMdPathHeadingLines(raw).join('\n');
      } else {
        headingBlock = deepestHeadingLine(raw);
      }
      let piece = '';
      if (headingBlock && body && body.trim()) {
        piece = headingBlock + '\n\n' + body;
      } else if (headingBlock) {
        piece = headingBlock;
      } else if (body && body.trim()) {
        piece = body;
      }
      if (piece) appendPart(piece);

      // Recurse into VISIBLE children only (collapsed nodes have no
      // .children > div[projectid] rendered in the DOM).
      const childrenContainer = el.querySelector(':scope > .children');
      if (!childrenContainer) return;
      const childEls = childrenContainer.querySelectorAll(':scope > div[projectid]');
      for (let i = 0; i < childEls.length; i++) {
        if (total >= MAX) { truncated = true; break; }
        visit(childEls[i], false);
      }
    }

    visit(projectEl, true);
    return { text: parts.join('\n\n'), truncated };
  }

  // Fence-aware detector: does a node's NOTE BODY contain at least one
  // Markdown heading line (^ {0,3}#{1,64} followed by whitespace/EOL), NOT
  // inside a fenced code block? This is the JS twin of the Python helper
  // _note_body_has_heading (markdown_roundtrip.py), which F12+1/F12+3 use to
  // decide whether a note body is "demonstrably Markdown". We reuse the EXACT
  // same fence-toggle + heading-shape logic as fenceStructuralMarkdownNoteHazards
  // (its sibling below) so the two agree byte-for-byte on what counts as a
  // heading vs. a #tag vs. a fenced '#': a start-of-line '#tag' (no trailing
  // space) is NOT a heading, and a '#' line already inside a user fence is NOT
  // a heading. Returns false on empty / fenceless input (fail-safe: when in
  // doubt we do NOT treat the node as a Markdown-content node, preserving the
  // prior structural-with-fencing behavior).
  //
  // Used by collectVisibleMarkdownTree's "markdown-content node" branch: a
  // plain (non-file, non-md-heading, non-sentinel) node whose note body IS
  // Markdown — AND which is not inside a non-Markdown source file — is
  // promoted to a fresh H1 file-like boundary (headings passed through
  // unfenced, descendants re-anchored), exactly like entering a Markdown file
  // / MARKDOWN sentinel. Keep behavior-equivalent with the Python twin
  // _build_markdown_preview_from_tree's matching branch.
  // @beacon[
  //   id=glimpse-md-dock@note-body-has-heading,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Fence-aware "is this note body demonstrably Markdown?" detector. JS twin of Python _note_body_has_heading; shares fenceStructuralMarkdownNoteHazards' heading/fence logic. Drives the markdown-content-node H1 promotion in collectVisibleMarkdownTree,
  // ]
  // @deprecated FALLBACK-ONLY (modal centralization, July 2026). The server's
  // canonical markdown-it detector markdown_roundtrip._note_body_has_heading
  // now decides "is this note body Markdown?" for the modal. This regex-based
  // JS twin is used ONLY on the cold-socket fallback render path (via
  // collectVisibleMarkdownTree). Keep behavior-equivalent for that case.
  function noteBodyHasHeading(note) {
    if (typeof note !== 'string' || !note.trim()) return false;
    const lines2 = note.split('\n');
    let inFence = false;
    let fenceChar = null;
    let fenceLen = 0;
    const fenceRe = /^ {0,3}(`{3,}|~{3,})/;
    const headingLikeRe = /^ {0,3}#{1,64}(?:\s|$)/;
    for (let i = 0; i < lines2.length; i++) {
      const line = lines2[i];
      const probe = line.replace(/\s+$/, '');
      const mFence = fenceRe.exec(probe);
      if (mFence) {
        const marker = mFence[1];
        const mc = marker[0];
        const ml = marker.length;
        if (!inFence) { inFence = true; fenceChar = mc; fenceLen = ml; }
        else if (mc === fenceChar && ml >= fenceLen) { inFence = false; fenceChar = null; fenceLen = 0; }
        continue;
      }
      if (!inFence && headingLikeRe.test(line)) return true;
    }
    return false;
  }

  // JS port of WorkFlowyClientNexus._fence_structural_markdown_note_hazards_for_preview
  // (api_client_nexus.py). Wraps contiguous heading-like body lines
  // (^ {0,3}#{1,64} followed by whitespace/EOL) in a text code fence so a
  // non-markdown node's NOTE body can't masquerade as Markdown headings and
  // corrupt the fused pseudo-document hierarchy. Existing user fences are
  // respected; start-of-line #tags (no trailing space rule) are left alone.
  // Keep behavior-equivalent to the Python helper.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.fenceStructuralMarkdownNoteHazards-v3kr,
  //   role=__lambdao_1.fenceStructuralMarkdownNoteHazards,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  // @deprecated FALLBACK-ONLY (modal centralization, July 2026). Used only by
  // the cold-socket local render path (collectVisibleMarkdownTree); the
  // server composer (_fence_structural_markdown_note_hazards_for_preview) is
  // the source of truth for the normal path.
  function fenceStructuralMarkdownNoteHazards(note) {
    if (typeof note !== 'string' || !note) return '';
    const lines2 = note.split('\n');
    const out = [];
    let i = 0;
    const n = lines2.length;
    let inFence = false;
    let fenceChar = null;
    let fenceLen = 0;
    const fenceRe = /^ {0,3}(`{3,}|~{3,})/;
    const headingLikeRe = /^ {0,3}#{1,64}(?:\s|$)/;
    function chooseBacktickFence(blockLines) {
      let maxRun = 0;
      for (const line of blockLines) {
        const ms = line.match(/`+/g);
        if (ms) for (const r of ms) maxRun = Math.max(maxRun, r.length);
      }
      return '`'.repeat(Math.max(3, maxRun + 1));
    }
    while (i < n) {
      const line = lines2[i];
      const probe = line.replace(/\s+$/, '');
      const mFence = fenceRe.exec(probe);
      if (mFence) {
        const marker = mFence[1];
        const mc = marker[0];
        const ml = marker.length;
        if (!inFence) { inFence = true; fenceChar = mc; fenceLen = ml; }
        else if (mc === fenceChar && ml >= fenceLen) { inFence = false; fenceChar = null; fenceLen = 0; }
        out.push(line); i++; continue;
      }
      if (inFence || !headingLikeRe.test(line)) { out.push(line); i++; continue; }
      const start = i;
      while (i < n) {
        const cand = lines2[i];
        if (fenceRe.test(cand.replace(/\s+$/, ''))) break;
        if (!headingLikeRe.test(cand)) break;
        i++;
      }
      const run = lines2.slice(start, i);
      const fence = chooseBacktickFence(run);
      out.push(fence + 'text');
      for (const r of run) out.push(r);
      out.push(fence);
    }
    return out.join('\n');
  }

  // MARKDOWN heading-level RESET SENTINEL detector (Dan, June 2026).
  //
  // A non-Markdown structural node acts as a heading-level reset anchor when
  // its leading token is exactly `MARKDOWN` (all caps, case-SENSITIVE). When
  // such a node is encountered in a structural run, IT renders at H1 and its
  // descendants re-anchor so they restart at H1 beneath it (nearest-enclosing
  // sentinel wins). This is the manual escape hatch that lets a deeply-nested
  // pure-Workflowy subtree avoid drifting to H7+; without a sentinel ancestor
  // a structural run is rendered at its natural (possibly deep) relative
  // depth, by design.
  //
  // Normalization before the test (mirrors the Python twin
  // WorkFlowyClientNexus._is_markdown_heading_reset_sentinel in
  // src/workflowy_mcp/client/api_client_nexus.py — keep behavior-equivalent):
  //   1. Left-strip leading emoji / non-alphanumeric decoration.
  //   2. Right-strip the trailing region of interleaved #tags and standalone
  //      emoji (including the trident).
  //   3. The leading token is the run of chars up to the first DELIMITER,
  //      where a delimiter is whitespace, ':' or '-' (or end-of-string).
  //   4. Match iff that leading token === 'MARKDOWN' (exact, all caps).
  // So 'MARKDOWN', 'MARKDOWN: foo', 'MARKDOWN - foo', 'MARKDOWN-reset' all
  // match; 'Markdown', 'MARKDOWNS', 'markdown notes' do not.
  // @beacon[
  //   id=glimpse-md-dock@sentinel-detect,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=MARKDOWN heading-level reset sentinel detector for collectVisibleMarkdownTree; leading token === 'MARKDOWN' (all caps, ':'/'-'/ws delimited) after left/right decoration strip. JS twin of Python _is_markdown_heading_reset_sentinel — keep behavior-equivalent,
  // ]
  // @deprecated FALLBACK-ONLY (modal centralization, July 2026). Sentinel
  // detection for the modal now runs server-side
  // (_is_markdown_heading_reset_sentinel); this twin serves the cold-socket
  // local render path only. Keep behavior-equivalent.
  function isMarkdownHeadingResetSentinel(rawName) {
    if (typeof rawName !== 'string' || !rawName) return false;
    // The caller passes extractNodeName(el) output, which is already DOM-clean
    // plain text (tag pills rendered, trident a literal glyph). We still run
    // the same left/right decoration strip used elsewhere for safety.
    let s = String(rawName).trim();
    if (!s) return false;
    // Left-strip leading decoration: drop leading chars that are neither
    // alphanumeric nor a small set of path-ish chars, mirroring
    // _segment_from_node_name's leading strip.
    while (s && !/[A-Za-z0-9]/.test(s[0]) && '._/\\-_'.indexOf(s[0]) === -1) {
      s = s.slice(1).replace(/^\s+/, '');
    }
    if (!s) return false;
    // Right-strip trailing tag/emoji region: split on whitespace and drop
    // trailing tokens that are #tags or standalone non-alphanumeric (emoji /
    // trident) tokens.
    const tokens = s.split(/\s+/).filter(t => t.length > 0);
    let regionStart = tokens.length;
    for (let i = tokens.length - 1; i >= 0; i--) {
      const t = tokens[i];
      // A token is part of the trailing decoration region if it is a #tag, or
      // it contains no alphanumeric character (emoji / trident / bullets).
      if (t.startsWith('#') || !/[A-Za-z0-9]/.test(t)) {
        regionStart = i;
      } else {
        break;
      }
    }
    const base = tokens.slice(0, regionStart).join(' ').trim();
    if (!base) return false;
    // Leading token: chars up to the first delimiter (whitespace already
    // collapsed to single spaces by the join; ':' and '-' also delimit).
    const m = /^([^\s:\-]+)/.exec(base);
    const lead = m ? m[1] : base;
    return lead === 'MARKDOWN';
  }

  // Compose the H1 display text for a MARKDOWN reset-sentinel node. The node
  // already carries the word 'MARKDOWN' by definition, so (unlike a file node)
  // we add NO 'File:'-style prefix word. We only prepend the Markdown emoji
  // (\uD83D\uDCD8) when the node has NO leading custom emoji of its own — i.e.
  // when its (trimmed) name begins directly with the bare 'MARKDOWN' token. If
  // the user prefixed a custom emoji (e.g. '\uD83D\uDD25 MARKDOWN-ops'), we
  // leave the name verbatim so their emoji is honored. Mirrors the detector's
  // leading-decoration strip: anything that isn't alphanumeric / path-ish in
  // front of the name counts as a custom decoration.
  function sentinelDisplayName(rawName) {
    const s = String(rawName == null ? '' : rawName).trim();
    if (!s) return s;
    const firstCh = s[0];
    const hasLeadingDecoration = !/[A-Za-z0-9]/.test(firstCh) && '._/\\-_'.indexOf(firstCh) === -1;
    if (hasLeadingDecoration) {
      // Custom emoji / decoration already present — honor it verbatim.
      return s;
    }
    // Bare 'MARKDOWN...' with no custom emoji — prepend the Markdown emoji.
    return MARKDOWN_EMOJI + ' ' + s;
  }

  // MODAL RENDER ANCHOR finder (Dan, June 2026; anchor policy revised July 2026).
  //
  // When the user selects a node N in the docked modal to render its subtree,
  // the rendered document is NOT rooted at N. It is rooted at the MODAL ROOT
  // (dockedRootUuid / the frozen A0), so the rendered pseudo-document always
  // shows the FULL ancestor breadcrumb from the modal root down to N. This is
  // deliberate: many Markdown files can pile up in different locations of the
  // modal tree, and seeing the full path up to the root reveals WHICH file /
  // location / curation context the selected node lives in.
  //
  // HISTORY: originally (June 2026) this re-rooted at the NEAREST enclosing
  // Markdown FILE / MARKDOWN sentinel found by walking UP from N — so the
  // breadcrumb stopped at that file/sentinel. July 2026: changed to ALWAYS
  // anchor at the modal root per Dan's request (full ancestor context).
  //
  // The clean per-file / per-sentinel H1 promotion is NOT lost by this change:
  // that rebasing happens INSIDE collectVisibleMarkdownTree's visit() as the
  // DFS DESCENDS into each FILE / SENTINEL boundary, independent of where the
  // walk is rooted. So every Markdown file and every MARKDOWN sentinel subtree
  // still restarts cleanly at H1; only the intermediate ancestors ABOVE the
  // first file/sentinel now render (at their natural structural depth, which
  // may exceed H6 — accepted by design).
  //
  // Returns { anchorEl, focusPath } where focusPath is the ordered set of
  // node UUIDs from A down to N inclusive (used by collectVisibleMarkdownTree
  // to prune sibling/cousin descent ABOVE N while leaving N's own subtree
  // fully expanded — i.e. option Y). anchorEl falls back to projectEl if the
  // walk can't resolve a containing modal root (defensive).
  //
  // NOTE: this is a MODAL-only concern. The Python GLIMPSE markdown path has
  // no "click a descendant" notion (it always renders the whole visible tree
  // from its root), so there is intentionally no Python twin for this finder.
  // @beacon[
  //   id=glimpse-md-dock@render-anchor,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Walks UP from the selected modal node to the nearest controlling anchor (enclosing Markdown file / MARKDOWN sentinel / modal root) and returns {anchorEl, focusPath}; makes a node's rendered heading level stable wrt its nearest anchor regardless of which node was clicked. Modal-only; no Python twin,
  // ]
  // @deprecated FALLBACK-ONLY (modal centralization, July 2026). The option-Y
  // anchor/focus-path computation now happens server-side (the Python
  // composer derives the focus_path from the DOM-sent tree); this twin is used
  // ONLY by the cold-socket local render path (renderDockedSelectionLocal /
  // buildFrozenSnapshot fallback).
  function findModalRenderAnchor(projectEl) {
    const fallback = { anchorEl: projectEl, focusPath: [] };
    if (!projectEl) return fallback;
    const rootUuid = dockedRootUuid;
    // Build the ancestor chain from N up to (and including) the modal root,
    // collecting the div[projectid] elements. We stop ascending once we pass
    // the modal root element (the node whose projectid === dockedRootUuid).
    const chain = []; // [N, parentN, ..., modalRoot]
    let cur = projectEl;
    let guard = 0;
    while (cur && guard++ < 512) {
      if (cur.getAttribute && cur.getAttribute('projectid')) {
        chain.push(cur);
        if (cur.getAttribute('projectid') === rootUuid) break;
      }
      cur = cur.parentElement;
    }
    if (!chain.length) return fallback;
    // chain[0] = N, chain[last] = modal root (or the highest projectid we
    // could reach).
    //
    // ANCHOR = ALWAYS THE MODAL ROOT (Dan, July 2026).
    // Previously this walked UP from N and re-rooted at the NEAREST enclosing
    // Markdown FILE / MARKDOWN sentinel, so the rendered breadcrumb only
    // climbed as far as that file/sentinel. Dan wants the FULL ancestor path
    // all the way up to the modal root to be visible, so that when many
    // Markdown files pile up in different locations the surrounding curation
    // context is shown. We therefore anchor at the modal root (chain[last])
    // unconditionally.
    //
    // This does NOT lose the nice H1-promotion behavior: the per-file and
    // per-sentinel H1 rebase happens INSIDE collectVisibleMarkdownTree's
    // visit() as the DFS DESCENDS into each FILE / SENTINEL boundary, totally
    // independent of where the walk is rooted. So every Markdown file (and
    // every MARKDOWN sentinel subtree) still restarts cleanly at H1; the
    // intermediate ancestors ABOVE the first file/sentinel simply render at
    // their natural structural depth (which may exceed H6 — accepted by
    // design; the renderer does whatever it does past H6 for now).
    const anchorIdx = chain.length - 1; // modal root, always
    const anchorEl = chain[anchorIdx];
    // focusPath = UUIDs from anchor (inclusive) down to N (inclusive), i.e.
    // chain[anchorIdx] .. chain[0], reversed to root-first order.
    const focusPath = [];
    for (let i = anchorIdx; i >= 0; i--) {
      const id = chain[i].getAttribute('projectid');
      if (id) focusPath.push(id);
    }
    return { anchorEl, focusPath };
  }

  // FULL multi-file pseudo-document walk (Dan, June 2026).
  //
  // Render EVERYTHING beneath projectEl as one Markdown pseudo-document,
  // spanning any number of Markdown files AND ordinary (non-Markdown)
  // Workflowy nodes. This is what lets the user click a single root in the
  // flat list (e.g. a tag slice scattered across several files plus loose
  // org nodes) and see the whole thing at once.
  //
  // HEADING-LEVEL MODEL (the crux) - see the detailed block on visit() below.
  // Summary: NO global level. Two H1-rebasing contexts.
  //   - Each FILE (Markdown OR source code) always restarts at H1. A Markdown
  //     file's headings rebase so the shallowest visible md heading = H1
  //     (read from MD_PATH); because md headings self-declare their depth,
  //     in-file promotions of any size (H3 -> H1, ...) render correctly with
  //     no counter. A SOURCE file (any Cartographer file node that is NOT
  //     Markdown -- .py/.js/.ts/.vue/.sql/.sh/...) has AST/structural
  //     descendants instead of md-headings, so we seed the structural run
  //     anchor at the file's child depth: its direct children render at H1,
  //     their children H2, etc. This gives a deeply-nested source file the
  //     same clean H1 reset Markdown files get.
  //   - A non-md region (a contiguous run of non-md/non-file nodes in DFS
  //     order) renders each node at its graph depth RELATIVE TO THE RUN ANCHOR
  //     (the run's first node) + 1, FLOORED AT H1. A new run begins at doc
  //     start and after each file closes. A node that un-nests shallower than
  //     the anchor (a 2+-level promotion) clamps to H1.
  //   MODEL levels span [1, 64]. RENDER is clamped to [1, 6] at emit time via
  //   renderHashes (render-only) so marked.parse always treats the emitted
  //   '#' run as a heading instead of spilling a literal '####### text'
  //   paragraph; the clamp never touches Workflowy, disk, or the model.
  //
  // Returns { text, truncated }.
  // @beacon[
  //   id=glimpse-md-dock@collect-tree,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Unified interleaved multi-file pseudo-document walk for the docked Markdown modal. Renders Markdown-mapped files (per-file H1 rebase) AND non-Markdown structural subtrees in one pass, with file-exit re-anchoring and MARKDOWN reset sentinel. JS twin of Python _build_markdown_preview_from_tree — keep behavior-equivalent,
  // ]
  // focusPathUuids (optional): ordered list of UUIDs from the render anchor
  // (== projectEl, root-first) down to the SELECTED node N inclusive. When
  // provided, the walk PRUNES sibling/cousin descent ABOVE N: at each level
  // between the anchor and N it recurses ONLY into the child that lies on the
  // focus path, then once it reaches N it recurses normally into N's FULL
  // subtree. This yields "option Y": the anchor->N chain rendered at
  // anchor-relative levels (the contextual breadcrumb) followed by N's whole
  // subtree, with any deeper files/sentinels under N still re-anchoring their
  // own subtrees. When focusPathUuids is empty/omitted the walk renders the
  // entire anchor subtree (the original behavior, used by the Python GLIMPSE
  // twin which always renders the whole visible tree).
  // @deprecated FALLBACK-ONLY (Dan, July 2026 — modal centralization). The
  // docked Markdown modal now composes its Markdown on the SERVER via the
  // canonical, zoom-proof Python composer (compose_markdown_modal_view /
  // _snapshot, reached through requestMarkdownModalRender). This JS twin
  // remains ONLY as the cold-socket / server-unavailable fallback path
  // (renderDockedSelectionLocal → here) and as the source for
  // buildFrozenSnapshot's per-row fallback. Do NOT extend it for new
  // behavior; change the Python composer (the source of truth) and let the
  // server drive. Kept behavior-equivalent for the fallback case only.
  function collectVisibleMarkdownTree(projectEl, focusPathUuids, focusLeafUuid) {
    const parts = [];
    let total = 0;
    let truncated = false;
    const MAX = getMdPreviewMaxChars();

    // Pruning support (option Y). focusSet = UUIDs on the anchor->N chain that
    // are STRICTLY ABOVE N (we prune siblings at those levels). Once we reach
    // N (focusLeafUuid) we stop pruning and render N's full subtree. With no
    // focus path, pruning is disabled (focusSet empty, leaf null).
    const _focusArr = Array.isArray(focusPathUuids) ? focusPathUuids : [];
    const _leaf = focusLeafUuid || (_focusArr.length ? _focusArr[_focusArr.length - 1] : null);
    const focusAboveLeaf = new Set();
    for (let i = 0; i < _focusArr.length; i++) {
      if (_focusArr[i] !== _leaf) focusAboveLeaf.add(_focusArr[i]);
    }
    const pruningActive = focusAboveLeaf.size > 0;

    function clampLevel(n) { return Math.max(1, Math.min(64, n)); }

    // RENDER-ONLY heading clamp. The heading-level MODEL keeps the full
    // [1, 64] range (so file-rebasing / structural math stays correct), but
    // the actual '#' run handed to marked.parse() is clamped to [1, 6]:
    // marked (CommonMark) only treats up to 6 leading '#' as a heading, so
    // 7+ render as an ugly literal '####### text' paragraph. Clamping to 6
    // means every level still shows AS A HEADING. Purely a display transform:
    // it never touches Workflowy, the on-disk file, or the Cartographer model.
    // Keep behavior-equivalent with the Python twin's _render_hashes.
    function renderHashes(level) { return '#'.repeat(Math.max(1, Math.min(6, Math.floor(level)))); }

    function deepestHeadingLine(rawNote) {
      const lines2 = extractMdPathHeadingLines(rawNote);
      return lines2.length ? lines2[lines2.length - 1] : '';
    }
    // md_depth (number of leading '#') of a markdown heading node, from its
    // MD_PATH deepest heading line. Returns 0 if not derivable.
    function mdDepthOf(rawNote) {
      const h = deepestHeadingLine(rawNote);
      const m = /^\s*(#{1,64})\s/.exec(h || '');
      return m ? m[1].length : 0;
    }
    // Shallowest md_depth among all VISIBLE markdown-heading nodes in el's
    // subtree (including el itself). Returns null if there are none. Used to
    // anchor a file's whole heading hierarchy to one consistent base so that
    // sibling headings of differing depth all offset correctly.
    function minMdDepthInSubtree(el) {
      let min = null;
      function scan(node) {
        const note = extractNodeNote(node) || '';
        if (noteLooksLikeMarkdownAstNode(note)) {
          const d = mdDepthOf(note) || 1;
          if (min == null || d < min) min = d;
        }
        const cc = node.querySelector(':scope > .children');
        if (!cc) return;
        const kids = cc.querySelectorAll(':scope > div[projectid]');
        for (let k = 0; k < kids.length; k++) scan(kids[k]);
      }
      scan(el);
      return min;
    }

    function appendPart(text) {
      if (!text) return;
      if (total >= MAX) { truncated = true; return; }
      let chunk = text;
      if (total + chunk.length > MAX) {
        chunk = chunk.slice(0, MAX - total);
        truncated = true;
      }
      parts.push(chunk);
      total += chunk.length;
    }

    // Emit a heading + optional body block.
    function emit(level, headingText, body, fenceBody) {
      // MODEL level may be up to 64; renderHashes clamps the EMITTED '#' run
      // to 6 (render-only) so marked.parse() always treats it as a heading.
      let piece = renderHashes(level) + ' ' + (headingText || '');
      if (body && body.trim()) {
        let b = body.trim();
        if (fenceBody) b = fenceStructuralMarkdownNoteHazards(b);
        piece += '\n\n' + b;
      }
      appendPart(piece);
    }

    // HEADING-LEVEL MODEL (NO global level; two H1-rebasing contexts):
    //
    //   FILE context (inside a markdown file): level is read from each
    //     heading's OWN MD_PATH hash-count: base + (md_depth - fileMin),
    //     where the file marker + shallowest visible heading are H1. Because
    //     each heading self-declares its depth, promotions/demotions of ANY
    //     size (H3 -> H1, H5 -> H2, ...) render correctly with no counter.
    //
    //   STRUCTURAL context (a maximal CONTIGUOUS RUN of non-md, non-file
    //     nodes in DFS pre-order - regardless of how they nest or UN-nest in
    //     the graph): a node's level is its ABSOLUTE graph depth measured
    //     RELATIVE TO THE RUN ANCHOR (the first node of the run), + 1,
    //     FLOORED AT H1. This is a stateless function of (this node's depth,
    //     anchor depth) - it deliberately does NOT use the recursion stack /
    //     parent-level+1, so a node that UN-NESTS to shallower than the
    //     anchor (a 2+-level promotion, even out past the anchor) simply
    //     clamps to H1 instead of going negative. A run begins at document
    //     start and again at the first non-md node after any file closes.
    //
    //   SENTINEL reset (a non-md node whose leading token is exactly
    //     'MARKDOWN', all caps; see isMarkdownHeadingResetSentinel): renders
    //     the sentinel node itself at H1 and re-anchors the structural run so
    //     its descendants restart at H1 (structuralAnchorDepth = sentinel
    //     depth + 1). Nearest-enclosing sentinel wins automatically because
    //     the level is a stateless function of (depth - anchor). This is the
    //     ONLY manual clamp for otherwise-unbounded structural nesting.
    //
    // Shared signals (DFS exit is a POST-ORDER event, so per-node flags
    // can't model it):
    //   justExitedFileNode  - true at doc start and set true again the moment
    //                         any file subtree closes; the next non-md node
    //                         anywhere consumes it to START A NEW RUN. "File
    //                         node" = any Cartographer file/folder/root node
    //                         (Markdown OR source). Renamed from justExitedFile
    //                         now that source files re-anchor here too; matches
    //                         the Python twin's just_exited_file_node.
    //   structuralAnchorDepth - graph depth of the current run's first node
    //                         (or sentinel depth + 1 after a sentinel reset);
    //                         the zero point for relative structural levels.
    let justExitedFileNode = true;      // doc start == 'just exited a file node'
    let structuralAnchorDepth = 0;      // set when a new structural run starts

    // depth = absolute graph depth of `el` below the chosen root (root = 0).
    // inNonMdFile = are we currently INSIDE a non-Markdown (source/folder)
    //   Cartographer file subtree? Threaded down so the markdown-content-node
    //   branch can SKIP promotion inside a .py/.js/etc. file (a '#'-comment
    //   line in source must never be treated as a Markdown heading). Mirrors
    //   the Python twin's in_non_md_file parameter. Starts false at the root.
    function visit(el, depth, fileBase, fileMinDepth, inNonMdFile) {
      if (total >= MAX) { truncated = true; return; }
      const raw = extractNodeNote(el) || '';
      const name = (extractNodeName(el) || 'Untitled').trim() || 'Untitled';
      const isMdHeading = noteLooksLikeMarkdownAstNode(raw);
      const isMdFile = isMarkdownFileNode(el, raw);
      // ANY Cartographer file node (Markdown OR source code). A source file
      // is a file node that is NOT a Markdown file. We must reset headings to
      // H1 inside source files too, not just Markdown files.
      const isAnyFile = isCartographerFileNode(el, raw);
      const isSourceFile = isAnyFile && !isMdFile;
      // FOLDER / ROOT node: has a Path:/Root: header but classifies as
      // 'folder' (not a leaf file). classifyF12Target returns 'folder' for a
      // Root: node and for a Path: folder node. These were previously falling
      // through to the structural branch and so got NO abs-path leader in the
      // modal (the bug Dan spotted: folders showed no path while files did).
      // The Python twin never had this gap because its single is_file_node
      // branch fires for ANY Path:/Root: node. We add an explicit folder
      // branch here to mirror that: folder marker H1 + abs-path leader below,
      // then re-anchor the structural run at the folder's child depth (folders
      // contain non-md children, just like source files).
      const isFolderNode =
        (typeof classifyF12Target === 'function')
        && classifyF12Target(name, raw) === 'folder';

      // BREADCRUMB body suppression (option Y). When this node sits STRICTLY
      // ABOVE the selected leaf N on the focus path, it is pure breadcrumb
      // context: render its HEADING only, NEVER its note/body. Only N and its
      // descendants render full body content. Without this, every ancestor of
      // the clicked node pollutes the rendered doc with its note body. When no
      // focus path is supplied (pruningActive == false — e.g. the Python
      // GLIMPSE twin's whole-tree render), aboveLeaf is always false and every
      // node renders its body exactly as before (behavior-equivalent).
      const _elUuidForBody = el.getAttribute('projectid') || '';
      const aboveLeaf = pruningActive && focusAboveLeaf.has(_elUuidForBody);

      let childFileBase = fileBase;
      let childFileMinDepth = fileMinDepth;
      // Some non-file nodes (MARKDOWN sentinels and markdown-content nodes)
      // also act as structural reset boundaries. Their descendants are
      // re-anchored while inside the subtree, and when the subtree closes the
      // next sibling must start a fresh structural run (just like after a file
      // closes). Without this post-order exit marker, a sibling after a
      // sentinel/content subtree would inherit the child-depth anchor and its
      // own children would flatten to H1 instead of H2.
      let exitsStructuralBoundary = false;
      // Propagate the inside-a-non-markdown-file flag to children by default;
      // the file branches below override it (a Markdown file clears it, a
      // source/folder file sets it). This is what lets the markdown-content
      // branch fire for a Markdown-content node that is OUTSIDE any file or
      // INSIDE a Markdown file, while staying disabled inside a .py/.js/etc.
      let childInNonMdFile = inNonMdFile;

      // Emit the bold absolute-path leader above a file marker, mirroring the
      // Python twin's `**{abs_path}**` leader at each file boundary. Resolved
      // by walking the DOM ancestor chain (resolveCartographerAbsPathFromDom).
      // Best-effort: if the path can't be resolved, emit nothing (no leader)
      // rather than a wrong/partial path. This makes the on-disk location of
      // EVERY mapped file/folder/root visible in the modal, so neither the
      // user nor an agent has to reconstruct it from the heading hierarchy.
      function emitFileLeader() {
        let absLeader = null;
        try { absLeader = resolveCartographerAbsPathFromDom(el); } catch (e) { absLeader = null; }
        if (absLeader) appendPart('**' + absLeader + '**');
      }

      if (isMdFile) {
        // File boundary: marker H1 first, THEN the abs-path leader BELOW it
        // (reads as the heading's lead content, which is easier on the eye
        // than a leader floating above the heading). Headings rebase so
        // shallowest = H1.
        emit(1, MARKDOWN_EMOJI + ' File: ' + name, '', false);
        emitFileLeader();
        childFileBase = 1;
        childFileMinDepth = minMdDepthInSubtree(el);
        childInNonMdFile = false; // inside a Markdown file: md-content allowed
      } else if (isSourceFile) {
        // SOURCE-CODE file boundary (.py/.js/.ts/.vue/.sql/.sh/...). Its
        // descendants are AST / structural nodes, NOT md-headings, so they
        // fall into the structural branch below. To give a deeply-nested
        // source file the SAME clean H1 reset Markdown files get, we emit the
        // file marker at H1 and seed the structural run anchor at the file's
        // CHILD depth (depth + 1): the file's direct children then render at
        // H1, their children at H2, and so on. This mirrors the Python twin
        // (which seeds structural_anchor_depth = depth + 1 on any Path:/Root:
        // file node). renderHashes still clamps the emitted '#' run to 6.
        // Marker H1 first, THEN abs-path leader BELOW it (see isMdFile branch).
        emit(1, MARKDOWN_EMOJI + ' File: ' + name, '', false);
        emitFileLeader();
        structuralAnchorDepth = depth + 1;
        justExitedFileNode = false;
        childFileBase = null;
        childFileMinDepth = null;
        childInNonMdFile = true; // inside a source file: suppress md-content promotion
      } else if (isFolderNode) {
        // FOLDER / ROOT boundary. Render the folder name at H1 with its
        // abs-path leader BELOW, then re-anchor the structural run at the
        // folder's child depth so its (non-md) descendants reset cleanly --
        // identical treatment to a source file. Mirrors the Python twin,
        // where a folder is just another is_file_node Path:/Root: boundary.
        emit(1, name, '', false);
        emitFileLeader();
        structuralAnchorDepth = depth + 1;
        justExitedFileNode = false;
        childFileBase = null;
        childFileMinDepth = null;
        // A folder may contain BOTH markdown and source files; it is not a
        // non-markdown FILE in itself. Leave the inherited flag as-is (a
        // folder at top level inherits false, so md-content nodes loosely
        // under a folder but not under a source file are still promoted; the
        // source-file branch sets the flag for its own subtree).
      } else if (isMdHeading) {
        // Markdown heading: level from its own MD_PATH depth. If we somehow
        // have no file context (root is itself a mapped heading), anchor a
        // fresh file ctx at H1.
        let base = fileBase;
        let minD = fileMinDepth;
        if (base == null) {
          base = 1;
          minD = minMdDepthInSubtree(el);
          if (minD == null) minD = (mdDepthOf(raw) || 1);
        }
        const md = mdDepthOf(raw) || minD;
        const level = base + (md - minD);
        const body = aboveLeaf ? '' : stripCartographerMetadataFromNote(raw);
        emit(level, name, body, false);
        childFileBase = base;
        childFileMinDepth = minD;
      } else if (isMarkdownHeadingResetSentinel(name)) {
        // MARKDOWN RESET SENTINEL (non-md): a manual heading-level reset.
        // The sentinel node ITSELF renders at H1 (a visible delimiter that
        // still shows its full descriptive text, e.g. 'MARKDOWN: historic
        // arc spine'), and its descendants re-anchor so they restart at H1
        // beneath it. We achieve the child re-anchor by setting the
        // structural anchor depth to depth+1 (children live at depth+1, so
        // (childDepth - (depth+1)) + 1 == H1). Because the structural level
        // is a stateless function of (depth - anchor), the most-descended
        // sentinel automatically wins for any node beneath it. Clearing
        // justExitedFileNode keeps this run going (the sentinel does not
        // behave like a file boundary).
        //
        // Display: prepend the Markdown emoji when the node has no custom
        // leading emoji of its own (sentinelDisplayName). We add NO 'File:'
        // word — the node already says 'MARKDOWN' by definition.
        emit(1, sentinelDisplayName(name), '', false);
        structuralAnchorDepth = depth + 1;
        justExitedFileNode = false;
        childFileBase = null;
        childFileMinDepth = null;
        exitsStructuralBoundary = true;
      } else if (!inNonMdFile && !aboveLeaf && noteBodyHasHeading(stripCartographerMetadataFromNote(raw))) {
        // MARKDOWN-CONTENT NODE (Dan, July 2026). A plain Workflowy node
        // (NOT a file/folder, NOT an md-heading, NOT a MARKDOWN sentinel)
        // whose NOTE BODY is itself demonstrably Markdown (has >=1 heading,
        // fence-aware) — AND which is NOT inside a non-Markdown source file
        // (inNonMdFile guards that: a '#'-comment line in .py/.js must never
        // be treated as a heading) — is promoted to behave EXACTLY like
        // entering a fresh Markdown file / MARKDOWN sentinel:
        //   * the node's NAME renders at H1 (a clean document top), and
        //   * its note body is emitted WITHOUT hazard-fencing, so the body's
        //     own '#'/'##'/... headings pass through as real headings (the
        //     whole point — a much nicer rendered view than the old
        //     fenced-in-a-code-block treatment), and
        //   * descendants re-anchor: we set just_exitedFileNode-style state
        //     so the node's children start a fresh structural run beneath it
        //     (structuralAnchorDepth = depth + 1 => direct children at H1).
        // This is the same H1-reset + re-anchor move the sentinel branch makes;
        // we deliberately reuse that exact mechanism. Because the body already
        // starts the document at H1, no fencing is needed (we are not fusing
        // it under a deeper structural heading). The aboveLeaf guard keeps a
        // breadcrumb-context ancestor as heading-only (no body), consistent
        // with every other branch. Keep behavior-equivalent with the Python
        // twin _build_markdown_preview_from_tree's matching branch.
        emit(1, name, stripCartographerMetadataFromNote(raw), false);
        structuralAnchorDepth = depth + 1;
        justExitedFileNode = false;
        childFileBase = null;
        childFileMinDepth = null;
        exitsStructuralBoundary = true;
      } else {
        // Non-md node in a structural run. If a new run starts here (doc
        // start or first node after a file closed), set the anchor depth to
        // THIS node's graph depth. Level is depth relative to that anchor,
        // +1, floored at H1 - so deeper => more demoted, shallower (a 2+
        // level promotion / un-nest past the anchor) => clamped to H1.
        if (justExitedFileNode) {
          structuralAnchorDepth = depth;
          justExitedFileNode = false;
        }
        const level = clampLevel((depth - structuralAnchorDepth) + 1);
        const body = aboveLeaf ? '' : stripCartographerMetadataFromNote(raw);
        emit(level, name, body, true); // fence heading-hazard note lines
        childFileBase = null;
        childFileMinDepth = null;
      }

      const childrenContainer = el.querySelector(':scope > .children');
      if (childrenContainer) {
        const childEls = childrenContainer.querySelectorAll(':scope > div[projectid]');
        // Option-Y pruning: if THIS node sits strictly ABOVE the selected
        // leaf N on the focus path, descend ONLY into the child that is also
        // on the focus path (skip siblings/cousins). At/below N (or with no
        // focus path) descend into all visible children normally.
        const elUuid = el.getAttribute('projectid') || '';
        const pruneHere = pruningActive && focusAboveLeaf.has(elUuid);
        for (let i = 0; i < childEls.length; i++) {
          if (total >= MAX) { truncated = true; break; }
          if (pruneHere) {
            const childUuid = childEls[i].getAttribute('projectid') || '';
            // Only the on-path child (whether it's N itself or a deeper
            // ancestor of N) is followed; everything else at this level is
            // pruned so we don't render N's siblings/cousins.
            if (childUuid !== _leaf && !focusAboveLeaf.has(childUuid)) continue;
          }
          visit(childEls[i], depth + 1, childFileBase, childFileMinDepth, childInNonMdFile);
        }
      }

      // POST-ORDER: a file (Markdown OR source) OR a structural reset boundary
      // (MARKDOWN sentinel / markdown-content node) just fully closed; the next
      // non-md node anywhere (incl. a shallower sibling reached as DFS unwinds)
      // starts a fresh structural run and re-anchors. Source files re-anchor
      // too, mirroring the Python twin (whose is_file_node is true for any
      // Path:/Root: file node, source included). Folders are file nodes too in
      // this sense, so they re-anchor on exit as well.
      if (isMdFile || isSourceFile || isFolderNode || exitsStructuralBoundary) justExitedFileNode = true;
    }

    visit(projectEl, 0, null, null, false);
    return { text: parts.join('\n\n'), truncated };
  }


  // @beacon[
  //   id=auto-beacon@__lambdao_1.ensureMarkdownPreviewPopup-zj8r,
  //   role=__lambdao_1.ensureMarkdownPreviewPopup,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function ensureMarkdownPreviewPopup() {
    if (mdPreviewPopupEl) return mdPreviewPopupEl;
    const el = document.createElement('div');
    el.id = 'glimpse-md-preview-popup';
    // position: fixed (viewport-relative) so the popup is bounded by the
    // PHYSICALLY VISIBLE screen, not the document. top/left are set from
    // getBoundingClientRect() values directly (no scrollX/scrollY), and the
    // height cap (computed from visible viewport space) keeps it on-screen
    // regardless of how tall or scrolled the Workflowy document is.
    el.style.position = 'fixed';
    el.style.zIndex = '9998';
    // CRITICAL (v3.16.23): border-box so that max-height (set in
    // positionMarkdownPreview) bounds the ENTIRE visual box — content +
    // padding + border — not just the content area. With the default
    // content-box, the popup's ~26px of vertical padding+border (12px top +
    // 12px bottom padding + 1px top + 1px bottom border) lives OUTSIDE the
    // capped content box, so a max-height intended to leave a 24px viewport
    // gutter was almost exactly eaten by that chrome — which is why the
    // v3.16.22 EDGE_PAD change produced no visible difference. border-box
    // makes the far-edge gutter physically real.
    el.style.boxSizing = 'border-box';
    el.style.padding = '12px 16px';
    el.style.background = 'rgba(20, 24, 28, 0.97)';
    el.style.color = '#e8eaed';
    el.style.fontSize = '13px';
    el.style.lineHeight = '1.5';
    el.style.borderRadius = '6px';
    el.style.border = '1px solid rgba(255,255,255,0.12)';
    // NOTE: width / maxWidth are (re)applied on every show in
    // positionMarkdownPreview() from extensionSettings.md_preview_width_px,
    // so these are just initial fallbacks. minWidth matches the 280px clamp
    // floor in mergeExtensionSettings so a narrow user setting isn't fought.
    el.style.maxWidth = '720px';
    el.style.minWidth = '280px';
    el.style.overflowY = 'auto';
    el.style.overflowX = 'auto';
    el.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    el.style.boxShadow = '0 4px 16px rgba(0,0,0,0.6)';
    el.style.display = 'none';
    el.style.userSelect = 'text';
    el.style.webkitUserSelect = 'text';
    el.style.MozUserSelect = 'text';
    // Defensive: keep clicks inside the popup from triggering our own
    // selection listener (otherwise selecting popup text could redirect
    // the preview to a different node or hide the popup unexpectedly).
    el.addEventListener('mousedown', (e) => { e.stopPropagation(); });
    el.addEventListener('click', (e) => { e.stopPropagation(); });

    // Inject a scoped <style> block once, so marked's HTML output renders
    // with comfortable paragraph spacing, readable headings, sensible
    // code/blockquote/table styling, etc. All selectors are scoped to
    // #glimpse-md-preview-popup to avoid bleeding into Workflowy.
    if (!document.getElementById('glimpse-md-preview-style')) {
      const style = document.createElement('style');
      style.id = 'glimpse-md-preview-style';
      style.textContent = [
        // border-box on the popup AND its descendants so max-height bounds
        // the whole visual box (content + padding + border). Backs up the
        // inline el.style.boxSizing in case the inline value is ever lost.
        '#glimpse-md-preview-popup, #glimpse-md-preview-popup * { box-sizing: border-box; }',
        '#glimpse-md-preview-popup > *:first-child { margin-top: 0; }',
        '#glimpse-md-preview-popup > *:last-child  { margin-bottom: 0; }',
        '#glimpse-md-preview-popup p { margin: 0 0 0.9em 0; }',
        '#glimpse-md-preview-popup h1,',
        '#glimpse-md-preview-popup h2,',
        '#glimpse-md-preview-popup h3,',
        '#glimpse-md-preview-popup h4,',
        '#glimpse-md-preview-popup h5,',
        '#glimpse-md-preview-popup h6 {',
        '  margin: 1.1em 0 0.5em 0; font-weight: 600; line-height: 1.25;',
        '  color: #f5f6f8;',
        '}',
        '#glimpse-md-preview-popup h1 { font-size: 1.5em; }',
        '#glimpse-md-preview-popup h2 { font-size: 1.35em; }',
        '#glimpse-md-preview-popup h3 { font-size: 1.2em; }',
        '#glimpse-md-preview-popup h4 { font-size: 1.08em; }',
        '#glimpse-md-preview-popup h5 { font-size: 1.0em; color: #cfd2d6; }',
        '#glimpse-md-preview-popup h6 { font-size: 0.95em; color: #b9bcc1; }',
        '#glimpse-md-preview-popup ul,',
        '#glimpse-md-preview-popup ol { margin: 0 0 0.9em 0; padding-left: 1.5em; }',
        '#glimpse-md-preview-popup li { margin: 0.15em 0; }',
        '#glimpse-md-preview-popup li > p { margin: 0 0 0.4em 0; }',
        '#glimpse-md-preview-popup blockquote {',
        '  margin: 0 0 0.9em 0; padding: 0.2em 0.9em;',
        '  border-left: 3px solid rgba(158, 203, 255, 0.4);',
        '  color: #c9ccd1; background: rgba(255,255,255,0.03);',
        '  border-radius: 0 3px 3px 0;',
        '}',
        '#glimpse-md-preview-popup blockquote > p:last-child { margin-bottom: 0; }',
        '#glimpse-md-preview-popup pre {',
        '  margin: 0 0 0.9em 0; padding: 0.7em 0.9em;',
        '  background: rgba(0,0,0,0.35); border-radius: 4px;',
        '  overflow-x: auto; font-size: 0.92em; line-height: 1.4;',
        '}',
        '#glimpse-md-preview-popup code {',
        '  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;',
        '  font-size: 0.92em;',
        '}',
        '#glimpse-md-preview-popup :not(pre) > code {',
        '  background: rgba(255,255,255,0.08); padding: 0.05em 0.35em;',
        '  border-radius: 3px; color: #f0d2a0;',
        '}',
        '#glimpse-md-preview-popup pre > code { background: transparent; padding: 0; color: inherit; }',
        '#glimpse-md-preview-popup hr {',
        '  margin: 1.2em 0; border: 0;',
        '  border-top: 1px solid rgba(255,255,255,0.12);',
        '}',
        '#glimpse-md-preview-popup table {',
        '  margin: 0 0 0.9em 0; border-collapse: collapse;',
        '  font-size: 0.95em;',
        '}',
        '#glimpse-md-preview-popup th,',
        '#glimpse-md-preview-popup td {',
        '  padding: 0.3em 0.7em; border: 1px solid rgba(255,255,255,0.15);',
        '}',
        '#glimpse-md-preview-popup th { background: rgba(255,255,255,0.05); font-weight: 600; }',
        '#glimpse-md-preview-popup a { color: #9ecbff; text-decoration: underline; }',
        '#glimpse-md-preview-popup img { max-width: 100%; height: auto; }',
        // Plain-text mode (non-Markdown nodes): preserve whitespace/newlines
        // and let long lines wrap, with no code-block chrome or monospace
        // styling so slurped comments/docstrings read as prose.
        '#glimpse-md-preview-popup pre.glimpse-md-preview-plain {',
        '  margin: 0; padding: 0; background: transparent;',
        '  white-space: pre-wrap; word-wrap: break-word; word-break: break-word;',
        '  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;',
        '  font-size: 13px; line-height: 1.5; color: #e8eaed;',
        '}',
        '#glimpse-md-preview-popup .glimpse-md-preview-title {',
        '  margin: 0 0 0.9em 0; color: #f5f6f8; font-size: 1.05em;',
        '}',
      ].join('\n');
      document.head.appendChild(style);
    }

    document.body.appendChild(el);
    mdPreviewPopupEl = el;
    return el;
  }

  // NO-OP STUB (Dan, June 2026): the floating popup was removed, so there is
  // nothing to hide here anymore. Kept as a stub because several call sites
  // (the dock ON/OFF toggle, the Ctrl+F1 close handler, the selection
  // listener) still call hideMarkdownPreview() to ensure the (former) popup
  // is not showing. Those calls are now harmless no-ops. The legacy popup DOM
  // (mdPreviewPopupEl) is never created, since its only builder
  // (ensureMarkdownPreviewPopup) is only invoked from the dead
  // __dead_showMarkdownPreview_legacy_popup function.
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
  //               visible subtree (reuses collectVisibleMarkdownSection)
  //
  // The panel does NOT reflow Workflowy; it simply overlays the right portion
  // of the screen (position:fixed). The left portion still shows the tree so
  // the user can keep arrowing in Workflowy itself. The flat list is a pure
  // read-only mirror of the visible DOM — no expand/collapse, no graph state.
  // To change what's in play, the user expands/collapses in Workflowy and
  // hits the panel's ↻ refresh button.

  const DOCK_MIN_WIDTH = 320;
  const DOCK_WIDTH_STEP = 25;
  const DEFAULT_DOCK_WIDTH = 640;
  const DEFAULT_DOCK_LIST_FRACTION = 0.4; // top list region share of height
  const DEFAULT_DOCK_TOP_OFFSET_PX = 100; // clears Workflowy's search box

  function getDockWidthPx() {
    const w = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_width_px))
      ? Number(extensionSettings.md_preview_dock_width_px)
      : DEFAULT_DOCK_WIDTH;
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    return Math.max(DOCK_MIN_WIDTH, Math.min(w, vw - 60));
  }

  function getDockListFraction() {
    const f = extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_dock_list_fraction))
      ? Number(extensionSettings.md_preview_dock_list_fraction)
      : DEFAULT_DOCK_LIST_FRACTION;
    return Math.max(0.12, Math.min(f, 0.88));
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

  // Apply the configured top offset to the docked panel (idempotent).
  function applyDockTopOffset() {
    if (!dockedPanelEl) return;
    dockedPanelEl.style.top = `${Math.round(getDockTopOffsetPx())}px`;
  }

  // FULL teardown: hide AND clear all state (root, rows, selection, freeze).
  // Used only when we genuinely want a clean slate. Most user-facing hides now
  // go through hideDockedMarkdownPanelVisualOnly so state (esp. a frozen view)
  // survives a hide → show cycle.
  function hideDockedMarkdownPanel() {
    if (dockedPanelEl) {
      dockedPanelEl.style.display = 'none';
    }
    dockedRootUuid = null;
    dockedListRows = [];
    dockedSelectedIndex = -1;
    dockedFrozen = false;
    dockedFrozenRenderCache = null;
    applyFreezeUi();
    // Full close (Ctrl+F1) also drops the toggle to OFF.
    setDockToggleLabel(false);
    persistMdPreviewSetting('md_preview_docked', false);
  }

  // VISUAL-ONLY hide: just collapse the panel out of view, preserving ALL
  // state — the current root, the flat list rows, the selected row, and most
  // importantly any FROZEN snapshot. Re-showing restores exactly what was
  // there. The hidden state is persisted (md_preview_dock_hidden) so it also
  // survives a page reload. This is what the ✕ button and the dock toggle use.
  function hideDockedMarkdownPanelVisualOnly() {
    if (dockedPanelEl) {
      dockedPanelEl.style.display = 'none';
    }
    persistMdPreviewSetting('md_preview_dock_hidden', true);
    // Keep the widget toggle in sync: hidden → OFF.
    setDockToggleLabel(false);
    persistMdPreviewSetting('md_preview_docked', false);
  }

  // Re-show a visually-hidden panel, restoring its preserved state. If there is
  // no preserved root yet (never opened this session), fall back to opening
  // fresh from the currently-focused node.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.showDockedMarkdownPanelPreserved-uh8f,
  //   role=__lambdao_1.showDockedMarkdownPanelPreserved,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function showDockedMarkdownPanelPreserved() {
    persistMdPreviewSetting('md_preview_dock_hidden', false);
    setDockToggleLabel(true);
    if (!dockedPanelEl || !dockedRootUuid) {
      const focusEl = resolveCurrentPreviewNode();
      if (focusEl) showDockedMarkdownPanel(focusEl);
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
  function applyFreezeUi() {
    if (dockedFreezeBtnEl) {
      dockedFreezeBtnEl.textContent = dockedFrozen ? '\uD83D\uDD12 Frozen' : '\uD83D\uDD13 Freeze';
      dockedFreezeBtnEl.style.color = dockedFrozen ? '#9ecbff' : '#e8eaed';
      dockedFreezeBtnEl.style.background = dockedFrozen
        ? 'rgba(102,179,255,0.22)' : 'rgba(255,255,255,0.06)';
    }
    if (dockedFreezeNoteEl) {
      dockedFreezeNoteEl.style.display = dockedFrozen ? 'block' : 'none';
    }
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function buildFrozenSnapshot() {
    const cache = new Map();
    // SERVER-FIRST (Dan, July 2026): when a server all-rows snapshot is
    // available (dockedServerRenderCache, populated by prepareDockedServerRender
    // or by the freeze-time snapshot fetch in toggleDockFreeze), build the
    // frozen cache from it so frozen row clicks serve the SERVER-composed
    // Markdown from memory (zero round trips while frozen, canonical content).
    // Fall back to the local twin per-row only for rows the server snapshot
    // lacks. This keeps "frozen never round-trips" while preserving server
    // composition as the source of truth.
    const serverCache = (dockedServerRenderCache instanceof Map) ? dockedServerRenderCache : null;
    dockedListRows.forEach((row) => {
      if (!row || !row.el || !row.uuid) return;
      if (serverCache && serverCache.has(row.uuid)) {
        const sr = serverCache.get(row.uuid) || {};
        if (sr.markdown && sr.markdown.trim()) {
          cache.set(row.uuid, {
            mode: 'markdown',
            name: extractNodeName(row.el) || '',
            text: sr.markdown,
            truncated: !!sr.truncated,
          });
          return;
        }
        // server returned empty for this row -> fall through to local snapshot
      }
      const rawNote = extractNodeNote(row.el) || '';
      // Mirror renderDockedMarkdownForSelection's UNIFIED routing exactly so a
      // FROZEN view matches what the live view would show for the SAME click:
      // re-root at the nearest anchor (file / sentinel / modal root) found by
      // walking up from this row, then compose the anchor->row chain + row's
      // subtree via the unified walk with option-Y pruning. The frozen A0
      // (dockedRootUuid captured at freeze time) is the modal root the anchor
      // walk terminates at, so frozen navigation obeys the identical rule.
      const { anchorEl, focusPath } = findModalRenderAnchor(row.el);
      const leafUuid = row.el.getAttribute('projectid') || row.uuid;
      const tree = collectVisibleMarkdownTree(anchorEl || row.el, focusPath, leafUuid);
      if (tree.text && tree.text.trim()) {
        cache.set(row.uuid, {
          mode: 'markdown',
          name: extractNodeName(row.el) || '',
          text: tree.text,
          truncated: tree.truncated,
        });
      } else {
        // No markdown beneath — snapshot the stripped note + title bits.
        cache.set(row.uuid, {
          mode: 'plain',
          name: extractNodeName(row.el) || '',
          astQualname: extractAstQualname(rawNote) || '',
          note: stripCartographerMetadataFromNote(rawNote),
        });
      }
    });
    dockedFrozenRenderCache = cache;
  }

  // Toggle freeze. On freeze: snapshot the current rows' rendered content into
  // memory so navigation no longer touches the live DOM. On unfreeze: drop the
  // snapshot and re-root/refresh from the live tree so tracking resumes.
  async function toggleDockFreeze() {
    if (!dockedPanelEl) return;
    dockedFrozen = !dockedFrozen;
    if (dockedFrozen) {
      // FREEZE = zero per-click round trips, ALWAYS (Dan). Below threshold the
      // server all-rows snapshot is already cached, so buildFrozenSnapshot
      // uses it directly. Above threshold (mode 'single') there is no all-rows
      // cache yet -- freezing is the ONE acceptable moment to pay for a single
      // server snapshot render of all rows, after which every frozen click is
      // a memory lookup. On cold socket the snapshot fetch returns null and
      // buildFrozenSnapshot falls back to the local twin per row.
      if (dockedServerRenderMode === 'single' && !(dockedServerRenderCache instanceof Map)) {
        const projectEl = dockedRootUuid
          ? document.querySelector(`div[projectid="${dockedRootUuid}"]`)
          : null;
        let visibleTree = dockedServerSingleTree;
        if (!visibleTree && projectEl) {
          try {
            const p = serializeVisibleTreeForModal(projectEl);
            visibleTree = { root: p.root, children: p.children };
          } catch (e) { visibleTree = null; }
        }
        if (visibleTree) {
          const result = await requestMarkdownModalRender({
            rootUuid: dockedServerSingleRootUuid || dockedRootUuid || '',
            visibleTree,
            mode: 'snapshot',
          });
          if (result && result.success && result.renders) {
            const cache = new Map();
            Object.keys(result.renders).forEach((uuid) => {
              const r = result.renders[uuid] || {};
              cache.set(uuid, { markdown: r.markdown || '', truncated: !!r.truncated });
            });
            dockedServerRenderCache = cache;
            dockedServerCacheStale = !!result.cache_stale;
            dockedServerRootMatched = result.root_matched !== false;
          }
          // If still frozen by the time the await returns (the user might have
          // unfrozen), bail rather than snapshot a stale state.
          if (!dockedFrozen) { applyDockedServerWarning(); return; }
        }
      }
      buildFrozenSnapshot();
      applyFreezeUi();
      applyDockedServerWarning();
    } else {
      dockedFrozenRenderCache = null;
      applyFreezeUi();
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

  // Shared helper: is this projectEl ANY Cartographer FILE node (Markdown OR
  // source code: .py/.js/.ts/.vue/.sql/.sh/...)? Reuses the SAME 'file'
  // classification the F12 popup trusts (classifyF12Target). Unlike
  // isMarkdownFileNode it does NOT restrict to .md/.markdown, so a deeply
  // nested source-code file node is recognized as a file boundary and its
  // contents get the same H1 reset Markdown files already enjoy (see the
  // file branch in collectVisibleMarkdownTree's visit()). Keep behavior
  // aligned with the Python twin, where ANY Path:/Root: note is a file
  // boundary (parse_path_or_root_from_note).
  function isCartographerFileNode(projectEl, rawNote) {
    const nodeName = extractNodeName(projectEl) || '';
    return (typeof classifyF12Target === 'function')
      && classifyF12Target(nodeName, rawNote) === 'file';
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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

  // Build (once) the docked panel DOM. Subsequent calls return the cached
  // element. The panel's own clicks are isolated from the selection listener
  // (which would otherwise re-target/hide the preview on internal clicks).
  // @beacon[
  //   id=glimpse-md-dock@ensure-panel,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Builds the docked split MD-preview panel DOM once (ribbon width controls + refresh/close, yellow scroll warning bar, flat list region, draggable splitter, rendered-markdown region) and wires splitter drag + arrow-key list nav; entry point for the dock subsystem's DOM/styles,
  // ]
  function ensureDockedMarkdownPanel() {
    if (dockedPanelEl) return dockedPanelEl;

    const panel = document.createElement('div');
    panel.id = 'glimpse-md-dock-panel';
    panel.style.position = 'fixed';
    // Top is offset (not 0) so the panel clears Workflowy's search box; the
    // exact value is the configurable md_preview_dock_top_offset_px setting.
    panel.style.top = `${Math.round(getDockTopOffsetPx())}px`;
    panel.style.right = '0';
    panel.style.bottom = '0';
    panel.style.zIndex = '9997';
    panel.style.display = 'none';
    panel.style.flexDirection = 'column';
    panel.style.boxSizing = 'border-box';
    panel.style.background = 'rgba(20, 24, 28, 0.98)';
    panel.style.color = '#e8eaed';
    panel.style.borderLeft = '1px solid rgba(255,255,255,0.14)';
    panel.style.boxShadow = '-4px 0 16px rgba(0,0,0,0.5)';
    panel.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    panel.style.fontSize = '13px';
    panel.style.lineHeight = '1.5';

    // Keep internal interactions from reaching the document-level selection
    // listener (which drives the floating popup) or Workflowy.
    panel.addEventListener('mousedown', (e) => { e.stopPropagation(); });
    panel.addEventListener('click', (e) => { e.stopPropagation(); });

    // ---- Ribbon (width controls + refresh + close) ----
    const ribbon = document.createElement('div');
    ribbon.style.display = 'flex';
    ribbon.style.alignItems = 'center';
    ribbon.style.gap = '6px';
    ribbon.style.padding = '6px 8px';
    ribbon.style.borderBottom = '1px solid rgba(255,255,255,0.10)';
    ribbon.style.flex = '0 0 auto';
    ribbon.style.userSelect = 'none';

    const mkRibbonBtn = (label, title) => {
      const b = document.createElement('button');
      b.textContent = label;
      b.title = title || '';
      b.style.background = 'rgba(255,255,255,0.06)';
      b.style.border = '1px solid rgba(255,255,255,0.14)';
      b.style.borderRadius = '4px';
      b.style.color = '#e8eaed';
      b.style.cursor = 'pointer';
      b.style.fontSize = '12px';
      b.style.padding = '2px 8px';
      return b;
    };

    // Far-left char-count label: size (KB) of the SOURCE currently rendered in
    // the bottom region. Updated by setDockedRenderedSource on every render.
    const charCount = document.createElement('span');
    charCount.id = 'glimpse-md-dock-charcount';
    charCount.title = 'Size of the content currently shown below (rendered Markdown source).';
    charCount.style.fontSize = '11px';
    charCount.style.color = '#8a9099';
    charCount.style.minWidth = '52px';
    charCount.style.whiteSpace = 'nowrap';
    charCount.textContent = '0 KB';
    dockedCharCountEl = charCount;

    // 'Select all' button: highlights the whole rendered region AND copies the
    // Markdown SOURCE to the clipboard (so you get headings '#', code fences,
    // etc. — not plain rendered text), then shows a 3s toast. Sits just right
    // of the char-count label, at the far left of the ribbon.
    const selectAllBtn = mkRibbonBtn('Select all', 'Select all + copy the rendered content to the clipboard as Markdown.');
    selectAllBtn.addEventListener('click', () => { selectAllAndCopyDocked(); });

    const narrowBtn = mkRibbonBtn('−', 'Narrower (−25px)');
    const widthLabel = document.createElement('span');
    widthLabel.id = 'glimpse-md-dock-width-label';
    widthLabel.style.fontSize = '11px';
    widthLabel.style.color = '#9ecbff';
    widthLabel.style.minWidth = '54px';
    widthLabel.style.textAlign = 'center';
    const widenBtn = mkRibbonBtn('+', 'Wider (+25px)');

    const spacer = document.createElement('div');
    spacer.style.flex = '1 1 auto';

    const freezeBtn = mkRibbonBtn('\uD83D\uDD13 Freeze', 'Freeze the panel: stop tracking Workflowy and browse a captured in-memory snapshot. Collapse/scroll/edit freely in Workflowy while frozen; unfreeze to resync.');
    dockedFreezeBtnEl = freezeBtn;
    const refreshBtn = mkRibbonBtn('\u21bb Refresh', 'Re-walk the visible Workflowy tree (after expanding/collapsing or scrolling)');
    const copyBtn = mkRibbonBtn('\u2398 Copy MD', 'Copy the content currently shown below to the clipboard as Markdown source.');
    dockedCopyBtnEl = copyBtn;
    const closeBtn = mkRibbonBtn('\u2715', 'Close (Ctrl+F1)');

    narrowBtn.addEventListener('click', () => {
      const w = getDockWidthPx() - DOCK_WIDTH_STEP;
      persistMdPreviewSetting('md_preview_dock_width_px', Math.max(DOCK_MIN_WIDTH, w));
      applyDockWidth();
    });
    widenBtn.addEventListener('click', () => {
      const w = getDockWidthPx() + DOCK_WIDTH_STEP;
      persistMdPreviewSetting('md_preview_dock_width_px', w);
      applyDockWidth();
    });
    refreshBtn.addEventListener('click', () => {
      if (dockedRootUuid) refreshDockedMarkdownPanel();
    });
    freezeBtn.addEventListener('click', () => { toggleDockFreeze(); });
    // Copy the current bottom-region SOURCE (Markdown, or plain note for the
    // non-md fallback) to the clipboard. Briefly flashes the button label to
    // confirm. Reuses the same navigator.clipboard → fallbackCopy path the
    // UUID widget uses, so it works across browsers / insecure contexts.
    copyBtn.addEventListener('click', () => {
      copyDockedAsMarkdown((ok) => {
        const prev = '\u2398 Copy MD';
        copyBtn.textContent = ok ? '\u2713 Copied' : '\u2717 Failed';
        setTimeout(() => { copyBtn.textContent = prev; }, 1200);
      });
    });
    // ✕ hides the panel VISUALLY but preserves all state (incl. a frozen
    // snapshot), so re-showing restores exactly what was there.
    closeBtn.addEventListener('click', () => { hideDockedMarkdownPanelVisualOnly(); });

    // Right-justify the width controls: the spacer goes FIRST so everything
    // after it is pushed to the right edge. The [−]/[+] buttons are placed all
    // the way right so that, as clicking them changes the panel width, the
    // buttons themselves do NOT shift horizontally under the cursor (the panel
    // grows/shrinks from its LEFT edge since it is right-docked). This lets the
    // user click [−] or [+] repeatedly without chasing the button.
    // Far-left: the char-count label (before the spacer so it sits at the very
    // left edge of the ribbon).
    ribbon.appendChild(charCount);
    ribbon.appendChild(selectAllBtn);
    ribbon.appendChild(spacer);
    ribbon.appendChild(narrowBtn);
    ribbon.appendChild(widthLabel);
    ribbon.appendChild(widenBtn);
    ribbon.appendChild(freezeBtn);
    ribbon.appendChild(refreshBtn);
    ribbon.appendChild(copyBtn);
    ribbon.appendChild(closeBtn);

    // ---- Yellow not-scrolled-to-bottom warning bar ----
    const warn = document.createElement('div');
    warn.style.flex = '0 0 auto';
    warn.style.display = 'none';
    warn.style.padding = '4px 8px';
    warn.style.fontSize = '10.5px';
    warn.style.lineHeight = '1.35';
    warn.style.color = '#1a1a1a';
    warn.style.background = '#e8c84d';
    warn.style.borderBottom = '1px solid rgba(0,0,0,0.25)';

    // ---- Freeze note (shown under the ribbon only while frozen) ----
    const freezeNote = document.createElement('div');
    dockedFreezeNoteEl = freezeNote;
    freezeNote.style.flex = '0 0 auto';
    freezeNote.style.display = 'none';
    freezeNote.style.padding = '3px 8px';
    freezeNote.style.fontSize = '10.5px';
    freezeNote.style.lineHeight = '1.35';
    freezeNote.style.color = '#bfe3ff';
    freezeNote.style.background = 'rgba(102,179,255,0.12)';
    freezeNote.style.borderBottom = '1px solid rgba(102,179,255,0.25)';
    freezeNote.textContent = '\uD83D\uDD12 Frozen — browsing an in-memory snapshot. '
      + 'Collapse / scroll / edit freely in Workflowy; the panel will NOT resync until you unfreeze.';

    // ---- List region (top) ----
    const list = document.createElement('div');
    list.style.overflowY = 'auto';
    // Horizontal scrollbar appears when node text runs off the right (no word
    // wrap by design). Cheap to enable; gives a bottom scrollbar for free.
    list.style.overflowX = 'auto';
    list.style.padding = '4px 0';
    list.style.flex = '0 0 auto';
    list.style.outline = 'none';
    list.tabIndex = 0; // focusable so arrow keys can target it

    // ---- Splitter ----
    const splitter = document.createElement('div');
    splitter.style.flex = '0 0 auto';
    splitter.style.height = '6px';
    splitter.style.cursor = 'row-resize';
    splitter.style.background = 'rgba(255,255,255,0.10)';
    splitter.style.borderTop = '1px solid rgba(255,255,255,0.06)';
    splitter.style.borderBottom = '1px solid rgba(255,255,255,0.06)';

    // ---- Render region (bottom) ----
    const render = document.createElement('div');
    render.id = 'glimpse-md-dock-render';
    render.style.flex = '1 1 auto';
    render.style.overflowY = 'auto';
    render.style.overflowX = 'auto';
    render.style.padding = '10px 14px';
    render.style.minHeight = '60px';
    // Allow the user to SELECT + copy text from the rendered Markdown (the
    // panel is otherwise non-editable). The panel's mousedown handler only
    // stopPropagation()s (no preventDefault), so native selection works once
    // the region opts into user-select. Cursor:text signals selectability.
    render.style.userSelect = 'text';
    render.style.webkitUserSelect = 'text';
    render.style.cursor = 'text';

    panel.appendChild(ribbon);
    panel.appendChild(warn);
    panel.appendChild(freezeNote);
    panel.appendChild(list);
    panel.appendChild(splitter);
    panel.appendChild(render);

    // Inject scoped style for list rows + reuse the md-preview render styles
    // (the render region shares the #glimpse-md-preview-popup style family by
    // also carrying that id-equivalent class via a dedicated selector set).
    if (!document.getElementById('glimpse-md-dock-style')) {
      const style = document.createElement('style');
      style.id = 'glimpse-md-dock-style';
      style.textContent = [
        '#glimpse-md-dock-panel, #glimpse-md-dock-panel * { box-sizing: border-box; }',
        // The rendered Markdown region is read-only but TEXT-SELECTABLE so the
        // user can highlight + copy any portion (the whole-section copy is the
        // ribbon ‘Copy MD’ button). The flat node LIST and ribbon stay
        // non-selectable (user-select:none set inline) so list navigation /
        // ribbon clicks don’t start text selections.
        '#glimpse-md-dock-render, #glimpse-md-dock-render * { user-select: text; -webkit-user-select: text; }',
        '#glimpse-md-dock-panel .glimpse-md-dock-row {',
        // white-space:pre + no wrap: long node text runs off to the right (by
        // design). The list region scrolls horizontally (overflow-x:auto on
        // the list container) so a bottom scrollbar appears when needed.
        '  display: block; white-space: pre; cursor: pointer; font-size: 12.5px;',
        '  padding: 1px 8px 1px 0;',
        '  font-family: "SFMono-Regular", Consolas, "Liberation Mono", monospace;',
        '  color: #cdd2d8; border-left: 3px solid transparent;',
        '}',
        // Markdown-heading bullet glyph: slightly smaller, dimmer, with a
        // guaranteed trailing space so it never abuts the node text.
        '#glimpse-md-dock-panel .glimpse-md-dock-bullet {',
        '  font-size: 0.8em; color: #8a9099;',
        '}',
        // Haloed bullet: node has HIDDEN descendants. We draw a soft glowing
        // ring around the bullet (mimicking Workflowy's own halo) using a
        // radial-style box-shadow + a brighter bullet color, instead of a
        // different glyph. inline-block + tight padding gives the shadow room
        // to form a ring rather than a smear.
        '#glimpse-md-dock-panel .glimpse-md-dock-bullet--halo {',
        '  color: #cfe6ff;',
        '  border-radius: 50%;',
        '  box-shadow: 0 0 0 3px rgba(102,179,255,0.35), 0 0 4px 2px rgba(102,179,255,0.45);',
        '}',
        '#glimpse-md-dock-panel .glimpse-md-dock-icon {',
        '  display: inline-block; margin-right: 5px;',
        '}',
        // The markdown-file icon should not be shrunk (emoji renders better at
        // full size); only the plain bullet is reduced via the bullet class.
        '#glimpse-md-dock-panel .glimpse-md-dock-label { }',
        '#glimpse-md-dock-panel .glimpse-md-dock-row:hover { background: rgba(255,255,255,0.05); }',
        '#glimpse-md-dock-panel .glimpse-md-dock-row.selected {',
        '  background: rgba(102,179,255,0.16); color: #f5f6f8;',
        '  border-left: 3px solid #66b3ff;',
        '}',
        // The column-0 selection marker glyph: a small glowing ball pinned at
        // absolute character zero, replacing reliance on Workflowy's caret.
        '#glimpse-md-dock-panel .glimpse-md-dock-marker {',
        '  display: inline-block; width: 10px; color: #66b3ff;',
        '}',
        // Render region inherits the same rich Markdown styling as the popup.
        '#glimpse-md-dock-render h1 { font-size: 1.5em; }',
        '#glimpse-md-dock-render h2 { font-size: 1.35em; }',
        '#glimpse-md-dock-render h3 { font-size: 1.2em; }',
        '#glimpse-md-dock-render h4 { font-size: 1.08em; }',
        '#glimpse-md-dock-render h1,#glimpse-md-dock-render h2,#glimpse-md-dock-render h3,',
        '#glimpse-md-dock-render h4,#glimpse-md-dock-render h5,#glimpse-md-dock-render h6 {',
        '  margin: 1.1em 0 0.5em 0; font-weight: 600; line-height: 1.25; color: #f5f6f8;',
        '}',
        '#glimpse-md-dock-render > *:first-child { margin-top: 0; }',
        '#glimpse-md-dock-render p { margin: 0 0 0.9em 0; }',
        '#glimpse-md-dock-render pre { margin: 0 0 0.9em 0; padding: 0.7em 0.9em;',
        '  background: rgba(0,0,0,0.35); border-radius: 4px; overflow-x: auto;',
        '  font-size: 0.92em; line-height: 1.4; }',
        '#glimpse-md-dock-render :not(pre) > code { background: rgba(255,255,255,0.08);',
        '  padding: 0.05em 0.35em; border-radius: 3px; color: #f0d2a0; }',
        '#glimpse-md-dock-render code { font-family: "SFMono-Regular", Consolas, monospace; font-size: 0.92em; }',
        '#glimpse-md-dock-render pre > code { background: transparent; padding: 0; color: inherit; }',
        '#glimpse-md-dock-render blockquote { margin: 0 0 0.9em 0; padding: 0.2em 0.9em;',
        '  border-left: 3px solid rgba(158,203,255,0.4); color: #c9ccd1;',
        '  background: rgba(255,255,255,0.03); border-radius: 0 3px 3px 0; }',
        '#glimpse-md-dock-render table { margin: 0 0 0.9em 0; border-collapse: collapse; font-size: 0.95em; }',
        '#glimpse-md-dock-render th,#glimpse-md-dock-render td { padding: 0.3em 0.7em; border: 1px solid rgba(255,255,255,0.15); }',
        '#glimpse-md-dock-render th { background: rgba(255,255,255,0.05); font-weight: 600; }',
        '#glimpse-md-dock-render ul,#glimpse-md-dock-render ol { margin: 0 0 0.9em 0; padding-left: 1.5em; }',
        '#glimpse-md-dock-render a { color: #9ecbff; text-decoration: underline; }',
        '#glimpse-md-dock-render img { max-width: 100%; height: auto; }',
        '#glimpse-md-dock-render hr { margin: 1.2em 0; border: 0; border-top: 1px solid rgba(255,255,255,0.12); }',
      ].join('\n');
      document.head.appendChild(style);
    }

    document.body.appendChild(panel);
    dockedPanelEl = panel;
    dockedListEl = list;
    dockedRenderEl = render;
    dockedWarnEl = warn;
    dockedSplitterEl = splitter;

    initDockSplitterDrag();
    // Arrow-key navigation over the flat list (only while the list/panel has
    // focus). No edit mode exists in the list, so we simply move selection.
    list.addEventListener('keydown', (evt) => {
      if (evt.key === 'ArrowDown') {
        evt.preventDefault();
        setDockedSelection(dockedSelectedIndex + 1, true);
      } else if (evt.key === 'ArrowUp') {
        evt.preventDefault();
        setDockedSelection(dockedSelectedIndex - 1, true);
      }
    });

    return panel;
  }

  // Drag handler for the horizontal splitter: adjusts the list region height
  // (top) vs render region (bottom). The split fraction is persisted.
  function initDockSplitterDrag() {
    if (!dockedSplitterEl) return;
    let dragging = false;
    const onMove = (e) => {
      if (!dragging || !dockedPanelEl) return;
      const panelRect = dockedPanelEl.getBoundingClientRect();
      // Account for ribbon + warning bar above the list when computing the
      // available content height the list+render share.
      const ribbonH = dockedPanelEl.firstChild ? dockedPanelEl.firstChild.getBoundingClientRect().height : 0;
      const warnH = (dockedWarnEl && dockedWarnEl.style.display !== 'none')
        ? dockedWarnEl.getBoundingClientRect().height : 0;
      const contentTop = panelRect.top + ribbonH + warnH;
      const contentH = Math.max(80, panelRect.bottom - contentTop);
      const y = e.clientY - contentTop;
      let frac = y / contentH;
      frac = Math.max(0.12, Math.min(frac, 0.88));
      persistMdPreviewSetting('md_preview_dock_list_fraction', frac);
      applyDockListFraction();
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      document.removeEventListener('mousemove', onMove, true);
      document.removeEventListener('mouseup', onUp, true);
      document.body.style.userSelect = '';
    };
    dockedSplitterEl.addEventListener('mousedown', (e) => {
      e.preventDefault();
      e.stopPropagation();
      dragging = true;
      document.body.style.userSelect = 'none';
      document.addEventListener('mousemove', onMove, true);
      document.addEventListener('mouseup', onUp, true);
    });
  }

  function applyDockWidth() {
    if (!dockedPanelEl) return;
    const w = getDockWidthPx();
    dockedPanelEl.style.width = `${Math.round(w)}px`;
    const label = document.getElementById('glimpse-md-dock-width-label');
    if (label) label.textContent = `${Math.round(w)}px`;
  }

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
  // Mirrors collectVisibleMarkdownSection's visibility semantics: collapsed
  // nodes have no rendered children and are naturally absent. Off-bottom
  // virtualized nodes are likewise absent (covered by the warning bar).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.buildFlatVisibleNodeList-4rko,
  //   role=__lambdao_1.buildFlatVisibleNodeList,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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

  // Render the flat list rows into the list region. Each row is indented by
  // its depth and carries a column-0 marker slot (the glowing ball appears on
  // the selected row only). Clicking a row selects it (never enters edit
  // mode — the list is inert).
  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDockedList-oxcg,
  //   role=__lambdao_1.renderDockedList,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function renderDockedList() {
    if (!dockedListEl) return;
    dockedListEl.innerHTML = '';
    const INDENT_PX = 14;
    dockedListRows.forEach((row, idx) => {
      const rowEl = document.createElement('div');
      rowEl.className = 'glimpse-md-dock-row';
      // Row layout (left → right):
      //   [marker]  selection dot, pinned at TRUE column 0 (NOT indented)
      //   [indent]  per-depth spacer
      //   [icon]    \ud83d\udcd8 for md-file, bullet for md heading node, blank otherwise
      //   [label]   raw node text (no wrap; overflows right)
      // paddingLeft stays 0 so the marker truly sits at column 0; indentation
      // is achieved by an inline spacer span instead.
      rowEl.style.paddingLeft = '0';

      const marker = document.createElement('span');
      marker.className = 'glimpse-md-dock-marker';
      marker.textContent = (idx === dockedSelectedIndex) ? '\u25CF' : '\u00A0';

      const indent = document.createElement('span');
      indent.className = 'glimpse-md-dock-indent';
      indent.style.display = 'inline-block';
      indent.style.width = `${row.depth * INDENT_PX}px`;

      const icon = document.createElement('span');
      icon.className = 'glimpse-md-dock-icon';
      // row.collapsed is really "has HIDDEN descendants" (see
      // detectCollapsedChildren). When true we add the halo ring class onto
      // WHATEVER icon glyph this row uses, so the haloed-bullet visual is
      // consistent across ALL node kinds, not just in-file Markdown headings.
      var hasHidden = !!row.collapsed;
      if (row.kind === 'mdfile') {
        // Markdown FILE node: keep the file icon; add the halo when it has
        // hidden descendants too.
        icon.textContent = MARKDOWN_EMOJI;
        if (hasHidden) icon.classList.add('glimpse-md-dock-bullet--halo');
      } else if (row.kind === 'mdnode') {
        // In-file Markdown heading node: a normal small bullet, haloed when
        // it has hidden descendants (mimicking Workflowy's haloed bullet).
        icon.textContent = '\u2022';
        icon.classList.add('glimpse-md-dock-bullet');
        if (hasHidden) icon.classList.add('glimpse-md-dock-bullet--halo');
      } else {
        // Non-Markdown node: normally NO icon. But if it has hidden
        // descendants, show a dimmer bullet WITH the halo so hidden content
        // is indicated consistently here too. Leaf / fully-shown non-md
        // nodes stay icon-free.
        if (hasHidden) {
          icon.textContent = '\u2022';
          icon.classList.add('glimpse-md-dock-bullet');
          icon.classList.add('glimpse-md-dock-bullet--halo');
        } else {
          icon.textContent = '';
        }
      }

      const label = document.createElement('span');
      label.className = 'glimpse-md-dock-label';
      label.textContent = row.text || '\u00A0';

      rowEl.appendChild(marker);
      rowEl.appendChild(indent);
      rowEl.appendChild(icon);
      rowEl.appendChild(label);
      rowEl.addEventListener('click', (e) => {
        e.stopPropagation();
        setDockedSelection(idx, true);
        if (dockedListEl) dockedListEl.focus();
      });
      row._rowEl = rowEl;
      dockedListEl.appendChild(rowEl);
    });
  }

  // Set the selected list row, update marker/highlight, scroll it into view,
  // and (when renderSelection) re-render the bottom region for that row's
  // visible subtree.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.setDockedSelection-kkji,
  //   role=__lambdao_1.setDockedSelection,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function setDockedSelection(index, renderSelection) {
    if (!dockedListRows.length) return;
    const clamped = Math.max(0, Math.min(index, dockedListRows.length - 1));
    dockedSelectedIndex = clamped;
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
  }

  // Render the bottom region: the rendered Markdown for the SELECTED row's
  // currently-visible subtree. Reuses collectVisibleMarkdownSection (the same
  // walk the floating popup uses) rooted at the selected node, then marked
  // .parse. Falls back to plain text for non-Markdown nodes.
  // Render a composed Markdown string to HTML via marked (with a safe plain
  // fallback). Shared by the live and frozen render paths.
  function composedMarkdownToHtml(composed) {
    try {
      if (typeof marked !== 'undefined' && marked && typeof marked.parse === 'function') {
        return marked.parse(composed);
      }
    } catch (err) {
      /* fall through to plain */
    }
    return `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(composed)}</pre>`;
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
  }

  // Show a transient (default 3s) tooltip-style popup near the top of the
  // docked panel. Used to confirm clipboard actions without a permanent status
  // bar (a status bar is a future nicety). Self-removing; safe to call rapidly
  // (each call replaces the previous popup).
  let _dockToastEl = null;
  let _dockToastTimer = null;
  function showDockToast(message, ms) {
    if (!dockedPanelEl) return;
    try {
      if (_dockToastTimer) { clearTimeout(_dockToastTimer); _dockToastTimer = null; }
      if (!_dockToastEl) {
        _dockToastEl = document.createElement('div');
        _dockToastEl.style.position = 'absolute';
        _dockToastEl.style.top = '8px';
        _dockToastEl.style.left = '50%';
        _dockToastEl.style.transform = 'translateX(-50%)';
        _dockToastEl.style.zIndex = '10';
        _dockToastEl.style.padding = '5px 12px';
        _dockToastEl.style.borderRadius = '5px';
        _dockToastEl.style.fontSize = '12px';
        _dockToastEl.style.fontFamily = 'system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
        _dockToastEl.style.color = '#0c1a12';
        _dockToastEl.style.background = '#7ee0a8';
        _dockToastEl.style.boxShadow = '0 2px 10px rgba(0,0,0,0.45)';
        _dockToastEl.style.pointerEvents = 'none';
        _dockToastEl.style.whiteSpace = 'nowrap';
        // The panel is position:fixed (an offset/containing block), so an
        // absolutely-positioned child anchors to the panel itself.
        dockedPanelEl.appendChild(_dockToastEl);
      }
      _dockToastEl.textContent = message;
      _dockToastEl.style.display = 'block';
      _dockToastTimer = setTimeout(() => {
        if (_dockToastEl) _dockToastEl.style.display = 'none';
        _dockToastTimer = null;
      }, ms || 3000);
    } catch (e) { /* non-fatal */ }
  }

  // Copy the current bottom-region SOURCE (Markdown, or the plain note for the
  // non-md fallback) to the clipboard. Shared by the ribbon 'Copy MD' button
  // and the 'Select all' button. onDone(ok) is optional (used by Copy MD to
  // flash its label). Reuses the navigator.clipboard → fallbackCopy path so it
  // works across browsers / insecure contexts.
  // @beacon[
  //   id=auto-beacon@__lambdao_1.copyDockedAsMarkdown-t4fl,
  //   role=__lambdao_1.copyDockedAsMarkdown,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Serialize the docked modal's VISIBLE DOM subtree into the nested {root,children} payload the server composer consumes, accumulating total visible name+note char size for the pre-render-threshold decision.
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

  // Fire a render_markdown_modal request and return a Promise that resolves
  // with the server result (or null on cold socket / timeout). Copies the
  // requestBulkF12p3Verdict promise/correlation pattern, but mints a
  // CLIENT-side request_id (the broker echoes it back so the reply returns to
  // this tab). mode is 'snapshot' (all rows) or 'single' (one focus_leaf row).
  // @beacon[
  //   id=glimpse-md-dock@request-server-render,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,ra-websocket,
  //   kind=ast,
  //   comment=Fire a render_markdown_modal WS request (client-minted request_id) and resolve with the server-composed Markdown result, or null on cold-socket/timeout so the caller can fall back to the local twin.
  // ]
  function requestMarkdownModalRender(opts) {
    const o = opts || {};
    return new Promise((resolve) => {
      if (!ws || ws.readyState !== WebSocket.OPEN) { resolve(null); return; }
      const rid = `mdmodal-${Date.now()}-${++modalRenderReqCounter}`;
      const timer = setTimeout(() => {
        pendingModalRenders.delete(rid);
        resolve(null);
      }, 12000);
      pendingModalRenders.set(rid, { resolve, timer });
      const frame = {
        action: 'render_markdown_modal',
        request_id: rid,
        root_uuid: o.rootUuid || '',
        mode: o.mode || 'single',
        visible_tree: o.visibleTree || null,
      };
      if (o.mode === 'single') frame.focus_leaf = o.focusLeaf || '';
      const mc = getMdPreviewMaxChars();
      if (Number.isFinite(mc)) frame.max_chars = mc;
      try {
        ws.send(JSON.stringify(frame));
      } catch (e) {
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
      return true;
    }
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
    if (!dockedServerRootMatched) {
      dockedWarnEl.textContent = '\u26D4 The server could not match this modal root UUID in '
        + 'the nodes cache (cannot match root UUID). Refresh the nodes cache, or re-root the modal.';
      dockedWarnEl.style.display = 'block';
      return true;
    }
    if (dockedServerCacheStale) {
      dockedWarnEl.textContent = '\u26A0 Workflowy was edited since the last cache refresh; '
        + 'classification may be approximate \u2014 freeze + refresh the modal, or refresh the '
        + 'nodes cache for exact results.';
      dockedWarnEl.style.display = 'block';
      return true;
    }
    return false;
  }

  // Prepare the server-render strategy for the CURRENT docked root. Called on
  // root-set and on Refresh. Serializes the visible tree, measures it, and:
  //   • total <= threshold  -> ask the server for a SNAPSHOT (all rows),
  //     cache it (dockedServerRenderMode='snapshot'); row clicks are instant.
  //   • total >  threshold  -> mode='single'; each selection does one server
  //     round trip (handled in renderDockedMarkdownForSelection).
  //   • cold socket / null  -> mode='local'; the existing local twin renders.
  // Returns a Promise resolving when the strategy is established (so callers
  // can render the initial selection afterward). Best-effort + non-throwing.
  // @beacon[
  //   id=glimpse-md-dock@prepare-server-render,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Per-root-set/refresh: measure the visible tree and choose snapshot (pre-render all rows, cached) vs single (render-on-demand) vs local (cold-socket fallback); records cache_stale/root_matched for the warning bars.
  // ]
  async function prepareDockedServerRender(projectEl) {
    dockedServerRenderCache = null;
    dockedServerRenderMode = 'local';
    dockedServerCacheStale = false;
    dockedServerRootMatched = true;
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
      if (result && result.success && result.renders) {
        const cache = new Map();
        Object.keys(result.renders).forEach((uuid) => {
          const r = result.renders[uuid] || {};
          cache.set(uuid, { markdown: r.markdown || '', truncated: !!r.truncated });
        });
        dockedServerRenderCache = cache;
        dockedServerRenderMode = 'snapshot';
        dockedServerCacheStale = !!result.cache_stale;
        dockedServerRootMatched = result.root_matched !== false;
      } else {
        dockedServerRenderMode = 'local'; // cold socket / failure
      }
    } else {
      // Above threshold: render-on-demand per selection. We still do ONE
      // probe-less setup here (no all-rows render); the staleness/root signals
      // arrive with each single render. Stash the serialized tree so each
      // selection render can reuse it without re-walking the DOM.
      dockedServerRenderMode = 'single';
      dockedServerSingleTree = visibleTree;
      dockedServerSingleRootUuid = rootUuid;
    }
  }

  // @beacon[
  //   id=auto-beacon@__lambdao_1.renderDockedMarkdownForSelection-japs,
  //   role=__lambdao_1.renderDockedMarkdownForSelection,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function renderDockedMarkdownForSelection() {
    if (!dockedRenderEl) return;
    const row = dockedListRows[dockedSelectedIndex];
    if (!row) { dockedRenderEl.innerHTML = ''; setDockedRenderedSource(''); return; }

    // FROZEN: render from the in-memory snapshot taken at freeze time, never
    // from the live DOM (the row.el may now be stale/collapsed/detached).
    if (dockedFrozen && dockedFrozenRenderCache) {
      const snap = dockedFrozenRenderCache.get(row.uuid);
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

    if (!row.el) { dockedRenderEl.innerHTML = ''; setDockedRenderedSource(''); return; }
    const projectEl = row.el;
    const rawNote = extractNodeNote(projectEl) || '';

    // SERVER-RENDER (Dan, July 2026 — modal centralization). The Python
    // composer is the source of truth; the local collectVisibleMarkdownTree
    // twin below is now a cold-socket fallback only.
    //   • 'snapshot' (below threshold): the all-rows cache was pre-fetched at
    //     root-set/refresh; this row is an INSTANT cache lookup, no round trip.
    //   • 'single' (above threshold): fire ONE server render for this row's
    //     option-Y view; render it when it resolves. If it runs long, nudge
    //     the user to freeze. On null (cold socket) fall back to local.
    //   • 'local': cold socket / server unavailable → the local twin renders.
    if (dockedServerRenderMode === 'snapshot' && dockedServerRenderCache) {
      const snap = dockedServerRenderCache.get(row.uuid);
      if (snap && applyDockedServerMarkdown(snap.markdown, snap.truncated)) {
        return;
      }
      // Cache miss for this row (e.g. row added after the snapshot): fall
      // through to the local twin rather than render blank.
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
        // Mark which selection this render is for, so a stale reply (the user
        // clicked another row before this resolved) is ignored.
        const reqForIndex = dockedSelectedIndex;
        const t0 = Date.now();
        // Leave the current content in place (avoids a flash); the reply
        // updates it. A long render triggers the freeze nudge.
        requestMarkdownModalRender({
          rootUuid: dockedServerSingleRootUuid || (dockedRootUuid || ''),
          visibleTree,
          mode: 'single',
          focusLeaf: leafUuid,
        }).then((result) => {
          // Ignore if the selection moved on while we waited.
          if (dockedSelectedIndex !== reqForIndex) return;
          if (!result || result.success === false) {
            // Cold socket / server error → local fallback for this row.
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
          // Timer-driven nudge: if this on-demand render ran long, suggest
          // freezing (which serves subsequent clicks from memory, no round
          // trip) or lowering the Markdown preview char limit.
          const elapsed = Date.now() - t0;
          // Higher-priority warnings (root mismatch / cache stale) win; show
          // the perf nudge only when neither is owed.
          const higherPriorityWarning = applyDockedServerWarning();
          if (!higherPriorityWarning && elapsed > 1000 && !dockedFrozen && dockedWarnEl) {
            {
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
    // dockedServerRenderMode === 'local' (or a fall-through above): render via
    // the local twin.
    renderDockedSelectionLocal(projectEl, rawNote);
    return;
  }

  // Local (cold-socket fallback) render of the selected row via the JS twin
  // collectVisibleMarkdownTree. Extracted from renderDockedMarkdownForSelection
  // so the server-render path can fall back to it cleanly. This is the
  // @deprecated fallback-only path — the SERVER composer is the source of truth.
  function renderDockedSelectionLocal(projectEl, rawNote) {
    if (!dockedRenderEl) return;

    // UNIFIED RENDER (Dan, June 2026): regardless of whether the clicked node
    // N is an in-file Markdown heading, a Markdown FILE node, a MARKDOWN
    // sentinel, or a plain non-Markdown node, we render by RE-ROOTING at the
    // nearest controlling anchor A found by walking UP from N (file / sentinel
    // / modal root), then composing the anchor->N chain + N's subtree via the
    // single unified collectVisibleMarkdownTree walk with option-Y pruning.
    //
    // This replaces the previous split where in-file heading nodes used
    // collectVisibleMarkdownSection (native in-file levels + breadcrumb) and
    // everything else re-rooted at the click. The new behavior makes a node's
    // heading level a STABLE function of its position relative to its nearest
    // anchor, so marching the selection up/down never re-renders the same
    // content at a different level. The old in-file behavior is preserved as a
    // special case: when A is the enclosing Markdown file, the file rebases to
    // H1 and the heading path from the file root down to N is exactly the
    // contextual breadcrumb (now computed by the unified walk rather than by
    // the retired section helper).
    let html;
    const { anchorEl, focusPath } = findModalRenderAnchor(projectEl);
    const leafUuid = projectEl.getAttribute('projectid') || '';
    const tree = collectVisibleMarkdownTree(anchorEl || projectEl, focusPath, leafUuid);
    let composed = tree.text;
    if (composed && tree.truncated) {
      composed += '\n\n---\n\n*\u2026 preview truncated (exceeds '
        + getMdPreviewMaxChars().toLocaleString() + ' chars; raise the limit in the options page, or collapse subtrees to narrow it).*';
    }
    if (composed && composed.trim()) {
      html = composedMarkdownToHtml(composed);
      dockedRenderEl.innerHTML = html;
      dockedRenderEl.scrollTop = 0;
      // Keep the ribbon char-count label + Copy-MD source in sync on the LIVE
      // markdown path. Without this, the KB label stayed at its prior value
      // (0 KB right after Refresh) until a row click happened to route through
      // a branch that did call setDockedRenderedSource; the frozen branch
      // already does this, so the live branch must too.
      setDockedRenderedSource(composed);
      return;
    }
    // No renderable content beneath this node — fall back to the plain-note
    // display (so clicking a plain non-md node with no md content still shows
    // its own note).
    const astQualname = extractAstQualname(rawNote);
    const note = stripCartographerMetadataFromNote(rawNote);
    const titleText = astQualname || extractNodeName(projectEl) || '';
    const titleHtml = titleText
      ? `<div class="glimpse-md-preview-title"><strong>${escapeHtmlForPreview(titleText)}</strong></div>`
      : '';
    const bodyHtml = (note && note.trim())
      ? `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(note)}</pre>`
      : '';
    html = titleHtml + bodyHtml;
    dockedRenderEl.innerHTML = html;
    dockedRenderEl.scrollTop = 0;
    // Same fix for the plain-note fallback branch: record its source so the
    // char-count label and Copy MD reflect what's actually shown.
    setDockedRenderedSource([titleText, (note || '').trim()].filter(Boolean).join('\n\n'));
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
      // Climb to the modal root: above the docked root there is nothing we
      // render, so a following sibling above the root is irrelevant. Stop the
      // upward walk once we pass the docked root element.
      const rootEl = dockedRootUuid
        ? document.querySelector(`div[projectid="${dockedRootUuid}"]`)
        : null;
      while (node && node.getAttribute && node.getAttribute('projectid')) {
        // Is there a following div[projectid] sibling at THIS level?
        let sib = node.nextElementSibling;
        while (sib) {
          if (sib.matches && sib.matches('div[projectid]')) return true;
          // Some Workflowy builds wrap children such that the next node sits
          // inside the same .children container; nextElementSibling across
          // div[projectid] covers the common case. Keep scanning siblings.
          sib = sib.nextElementSibling;
        }
        // Stop climbing once we have processed the docked root itself: nothing
        // above the root is part of the rendered slice.
        if (rootEl && node === rootEl) break;
        // Climb to the enclosing parent node: up out of this .children
        // container to the owning div[projectid].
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  // ]
  function selectionProvablyComplete() {
    const row = dockedListRows[dockedSelectedIndex];
    if (!row) return false;
    if (dockedFrozen) {
      return frozenSubtreeHasFollowingNode(dockedSelectedIndex);
    }
    // Unfrozen: prefer the selected row's live element; fall back to the
    // docked root element.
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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
    if (truncated) {
      try {
        if (selectionProvablyComplete()) truncated = false;
      } catch (e) { /* keep truncated as-is on any error */ }
    }
    if (truncated) {
      dockedWarnEl.textContent = '\u26A0 Workflowy is not scrolled to the bottom — nodes below the '
        + 'viewport may be missing from this list (Workflowy virtualizes large outlines). '
        + 'Scroll to the bottom in Workflowy, then press \u21bb Refresh.';
      dockedWarnEl.style.display = 'block';
    } else {
      dockedWarnEl.style.display = 'none';
    }
  }

  // Re-walk the visible tree under the current docked root and rebuild the
  // list, preserving the selected UUID where possible.
  function refreshDockedMarkdownPanel() {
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
    const prevUuid = (dockedListRows[dockedSelectedIndex] || {}).uuid || null;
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
    let newIndex = 0;
    if (prevUuid) {
      const found = dockedListRows.findIndex(r => r.uuid === prevUuid);
      if (found >= 0) newIndex = found;
    }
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
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
  //   kind=ast,
  //   comment=Public entry for dock mode: ensures the panel, applies persisted width/split, and (re)roots the flat node list + rendered markdown at the focused Workflowy node; routed to from showMarkdownPreview when md_preview_docked is set,
  // ]
  function showDockedMarkdownPanel(projectEl) {
    if (!projectEl) return;
    const uuid = projectEl.getAttribute('projectid');
    if (!uuid) return;
    const panel = ensureDockedMarkdownPanel();
    applyDockWidth();
    applyDockListFraction();
    applyFreezeUi();
    panel.style.display = 'flex';
    // A node click that re-shows the panel also clears the persisted
    // visually-hidden flag (we are visibly showing it again) and syncs the
    // widget toggle to ON.
    persistMdPreviewSetting('md_preview_dock_hidden', false);
    setDockToggleLabel(true);
    // FROZEN: do not re-root or re-walk on outside node focus. The panel keeps
    // its captured snapshot until the user unfreezes. (This is the whole point
    // of freeze: collapse/scroll freely in Workflowy without disturbing it.)
    if (dockedFrozen) return;
    if (uuid !== dockedRootUuid) {
      dockedRootUuid = uuid;
      dockedListRows = buildFlatVisibleNodeList(projectEl);
      renderDockedList();
      updateDockedWarning(projectEl);
      // Establish the SERVER-RENDER strategy for this root (snapshot vs single
      // vs local) BEFORE rendering the initial selection, then render it once
      // the strategy is known. Best-effort: if prepare fails/cold-sockets it
      // leaves mode='local' and the initial render uses the local twin.
      setDockedSelection(0, false);
      prepareDockedServerRender(projectEl).then(() => {
        applyDockedServerWarning();
        renderDockedMarkdownForSelection();
      });
    }
  }

  function positionMarkdownPreview(popup, projectEl) {
    // Place the popup above or below the projectEl, whichever has more
    // vertical room in the viewport, and constrain its max-height to the
    // space available ON THE CHOSEN SIDE so a tall popup (e.g. a whole
    // multi-heading Markdown section) can never overflow that side and get
    // mis-clamped. Horizontally, align the popup's left edge with the
    // projectEl's left edge, clamped to the viewport.
    //
    // IMPORTANT (regression fix, v3.16.16): with whole-section rendering the
    // popup can be very tall. The previous code set max-height from the
    // LARGER of {above, below} but could still place the popup on the
    // SMALLER side; when placed above, top = rect.top - popupH - 8 went far
    // negative and got clamped to the viewport top, leaving the popup's body
    // visually offset far from the node. Fix: choose the side first, cap the
    // height to THAT side, re-measure, then place. The internal scrollbar
    // then lives inside the correctly-bounded popup.
    //
    // CRITICAL (regression fix, v3.16.17): anchor to the node's OWN name
    // row, NOT the whole div[projectid]. In Workflowy's DOM a div[projectid]
    // CONTAINS its .children subtree, so projectEl.getBoundingClientRect()
    // spans the entire expanded subtree — its .bottom is the bottom of the
    // last visible descendant, not the bottom of the node's one-line row.
    // Using that made the popup appear below ALL expanded descendants (and
    // also corrupted the above/below decision, since spaceBelow was computed
    // from the subtree bottom). The node's own row is :scope > .name; we
    // anchor to that. Fall back to projectEl only if .name is missing.
    const nameEl = projectEl.querySelector(':scope > .name') || projectEl;
    const rect = nameEl.getBoundingClientRect();
    const viewportH = window.innerHeight || document.documentElement.clientHeight;
    const viewportW = window.innerWidth || document.documentElement.clientWidth;
    const GAP = 8;        // gap between node and popup
    const MARGIN = 8;     // min gap from viewport edges
    const MIN_H = 120;    // floor so a tiny clamp doesn't collapse the popup
    const EDGE_PAD = 32;  // deliberately-VISIBLE breathing gap reserved on the
                          // FAR edge (away from the node) so a maxed-out popup
                          // clearly stops SHORT of the viewport edge. Without
                          // this, a tall popup's far edge sits flush against the
                          // screen edge and you can't tell it's bounded vs.
                          // rolling off-screen. EDGE_PAD > MARGIN on purpose:
                          // the near edge keeps its tight GAP to the node, the
                          // far edge gets an obvious gutter you can see.

    // ────────────────────────────────────────────────────────────────────
    // SINGLE-EDGE PIN + HARD VIEWPORT CLAMP (v3.16.21).
    //
    // Root cause of the v3.16.16–v3.16.20 "expands taller and taller as you
    // scroll" / "shoots off the bottom" bug (proven by DevTools diagnostic
    // 2026-05: NO transform/filter/contain ancestor exists, so position:fixed
    // WAS viewport-relative; the popup nonetheless showed top:-403 / bottom:-18
    // / height:1822 with maxHeight:1822 on a 1427px viewport):
    //
    //   1. BOTH-EDGE PIN. Each placement branch pinned one edge and set the
    //      other to 'auto', but the opposite-edge clear was not bulletproof
    //      across the repeated scroll-tick re-invocations of reposition().
    //      A fixed box with BOTH top and bottom set is stretched by the
    //      browser to satisfy both pins → unbounded vertical growth.
    //   2. UNCLAMPED max-height. spaceAbove/spaceBelow were derived from a
    //      raw getBoundingClientRect() that, once the anchor row scrolls
    //      partly/fully out of view, yields values far larger than the
    //      viewport (e.g. 1822 > 1427). max-height then failed to bound the
    //      box to the physically visible screen.
    //
    // Fix: (a) clamp the anchor's top/bottom INTO the viewport before
    // computing available space, so an off-screen anchor can never generate
    // an oversized space value; (b) HARD-cap every max-height at the visible
    // viewport height minus margins; (c) pin exactly ONE edge and force the
    // opposite edge to 'auto' UNCONDITIONALLY in both branches, leaving no
    // way for a stale pin to survive. No popup self-measurement is used for
    // vertical sizing. The scroll reposition handler is also removed (see
    // initializeMarkdownPreview) so a fixed popup is positioned once per
    // show and simply rides with the viewport.
    // ────────────────────────────────────────────────────────────────────
    // Absolute height ceiling: the visible viewport minus a tight MARGIN on
    // the NEAR side and the larger EDGE_PAD on the FAR side, so the popup can
    // never reach the far viewport edge — it always bottoms out EDGE_PAD short
    // of it, leaving a visible gutter.
    const VIEWPORT_CAP = Math.max(MIN_H, viewportH - MARGIN - EDGE_PAD);
    // Clamp the anchor row's edges into the visible viewport so a scrolled-
    // off-screen anchor cannot produce a gigantic space-above/space-below.
    const anchorTop = Math.min(Math.max(rect.top, MARGIN), viewportH - MARGIN);
    const anchorBottom = Math.min(Math.max(rect.bottom, MARGIN), viewportH - MARGIN);
    // Reserve EDGE_PAD (not the tight MARGIN) on the FAR edge when computing
    // available space, so a maxed-out popup leaves a clearly-visible gap from
    // the top/bottom viewport edge. The GAP to the node stays tight.
    let spaceAbove = anchorTop - GAP - EDGE_PAD;
    let spaceBelow = viewportH - anchorBottom - GAP - EDGE_PAD;
    const placeBelow = spaceBelow >= spaceAbove;

    // Reset BOTH vertical pins and any leftover height each call. Belt and
    // suspenders: the chosen branch sets exactly one pin; the other stays
    // 'auto'. This makes a both-edges-pinned (stretched) box impossible.
    popup.style.height = 'auto';
    popup.style.top = 'auto';
    popup.style.bottom = 'auto';

    if (placeBelow) {
      // Top edge just below the node; grow downward, capped to the space
      // between the node and the bottom viewport edge (never beyond it).
      popup.style.top = `${Math.round(anchorBottom + GAP)}px`;
      popup.style.maxHeight = `${Math.min(VIEWPORT_CAP, Math.max(MIN_H, Math.round(spaceBelow)))}px`;
    } else {
      // Bottom edge just above the node; anchor via `bottom` (viewport-
      // relative because position:fixed) with `top` left 'auto', so the box
      // grows UPWARD from just above the node, capped to the space above.
      popup.style.bottom = `${Math.round(viewportH - anchorTop + GAP)}px`;
      popup.style.maxHeight = `${Math.min(VIEWPORT_CAP, Math.max(MIN_H, Math.round(spaceAbove)))}px`;
    }

    // Horizontal sizing: apply the user-configurable popup width (from the
    // options page via extensionSettings.md_preview_width_px) every time we
    // position, so a live width change takes effect on the very next show
    // without rebuilding the element. The width is clamped to the viewport
    // minus margins so a wide setting can never exceed a small screen.
    const desiredW = (extensionSettings && Number.isFinite(Number(extensionSettings.md_preview_width_px)))
      ? Number(extensionSettings.md_preview_width_px)
      : 720;
    const maxViewportW = Math.max(280, viewportW - 2 * MARGIN);
    const appliedW = Math.min(desiredW, maxViewportW);
    // Set width as a fixed value (not just max-width) so the popup honors the
    // chosen width regardless of content; box-sizing:border-box keeps padding
    // and border inside this width.
    popup.style.width = `${Math.round(appliedW)}px`;
    popup.style.maxWidth = `${Math.round(maxViewportW)}px`;

    // Horizontal placement: align left edge with the node, clamp into the
    // viewport (re-measure width after the width assignment above).
    const popupW = popup.getBoundingClientRect().width;
    let left = rect.left;
    const maxLeft = viewportW - popupW - MARGIN;
    if (left > maxLeft) left = maxLeft;
    if (left < MARGIN) left = MARGIN;
    popup.style.left = `${Math.round(left)}px`;
    popup.style.right = 'auto';
  }

  function showMarkdownPreview(projectEl) {
    // FLOATING POPUP REMOVED (Dan, June 2026). The docked split-panel modal
    // fully replaces the legacy cursor-anchored floating popup, which was no
    // longer reachable in practice. showMarkdownPreview is now an
    // UNCONDITIONAL router into the docked panel: every node click/focus that
    // reaches here opens (or re-roots) the dock. The old popup code path below
    // (everything after this early return) is therefore DEAD and never runs;
    // the popup-only helpers ensureMarkdownPreviewPopup / positionMarkdown-
    // Preview and the in-file section walker collectVisibleMarkdownSection are
    // likewise unreachable. They are left in place (inert) to keep this change
    // small and reviewable; a later cleanup pass can delete the dead bytes.
    // hideMarkdownPreview is now a no-op stub (kept only so its remaining
    // callers don't break).
    if (!projectEl) {
      return;
    }
    showDockedMarkdownPanel(projectEl);
    return;
  }

  // eslint-disable-next-line no-unused-vars
  function __dead_showMarkdownPreview_legacy_popup(projectEl) {
    const uuid = projectEl.getAttribute('projectid');
    const rawNote = extractNodeNote(projectEl) || '';
    // Decide rendering mode from the RAW note (before stripping removes the
    // MD_PATH identity block). Markdown-mapped heading nodes render as
    // Markdown; everything else renders as plain prewrapped text.
    const renderAsMarkdown = noteLooksLikeMarkdownAstNode(rawNote);
    // Pull the title-region metadata up front (also from the RAW note):
    // the MD_PATH heading path for Markdown nodes, the AST qualname for
    // source-code nodes. These determine whether a metadata-only node
    // (heading with no body yet) still warrants a modal.
    const mdHeadingLines = renderAsMarkdown ? extractMdPathHeadingLines(rawNote) : [];
    const astQualname = renderAsMarkdown ? null : extractAstQualname(rawNote);
    // Strip Cartographer-generated metadata blocks (MD_PATH / AST_QUALNAME
    // / BEACON) so the preview shows just the human content. SPAN TEXT and
    // slurped comments/docstrings are preserved as content. Behavior is
    // intentionally identical to the server-side helper of the same name.
    const note = stripCartographerMetadataFromNote(rawNote);
    const hasBody = !!(note && note.trim());

    // FILE-NODE whole-file preview: a Cartographer MARKDOWN FILE node is
    // treated as the ROOT of a Markdown subtree. We render it with the SAME DOM
    // walk used for any other Markdown node (collectVisibleMarkdownSection
    // below) — i.e. it shows ONLY the currently-VISIBLE (expanded) descendant
    // headings/bodies, exactly as an in-file Markdown heading node does.
    // Expanding/collapsing children in Workflowy controls preview depth. The
    // file node's own note (the Path:/Root: header) contributes no
    // heading/body and is naturally skipped by the walk. No disk read, no
    // server round-trip.
    //
    // IMPORTANT: this descendant-walk is gated to MARKDOWN files ONLY. The
    // in-file preview logic only walks descendants for Markdown nodes (a
    // Python/JS/TS file node's AST children render as plain single-node text,
    // never as a walked subtree), so the file node must match that: a
    // non-Markdown file node (.py/.ts/.sql/...) must fall through to the normal
    // single-node render below, NOT do the Markdown descendant walk. We decide
    // "is this a Markdown file" from the file's Path: header value (or, as a
    // fallback, the visible node name) ending in .md / .markdown.
    const nodeNameForClassify = extractNodeName(projectEl) || '';
    const isFileNode = (typeof classifyF12Target === 'function')
      && classifyF12Target(nodeNameForClassify, rawNote) === 'file';
    let isMarkdownFileNode = false;
    if (isFileNode) {
      // Pull the Path: value from the note header (first Path:/Root: line).
      let pathValue = '';
      const noteLines = String(rawNote || '').split('\n');
      for (let i = 0; i < noteLines.length; i++) {
        const stripped = noteLines[i].trim();
        if (stripped.indexOf('Path:') === 0) { pathValue = stripped.slice('Path:'.length).trim(); break; }
        if (stripped.indexOf('Root:') === 0) { pathValue = stripped.slice('Root:'.length).trim(); break; }
      }
      pathValue = pathValue.replace(/^['"]|['"]$/g, '').toLowerCase();
      const nameLower = nodeNameForClassify.trim().toLowerCase();
      const looksMd = (s) => /\.(md|markdown)$/.test(s);
      isMarkdownFileNode = looksMd(pathValue) || looksMd(nameLower);
    }

    // A node is worth showing if it has body content OR a metadata title
    // (MD_PATH heading path or AST qualname). The latter case is important:
    // while arrowing down the tree, the eye expects the heading path / symbol
    // to keep evolving even before any content appears. Only genuinely empty
    // plain nodes (no body, no metadata) suppress the modal.
    // A file node is always worth showing: it acts as the root of a Markdown
    // subtree whose visible descendants are the content (even if the file node
    // itself has no body/metadata-title of its own).
    const hasMetadataTitle = mdHeadingLines.length > 0 || !!astQualname;
    if (!hasBody && !hasMetadataTitle && !isMarkdownFileNode) {
      hideMarkdownPreview();
      return;
    }

    const popup = ensureMarkdownPreviewPopup();

    // Build a TITLE region pinned at the top of the modal so that, while
    // arrowing node-to-node, the heading/symbol context never gets lost.
    // Three cases, by node ontology:
    //   1. Markdown node (MD_PATH present): reproduce the full heading path
    //      (# Top / ## Mid / ### Current) and render it as Markdown so the
    //      heading hierarchy appears at the top.
    //   2. Source-code node (AST_QUALNAME present, no MD_PATH): show the AST
    //      qualname as a single bold line.
    //   3. Plain node (no metadata): show the node's own name text as a
    //      single bold line.
    // A blank line always separates the title region from the body.
    let html;
    if (renderAsMarkdown || isMarkdownFileNode) {
      // Case 1: Markdown node OR Markdown file node. Render the WHOLE VISIBLE
      // SECTION as Markdown: the focused heading (with its full ancestor
      // breadcrumb shown once at the top) plus every VISIBLE descendant heading
      // + body, assembled by collectVisibleMarkdownSection() via a DOM walk.
      // Collapsed subtrees are absent from the DOM and therefore absent from
      // the preview — the user controls preview depth purely by
      // expanding/collapsing in Workflowy. Each heading appears exactly once at
      // its native level (no ancestor-path duplication on descendants).
      //
      // For a Markdown FILE node we pass includeRootHeadingPath=false: the file
      // node's own note is the Path:/Root: header (no MD_PATH breadcrumb), so
      // there is no ancestor heading path to emit. The walk simply starts with
      // the first visible descendant heading — making the file node behave
      // exactly like the root of its Markdown subtree.
      const includeRootHeadingPath = renderAsMarkdown && !isMarkdownFileNode;
      const section = collectVisibleMarkdownSection(projectEl, includeRootHeadingPath);
      let composed = section.text;
      if (!composed || !composed.trim()) {
        // Nothing visible to show. For a Markdown heading node, fall back to its
        // own heading-path breadcrumb. For a Markdown file node with no expanded
        // descendants, show the file name as a title so the modal still appears
        // (and hints that expanding children will reveal content).
        if (isMarkdownFileNode && !renderAsMarkdown) {
          composed = '# ' + (extractNodeName(projectEl) || 'File')
            + '\n\n*(expand this file\u2019s headings in Workflowy to preview them)*';
        } else {
          composed = mdHeadingLines.join('\n');
        }
      }
      if (section.truncated) {
        composed += '\n\n---\n\n*… preview truncated (section exceeds '
          + getMdPreviewMaxChars().toLocaleString() + ' chars; raise the limit in the options page, or collapse subtrees to narrow it).*';
      }
      try {
        if (typeof marked !== 'undefined' && marked && typeof marked.parse === 'function') {
          html = marked.parse(composed);
        } else {
          // Defensive fallback if marked failed to load for any reason.
          html = `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(composed)}</pre>`;
        }
      } catch (err) {
        console.error(`[GLIMPSE Cache v${GLIMPSE_VERSION}] marked.parse failed:`, err);
        html = `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(composed)}</pre>`;
      }
    } else {
      // Cases 2 & 3: non-Markdown node. Pick the title text — AST qualname
      // if this is a source-code node, otherwise the node's own name. Show
      // it as a bold line above the plain-text body (separated by a blank
      // line). When there is no body yet, show just the bold title so the
      // modal still appears as the eye tracks the evolving symbol path.
      const titleText = astQualname || extractNodeName(projectEl) || '';
      const titleHtml = titleText
        ? `<div class="glimpse-md-preview-title"><strong>${escapeHtmlForPreview(titleText)}</strong></div>`
        : '';
      // Non-Markdown node (source-code AST/BEACON, span code, or plain
      // Workflowy note): show the stripped note verbatim as prewrapped
      // text. Do NOT run it through marked — Python comments, code, and
      // arbitrary prose would be misinterpreted as Markdown syntax.
      const bodyHtml = hasBody
        ? `<pre class="glimpse-md-preview-plain">${escapeHtmlForPreview(note)}</pre>`
        : '';
      html = titleHtml + bodyHtml;
    }

    popup.innerHTML = html;
    popup.style.display = 'block';
    positionMarkdownPreview(popup, projectEl);
    mdPreviewLastNodeUuid = uuid;
  }

  // @beacon[
  //   id=glimpse-md-preview@selection-listener,
  //   role=markdown-preview-selection-listener,
  //   slice_labels=nexus--glimpse-extension,nexus--md-preview,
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

    // Reposition on window RESIZE only if the popup is open and the anchor
    // node is still in view.
    //
    // NOTE (v3.16.21): the `scroll` listener was REMOVED deliberately. The
    // popup is position:fixed, so it is viewport-relative and rides with the
    // viewport on scroll without any JS help. Re-running positionMarkdown-
    // Preview() on every scroll tick was actively harmful: it recomputed
    // pins from a scrolling anchor rect and was the mechanism by which the
    // box accumulated a stretched both-edges-pinned / oversized-max-height
    // state (see the root-cause comment in positionMarkdownPreview). With a
    // correctly-fixed popup, scrolling simply carries it along; if the user
    // scrolls the anchor far away, the popup stays put on screen until the
    // next click/arrow re-targets or Ctrl+F1 closes it — which Dan confirmed
    // is acceptable behavior. Resize still needs a reposition because the
    // viewport geometry (and thus the max-height cap) changes.
    function reposition() {
      // Docked panel: just re-apply width/list-fraction (its top/right/bottom
      // pins handle height automatically as the viewport changes).
      if (dockedPanelEl && dockedPanelEl.style.display !== 'none') {
        applyDockWidth();
        applyDockListFraction();
      }
      if (!mdPreviewPopupEl || mdPreviewPopupEl.style.display === 'none') return;
      if (!mdPreviewLastNodeUuid) return;
      const anchor = document.querySelector(`div[projectid="${mdPreviewLastNodeUuid}"]`);
      if (!anchor) {
        hideMarkdownPreview();
        return;
      }
      positionMarkdownPreview(mdPreviewPopupEl, anchor);
    }
    window.addEventListener('resize', reposition);
  }
  // @beacon-close[
  //   id=glimpse-md-preview@module,
  // ]

  // @beacon[
  //   id=glimpse-loading@standalone-dom-bootstrap,
  //   role=standalone client DOM-ready bootstrap,
  //   slice_labels=nexus--glimpse-extension,nexus-loading-flow,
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
