"""Data-only source observations and successful-map identity.

FILE-note grammar stays in api_client_nexus. This module owns no persistent
cache, graph authority, timer or source writer. Callers join it off-loop.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import importlib
from importlib import metadata
import inspect
import json
import os
import re
import sys
from types import CodeType


def _digest(value):
    return hashlib.sha256(json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _literal(value):
    """Stable literal/code identity, never an address or source location."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, CodeType):
        return {
            "code": value.co_code.hex(),
            "constants": [_literal(None if i == 0 and isinstance(item, str) else item)
                          for i, item in enumerate(value.co_consts)],
            "names": value.co_names, "variables": value.co_varnames,
            "free": value.co_freevars, "cells": value.co_cellvars,
            "args": (value.co_argcount, value.co_posonlyargcount, value.co_kwonlyargcount),
            "flags": value.co_flags,
            "exceptions": getattr(value, "co_exceptiontable", b"").hex(),
        }
    if isinstance(value, (tuple, list)):
        return [_literal(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_literal(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, dict):
        return {str(key): _literal(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern, "flags": value.flags}
    if isinstance(value, (staticmethod, classmethod)):
        value = value.__func__
    value = inspect.unwrap(value) if callable(value) else value
    if inspect.isfunction(value):
        return {"function": _literal(value.__code__),
                "defaults": _literal(value.__defaults__), "keywords": _literal(value.__kwdefaults__)}
    if inspect.isclass(value):
        return {"class": value.__qualname__, "members": {
            name: _literal(item) for name, item in sorted(vars(value).items())
            if isinstance(item, (staticmethod, classmethod)) or inspect.isfunction(item)
        }}
    return {"type": f"{type(value).__module__}.{type(value).__qualname__}"}


_DOMAIN_MODULES = (
    "nexus_map_codebase", "beacon_source", "beacon_mutation_contract",
    "beacon_edits", "beacon_findings", "workflowy_mcp.carto_refresh",
)
_SELECTED_SYMBOLS = {
    "workflowy_mcp.beacon_refresh_support": (
        "prepare_beacon_source", "beacon_refresh_projection", "_parse_errors", "_BEACON_LANGUAGE_BY_EXT",
    ),
    "workflowy_mcp.client.api_client_nexus": (
        "_file_note_header", "_merge_file_note_header", "_prepare_carto_source_file",
        "_plan_carto_file_refresh", "_carto_creation_values",
        "WorkFlowyClientNexus.refresh_file_node_beacons",
        "WorkFlowyClientNexus.refresh_folder_cartographer_sync",
    ),
    "workflowy_mcp.client.carto_reconcile_cpu": ("_reconcile_steps", "reconcile_node_content"),
    "workflowy_mcp.cache_index": ("node_priority_key",),
    "markdown_roundtrip": ("_unfence_sentinel_note",),
}


# @beacon[
#   id=carto-refresh@mapping-version,
#   role=cartographer_mapping_version,
#   slice_labels=carto-refresh,ra-carto-jobs,
#   kind=ast,
#   comment=Fingerprints loaded mapping code and literal schema inputs once without source reads, deployment paths or unrelated client code; parser and Python versions join the same stable identity.,
# ]
@lru_cache(maxsize=1)
def cartographer_mapping_version():
    """One semantic version per loaded daemon, independent of checkout paths."""
    inputs = {}
    for name in _DOMAIN_MODULES:
        module = importlib.import_module(name)
        inputs[name] = {
            key: _literal(value) for key, value in sorted(vars(module).items())
            if ((inspect.isfunction(inspect.unwrap(value)) or inspect.isclass(value))
                and getattr(value, "__module__", None) == module.__name__)
            or (key.isupper() and not key.endswith(("_MEMO", "_LOCK"))
                and not key.startswith("DEBUG_"))
        }
    for name, symbols in _SELECTED_SYMBOLS.items():
        module = importlib.import_module(name)
        selected = {}
        for symbol in symbols:
            value = module
            for part in symbol.split("."):
                value = getattr(value, part)
            selected[symbol] = _literal(value)
        inputs[name] = selected
    inputs["python"] = (sys.implementation.name, tuple(sys.version_info[:3]))
    packages = {}
    for name in ("markdown-it-py", "mdformat", "tree-sitter", "tree-sitter-language-pack"):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    inputs["packages"] = packages
    return _digest(inputs)


def source_path_digest(path):
    """Native canonical spelling preserves case-only file renames."""
    return hashlib.sha256(os.path.normpath(os.path.realpath(path)).encode("utf-8")).hexdigest()


def _tree_digest(rows):
    return _digest(rows)


# @beacon[
#   id=carto-refresh@desired-tree-digest,
#   role=desired_tree_digest,
#   slice_labels=carto-refresh,ra-reconcile,
#   kind=ast,
#   comment=Projects the completed desired tree using returned UUIDs, desired parent edges and sibling order plus the shared reconcile text semantics; never trusts transition-cache priorities or invents missing IDs.,
# ]
def desired_tree_digest(children, file_node_id):
    from .client.carto_reconcile_cpu import reconcile_node_content
    rows = []
    seen = {str(file_node_id)}

    def walk(nodes, parent):
        for rank, node in enumerate(nodes):
            identifier = node.get("id")
            if not identifier or str(identifier) in seen:
                return False
            identifier = str(identifier)
            seen.add(identifier)
            rows.append((identifier, str(parent), rank, *reconcile_node_content(node)))
            if not walk(node.get("children") or [], identifier):
                return False
        return True

    return _tree_digest(sorted(rows)) if walk(children, file_node_id) else None


# @beacon[
#   id=carto-refresh@current-tree-digest,
#   role=current_tree_digest,
#   slice_labels=carto-refresh,ra-reconcile,
#   kind=ast,
#   comment=Projects current exported descendants into actual sibling ranks and the shared reconcile name/note semantics; excludes root prose, timestamps, completion and layout while retaining every descendant.,
# ]
def current_tree_digest(flat_nodes, file_node_id):
    from .cache_index import node_priority_key
    from .client.carto_reconcile_cpu import reconcile_node_content
    children = {}
    for node in flat_nodes:
        identifier = node.get("id")
        if identifier and str(identifier) != str(file_node_id):
            parent = node.get("parent_id") or node.get("parentId")
            children.setdefault(str(parent), []).append(node)
    rows, seen = [], {str(file_node_id)}

    def walk(parent):
        for rank, node in enumerate(sorted(children.get(str(parent), ()), key=node_priority_key)):
            identifier = str(node["id"])
            if identifier in seen:
                return False
            seen.add(identifier)
            rows.append((identifier, str(parent), rank, *reconcile_node_content(node)))
            if not walk(identifier):
                return False
        return True

    return _tree_digest(sorted(rows)) if walk(file_node_id) and len(seen) == 1 + sum(map(len, children.values())) else None


# @beacon[
#   id=carto-refresh@observe-source,
#   role=observe_carto_source,
#   slice_labels=carto-refresh,carto-fwd-source,
#   kind=ast,
#   comment=Reads source bytes once and compares the successful header receipt with current topology, mapping semantics and native path identity; returns the same observation for a needed map without a verification reread.,
# ]
def observe_carto_source(path, flat_nodes, file_node_id, header):
    observation = {"raw_bytes": None, "error": None, "sha256": None,
                   "mapping_version": cartographer_mapping_version(), "unchanged": False}
    try:
        with open(os.path.realpath(path), "rb") as stream:
            raw = stream.read()
    except OSError as error:
        observation["error"] = error
        return observation
    observation["raw_bytes"] = raw
    observation["sha256"] = hashlib.sha256(raw).hexdigest()
    receipt = header.get("receipt") if header else None
    if isinstance(receipt, dict):
        observation["unchanged"] = (
            receipt.get("schema") == 1
            and receipt.get("source_sha256") == observation["sha256"]
            and receipt.get("mapping_version") == observation["mapping_version"]
            and receipt.get("source_path_sha256") == source_path_digest(path)
            and receipt.get("line_count") == header.get("line_count")
            and receipt.get("tree_sha256") is not None
            and receipt.get("tree_sha256") == current_tree_digest(flat_nodes, file_node_id)
        )
    return observation


def mapping_receipt(children, file_node_id, path, source_sha256, line_count, version,
                    *, projection, complete, seed_report=None):
    seed_report = seed_report or {}
    if (not complete or projection.get("state") != "valid"
            or projection.get("retained_uuids") or projection.get("retained_sections")
            or projection.get("ambiguous_count")
            or seed_report.get("ambiguous_count") or seed_report.get("preserve_count")
            or seed_report.get("preserve_ids") or seed_report.get("error")):
        return None
    tree_hash = desired_tree_digest(children, file_node_id)
    if tree_hash is None or source_sha256 is None or line_count is None:
        return None
    return {"schema": 1, "source_sha256": source_sha256, "mapping_version": version,
            "source_path_sha256": source_path_digest(path), "tree_sha256": tree_hash,
            "line_count": line_count}
