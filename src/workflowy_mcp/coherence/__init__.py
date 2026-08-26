"""Workflowy Mutation Coherence foundation (S01).

Dependency-light, versioned, fail-closed coherence contracts and
primitives: account-scoped paths and mutexing, strict on-disk schemas,
durable manifest/journal publication, one canonical cache-node codec, pure
field-authority reducers, the immutable-view/copy-on-write contract, and a
reusable multi-process fault harness.

S01 establishes contracts and primitives ONLY.  It does not migrate
production cache consumers, publish full-refresh epochs, enforce dirty
barriers, acquire mutation leases, or wire CRUD mutations into journaling.

Importing this package must not instantiate ``ServerConfig``, require
credentials, start FastMCP, connect to the broker, or create files.

Only the stable primitives later sessions need are exported here; internal
parsing helpers remain private to their modules.
"""

from __future__ import annotations

from .cache_view import CacheView, CacheViewPublisher
from .canonical_node import (
    CANONICAL_KEYS,
    MISSING,
    IngestionProfile,
    canonicalize_cache_node,
    canonicalize_nodes_export,
    merge_canonical_cache_node,
)
from .durable_io import DurableFileOps, atomic_write_json_durable
from .effects import (
    CHILD_ORDER,
    NODE_CREATE,
    NODE_FIELDS,
    NODE_PARENTAGE,
    TOMBSTONE,
    ApplicationMode,
    SemanticEffect,
    apply_journal_transaction,
    apply_semantic_effects,
    effect_from_dict,
    synthetic_priority_ranks,
    validate_transaction_effects,
)
from .errors import (
    CacheViewError,
    CoherenceAccountMismatchError,
    CoherenceError,
    CoherenceLockError,
    CoherenceSchemaError,
    CoherenceStateMissingError,
    EffectApplicationError,
    EffectValidationError,
    JournalIntegrityError,
    JournalPublicationError,
    ManifestConflictError,
    UnsupportedCoherenceSchemaError,
)
from .journal_store import append_journal_transaction, inspect_journal
from .paths import (
    CoherencePaths,
    coherence_lock,
    coherence_lock_async,
    coherence_paths,
    ensure_coherence_directories,
    journal_record_filename,
    parse_journal_record_filename,
    validate_account_scope_id,
)
from .schema import (
    SCHEMA_VERSION,
    CoherenceManifest,
    DirtyBarrierState,
    ExternalDirtState,
    JournalProducer,
    JournalTransaction,
    VerificationEvidence,
    initialize_manifest_if_absent,
    manifest_with_updates,
    new_bootstrap_manifest,
    new_epoch_id,
    new_transaction_id,
    read_external_dirt,
    read_manifest,
    utc_now,
    write_external_dirt,
    write_manifest,
)

__all__ = [
    "CANONICAL_KEYS",
    "CHILD_ORDER",
    "MISSING",
    "NODE_CREATE",
    "NODE_FIELDS",
    "NODE_PARENTAGE",
    "SCHEMA_VERSION",
    "TOMBSTONE",
    "ApplicationMode",
    "CacheView",
    "CacheViewError",
    "CacheViewPublisher",
    "CoherenceAccountMismatchError",
    "CoherenceError",
    "CoherenceLockError",
    "CoherenceManifest",
    "CoherencePaths",
    "CoherenceSchemaError",
    "CoherenceStateMissingError",
    "DirtyBarrierState",
    "DurableFileOps",
    "EffectApplicationError",
    "EffectValidationError",
    "ExternalDirtState",
    "IngestionProfile",
    "JournalIntegrityError",
    "JournalProducer",
    "JournalPublicationError",
    "JournalTransaction",
    "ManifestConflictError",
    "SemanticEffect",
    "UnsupportedCoherenceSchemaError",
    "VerificationEvidence",
    "append_journal_transaction",
    "apply_journal_transaction",
    "apply_semantic_effects",
    "atomic_write_json_durable",
    "canonicalize_cache_node",
    "canonicalize_nodes_export",
    "coherence_lock",
    "coherence_lock_async",
    "coherence_paths",
    "effect_from_dict",
    "ensure_coherence_directories",
    "initialize_manifest_if_absent",
    "inspect_journal",
    "journal_record_filename",
    "manifest_with_updates",
    "merge_canonical_cache_node",
    "new_bootstrap_manifest",
    "new_epoch_id",
    "new_transaction_id",
    "parse_journal_record_filename",
    "read_external_dirt",
    "read_manifest",
    "synthetic_priority_ranks",
    "utc_now",
    "validate_account_scope_id",
    "validate_transaction_effects",
    "write_external_dirt",
    "write_manifest",
]
