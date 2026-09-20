"""Tests for typed Git partial-clone filters."""

from __future__ import annotations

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


@pytest.mark.parametrize(
    ("native_spec", "serialized_spec", "equivalent_spec"),
    [
        ("blob:limit=010", "blob:limit=010", "blob:limit=8"),
        ("blob:limit=+10", "blob:limit=+10", "blob:limit=10"),
        ("blob:limit=0x10", "blob:limit=0x10", "blob:limit=16"),
        ("blob:limit=1K", "blob:limit=1K", "blob:limit=1024"),
        ("tree:010", "tree:8", "tree:8"),
        ("tree:+10", "tree:10", "tree:10"),
        ("tree:0x10", "tree:16", "tree:16"),
        ("tree:1K", "tree:1024", "tree:1024"),
    ],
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


@pytest.mark.parametrize(
    ("mapping", "expected"),
    [
        ({"kind": "blob:none"}, BlobNone()),
        ({"kind": "blob:limit", "limit": "5k"}, BlobLimit("5k")),
        ({"kind": "tree", "depth": 3}, TreeDepth(3)),
        ({"kind": "object:type", "type": "tag"}, ObjectType("tag")),
        (
            {"kind": "sparse:oid", "oid": "refs/filters/base"},
            SparseOid("refs/filters/base"),
        ),
        ({"kind": "auto"}, Auto()),
        (
            {
                "kind": "combine",
                "filters": [
                    {"kind": "blob:none"},
                    {"kind": "tree", "depth": 2},
                ],
            },
            Combine((BlobNone(), TreeDepth(2))),
        ),
    ],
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
    """Filter values cannot change after validation."""
    value = BlobLimit(10)

    with pytest.raises(dataclasses.FrozenInstanceError):
        value.limit = 20  # type: ignore[misc]


@pytest.mark.parametrize(
    ("factory", "match"),
    [
        (lambda: BlobLimit(True), "limit"),
        (lambda: BlobLimit(-1), "limit"),
        (lambda: BlobLimit("1t"), "limit"),
        (lambda: BlobLimit("18446744073709551616"), "limit"),
        (lambda: TreeDepth(False), "depth"),
        (lambda: TreeDepth(-1), "depth"),
        (lambda: ObjectType(t.cast(t.Any, "delta")), "type"),
        (lambda: SparseOid(""), "oid"),
        (lambda: SparseOid("bad\nref"), "oid"),
        (lambda: Combine(()), "filters"),
        (lambda: Combine((Auto(),)), "auto"),
    ],
)
def test_filter_model_rejects_invalid_fields(
    factory: t.Callable[[], object],
    match: str,
) -> None:
    """Direct model construction enforces the Git grammar."""
    with pytest.raises(ValueError, match=match):
        factory()


@pytest.mark.parametrize(
    ("value", "match"),
    [
        (None, "filter"),
        ([], "nonempty"),
        (["blob:none", "auto"], r"filter\[1\].*auto"),
        (["blob:none", "wat"], r"filter\[1\]"),
        ({"kind": "blob:none", "depth": 1}, "depth"),
        ({"kind": "blob:limit"}, "limit"),
        ({"kind": "tree", "limit": 1}, "limit"),
        ({"kind": "unknown"}, "kind"),
        ({"kind": "combine", "filters": []}, "filters"),
        ({"kind": "combine", "filters": "blob:none"}, "filters"),
    ],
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
