"""Linux-only completion tests for the D1 notice scope in the §4.5 invoker.

These tests drive the REAL ``server._mcp_archive_operation_invoker`` with the
same real archive document, operation boundary and production diagnostic
policy used by ``test_archive_dispatch_invoker.py``.  They add no production
behaviour: an identified D1 notice is enqueued through the public
``defer_archive_notice`` entry point (exactly what the fallback gate calls),
and an unrelated warning goes through ``record_event`` immediately.

The frozen ``78d06e54`` fallback branch had no notice scope.  Its body is
reproduced ONCE below as a deliberately independent executable oracle
(``_frozen_baseline_fallback``); ``test_frozen_baseline_results_and_effects``
runs every gated scenario through the current invoker and that oracle and
compares the selected result objects, handler/context effects and the
handle-correction drain.  The D1 tests then pin the one intended difference:
a quiet DEBUG decision only after a confirmed archive-served success.

Would-fail-before note: every fallback D1 test asserts *inside the first
handler attempt* that the notice has not been emitted yet.  With the frozen
78d06e54 invoker (no scope) ``defer_archive_notice`` emits immediately, so
that assertion fails there by design; the result/effect assertions are
baseline-preserving and stay green under baseline substitution.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from coherence_harness import make_boundary_capable

from workflowy_mcp import diagnostic_policy as policy
from workflowy_mcp import server
from workflowy_mcp.archive_context import (
    ARCHIVE_MODE_FALLBACK,
    ARCHIVE_MODE_INCLUDE,
    ArchiveServed,
    current_archive_context,
)
from workflowy_mcp.archive_store import (
    ArchiveStore,
    set_archive_store_for_tests,
)
from workflowy_mcp.client.api_client_etch import WorkFlowyClientEtch
from workflowy_mcp.client.api_client_nexus import WorkFlowyClientNexus
from workflowy_mcp.coherence.operation_cache import (
    cache_operation_boundary,
    current_operation_cache,
)
from workflowy_mcp.handle_corrections import (
    drain_handle_corrections,
    record_handle_correction,
    reset_handle_corrections,
)
from workflowy_mcp.mcp_api_registry import OperationSpec
from workflowy_mcp.node_archive import build_archive_document, serialize_archive

SOURCE_CACHE = {"epoch_number": 1, "epoch_id": "e1", "adopted_sequence": 3}

D1_SOURCE = "client.export"
D1_TEMPLATE = "archive.notice"
UNRELATED_SOURCE = "client.unrelated"
UNRELATED_TEMPLATE = "unrelated.warning"

_STALE_CORRECTION = {
    "supplied": "x",
    "resolved_uuid": "L1",
    "name": "stale",
    "short": "x",
}


# ---------------------------------------------------------------------------
# Real archive fixture and invoker harness (same shapes as the U1 test file)
# ---------------------------------------------------------------------------


def _nest(records):
    return WorkFlowyClientEtch.__new__(WorkFlowyClientEtch)._build_hierarchy(
        list(records)
    )


def _rec(node_id, name="n", parent_id=None, priority=0, **extra):
    record = {
        "id": node_id,
        "name": name,
        "note": "",
        "parent_id": parent_id,
        "priority": priority,
    }
    record.update(extra)
    return record


def _archive_store(tmp_path):
    document = build_archive_document(
        [_rec("AR", name="archived root")],
        nest=_nest,
        node_id="AR",
        name="archived root",
        description=None,
        exported_at="2026-10-01T12:00:00Z",
        source_cache=dict(SOURCE_CACHE),
    )
    (tmp_path / "a.json").write_bytes(serialize_archive(document).encode("utf-8"))
    return ArchiveStore(folder_provider=lambda: str(tmp_path))


def _empty_store():
    return ArchiveStore(folder_provider=lambda: "/nonexistent-u02-leg9")


def _live_client():
    return make_boundary_capable(
        object.__new__(WorkFlowyClientNexus),
        nodes=[_rec("L1", name="live one")],
    )


def _spec(name, handler):
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    return OperationSpec(
        family="node",
        verb=name,
        summary=f"probe {name}",
        side_effects=("pure_read",),
        async_mode="never",
        params_schema=schema,
        returns={"type": "object"},
        examples=(),
        related=(),
        handler=handler,
        cache_backed=True,
    )


async def _invoke(handler, client, *, params=None, name="probeop"):
    """One real invoker call inside a real operation boundary."""
    normalized = {} if params is None else params
    spec = _spec(name, handler)
    async with cache_operation_boundary(client, "probe"):
        return await server._mcp_archive_operation_invoker(
            spec, normalized, lambda: handler(normalized)
        )


async def _invoke_and_drain(handler, client, *, params=None, name="probeop"):
    """The invoker call plus the in-task handle-correction drain."""
    normalized = {} if params is None else params
    spec = _spec(name, handler)
    async with cache_operation_boundary(client, "probe"):
        outcome = await server._mcp_archive_operation_invoker(
            spec, normalized, lambda: handler(normalized)
        )
    return outcome, drain_handle_corrections()


def _served_entry():
    return ArchiveServed(
        handle="AR",
        uuid="AR",
        archive_file="a.json",
        archive_name="archived root",
        exported_at="2026-10-01T12:00:00Z",
        archive_root="AR",
    )


# ---------------------------------------------------------------------------
# Sink capture and state isolation
# ---------------------------------------------------------------------------

_RECORDS: list = []


def _sink(record):
    _RECORDS.append(record)


@pytest.fixture(autouse=True)
def _isolated_policy(monkeypatch):
    """Deterministic sink/counters/debug choice without a global bind conflict."""

    monkeypatch.setattr(policy, "_sink", _sink)
    monkeypatch.setattr(policy, "_counts", {})
    monkeypatch.setattr(policy, "_debug_enabled", False)
    monkeypatch.setattr(server, "_ARCHIVE_FALLBACK_ENABLED", True)
    _RECORDS.clear()
    reset_handle_corrections()
    yield
    _RECORDS.clear()
    reset_handle_corrections()
    set_archive_store_for_tests(None)


@pytest.fixture
def visible_store(tmp_path):
    store = _archive_store(tmp_path)
    set_archive_store_for_tests(store)
    yield store
    set_archive_store_for_tests(None)


def _records(source_id=None):
    if source_id is None:
        return list(_RECORDS)
    return [record for record in _RECORDS if record.source_id == source_id]


def _d1_records():
    return _records(D1_SOURCE)


def _d1_row():
    return policy.output_snapshot()["sources"][D1_SOURCE][D1_TEMPLATE]


def _defer_d1(message="D1 cache miss"):
    policy.defer_archive_notice(
        message,
        source_id=D1_SOURCE,
        template_id=D1_TEMPLATE,
    )


def _unrelated_warning():
    policy.record_event(
        "unrelated warning",
        source_id=UNRELATED_SOURCE,
        template_id=UNRELATED_TEMPLATE,
        severity="WARNING",
    )
    # The unrelated warning must never wait for the D1 outcome.
    assert [record.message for record in _records(UNRELATED_SOURCE)] == [
        "unrelated warning"
    ]


# ---------------------------------------------------------------------------
# Frozen baseline oracle (78d06e54 fallback branch, test-only)
# ---------------------------------------------------------------------------


async def _frozen_baseline_fallback(spec, invoke):
    """The §4.5 fallback branch exactly as frozen at 78d06e54.

    Copied from ``git show 78d06e54:src/workflowy_mcp/server.py`` with the
    ``reason`` the classifier supplied (``None``) and no D1 notice scope.
    This is an independent test oracle, never imported by production code.
    """

    from workflowy_mcp.archive_context import (
        ArchiveOperationContext,
        ArchiveOperationState,
    )
    from workflowy_mcp.archive_store import get_archive_store
    from workflowy_mcp.cache_index import index_facts_async
    from workflowy_mcp.coherence.operation_cache import (
        archive_operation_scope,
    )
    from workflowy_mcp.handle_corrections import reset_handle_corrections

    state = ArchiveOperationState()
    context = ArchiveOperationContext(
        mode=ARCHIVE_MODE_FALLBACK,
        reason=None,
        overlay=None,
        state=state,
        operation=spec.canonical_name,
    )
    first_outcome = None
    first_error = None
    try:
        with archive_operation_scope(context):
            first_outcome = await invoke()
    except Exception as exc:  # noqa: BLE001 - frozen order: the gate decides first
        first_error = exc
    if not state.rerun_requested:
        if first_error is not None:
            raise first_error
        return first_outcome
    snapshot = current_operation_cache()
    overlay = get_archive_store().overlay_for(snapshot.view)
    if overlay is None:
        if first_error is not None:
            raise first_error
        return first_outcome
    reset_handle_corrections()
    rerun_context = ArchiveOperationContext(
        mode=ARCHIVE_MODE_INCLUDE,
        reason="automatic",
        overlay=overlay,
        state=ArchiveOperationState(),
        operation=spec.canonical_name,
    )
    augmented = overlay.augmented_view
    await index_facts_async(augmented, "archive")
    with archive_operation_scope(rerun_context, view=augmented):
        return await invoke()


class _Scenario:
    """One gated §4.5 scenario, played by the current invoker or the oracle."""

    def __init__(
        self,
        *,
        store_visible,
        first_raises=False,
        request_rerun=False,
        rerun_served=False,
        rerun_raises=False,
        second_value=None,
        defer_notice=False,
    ):
        self.store_visible = store_visible
        self.first_raises = first_raises
        self.request_rerun = request_rerun
        self.rerun_served = rerun_served
        self.rerun_raises = rerun_raises
        self.defer_notice = defer_notice
        self.first_value = {"success": True, "attempt": "first"}
        self.second_value = (
            {"success": True, "attempt": "second"}
            if second_value is None
            else second_value
        )
        self.first_error = RuntimeError("first attempt raised")
        self.rerun_error = RuntimeError("rerun raised")
        self.trace = []

    def handler(self):
        async def handler(params):
            context = current_archive_context()
            self.trace.append(
                (
                    context.mode,
                    context.reason,
                    len(context.state.served),
                    context.state.rerun_requested,
                )
            )
            if len(self.trace) == 1:
                if self.defer_notice:
                    _defer_d1("scenario D1 cache miss")
                record_handle_correction(**_STALE_CORRECTION)
                if self.request_rerun:
                    context.state.request_rerun()
                if self.first_raises:
                    raise self.first_error
                return self.first_value
            if self.rerun_served:
                context.state.record_served(_served_entry())
            if self.rerun_raises:
                raise self.rerun_error
            return self.second_value

        return handler

    def expected_tag(self):
        if self.request_rerun and not self.store_visible:
            return "first_error" if self.first_raises else "first"
        if self.request_rerun:
            return "second_error" if self.rerun_raises else "second"
        return "first_error" if self.first_raises else "first"


def _tag_outcome(scenario, *, value=None, error=None):
    if error is not None:
        if error is scenario.rerun_error:
            return "second_error"
        if error is scenario.first_error:
            return "first_error"
        return f"other:{type(error).__name__}"
    if value is scenario.second_value:
        return "second"
    if value is scenario.first_value:
        return "first"
    return "other"


def _play(scenario, *, oracle):
    handler = scenario.handler()
    spec = _spec("probeop", handler)
    drained: list = []

    async def run():
        async with cache_operation_boundary(_live_client(), "probe"):
            try:
                if oracle:
                    value = await _frozen_baseline_fallback(spec, lambda: handler({}))
                else:
                    value = await server._mcp_archive_operation_invoker(
                        spec, {}, lambda: handler({})
                    )
            except BaseException as error:  # noqa: BLE001 - compare every outcome
                drained.append(drain_handle_corrections())
                return _tag_outcome(scenario, error=error), list(scenario.trace)
            drained.append(drain_handle_corrections())
            return _tag_outcome(scenario, value=value), list(scenario.trace)

    tag, trace = asyncio.run(run())
    return tag, trace, drained[0]


_SCENARIOS = [
    (
        "served_success",
        dict(store_visible=True, request_rerun=True, rerun_served=True),
    ),
    (
        "served_success_with_d1_notice",
        dict(
            store_visible=True,
            request_rerun=True,
            rerun_served=True,
            defer_notice=True,
        ),
    ),
    (
        "served_success_after_first_error",
        dict(
            store_visible=True,
            first_raises=True,
            request_rerun=True,
            rerun_served=True,
            defer_notice=True,
        ),
    ),
    ("no_rerun", dict(store_visible=True)),
    (
        "overlay_vanished",
        dict(store_visible=False, request_rerun=True),
    ),
    (
        "unresolved_rerun",
        dict(store_visible=True, request_rerun=True),
    ),
    (
        "served_failure",
        dict(
            store_visible=True,
            request_rerun=True,
            rerun_served=True,
            second_value={"success": False},
        ),
    ),
    (
        "raised_rerun",
        dict(
            store_visible=True,
            request_rerun=True,
            rerun_served=True,
            rerun_raises=True,
        ),
    ),
    ("first_error", dict(store_visible=True, first_raises=True)),
    (
        "first_error_after_request",
        dict(store_visible=False, first_raises=True, request_rerun=True),
    ),
]


@pytest.mark.parametrize(
    "name, options", _SCENARIOS, ids=[scenario[0] for scenario in _SCENARIOS]
)
def test_frozen_baseline_results_and_effects(name, options, tmp_path):
    """Selected results, handler effects and correction drain match 78d06e54."""

    played = {}
    for round_name, oracle in (("current", False), ("oracle", True)):
        if options["store_visible"]:
            set_archive_store_for_tests(_archive_store(tmp_path))
        else:
            set_archive_store_for_tests(_empty_store())
        reset_handle_corrections()
        _RECORDS.clear()
        scenario = _Scenario(**options)
        tag, trace, drained = _play(scenario, oracle=oracle)
        assert tag == scenario.expected_tag(), (name, round_name, tag)
        played[round_name] = (tag, trace, drained)
        set_archive_store_for_tests(None)

    assert played["current"] == played["oracle"], name
    # The correction recorded by the first attempt survives exactly when the
    # frozen gate never reran; a rerun resets it before the augmented attempt.
    expected_drain = [] if options.get("request_rerun") and options["store_visible"] else [
        dict(_STALE_CORRECTION)
    ]
    assert played["current"][2] == expected_drain, name


# ---------------------------------------------------------------------------
# D1: confirmed archive-served success
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("first_raises", [False, True])
def test_served_success_quiets_d1_only_after_the_final_result(
    visible_store, monkeypatch, debug, first_raises
):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_value = {"success": True, "attempt": "first"}
    final_value = {"success": True, "attempt": "second", "served": ["AR"]}
    first_error = RuntimeError("first attempt raised")
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason, len(context.state.served)))
        if len(calls) == 1:
            _defer_d1("D1 cache miss")
            assert _d1_records() == []  # deferred until the outcome is known
            _unrelated_warning()
            assert [record.message for record in _records(UNRELATED_SOURCE)] == [
                "unrelated warning"
            ]
            record_handle_correction(**_STALE_CORRECTION)
            context.state.request_rerun()
            if first_raises:
                raise first_error
            return first_value
        assert (context.mode, context.reason) == (ARCHIVE_MODE_INCLUDE, "automatic")
        assert drain_handle_corrections() == []  # reset before the augmented rerun
        context.state.record_served(_served_entry())
        context.state.request_rerun()  # ignored: the rerun is exactly once
        return final_value

    result, drained_after = asyncio.run(_invoke_and_drain(handler, _live_client()))

    assert result is final_value
    assert calls == [
        ("fallback", None, 0),
        ("include", "automatic", 0),
    ]  # exactly two calls
    assert drained_after == []
    if debug:
        assert [
            (record.message, record.severity, record.disposition)
            for record in _d1_records()
        ] == [("D1 cache miss", "DEBUG", "debug")]
    else:
        assert _d1_records() == []
    assert [record.message for record in _records(UNRELATED_SOURCE)] == [
        "unrelated warning"
    ]
    assert _d1_row() == {
        "seen": 1,
        "emitted": 1 if debug else 0,
        "debug_muted": 0 if debug else 1,
        "cut": 0,
    }


# ---------------------------------------------------------------------------
# D1: every non-confirmed outcome keeps the original warning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("debug", [False, True])
def test_no_rerun_keeps_warning_and_first_result(monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_value = {"success": True, "attempt": "only"}
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        _defer_d1("D1 cache miss")
        assert _d1_records() == []
        _unrelated_warning()
        return first_value

    result = asyncio.run(_invoke(handler, _live_client()))

    assert result is first_value
    assert calls == [("fallback", None)]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]
    assert _d1_row() == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


@pytest.mark.parametrize("debug", [False, True])
def test_overlay_vanished_keeps_warning_and_first_result(monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_value = {"success": True, "attempt": "first"}
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append(context.mode)
        _defer_d1("D1 cache miss")
        assert _d1_records() == []
        _unrelated_warning()
        context.state.request_rerun()
        return first_value

    set_archive_store_for_tests(_empty_store())
    result = asyncio.run(_invoke(handler, _live_client()))

    assert result is first_value
    assert calls == [ARCHIVE_MODE_FALLBACK]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]
    assert _d1_row() == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


@pytest.mark.parametrize("debug", [False, True])
def test_unresolved_rerun_keeps_warning(visible_store, monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_value = {"success": True, "attempt": "first"}
    final_value = {"success": True, "attempt": "rerun-without-served"}
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        if len(calls) == 1:
            _defer_d1("D1 cache miss")
            assert _d1_records() == []
            _unrelated_warning()
            context.state.request_rerun()
            return first_value
        assert (context.mode, context.reason) == (ARCHIVE_MODE_INCLUDE, "automatic")
        assert context.state.served == []  # the archive answered nothing
        return final_value

    result = asyncio.run(_invoke(handler, _live_client()))

    assert result is final_value
    assert calls == [("fallback", None), ("include", "automatic")]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]
    assert _d1_row() == {"seen": 1, "emitted": 1, "debug_muted": 0, "cut": 0}


_FAILURE_RESULTS = [
    pytest.param({"success": False}, id="success_false"),
    pytest.param({"error": "boom"}, id="error_key"),
    pytest.param({"isError": True}, id="iserror_true"),
    pytest.param(SimpleNamespace(isError=True), id="object_iserror"),
    pytest.param("", id="empty_string_unknown"),
    pytest.param(None, id="none_unknown"),
]


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize("final_value", _FAILURE_RESULTS)
def test_served_rerun_with_failed_or_unknown_result_keeps_warning(
    visible_store, monkeypatch, debug, final_value
):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_value = {"success": True, "attempt": "first"}
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        if len(calls) == 1:
            _defer_d1("D1 cache miss")
            assert _d1_records() == []
            _unrelated_warning()
            context.state.request_rerun()
            return first_value
        context.state.record_served(_served_entry())
        return final_value

    result = asyncio.run(_invoke(handler, _live_client()))

    assert result is final_value  # the exact original object is returned
    assert calls == [("fallback", None), ("include", "automatic")]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]


@pytest.mark.parametrize("debug", [False, True])
def test_raised_rerun_keeps_warning_and_propagates(visible_store, monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    rerun_error = RuntimeError("rerun raised")
    first_value = {"success": True, "attempt": "first"}
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        if len(calls) == 1:
            _defer_d1("D1 cache miss")
            assert _d1_records() == []
            _unrelated_warning()
            context.state.request_rerun()
            return first_value
        context.state.record_served(_served_entry())
        raise rerun_error

    with pytest.raises(RuntimeError) as caught:
        asyncio.run(_invoke(handler, _live_client()))

    assert caught.value is rerun_error
    assert calls == [("fallback", None), ("include", "automatic")]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]


@pytest.mark.parametrize("request_rerun", [False, True])
@pytest.mark.parametrize("debug", [False, True])
def test_first_attempt_error_stands_and_keeps_warning(
    monkeypatch, request_rerun, debug
):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    first_error = RuntimeError("first raised")
    calls = []

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        _defer_d1("D1 cache miss")
        assert _d1_records() == []
        _unrelated_warning()
        if request_rerun:
            context.state.request_rerun()
        raise first_error

    set_archive_store_for_tests(_empty_store())
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(_invoke(handler, _live_client()))

    assert caught.value is first_error
    assert calls == [("fallback", None)]
    assert [(record.message, record.severity) for record in _d1_records()] == [
        ("D1 cache miss", "WARNING")
    ]


# ---------------------------------------------------------------------------
# D1: the explicit include path is unchanged (no notice scope exists there)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("visible", [True, False])
@pytest.mark.parametrize("debug", [False, True])
def test_explicit_include_path_does_not_open_a_notice_scope(
    visible, debug, tmp_path, monkeypatch
):
    if visible:
        set_archive_store_for_tests(_archive_store(tmp_path))
    else:
        set_archive_store_for_tests(_empty_store())
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    value = {"success": True, "mode": "include"}
    seen = {}
    params = {"include_archives": True}

    async def handler(handler_params):
        context = current_archive_context()
        seen["params"] = dict(handler_params)
        seen["context"] = context
        seen["archive_record"] = "AR" in current_operation_cache().nodes_by_id
        _defer_d1("D1 cache miss")  # no fallback scope: emitted immediately
        _unrelated_warning()
        assert [record.message for record in _d1_records()] == ["D1 cache miss"]
        return value

    result = asyncio.run(_invoke(handler, _live_client(), params=params))

    assert result is value
    assert "include_archives" not in params  # consumed by the invoker
    assert seen["params"] == {}
    if visible:
        assert (seen["context"].mode, seen["context"].reason) == (
            ARCHIVE_MODE_INCLUDE,
            "flag",
        )
        assert seen["archive_record"] is True
    else:
        assert (seen["context"].mode, seen["context"].reason) == ("none", "flag")
        assert seen["archive_record"] is False
    # Both warnings are immediate, order preserved; debug never applies here.
    assert [(record.message, record.severity) for record in _records()] == [
        ("D1 cache miss", "WARNING"),
        ("unrelated warning", "WARNING"),
    ]


# ---------------------------------------------------------------------------
# D1 scopes: nested, concurrent and child-task ownership
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("debug", [False, True])
def test_nested_fallback_scopes_resolve_only_their_own_notice(
    visible_store, monkeypatch, debug
):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    outer_calls, inner_calls = [], []
    inner_first = {"success": True, "attempt": "inner-first"}
    inner_value = {"success": True, "attempt": "inner-unresolved"}
    outer_first = {"success": True, "attempt": "outer-first"}
    outer_final = {"success": True, "attempt": "outer-served"}

    async def inner_handler(params):
        context = current_archive_context()
        inner_calls.append((context.mode, context.reason))
        if len(inner_calls) == 1:
            _defer_d1("inner D1 miss")
            assert _d1_records() == []
            context.state.request_rerun()
            return inner_first
        # Served deliberately not recorded: this inner scope must stay a warning.
        return inner_value

    async def outer_handler(params):
        context = current_archive_context()
        outer_calls.append((context.mode, context.reason))
        if len(outer_calls) == 1:
            _defer_d1("outer D1 miss")
            assert _d1_records() == []
            inner_result = await _invoke(
                inner_handler, _live_client(), name="innerprobe"
            )
            assert inner_result is inner_value
            assert [record.message for record in _d1_records()] == ["inner D1 miss"]
            context.state.request_rerun()
            return outer_first
        context.state.record_served(_served_entry())
        return outer_final

    result = asyncio.run(_invoke(outer_handler, _live_client()))

    assert result is outer_final
    assert outer_calls == [("fallback", None), ("include", "automatic")]
    assert inner_calls == [("fallback", None), ("include", "automatic")]
    expected = [("inner D1 miss", "WARNING")]
    if debug:
        expected.append(("outer D1 miss", "DEBUG"))
    assert [(record.message, record.severity) for record in _d1_records()] == expected


@pytest.mark.parametrize("debug", [False, True])
def test_concurrent_fallback_scopes_do_not_cross_resolve(visible_store, monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    success_final = {"success": True, "task": "success"}
    failure_final = {"success": True, "task": "failure"}
    success_calls, failure_calls = [], []

    async def run():
        success_entered = asyncio.Event()
        failure_entered = asyncio.Event()

        async def success_handler(params):
            context = current_archive_context()
            success_calls.append((context.mode, context.reason))
            if len(success_calls) == 1:
                _defer_d1("success task D1")
                assert _d1_records() == []
                success_entered.set()
                await failure_entered.wait()
                context.state.request_rerun()
                return {"success": True, "task": "success-first"}
            context.state.record_served(_served_entry())
            return success_final

        async def failure_handler(params):
            context = current_archive_context()
            failure_calls.append((context.mode, context.reason))
            if len(failure_calls) == 1:
                _defer_d1("failure task D1")
                failure_entered.set()
                await success_entered.wait()
                context.state.request_rerun()
                return {"success": True, "task": "failure-first"}
            return failure_final  # deliberately no record_served

        async def run_one(handler, label):
            async with cache_operation_boundary(_live_client(), label):
                spec = _spec(f"probe{label}", handler)
                return await server._mcp_archive_operation_invoker(
                    spec, {}, lambda: handler({})
                )

        return await asyncio.gather(
            run_one(success_handler, "success"),
            run_one(failure_handler, "failure"),
        )

    success_result, failure_result = asyncio.run(run())

    assert success_result is success_final
    assert failure_result is failure_final
    assert success_calls == [("fallback", None), ("include", "automatic")]
    assert failure_calls == [("fallback", None), ("include", "automatic")]
    expected = [("failure task D1", "WARNING")]
    if debug:
        expected.append(("success task D1", "DEBUG"))
    assert sorted(
        (record.message, record.severity) for record in _d1_records()
    ) == sorted(expected)


@pytest.mark.parametrize("debug", [False, True])
def test_child_task_scopes_are_task_owned(visible_store, monkeypatch, debug):
    monkeypatch.setattr(policy, "_debug_enabled", debug)
    final_value = {"success": True, "attempt": "final"}
    calls = []

    async def inherited_child():
        _defer_d1("child inherited D1")

    async def owning_child():
        with policy.archive_notice_scope() as child_scope:
            policy.defer_archive_notice(
                "child owned D1",
                source_id=D1_SOURCE,
                template_id=D1_TEMPLATE,
            )
            assert [record.message for record in _d1_records()] == [
                "child inherited D1"
            ]
            child_scope.resolve(confirmed_successful_fallback=True)

    async def handler(params):
        context = current_archive_context()
        calls.append((context.mode, context.reason))
        if len(calls) == 1:
            _defer_d1("parent D1")
            assert _d1_records() == []
            await asyncio.create_task(inherited_child())
            assert [record.message for record in _d1_records()] == [
                "child inherited D1"
            ]
            await asyncio.create_task(owning_child())
            context.state.request_rerun()
            return {"success": True, "attempt": "first"}
        context.state.record_served(_served_entry())
        return final_value

    result = asyncio.run(_invoke(handler, _live_client()))

    assert result is final_value
    assert calls == [("fallback", None), ("include", "automatic")]
    expected = [("child inherited D1", "WARNING")]
    if debug:
        expected.extend(
            [
                ("child owned D1", "DEBUG"),
                ("parent D1", "DEBUG"),
            ]
        )
    assert [(record.message, record.severity) for record in _d1_records()] == expected
    assert _d1_row() == {
        "seen": 3,
        "emitted": 3 if debug else 1,
        "debug_muted": 0 if debug else 2,
        "cut": 0,
    }


# ---------------------------------------------------------------------------
# Shipped structure: the D1 additions are exactly the scope + one resolve
# ---------------------------------------------------------------------------


def test_shipped_invoker_has_one_rerun_one_reset_and_one_resolve():
    source = (
        Path(__file__).resolve().parents[1]
        / "src/workflowy_mcp/server.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_mcp_archive_operation_invoker"
    )
    fallback = next(
        node
        for node in ast.walk(function)
        if isinstance(node, ast.If)
        and ast.unparse(node.test) == "mode == ARCHIVE_MODE_FALLBACK"
    )
    notice_with = next(
        statement
        for statement in fallback.body
        if isinstance(statement, ast.With)
        and ast.unparse(statement.items[0].context_expr) == "archive_notice_scope()"
    )
    assert isinstance(notice_with, ast.With)
    diagnostic_import = next(
        statement
        for statement in fallback.body
        if isinstance(statement, ast.ImportFrom)
        and statement.module == "diagnostic_policy"
    )
    assert sorted(alias.name for alias in diagnostic_import.names) == [
        "_outcome_kind",
        "archive_notice_scope",
    ]
    assert isinstance(notice_with.items[0].optional_vars, ast.Name)
    assert notice_with.items[0].optional_vars.id == "notice_scope"

    awaits_invoke = [
        node
        for node in ast.walk(notice_with)
        if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "invoke"
    ]
    assert len(awaits_invoke) == 2  # first attempt + exactly one rerun

    reset_calls = [
        node
        for node in ast.walk(notice_with)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "reset_handle_corrections"
    ]
    assert len(reset_calls) == 1

    resolve_calls = [
        node
        for node in ast.walk(notice_with)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "resolve"
    ]
    assert len(resolve_calls) == 1
    keywords = resolve_calls[0].keywords
    assert [keyword.arg for keyword in keywords] == ["confirmed_successful_fallback"]
    confirmed = ast.unparse(keywords[0].value)
    assert confirmed == "bool(rerun_context.state.served) and _outcome_kind(outcome) == 'success'"
