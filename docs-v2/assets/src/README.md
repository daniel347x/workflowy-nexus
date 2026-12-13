# How the pictures in docs-v2/assets are made

Every two-panel picture shows a real tool call and its real reply on the left, trimmed to fit, and on the right the matching Workflowy outline, Markdown file or Reader view. Nothing in them is invented: each node exists in Workflowy, in the example workspace "🌱 Pantry · example workspace" (`63a894eb`), and each reply is the one the call returned.

## What is here

| Path | What it is |
|---|---|
| `panel.html` | The one template: 1280 × 720 CSS pixels, shot at device scale 2 (2560 × 1440 PNG). Same size, fonts and caption strip for every picture. |
| `build_panels.py` | Writes one HTML page per picture from its input (Python 3, standard library only). Its docstring documents the input format. |
| `capture.sh` | Builds the pages, screenshots each with a headless browser, shrinks the PNGs and copies them into `docs-v2/assets/`. |
| `panels/<picture>.json` | One input per picture: the call as it ran, the trimmed reply, and what the right-hand panel shows. |
| `replies/` | The full, untrimmed replies the left panels were trimmed from. |
| `workflowy/` | `node.export` archives of the example nodes the outlines are drawn from (`todos-after-capture.json` and `todos-after-complete.json` were exported straight after those two calls, so each picture shows the list as it stood then). |
| `../examples/` | Markdown files written by the tools themselves (`output_file`), committed byte for byte. |

## Remaking the pictures

```bash
PANEL_BROWSER="chromium" bash docs-v2/assets/src/capture.sh                 # every picture
PANEL_BROWSER="chromium" bash docs-v2/assets/src/capture.sh hero-todo-peek  # one picture
```

`PANEL_BROWSER` is any Chrome or Chromium command that takes `--screenshot` (`chromium`, `google-chrome`, `chrome-headless-shell`, or a wrapper script); the script adds `--headless` and a throwaway profile. Optional: `PANEL_FONT_DIR` (a folder holding Segoe UI and Consolas, e.g. `C:/Windows/Fonts`, for the same look as the committed pictures), `PANEL_PYTHON` (a Python with Pillow, to shrink the PNGs: `PANEL_PYTHON="uv run --no-project --with pillow python"`), `PANEL_STAGE` and `PANEL_KEEP_STAGE=1` (keep the HTML pages for inspection). Nothing touches the network, a Workflowy session or the server.

To change what a picture shows, edit its `panels/<picture>.json` and run `capture.sh` again. To show a different state of Workflowy, export the nodes again with `node(verb='export', params={'node_handle': '63a894eb', 'output_file': '/abs/path/pantry.json'})` and point the panel's `right.source` at the new file.

## The right-hand panels, and swapping in real screenshots

A logged-in Workflowy page cannot be photographed by a headless browser without the owner's session, so the outline panels are **redrawn from the real nodes**: a plain Workflowy-like outline built from the `node.export` data (same names, notes, tags, nesting and completed state), never a screenshot. Their caption strip says so: *"Left: the real call and its real reply, trimmed. Right: the outline redrawn from the real Workflowy nodes (not a screenshot of Workflowy)."*

| Picture | Left: the call | Right | Right is drawn from |
|---|---|---|---|
| `hero-todo-peek.png` | `anchor.dock.peek` on 📋 To-dos (`ae999b30`) | outline, redrawn | `workflowy/todos.json` |
| `todo-capture.png` | `anchor.point.capture` of "Call the plumber about the kitchen tap" | outline, redrawn, new row highlighted | `workflowy/todos-after-capture.json` |
| `todo-complete.png` | `node.complete` on "Book the dentist for March" (`b2d80f08`) | outline, redrawn, completed row highlighted | `workflowy/todos-after-complete.json` |
| `subtree-read.png` | `glimpse.run` on 👥 Team (`ba9210cc`) | the same reply rendered by the extension's own `glimpse-md-render.js` and its stylesheet | `replies/glimpse-run-team.txt` |
| `tagged-view.png` | `glimpse.run` with `{'tags': ['offline'], 'root': '63a894eb'}` | outline, redrawn: the `#offline` rows and their parents | `workflowy/pantry.json` |
| `markdown-export.png` | `anchor.dock.render` of 📝 Meeting notes (`fd146557`) to a file | that file, rendered GitHub-style | `examples/meeting-notes.md` |
| `rod-search.png` | `lightning_rod.render_search` for `basement OR signal` | outline, redrawn: the four matching rows and their parents | `workflowy/pantry.json` |

To use your own screenshot instead of a redrawn outline: in Workflowy, zoom into the node the table names (expand it as the picture shows), take a screenshot, save it beside the inputs (for example `real/hero-todo-peek.png`), and change that panel's `right` to

```json
"right": {"kind": "image", "source": "real/hero-todo-peek.png"}
```

then run `capture.sh hero-todo-peek`. The caption changes to *"Right: a screenshot of the same nodes in Workflowy."* by itself.

## The calls, in the order they ran (2026-12-13)

The 📋 To-dos Dock (`ae999b30`, under 👥 Team) was built for these pictures with one `node.etch`, `anchor.dock.promote`, one `tag.batch`, and `node.complete` on its two finished items. Then: `anchor.point.capture` (picture 2), `node.complete` (picture 3), `tag(verb='add', params={'node_handle': '17bd32c1', 'tags': ['today']})` ("Buy coffee filters" gets `#today`), and `anchor.dock.peek` (picture 1), so the hero shows the finished list. The exports `examples/meeting-notes.md` and `examples/todo-list.md` are `anchor.dock.render` with `output_file`, on 📝 Meeting notes and on 📋 To-dos.
