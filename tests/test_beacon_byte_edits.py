"""U02 byte-local plan writes; fixtures are quoted rows, not live beacons.

Baseline witnesses: BOM deletion (E1), literal/control corruption (E3), global
newline/EOF normalization, and a code-crossing selector accepted by the old
executor. Component-only tests additionally pin the new proof/map interface.
"""
import hashlib
import os
import stat
from types import SimpleNamespace

import pytest

import beacon_mutation_contract as bmc
from beacon_source import read_source_snapshot, source_snapshot_from_bytes
import nexus_map_codebase as nmc


def execute(path, operation, *, language="python", bid="target", labels=("new",), note=""):
    intent = bmc.BeaconWriteIntent(comment=bmc.BeaconCommentIntent.preserve(), source="test")
    plan = SimpleNamespace(success=True, planned_operation=operation, source_path=str(path),
                           source_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                           intended_slice_labels=labels, resolved_comment=None,
                           beacon_id=bid, occurrence=None)
    return nmc._execute_beacon_write_plan(language=language, file_path=str(path), name="Target #new",
                                         note=note, write_intent=intent, write_plan=plan)


def block(language, bid="target", *, close=False, kind="span"):
    if language == "markdown":
        return ["<!--", "@beacon-close[" if close else "@beacon[", f"  id={bid},"] + (
            [] if close else ["  slice_labels=old,", f"  kind={kind},"]
        ) + ["]", "-->"]
    prefix = {"js_ts": "//", "vue": "//", "sql": "--"}.get(language, "#")
    return [f"{prefix} @beacon-close[" if close else f"{prefix} @beacon[", f"{prefix}   id={bid},"] + (
        [] if close else [f"{prefix}   slice_labels=old,", f"{prefix}   kind={kind},"]
    ) + [f"{prefix} ]"]


@pytest.mark.parametrize("language", ["python", "js_ts", "vue", "markdown", "sql", "shell", "yaml"])
@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("regime", ["lf", "crlf", "cr", "mixed", "bom", "no-eof", "trailing", "controls"])
def test_executor_outside_bytes_are_identical(tmp_path, language, operation, regime):
    ending = {"crlf": "\r\n", "cr": "\r"}.get(regime, "\n")
    controls = "\x1b\f\v\x1c\x1d\x1e\x85\u2028\u2029" if regime == "controls" else "literal"
    prefix = (f'TEXT = "{controls}"' + ending).encode()
    if language == "vue":
        prefix = b"<script>\n" + prefix
    if regime == "bom":
        prefix = b"\xef\xbb\xbf" + prefix
    opening = (ending.join(block(language)) + ending).encode()
    body = b"keep_this_code()\r\n" if regime == "mixed" else ("keep_this_code()" + ending).encode()
    closing = (ending.join(block(language, close=True)) + ending).encode()
    suffix = (ending.join(block(language, "neighbour", kind="ast")) + ending + "neighbour()" + ending).encode()
    if regime == "trailing":
        suffix += (ending * 3).encode()
    if regime == "no-eof":
        suffix = suffix[:-len(ending)]
    if language == "vue":
        suffix += b"\n</script>"
    raw = prefix + opening + body + closing + suffix
    path = tmp_path / "source.txt"
    path.write_bytes(raw)
    os.chmod(path, 0o744)
    result = execute(path, operation, language=language, labels=("new,long",))
    assert result.get("success"), result
    expected = (prefix + opening.replace(b"slice_labels=old,", b"slice_labels=new,long,") + body + closing + suffix
                if operation == "update" else prefix + body + suffix)
    assert path.read_bytes() == expected
    assert stat.S_IMODE(path.stat().st_mode) == 0o744


def test_first_row_delete_keeps_bom_and_literal_bytes(tmp_path):
    path = tmp_path / "first.py"
    opening = ("\n".join(block("python", kind="ast")) + "\n").encode()
    tail = 'TEXT = "\x1b\f\v\x1c\x1d\x1e\x85\u2028\u2029"\r\nkeep_this_code()\r\n\r\n'.encode()
    path.write_bytes(b"\xef\xbb\xbf" + opening + tail)
    result = execute(path, "delete")
    assert result.get("success"), result
    assert path.read_bytes() == b"\xef\xbb\xbf" + tail


@pytest.mark.parametrize("language,note,source", [
    ("python", "AST_QUALNAME: target\n---\n", "def target():\r\n    return 1"),
    ("markdown", "MD_PATH:\n# Target\n---\n", "# Target\r\nbody"),
])
def test_create_preserves_bom_controls_and_unterminated_tail(tmp_path, language, note, source):
    path = tmp_path / "create.txt"
    prefix = b"\xef\xbb\xbf" + '# literal \x1b\f\v\x85\u2028\u2029\r\n'.encode()
    tail = source.encode()
    path.write_bytes(prefix + tail)
    result = execute(path, "create", language=language, bid=None, note=note)
    assert result.get("success"), result
    written = path.read_bytes()
    assert written.startswith(prefix)
    assert written.endswith(tail)
    assert not written.endswith(b"\n")
    assert result["before_sha256"] == hashlib.sha256(prefix + tail).hexdigest()
    assert result["after_sha256"] == hashlib.sha256(written).hexdigest()


def test_code_crossing_candidate_refuses_only_item_and_safe_neighbour_commits(tmp_path, monkeypatch):
    path = tmp_path / "ranges.py"
    path.write_bytes(("\n".join(block("python", kind="ast")) + "\nreal_code()\n" +
                      "\n".join(block("python", "safe", kind="ast")) + "\nsafe_code()\n").encode())
    raw, mtime = path.read_bytes(), path.stat().st_mtime_ns
    original = nmc._beacon_block_extent_for_language

    def crossing(language, lines, selected):
        a, b = original(language, lines, selected)
        return a, b + 1

    with monkeypatch.context() as patch:
        patch.setattr(nmc, "_beacon_block_extent_for_language", crossing)
        failed = execute(path, "delete")
    assert failed.get("error_kind") == "plan_mismatch", failed
    assert failed["evidence"]["expected"] != failed["evidence"]["actual"]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == (raw, mtime)
    good = execute(path, "update", bid="safe")
    assert good.get("success"), good
    assert path.read_bytes() == raw.replace(b"id=safe,\n#   slice_labels=old,", b"id=safe,\n#   slice_labels=new,")


def test_incomplete_neighbour_does_not_veto_good_update(tmp_path):
    path = tmp_path / "damaged.py"
    damaged = b"# @beacon[\n# id=damaged,\n# kind=ast,\n"
    path.write_bytes(damaged + ("\n".join(block("python", kind="ast")) + "\ntarget()\n").encode())
    result = execute(path, "update")
    assert result.get("success"), result
    assert path.read_bytes().startswith(damaged)


def test_outer_span_coverage_excludes_deleted_inner_metadata(tmp_path):
    path = tmp_path / "nested.py"
    raw = ("\n".join(block("python", "outer")) + "\nbody_a()\n" +
           "\n".join(block("python", kind="ast")) + "\nbody_b()\n" +
           "\n".join(block("python", "outer", close=True)) + "\n").encode()
    path.write_bytes(raw)
    result = execute(path, "delete")
    assert result.get("success"), result
    assert path.read_bytes() == raw.replace(("\n".join(block("python", kind="ast")) + "\n").encode(), b"")


def test_pure_proof_field_splice_and_reusable_offset_map():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\n".join(block("python", kind="ast")) + "\nkeep()\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    record = nmc._beacon_edit_records(snapshot, "python")[0]
    owner = record["opener_range"][0]
    a = raw.index(b"slice_labels=old,")
    edit = BeaconEdit(a, a + len(b"slice_labels=old,"), b"slice_labels=longer,new,", owner)
    proof = verify_beacon_edit_plan(BeaconEditPlan(snapshot, "python", (edit,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"slice_labels": "longer,new"}},
    )))
    assert proof["success"], proof
    assert proof["candidate_bytes"] == raw.replace(b"slice_labels=old,", b"slice_labels=longer,new,")
    assert proof["offset_map"].map_offset(raw.index(b"keep()")) == proof["candidate_bytes"].index(b"keep()")
    assert proof["offset_map"].map_offset(a + 3) is None


def test_wrong_after_state_refuses_and_safe_plan_still_verifies():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\n".join(block("python", kind="ast")) + "\nkeep()\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    owner = nmc._beacon_edit_records(snapshot, "python")[0]["opener_range"][0]
    a = raw.index(b"old")
    edit = BeaconEdit(a, a + 3, b"new", owner)
    bad = BeaconEditPlan(snapshot, "python", (edit,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"slice_labels": "wrong"}},
    ))
    assert verify_beacon_edit_plan(bad)["error_kind"] == "plan_mismatch"
    good = BeaconEditPlan(snapshot, "python", (edit,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"slice_labels": "new"}},
    ))
    assert verify_beacon_edit_plan(good)["success"]


def test_intended_absence_means_no_physical_block_not_just_no_id():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\n".join(block("python", kind="ast")) + "\nkeep()\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    owner = nmc._beacon_edit_records(snapshot, "python")[0]["opener_range"][0]
    start = raw.index(b"id=target,")
    removed_id_only = BeaconEdit(start, start + len(b"id=target,"), b"", owner)
    bad = BeaconEditPlan(snapshot, "python", (removed_id_only,), (owner,), (
        {"owner": owner, "operation": "absent"},
    ))
    assert verify_beacon_edit_plan(bad)["error_kind"] == "plan_mismatch"
    # Id rewrite is an explicit field edit, not a whole-block replacement or
    # an assumption that id equality proves physical identity.
    renamed = BeaconEdit(start, start + len(b"id=target,"), b"id=new-id,", owner)
    good = BeaconEditPlan(snapshot, "python", (renamed,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"id": "new-id"}},
    ))
    assert verify_beacon_edit_plan(good)["success"]


def test_insertion_at_unterminated_eof_keeps_outer_coverage_and_uses_nearest_ending():
    from beacon_edits import BeaconEditPlan, source_line_edit, verify_beacon_edit_plan
    raw = ("\r\n".join(block("python", "outer")) + "\r\ncode_without_final_newline()").encode()
    snapshot = source_snapshot_from_bytes(raw)
    count = len(snapshot.physical_lines)
    edit = source_line_edit(snapshot, count, count, block("python", "inserted", kind="ast"), "insertion")
    plan = BeaconEditPlan(snapshot, "python", (edit,), insertion_slots=(len(raw),))
    proof = verify_beacon_edit_plan(plan)
    assert proof["success"], proof
    assert proof["candidate_bytes"] == raw + ("\r\n" + "\r\n".join(block("python", "inserted", kind="ast"))).encode()
    # With a mixed file and an unterminated insertion neighbour, its previous
    # ending wins over the first file ending. No global newline choice.
    mixed = source_snapshot_from_bytes(b"first\nsecond\r\nlast")
    splice = source_line_edit(mixed, 2, 2, ["a", "b"], "insertion")
    assert splice.replacement == b"a\r\nb\r\n"


def test_repair_improves_unselected_close_interpretation_and_reports_effect():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\n".join(block("python", kind="ast")) + "\nbody()\n" +
           "\n".join(block("python", close=True)) + "\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    record = nmc._beacon_edit_records(snapshot, "python")[0]
    owner = record["opener_range"][0]
    start = raw.index(b"kind=ast,")
    edit = BeaconEdit(start, start + len(b"kind=ast,"), b"kind=span,", owner)
    proof = verify_beacon_edit_plan(BeaconEditPlan(snapshot, "python", (edit,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"kind": "span"}},
    )))
    assert proof["success"], proof
    assert proof["structural_effects"] == [{"owner": raw.index(b"@beacon-close["),
        "effect": "neighbour_interpretation_changed",
        "before": {"complete": True, "pair_state": "orphan", "terminated_by": "bracket"},
        "after": {"complete": True, "pair_state": "matched", "terminated_by": "bracket"}}]


def test_two_splices_and_insert_offset_affinity():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\n".join(block("python", kind="ast")) + "\nkeep()\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    owner = nmc._beacon_edit_records(snapshot, "python")[0]["opener_range"][0]
    a = raw.index(b"old")
    insertion = len(raw)
    inserted = ("\n".join(block("python", "inserted", kind="ast")) + "\n").encode()
    plan = BeaconEditPlan(snapshot, "python", (BeaconEdit(a, a + 3, b"long", owner),
        BeaconEdit(insertion, insertion, inserted, "insertion")), (owner,),
        insertion_slots=(insertion,))
    proof = verify_beacon_edit_plan(plan)
    assert proof["success"], proof
    assert proof["candidate_bytes"] == raw.replace(b"old", b"long") + inserted
    mapping = proof["offset_map"]
    assert mapping.map_offset(insertion, bias="left") == len(raw) + 1
    assert mapping.map_offset(insertion, bias="right") == len(proof["candidate_bytes"])


@pytest.mark.parametrize("language,rows", [
    ("python", ["# @beacon[", "# id=target,", "# slice_labels=old,", "# kind=ast,", "code()"]),
    ("js_ts", ["/* ordinary", " * @beacon[", " * id=target,", " * slice_labels=old,", " * kind=ast,", " * ]", " * ordinary retained", " */", "code();"]),
    ("markdown", ["<!-- ordinary", "@beacon[", "id=target,", "slice_labels=old,", "kind=ast,", "]", "ordinary retained -->", "# H"]),
])
def test_metadata_subrange_is_writable_in_incomplete_or_mixed_comment(language, rows):
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    raw = ("\r\n".join(rows) + "\r\n").encode()
    snapshot = source_snapshot_from_bytes(raw)
    record = nmc._beacon_edit_records(snapshot, language)[0]
    owner = record["opener_range"][0]
    start = raw.index(b"old")
    edit = BeaconEdit(start, start + 3, b"new,long", owner)
    proof = verify_beacon_edit_plan(BeaconEditPlan(snapshot, language, (edit,), (owner,), (
        {"owner": owner, "operation": "present", "fields": {"slice_labels": "new,long"}},
    )))
    assert proof["success"], proof
    assert proof["candidate_bytes"] == raw.replace(b"old", b"new,long")


def test_delimiter_repair_does_not_require_unchanged_diagnostic_count():
    from beacon_edits import BeaconEdit, BeaconEditPlan, verify_beacon_edit_plan
    damaged = b"# @beacon[\r\n# id=damaged,\r\n# kind=ast,"
    neighbour = ("\r\n" + "\r\n".join(block("python", kind="ast")) + "\r\ntarget()\r\n").encode()
    raw = damaged + neighbour
    snapshot = source_snapshot_from_bytes(raw)
    owner = nmc._beacon_edit_records(snapshot, "python")[0]["opener_range"][0]
    plan = BeaconEditPlan(snapshot, "python", (BeaconEdit(len(damaged), len(damaged), b"\r\n# ]", owner),),
        (owner,), ({"owner": owner, "operation": "present", "fields": {"id": "damaged"}},),
        insertion_slots=(len(damaged),))
    proof = verify_beacon_edit_plan(plan)
    assert proof["success"], proof
    assert proof["candidate_bytes"] == damaged + b"\r\n# ]" + neighbour


@pytest.mark.parametrize("broken", ["code", "missing_bracket"])
def test_metadata_replacement_cannot_smuggle_code_and_safe_neighbour_commits(tmp_path, monkeypatch, broken):
    path = tmp_path / "after-state.py"
    path.write_bytes(("\n".join(block("python", kind="ast")) + "\nreal_code()\n" +
        "\n".join(block("python", "safe", kind="ast")) + "\nsafe_code()\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    original = nmc._build_beacon_block_for_language
    def wrong(*args, **kwargs):
        rows = original(*args, **kwargs)
        return rows + ["unrequested_code()"] if broken == "code" else rows[:-1]
    with monkeypatch.context() as patch:
        patch.setattr(nmc, "_build_beacon_block_for_language", wrong)
        result = execute(path, "update")
    assert result["error_kind"] == "plan_mismatch", result
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert execute(path, "update", bid="safe").get("success")


def test_unselected_paired_close_cannot_lose_attachment_but_incomplete_close_may_remain(tmp_path, monkeypatch):
    path = tmp_path / "pair-proof.py"
    raw = ("\n".join(block("python")) + "\nbody()\n" +
        "\n".join(block("python", close=True)) + "\n" +
        "\n".join(block("python", "safe", kind="ast")) + "\nsafe()\n").encode()
    path.write_bytes(raw)
    before = path.read_bytes(), path.stat().st_mtime_ns
    # Simulate an incorrect candidate that forgets a uniquely paired close.
    with monkeypatch.context() as patch:
        patch.setattr(nmc, "_find_beacon_close_block_extent", lambda *_a, **_k: None)
        failed = execute(path, "delete")
    assert failed.get("error_kind") == "plan_mismatch", failed
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert execute(path, "update", bid="safe").get("success")
    # An already-incomplete/unpaired close is not a blanket veto on safe
    # opener removal. It remains byte-identical and independently fixable.
    incomplete = b"# @beacon-close[\n#   id=target,\n"
    tail = incomplete + ("\n".join(block("python", "safe", kind="ast")) + "\nsafe()\n").encode()
    opening = ("\n".join(block("python")) + "\n").encode()
    path.write_bytes(opening + b"body()\n" + tail)
    result = execute(path, "delete")
    assert result.get("success"), result
    assert path.read_bytes() == b"body()\n" + tail
