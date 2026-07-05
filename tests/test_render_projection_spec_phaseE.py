"""Phase E audit lock: route the SERVER through RenderProjectionSpec.

Background
----------
Phase E of the cache-render-request refactor finishes what Phases A-D began on
the CLIENT: it routes the SERVER (server.py's cache-projected render origins)
through the ONE normalized ``RenderProjectionSpec`` object, instead of the
current scattered-locals + parallel ``_compose_render_scope`` hand-assembly.

The two-agent audit (GPT-5.5 + Claude Opus 4.8) verified, by grep + snippet,
that at the START of Phase E:

  * ``RenderProjectionSpec`` is NEVER imported or constructed in ``server.py``
    (it appears there only inside comments/docstrings).
  * ``normalize_from_glimpse_args`` / ``normalize_from_modal_frame`` /
    ``to_render_scope_fields`` are used ONLY by the class + its own tests --
    never by any server call site.

This module encodes that audit as a TRIPWIRE so the migration is self-
announcing:

  * ``test_e0_server_does_not_yet_construct_spec`` locks the honest STARTING
    state (a plain passing test). As Phase E progresses it will be inverted /
    removed with intent.
  * ``test_server_routes_through_render_projection_spec`` is the TARGET,
    marked ``xfail(strict=True)``. It fails-as-expected today; the moment E2
    wires the first server call site onto the object it will XPASS, which
    ``strict=True`` reports as a hard FAILURE -- loudly forcing the marker to
    be removed and the target locked in. (This is the "add an audit test
    asserting the server actually uses RenderProjectionSpec once E begins"
    step from the Phase E baton.)

All pure: no network, no cache, no I/O -- these read the server module's
source text and object graph only.
"""

import ast
import inspect
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC = os.path.join(_REPO_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import pytest  # noqa: E402

import workflowy_mcp.server as srv  # noqa: E402


def _server_source() -> str:
    """The full server.py source text (read once, from the imported module)."""
    return inspect.getsource(srv)


def _referenced_names(source: str) -> set[str]:
    """Every ast.Name / attribute-root identifier referenced as CODE.

    Parses the module and collects identifiers that appear in executable
    positions (Name nodes + the ``.attr`` chain roots), so a mention that
    lives ONLY inside a string literal or a ``#`` comment does NOT count as a
    real code reference. This is what lets the tripwire distinguish "the
    server actually constructs/uses the object" from "the server mentions the
    class name in a docstring".
    """
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            # capture ``X`` in ``X.attr`` / ``X.a.b`` (root of the chain)
            root = node
            while isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name):
                names.add(root.id)
    return names


# ---------------------------------------------------------------------------
# E0 -- lock the honest STARTING state (server not yet routed through the spec).
# This test PASSES today. When Phase E wires the server, invert/remove it
# deliberately (its failure then is the intended signal that the server now
# references the object as code).
# ---------------------------------------------------------------------------
def test_e0_server_does_not_yet_construct_spec():
    names = _referenced_names(_server_source())
    # The class name may appear in comments/docstrings (which ast ignores),
    # but must NOT yet appear as an executable reference.
    assert "RenderProjectionSpec" not in names, (
        "server.py now references RenderProjectionSpec as code -- Phase E has "
        "begun. Update the Phase E tripwire tests: flip "
        "test_server_routes_through_render_projection_spec off xfail and "
        "retire this E0 starting-state lock."
    )


# ---------------------------------------------------------------------------
# TARGET (Phase E goal) -- self-announcing tripwire.
#   * xfail(strict=True): FAILS-as-expected now (server not wired) => green run.
#   * The instant the server constructs/normalizes a RenderProjectionSpec, this
#     XPASSES, which strict mode turns into a hard FAILURE, forcing the marker
#     to be removed and the invariant locked in.
# ---------------------------------------------------------------------------
@pytest.mark.xfail(
    strict=True,
    reason=(
        "Phase E not yet implemented: server.py does not construct "
        "RenderProjectionSpec / call its normalizers. Remove this xfail when "
        "E2+ wires the server through the object."
    ),
)
def test_server_routes_through_render_projection_spec():
    source = _server_source()
    names = _referenced_names(source)
    # The object itself must be referenced as code (imported + used) ...
    assert "RenderProjectionSpec" in names
    # ... and at least one normalizer entry point must be invoked from the
    # server (the modal frame + glimpse-arg normalizers are the two doors).
    assert (
        "normalize_from_modal_frame" in source
        or "normalize_from_glimpse_args" in source
    )
