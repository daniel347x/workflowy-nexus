"""Permanent I1-I5 structural meter for carried-index reads (O1 · CF-189).

What is being witnessed
-----------------------
The claim is structural, not temporal.  A carried family read is

  * an account-sized *pointer* diff (record identity and row order only),
  * a change-sized *patch* (no account-map iteration, no owned full copy),
  * an O(1)-shaped *scoped* query over the already-installed facts,

Only the pointer-diff phase may grow when the unrelated account doubles.
The same instrument serves I1's kernels, I2's real reads/writers, I3's snippet
and symbol phases, and I4's archive membership and footer. I5 keeps those
phases permanent and complements the meter with the S03 construction rule.

Where the numbers come from
---------------------------
The instrument is the published container itself.  In a test run every
``CacheView`` payload is CF-A01 deep-frozen: ``cache_view._deep_freeze`` wraps
each dict and list in ``_FrozenDict``/``_FrozenList``.  :meth:`Meter.active`
swaps ONLY those two module attributes for subclasses that count, and
``monkeypatch`` restores them afterwards.  A subclass keeps the parent's
``__slots__`` and every mutation override, and ``_deep_freeze`` threads ONE memo
through ``nodes_export`` and ``nodes_by_id``, so one source container still maps
to one proxy: record identity across a predecessor/successor pair is preserved
exactly as in a real publication.

Why that makes this a measure rather than a self-report:

  * every reader of ``view.nodes_by_id`` pays, including a helper that never
    imports ``cache_index`` (see :func:`planted_loop`), because the counters
    live on the object being read;
  * ``_METER`` is module-level, so work done by a helper thread (the async
    accessor's data worker) lands on the same meter;
  * the production modules import nothing from this file.  With the meter
    inactive the classes are the stock ones and nothing is measured.

Counter vocabulary (``COUNTER_KEYS``), per phase
------------------------------------------------
  ``row_iter``        rows yielded by the nodes list (``nodes_export['nodes']``)
  ``map_iter``        yields from node-id-map ``__iter__``/``keys``/``items``/``values``
  ``map_lookup``      node-id-map ``get``/``__getitem__`` (one direct record fetch)
  ``field_reads``     record-level ``get``/``__getitem__`` (one parsed source field)
  ``encodes``         ``cache_index._self_bytes`` calls x2 (name and note encoded)
  ``sorts``           ``cache_index._sort_children`` calls
  ``sorted_ids``      ids handed to ``cache_index._sort_children``
   ``account_copies``  owned fact-map copies, including the legacy children and
                       collision materializers (source-map copies also visit keys)

Phases are labelled by the harness around the registered build (``fresh``),
``identity_order_diff`` (``diff``) and the registered patch (``patch``); tests
label scoped queries (``same``) explicitly.  Anything else lands under
``unphased`` and is never compared. The phase stack is thread-local: a data
worker is unphased unless a test explicitly hands it the caller's read phase
(I2-T2 does this); registered builds, diffs and carries retain their own phases.
``diff_records`` records endpoint identities, sizes and source-counter deltas
for each existing diff call (no view references). Cached calls can be free;
the tests distinguish a paid endpoint walk from a cache hit and bound its work.

Deliberate narrow deviation: ``keys()/items()/values()`` yield one-shot
generators, because a stock ``dict`` view object cannot be intercepted.  No
measured read path performs a set operation on those three; ``copy()``,
``dict(...)`` over a subclass visits its keys and records, while ``==`` and
``isinstance`` retain their normal semantics. Explicit C-level base-class calls
can bypass a Python override; this meter is not a taint proof (I5's scanner is
the complement). Freeze mutation overrides and COW identity are unchanged.
"""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time

from workflowy_mcp import cache_index as ci
from workflowy_mcp.coherence import cache_view as cv

COUNTER_KEYS = (
    "row_iter",
    "map_iter",
    "map_lookup",
    "field_reads",
    "encodes",
    "sorts",
    "sorted_ids",
    "account_copies",
)

_ORIGINAL_FROZEN_DICT = cv._FrozenDict
_ORIGINAL_FROZEN_LIST = cv._FrozenList

_RECORD = 1
_ID_MAP = 2
_EXPORT = 3

# One live meter at a time; the counting containers read this module global.
_METER: "Meter | None" = None


def _bump(key, amount=1):
    meter = _METER
    if meter is not None:
        meter.bump(key, amount)


class CountingDict(_ORIGINAL_FROZEN_DICT):
    """A frozen payload dict that counts visits to itself and to its records.

    Kind is decided from the keys, never from the values: a record carries its
    own ``id``, ``nodes_export`` carries the row list, and every other dict at
    this level is the node-id map.  Synthetic ids are ``n``/``leaf``/``bucket``
    shaped, so no id can collide with either marker.
    """

    __slots__ = ()

    def _counting_kind(self):
        if dict.__contains__(self, "id"):
            return _RECORD
        if dict.__contains__(self, "nodes"):
            return _EXPORT
        return _ID_MAP

    def __getitem__(self, key):
        kind = self._counting_kind()
        if kind == _RECORD:
            _bump("field_reads")
        elif kind == _ID_MAP:
            _bump("map_lookup")
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        kind = self._counting_kind()
        if kind == _RECORD:
            _bump("field_reads")
        elif kind == _ID_MAP:
            _bump("map_lookup")
        return dict.get(self, key, default)

    def __iter__(self):
        if self._counting_kind() == _ID_MAP:
            for key in dict.__iter__(self):
                _bump("map_iter")
                yield key
        else:
            yield from dict.__iter__(self)

    def keys(self):
        if self._counting_kind() == _ID_MAP:
            for key in dict.__iter__(self):
                _bump("map_iter")
                yield key
        else:
            yield from dict.__iter__(self)

    def values(self):
        if self._counting_kind() == _ID_MAP:
            for value in dict.values(self):
                _bump("map_iter")
                yield value
        else:
            yield from dict.values(self)

    def items(self):
        if self._counting_kind() == _ID_MAP:
            for key, value in dict.items(self):
                _bump("map_iter")
                yield key, value
        else:
            yield from dict.items(self)


class CountingList(_ORIGINAL_FROZEN_LIST):
    """The frozen row list: every yielded row is one source-record visit."""

    __slots__ = ()

    def __iter__(self):
        for row in list.__iter__(self):
            _bump("row_iter")
            yield row


class Meter:
    """Per-phase source-visit counters plus recorded worker thread ids."""

    def __init__(self):
        self._lock = threading.Lock()
        self._local = threading.local()
        self._counts: dict[str, dict[str, int]] = {}
        self._monkeypatch = None
        self.patch_threads: dict[str, list[int]] = {}
        self.diff_records: list[dict] = []
        self.notes: dict[str, object] = {}

    # -- phase bookkeeping -------------------------------------------------
    def _stack(self) -> list[str]:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = self._local.stack = []
        return stack

    def _label(self) -> str:
        stack = self._stack()
        return stack[-1] if stack else "unphased"

    @contextlib.contextmanager
    def phase(self, label: str):
        stack = self._stack()
        stack.append(label)
        try:
            yield label
        finally:
            stack.pop()

    def bump(self, key: str, amount: int = 1) -> None:
        label = self._label()
        with self._lock:
            row = self._counts.get(label)
            if row is None:
                row = self._counts[label] = dict.fromkeys(COUNTER_KEYS, 0)
            row[key] = row.get(key, 0) + amount

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()
            self.diff_records.clear()

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {label: dict(row) for label, row in sorted(self._counts.items())}

    def phase_counts(self, label: str) -> dict[str, int]:
        with self._lock:
            row = self._counts.get(label, {})
        return {key: row.get(key, 0) for key in COUNTER_KEYS}

    # -- installation ------------------------------------------------------
    @contextlib.contextmanager
    def active(self, monkeypatch):
        """Install counting containers and kernel spies for one test."""
        global _METER
        if _METER is not None:
            raise RuntimeError("one carried-index meter at a time")
        self._monkeypatch = monkeypatch
        _METER = self
        monkeypatch.setattr(cv, "_FrozenDict", CountingDict)
        monkeypatch.setattr(cv, "_FrozenList", CountingList)
        self._spy_kernels(monkeypatch)
        self._spy_diff(monkeypatch)
        try:
            for family in list(ci._FAMILIES.values()):
                self.wrap_family(family)
            yield self
        finally:
            _METER = None
            self._monkeypatch = None

    def _spy_kernels(self, monkeypatch) -> None:
        real_self_bytes = ci._self_bytes
        real_sort_children = ci._sort_children

        def counted_self_bytes(record):
            # _self_bytes encodes the name and the note: two source strings.
            self.bump("encodes", 2)
            return real_self_bytes(record)

        def counted_sort_children(ids, nodes):
            self.bump("sorts")
            self.bump("sorted_ids", len(ids))
            return real_sort_children(ids, nodes)

        monkeypatch.setattr(ci, "_self_bytes", counted_self_bytes)
        monkeypatch.setattr(ci, "_sort_children", counted_sort_children)
        for owner, name in (
            (ci.FactMap, "copy"),
            (ci.CountsFacts, "copy"),
            (ci.TopologyFacts, "owned_children"),
            (ci.IdentityFacts, "owned_collisions"),
        ):
            real = getattr(owner, name)

            def counted(*args, _real=real, **kwargs):
                self.bump("account_copies")
                return _real(*args, **kwargs)

            monkeypatch.setattr(owner, name, counted)

    def _spy_diff(self, monkeypatch) -> None:
        real = ci.identity_order_diff

        def counted(base_view, view):
            before = self.phase_counts("diff")
            with self.phase("diff"):
                answer = real(base_view, view)
            after = self.phase_counts("diff")
            record = {
                "base": id(base_view), "view": id(view),
                "base_nodes": len(base_view.nodes_by_id), "view_nodes": len(view.nodes_by_id),
                "base_rows": len(base_view.nodes_export["nodes"]),
                "view_rows": len(view.nodes_export["nodes"]),
                "counts": {key: after[key] - before[key] for key in COUNTER_KEYS},
            }
            with self._lock:
                self.diff_records.append(record)
            return answer

        counted._carried_meter = True  # noqa: SLF001 - idempotence marker
        monkeypatch.setattr(ci, "identity_order_diff", counted)

    def wrap_family(self, family):
        """Tag a registered family's build/patch and record patch thread ids."""
        monkeypatch = self._monkeypatch
        if monkeypatch is None:
            raise RuntimeError("Meter.wrap_family requires an active meter")
        if getattr(family.build, "_carried_meter", False):
            return family
        real_build, real_patch = family.build, family.patch_facts

        def build(view, deps):
            with self.phase("fresh"):
                return real_build(view, deps)

        def patch(base, changes, deps, view, base_view):
            self.patch_threads.setdefault(family.name, []).append(threading.get_ident())
            with self.phase("patch"):
                return real_patch(base, changes, deps, view, base_view)

        build._carried_meter = True  # noqa: SLF001 - idempotence marker
        monkeypatch.setattr(family, "build", build)
        monkeypatch.setattr(family, "patch_facts", patch)
        return family


class Heartbeat:
    """An event-loop ticker (not a GIL/thread sampler); gaps are only recorded."""

    def __init__(self, interval_s: float = 0.001):
        self.interval_s = interval_s
        self._stopped = False
        self._task = None
        self.ticks = 0
        self.max_gap_s = 0.0
        self.started_at = time.perf_counter()
        self.finished_at: float | None = None

    async def run(self):
        self.started_at = time.perf_counter()
        previous = self.started_at
        while True:
            await asyncio.sleep(self.interval_s)
            now = time.perf_counter()
            gap = now - previous
            if gap > self.max_gap_s:
                self.max_gap_s = gap
            previous = now
            self.ticks += 1
            if self._stopped:
                break
        self.finished_at = time.perf_counter()

    def start(self):
        self._task = asyncio.create_task(self.run())

    async def stop(self):
        self._stopped = True
        await self._task  # Include the last synchronous builder's gap.

    def record(self) -> dict[str, float]:
        return {
            "ticks": self.ticks,
            "max_gap_ms": round(self.max_gap_s * 1000.0, 3),
            "elapsed_ms": round((self.finished_at - self.started_at) * 1000.0, 3),
        }


# ---------------------------------------------------------------------------
# Synthetic account and scoped-query shapes
# ---------------------------------------------------------------------------
TARGET_ROOT = "target-root"
I2_ROOT = "2222aaaa-1111-4111-8111-111111111111"
UUID_A = "abcdef01-1111-4111-8111-111111111111"
UUID_B = "abcdef01-2222-4222-8222-222222222222"
FANOUT = 8
MAPPED_NOTE = "AST_QUALNAME: mapped\n" + "growth 📊" * 40


def leaf_id(index: int) -> str:
    return f"leaf-{index:07d}"


def make_view(rows, *, epoch=1):
    """A transferred view: the caller surrenders the rows it just built."""
    return cv.CacheView.build(
        nodes_export={"nodes": rows},
        epoch_number=epoch,
        epoch_id=f"carried-work-{epoch}",
        adopted_sequence=0,
        ownership="transferred",
    )


def account_rows(leaves: int):
    """``leaves`` unrelated nodes in fixed 8-wide buckets + a fixed target subtree.

    The unrelated half is deliberately bucket-shaped: a change inside one bucket
    re-sorts at most ``FANOUT`` ids however large the account grows, so a
    change-sized patch has a size-independent shape to demonstrate.

    The requested subtree is fixed and small (7 nodes, two of them UUID-shaped
    ids sharing an 8-hex prefix) so counts, one size cell, ordered children and
    a normalized-prefix query all have a stable answer at any account size.
    """
    assert leaves % FANOUT == 0, "bucket construction needs a whole fan-out"
    rows = [
        {"id": "account-root", "name": "Account root"},
        {"id": TARGET_ROOT, "parent_id": "account-root", "name": "Requested subtree"},
        {"id": "target-a", "parent_id": TARGET_ROOT, "name": "[ap:TGA] Target A",
         "note": "a", "priority": 2},
        {"id": "target-b", "parent_id": TARGET_ROOT, "name": "Target B",
         "note": "b", "priority": 1},
        {"id": "target-c", "parent_id": TARGET_ROOT, "name": "Target C", "priority": 0},
        {"id": UUID_A, "parent_id": "target-b", "name": "[ap:ABC] A"},
        {"id": UUID_B, "parent_id": "target-b", "name": "[ap:ABC] B"},
    ]
    for bucket_index in range(leaves // FANOUT):
        bucket = f"bucket-{bucket_index:07d}"
        rows.append({"id": bucket, "parent_id": "account-root", "name": f"Bucket {bucket_index}"})
        for offset in range(FANOUT):
            index = bucket_index * FANOUT + offset
            rows.append({
                "id": leaf_id(index),
                "parent_id": bucket,
                "name": f"Leaf {index}",
                "note": "é📊",
                "priority": offset,
            })
    return rows


def successor(base, replacements):
    """One COW successor: untouched records keep their proxy identity.

    Only the named ids receive a fresh plain dict, so the endpoint diff sees
    exactly those records as replaced -- the shape a real publication has.  A
    whole fresh copy would make every node look replaced and measure nothing.
    """
    rows = list(base.nodes_export["nodes"])
    positions = {record["id"]: index for index, record in enumerate(rows)}
    for uid, fields in replacements.items():
        position = positions[uid]
        rows[position] = {**rows[position], **fields}
    return make_view(rows, epoch=base.epoch_number + 1)


def i2_read_verb_rows(leaves, *, source_root=None):
    """The same I1 account with one real UUID/AP Dock for end-to-end readers."""
    rows = account_rows(leaves)
    for row in rows:
        if row["id"] == TARGET_ROOT:
            row.update(id=I2_ROOT, name="[ap:I2ROOT] Requested subtree #dock", note="needle root")
        if row.get("parent_id") == TARGET_ROOT:
            row["parent_id"] = I2_ROOT
    if source_root is not None:
        rows.extend(i2_writer_fixture_rows(source_root))
    return rows


SOURCE_REPO_ID = "4444cccc-0000-4000-8000-000000000001"
SOURCE_FILE_ID = "4444cccc-0000-4000-8000-000000000002"
FIX_FILE_ID = "4444cccc-0000-4000-8000-000000000003"
MARKDOWN_FILE_ID = "4444cccc-0000-4000-8000-000000000004"
SYNC_SYMBOL_ID = "5555dddd-0000-4000-8000-000000000001"
BATCH_SYMBOL_ID = "5555dddd-0000-4000-8000-000000000002"
MD_FIRST_SYMBOL_ID = "5555dddd-0000-4000-8000-000000000005"
MD_SECOND_SYMBOL_ID = "5555dddd-0000-4000-8000-000000000006"


def i2_writer_fixture_rows(source_root):
    """Tiny real writer fixture; unrelated synthetic account rows stay unchanged."""
    return [
        {"id": SOURCE_REPO_ID, "parent_id": "account-root", "name": "fixture repo", "note": f"Root: {source_root}"},
        {"id": SOURCE_FILE_ID, "parent_id": SOURCE_REPO_ID, "name": "source.py", "note": "Path: source.py"},
        {"id": FIX_FILE_ID, "parent_id": SOURCE_REPO_ID, "name": "fixme.py", "note": "Path: fixme.py"},
        {"id": MARKDOWN_FILE_ID, "parent_id": SOURCE_REPO_ID, "name": "source.md", "note": "Path: source.md"},
        {"id": SYNC_SYMBOL_ID, "parent_id": SOURCE_FILE_ID, "name": "sync_target #keep",
         "note": "AST_QUALNAME: sync_target\n", "priority": 10},
        {"id": BATCH_SYMBOL_ID, "parent_id": SOURCE_FILE_ID, "name": "batch_target #keep",
         "note": "AST_QUALNAME: batch_target\n", "priority": 20},
        {"id": MD_FIRST_SYMBOL_ID, "parent_id": MARKDOWN_FILE_ID, "name": "Same",
         "note": "MD_PATH:\n# Same\n---\n", "priority": 4},
        {"id": MD_SECOND_SYMBOL_ID, "parent_id": MARKDOWN_FILE_ID, "name": "Same #one",
         "note": "MD_PATH:\n# Same\n---\nBEACON (MD AST)\nid: carried@same\nkind: ast\ncomment: Own.\n", "priority": 9},
    ]


def planted_loop(nodes):
    """A caller-side whole-account scan that imports nothing from cache_index.

    It exists to prove the CF-189 count is a property of the published
    containers: a helper nobody instrumented, handed only ``view.nodes_by_id``,
    is observed exactly like the module's own kernels.
    """
    total = 0
    for _uid, record in nodes.items():
        total += len(record["name"])
    return total


def scoped_queries(view):
    """The four same-view facts I2's verbs will read, without a copy."""
    counts = ci.index_facts(view, "counts")
    sizes = ci.index_facts(view, "sizes")
    topology = ci.index_facts(view, ci.TOPOLOGY)
    identity = ci.index_facts(view, "identity")
    return {
        "count_target": counts[TARGET_ROOT],
        "count_leaf": counts[leaf_id(0)],
        "sizes_target": sizes[TARGET_ROOT].metrics(),
        "sizes_leaf": sizes[leaf_id(0)].metrics(),
        "children_target": tuple(topology.children_for(TARGET_ROOT)),
        "prefix": identity.prefix_ids("abcdef01"),
    }
