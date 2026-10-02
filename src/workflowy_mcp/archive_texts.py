"""Exact user-facing archive texts (Archive Reads, MasterSpec §5).

ONE definition site: every user-visible archive text is produced here and
nowhere else — no other module spells any of them.  Unit 1 carries only the
AP-ID collision text (§5.6); the banner, the write refusals, the light hint
and the footer arrive with Units 2 and 3.
"""

from __future__ import annotations


def ap_core_collision_text(core: str, archive_file: str) -> str:
    """§5.6 — an explicit ``ap_id`` whose core an archive already carries."""

    return (
        f"AP-ID [ap:{core}] is already carried by an archived node "
        f"(export file {archive_file}); choose another."
    )
