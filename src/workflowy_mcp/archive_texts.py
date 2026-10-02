"""Exact user-facing archive texts (Archive Reads, MasterSpec §5).

ONE definition site: every user-visible archive text is produced here and
nowhere else — no other module spells any of them.  Unit 2 carries §5.1
(the banner), §5.2 (the write refusals), §5.3 (the other refusals) and
§5.4 (the light hint); §5.6 arrived with Unit 1; the footer (§5.5) and the
describe texts (§5.7–§5.12) arrive with Unit 3.  ``{path}`` is the archive
file's absolute path as the store listed it; ``{exported_at}`` the archive
block's ``exported_at`` verbatim; ``{handle}`` the handle exactly as the
caller supplied it; ``{verb}`` the canonical operation name.
"""

from __future__ import annotations

# §5.2.2 — the how-to-copy sentences, appended to the §5.2.1 text (Axiom 5,
# [ap:JSFXFV] E1).  Leading space: they are appended to the sentence text
# verbatim, one more sentence in the same line.
EXTRACT_COPY_SENTENCE = (
    " To copy its text into Workflowy, read it (node.read and "
    "anchor.point.read serve archived nodes), then capture it "
    "(anchor.point.capture with content)."
)

PROMOTE_COPY_SENTENCE = (
    " To copy it into Workflowy instead, promote it with mode='derivative' "
    "(a copy with fresh AP-IDs; the archive is untouched), or read it and "
    "capture it."
)


def banner_line(archive_file: str, exported_at: str) -> str:
    """§5.1 — one line per archive file that answered at least one handle."""

    return (
        "⚠️⚠️⚠️ ARCHIVED NODE: NOT IN WORKFLOWY. Served read-only from "
        f"export file {archive_file} (exported {exported_at}). Tell the human."
    )


def archived_node_read_only_text(
    verb: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.2.1 — a write aimed at the archived node itself."""

    return (
        f"{verb}: {handle} is an ARCHIVED node, not in Workflowy: it lives "
        f"read-only in export file {archive_file} (exported {exported_at}). "
        "Archived nodes are never changed. No action was taken."
    )


def archived_parent_read_only_text(
    verb: str, role: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.2.3 — an archived parent or destination (``role``: parent|destination)."""

    return (
        f"{verb}: the {role} {handle} is an ARCHIVED node, not in Workflowy "
        f"(export file {archive_file}, exported {exported_at}); nothing can "
        f"be created, moved or promoted under an archived node. Choose a "
        f"live {role}. No action was taken."
    )


def archived_export_refusal_text(
    verb: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.3.1 — ``node.export`` aimed at an archived root."""

    return (
        f"{verb}: {handle} is already archived: it lives in export file "
        f"{archive_file} (exported {exported_at}) and is not in Workflowy, "
        "so it cannot be exported again. Copy that file instead. No file "
        "was written."
    )


def archived_sink_refusal_text(
    verb: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.3.2 — a sink (``output_file`` / ``push_to_modal``) on a read whose
    handle is archived."""

    return (
        f"{verb}: {handle} is an ARCHIVED node (export file {archive_file}, "
        f"exported {exported_at}); archived material is never written to a "
        "file or pushed to the modal. Call again without output_file / "
        "push_to_modal to read it."
    )


def archived_purge_preview_text(
    verb: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.3.3 — a purge preview aimed at an archived root."""

    return (
        f"{verb}: {handle} is an ARCHIVED node (export file {archive_file}, "
        f"exported {exported_at}); archives are never part of a tag purge. "
        "Nothing was previewed."
    )


def archived_no_context_text(
    verb: str, handle: str, archive_file: str, exported_at: str
) -> str:
    """§5.3.4 — a not-found site with no operation context (a WebSocket
    handler, a legacy-profile tool); ``verb`` is the site's existing label."""

    return (
        f"{verb}: {handle} is an ARCHIVED node (export file {archive_file}, "
        f"exported {exported_at}); archived nodes are served only by the "
        "MCP read verbs. No action was taken."
    )


# ---------------------------------------------------------------------------
# §5.4 — the light hint (AP-shaped handles only; UUID-shaped misses keep
# today's text exactly, per [ap:O8R74F]).
# ---------------------------------------------------------------------------


def ap_hint_no_folder() -> str:
    """§5.4 state A — no archive folder configured."""

    return (
        "(no node carries this AP-ID; if part of this tree has been "
        "exported, it may live in an export file: no archive folder is "
        "configured, so none was searched)"
    )


def ap_hint_not_found(active_count: int, folder: str) -> str:
    """§5.4 state B — searched, not found."""

    return (
        "(no node carries this AP-ID, in Workflowy or in the "
        f"{active_count} active archive(s) in {folder})"
    )


def ap_hint_unreadable(folder: str) -> str:
    """§5.4 state C — the folder could not be fully read."""

    return (
        "(no node carries this AP-ID in Workflowy; the archive folder "
        f"{folder} could not be fully read, so archives may be missing: "
        "system(verb='archives.list') shows why)"
    )


def ap_hint_beacon() -> str:
    """§5.4 — the beacon family's line (it never consults the store)."""

    return (
        "(no node carries this AP-ID in live Workflowy; beacon never reads "
        "export archives: node.resolve or anchor.point.resolve read them)"
    )


def ap_core_collision_text(core: str, archive_file: str) -> str:
    """§5.6 — an explicit ``ap_id`` whose core an archive already carries."""

    return (
        f"AP-ID [ap:{core}] is already carried by an archived node "
        f"(export file {archive_file}); choose another."
    )
