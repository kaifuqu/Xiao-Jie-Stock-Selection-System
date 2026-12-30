# -*- coding: utf-8 -*-
"""ERA3/ERA4 编号映射专项测试（ERA4 = 2026-12-29 全局重编号）。"""
import pytest

import core.strategy_generations as sg
from core.strategy_catalog import load_registry


def test_era3_table_shape():
    assert len(sg.V35_TO_V36_P5) == 33
    assert sum(1 for v in sg.V35_TO_V36_P5.values() if v is None) == 5
    mapped = {v for v in sg.V35_TO_V36_P5.values() if v}
    assert mapped | set(sg.ERA3_ONLY_P5) == {f"P5-{i:02d}" for i in range(1, 32)}
    assert len(mapped | set(sg.ERA3_ONLY_P5)) == 31


def test_era4_table_shape():
    assert len(sg.ERA3_TO_ERA4_P3) == 18
    assert len(sg.ERA3_TO_ERA4_P4) == 23
    assert len(sg.ERA3_TO_ERA4_P5) == 34
    assert len(set(sg.ERA3_TO_ERA4_P3.values())) == 18
    assert len(set(sg.ERA3_TO_ERA4_P4.values())) == 23
    assert len(set(sg.ERA3_TO_ERA4_P5.values())) == 34
    assert set(sg.ERA3_TO_ERA4_P3.values()) == {f"P3-{i:02d}" for i in range(1, 19)}
    assert set(sg.ERA3_TO_ERA4_P4.values()) == {f"P4-{i:02d}" for i in range(1, 24)}
    assert set(sg.ERA3_TO_ERA4_P5.values()) == {f"P5-{i:02d}" for i in range(1, 35)}
    assert sg.is_era4("20261228") is False
    assert sg.is_era4("20261229") is True


def test_era3_boundaries():
    assert sg.is_era3("") is True
    assert sg.is_era3("20261220") is False
    assert sg.is_era3("20261221") is True


@pytest.mark.parametrize("sid,date,want_v3,want_v4", [
    ("P5-05A", "20261116", None, []),
    ("P5-01", "20261116", "P5-07", ["P5-07"]),
    ("P5-13", "20261218", "P5-10", ["P5-10"]),
    ("P5-07", "20261221", "P5-07", ["P5-07"]),
    ("P5-29", "20261218", "P5-24", ["P5-21"]),
    ("P5-29", "20261221", "P5-29", ["P5-29"]),
    ("P5-31", "20261218", "P5-26", ["P5-23"]),
    ("P5-31", "20261221", "P5-31", ["P5-31"]),
])
def test_four_generation_chain(sid, date, want_v3, want_v4):
    assert sg.canonical_for_era(sid, date) == want_v3
    assert sg.canonicalize_many_v4([sid], date) == want_v4


def test_registry_matches_era4():
    reg = load_registry(force=True)
    assert len(reg) == 75
    assert sorted(r["strategy_id"] for r in reg if r["pool"] == "p3") == [f"P3-{i:02d}" for i in range(1, 19)]
    assert sorted(r["strategy_id"] for r in reg if r["pool"] == "p4") == [f"P4-{i:02d}" for i in range(1, 24)]
    assert sorted(r["strategy_id"] for r in reg if r["pool"] == "p5") == [f"P5-{i:02d}" for i in range(1, 35)]
