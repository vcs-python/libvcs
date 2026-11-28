"""Typed Git object filters for partial clone and fetch operations."""

# Filter config exposes one predictable ValueError surface for type and value errors.
# ruff: noqa: TRY004

from __future__ import annotations

import collections.abc
import dataclasses
import re
import typing as t

_MAX_UINT = 2**64 - 1
_MAX_NESTING = 32
_GIT_ULONG_RE = re.compile(
    r"[\t\v\f ]*\+?"
    r"(?P<number>0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)"
    r"(?P<unit>[kKmMgG]?)\Z"
)
_LIMIT_MULTIPLIERS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_OBJECT_TYPES = ("blob", "tree", "commit", "tag")
_RESERVED_NON_WHITESPACE = frozenset("~`!@#$^&*()[]{}\\;'\",<>?")


def _validate_uint(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"{field} must be an integer"
        raise ValueError(msg)
    if not 0 <= value <= _MAX_UINT:
        msg = f"{field} must be between 0 and {_MAX_UINT}"
        raise ValueError(msg)
    return value


def _parse_git_ulong(value: str, *, field: str) -> int:
    match = _GIT_ULONG_RE.fullmatch(value)
    if match is None:
        msg = f"{field} must use Git unsigned-long syntax"
        raise ValueError(msg)
    raw_number = match.group("number")
    if raw_number.lower().startswith("0x"):
        base = 16
    elif len(raw_number) > 1 and raw_number.startswith("0"):
        base = 8
    else:
        base = 10
    number = int(raw_number, base)
    multiplier = _LIMIT_MULTIPLIERS[match.group("unit").lower()]
    if number > _MAX_UINT // multiplier:
        msg = f"{field} must not exceed {_MAX_UINT}"
        raise ValueError(msg)
    return number * multiplier


def _validate_limit(value: object) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        msg = "limit must be an integer or Git unsigned-long string"
        raise ValueError(msg)
    if isinstance(value, int):
        _validate_uint(value, field="limit")
        return
    _parse_git_ulong(value, field="limit")


def _validate_oid(value: object) -> None:
    if not isinstance(value, str) or not value:
        msg = "oid must be a nonempty string"
        raise ValueError(msg)
    if any(character in value for character in ("\x00", "\r", "\n")):
        msg = "oid must not contain NUL or newlines"
        raise ValueError(msg)


@dataclasses.dataclass(frozen=True, slots=True)
class BlobNone:
    """Omit all blobs until Git needs them."""

    kind: t.ClassVar[t.Literal["blob:none"]] = "blob:none"

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return "blob:none"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class BlobLimit:
    """Omit blobs at or above a byte limit.

    Attributes
    ----------
    limit : int | str
        Byte threshold as an unsigned 64-bit integer or Git unsigned-long
        string (such as ``"4m"`` or ``"001024"``). Plain decimal strings
        normalize to ``int``.
    """

    limit: int | str

    kind: t.ClassVar[t.Literal["blob:limit"]] = "blob:limit"

    def __post_init__(self) -> None:
        """Validate the limit against Git's unsigned-long grammar."""
        _validate_limit(self.limit)
        if isinstance(self.limit, str) and re.fullmatch(
            r"(?:0|[1-9][0-9]*)", self.limit
        ):
            object.__setattr__(self, "limit", int(self.limit))

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return f"blob:limit={self.limit}"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class TreeDepth:
    """Omit trees and blobs at or beyond a traversal depth.

    Attributes
    ----------
    depth : int
        Maximum unsigned 64-bit traversal depth (``0`` omits all trees and
        blobs from the root commit).
    """

    depth: int

    kind: t.ClassVar[t.Literal["tree"]] = "tree"

    def __post_init__(self) -> None:
        """Validate the traversal depth."""
        _validate_uint(self.depth, field="depth")

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return f"tree:{self.depth}"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class ObjectType:
    """Include one Git object type.

    Attributes
    ----------
    type : {"blob", "tree", "commit", "tag"}
        Git object type retained during pack transfer.
    """

    type: t.Literal["blob", "tree", "commit", "tag"]

    kind: t.ClassVar[t.Literal["object:type"]] = "object:type"

    def __post_init__(self) -> None:
        """Validate the object type."""
        if self.type not in _OBJECT_TYPES:
            msg = "type must be blob, tree, commit, or tag"
            raise ValueError(msg)

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return f"object:type={self.type}"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class SparseOid:
    """Read sparse-checkout patterns from a Git object.

    Attributes
    ----------
    oid : str
        Object name or ref path holding sparse-checkout patterns on the remote.
    """

    oid: str

    kind: t.ClassVar[t.Literal["sparse:oid"]] = "sparse:oid"

    def __post_init__(self) -> None:
        """Validate the object name."""
        _validate_oid(self.oid)

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return f"sparse:oid={self.oid}"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class Auto:
    """Let Git choose the filter from server recommendations."""

    kind: t.ClassVar[t.Literal["auto"]] = "auto"

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return "auto"

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


@dataclasses.dataclass(frozen=True, slots=True)
class Combine:
    """Apply each child filter as one Git combine filter.

    Attributes
    ----------
    filters : tuple[GitFilter, ...]
        Nonempty tuple of child filters, excluding :class:`Auto`, nested at
        most 32 levels deep.
    """

    filters: tuple[GitFilter, ...]

    kind: t.ClassVar[t.Literal["combine"]] = "combine"

    def __post_init__(self) -> None:
        """Validate the child filters."""
        if not isinstance(self.filters, tuple) or not self.filters:
            msg = "filters must be a nonempty tuple"
            raise ValueError(msg)
        for index, child in enumerate(self.filters):
            if not isinstance(child, _FILTER_TYPES):
                msg = f"filters[{index}] must be a Git filter"
                raise ValueError(msg)
            if isinstance(child, Auto):
                msg = f"filters[{index}]: auto cannot be combined"
                raise ValueError(msg)
        stack = [(child, 1) for child in self.filters]
        while stack:
            child, depth = stack.pop()
            if depth > _MAX_NESTING:
                msg = f"filter nesting exceeds {_MAX_NESTING} levels"
                raise ValueError(msg)
            if isinstance(child, Combine):
                stack.extend((nested, depth + 1) for nested in child.filters)

    def to_spec(self) -> str:
        """Return Git's canonical filter specification."""
        return "combine:" + "+".join(
            _encode_subfilter(child.to_spec()) for child in self.filters
        )

    def __str__(self) -> str:
        """Return Git's canonical filter specification."""
        return self.to_spec()


GitFilter: t.TypeAlias = (
    BlobNone | BlobLimit | TreeDepth | ObjectType | SparseOid | Auto | Combine
)
"""A validated Git partial-clone filter."""

GitFilterInput: t.TypeAlias = (
    GitFilter
    | str
    | collections.abc.Mapping[str, object]
    | collections.abc.Sequence[object]
)
"""A filter model, spec, kind-tagged mapping, or nonempty sequence."""

_FILTER_TYPES = (BlobNone, BlobLimit, TreeDepth, ObjectType, SparseOid, Auto, Combine)


def _encode_subfilter(spec: str) -> str:
    encoded: list[str] = []
    for byte in spec.encode():
        character = chr(byte)
        if (
            32 < byte < 127
            and character not in _RESERVED_NON_WHITESPACE
            and character not in "%+"
        ):
            encoded.append(character)
        else:
            encoded.append(f"%{byte:02X}")
    return "".join(encoded)


def _decode_subfilter(spec: str) -> str:
    decoded = bytearray()
    index = 0
    while index < len(spec):
        character = spec[index]
        if character == "%":
            escape = spec[index + 1 : index + 3]
            if len(escape) != 2 or not all(
                c in "0123456789abcdefABCDEF" for c in escape
            ):
                msg = "malformed percent escape in combine filter"
                raise ValueError(msg)
            decoded.append(int(escape, 16))
            index += 3
            continue
        if ord(character) <= 32 or character in _RESERVED_NON_WHITESPACE:
            msg = f"reserved character {character!r} in combine filter"
            raise ValueError(msg)
        decoded.extend(character.encode())
        index += 1
    if 0 in decoded:
        msg = "NUL is not allowed in a filter"
        raise ValueError(msg)
    try:
        return decoded.decode()
    except UnicodeDecodeError as error:
        msg = "combine filter is not valid UTF-8"
        raise ValueError(msg) from error


_T = t.TypeVar("_T")


def _coerce_children(
    items: collections.abc.Sequence[_T],
    *,
    label: str,
    convert: collections.abc.Callable[[_T], GitFilter],
) -> tuple[GitFilter, ...]:
    children: list[GitFilter] = []
    for index, item in enumerate(items):
        try:
            child = convert(item)
        except ValueError as error:
            msg = f"{label}[{index}]: {error}"
            raise ValueError(msg) from None
        if isinstance(child, Auto):
            msg = f"{label}[{index}]: auto cannot be combined"
            raise ValueError(msg)
        children.append(child)
    return tuple(children)


def _parse_filter(spec: str, *, depth: int) -> GitFilter:
    if depth > _MAX_NESTING:
        msg = f"filter nesting exceeds {_MAX_NESTING} levels"
        raise ValueError(msg)
    if not isinstance(spec, str) or not spec:
        msg = "filter spec must be a nonempty string"
        raise ValueError(msg)
    if any(character in spec for character in ("\x00", "\r", "\n")):
        msg = "filter spec must not contain NUL or newlines"
        raise ValueError(msg)
    if spec == "blob:none":
        return BlobNone()
    if spec.startswith("blob:limit="):
        return BlobLimit(spec.removeprefix("blob:limit="))
    if spec.startswith("tree:"):
        raw_depth = spec.removeprefix("tree:")
        return TreeDepth(_parse_git_ulong(raw_depth, field="depth"))
    if spec.startswith("object:type="):
        raw_type = spec.removeprefix("object:type=")
        if raw_type not in _OBJECT_TYPES:
            msg = "type must be blob, tree, commit, or tag"
            raise ValueError(msg)
        return ObjectType(t.cast(t.Literal["blob", "tree", "commit", "tag"], raw_type))
    if spec.startswith("sparse:oid="):
        return SparseOid(spec.removeprefix("sparse:oid="))
    if spec == "auto":
        return Auto()
    if spec.startswith("combine:"):
        raw_children = spec.removeprefix("combine:").split("+")
        if not raw_children or any(not child for child in raw_children):
            msg = "combine filters must contain nonempty children"
            raise ValueError(msg)
        return Combine(
            _coerce_children(
                raw_children,
                label="filters",
                convert=lambda raw_child: _parse_filter(
                    _decode_subfilter(raw_child), depth=depth + 1
                ),
            )
        )
    msg = f"invalid filter spec {spec!r}"
    raise ValueError(msg)


def parse_filter(spec: str) -> GitFilter:
    """Parse one Git filter specification without running Git.

    Parameters
    ----------
    spec : str
        Native ``--filter=<spec>`` string, including ``combine:`` percent
        escapes.

    Returns
    -------
    GitFilter
        Validated filter model corresponding to ``spec``.

    Raises
    ------
    ValueError
        If ``spec`` is empty, contains NUL or newlines, exceeds 64-bit bounds
        or 32 nesting levels, embeds ``auto`` inside ``combine:``, or violates
        Git's filter grammar.

    Examples
    --------
    >>> parse_filter("blob:limit=4m")
    BlobLimit(limit='4m')
    >>> parse_filter("combine:blob:none+tree:1")
    Combine(filters=(BlobNone(), TreeDepth(depth=1)))
    """
    return _parse_filter(spec, depth=0)


def _check_mapping_fields(
    value: collections.abc.Mapping[str, object],
    *,
    expected: frozenset[str],
) -> None:
    fields = set(value)
    unexpected = fields - expected
    missing = expected - fields
    if unexpected:
        msg = f"unsupported field {min(unexpected, key=str)!r}"
        raise ValueError(msg)
    if missing:
        msg = f"missing field {min(missing)!r}"
        raise ValueError(msg)


def _from_mapping(
    value: collections.abc.Mapping[str, object], *, depth: int
) -> GitFilter:
    if depth > _MAX_NESTING:
        msg = f"filter nesting exceeds {_MAX_NESTING} levels"
        raise ValueError(msg)
    kind = value.get("kind")
    if not isinstance(kind, str):
        msg = "kind must be a string"
        raise ValueError(msg)
    if kind == "blob:none":
        _check_mapping_fields(value, expected=frozenset(("kind",)))
        return BlobNone()
    if kind == "blob:limit":
        _check_mapping_fields(value, expected=frozenset(("kind", "limit")))
        return BlobLimit(t.cast(int | str, value["limit"]))
    if kind == "tree":
        _check_mapping_fields(value, expected=frozenset(("kind", "depth")))
        return TreeDepth(t.cast(int, value["depth"]))
    if kind == "object:type":
        _check_mapping_fields(value, expected=frozenset(("kind", "type")))
        return ObjectType(
            t.cast(t.Literal["blob", "tree", "commit", "tag"], value["type"])
        )
    if kind == "sparse:oid":
        _check_mapping_fields(value, expected=frozenset(("kind", "oid")))
        return SparseOid(t.cast(str, value["oid"]))
    if kind == "auto":
        _check_mapping_fields(value, expected=frozenset(("kind",)))
        return Auto()
    if kind == "combine":
        _check_mapping_fields(value, expected=frozenset(("kind", "filters")))
        raw_filters = value["filters"]
        if (
            not isinstance(raw_filters, collections.abc.Sequence)
            or isinstance(raw_filters, (str, bytes, bytearray))
            or not raw_filters
        ):
            msg = "filters must be a nonempty sequence"
            raise ValueError(msg)
        return Combine(
            _coerce_children(
                raw_filters,
                label="filters",
                convert=lambda raw_filter: _coerce_filter(raw_filter, depth=depth + 1),
            )
        )
    msg = f"unknown kind {kind!r}"
    raise ValueError(msg)


def from_mapping(value: collections.abc.Mapping[str, object]) -> GitFilter:
    """Build one Git filter from a kind-tagged mapping.

    Parameters
    ----------
    value : Mapping[str, object]
        Mapping carrying ``"kind"`` and the exact required fields for that
        filter kind.

    Returns
    -------
    GitFilter
        Validated filter model built from ``value``.

    Raises
    ------
    ValueError
        If ``"kind"`` is missing or unknown, any required field is absent or
        unsupported, or field values fail filter validation.

    Examples
    --------
    >>> from_mapping({"kind": "tree", "depth": 0})
    TreeDepth(depth=0)
    """
    return _from_mapping(value, depth=0)


def _coerce_filter(value: object, *, depth: int) -> GitFilter:
    if depth > _MAX_NESTING:
        msg = f"filter nesting exceeds {_MAX_NESTING} levels"
        raise ValueError(msg)
    if isinstance(value, _FILTER_TYPES):
        return value
    if isinstance(value, str):
        return _parse_filter(value, depth=depth)
    if isinstance(value, collections.abc.Mapping):
        return _from_mapping(value, depth=depth)
    if isinstance(value, collections.abc.Sequence) and not isinstance(
        value, (bytes, bytearray)
    ):
        if not value:
            msg = "filter sequence must be nonempty"
            raise ValueError(msg)
        return Combine(
            _coerce_children(
                value,
                label="filter",
                convert=lambda item: _coerce_filter(item, depth=depth + 1),
            )
        )
    msg = "filter must be a model, spec string, mapping, or nonempty sequence"
    raise ValueError(msg)


def coerce_filter(value: object) -> GitFilter:
    """Validate and convert one accepted filter value to a model.

    Parameters
    ----------
    value : object
        A filter dataclass, native spec string, kind-tagged mapping, or
        nonempty sequence of non-``auto`` filter inputs.

    Returns
    -------
    GitFilter
        Validated filter model (sequences return :class:`Combine`).

    Raises
    ------
    ValueError
        If ``value`` is ``None``, empty, an unsupported type, or invalid under
        Git's filter rules.

    Examples
    --------
    >>> coerce_filter(["blob:none", {"kind": "tree", "depth": 1}])
    Combine(filters=(BlobNone(), TreeDepth(depth=1)))
    """
    return _coerce_filter(value, depth=0)


def filter_specs(value: GitFilterInput | None) -> tuple[str, ...]:
    """Return canonical specs, preserving one flag per sequence item.

    Parameters
    ----------
    value : GitFilterInput | None
        Optional filter input. Sequences emit one ``--filter`` spec per item
        rather than collapsing into a single ``combine:`` spec.

    Returns
    -------
    tuple[str, ...]
        Canonical filter specifications, or ``()`` when ``value`` is ``None``.

    Raises
    ------
    ValueError
        If ``value`` or any sequence element fails filter validation, or if a
        sequence contains ``auto``.

    Examples
    --------
    >>> filter_specs(["blob:none", TreeDepth(2)])
    ('blob:none', 'tree:2')
    >>> filter_specs(None)
    ()
    """
    if value is None:
        return ()
    if isinstance(value, collections.abc.Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        if not value:
            msg = "filter sequence must be nonempty"
            raise ValueError(msg)
        filters = _coerce_children(
            value,
            label="filter",
            convert=lambda item: _coerce_filter(item, depth=0),
        )
        return tuple(item.to_spec() for item in filters)
    return (coerce_filter(value).to_spec(),)


__all__ = [
    "Auto",
    "BlobLimit",
    "BlobNone",
    "Combine",
    "GitFilter",
    "GitFilterInput",
    "ObjectType",
    "SparseOid",
    "TreeDepth",
    "coerce_filter",
    "filter_specs",
    "from_mapping",
    "parse_filter",
]
