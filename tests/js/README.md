# JavaScript tests (tests/js/)

The repo's dependency-free JavaScript harnesses live here:

- `test_dock_source_view.js` — docked Markdown Source-view + find-in-source.
- `test_lens_modal_parity.js` — LensSpec modal carrier/timeout parity.
- `test_carto_heartbeat_widget.js` — compact CARTO heartbeat triage and old-payload compatibility.

## Run

```
node tests/js/test_dock_source_view.js
node tests/js/test_lens_modal_parity.js
node tests/js/test_carto_heartbeat_widget.js
```

Exit code 0 = all pass, 1 = failure. **Zero dependencies** — no npm install, no
`package.json`, no framework. Plain Node (any reasonably recent version).

## Relationship to the Python suite

None, deliberately. pytest only collects `test_*.py`, so files here never
interfere with `tests/` Python runs, and this folder adds no step to the
day-to-day Python workflow. Run a JS harness manually when you touch the
client file it covers.

## The extraction idiom (how to add another harness)

The client (`glimpse-cache-client.js`) is one big main-world page script, not
a module, so it can't be `require`d. The harness instead:

1. reads the real client file bytes,
2. extracts each function under test **verbatim** (signature search + brace
   matching — see `extractFunction`),
3. evaluates it via `new Function`, injecting the handful of module-level
   locals the function reads as parameters,
4. asserts behavior against the exact shipped source.

A rename or signature change in the client fails **loudly** (extraction
throws), never silently. One file per feature area; keep harnesses
dependency-free.
