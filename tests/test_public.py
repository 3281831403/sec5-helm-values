"""Public smoke tests for Helm values merging."""

from __future__ import annotations

import pytest

from helmvals import ValuesError, batch_merge, merge, parse_values


def test_lists_are_replaced_not_concatenated():
    assert merge({"ports": [80, 443]}, {"ports": [8080]}) == {"ports": [8080]}


def test_null_removes_the_key():
    assert merge({"debug": True, "level": 3}, {"debug": None}) == {"level": 3}


def test_duplicate_keys_in_a_document_are_rejected():
    with pytest.raises(ValuesError) as excinfo:
        parse_values("image:\n  tag: v1\n  tag: v2\n")
    assert excinfo.value.code == "duplicate-key"


def test_batch_items_keep_their_own_base():
    items = [
        {"base": {"a": 1}, "override": {"b": 2}},
        {"base": {"c": 3}, "override": {"d": 4}},
    ]
    results = batch_merge(items)
    assert results[0]["values"] == {"a": 1, "b": 2}
    assert results[1]["values"] == {"c": 3, "d": 4}


def test_mapping_over_scalar_is_a_type_conflict():
    with pytest.raises(ValuesError) as excinfo:
        merge({"image": "nginx"}, {"image": {"tag": "v2"}})
    assert excinfo.value.code == "type-conflict"
    relaxed = merge({"image": "nginx"}, {"image": {"tag": "v2"}}, {"allow_type_change": True})
    assert relaxed == {"image": {"tag": "v2"}}