"""Shared RFC 8785 canonical JSON and self-hash primitives.

This package provides one RFC 8785 canonical JSON implementation and one
top-level self-hashing rule, so callers cannot drift apart on numbers,
Unicode, key order or null handling.

Callers must import these functions rather than re-implementing
canonicalization or hashing locally.

This package performs no I/O, no network requests and no telemetry export.
"""

from __future__ import annotations

from lib.telemetry_export.canonical_json import (
    MAX_SAFE_INTEGER,
    MIN_SAFE_INTEGER,
    SELF_HASH_FIELDS,
    CanonicalizationError,
    canonical_json_bytes,
    canonical_sha256,
    compute_self_hash,
    verify_self_hash,
)

__all__ = [
    'CanonicalizationError',
    'MAX_SAFE_INTEGER',
    'MIN_SAFE_INTEGER',
    'SELF_HASH_FIELDS',
    'canonical_json_bytes',
    'canonical_sha256',
    'compute_self_hash',
    'verify_self_hash',
]
