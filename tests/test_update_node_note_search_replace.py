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
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from workflowy_mcp import server  # noqa: E402


def _fake_node(name="Title", note=""):
    node = MagicMock()
    node.name = name
    node.note = note
    return node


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
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(
            server.update_node("some-uuid", name="New name", note_search="a", note_replace="b")
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(
            server.update_node("some-uuid", note="full note", note_search="a", note_replace="b")
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        asyncio.run(
            server.update_node("some-uuid", layout_mode="h1", note_search="a", note_replace="b")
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

    assert result is updated
    request = client.update_node.call_args[0][1]
    assert request.note == "bar and foo again"


def test_search_replace_no_match_is_noop(monkeypatch):
    current = _fake_node(note="hello world")
    client = MagicMock()
    client.get_node = AsyncMock(return_value=current)
    client.update_node = AsyncMock()
    _patch_boundary(monkeypatch, client)

    result = asyncio.run(server.update_node("uuid-1", note_search="absent", note_replace="x"))

    assert result is current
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
