"""Resident archive-note elision: public reads and renders keep whole originals.

An archive note larger than ``ARCHIVE_NOTE_ELISION_BYTES`` is replaced in the
resident corpus by a display stub plus original-byte facts (only after the
original file is verified), so the resident store stays small while every
public read, search, sift and render still sees the complete original body.

These tests drive the real public registries (validation, operation boundary,
archive invoker and result finalizer) over one synthetic subtree archive whose
root is planted under a live Anchor Dock. A cheap fixture lowers the elision
threshold; the elided note carries multi-byte emoji so original UTF-8 byte
counts are distinguishable from character counts.

Covered here:
  * full / windowed / structured / size_only node.read and anchor.point.read
    return the complete original and load only the requested target;
  * a small archived note never calls the original reader (loaded=0);
  * node.search and anchor.search find a note-only word and never match the
    resident placeholder;
  * slice_group.sift and lightning_rod.render_search honour a NEGATIVE
    predicate over complete notes in BOTH tiers (a slim stub would wrongly be
    admitted);
  * glimpse.run (full and headings) carries the view-wide notice on an
    include_archives run with a LIVE root and no served fallback handle;
  * anchor.dock.peek reports exact original self/tree sizes without loading a
    body;
  * ArchiveStore.original_note_record / hydrated_view keep the elision facts
    with loaded=True and never publish a body back into the resident overlay.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from coherence_harness import make_boundary_capable

from workflowy_mcp import archive_store as archive_store_module
from workflowy_mcp import server
from workflowy_mcp.archive_context import archive_note_elision
from workflowy_mcp.archive_store import ArchiveStore, set_archive_store_for_tests
from workflowy_mcp.archive_texts import archive_elision_notice, archive_elision_stub
from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
from workflowy_mcp.mcp_api_registry import dispatch_operation
from workflowy_mcp.node_archive import build_archive_document, serialize_archive

SOURCE_CACHE = {"epoch_number": 1, "epoch_id": "e1", "adopted_sequence": 3}

LIVE_DOCK = "11111111-0000-0000-0000-000000000001"
LIVE_CHILD = "22222222-0000-0000-0000-000000000002"
ARCH_BIG = "ababab01-0000-0000-0000-00000000b001"
ARCH_CHILD = "cdcdcd02-0000-0000-0000-00000000b002"
ARCH_GRAND = "efefef03-0000-0000-0000-00000000b003"

AP_BIG = "BIGNOTE"
WORD = "ARCHNOTEWORD"
TAIL = "BIGTAILEND"
BANNER_HEAD = "⚠️⚠️⚠️ ARCHIVED NODE: NOT IN WORKFLOWY"
# The resident stub's own wording: never original text, never the notice line.
STUB_MARKER = "Archive note body elided"
STUB_SENTENCE = "load its original note temporarily"

ARCHIVE_NAME = "arch-elision.json"
EXPORTED_AT = "2026-10-01T12:00:00Z"
# Cheap fixture threshold; production stays at 1 MiB.
ELISION_THRESHOLD = 256

# 8 logical lines, ~900 UTF-8 bytes: elided at 256, but shorter than node.read's
# 400-line whole-note guard so a "full" read really shows every line. It carries
# emoji (bytes != characters) and the word "note" so the negative predicate
# below distinguishes a complete original from the stub.
BIG_NOTE = "\n".join(
    (
        "🧭 the big archived note begins with prose.",
        "second line carries filler " + "a" * 120,
        "third line holds the unique " + WORD + " token.",
        "fourth line carries filler " + "b" * 120,
        "fifth line carries filler " + "c" * 120,
        "sixth line carries filler " + "d" * 120,
        "seventh line carries filler " + "e" * 120,
        TAIL + " closes the original body.",
    )
)
NOTE_BYTES = len(BIG_NOTE.encode("utf-8"))

CHILD_NOTE = "small child body text"
GRAND_NOTE = "grandchild body text"
BIG_DECORATED_NAME = f"[ap:{AP_BIG}] 📦 Archived big root"


# ---------------------------------------------------------------------------
# Fixture: one elided archive (big root + small descendants) under a live Dock
# ---------------------------------------------------------------------------


def _nest(records):
    return WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy(
        list(records)
    )


def _rec(node_id, name="n", parent_id=None, priority=0, note="", **extra):
    record = {
        "id": node_id,
        "name": name,
        "note": note,
        "parent_id": parent_id,
        "priority": priority,
    }
    record.update(extra)
    return record


def _write_archive(tmp_path):
    document = build_archive_document(
        [
            _rec(
                ARCH_BIG,
                name=f"[ap:{AP_BIG}] Archived big root",
                parent_id=LIVE_DOCK,
                note=BIG_NOTE,
            ),
            _rec(
                ARCH_CHILD,
                name="Archived small child",
                parent_id=ARCH_BIG,
                note=CHILD_NOTE,
            ),
            _rec(
                ARCH_GRAND,
                name="Archived grandchild",
                parent_id=ARCH_CHILD,
                note=GRAND_NOTE,
            ),
        ],
        nest=_nest,
        node_id=ARCH_BIG,
        name=ARCHIVE_NAME,
        description=None,
        exported_at=EXPORTED_AT,
        source_cache=dict(SOURCE_CACHE),
    )
    (tmp_path / ARCHIVE_NAME).write_bytes(
        serialize_archive(document).encode("utf-8")
    )


@pytest.fixture()
def elision_env(tmp_path, monkeypatch):
    """One archive whose big root is elided and planted under LIVE_DOCK.

    ``get_node`` raises for every id: an archived read must never reach live
    Workflowy. No Workflowy tab is connected; the config readers are stubbed.
    """
    monkeypatch.setattr(
        archive_store_module, "ARCHIVE_NOTE_ELISION_BYTES", ELISION_THRESHOLD
    )
    _write_archive(tmp_path)
    store = ArchiveStore(folder_provider=lambda: str(tmp_path))
    set_archive_store_for_tests(store)

    live = [
        _rec(LIVE_DOCK, name="Live Dock #proj", note="the dock note"),
        _rec(LIVE_CHILD, name="Live child", parent_id=LIVE_DOCK, note="a live note"),
    ]
    client = object.__new__(server.WorkFlowyClient)

    async def _get_node(node_id, max_retries=1):
        raise AssertionError(
            f"get_node must never run for an archived id (got {node_id})"
        )

    client.get_node = _get_node
    make_boundary_capable(client, nodes=live)
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)
    monkeypatch.setattr(server, "get_ws_connection", lambda *a, **k: (None, None))

    async def _note_session_config(target_tab):
        return ["proj"], [], None, {"note_session_tags": ["proj"], "global_tags": []}

    async def _slice_group_config(target_tab):
        reply = {"note_session_tags": ["proj"], "global_tags": []}
        return [], None, {}, [], reply

    monkeypatch.setattr(server, "_resolve_note_session_config", _note_session_config)
    monkeypatch.setattr(server, "_resolve_slice_group_config", _slice_group_config)
    yield {
        "store": store,
        "client": client,
        "tmp_path": tmp_path,
        "archive_path": tmp_path / ARCHIVE_NAME,
    }
    set_archive_store_for_tests(None)


# ---------------------------------------------------------------------------
# Dispatch + small oracles (the public envelope, never a private handler)
# ---------------------------------------------------------------------------

_REGISTRIES = {
    "node": "NODE_REGISTRY",
    "anchor": "ANCHOR_REGISTRY",
    "slice_group": "SLICE_GROUP_REGISTRY",
    "glimpse": "GLIMPSE_REGISTRY",
    "lightning_rod": "LIGHTNING_ROD_REGISTRY",
}


def _run(env, verb, params):
    async def _body():
        return await dispatch_operation(
            getattr(server, _REGISTRIES[verb.split(".")[0]]),
            verb,
            params,
            error_logger=lambda _message: None,
            operation_boundary=server._mcp_operation_boundary,
            mutation_admission=server._mcp_mutation_admission,
            exception_mapper=server._mcp_exception_mapper,
            result_finalizer=server._mcp_operation_result_finalizer,
            operation_invoker=server._mcp_archive_operation_invoker,
        )

    async def _with_boundary():
        from workflowy_mcp.coherence.operation_cache import cache_operation_boundary

        async with cache_operation_boundary(env["client"], "t"):
            return await _body()

    return asyncio.run(_with_boundary())


def _ok(result):
    if isinstance(result, dict) and result.get("success") is False:
        pytest.fail(f"public request failed: {json.dumps(result, ensure_ascii=False)}")
    return result


def _prefix(result):
    """(banner, notice, rest) of a notice-bearing string result."""
    assert isinstance(result, str), type(result)
    banner, notice, rest = result.split("\n", 2)
    return banner, notice, rest


def _size_header(note: str) -> str:
    """node.read's size_only header, computed independently (the read contract)."""
    lines = note.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    byte_count = sum(len(line.encode("utf-8")) + 1 for line in lines)
    tokens = -(-byte_count // 3)
    return (
        f"[note: lines 1-{len(lines)} of {len(lines)} | "
        f"{len(lines)} lines, {byte_count} bytes, ~{tokens} tokens]"
    )


def _live_view(env):
    return env["client"]._cache_view_publisher.capture()


# ---------------------------------------------------------------------------
# Direct reads: full, windowed, structured, size_only, point read
# ---------------------------------------------------------------------------


def test_node_read_full_elided_note_returns_the_original_body(elision_env):
    result = _ok(
        _run(elision_env, "node.read", {"node_handle": f"[ap:{AP_BIG}]"})
    )
    banner, notice, rest = _prefix(result)
    assert banner.startswith(BANNER_HEAD)
    assert notice == archive_elision_notice(1, 1)
    assert rest.startswith(f"[name: not editable] {BIG_DECORATED_NAME}\n\n")
    assert rest.endswith(BIG_NOTE)  # every byte of the original, guard not fired
    assert WORD in result and TAIL in result
    assert STUB_MARKER not in result and STUB_SENTENCE not in result


def test_node_read_windowed_elided_note_reads_the_original_window(elision_env):
    lines = BIG_NOTE.splitlines()
    result = _ok(
        _run(
            elision_env,
            "node.read",
            {"node_handle": f"[ap:{AP_BIG}]", "offset": 2, "limit": 2},
        )
    )
    _banner, notice, body = _prefix(result)
    assert notice == archive_elision_notice(1, 1)
    assert body == "\n".join(lines[2:4])  # exactly the requested original lines
    assert STUB_MARKER not in result


def test_node_read_size_only_keeps_the_original_header(elision_env):
    result = _ok(
        _run(
            elision_env,
            "node.read",
            {"node_handle": f"[ap:{AP_BIG}]", "size_only": True},
        )
    )
    _banner, notice, rest = _prefix(result)
    assert notice == archive_elision_notice(1, 1)
    header = _size_header(BIG_NOTE)
    assert rest == f"[name: not editable] {BIG_DECORATED_NAME}\n\n{header}"
    # The header counts original bytes, never the tiny resident stub's.
    expected_bytes = sum(
        len(line.encode("utf-8")) + 1 for line in BIG_NOTE.splitlines()
    )
    assert f"{expected_bytes} bytes" in header
    assert expected_bytes == NOTE_BYTES + 1  # 8 line terminators, 7 separators
    assert NOTE_BYTES > len(BIG_NOTE)  # the emoji is counted as UTF-8 bytes
    assert WORD not in result  # size_only shows the header alone


def test_node_read_structured_elided_note_is_complete_with_the_notice_dict(elision_env):
    result = _ok(
        _run(
            elision_env,
            "node.read",
            {"node_handle": f"[ap:{AP_BIG}]", "as_raw_node": False},
        )
    )
    assert isinstance(result, dict)
    assert result["id"] == ARCH_BIG
    assert result["name"] == BIG_DECORATED_NAME
    assert result["note"] == BIG_NOTE  # the whole original, not the stub
    assert result["archive_elision"] == {
        "resident_elided_notes": 1,
        "temporarily_loaded_notes": 1,
        "line": archive_elision_notice(1, 1),
    }
    assert result["archive_warning"].startswith(BANNER_HEAD)
    assert result["archived"][0]["uuid"] == ARCH_BIG


def test_anchor_point_read_elided_note_body_is_complete(elision_env):
    result = _ok(
        _run(elision_env, "anchor.point.read", {"node_handle": f"[ap:{AP_BIG}]"})
    )
    _banner, notice, rest = _prefix(result)
    assert notice == archive_elision_notice(1, 1)
    # The metadata header names the decorated archived node; the body is the
    # numbered complete original (anchor.point.read numbers by default).
    assert rest.startswith(BIG_DECORATED_NAME)
    assert "self:" in rest.split("\n\n", 1)[0]
    assert f"8 | {TAIL} closes the original body." in rest
    assert WORD in result
    assert STUB_MARKER not in result and STUB_SENTENCE not in result


def test_small_archived_note_read_never_calls_the_original_reader(
    elision_env, monkeypatch
):
    """A small note in the same archive is served from the slim overlay: the
    original reader must not run, and the notice's loaded count stays 0."""

    def _boom(self, record):
        raise AssertionError(
            "a small resident archive note must not load the original file"
        )

    monkeypatch.setattr(ArchiveStore, "original_note_record", _boom)
    result = _ok(_run(elision_env, "node.read", {"node_handle": ARCH_CHILD}))
    banner, notice, rest = _prefix(result)
    assert banner.startswith(BANNER_HEAD)
    assert notice == archive_elision_notice(1, 0)  # resident elision, none loaded
    assert rest.startswith("[name: not editable] 📦 Archived small child\n\n")
    assert rest.endswith(CHILD_NOTE)
    assert STUB_MARKER not in result


# ---------------------------------------------------------------------------
# Grep searches: note-only words found, the placeholder never searchable
# ---------------------------------------------------------------------------


def test_node_search_finds_a_note_only_word_and_never_the_placeholder(elision_env):
    found = _ok(
        _run(
            elision_env,
            "node.search",
            {"root_handle": LIVE_DOCK, "query": WORD, "include_archives": True},
        )
    )
    assert isinstance(found, str)
    assert found.splitlines()[0] == archive_elision_notice(1, 1)
    assert WORD in found
    assert STUB_MARKER not in found

    # A direct (fallback) single-node search loads just its target too.
    direct = _ok(
        _run(
            elision_env,
            "node.search",
            {"node_handle": f"[ap:{AP_BIG}]", "query": WORD},
        )
    )
    assert WORD in direct

    placeholder = _ok(
        _run(
            elision_env,
            "node.search",
            {
                "root_handle": LIVE_DOCK,
                "query": STUB_SENTENCE,
                "include_archives": True,
            },
        )
    )
    assert "No matching note lines" in placeholder
    assert STUB_MARKER not in placeholder


def test_anchor_search_finds_a_note_only_word_and_never_the_placeholder(elision_env):
    found = _ok(
        _run(
            elision_env,
            "anchor.search",
            {"dock_handle": LIVE_DOCK, "query": WORD, "include_archives": True},
        )
    )
    assert isinstance(found, str)
    assert found.splitlines()[0] == archive_elision_notice(1, 1)
    assert WORD in found
    assert STUB_MARKER not in found

    placeholder = _ok(
        _run(
            elision_env,
            "anchor.search",
            {
                "dock_handle": LIVE_DOCK,
                "query": STUB_SENTENCE,
                "include_archives": True,
            },
        )
    )
    assert "No matching note lines" in placeholder
    assert STUB_MARKER not in placeholder


# ---------------------------------------------------------------------------
# sift / render_search: complete notes decide a NEGATIVE predicate, both tiers
# ---------------------------------------------------------------------------

# Positive: both live nodes also carry the word "note", so a slim stub (which
# says "note" and lacks ARCHNOTEWORD) would wrongly satisfy the negation.
NEGATIVE_QUERY = "note -" + WORD


def _assert_negative_miss(text):
    assert STUB_MARKER not in text and STUB_SENTENCE not in text
    assert "Archived big root" not in text  # the elided root is not admitted
    assert "Live child" in text  # the predicate really did select live content


@pytest.mark.parametrize("tier", ["context", "headings"])
def test_sift_negative_predicate_uses_the_complete_note(elision_env, tier):
    found = _ok(
        _run(
            elision_env,
            "slice_group.sift",
            {
                "lens": {"kind": "subtree", "root_handle": LIVE_DOCK},
                "query": WORD,
                "tier": tier,
                "include_archives": True,
            },
        )
    )
    assert isinstance(found, str)
    assert WORD in found or "Archived big root" in found
    assert STUB_MARKER not in found

    missed = _ok(
        _run(
            elision_env,
            "slice_group.sift",
            {
                "lens": {"kind": "subtree", "root_handle": LIVE_DOCK},
                "query": NEGATIVE_QUERY,
                "tier": tier,
                "include_archives": True,
            },
        )
    )
    assert isinstance(missed, str)
    _assert_negative_miss(missed)


@pytest.mark.parametrize("tier", ["context", "headings"])
def test_render_search_negative_predicate_uses_the_complete_note(elision_env, tier):
    found = _ok(
        _run(
            elision_env,
            "lightning_rod.render_search",
            {
                "root_handle": LIVE_DOCK,
                "query": WORD,
                "tier": tier,
                "include_archives": True,
            },
        )
    )
    assert isinstance(found, str)
    assert WORD in found or "Archived big root" in found
    assert STUB_MARKER not in found

    missed = _ok(
        _run(
            elision_env,
            "lightning_rod.render_search",
            {
                "root_handle": LIVE_DOCK,
                "query": NEGATIVE_QUERY,
                "tier": tier,
                "include_archives": True,
            },
        )
    )
    assert isinstance(missed, str)
    _assert_negative_miss(missed)


# ---------------------------------------------------------------------------
# Renders: the notice is view-wide, also with no served fallback handle
# ---------------------------------------------------------------------------


def test_glimpse_full_and_headings_render_notice_and_complete_body(elision_env):
    params = {
        "root_handle": LIVE_DOCK,
        "include_archives": True,
        "allow_anchor_dock": True,
    }
    full = _ok(_run(elision_env, "glimpse.run", params))
    assert isinstance(full, str)
    assert full.splitlines()[0] == archive_elision_notice(1, 1)
    assert "Archived big root" in full
    assert WORD in full  # the hydrated original reached the composer
    assert STUB_MARKER not in full and STUB_SENTENCE not in full

    headings = _ok(_run(elision_env, "glimpse.run", {**params, "headings_only": True}))
    assert isinstance(headings, str)
    assert headings.splitlines()[0] == archive_elision_notice(1, 1)
    assert "Archived big root" in headings
    assert WORD not in headings  # headings_only drops every note body
    assert STUB_MARKER not in headings

    structured = _ok(_run(elision_env, "glimpse.run", {**params, "as_markdown": False}))
    assert isinstance(structured, dict)
    assert structured["archive_elision"] == {
        "resident_elided_notes": 1,
        "temporarily_loaded_notes": 1,
        "line": archive_elision_notice(1, 1),
    }
    assert "archive_warning" not in structured  # no fallback handle was served
    tree = json.dumps(structured["preview_tree"], ensure_ascii=False)
    assert WORD in tree and TAIL in tree
    assert STUB_MARKER not in tree and STUB_SENTENCE not in tree


# ---------------------------------------------------------------------------
# Inventory: peek reports exact original sizes without loading any body
# ---------------------------------------------------------------------------


def test_peek_reports_original_sizes_without_loading_bodies(elision_env, monkeypatch):
    def _boom(self, path, expected_sha256):
        raise AssertionError("anchor.dock.peek must never load a resident archive body")

    monkeypatch.setattr(ArchiveStore, "_read_original_document", _boom)

    result = _ok(
        _run(
            elision_env,
            "anchor.dock.peek",
            {
                "dock_handle": LIVE_DOCK,
                "detail": "full",
                "recursive": True,
                "include_archives": True,
            },
        )
    )
    assert isinstance(result, dict)
    assert result["archive_elision"] == {
        "resident_elided_notes": 1,
        "temporarily_loaded_notes": 0,  # inventory never loads a body
        "line": archive_elision_notice(1, 0),
    }
    rows = {row["uuid"]: row for row in result["rows"]}
    big, child, grand = rows[ARCH_BIG], rows[ARCH_CHILD], rows[ARCH_GRAND]
    # self counts the ORIGINAL UTF-8 note bytes (name bytes + note_bytes)...
    assert big["self_bytes"] == len(big["name"].encode("utf-8")) + NOTE_BYTES
    # ...and a stub-sized count would be far smaller.
    stub_bytes = len(archive_elision_stub(NOTE_BYTES).encode("utf-8"))
    assert big["self_bytes"] > len(big["name"].encode("utf-8")) + stub_bytes
    # tree = self + the complete descendants' self bytes.
    assert big["subtree_bytes"] == sum(
        row["self_bytes"] for row in (big, child, grand)
    )
    assert big["child_count"] == 1 and big["descendant_count"] == 2
    assert child["self_bytes"] == len(child["name"].encode("utf-8")) + len(
        CHILD_NOTE.encode("utf-8")
    )

    # The resident overlay really is slim: the sizes came from facts, not text.
    overlay = elision_env["store"].overlay_for(_live_view(elision_env))
    assert overlay.by_id[ARCH_BIG]["note"] == archive_elision_stub(NOTE_BYTES)


# ---------------------------------------------------------------------------
# Store seam: restore one record, and the request-owned hydrated view
# ---------------------------------------------------------------------------


def test_original_note_record_restores_one_record_and_marks_loaded(elision_env):
    store = elision_env["store"]
    overlay = store.overlay_for(_live_view(elision_env))
    assert overlay.elided_ids == (ARCH_BIG,)
    slim = overlay.by_id[ARCH_BIG]
    facts = archive_note_elision(slim)
    assert facts is not None
    assert facts["note_bytes"] == NOTE_BYTES > len(BIG_NOTE)  # real UTF-8 bytes
    assert not facts.get("loaded")
    assert slim["note"] == archive_elision_stub(NOTE_BYTES)

    restored = store.original_note_record(slim)
    assert restored["note"] == BIG_NOTE
    loaded_facts = archive_note_elision(restored)
    assert loaded_facts["loaded"] is True
    assert loaded_facts["note_bytes"] == NOTE_BYTES
    # Already loaded: the second call is a no-op, never a second file read.
    assert store.original_note_record(restored) is restored
    # The resident record itself was never mutated.
    assert slim["note"] == archive_elision_stub(NOTE_BYTES)


def test_hydrated_view_is_request_owned_and_never_publishes_bodies(elision_env):
    store = elision_env["store"]
    overlay = store.overlay_for(_live_view(elision_env))
    hydrated = store.hydrated_view(overlay)

    big = hydrated.nodes_by_id[ARCH_BIG]
    assert big["note"] == BIG_NOTE
    assert archive_note_elision(big)["loaded"] is True
    assert hydrated.nodes_by_id[ARCH_CHILD]["note"] == CHILD_NOTE  # small untouched

    # The slim overlay/view is unchanged: no body was installed back.
    assert overlay.by_id[ARCH_BIG]["note"] == archive_elision_stub(NOTE_BYTES)
    assert overlay.augmented_view.nodes_by_id[ARCH_BIG]["note"] == (
        archive_elision_stub(NOTE_BYTES)
    )
    assert STUB_MARKER not in json.dumps(
        {"note": hydrated.nodes_by_id[ARCH_BIG]["note"]}, ensure_ascii=False
    )


def _replace_original_note(env, note):
    """Rewrite only a synthetic fixture, keeping its original-format hash valid."""
    from workflowy_mcp.node_archive import nodes_sha256, parse_archive

    path = env["archive_path"]
    document = parse_archive(path.read_bytes(), nest=_nest)
    next(record for record in document["nodes"] if record["id"] == ARCH_BIG)["note"] = note
    document["archive"]["nodes_sha256"] = nodes_sha256(document["nodes"])
    path.write_bytes(serialize_archive(document).encode("utf-8"))


def test_note_only_tag_membership_uses_the_original_before_selection(elision_env):
    tag = "elision-body-only"
    _replace_original_note(elision_env, BIG_NOTE + "\n#" + tag)
    result = _ok(_run(
        elision_env, "lightning_rod.render_tags",
        {"root_handle": LIVE_DOCK, "tags": [tag], "match_scope": "name_and_note",
         "include_archives": True},
    ))
    assert "Archived big root" in result
    assert WORD in result
    assert STUB_MARKER not in result


@pytest.mark.parametrize("verb", ["node.read", "node.search"])
def test_public_original_failure_is_not_an_empty_read_or_clean_search(elision_env, verb):
    import os

    store, path = elision_env["store"], elision_env["archive_path"]
    store.overlay_for(_live_view(elision_env))  # pin the original generation
    stat = path.stat()
    old_size = stat.st_size
    _replace_original_note(elision_env, BIG_NOTE.replace("a" * 120, "z" * 120))
    assert path.stat().st_size == old_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    params = (
        {"node_handle": f"[ap:{AP_BIG}]"} if verb == "node.read" else
        {"root_handle": LIVE_DOCK, "query": WORD, "include_archives": True}
    )
    result = _run(elision_env, verb, params)
    assert isinstance(result, dict) and result["success"] is False
    text = json.dumps(result, ensure_ascii=False)
    assert ARCHIVE_NAME in text
    assert "source file changed" in text
    assert "Elided note bodies were not read or searched" in text
    assert "No matching note lines" not in text


def test_elided_note_keeps_the_existing_guard_and_hidden_window(elision_env):
    note = "\n".join(f"line {number}" for number in range(1, 601))
    _replace_original_note(elision_env, note)
    result = _ok(_run(
        elision_env, "node.read",
        {"node_handle": f"[ap:{AP_BIG}]", "max_lines": 400},
    ))
    assert "200 lines not shown (301-500)" in result
    assert "line 300" in result and "line 501" in result
    assert "line 350" not in result
    window = _ok(_run(
        elision_env, "node.read",
        {"node_handle": f"[ap:{AP_BIG}]", "offset": 349, "limit": 2},
    ))
    assert _prefix(window)[2] == "line 350\nline 351"


@pytest.mark.parametrize("note", [None, ""])
def test_structured_read_preserves_unelided_null_and_empty_notes(elision_env, note):
    _replace_original_note(elision_env, note)
    result = _ok(_run(
        elision_env, "node.read",
        {"node_handle": f"[ap:{AP_BIG}]", "as_raw_node": False},
    ))
    assert result["note"] == note
    assert "archive_elision" not in result
