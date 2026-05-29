"""Verification harness for the JS/TS multi-line-signature node-splitting fix.

Two independent layers are checked:

  Option A (parser side, nexus_map_codebase.parse_js_ts_outline):
    A multi-line JS function signature (e.g. a destructured options object
    with one default per line) must produce ONE outline node whose `name`
    contains NO newline, and that node must have NO spurious per-line
    children.

  Option B (encoder side, WorkFlowyClientCore.encode_for_workflowy_api):
    Even if some upstream producer hands a newline-bearing string to the
    NAME field, the encoder must collapse it so the wire output contains
    NO newline (so Workflowy's create endpoint cannot split it into child
    nodes). The NOTE field must be left multi-line (unchanged).

Run from the repo root:
    python temp/verify_js_signature_newline_fix.py
"""

import os
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
SRC_ROOT = os.path.join(REPO_ROOT, "src")
if SRC_ROOT not in sys.path:
    sys.path.insert(0, SRC_ROOT)

import nexus_map_codebase as nx  # noqa: E402

# The exact problem function Dan observed splitting into 5 nodes, plus a
# multi-line class method for good measure.
JS_SOURCE = (
    "function expandSubtreeSafeById(id, {\n"
    "    maxDepth = 6,\n"
    "    maxNodes = 2000,\n"
    "    log = true,\n"
    "  } = {}) {\n"
    "  const x = 1;\n"
    "  return x;\n"
    "}\n"
    "\n"
    "class Widget {\n"
    "  resize(\n"
    "    width,\n"
    "    height,\n"
    "  ) {\n"
    "    return width * height;\n"
    "  }\n"
    "}\n"
)


def _iter(nodes):
    for n in nodes:
        yield n
        for c in (n.get("children") or []):
            yield from _iter([c])


def check_parser():
    fd, path = tempfile.mkstemp(suffix=".js")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        f.write(JS_SOURCE)
    try:
        outline = nx.parse_js_ts_outline(path)
    finally:
        os.remove(path)

    failures = []
    names = []
    for node in _iter(outline):
        name = node.get("name") or ""
        names.append(name)
        if "\n" in name:
            failures.append("NAME CONTAINS NEWLINE: " + repr(name))

    spurious_set = {
        "maxDepth = 6,", "maxNodes = 2000,", "log = true,", "} = {})",
        "width,", "height,", ") {",
    }
    spurious = [n for n in names if n.strip() in spurious_set]
    if spurious:
        failures.append("SPURIOUS PER-LINE CHILD NODES: " + repr(spurious))

    want = "expandSubtreeSafeById(id, { maxDepth = 6, maxNodes = 2000, log = true, } = {})"
    if not any(want in n for n in names):
        failures.append("EXPECTED COLLAPSED SIGNATURE NOT FOUND. Got: " + repr(names))

    return failures, names


def check_encoder():
    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore as C

    failures = []
    multiline_name = "function f(a,\n  b,\n  c)"

    for op in ("create", "update"):
        wire = C.encode_for_workflowy_api(multiline_name, "name", operation=op)
        if wire is None or "\n" in wire or "\r" in wire:
            failures.append("NAME[" + op + "] still contains newline: " + repr(wire))

    note_in = "line1\nline2\nline3"
    note_wire = C.encode_for_workflowy_api(note_in, "note", operation="create")
    if note_wire is None or "\n" not in note_wire:
        failures.append("NOTE lost its newlines (should be multi-line): " + repr(note_wire))

    return failures


def main():
    print("=" * 70)
    print("VERIFY: JS/TS multi-line signature node-splitting fix")
    print("=" * 70)

    p_fail, names = check_parser()
    print("")
    print("[Option A - parser] outline node names:")
    for n in names:
        print("  - " + repr(n))
    if p_fail:
        print("")
        print("[Option A] FAIL:")
        for f in p_fail:
            print("    " + f)
    else:
        print("")
        print("[Option A] PASS: single-line signature, no spurious children")

    e_fail = check_encoder()
    if e_fail:
        print("[Option B - encoder] FAIL:")
        for f in e_fail:
            print("    " + f)
    else:
        print("[Option B - encoder] PASS: NAME newline-free, NOTE multi-line preserved")

    ok = not p_fail and not e_fail
    print("")
    print("=" * 70)
    print("RESULT: " + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
    print("=" * 70)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
