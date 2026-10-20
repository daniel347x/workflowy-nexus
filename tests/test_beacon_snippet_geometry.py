"""U07 own-block geometry witnesses; fixtures are quoted physical line lists.

The span endpoint/target/outcome matrix is completed by the next U07 leg.
These tests exercise the production context adapters, not a second parser.
"""
import pytest
import hashlib
import json
from functools import wraps
from pathlib import Path

import beacon_obtain_code_snippet as bocs
from beacon_source import read_source_snapshot


CONTEXT_READERS = {
    "python": bocs._python_comment_block_span,
    "shell": bocs._sh_comment_block_span,
    "yaml": bocs._yaml_comment_block_span,
    "sql": bocs._sql_comment_block_span,
    "js_ts": bocs._comment_block_span_js,
    "markdown": bocs._markdown_comment_block_span,
}
SUFFIX = {"python": ".py", "shell": ".sh", "yaml": ".yaml", "sql": ".sql",
          "js_ts": ".js", "markdown": ".md"}


def _comment(language, text):
    if language == "markdown":
        return "<!-- " + text + " -->"
    prefix = "//" if language == "js_ts" else "--" if language == "sql" else "#"
    return prefix + (" " + text if text else "")


def _block(language, bid, *, close=False, complete=True):
    body = [("@beacon-close[" if close else "@beacon["), "id=" + bid + ","]
    if not close:
        body += ["kind=ast,", "comment=Reads [ap:WINDOW] without cutting the block,", "slice_labels=carto-fwd-source,"]
    if complete:
        body += ["]"]
    if language == "markdown":
        return ["<!--", *body, "-->"]
    return [_comment(language, row) for row in body]


@pytest.mark.parametrize("language", CONTEXT_READERS)
@pytest.mark.parametrize("neighbour", ["opening", "closing", "stray_bracket", "incomplete"])
def test_context_includes_own_block_not_neighbour(tmp_path, language, neighbour):
    """Before: below-only context cut the own opener or swallowed foreign fields."""
    foreign = (_block(language, "foreign@0", close=neighbour == "closing",
                      complete=neighbour != "incomplete")
               if neighbour != "stray_bracket" else [_comment(language, "]")])
    prose = [_comment(language, "ordinary prose"), ""]
    own = _block(language, "own@0")
    following = [_comment(language, "below context"), "real_code"]
    lines = foreign + prose + own + following
    path = tmp_path / ("source" + SUFFIX[language])
    path.write_bytes(("\n".join(lines) + "\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    observed = bocs._read_lines(str(path))
    opener = len(foreign + prose) + (2 if language == "markdown" else 1)
    top, bottom = CONTEXT_READERS[language](observed, opener)
    # With no terminator/wrapper, the shared record owns the intervening
    # comment rows too. They are not reclassified as this beacon's prose.
    expected_top = (len(foreign + prose) + 1
                    if neighbour == "incomplete" and language != "markdown"
                    else len(foreign) + 1)
    assert top == expected_top
    assert bottom == len(lines) - 1
    assert top <= opener <= len(foreign + prose + own) <= bottom
    # The foreign metadata is wholly out, not just its opener.
    assert "foreign@0" not in "\n".join(observed[top - 1:bottom])
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)

    # Same-file independent positive control, after a real-code boundary.
    clean = _block(language, "clean@0")
    path.write_bytes(("\n".join(lines + clean + ["other_code"]) + "\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    observed = bocs._read_lines(str(path))
    clean_opener = len(lines) + (2 if language == "markdown" else 1)
    a, z = CONTEXT_READERS[language](observed, clean_opener)
    assert (a, z) == (len(lines) + 1, len(lines) + len(clean))
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("separator", ["\f", "\v", "\x85", "\u2028", "\u2029"])
def test_read_lines_matches_snapshot_physical_lines(tmp_path, separator):
    """Before: str.splitlines invented a source line before the beacon."""
    path = tmp_path / "physical.py"
    lines = ["# prefix" + separator + "not another physical line", *_block("python", "own@0"),
             "def own():", "    return 1", "", "def neighbour():", "    return 2"]
    path.write_bytes(b"\xef\xbb\xbf" + ("\r\n".join(lines) + "\r\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    observed = bocs._read_lines(str(path))
    assert observed == list(read_source_snapshot(path).physical_lines) == lines
    assert observed[1] == "# @beacon["
    assert CONTEXT_READERS["python"](observed, 2) == (1, 7)
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)


def test_python_public_read_keeps_full_ap_comment_block_and_body(tmp_path):
    """Before: the window began below its opener at the ] after an AP handle."""
    path = tmp_path / "own.py"
    lines = [*_block("python", "own@0"), "# below-only context", "def own():",
             "    return 42", "", "def neighbour():", "    return 7"]
    path.write_bytes(("\n".join(lines) + "\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    result = bocs.get_snippet_data(str(path), "own@0", 0)
    assert (result[3], result[4], result[5]) == (1, 9, 1)
    assert result[2][result[4] - 1] == "    return 42"
    assert "neighbour" not in "\n".join(result[2][result[3] - 1:result[4]])
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)


def test_js_url_star_sequence_does_not_supply_context(tmp_path):
    """U01's literal-aware evidence is consumed, without a bocs-side mask."""
    path = tmp_path / "url.js"
    foreign = _block("js_ts", "foreign@0")
    lines = ["const old = 'https://*.example.com/*';", "", *foreign, *_block("js_ts", "own@0"),
             "function own() {", "  return 1;", "}"]
    path.write_bytes(("\n".join(lines) + "\n").encode())
    before = path.read_bytes(), path.stat().st_mtime_ns
    opener = 3 + len(foreign)
    assert bocs._comment_block_span_js(bocs._read_lines(str(path)), opener) == (opener, opener + 5)
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)


def test_frozen_corpus_own_block_tops_and_unchanged_endpoints(tmp_path, monkeypatch):
    """All 258 named non-test repairs, 25 closed-span tops, and every other row.

    The close display endpoint is intentionally still the baseline convention,
    pending the closed-span wording ruling recorded in U07's leg report. No
    open-only EOF repair is claimed by this first, independent geometry slice.
    """
    corpus = Path(__file__).with_name("beacon_robustness_corpus")
    area = corpus / "area10"
    frozen = json.loads((area / "area10_window_rows.json").read_text())
    manifest = json.loads((area / "area10_manifest.json").read_text())
    corrections = {(r["file"], r["id"]): r for r in manifest["row_map"]}
    assert len(corrections) == 261
    assert sum(not r["tests"] for r in corrections.values()) == 258
    closed = {(r["file"], r["id"]) for r in frozen["spans"] if r["W"] is not None}
    assert sum(k in closed and not r["tests"] for k, r in corrections.items()) == 25

    literal_ids = {
        "tests/test_agent_kit_build.py": [
            "demo@LIMIT", "demo@Registry.register", "demo@Store", "demolition@Store.drop",
            "demo@serve", "demo@serve.handle", "demo@fetch", "demo@limits", "demo@quiet",
            "demo@deep", "demo@build", "demo@service",
        ],
        "tests/test_carto_dry_run_byte_purity.py": ["second"],
        "tests/test_repository_view_source_fidelity.py": [
            "rvw3@doc-example", "rvw3@beacon-example", "rvw4@leading-ast", "rvw4@leading-md",
            "rvw4@leading-beacon", "rvw4@leading-md-ctx",
        ],
    }
    excluded = {(file, bid) for file, ids in literal_ids.items() for bid in ids}
    assert len(excluded) == 19
    assert {k for k, r in corrections.items() if r["tests"]} <= excluded
    mask_tops = {
        ("workflowy-glimpse-cache/background.js", "auto-beacon@clearReconnectTimer-04hv"): 383,
        ("workflowy-glimpse-cache/background.js", "auto-beacon@scheduleReconnect-ojt9"): 396,
        ("workflowy-glimpse-cache/background.js", "auto-beacon@connectWebSocket-zwgn"): 410,
    }
    paths = {}
    for relative, entry in manifest["file_index"].items():
        raw = (corpus / entry["frozen_source"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        paths[relative] = path

    # Memoize only pure outline/block parses for this immutable frozen corpus.
    # The production window API, its actual close/context readers and every
    # source read still run for every row. Exact source inputs key the memo;
    # nothing is substituted for the production geometry under assertion.
    def memo_parser(parser):
        cache = {}

        @wraps(parser)
        def cached(arg, *args, **kwargs):
            if args or kwargs:
                return parser(arg, *args, **kwargs)
            key = arg if isinstance(arg, str) else tuple(arg)
            if key not in cache:
                cache[key] = parser(arg)
            return cache[key]
        return cached

    for name in ("parse_file_outline", "parse_js_ts_outline", "parse_python_beacon_blocks",
                 "parse_js_beacon_blocks", "parse_markdown_beacon_blocks"):
        monkeypatch.setattr(bocs.nexus_map_codebase, name,
                            memo_parser(getattr(bocs.nexus_map_codebase, name)))
    repaired, missing, deltas = set(), set(), set()
    for row in frozen["rows"]:
        key = row["file"], row["id"]
        path = paths[row["file"]]
        before = path.read_bytes(), path.stat().st_mtime_ns
        try:
            result = bocs.get_snippet_data(str(path), row["id"], 0)
        except RuntimeError as error:
            assert key in excluded, (key, str(error))
            assert row["id"] in str(error) and path.name in str(error)
            missing.add(key)
        else:
            assert key not in excluded, key
            top = mask_tops.get(key, corrections.get(key, {}).get("new_top", row["core"][0]))
            assert [result[3], result[4]] == [top, row["core"][1]], key
            assert result[5] == row["beacon_line"], key
            assert result[3] <= row["cl"] <= row["pend"] <= result[4], key
            if key in corrections and not row["tests"]:
                repaired.add(key)
            if [result[3], result[4]] != row["core"]:
                deltas.add(key)
        finally:
            assert before == (path.read_bytes(), path.stat().st_mtime_ns), key
    assert len(frozen["rows"]) == 1603
    assert len(repaired) == 258
    assert missing == excluded
    assert deltas == repaired | set(mask_tops)
