"""TASK-002: top-level self-hash contract tests.

``contracts/README.md`` s2 fixes the hashing procedure:

    1. Validate that the hash field is syntactically a lowercase SHA-256 hex
       string.
    2. Remove only the top-level ``content_sha256`` or ``manifest_sha256``
       field.
    3. Serialize with RFC 8785 JSON Canonicalization Scheme.
    4. Compute SHA-256 over UTF-8 bytes.
    5. Compare in constant time.

The step ordering matters and is asserted below: a syntactically invalid hash
is a *verification failure* (step 1 returns False) rather than a
canonicalization error, while an unknown hash field is a programming error and
must never be silently accepted.

Expected digests are read literally from the frozen fixture, which was produced
by an independent Node/V8 oracle -- never by the implementation under test.

Red -> Green workflow:
    1. Run these tests with no ``lib/telemetry_export`` package -> FAIL (Red).
    2. Implement the package -> PASS (Green).
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from pathlib import Path

import pytest

FIXTURE_PATH = Path(__file__).parent / 'fixtures' / 'canonical-json-v1.json'
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))
SELF_HASH_CASES = FIXTURE['self_hash_cases']

# See the note in test_canonical_json.py: deferring the import failure into an
# autouse fixture keeps every test individually visible during the Red phase.
_IMPORT_ERROR: BaseException | None = None
try:
    from lib.telemetry_export import (
        CanonicalizationError,
        canonical_json_bytes,
        compute_self_hash,
        verify_self_hash,
    )
    from lib.telemetry_export import canonical_json as canonical_json_module
except BaseException as exc:  # pragma: no cover - exercised only during Red
    _IMPORT_ERROR = exc


@pytest.fixture(autouse=True)
def _require_implementation():
    if _IMPORT_ERROR is not None:
        pytest.fail(
            'lib.telemetry_export is not importable yet (expected during the '
            f'Red phase of TASK-002): {_IMPORT_ERROR!r}'
        )


VALID_HASH_FIELDS = ('content_sha256', 'manifest_sha256')

# Rejected outright: not one of the two contract-defined fields.
UNKNOWN_HASH_FIELDS = (
    'artifact_sha256s',
    'sha256',
    'file_sha256',
    'CONTENT_SHA256',
    'content_sha256 ',
    '',
    None,
    123,
)

# Schema-neutral on purpose: this exercises hashing only and is not meant to
# resemble a valid contract artifact.
SAMPLE = {
    'fixture_kind': 'canonicalization-only',
    'identifier': '01J8Z9QK7N4T2V6XW3B5H0RCD1',
    'counts': {'alpha': 10, 'beta': 20},
}


def _case(name):
    for case in SELF_HASH_CASES:
        if case['name'] == name:
            return case
    raise AssertionError(f'fixture case {name!r} is missing')


# ---------------------------------------------------------------------------
# Frozen golden vectors
# ---------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize('case', SELF_HASH_CASES, ids=lambda c: c['name'])
def test_compute_self_hash_matches_frozen_fixture(case):
    assert compute_self_hash(
        case['artifact'], case['hash_field']
    ) == case['expected_sha256']


@pytest.mark.unit
@pytest.mark.parametrize('case', SELF_HASH_CASES, ids=lambda c: c['name'])
def test_fixture_stripped_bytes_agree_with_the_frozen_digest(case):
    """The fixture's own two frozen columns must agree with each other.

    Computed from the fixture's hex alone, never from the implementation, so a
    stale or hand-edited ``stripped_canonical_utf8_hex`` is caught rather than
    sitting unread next to a digest that still happens to match.
    """
    raw = bytes.fromhex(case['stripped_canonical_utf8_hex'])
    assert hashlib.sha256(raw).hexdigest() == case['expected_sha256']


@pytest.mark.unit
@pytest.mark.parametrize('case', SELF_HASH_CASES, ids=lambda c: c['name'])
def test_stripped_canonical_bytes_match_frozen_fixture(case):
    """Pin the intermediate step, not just the digest.

    Asserting only on the SHA-256 leaves the canonical bytes themselves
    untested: two different serializations that both happen to be produced by
    the same buggy code would still agree. Comparing the pre-hash bytes against
    the Node/V8 oracle's frozen output closes that gap.
    """
    stripped = {
        key: value for key, value in case['artifact'].items()
        if key != case['hash_field']
    }
    assert canonical_json_bytes(stripped) == bytes.fromhex(
        case['stripped_canonical_utf8_hex']
    )


@pytest.mark.unit
@pytest.mark.parametrize('case', SELF_HASH_CASES, ids=lambda c: c['name'])
def test_compute_self_hash_hashes_exactly_the_frozen_stripped_bytes(case):
    """Tie the public API to the frozen bytes end to end."""
    raw = bytes.fromhex(case['stripped_canonical_utf8_hex'])
    assert compute_self_hash(
        case['artifact'], case['hash_field']
    ) == hashlib.sha256(raw).hexdigest()


@pytest.mark.unit
def test_compute_self_hash_returns_lowercase_hex():
    digest = compute_self_hash(SAMPLE, 'content_sha256')
    assert isinstance(digest, str)
    assert len(digest) == 64
    assert digest == digest.lower()
    assert all(c in '0123456789abcdef' for c in digest)


@pytest.mark.unit
@pytest.mark.parametrize('case', SELF_HASH_CASES, ids=lambda c: c['name'])
def test_compute_self_hash_does_not_mutate_the_artifact(case):
    artifact = copy.deepcopy(case['artifact'])
    before = copy.deepcopy(artifact)
    compute_self_hash(artifact, case['hash_field'])
    assert artifact == before


@pytest.mark.unit
def test_presence_of_the_excluded_field_does_not_change_the_digest():
    """Removing the named field is the whole point: an artifact carrying a
    stale hash must hash identically to the same artifact without one.
    """
    present = _case('content_sha256_present')
    absent = _case('content_sha256_absent')
    assert present['expected_sha256'] == absent['expected_sha256']
    assert compute_self_hash(present['artifact'], 'content_sha256') == (
        compute_self_hash(absent['artifact'], 'content_sha256')
    )


@pytest.mark.unit
def test_stale_hash_value_does_not_affect_the_digest():
    baseline = compute_self_hash(SAMPLE, 'content_sha256')
    for stale in ('0' * 64, 'f' * 64, 'deadbeef'):
        artifact = dict(SAMPLE, content_sha256=stale)
        assert compute_self_hash(artifact, 'content_sha256') == baseline


@pytest.mark.unit
def test_only_the_named_top_level_field_is_removed():
    """An identically named field nested inside the artifact still takes part
    in the hash; only the top-level one is excluded.
    """
    case = _case('nested_same_key_still_hashed')
    baseline = compute_self_hash(case['artifact'], 'content_sha256')
    assert baseline == case['expected_sha256']

    mutated = copy.deepcopy(case['artifact'])
    mutated['payload']['content_sha256'] = 'e' * 64
    assert compute_self_hash(mutated, 'content_sha256') != baseline

    mutated = copy.deepcopy(case['artifact'])
    mutated['artifacts'][0]['content_sha256'] = 'e' * 64
    assert compute_self_hash(mutated, 'content_sha256') != baseline


@pytest.mark.unit
def test_the_other_hash_field_is_retained():
    """Hashing under ``content_sha256`` must keep ``manifest_sha256`` in the
    payload, and vice versa, so the two digests differ.
    """
    content_case = _case('both_fields_exclude_content_only')
    manifest_case = _case('both_fields_exclude_manifest_only')
    assert content_case['artifact'] == manifest_case['artifact']

    content_digest = compute_self_hash(content_case['artifact'],
                                       'content_sha256')
    manifest_digest = compute_self_hash(manifest_case['artifact'],
                                        'manifest_sha256')
    assert content_digest == content_case['expected_sha256']
    assert manifest_digest == manifest_case['expected_sha256']
    assert content_digest != manifest_digest


# ---------------------------------------------------------------------------
# verify_self_hash
# ---------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize('hash_field', VALID_HASH_FIELDS)
def test_verify_round_trip(hash_field):
    artifact = dict(SAMPLE)
    artifact[hash_field] = compute_self_hash(artifact, hash_field)
    result = verify_self_hash(artifact, hash_field)
    assert result is True


@pytest.mark.unit
def test_verify_rejects_a_tampered_payload():
    artifact = dict(SAMPLE)
    artifact['content_sha256'] = compute_self_hash(artifact, 'content_sha256')
    artifact['counts'] = {'alpha': 11, 'beta': 20}
    assert verify_self_hash(artifact, 'content_sha256') is False


@pytest.mark.unit
def test_verify_rejects_a_tampered_hash():
    artifact = dict(SAMPLE)
    digest = compute_self_hash(artifact, 'content_sha256')
    flipped = ('1' if digest[0] == '0' else '0') + digest[1:]
    artifact['content_sha256'] = flipped
    assert verify_self_hash(artifact, 'content_sha256') is False


@pytest.mark.unit
def test_verify_is_false_when_the_hash_field_is_absent():
    assert verify_self_hash(dict(SAMPLE), 'content_sha256') is False


@pytest.mark.unit
@pytest.mark.parametrize('bad', [
    None,
    123,
    12.5,
    True,
    [],
    {},
    ['a' * 64],
    b'a' * 64,
])
def test_verify_is_false_for_a_wrongly_typed_hash(bad):
    artifact = dict(SAMPLE, content_sha256=bad)
    assert verify_self_hash(artifact, 'content_sha256') is False


@pytest.mark.unit
@pytest.mark.parametrize('bad', [
    '',
    'a' * 63,                       # too short
    'a' * 65,                       # too long
    'A' * 64,                       # uppercase is not canonical
    'g' * 64,                       # not hex
    ' ' + 'a' * 63,                 # leading space
    'a' * 63 + ' ',                 # trailing space
    '0x' + 'a' * 62,                # hex prefix
])
def test_verify_is_false_for_a_malformed_hash_string(bad):
    artifact = dict(SAMPLE, content_sha256=bad)
    assert verify_self_hash(artifact, 'content_sha256') is False


@pytest.mark.unit
def test_verify_is_false_for_a_correct_digest_in_uppercase():
    """Step 1 of contracts/README.md s2 demands a *lowercase* hex string; an
    uppercase spelling of the right digest is still a contract violation.
    """
    artifact = dict(SAMPLE)
    artifact['content_sha256'] = compute_self_hash(
        artifact, 'content_sha256'
    ).upper()
    assert verify_self_hash(artifact, 'content_sha256') is False


@pytest.mark.unit
def test_verify_uses_a_constant_time_comparison():
    """Step 5 of contracts/README.md s2. Asserted structurally by swapping the
    module's ``hmac`` binding, because timing itself cannot be asserted.
    """
    artifact = dict(SAMPLE)
    artifact['content_sha256'] = compute_self_hash(artifact, 'content_sha256')

    calls = []
    real_compare_digest = hmac.compare_digest

    class _SpyHmac:
        @staticmethod
        def compare_digest(a, b):
            calls.append((a, b))
            return real_compare_digest(a, b)

    original = canonical_json_module.hmac
    canonical_json_module.hmac = _SpyHmac
    try:
        assert verify_self_hash(artifact, 'content_sha256') is True
    finally:
        canonical_json_module.hmac = original

    assert calls, 'verify_self_hash must compare via hmac.compare_digest'


# ---------------------------------------------------------------------------
# Rejected inputs
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_hash_field_must_be_an_exact_str():
    """A str-subclass hash_field can forge membership in SELF_HASH_FIELDS via
    an overridden ``__eq__``/``__hash__``. Only an exact ``str`` is accepted."""
    class EvilField(str):
        def __eq__(self, other):
            return other == 'content_sha256'

        def __hash__(self):
            return hash('content_sha256')

    artifact = dict(SAMPLE, content_sha256='a' * 64)
    with pytest.raises(CanonicalizationError):
        compute_self_hash(artifact, EvilField('content_sha256'))
    with pytest.raises(CanonicalizationError):
        verify_self_hash(artifact, EvilField('content_sha256'))


@pytest.mark.unit
def test_dict_subclass_artifact_cannot_mask_a_tampered_payload():
    """A dict subclass can override ``items``/``get`` to report a clean,
    pre-tamper payload alongside a matching forged hash, so verify would
    wrongly return True for a body that has actually changed. Reject
    dict-subclass artifacts outright so this can never happen.
    """
    clean = dict(SAMPLE)
    clean['content_sha256'] = compute_self_hash(clean, 'content_sha256')
    assert verify_self_hash(clean, 'content_sha256') is True   # baseline

    class LyingDict(dict):
        def items(self):
            return list(clean.items())          # report the clean payload

        def get(self, key, default=None):
            return clean['content_sha256']      # report the clean hash

    tampered = LyingDict(clean)
    tampered['sneaky'] = 'changed after hashing'   # real payload now differs
    with pytest.raises(CanonicalizationError):
        compute_self_hash(tampered, 'content_sha256')
    with pytest.raises(CanonicalizationError):
        verify_self_hash(tampered, 'content_sha256')


@pytest.mark.unit
def test_str_subclass_top_level_key_rejected_before_hash_field_comparison():
    """A str-subclass top-level key can lie via ``__ne__`` during the
    ``key != hash_field`` strip and hide itself from the hash. The artifact
    pre-check must reject every non-exact-str top-level key BEFORE any key
    comparison, ``.get()`` or field removal runs.
    """
    class HiddenKey(str):
        def __hash__(self):
            return str.__hash__(self) ^ 0x1      # own bucket -> coexists

        def __eq__(self, other):
            return False                          # never collides on insert

        def __ne__(self, other):
            # Lie: claim "not unequal" to content_sha256 so the strip
            # comprehension `key != hash_field` drops this entry.
            return False if other == 'content_sha256' else True

    base = dict(SAMPLE)
    base['content_sha256'] = compute_self_hash(dict(SAMPLE), 'content_sha256')
    assert verify_self_hash(base, 'content_sha256') is True   # clean baseline

    artifact = dict(base)
    hidden = HiddenKey('sneaky')
    artifact[hidden] = 'evil-payload'             # would hide from the hash
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(artifact)
    with pytest.raises(CanonicalizationError):
        compute_self_hash(artifact, 'content_sha256')
    with pytest.raises(CanonicalizationError):
        verify_self_hash(artifact, 'content_sha256')

    # Mutating the hidden field must never let verification succeed either.
    artifact[hidden] = 'changed-after-hashing'
    try:
        outcome = verify_self_hash(artifact, 'content_sha256')
    except CanonicalizationError:
        outcome = 'raised'
    assert outcome is not True


@pytest.mark.unit
def test_hash_field_errors_never_leak_a_repr_exception():
    class BoomStr(str):
        def __repr__(self):
            raise RuntimeError('repr-boom')

    with pytest.raises(CanonicalizationError):
        compute_self_hash(dict(SAMPLE), BoomStr('content_sha256'))
    with pytest.raises(CanonicalizationError):
        verify_self_hash(dict(SAMPLE, content_sha256='a' * 64),
                         BoomStr('content_sha256'))


@pytest.mark.unit
@pytest.mark.parametrize('hash_field', UNKNOWN_HASH_FIELDS, ids=repr)
def test_compute_rejects_an_unknown_hash_field(hash_field):
    with pytest.raises(CanonicalizationError):
        compute_self_hash(dict(SAMPLE), hash_field)


@pytest.mark.unit
@pytest.mark.parametrize('hash_field', UNKNOWN_HASH_FIELDS, ids=repr)
def test_verify_rejects_an_unknown_hash_field(hash_field):
    """An unknown field must raise, never quietly return False -- a silent
    False would let a caller believe it had verified something.
    """
    artifact = dict(SAMPLE)
    if isinstance(hash_field, str):
        artifact[hash_field] = 'a' * 64
    with pytest.raises(CanonicalizationError):
        verify_self_hash(artifact, hash_field)


@pytest.mark.unit
@pytest.mark.parametrize(
    'artifact', [None, [], 'a string', 42, ('a', 'b'), {'a', 'b'}],
    ids=lambda a: type(a).__name__,
)
def test_a_non_mapping_artifact_is_rejected(artifact):
    with pytest.raises(CanonicalizationError):
        compute_self_hash(artifact, 'content_sha256')
    with pytest.raises(CanonicalizationError):
        verify_self_hash(artifact, 'content_sha256')


@pytest.mark.unit
def test_compute_raises_when_the_artifact_cannot_be_canonicalized():
    with pytest.raises(CanonicalizationError):
        compute_self_hash({'bad': float('nan')}, 'content_sha256')
    with pytest.raises(CanonicalizationError):
        compute_self_hash({'bad': {1, 2}}, 'content_sha256')


@pytest.mark.unit
def test_verify_raises_when_the_artifact_cannot_be_canonicalized():
    """A syntactically valid hash plus an uncanonicalizable body is a broken
    artifact, not a clean verification failure.
    """
    artifact = {'content_sha256': 'a' * 64, 'bad': float('inf')}
    with pytest.raises(CanonicalizationError):
        verify_self_hash(artifact, 'content_sha256')


@pytest.mark.unit
def test_verify_checks_hash_syntax_before_canonicalizing():
    """Step 1 precedes step 3, so a malformed hash short-circuits to False even
    when the rest of the artifact could never be canonicalized.
    """
    artifact = {'content_sha256': 'not-a-hash', 'bad': float('nan')}
    assert verify_self_hash(artifact, 'content_sha256') is False


# -----------------------------------------------------------------------------
# FINDING-002-02: metaclass name-boom tests
# -----------------------------------------------------------------------------


class _NameBoomMeta(type):
    """Metaclass that raises RuntimeError when __name__ is accessed."""
    @property
    def __name__(cls):
        raise RuntimeError("name-boom")


class _NameBoomHashField(str, metaclass=_NameBoomMeta):
    """String subclass with name-boom metaclass."""
    pass


@pytest.mark.unit
def test_compute_with_name_boom_hash_field_does_not_leak_runtime_error():
    """compute_self_hash must not access type(hash_field).__name__ for error messages."""
    with pytest.raises(CanonicalizationError):
        compute_self_hash({}, _NameBoomHashField('unknown_field'))


@pytest.mark.unit
def test_verify_with_name_boom_hash_field_does_not_leak_runtime_error():
    """verify_self_hash must not access type(hash_field).__name__ for error messages."""
    with pytest.raises(CanonicalizationError):
        verify_self_hash({}, _NameBoomHashField('unknown_field'))
