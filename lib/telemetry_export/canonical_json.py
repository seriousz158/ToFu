"""RFC 8785 JSON Canonicalization Scheme (JCS) and top-level self-hashing.

Why this module exists
----------------------
The Telemetry Exporter, the experiment Harness and the Token Observer each hash
the artifacts they exchange. If any two of them canonicalize JSON differently
by so much as one byte, their ``content_sha256`` / ``manifest_sha256`` values
disagree and every cross-artifact invariant in ``contracts/README.md`` silently
stops being enforceable. So the canonicalization and hashing rules live here,
once, and every component imports them rather than re-deriving them.

Implementation notes
--------------------
``json.dumps(sort_keys=True)`` is NOT a valid substitute. It sorts keys by
Unicode code point rather than by UTF-16 code unit, formats floats with Python's
``repr`` rules rather than ECMAScript's, escapes a different character set, and
accepts values (NaN, Infinity, tuples, huge ints) that RFC 8785 forbids. This
module implements the scheme directly from the RFC.

The one thing borrowed from CPython is ``repr(float)``'s *digits*: both CPython
and V8 emit the shortest decimal string that round-trips to the same IEEE-754
double, so the significant digits agree. Only the surrounding *formatting*
differs, and that is reimplemented below per ECMA-262 ``Number::toString``.

References:
  * RFC 8785 - https://www.rfc-editor.org/rfc/rfc8785.html
  * ECMA-262 ``Number::toString`` and ``QuoteJSONString``
  * ``contracts/README.md`` section 2 (the five-step hashing procedure)
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
from typing import Any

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


class CanonicalizationError(ValueError):
    """A value cannot be represented under RFC 8785.

    Subclasses ``ValueError`` so callers that already guard against bad input
    keep working, while callers that care about canonicalization specifically
    can catch this type.
    """


# Application-layer recommendation only (RFC 8785 Appendix B note 1): integer
# FIELDS that must round-trip across languages are safest within +/- (2**53 - 1).
# This is NOT a serialization limit -- the serializer below accepts every int
# that is exactly representable as an IEEE-754 double (e.g. 2**53, 2**53+2,
# 2**68), which is a strict superset. Callers may use these bounds to decide
# whether an integer field is "safely" representable before handing it over.
MAX_SAFE_INTEGER = 2 ** 53 - 1
MIN_SAFE_INTEGER = -MAX_SAFE_INTEGER

#: The only fields that may be excluded from their own artifact's hash.
SELF_HASH_FIELDS = frozenset({'content_sha256', 'manifest_sha256'})

_SHA256_HEX_RE = re.compile(r'[0-9a-f]{64}')

# Written via chr() so this source file stays pure ASCII with no escape
# sequences of its own -- the escaping rules are easier to audit that way.
_BACKSLASH = chr(0x5C)
_QUOTE = chr(0x22)

# RFC 8785 section 3.2.2.2: exactly these characters get a two-character escape.
# Note U+000B (vertical tab) is deliberately absent -- JSON has no short escape
# for it, so it falls through to the \u00xx form.
_SHORT_ESCAPE_SUFFIX = {
    0x08: 'b',
    0x09: 't',
    0x0A: 'n',
    0x0C: 'f',
    0x0D: 'r',
    0x22: _QUOTE,
    0x5C: _BACKSLASH,
}


def _serialize_string(value: str) -> str:
    """Serialize a string per RFC 8785 section 3.2.2.2.

    Only C0 controls, the quote and the backslash are escaped. Solidus, DEL and
    the C1 controls stay raw, and no Unicode normalization is applied.

    ``str.__str__`` normalizes a ``str`` subclass to an exact ``str`` first, so
    an overridden ``__iter__`` cannot substitute different characters.
    """
    out = [_QUOTE]
    for char in str.__str__(value):
        code_point = ord(char)
        suffix = _SHORT_ESCAPE_SUFFIX.get(code_point)
        if suffix is not None:
            out.append(_BACKSLASH + suffix)
        elif code_point < 0x20:
            out.append(_BACKSLASH + 'u%04x' % code_point)
        elif 0xD800 <= code_point <= 0xDFFF:
            # A Python str holds code points, so a surrogate here is always
            # lone -- a real astral character is a single code point above
            # U+FFFF. Such a string has no valid UTF-8 encoding.
            raise CanonicalizationError(
                'string contains lone surrogate U+%04X; input is not valid '
                'Unicode text' % code_point
            )
        else:
            out.append(char)
    out.append(_QUOTE)
    return ''.join(out)


def _decompose(decimal_text: str) -> tuple[str, int]:
    """Split a non-negative decimal string into (significant digits, n).

    Returns ``(s, n)`` such that the value equals ``0.s * 10**n``, with ``s``
    carrying no leading or trailing zeros. This matches the ``s``/``n``/``k``
    triple that ECMA-262 ``Number::toString`` is defined in terms of, where
    ``k == len(s)``.
    """
    mantissa, _, exponent = decimal_text.partition('e')
    power = int(exponent) if exponent else 0
    int_part, _, frac_part = mantissa.partition('.')

    digits = int_part + frac_part
    n = len(int_part) + power

    without_leading = digits.lstrip('0')
    n -= len(digits) - len(without_leading)
    return without_leading.rstrip('0'), n


def _serialize_double(value: float) -> str:
    """Serialize a float per ECMA-262 ``Number::toString`` (RFC 8785 3.2.2.3).

    The thresholds below are the spec's, not Python's, and this is where the
    two disagree most visibly::

        value    Python repr    ECMAScript
        -0.0     '-0.0'         '0'
        4.0      '4.0'          '4'
        1e20     '1e+20'        '100000000000000000000'
        1e-7     '1e-07'        '1e-7'
    """
    if math.isnan(value):
        raise CanonicalizationError(
            'NaN has no JSON representation (RFC 8785 Appendix B note 3)'
        )
    if math.isinf(value):
        raise CanonicalizationError(
            'Infinity has no JSON representation '
            '(RFC 8785 Appendix B note 3)'
        )
    if value == 0:
        return '0'  # also normalizes -0.0, which ECMAScript renders as "0"
    if value < 0:
        return '-' + _serialize_double(-value)

    # CPython and V8 both emit shortest round-trip digits, so the digits agree;
    # only the layout around them is spec-specific.
    s, n = _decompose(repr(value))
    k = len(s)

    if k <= n <= 21:
        return s + '0' * (n - k)
    if 0 < n <= 21:
        return s[:n] + '.' + s[n:]
    if -6 < n <= 0:
        return '0.' + '0' * (-n) + s

    exponent = n - 1
    sign = '+' if exponent >= 0 else '-'
    mantissa = s if k == 1 else s[0] + '.' + s[1:]
    return mantissa + 'e' + sign + str(abs(exponent))


def _sort_key(key: str) -> bytes:
    """Order object keys by UTF-16 code unit, per RFC 8785 section 3.2.3.

    Comparing big-endian UTF-16 byte strings is equivalent to comparing the
    code-unit sequences themselves, and differs from Python's native code-point
    ordering for astral characters: U+1F600 has lead surrogate 0xD83D, so it
    sorts *before* U+E000 and U+FFFF.

    Callers only pass exact-str keys (validated upstream). A str holding a lone
    surrogate is exact-str yet has no valid UTF-16BE encoding, so it is caught
    here and reported with a fixed message (never the raw key).

    The check is performed by scanning code points BEFORE invoking the encoder.
    Raising outside any exception handler guarantees that __cause__ and
    __context__ are both None and the raw key cannot be recovered from the
    exception chain.
    """
    for char in str.__str__(key):
        cp = ord(char)
        if 0xD800 <= cp <= 0xDFFF:
            raise CanonicalizationError(
                'object key contains a lone surrogate and is not valid Unicode text'
            )
    return key.encode('utf-16-be')


def _serialize(value: Any, active: set[int]) -> str:
    """Recursively serialize ``value``.

    ``active`` holds the ids of the containers currently on the stack, so a
    genuine cycle is reported as a ``CanonicalizationError`` instead of blowing
    the stack -- while a value merely *shared* between siblings (a DAG) stays
    legal.
    """
    if value is None:
        return 'null'

    # bool must precede int: bool is a subclass of int, so an int check first
    # would emit 1/0 instead of true/false.
    if isinstance(value, bool):
        return 'true' if value else 'false'

    if isinstance(value, int):
        # ``isinstance`` also matches subclasses, and a subclass may override
        # ``__str__``/``__repr__``. ``int.__index__`` yields an exact builtin
        # int, making those overrides unreachable; a well-behaved subclass such
        # as ``enum.IntEnum`` is still serialized by its value.
        number = int.__index__(value)
        # RFC 8785 serializes numbers as IEEE-754 doubles. Convert the int to a
        # double and accept it ONLY when that round-trips back to the same int;
        # otherwise a Python producer and an ECMAScript consumer would emit
        # different bytes. This accepts every int exactly representable as a
        # double (a superset of the application safe range -- e.g. 2**53,
        # 2**53+2, 2**68) and rejects the rest. MAX_SAFE_INTEGER is only an
        # application-layer recommendation, not a serialization limit.
        #
        # Error messages use int.bit_length(number) -- a small, bounded, non-
        # overridable value -- never %d/repr on the raw int, which on a huge
        # int would itself raise ValueError (CPython's 4300-digit limit).
        #
        # FINDING-002-10: Must not leak OverflowError through __cause__ or
        # __context__. Raise CanonicalizationError outside the except handler
        # to ensure both are None.
        overflowed = False
        try:
            as_double = float(number)
        except OverflowError:
            overflowed = True

        if overflowed:
            raise CanonicalizationError(
                'integer with bit-length %d is too large to represent as a '
                'finite IEEE-754 double, so it has no RFC 8785 representation'
                % int.bit_length(number)
            )
        rounded = int(as_double)
        if (not math.isfinite(as_double)) or rounded != number:
            raise CanonicalizationError(
                'integer with bit-length %d is not exactly representable as a '
                'finite IEEE-754 double; RFC 8785 numbers are doubles, so a '
                'Python producer and an ECMAScript consumer would serialize '
                'different bytes' % int.bit_length(number)
            )
        return _serialize_double(as_double)

    if isinstance(value, float):
        return _serialize_double(float.__float__(value))

    if isinstance(value, str):
        return _serialize_string(value)

    # Containers and keys accept EXACT builtins only. A list/dict/str subclass
    # can override iteration/items/get/__eq__/__hash__ and thereby change what
    # is serialized, forge key ordering, or even manufacture a duplicate
    # canonical property name. Rejecting subclasses closes all of those at
    # once. (Scalar int/float/str VALUES are different: they are normalized by
    # the builtin base above, so IntEnum etc. still work.)
    if type(value) is list:
        marker = id(value)
        if marker in active:
            raise CanonicalizationError(
                'circular reference: array contains itself'
            )
        active.add(marker)
        try:
            # Array order is significant and must be preserved as given.
            return '[' + ','.join(
                _serialize(item, active) for item in value
            ) + ']'
        finally:
            active.discard(marker)

    if type(value) is dict:
        marker = id(value)
        if marker in active:
            raise CanonicalizationError(
                'circular reference: object contains itself'
            )
        active.add(marker)
        try:
            entries = []
            for key, item in value.items():
                if type(key) is not str:
                    raise CanonicalizationError(
                        'object keys must be exact str'
                    )
                entries.append((_sort_key(key), key, item))
            entries.sort(key=lambda entry: entry[0])
            return '{' + ','.join(
                _serialize_string(key) + ':' + _serialize(item, active)
                for _, key, item in entries
            ) + '}'
        finally:
            active.discard(marker)

    raise CanonicalizationError(
        'value is not JSON-representable'
    )


def canonical_json_bytes(value: Any) -> bytes:
    """Return ``value`` as RFC 8785 canonical JSON, encoded as UTF-8.

    Accepts the JSON data model: ``None``, ``bool``, ``int``, ``float``,
    ``str``, ``list`` and ``dict``. Scalars (int/float/str) accept subclasses
    and normalize them by the builtin value, so ``enum.IntEnum`` works. Lists,
    dicts, object keys and top-level artifacts require EXACT builtins -- a
    subclass of list/dict/str can override iteration/equality and change what
    is serialized, so it is rejected. Tuples and other sequences are rejected
    rather than coerced. Integers are serialized via their IEEE-754 double and
    accepted only when they round-trip exactly (``MAX_SAFE_INTEGER`` is an app
    hint, not a limit).

    Raises:
        CanonicalizationError: the value is not representable under RFC 8785,
            including the case where nesting depth exceeds Python's recursion
            limit.
    """
    try:
        return _serialize(value, set()).encode('utf-8')
    except CanonicalizationError:
        raise
    except RecursionError:
        raise CanonicalizationError(
            'value nesting depth exceeds the recursion limit'
        ) from None


def canonical_sha256(value: Any) -> str:
    """Return the lowercase hex SHA-256 of ``value``'s canonical JSON bytes."""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def _require_hash_field(hash_field: Any) -> None:
    # Exact ``str`` only: a str subclass can forge membership in
    # SELF_HASH_FIELDS via an overridden __eq__/__hash__. The message carries
    # only fixed text -- never the untrusted value or its type -- so a __repr__
    # or __name__ that raises cannot leak a foreign exception.
    if type(hash_field) is not str or hash_field not in SELF_HASH_FIELDS:
        raise CanonicalizationError(
            'hash_field must be an exact str and one of '
            "['content_sha256', 'manifest_sha256']"
        )


def _require_artifact(artifact: Any) -> None:
    # Exact ``dict`` only: a dict subclass can override items()/get() to hide a
    # tampered payload and forge a matching hash, making verify lie.
    if type(artifact) is not dict:
        raise CanonicalizationError(
            'artifact must be an exact JSON object (dict)'
        )
    # Pre-validate EVERY top-level key as an exact str BEFORE any .get(), key
    # comparison or field removal. A str-subclass key can lie via __ne__ during
    # the `key != hash_field` strip and hide itself from the hash; checking the
    # type up front means that comparison is never reached. Messages carry only
    # fixed text, never the untrusted key or its type.
    for key in artifact:
        if type(key) is not str:
            raise CanonicalizationError(
                'artifact top-level keys must be exact str'
            )


def compute_self_hash(artifact: Any, hash_field: str) -> str:
    """Hash ``artifact`` with its own ``hash_field`` excluded.

    Implements steps 2-4 of ``contracts/README.md`` section 2. Only the
    *top-level* ``hash_field`` is removed; a field of the same name nested
    anywhere inside the artifact still takes part in the hash. Whatever value
    the top-level field currently holds is irrelevant -- a stale or absent hash
    yields the same digest.

    The artifact is never mutated.

    Raises:
        CanonicalizationError: unknown ``hash_field``, non-object ``artifact``,
            or an artifact that cannot be canonicalized.
    """
    _require_hash_field(hash_field)
    _require_artifact(artifact)

    stripped = {
        key: item for key, item in artifact.items() if key != hash_field
    }
    return canonical_sha256(stripped)


def verify_self_hash(artifact: Any, hash_field: str) -> bool:
    """Check ``artifact``'s stored ``hash_field`` against its recomputed hash.

    Implements ``contracts/README.md`` section 2 in the order the contract
    states, which decides what is a ``False`` and what is a raise:

      * step 1 -- a missing, wrongly typed or non-canonical hash string (it must
        be exactly 64 lowercase hex characters) is a verification *failure*, so
        this returns ``False`` without canonicalizing anything;
      * steps 2-4 -- an artifact that cannot be canonicalized is a broken
        artifact rather than a clean mismatch, so it *raises*;
      * step 5 -- the comparison is constant-time.

    An unknown ``hash_field`` always raises. Returning ``False`` there would let
    a caller believe it had verified something when it had merely misspelled a
    field name.

    Raises:
        CanonicalizationError: unknown ``hash_field``, non-object ``artifact``,
            or an artifact that cannot be canonicalized.
    """
    _require_hash_field(hash_field)
    _require_artifact(artifact)

    stored = artifact.get(hash_field)
    if not isinstance(stored, str) or _SHA256_HEX_RE.fullmatch(stored) is None:
        return False

    expected = compute_self_hash(artifact, hash_field)
    return hmac.compare_digest(stored, expected)
