# Workflowy GLIMPSE Cache Extension

Chrome (MV3) extension that gives the NEXUS Workflowy MCP server a fast, DOM-level view of whatever you currently have expanded in Workflowy, renders any subtree, slice group or Anchor Dock as one Markdown document inside the Workflowy page, and adds the in-page keyboard gestures that make NEXUS/Cartographer work fluid.

This branch (`ui-bakeoff/fable`) carries **"The Rail"**, a new user interface for the extension. The capabilities and every agent-facing contract are unchanged; the chrome is new.

## What it adds to Workflowy

When this extension is installed and you have `https://workflowy.com` open in Chrome:

- **`workflowy_glimpse()` MCP tool** returns `_source: "websocket"`: the server reads the visible tree directly from your browser's DOM instead of fetching the entire vault over the API.
- **The rail**: a narrow vertical bar fixed at the page edge (right by default; configurable). Its connection dot shows the broker socket state; its icons open **the deck**, one panel holding a drawer beside **the Reader**.
  - **Reader**: the Markdown document for the node you click in Workflowy, a slice group, an Anchor Dock, a Lightning Rod search, or whatever an agent pushes (`push_to_modal`). The outline (one row per node) sits beside the document; Rendered | Source modes; find (Ctrl+F while the Reader has focus); Freeze, Refresh, Sync View; a View popover (sort, direction, headings-only, `since`, outline position, dock side); a Copy menu; Tags… for a multi-selection.
  - **Anchors**: your Anchor Docks as a tree with expand/collapse carets, a filter box, Favorites / Local / Descend toggles, a ⭐ toggle and copy-handle buttons per row. Click a Dock to open it in the Reader.
  - **Slices**: your slice groups as the nested tree their pipe-path names define. Apply opens a popover (1 = Apply, 2 = Apply + make this tab default, Copy search terms); an inline editor, export/import and syntax help live in the drawer menu.
  - **Rod**: the Lightning Rod (text or tag query, title or title+body, global or scoped to the frozen view), Gather tags, Dyn slice.
  - **Tabs**: this tab's alias (what agents pass as `target_tab`) and the Default-tab toggle; Saved Tabs export, import and Dock picker.
  - **Jobs**: live Cartographer jobs with per-job Cancel, Copy status and Clear history; Refresh cache and its 60 s Skip window; the Activity log (every status line the extension produces, newest first, copyable).
  - **Settings** (theme, outline position, dock side, the read-only global tags) and **Help** (the key cheat sheet and the F12 menu numbers).
- **Command palette** (Ctrl+Shift+K, rebindable): every command by name, including *Resolve a UUID path…*, which writes a node's full path into the Activity log. **Alt+N** (rebindable) toggles the deck.
- **F2 / F3**: copy the full ancestor path of the hovered node (with UUIDs at every level / only at the leaf) to the clipboard.
- **F8**: expand every visible `#nexus--*` subtree in place.
- **F9**: open the corresponding source file in Windsurf at the exact line for any Cartographer-mapped node.
- **Ctrl+F10**: toggle a marker tag on the hovered node.
- **Ctrl+F12**: the Cartographer menu for the hovered node: file/folder refresh (F12+1), fast tag-sync (F12+2), Markdown full regenerate (F12+3), plus the bulk operations the target class allows.
- **Ctrl+F1**: clear and close the Reader.

Bindings are customizable on the extension's Options page, which also holds the broker token, limits, F8 postfix words, note-session tags and the deck's appearance settings.

## Architecture

Three worlds, one seam.

- `background.js` is the MV3 service worker. It owns the one real WebSocket to the local NEXUS broker (`ws://localhost:8765`), registers each Workflowy tab as an endpoint (alias, default tab), and owns `chrome.storage` (settings, hotkeys, slice groups, the broker token).
- `content-bridge.js` runs in the isolated world and relays `window.postMessage` frames between the page and the service worker.
- The MAIN-world scripts run inside Workflowy's page, in manifest order: `hotkeys-shared.js` (the settings schema and hotkey actions, shared with the Options page), `marked.min.js`, KaTeX and `glimpse-md-render.js` (the Markdown renderer), `glimpse-ui.js` and `glimpse-ui-drawers.js` (the rail, the deck, the Reader chrome, the drawers, the palette, toasts and the cursor menus), then `glimpse-cache-client.js` (transport, the daemon's requests, the render pipeline, the DOM walker, the gestures).

The daemon composes every Markdown document; the page only paints it. Agents push into the Reader (`push_to_modal`, with `target_tab`), read back what it shows (`render_spec: 'modal'`, frozen DOM views included) and GLIMPSE the live DOM; none of that depends on the UI.

## Files

```
workflowy-glimpse-cache/
├── manifest.json             # MV3 manifest (service worker, content bridge, MAIN-world scripts, Options page)
├── background.js             # Service worker: the broker socket, endpoint registry, chrome.storage
├── content-bridge.js         # Isolated-world relay between the page and the service worker
├── hotkeys-shared.js         # Settings schema, hotkey actions, merge-and-clamp (shared with Options)
├── glimpse-md-render.js/.css # The Markdown renderer (also used by the Manager App's View pane)
├── glimpse-ui.js             # The Rail: theme, deck, rail, Reader chrome, popovers, palette, toasts, cursor menus
├── glimpse-ui-drawers.js     # The drawers: Anchors, Slices, Rod, Tabs, Jobs, Settings, Help
├── glimpse-ui.css            # One stylesheet for the deck (light and dark tokens)
├── glimpse-cache-client.js   # The client: WebSocket requests, render pipeline, DOM walker, gestures
├── options.html/.js/.css     # The Options page
├── marked.min.js, marked-katex-init.js, katex/, katex-overrides.css
├── README.md                 # This file
├── INSTALL.md                # Quick install guide
└── DEPLOYMENT.md             # Detailed troubleshooting
```

## Install

See `INSTALL.md` for the walkthrough. The short version: `chrome://extensions/` → Developer mode on → Load unpacked → point at this folder → paste the broker token on the Options page.

## Requirements

- Chrome 111+ (for MV3 `"world": "MAIN"` support; released February 2023, so essentially all current Chrome installs).
- The NEXUS daemon (`workflowy-nexus-mcp-tools`) running on this machine: its broker listens on `ws://localhost:8765`, and the Options page needs its token once (`%LOCALAPPDATA%\workflowy-mcp\broker_token`).

## Status

Working unpacked install path. Chrome Web Store publication is planned but not blocking; private demo and early-user testing happens via Load Unpacked from this folder.
