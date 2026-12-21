# -*- coding: utf-8 -*-
"""ERA3 三代编号映射专项测试。"""
import pytest

import core.strategy_generations as sg
from core.strategy_catalog import load_registry


def test_era3_table_shape():
    assert len(sg.V35_TO_V36_P5) == 33
    assert sum(1 for v in sg.V35_TO_V36_P5.values() if v is None) == 5
    mapped = {v for v in sg.V35_TO_V36_P5.values() if v}
    assert mapped | set(sg.ERA3_ONLY_P5) == {f"P5-{i:02d}" for i in range(1, 32)}
    assert len(mapped | set(sg.ERA3_ONLY_P5)) == 31


def test_era3_boundaries():
    assert sg.is_era3("") is True
    assert sg.is_era3("20261220") is False
    assert sg.is_era3("20261221") is True


@pytest.mark.parametrize("sid,date,want", [
    ("P5-05A", "20261116", None),
    ("P5-01", "20261116", "P5-07"),
    ("P5-13", "20261218", "P5-10"),
    ("P5-07", "20261221", "P5-07"),
    ("P5-29", "20261218", "P5-24"),
    ("P5-29", "20261221", "P5-29"),
    ("P5-31", "20261218", "P5-26"),
    ("P5-31", "20261221", "P5-31"),
])
def test_three_generation_chain(sid, date, want):
    assert sg.canonical_for_era(sid, date) == want


def test_registry_p5_matches_era3():
    reg = load_registry(force=True)
    sids = sorted(r["strategy_id"] for r in reg if r["pool"] == "p5")
    assert sids == sorted({f"P5-{i:02d}" for i in range(1, 32)})
    assert len(reg) == 70
