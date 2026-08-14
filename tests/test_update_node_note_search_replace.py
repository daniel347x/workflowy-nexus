"""Tests for workflowy_update_node note_search/note_replace mode and
workflowy_get_node as_raw_note mode.

The decorated tool functions are plain callables in this codebase (the
FastMCP tool decorator returns the function unchanged), so tests invoke
server.update_node / server.get_node directly with a monkeypatched client,
handle resolver, and rate limiter.

server.py lives under src/workflowy_mcp/ and is therefore covered by the
editable install -- no reinstall is needed after editing it.
"""

import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from workflowy_mcp import server  # noqa: E402
from workflowy_mcp.models.node import WorkFlowyNode  # noqa: E402


def _fake_node(name="Title", note=""):
    """A real WorkFlowyNode so model_copy/model_dump behave genuinely."""
    return WorkFlowyNode(id="uuid-1", name=name, note=note)


def _redacted_dump(node):
    """The expected agent-facing dump: the node with its note body omitted."""
    return node.model_copy(update={"note": None}).model_dump()


def _patch_boundary(monkeypatch, client):
    """Neutralize the client, handle resolution, and rate limiter."""
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", None)

    async def _resolve(node_id, *, label, required=True):
        return node_id

    monkeypatch.setattr(server, "_resolve_mutator_node_id", _resolve)
    monkeypatch.setattr(server, "_resolve_generic_node_handle", _resolve)


# --- Argument validation (raises before any client interaction) ---


def test_search_replace_rejects_empty_search():
    with pytest.raises(ValueError, match="must not be empty"):
        asyncio.run(server.update_node("some-uuid", note_search="", note_replace="x"))


def test_search_replace_rejects_lone_note_replace():
    with pytest.raises(ValueError, match="requires note_search"):
        asyncio.run(server.update_node("some-uuid", note_replace="x"))


def test_search_replace_rejects_combination_with_other_fields():
    # note (wholesale replace conflicts with the computed note) and _completed
    # (deprecated here) REMAIN exclusive. name + layout_mode are now ALLOWED
    # alongside a search-and-replace (disjoint fields, same single update call).
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(
            server.update_node("some-uuid", note="full note", note_search="a", note_replace="b")
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(
            server.update_node("some-uuid", _completed=True, note_search="a", note_replace="b")
        )


# --- Search-and-replace behavior ---


def test_search_replace_first_occurrence_only(monkeypatch):
    current = _fake_node(note="foo and foo again")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(server.update_node("uuid-1", note_search="foo", note_replace="bar"))

    # The WRITE carries the full edited note; the RESPONSE redacts the note body.
    request = client.update_node.call_args[0][1]
    assert request.note == "bar and foo again"
    assert result is not updated  # a redacted COPY, never the client's object
    assert result.note is None  # note body omitted from the response
    assert result.name == updated.name  # other metadata preserved


def test_search_replace_no_match_is_noop(monkeypatch):
    current = _fake_node(note="hello world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    client.update_node = AsyncMock()
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(server.update_node("uuid-1", note_search="absent", note_replace="x"))

    # A no-op still returns a redacted copy of the current node (note omitted).
    assert result.note is None
    assert result.name == current.name
    assert result is not current
    client.update_node.assert_not_called()


def test_search_replace_matches_across_crlf_lf(monkeypatch):
    current = _fake_node(note="alpha\r\nbeta")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(server.update_node("uuid-1", note_search="alpha\nbeta", note_replace="gamma"))

    request = client.update_node.call_args[0][1]
    assert request.note == "gamma"


def test_search_replace_final_note_is_always_pure_lf(monkeypatch):
    """CRLF inside note_replace is canonicalized: the submitted note is pure LF."""
    current = _fake_node(note="start\r\nmiddle\r\nend")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node("uuid-1", note_search="middle", note_replace="new\r\nlines")
    )

    request = client.update_node.call_args[0][1]
    assert request.note == "start\nnew\nlines\nend"
    assert "\r" not in request.note


def test_search_replace_delete_default(monkeypatch):
    current = _fake_node(note="remove THIS part")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(server.update_node("uuid-1", note_search=" THIS"))

    request = client.update_node.call_args[0][1]
    assert request.note == "remove part"


def test_search_prefetch_reports_rate_limit(monkeypatch):
    """A RateLimitError escaping the prefetch GET is reported to the limiter."""

    class RateLimitError(Exception):
        pass

    err = RateLimitError("slow down")
    err.retry_after = 30

    client = MagicMock()
    client.get_node = AsyncMock(side_effect=err)
    limiter = MagicMock()
    limiter.acquire = AsyncMock()
    monkeypatch.setattr(server, "get_client", lambda: client)
    monkeypatch.setattr(server, "_rate_limiter", limiter)

    async def _resolve(node_id, *, label, required=True):
        return node_id

    monkeypatch.setattr(server, "_resolve_mutator_node_id", _resolve)

    with pytest.raises(RateLimitError):
        asyncio.run(server.update_node("uuid-1", note_search="a", note_replace="b"))

    limiter.on_rate_limit.assert_called_once_with(30)


# --- get_node as_raw_note ---


def test_get_node_as_raw_note(monkeypatch):
    node = _fake_node(name="My Title", note="line one\nline two")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=node)
    _patch_boundary(monkeypatch, client)

    out = asyncio.run(server.get_node("uuid-1", as_raw_note=True))

    assert out == "[name: not editable] My Title\n\nline one\nline two"


def test_get_node_as_raw_note_decodes_one_layer(monkeypatch):
    """as_raw_note returns semantic (GUI-visible) text: exactly one decode layer."""
    node = _fake_node(
        name="Title",
        note="Replace &lt;placeholder_name&gt; &amp; show &amp;lt;Hello&amp;gt; <code>a &amp;lt; b</code>",
    )
    client = MagicMock()
    client.get_node = AsyncMock(return_value=node)
    _patch_boundary(monkeypatch, client)

    out = asyncio.run(server.get_node("uuid-1", as_raw_note=True))

    assert out == (
        "[name: not editable] Title\n\n"
        "Replace <placeholder_name> & show &lt;Hello&gt; <code>a &lt; b</code>"
    )


def test_search_replace_semantic_round_trip_byte_identical(monkeypatch):
    """Untouched wire content is byte-identical after decode->splice->encode.

    Simulates the real pipeline: the server decodes the fetched wire-form note,
    splices in the semantic replacement, and the client encoder re-encodes. We
    apply the REAL encoder to the captured request.note to prove the final wire
    form differs from the original ONLY at the replacement site.
    """
    from workflowy_mcp.client.api_client_core import WorkFlowyClientCore

    wire_note = (
        "start &lt;tag&gt; <code>x &amp;lt; y</code> "
        "UNIQUE_TOKEN &amp;lt;Hello&amp;gt; end"
    )
    current = _fake_node(note=wire_note)
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node(
            "uuid-1", note_search="UNIQUE_TOKEN", note_replace="REPLACED & <done>"
        )
    )

    request = client.update_node.call_args[0][1]
    final_wire = WorkFlowyClientCore.encode_for_workflowy_api(
        request.note, "note", operation="update"
    )
    # Update-path ampersand rule (discovered via this test): the update
    # encoder encodes '&' -> '&amp;' ONLY when it begins an entity pattern
    # (so literal-entity text like '&lt;Hello&gt;' IS preserved
    # byte-identically), while a BARE '&' is left alone (renders identically
    # in the GUI). Untouched entity content is byte-identical.
    assert final_wire == (
        "start &lt;tag&gt; <code>x &amp;lt; y</code> "
        "REPLACED & &lt;done&gt; &amp;lt;Hello&amp;gt; end"
    )


def test_search_replace_unwraps_auto_links(monkeypatch):
    """Workflowy auto-link wrappers unwrap to the bare URL in the semantic domain.

    Wire form carries Workflowy's auto-link wrapper (<a href="URL">URL</a>);
    the semantic splice must see (and submit) the BARE URL. Workflowy re-wraps
    it server-side on write, so the link survives the round trip.
    """
    wire_note = (
        'see [search](<a href="https://example.com/q?a=1&b=2">'
        "https://example.com/q?a=1&amp;b=2</a>) UNIQUE_TOKEN done"
    )
    current = _fake_node(note=wire_note)
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node("uuid-1", note_search="UNIQUE_TOKEN", note_replace="REPLACED")
    )

    request = client.update_node.call_args[0][1]
    assert "<a href" not in request.note
    assert request.note == "see [search](https://example.com/q?a=1&b=2) REPLACED done"


def test_named_links_are_not_unwrapped(monkeypatch):
    """A named link (anchor text != href) must NOT be unwrapped (anchor text preserved)."""
    wire_note = 'see <a href="https://example.com">Example Label</a> UNIQUE_TOKEN done'
    current = _fake_node(note=wire_note)
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node("uuid-1", note_search="UNIQUE_TOKEN", note_replace="REPLACED")
    )

    request = client.update_node.call_args[0][1]
    assert '<a href="https://example.com">Example Label</a>' in request.note
    assert "REPLACED" in request.note


def test_encoded_anchor_source_not_unwrapped(monkeypatch):
    """Intentionally authored encoded HTML source (&lt;a href=...&gt;) is decoded
    to literal tags by html.unescape but is NOT unwrapped to a bare URL.

    The auto-link regex runs on the WIRE form where only literal <a href> tags
    match; entity-encoded source (&lt;a) is invisible to the regex and survives
    as a literal anchor tag after one-layer decoding.
    """
    wire = 'see &lt;a href="https://x"&gt;https://x&lt;/a&gt; UNIQUE_TOKEN done'
    current = _fake_node(note=wire)
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node("uuid-1", note_search="UNIQUE_TOKEN", note_replace="REPLACED")
    )

    request = client.update_node.call_args[0][1]
    assert '<a href="https://x">https://x</a>' in request.note
    assert "REPLACED" in request.note


def test_get_node_as_raw_note_preserves_encoded_anchor_source(monkeypatch):
    """as_raw_note decodes encoded HTML source to literal tags, NOT bare URLs."""
    node = _fake_node(
        name="Title",
        note='see &lt;a href="https://x"&gt;https://x&lt;/a&gt; end',
    )
    client = MagicMock()
    client.get_node = AsyncMock(return_value=node)
    _patch_boundary(monkeypatch, client)

    out = asyncio.run(server.get_node("uuid-1", as_raw_note=True))

    assert out == (
        "[name: not editable] Title\n\n"
        'see <a href="https://x">https://x</a> end'
    )


def test_get_node_as_raw_note_unwraps_autolink(monkeypatch):
    """as_raw_note shows the bare URL, not the <a href> wrapper."""
    node = _fake_node(
        name="Title",
        note=(
            'see [search](<a href="https://example.com/q?a=1&b=2">'
            "https://example.com/q?a=1&amp;b=2</a>) end"
        ),
    )
    client = MagicMock()
    client.get_node = AsyncMock(return_value=node)
    _patch_boundary(monkeypatch, client)

    out = asyncio.run(server.get_node("uuid-1", as_raw_note=True))

    assert out == (
        "[name: not editable] Title\n\n"
        "see [search](https://example.com/q?a=1&b=2) end"
    )


# --- Multi-edit (note_edits) argument validation ---


def _fake_node_with_dump(name="Title", note=""):
    """Alias kept for readability: multi-edit mode embeds node.model_dump() in
    the report, and a real WorkFlowyNode provides the genuine model_dump."""
    return _fake_node(name, note)


def test_note_edits_rejects_combination_with_single_form():
    with pytest.raises(ValueError, match="cannot be combined with note_search"):
        asyncio.run(
            server.update_node(
                "some-uuid",
                note_edits=[{"search": "a", "replace": "b"}],
                note_search="a",
                note_replace="b",
            )
        )


def test_note_edits_rejects_combination_with_other_fields():
    # note + _completed remain exclusive; name + layout_mode are now ALLOWED.
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(server.update_node("some-uuid", note="full note", note_edits=[{"search": "a"}]))
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(server.update_node("some-uuid", _completed=True, note_edits=[{"search": "a"}]))


def test_note_edits_rejects_empty_list():
    with pytest.raises(ValueError, match="non-empty list"):
        asyncio.run(server.update_node("some-uuid", note_edits=[]))


def test_note_edits_rejects_non_object_item():
    with pytest.raises(ValueError, match=r"note_edits\[0\] must be an object"):
        asyncio.run(server.update_node("some-uuid", note_edits=["oops"]))


def test_note_edits_rejects_empty_item_search():
    with pytest.raises(ValueError, match=r"note_edits\[1\]\.search must be a non-empty string"):
        asyncio.run(server.update_node("some-uuid", note_edits=[{"search": "a"}, {"search": ""}]))


def test_note_edits_rejects_malformed_json_string():
    with pytest.raises(ValueError, match="did not parse"):
        asyncio.run(server.update_node("some-uuid", note_edits="this is not json"))


# --- Multi-edit (note_edits) behavior ---


def test_note_edits_sequential_chained_edits(monkeypatch):
    """Each edit sees the evolving text left by the previous edits (a later
    edit CAN match text an earlier edit just inserted); a miss is a per-edit
    no-op; the whole batch is ONE live fetch + ONE write."""
    current = _fake_node_with_dump(note="foo and bar")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node(
            "uuid-1",
            note_edits=[
                {"search": "foo", "replace": "foobar"},
                {"search": "foobar", "replace": "BAZ"},  # matches text edit 1 inserted
                {"search": "absent", "replace": "x"},     # per-edit no-op
            ],
        )
    )

    client.get_node.assert_called_once()
    client.update_node.assert_called_once()
    request = client.update_node.call_args[0][1]
    assert request.note == "BAZ and bar"

    assert result["success"] is True
    assert result["no_op"] is False
    assert result["node"] == _redacted_dump(updated)  # note body omitted
    assert result["node"]["note"] is None
    assert result["node"]["no"] is None
    assert result["edits_applied"] == 2
    assert result["edits_noop"] == 1
    assert [row["matched"] for row in result["edits"]] == [True, True, False]
    assert result["edits"][2]["index"] == -1


def test_note_edits_all_miss_is_noop(monkeypatch):
    """Every edit missing -> NO API write; a structured no_op report."""
    current = _fake_node_with_dump(note="hello world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    client.update_node = AsyncMock()
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node(
            "uuid-1",
            note_edits=[{"search": "nope"}, {"search": "nada", "replace": "x"}],
        )
    )

    client.update_node.assert_not_called()
    assert result["success"] is True
    assert result["no_op"] is True
    assert result["node"] == _redacted_dump(current)  # note body omitted
    assert result["node"]["note"] is None
    assert result["edits_applied"] == 0
    assert result["edits_noop"] == 2
    assert [row["matched"] for row in result["edits"]] == [False, False]


def test_note_edits_replace_default_is_deletion(monkeypatch):
    """An omitted 'replace' means deletion (single-form parity)."""
    current = _fake_node_with_dump(note="aXb")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(server.update_node("uuid-1", note_edits=[{"search": "X"}]))

    request = client.update_node.call_args[0][1]
    assert request.note == "ab"
    assert result["edits"][0]["replace"] == ""


def test_note_edits_accepts_json_string(monkeypatch):
    """The stringified-JSON form (the ETCH `nodes` precedent) parses identically."""
    current = _fake_node_with_dump(note="foo baz")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    payload = json.dumps([{"search": "foo", "replace": "bar"}])
    result = asyncio.run(server.update_node("uuid-1", note_edits=payload))

    request = client.update_node.call_args[0][1]
    assert request.note == "bar baz"
    assert result["edits_applied"] == 1


def test_note_edits_crlf_normalized_per_item(monkeypatch):
    """Search matches across CRLF/LF, and CRLF inside a replace is canonicalized:
    the submitted note is pure LF."""
    current = _fake_node_with_dump(note="alpha\r\nbeta")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(
        server.update_node(
            "uuid-1",
            note_edits=[{"search": "alpha\nbeta", "replace": "one\r\ntwo"}],
        )
    )

    request = client.update_node.call_args[0][1]
    assert request.note == "one\ntwo"


def test_note_edits_first_occurrence_only_per_edit(monkeypatch):
    """Each edit replaces only the FIRST occurrence in the evolving text."""
    current = _fake_node_with_dump(note="foo and foo")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    asyncio.run(server.update_node("uuid-1", note_edits=[{"search": "foo", "replace": "bar"}]))

    request = client.update_node.call_args[0][1]
    assert request.note == "bar and foo"


# --- Combining search-and-replace with disjoint fields (name / layout_mode) ---


def test_search_replace_allows_name_combination(monkeypatch):
    """name + single edit in ONE call: the single update carries both fields."""
    current = _fake_node(note="foo and foo again")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node("uuid-1", name="New title", note_search="foo", note_replace="bar")
    )

    client.get_node.assert_called_once()
    client.update_node.assert_called_once()
    request = client.update_node.call_args[0][1]
    assert request.name == "New title"
    assert request.note == "bar and foo again"
    assert result is not updated  # redacted copy
    assert result.note is None


def test_search_replace_miss_still_writes_name(monkeypatch):
    """A search miss is a NOTE no-op, not a call no-op: with a name update
    also requested, the name write still happens and the note is untouched."""
    current = _fake_node(note="hello world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node("uuid-1", name="New title", note_search="absent", note_replace="x")
    )

    client.update_node.assert_called_once()
    request = client.update_node.call_args[0][1]
    assert request.name == "New title"
    assert request.note is None  # note untouched
    assert result is not updated  # redacted copy
    assert result.note is None


def test_note_edits_allows_name_and_layout_combination(monkeypatch):
    """name + layout_mode + multi-edit in ONE call: one update, one report."""
    current = _fake_node_with_dump(note="foo and bar")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node(
            "uuid-1",
            name="New title",
            layout_mode="h1",
            note_edits=[{"search": "foo", "replace": "baz"}, {"search": "absent"}],
        )
    )

    client.get_node.assert_called_once()
    client.update_node.assert_called_once()
    request = client.update_node.call_args[0][1]
    assert request.name == "New title"
    assert request.layoutMode == "h1"
    assert request.note == "baz and bar"
    assert result["no_op"] is False
    assert result["edits_applied"] == 1
    assert result["edits_noop"] == 1


def test_note_edits_all_miss_with_name_still_writes(monkeypatch):
    """All edits miss but a name update was requested: the name write happens
    (note untouched) and the report is honest -- no_op False, edits_applied 0."""
    current = _fake_node_with_dump(note="hello world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node_with_dump()
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node(
            "uuid-1",
            name="New title",
            note_edits=[{"search": "nope"}, {"search": "nada", "replace": "x"}],
        )
    )

    client.update_node.assert_called_once()
    request = client.update_node.call_args[0][1]
    assert request.name == "New title"
    assert request.note is None
    assert result["success"] is True
    assert result["no_op"] is False  # a write DID happen (the name)
    assert result["edits_applied"] == 0
    assert result["edits_noop"] == 2
    assert result["node"] == _redacted_dump(updated)  # note body omitted


def test_response_redacts_note_but_not_the_write(monkeypatch):
    """The agent-facing response omits the note body (note/no both None), the
    submitted write carries the full edited note, and the client's node object
    is never mutated in place."""
    current = _fake_node(note="hello UNIQUE world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    updated = _fake_node(note="hello REPLACED world")
    client.update_node = AsyncMock(return_value=updated)
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(
        server.update_node("uuid-1", note_search="UNIQUE", note_replace="REPLACED")
    )

    # The WRITE still carries the full edited note (redaction is response-only).
    request = client.update_node.call_args[0][1]
    assert request.note == "hello REPLACED world"
    # The RESPONSE redacts the note body but preserves other metadata.
    assert result.note is None
    assert result.name == updated.name
    assert result.id == updated.id
    # The client's node object was NOT mutated in place (a copy was redacted).
    assert updated.note == "hello REPLACED world"
