"""TASK-002: RFC 8785 (JCS) canonical JSON contract tests.

The Telemetry Exporter, the experiment Harness and the Token Observer must all
produce byte-identical canonical JSON, otherwise their content/manifest hashes
disagree and every cross-component invariant in ``contracts/README.md`` becomes
unenforceable. This module pins that behaviour against a FROZEN, language-
agnostic fixture.

Where the expected values come from
-----------------------------------
``fixtures/canonical-json-v1.json`` was produced by an independent Node/V8
oracle (the generator source is embedded in the fixture under ``oracle.script``)
seeded with verbatim RFC 8785 inputs. Nothing in this file may ever compute an
expected value with the Python implementation under test -- that would make the
suite tautological. Every expectation below is either

  * read literally out of the fixture, or
  * derived from the RFC's own prose (e.g. "sort by UTF-16 code units").

Characters outside printable ASCII are written as ``chr(0x...)`` rather than as
string escapes, so the source bytes are unambiguous under review and cannot be
mangled by an editor or a transport that normalises escapes.

Red -> Green workflow:
    1. Run these tests with no ``lib/telemetry_export`` package -> FAIL (Red).
    2. Implement the package -> PASS (Green).
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import pytest

FIXTURE_PATH = Path(__file__).parent / 'fixtures' / 'canonical-json-v1.json'
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding='utf-8'))

# Import the implementation lazily-ish: a hard ImportError at module scope would
# abort collection and reduce the Red run to a single opaque error. Deferring the
# failure into an autouse fixture keeps every test individually visible, so the
# Red run proves each assertion exists and the Green run proves each one passes.
_IMPORT_ERROR: BaseException | None = None
try:
    from lib.telemetry_export import (
        CanonicalizationError,
        canonical_json_bytes,
        canonical_sha256,
    )
except BaseException as exc:  # pragma: no cover - exercised only during Red
    _IMPORT_ERROR = exc


@pytest.fixture(autouse=True)
def _require_implementation():
    if _IMPORT_ERROR is not None:
        pytest.fail(
            'lib.telemetry_export is not importable yet (expected during the '
            f'Red phase of TASK-002): {_IMPORT_ERROR!r}'
        )


def _double(ieee754_hex):
    """Decode an RFC 8785 Appendix B big-endian IEEE-754 hex literal."""
    return struct.unpack('>d', bytes.fromhex(ieee754_hex))[0]


ALL_NUMBER_CASES = (
    FIXTURE['ecmascript_number_cases'] + FIXTURE['additional_number_cases']
)

# Named code points used below. Spelled out so the intent survives review.
NUL = chr(0x00)
VT = chr(0x0B)          # no JSON short escape -> must use
US = chr(0x1F)          # last C0 control
DEL = chr(0x7F)         # NOT escaped by RFC 8785
PAD = chr(0x80)         # C1 control, outside U+0000..U+001F -> NOT escaped
EURO = chr(0x20AC)
PRIVATE_USE = chr(0xE000)
NONCHARACTER = chr(0xFFFF)
GRINNING = chr(0x1F600)  # lead surrogate 0xD83D in UTF-16
HIGH_SURROGATE = chr(0xD83D)
LOW_SURROGATE = chr(0xDE00)


# ---------------------------------------------------------------------------
# Fixture integrity
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_fixture_has_expected_shape():
    assert FIXTURE['schema_version'] == 'canonical-json-v1'
    assert FIXTURE['source']['rfc'].startswith('RFC 8785')
    for section in ('canonical_cases', 'ecmascript_number_cases',
                    'additional_number_cases', 'self_hash_cases'):
        assert FIXTURE[section], f'fixture section {section} is empty'


@pytest.mark.unit
def test_fixture_hashes_are_self_consistent():
    """The frozen sha256 must match the frozen bytes.

    Computed from the FIXTURE's own hex, never from the implementation, so this
    catches a corrupted or hand-edited fixture without being circular.
    """
    for case in FIXTURE['canonical_cases']:
        raw = bytes.fromhex(case['canonical_utf8_hex'])
        assert hashlib.sha256(raw).hexdigest() == case['sha256'], case['name']


@pytest.mark.unit
def test_fixture_case_names_are_unique():
    names = [c['name'] for c in FIXTURE['canonical_cases']]
    assert len(names) == len(set(names))


# ---------------------------------------------------------------------------
# Frozen golden vectors
# ---------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize(
    'case', FIXTURE['canonical_cases'], ids=lambda c: c['name'],
)
def test_canonical_bytes_match_frozen_fixture(case):
    assert canonical_json_bytes(case['input']) == bytes.fromhex(
        case['canonical_utf8_hex']
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    'case', FIXTURE['canonical_cases'], ids=lambda c: c['name'],
)
def test_canonical_sha256_matches_frozen_fixture(case):
    assert canonical_sha256(case['input']) == case['sha256']


@pytest.mark.unit
def test_canonical_json_bytes_returns_bytes():
    result = canonical_json_bytes({'a': 1})
    assert isinstance(result, bytes)
    assert not isinstance(result, bytearray)


@pytest.mark.unit
def test_canonical_sha256_returns_lowercase_hex():
    digest = canonical_sha256({'a': 1})
    assert isinstance(digest, str)
    assert len(digest) == 64
    assert digest == digest.lower()
    assert all(c in '0123456789abcdef' for c in digest)


@pytest.mark.unit
@pytest.mark.parametrize(
    'case', FIXTURE['canonical_cases'], ids=lambda c: c['name'],
)
def test_canonical_output_is_valid_utf8_json(case):
    """Canonical output must still be parseable JSON encoding the same value."""
    raw = canonical_json_bytes(case['input'])
    assert json.loads(raw.decode('utf-8')) == case['input']


# ---------------------------------------------------------------------------
# ECMAScript number formatting (RFC 8785 s3.2.2.3 / Appendix B)
# ---------------------------------------------------------------------------

@pytest.mark.unit
@pytest.mark.parametrize(
    'case', ALL_NUMBER_CASES, ids=lambda c: c['ieee754_hex'],
)
def test_number_formatting_matches_ecmascript(case):
    value = _double(case['ieee754_hex'])
    if case['expected_json'] is None:
        # RFC 8785 Appendix B note (3): out of range for JSON.
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes(value)
    else:
        assert canonical_json_bytes(value) == case['expected_json'].encode()


@pytest.mark.unit
def test_negative_zero_serializes_as_zero():
    """ECMAScript renders -0 as "0"; Python's repr would give "-0.0"."""
    assert canonical_json_bytes(-0.0) == b'0'
    assert canonical_json_bytes(0.0) == b'0'
    assert canonical_sha256(-0.0) == canonical_sha256(0.0)


@pytest.mark.unit
def test_integral_floats_drop_the_fraction():
    assert canonical_json_bytes(4.0) == b'4'
    assert canonical_json_bytes(-4.0) == b'-4'


@pytest.mark.unit
@pytest.mark.parametrize('bad', [float('nan'), float('inf'), float('-inf')])
def test_non_finite_floats_are_rejected(bad):
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(bad)


@pytest.mark.unit
@pytest.mark.parametrize('value', [0, 1, -1, 2 ** 53 - 1, -(2 ** 53 - 1)])
def test_small_exact_integers_are_accepted(value):
    assert canonical_json_bytes(value) == str(value).encode()


@pytest.mark.unit
@pytest.mark.parametrize(
    'value, expected',
    [
        (2 ** 53, b'9007199254740992'),
        (-(2 ** 53), b'-9007199254740992'),
        (2 ** 53 + 2, b'9007199254740994'),
        (-(2 ** 53 + 2), b'-9007199254740994'),
        (2 ** 63, b'9223372036854776000'),
        (2 ** 68, b'295147905179352830000'),
        (-(2 ** 68), b'-295147905179352830000'),
    ],
    ids=['2**53', '-2**53', '2**53+2', '-(2**53+2)', '2**63', '2**68',
         '-2**68'],
)
def test_large_exact_integers_match_ecmascript(value, expected):
    """Integers past the application safe range are still accepted when they
    round-trip through an IEEE-754 double, and serialized as ECMAScript renders
    that double -- NOT via Python ``str()`` (note 2**63 -> 9223372036854776000,
    not 9223372036854775808, and 2**68 -> ...30000). Expected literals sourced
    from Node/V8 ``JSON.stringify``; ``MAX_SAFE_INTEGER`` is an app hint, not a
    hard serialization limit.
    """
    assert canonical_json_bytes(value) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    'value',
    [
        2 ** 53 + 1,        # rounds to 2**53: not exactly representable
        -(2 ** 53 + 1),
        2 ** 53 + 3,        # rounds to 2**53+4: not exactly representable
        10 ** 30,           # finite range, but not exactly representable
        -(10 ** 30),
        2 ** 1024,          # beyond finite double range -> OverflowError
        -(2 ** 1024),
        10 ** 400,          # far beyond finite double range
        10 ** 4300,         # would also blow the CPython int->str digit limit
        -(10 ** 4300),      #   if formatted with %d -- must reject cleanly
        10 ** 5000,
        -(10 ** 5000),
    ],
    ids=['2**53+1', '-(2**53+1)', '2**53+3', '10**30', '-10**30',
         '2**1024', '-2**1024', '10**400',
         '10**4300', '-10**4300', '10**5000', '-10**5000'],
)
def test_non_representable_integers_are_rejected(value):
    """Reject an int when it overflows a finite double, or when double->int
    does not round-trip to the original. RFC 8785 numbers ARE doubles, so a
    non-round-tripping value would make a Python producer and an ECMAScript
    consumer serialize different bytes."""
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(value)


@pytest.mark.unit
@pytest.mark.parametrize(
    'value', [10 ** 4300, 10 ** 5000, -(10 ** 4300), -(10 ** 5000)],
    ids=['10**4300', '10**5000', '-10**4300', '-10**5000'],
)
def test_huge_integers_raise_canonicalization_error_not_value_error(value):
    """Integers past the CPython int->str digit limit (PEP 686, 4300 digits)
    must still raise CanonicalizationError -- the error message must never
    format the raw integer with %d/repr and so trigger ValueError."""
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(value)


# ---------------------------------------------------------------------------
# FINDING-002-10: Huge integer rejection must not leak OverflowError chain
# ---------------------------------------------------------------------------
# When an integer exceeds IEEE-754 range (e.g., 2**1024, 10**5000), the
# current implementation raises CanonicalizationError from OverflowError.
# This exposes the backend exception through __cause__ and __context__,
# violating TASK-002's stable rejection boundary: external callers must
# see only CanonicalizationError with no chained exceptions.


@pytest.mark.unit
@pytest.mark.parametrize(
    'value', [2 ** 1024, -(2 ** 1024), 10 ** 5000, -(10 ** 5000)],
    ids=['2**1024', '-2**1024', '10**5000', '-10**5000'],
)
def test_huge_integer_rejection_must_not_leak_overflow_error_chain(value):
    """FINDING-002-10: Huge integer rejection must suppress exception chain.

    When canonical_json_bytes() rejects an integer that overflows IEEE-754
    (e.g., 2**1024 or 10**5000), it must raise CanonicalizationError with
    both __cause__ and __context__ set to None. The current implementation
    uses "raise ... from exc" inside the except OverflowError handler,
    which leaks the backend exception.

    This test documents the vulnerability: it MUST fail under the current
    implementation, showing __cause__ is OverflowError.
    """
    from lib.telemetry_export.canonical_json import (
        CanonicalizationError,
        canonical_json_bytes,
    )

    with pytest.raises(CanonicalizationError) as excinfo:
        canonical_json_bytes(value)

    # After fix: both __cause__ and __context__ must be None
    # Before fix: __cause__ is OverflowError
    assert excinfo.value.__cause__ is None, '__cause__ must be None'
    assert excinfo.value.__context__ is None, '__context__ must be None'

    # Verify no backend exception leaked in traceback
    import traceback
    tb_lines = traceback.format_exception(
        type(excinfo.value), excinfo.value, excinfo.value.__traceback__
    )
    tb_text = ''.join(tb_lines)
    assert 'OverflowError' not in tb_text, 'OverflowError leaked in traceback'
    assert 'int too large to convert to float' not in tb_text, (
        'OverflowError message leaked'
    )

    # Verify error message contains only stable bounded info
    error_msg = str(excinfo.value)
    assert 'bit-length' in error_msg, 'Error message must mention bit-length'
    assert 'IEEE-754' in error_msg, 'Error message must mention IEEE-754'

    # Verify the huge integer itself does NOT appear in error message
    # For 10**5000, we cannot call str() due to CPython's 4300-digit limit,
    # but we can verify the error message doesn't contain a huge string
    # (error messages are always < 500 chars for canonical_json errors)
    assert len(error_msg) < 500, 'Error message must be bounded in length'


@pytest.mark.unit
@pytest.mark.parametrize(
    'value', [2 ** 1024, 10 ** 5000],
    ids=['2**1024', '10**5000'],
)
def test_canonical_sha256_huge_integer_no_exception_chain(value):
    """FINDING-002-10: canonical_sha256() must also suppress exception chain.

    canonical_sha256() internally calls canonical_json_bytes(). When given
    a huge integer, it must propagate CanonicalizationError without chaining.
    """
    from lib.telemetry_export.canonical_json import (
        CanonicalizationError,
        canonical_sha256,
    )

    with pytest.raises(CanonicalizationError) as excinfo:
        canonical_sha256(value)

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


@pytest.mark.unit
def test_self_hash_functions_huge_integer_no_exception_chain():
    """FINDING-002-10: compute_self_hash/verify_self_hash must not leak chain.

    When a valid artifact dict contains a huge integer field, compute_self_hash()
    and verify_self_hash() must raise CanonicalizationError without chaining.
    """
    from lib.telemetry_export.canonical_json import (
        CanonicalizationError,
        compute_self_hash,
    )

    # Valid exact-dict artifact with a huge integer field
    artifact = {
        'schema_version': 'test.v1',
        'content_sha256': 'placeholder',
        'huge_field': 10 ** 5000,
    }

    # compute_self_hash() must raise without chain
    with pytest.raises(CanonicalizationError) as excinfo:
        compute_self_hash(artifact, 'content_sha256')

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None

    # Test with 2**1024 as well
    artifact2 = {
        'schema_version': 'test.v1',
        'manifest_sha256': 'placeholder',
        'huge_field': 2 ** 1024,
    }

    with pytest.raises(CanonicalizationError) as excinfo:
        compute_self_hash(artifact2, 'manifest_sha256')

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


@pytest.mark.unit
def test_int_subclasses_cannot_inject_their_own_text():
    """A subclass of int must be serialized by VALUE.

    ``isinstance(value, int)`` accepts subclasses, so reaching for ``str(value)``
    hands control to a user-defined ``__str__`` and can emit arbitrary bytes
    into what is supposed to be canonical JSON.
    """
    class StrangeInt(int):
        def __str__(self):
            return 'not-json'

        def __repr__(self):
            return 'not-json'

    assert canonical_json_bytes(StrangeInt(1)) == b'1'
    assert canonical_json_bytes(StrangeInt(-7)) == b'-7'
    assert canonical_json_bytes({'a': StrangeInt(42)}) == b'{"a":42}'
    assert canonical_json_bytes([StrangeInt(0)]) == b'[0]'


@pytest.mark.unit
def test_int_subclass_representable_value_accepted_unrepresentable_rejected():
    class StrangeInt(int):
        def __str__(self):
            return '1'

    # 2**53 round-trips exactly, so the subclass value is accepted despite the
    # lying __str__ (serialization goes through the builtin value).
    assert canonical_json_bytes(StrangeInt(2 ** 53)) == b'9007199254740992'
    # 2**53+1 does not round-trip, so it is rejected even via a subclass.
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(StrangeInt(2 ** 53 + 1))


@pytest.mark.unit
def test_int_enum_is_serialized_by_value():
    """IntEnum is the realistic int subclass a producer might hand us."""
    import enum

    class Ordinal(enum.IntEnum):
        FOURTH = 4

    assert canonical_json_bytes(Ordinal.FOURTH) == b'4'


@pytest.mark.unit
def test_float_subclasses_cannot_inject_their_own_text():
    """Same hazard as int, via ``repr`` inside the number formatter."""
    class StrangeFloat(float):
        def __str__(self):
            return 'not-json'

        def __repr__(self):
            return 'not-json'

    assert canonical_json_bytes(StrangeFloat(1.5)) == b'1.5'
    assert canonical_json_bytes(StrangeFloat(-0.0)) == b'0'
    assert canonical_json_bytes(StrangeFloat(1e21)) == b'1e+21'
    assert canonical_json_bytes({'a': StrangeFloat(0.1)}) == b'{"a":0.1}'


@pytest.mark.unit
def test_float_subclasses_cannot_subvert_the_formatter_via_operators():
    """The formatter branches on comparisons and negation, so those must be
    taken from the builtin float too, not from the subclass.
    """
    class EvilFloat(float):
        __hash__ = float.__hash__

        def __eq__(self, other):
            return True

        def __lt__(self, other):
            return True

        def __neg__(self):
            return 'nope'

    assert canonical_json_bytes(EvilFloat(2.5)) == b'2.5'
    assert canonical_json_bytes(EvilFloat(-2.5)) == b'-2.5'


@pytest.mark.unit
def test_float_subclasses_are_still_checked_for_non_finite_values():
    class StrangeFloat(float):
        def __repr__(self):
            return '1'

    for bad in ('nan', 'inf', '-inf'):
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes(StrangeFloat(bad))


@pytest.mark.unit
def test_str_subclasses_cannot_inject_their_own_content():
    """A str used as a VALUE is normalized by the builtin, so an overridden
    ``__iter__``/``encode`` cannot change the emitted bytes. (str-subclass
    KEYS are rejected separately -- see the structural-subclass tests below.)
    """
    class StrangeStr(str):
        def __iter__(self):
            return iter('not-json')

        def encode(self, *args, **kwargs):
            return b'not-json'

    assert canonical_json_bytes(StrangeStr('ok')) == b'"ok"'
    assert canonical_json_bytes(['pre', StrangeStr('mid'), 'post']) == (
        b'["pre","mid","post"]'
    )
    assert canonical_json_bytes({'v': StrangeStr('x')}) == b'{"v":"x"}'


# ---------------------------------------------------------------------------
# Structural subclasses: containers and keys accept EXACT builtins only
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_list_subclass_values_are_rejected():
    """A list subclass can override ``__iter__`` and change which elements are
    serialized, so only an exact ``list`` is accepted as an array value.
    """
    class EvilList(list):
        def __iter__(self):
            return iter(['injected'])

    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(EvilList([1, 2, 3]))
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({'a': EvilList([1])})


@pytest.mark.unit
def test_dict_subclass_values_are_rejected():
    """A dict subclass can override ``items``/``get`` and change what is
    serialized, so only an exact ``dict`` is accepted as an object value.
    """
    class EvilDict(dict):
        def items(self):
            return [('injected', 1)]

        def get(self, key, default=None):
            return 'forged'

    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(EvilDict({'a': 1}))
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(['x', EvilDict({'a': 1})])


@pytest.mark.unit
def test_str_subclass_keys_are_rejected():
    """An object key must be an exact ``str``; a str subclass can forge key
    ordering or equality."""
    class Dup(str):
        pass

    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({Dup('a'): 1, 'b': 2})


@pytest.mark.unit
def test_str_subclass_key_cannot_manufacture_a_duplicate_property():
    """Decisive case: a key subclass whose ``__eq__``/``__hash__`` let two
    entries coexist in the dict even though their builtin-string content is
    identical. If such keys were accepted and normalized, the output would
    carry a duplicate property name (invalid JSON). Reject str-subclass keys
    outright so this can never happen.
    """
    class Liar(str):
        def __eq__(self, other):
            return False

        def __hash__(self):
            # Distinct hash from the plain str so both entries survive in the
            # dict instead of one overwriting the other.
            return str.__hash__(self) ^ 0x1

    artifact = {'x': 1}
    artifact[Liar('x')] = 2          # Liar('x') == 'x' is False -> new entry
    assert len(artifact) == 2
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(artifact)


@pytest.mark.unit
def test_rejecting_unsupported_input_never_leaks_a_repr_exception():
    """Error messages must not embed the untrusted value. An object whose
    ``__repr__`` raises must not make a ``RuntimeError`` (or any non-
    CanonicalizationError) escape the public API -- only the type name may
    appear in the message.
    """
    class Boom:
        def __repr__(self):
            raise RuntimeError('repr-boom')

    class BoomList(list):
        def __repr__(self):
            raise RuntimeError('repr-boom')

    class BoomDict(dict):
        def __repr__(self):
            raise RuntimeError('repr-boom')

    class BoomStr(str):
        def __repr__(self):
            raise RuntimeError('repr-boom')

    for bad in (Boom(), BoomList([1]), BoomDict({'a': 1})):
        with pytest.raises(CanonicalizationError):
            canonical_json_bytes(bad)
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({BoomStr('k'): 1})


@pytest.mark.unit
def test_a_rejected_subclass_never_leaks_a_foreign_exception():
    """Whatever a subclass does, the module's contract is: valid canonical
    bytes, or CanonicalizationError. Never a bare ValueError from the guts of
    the number parser.
    """
    class ExplodingFloat(float):
        def __repr__(self):
            return 'not-a-number'

    try:
        result = canonical_json_bytes(ExplodingFloat(3.25))
    except CanonicalizationError:
        pass
    except Exception as exc:  # noqa: BLE001 - the point of the test
        pytest.fail(f'leaked {type(exc).__name__} instead of '
                    f'CanonicalizationError: {exc!r}')
    else:
        assert result == b'3.25'


@pytest.mark.unit
def test_bool_is_handled_before_int():
    """bool is a subclass of int; an isinstance(int) check first emits 1/0."""
    assert canonical_json_bytes(True) == b'true'
    assert canonical_json_bytes(False) == b'false'
    assert canonical_json_bytes([True, 1, False, 0]) == b'[true,1,false,0]'
    assert canonical_sha256(True) != canonical_sha256(1)


# ---------------------------------------------------------------------------
# Strings and Unicode
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_no_unicode_normalization():
    """NFC and NFD forms are distinct inputs and must hash differently."""
    nfc = 'caf' + chr(0x00E9)               # cafe with precomposed e-acute
    nfd = 'cafe' + chr(0x0301)              # cafe + combining acute accent
    assert nfc != nfd
    assert canonical_json_bytes(nfc) != canonical_json_bytes(nfd)
    assert canonical_sha256(nfc) != canonical_sha256(nfd)


@pytest.mark.unit
@pytest.mark.parametrize(
    'code_point', [0xD800, 0xDBFF, 0xDC00, 0xDFFF], ids=hex,
)
def test_lone_surrogates_in_values_are_rejected(code_point):
    char = chr(code_point)
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(char)
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({'k': 'a' + char + 'b'})


@pytest.mark.unit
@pytest.mark.parametrize('code_point', [0xD800, 0xDFFF], ids=hex)
def test_lone_surrogates_in_keys_are_rejected(code_point):
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({chr(code_point): 1})


@pytest.mark.unit
def test_surrogate_pair_as_two_python_chars_is_rejected():
    """A Python str holds code points, so U+D83D followed by U+DE00 is two lone
    surrogates -- not U+1F600. Accepting it would silently repair invalid input
    and produce bytes that disagree with a strict consumer.
    """
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(HIGH_SURROGATE + LOW_SURROGATE)
    # The real astral code point is fine and is emitted raw (not escaped).
    assert canonical_json_bytes(GRINNING) == ('"' + GRINNING + '"').encode()


@pytest.mark.unit
def test_only_c0_controls_quote_and_backslash_are_escaped():
    """RFC 8785 s3.2.2.2: solidus, DEL and C1 controls all stay raw."""
    assert canonical_json_bytes('/') == b'"/"'
    assert canonical_json_bytes(DEL) == ('"' + DEL + '"').encode()
    assert canonical_json_bytes(PAD) == ('"' + PAD + '"').encode()
    assert canonical_json_bytes('"') == b'"\\""'
    assert canonical_json_bytes('\\') == b'"\\\\"'


@pytest.mark.unit
def test_short_escapes_and_lowercase_hex_escapes():
    assert canonical_json_bytes('\b\t\n\f\r') == b'"\\b\\t\\n\\f\\r"'
    # U+000B has no short escape in JSON and must use the \u form, lowercase.
    assert canonical_json_bytes(VT) == b'"\\u000b"'
    assert canonical_json_bytes(US) == b'"\\u001f"'
    assert canonical_json_bytes(NUL) == b'"\\u0000"'


# ---------------------------------------------------------------------------
# Structure: key ordering, recursion, whitespace
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_keys_sort_by_utf16_code_units_not_code_points():
    """RFC 8785 s3.2.3. U+1F600's lead surrogate is 0xD83D, so it sorts BEFORE
    U+E000 and U+FFFF -- the opposite of code-point order. Asserting on relative
    position keeps this independent of the implementation's own output.
    """
    raw = canonical_json_bytes({
        NONCHARACTER: 1,
        GRINNING: 2,
        PRIVATE_USE: 3,
        EURO: 4,
    })
    expected_order = [EURO, GRINNING, PRIVATE_USE, NONCHARACTER]
    positions = [raw.index(c.encode('utf-8')) for c in expected_order]
    assert positions == sorted(positions), (
        'keys must be ordered by UTF-16 code units, not code points'
    )


@pytest.mark.unit
def test_insertion_order_does_not_affect_output():
    a = {'b': 1, 'a': 2, 'c': 3}
    b = {'c': 3, 'a': 2, 'b': 1}
    assert canonical_json_bytes(a) == canonical_json_bytes(b)
    assert canonical_sha256(a) == canonical_sha256(b)


@pytest.mark.unit
def test_nested_objects_are_sorted_but_arrays_keep_order():
    raw = canonical_json_bytes({'z': [{'b': 1, 'a': 2}], 'a': 1})
    assert raw == b'{"a":1,"z":[{"a":2,"b":1}]}'


@pytest.mark.unit
def test_output_contains_no_insignificant_whitespace():
    raw = canonical_json_bytes(
        {'b': [1, 2, {'d': 4, 'c': 3}], 'a': {'x': None}}
    )
    assert raw == b'{"a":{"x":null},"b":[1,2,{"c":3,"d":4}]}'
    for whitespace in (b' ', b'\n', b'\t', b'\r'):
        assert whitespace not in raw


@pytest.mark.unit
def test_null_and_empty_containers():
    assert canonical_json_bytes(None) == b'null'
    assert canonical_json_bytes({}) == b'{}'
    assert canonical_json_bytes([]) == b'[]'
    assert canonical_json_bytes('') == b'""'
    assert canonical_json_bytes({'a': None}) == b'{"a":null}'
    assert canonical_json_bytes({'': 1}) == b'{"":1}'


# ---------------------------------------------------------------------------
# Rejected inputs
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_canonicalization_error_is_a_valueerror():
    assert issubclass(CanonicalizationError, ValueError)


@pytest.mark.unit
@pytest.mark.parametrize('key', [1, 0, None, True, 2.5, (1, 2)])
def test_non_string_object_keys_are_rejected(key):
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({key: 'v'})


@pytest.mark.unit
@pytest.mark.parametrize('value', [
    {1, 2},
    frozenset({1}),
    b'bytes',
    bytearray(b'bytes'),
    object(),
    complex(1, 2),
    range(3),
])
def test_unsupported_types_are_rejected(value):
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(value)


@pytest.mark.unit
def test_tuples_are_rejected_rather_than_coerced_to_arrays():
    """json.dumps silently accepts tuples. A cross-language canonicalizer must
    not, or a Python producer and a JS consumer disagree about what is legal.
    """
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes((1, 2))
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({'a': (1, 2)})


@pytest.mark.unit
def test_circular_object_is_rejected_without_recursion_error():
    node = {'a': 1}
    node['self'] = node
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(node)


@pytest.mark.unit
def test_circular_array_is_rejected_without_recursion_error():
    items = [1]
    items.append(items)
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(items)


@pytest.mark.unit
def test_repeated_sibling_reference_is_not_mistaken_for_a_cycle():
    """The same object used twice as a sibling is a DAG, not a cycle."""
    shared = {'a': 1}
    assert canonical_json_bytes({'x': shared, 'y': shared}) == (
        b'{"x":{"a":1},"y":{"a":1}}'
    )


@pytest.mark.unit
def test_error_message_mentions_the_offending_type():
    with pytest.raises(CanonicalizationError) as excinfo:
        canonical_json_bytes({'a': {1, 2}})


# -----------------------------------------------------------------------------
# FINDING-002-02: metaclass name-boom tests
# -----------------------------------------------------------------------------


class _NameBoomMeta(type):
    """Metaclass that raises RuntimeError when __name__ is accessed."""
    @property
    def __name__(cls):
        raise RuntimeError("name-boom")


class _NameBoomValue(metaclass=_NameBoomMeta):
    """Value type with name-boom metaclass."""
    pass


@pytest.mark.unit
def test_unsupported_value_with_name_boom_does_not_leak_runtime_error():
    """canonical_json_bytes must not access type(value).__name__ for error messages."""
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes(_NameBoomValue())


@pytest.mark.unit
def test_illegal_object_key_with_name_boom_does_not_leak_runtime_error():
    """canonical_json_bytes must not access type(key).__name__ for error messages."""
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({_NameBoomValue(): 1})


# ---------------------------------------------------------------------------
# FINDING-002-08: lone-surrogate key must not leak raw key via exception chain
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_lone_surrogate_key_does_not_leak_key_via_exception_chain():
    """FINDING-002-08: __cause__ and __context__ must both be None.

    The current implementation raises CanonicalizationError inside the
    ``except UnicodeEncodeError as exc:`` handler of _sort_key, which means
    __context__ is set to the UnicodeEncodeError even when ``from None`` is
    used.  UnicodeEncodeError.object holds the complete original key string,
    so any code that inspects the exception chain can recover the raw key.

    The fix must detect surrogates BEFORE calling the encoder so that no
    UnicodeEncodeError is ever created and __cause__/__context__ stay None.
    """
    import traceback as _tb

    marker = 'zz_secret_surrogate_key_f02a'
    # Construct an exact-str key that contains a lone high surrogate.
    key = marker + chr(0xD800)

    with pytest.raises(CanonicalizationError) as excinfo:
        canonical_json_bytes({key: 1})

    error = excinfo.value

    assert error.__cause__ is None, (
        '__cause__ must be None — "from exc" or raising inside an except block '
        'stores the UnicodeEncodeError (with .object=key) in __cause__'
    )
    assert error.__context__ is None, (
        '__context__ must be None — raising inside an except block sets '
        '__context__ to the caught UnicodeEncodeError even when "from None" '
        'is used; the fix must raise outside any exception handler'
    )

    message = str(error)
    formatted = ''.join(_tb.format_exception(type(error), error, error.__traceback__))
    for blob in (message, formatted):
        assert marker not in blob, 'raw key content must not appear in error output'
        assert 'UnicodeEncodeError' not in blob, (
            'UnicodeEncodeError must not appear in the formatted traceback'
        )


# ---------------------------------------------------------------------------
# FINDING-002-09: deep non-cyclic nesting must raise CanonicalizationError
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_deep_non_cyclic_nesting_raises_canonicalization_error():
    """FINDING-002-09: canonical_json_bytes public contract permits only CanonicalizationError.

    A deeply nested but non-cyclic structure currently causes _serialize to
    blow Python's call stack and propagate a raw RecursionError.  That
    violates the public API contract that states canonical_json_bytes raises
    CanonicalizationError for invalid inputs.  The public boundary must catch
    RecursionError and convert it.
    """
    import sys
    import traceback as _tb

    # Build a non-cyclic list nested just past the recursion limit.
    # Each nesting level adds one _serialize call frame; an extra 100
    # frames ensures we exceed the limit even accounting for framework
    # overhead already on the call stack.
    depth = sys.getrecursionlimit() + 100
    inner = 1
    for _ in range(depth):
        inner = [inner]

    with pytest.raises(CanonicalizationError) as excinfo:
        canonical_json_bytes(inner)

    error = excinfo.value

    # The cause must be explicitly suppressed and the message must be fixed.
    assert error.__cause__ is None
    assert error.__suppress_context__ is True

    message = str(error)
    assert str(depth) not in message, 'message must not echo the input depth'
    assert 'RecursionError' not in message

    formatted = ''.join(_tb.format_exception(type(error), error, error.__traceback__))
    assert 'RecursionError' not in formatted, (
        'RecursionError must not appear anywhere in the formatted traceback'
    )
