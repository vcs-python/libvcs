"""Tests for typed Git partial-clone filters."""

from __future__ import annotations

import collections.abc
import dataclasses
import typing as t

import pytest

from libvcs import exc
from libvcs.cmd.git_filter import (
    Auto,
    BlobLimit,
    BlobNone,
    Combine,
    GitFilter,
    ObjectType,
    SparseOid,
    TreeDepth,
    coerce_filter,
    filter_specs,
    from_mapping,
    parse_filter,
)

if t.TYPE_CHECKING:
    from libvcs.sync.git import GitSync


class FilterFixture(t.NamedTuple):
    """Canonical filter model, kind tag, and spec tuple."""

    test_id: str
    model: GitFilter
    kind: str
    spec: str


FILTER_FIXTURES = [
    FilterFixture("blob-none", BlobNone(), "blob:none", "blob:none"),
    FilterFixture("blob-limit-int", BlobLimit(1024), "blob:limit", "blob:limit=1024"),
    FilterFixture(
        "blob-limit-octal-string",
        BlobLimit("001024"),
        "blob:limit",
        "blob:limit=001024",
    ),
    FilterFixture("blob-limit-unit", BlobLimit("4m"), "blob:limit", "blob:limit=4m"),
    FilterFixture("tree-depth", TreeDepth(2), "tree", "tree:2"),
    FilterFixture(
        "object-type", ObjectType("commit"), "object:type", "object:type=commit"
    ),
    FilterFixture(
        "sparse-oid",
        SparseOid("refs/filters/base"),
        "sparse:oid",
        "sparse:oid=refs/filters/base",
    ),
    FilterFixture("auto", Auto(), "auto", "auto"),
    FilterFixture(
        "combine",
        Combine((BlobNone(), TreeDepth(1))),
        "combine",
        "combine:blob:none+tree:1",
    ),
    FilterFixture(
        "combine-escaped",
        Combine((SparseOid("refs/filters/a b+c"),)),
        "combine",
        "combine:sparse:oid=refs/filters/a%20b%2Bc",
    ),
]


@pytest.mark.parametrize(
    ("model", "kind", "spec"),
    [(fixture.model, fixture.kind, fixture.spec) for fixture in FILTER_FIXTURES],
    ids=[fixture.test_id for fixture in FILTER_FIXTURES],
)
def test_filter_canonical_round_trip(
    model: GitFilter,
    kind: str,
    spec: str,
) -> None:
    """Each model exposes kind, renders via str()/to_spec(), and parses back."""
    assert model.kind == kind
    assert model.to_spec() == spec
    assert str(model) == spec
    assert filter_specs(model) == (spec,)
    assert parse_filter(spec) == model
    assert coerce_filter(spec) == model


class NativeUlongFixture(t.NamedTuple):
    """Alternate Git unsigned-long filter spec and canonical equivalents."""

    test_id: str
    native_spec: str
    serialized_spec: str
    equivalent_spec: str


NATIVE_ULONG_FIXTURES = [
    NativeUlongFixture(
        "blob-octal", "blob:limit=010", "blob:limit=010", "blob:limit=8"
    ),
    NativeUlongFixture(
        "blob-plus", "blob:limit=+10", "blob:limit=+10", "blob:limit=10"
    ),
    NativeUlongFixture(
        "blob-hex", "blob:limit=0x10", "blob:limit=0x10", "blob:limit=16"
    ),
    NativeUlongFixture("blob-kib", "blob:limit=1K", "blob:limit=1K", "blob:limit=1024"),
    NativeUlongFixture("tree-octal", "tree:010", "tree:8", "tree:8"),
    NativeUlongFixture("tree-plus", "tree:+10", "tree:10", "tree:10"),
    NativeUlongFixture("tree-hex", "tree:0x10", "tree:16", "tree:16"),
    NativeUlongFixture("tree-kib", "tree:1K", "tree:1024", "tree:1024"),
]


@pytest.mark.parametrize(
    ("native_spec", "serialized_spec", "equivalent_spec"),
    [
        (fixture.native_spec, fixture.serialized_spec, fixture.equivalent_spec)
        for fixture in NATIVE_ULONG_FIXTURES
    ],
    ids=[fixture.test_id for fixture in NATIVE_ULONG_FIXTURES],
)
def test_filter_parser_preserves_native_git_ulong_semantics(
    native_spec: str,
    serialized_spec: str,
    equivalent_spec: str,
    git_repo: GitSync,
) -> None:
    """Accepted alternate integers select the same real Git objects."""
    parsed_spec = filter_specs(parse_filter(native_spec))

    assert parsed_spec == (serialized_spec,)
    assert git_repo.cmd.run(
        ["rev-list", "--objects", f"--filter={native_spec}", "HEAD"]
    ) == git_repo.cmd.run(
        ["rev-list", "--objects", f"--filter={equivalent_spec}", "HEAD"]
    )


@pytest.mark.parametrize("spec", ["blob:limit=08", "tree:08"])
def test_filter_parser_rejects_values_rejected_by_git(
    spec: str,
    git_repo: GitSync,
) -> None:
    """Invalid octal values fail in libvcs and real Git."""
    with pytest.raises(ValueError):
        parse_filter(spec)
    with pytest.raises(exc.CommandError):
        git_repo.cmd.run(
            ["rev-list", "--objects", f"--filter={spec}", "HEAD"],
            check_returncode=True,
        )


class MappingFixture(t.NamedTuple):
    """Kind-tagged filter mapping and expected model."""

    test_id: str
    mapping: dict[str, object]
    expected: GitFilter


MAPPING_FIXTURES = [
    MappingFixture("blob-none", {"kind": "blob:none"}, BlobNone()),
    MappingFixture(
        "blob-limit", {"kind": "blob:limit", "limit": "5k"}, BlobLimit("5k")
    ),
    MappingFixture("tree", {"kind": "tree", "depth": 3}, TreeDepth(3)),
    MappingFixture(
        "object-type", {"kind": "object:type", "type": "tag"}, ObjectType("tag")
    ),
    MappingFixture(
        "sparse-oid",
        {"kind": "sparse:oid", "oid": "refs/filters/base"},
        SparseOid("refs/filters/base"),
    ),
    MappingFixture("auto", {"kind": "auto"}, Auto()),
    MappingFixture(
        "combine",
        {
            "kind": "combine",
            "filters": [
                {"kind": "blob:none"},
                {"kind": "tree", "depth": 2},
            ],
        },
        Combine((BlobNone(), TreeDepth(2))),
    ),
]


@pytest.mark.parametrize(
    ("mapping", "expected"),
    [(fixture.mapping, fixture.expected) for fixture in MAPPING_FIXTURES],
    ids=[fixture.test_id for fixture in MAPPING_FIXTURES],
)
def test_filter_from_mapping(
    mapping: dict[str, object],
    expected: GitFilter,
) -> None:
    """Kind-tagged mappings produce typed filters."""
    assert from_mapping(mapping) == expected
    assert coerce_filter(mapping) == expected


def test_filter_sequence_is_a_combine_model_but_preserves_command_flags() -> None:
    """Coercion combines a sequence while command serialization keeps its items."""
    value = ["blob:none", {"kind": "tree", "depth": 2}]

    assert coerce_filter(value) == Combine((BlobNone(), TreeDepth(2)))
    assert filter_specs(value) == ("blob:none", "tree:2")


def test_filter_models_are_immutable() -> None:
    """Filter values use slots and cannot change after validation."""
    value = BlobLimit(10)

    assert not hasattr(value, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        value.limit = 20  # ty: ignore[invalid-assignment]


class InvalidModelFixture(t.NamedTuple):
    """Invalid direct filter constructor call and expected error match."""

    test_id: str
    factory: collections.abc.Callable[[], object]
    match: str


INVALID_MODEL_FIXTURES = [
    InvalidModelFixture("limit-bool", lambda: BlobLimit(True), "limit"),
    InvalidModelFixture("limit-negative", lambda: BlobLimit(-1), "limit"),
    InvalidModelFixture("limit-bad-unit", lambda: BlobLimit("1t"), "limit"),
    InvalidModelFixture(
        "limit-uint64-overflow", lambda: BlobLimit("18446744073709551616"), "limit"
    ),
    InvalidModelFixture("depth-bool", lambda: TreeDepth(False), "depth"),
    InvalidModelFixture("depth-negative", lambda: TreeDepth(-1), "depth"),
    InvalidModelFixture(
        "type-unknown", lambda: ObjectType(t.cast(t.Any, "delta")), "type"
    ),
    InvalidModelFixture("oid-empty", lambda: SparseOid(""), "oid"),
    InvalidModelFixture("oid-newline", lambda: SparseOid("bad\nref"), "oid"),
    InvalidModelFixture("combine-empty", lambda: Combine(()), "filters"),
    InvalidModelFixture("combine-auto", lambda: Combine((Auto(),)), "auto"),
]


@pytest.mark.parametrize(
    ("factory", "match"),
    [(fixture.factory, fixture.match) for fixture in INVALID_MODEL_FIXTURES],
    ids=[fixture.test_id for fixture in INVALID_MODEL_FIXTURES],
)
def test_filter_model_rejects_invalid_fields(
    factory: collections.abc.Callable[[], object],
    match: str,
) -> None:
    """Direct model construction enforces the Git grammar."""
    with pytest.raises(ValueError, match=match):
        factory()


class InvalidConfigFixture(t.NamedTuple):
    """Invalid filter coercion value and expected error match."""

    test_id: str
    value: object
    match: str


INVALID_CONFIG_FIXTURES = [
    InvalidConfigFixture("none", None, "filter"),
    InvalidConfigFixture("empty-sequence", [], "nonempty"),
    InvalidConfigFixture(
        "sequence-with-auto", ["blob:none", "auto"], r"filter\[1\].*auto"
    ),
    InvalidConfigFixture("sequence-single-auto", [Auto()], r"filter\[0\].*auto"),
    InvalidConfigFixture("sequence-invalid-item", ["blob:none", "wat"], r"filter\[1\]"),
    InvalidConfigFixture(
        "extra-field-blob-none", {"kind": "blob:none", "depth": 1}, "depth"
    ),
    InvalidConfigFixture("missing-limit", {"kind": "blob:limit"}, "limit"),
    InvalidConfigFixture("wrong-field-tree", {"kind": "tree", "limit": 1}, "limit"),
    InvalidConfigFixture("unknown-kind", {"kind": "unknown"}, "kind"),
    InvalidConfigFixture(
        "combine-empty-filters", {"kind": "combine", "filters": []}, "filters"
    ),
    InvalidConfigFixture(
        "combine-string-filters", {"kind": "combine", "filters": "blob:none"}, "filters"
    ),
]


@pytest.mark.parametrize(
    ("value", "match"),
    [(fixture.value, fixture.match) for fixture in INVALID_CONFIG_FIXTURES],
    ids=[fixture.test_id for fixture in INVALID_CONFIG_FIXTURES],
)
def test_filter_coercion_rejects_invalid_config(
    value: object,
    match: str,
) -> None:
    """Config errors name the bad field or list item."""
    with pytest.raises(ValueError, match=match):
        coerce_filter(value)


@pytest.mark.parametrize(
    "spec",
    [
        "",
        "blob:limit=-1",
        "blob:limit=true",
        "tree:-1",
        "object:type=delta",
        "sparse:oid=",
        "blob:none\n",
        "sparse:oid=bad\x00ref",
        "combine:",
        "combine:+blob:none",
        "combine:blob:none+",
        "combine:auto",
        "combine:blob%",
        "combine:blob%2",
        "combine:blob%zz",
        "combine:blob:none tree:1",
        "combine:sparse:oid=bad%00ref",
    ],
)
def test_parse_filter_rejects_malformed_specs(spec: str) -> None:
    """Malformed filter specs fail without consulting Git."""
    with pytest.raises(ValueError):
        parse_filter(spec)


def test_filter_specs_treats_none_as_no_filter() -> None:
    """Only the optional command serializer accepts None."""
    assert filter_specs(None) == ()


def test_filter_recursion_is_bounded() -> None:
    """Nested config cannot recurse without limit."""
    value: dict[str, object] = {"kind": "blob:none"}
    for _ in range(40):
        value = {"kind": "combine", "filters": [value]}

    with pytest.raises(ValueError, match="nesting"):
        coerce_filter(value)


def test_filter_model_recursion_is_bounded() -> None:
    """Direct model construction has the same nesting limit as parsing."""
    value: GitFilter = BlobNone()

    with pytest.raises(ValueError, match="nesting"):
        for _ in range(40):
            value = Combine((value,))
