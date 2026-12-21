# -*- coding: utf-8 -*-
"""
红牌闸（core.red_card_gate）+ 编号代际（core.strategy_generations）测试。

【为什么必须测】
2026-11-30 审计发现红牌闸「拦错方向」：旧代际编号（05A/13B/13C/裸08）没有折算，
导致统计最差的两条均线战法（13B/13C）完全漏拦，而裸 "P5-08" 反而误拦了
新的「趋势质量」（同一编号两个含义）。这类错误在日志里看不出来
（闸门安静地放行/拦错），只能靠机械断言守住。

覆盖三类边界：
  A. 脏字符串抽取：signal_log.strategy_ids 是列表字符串，红牌表里存的是
     '"P5-13C"' / '["P5-12A"' / '"P5-05A"]' 这类碎片 —— 必须能还原成原子 ID；
  B. 代际折算：旧 05A→07、旧 13B→18、旧 13C→19、旧裸 08→13；
     已删除的家族聚合别名（旧 12/13/02/03/05）与旧 07 必须被丢弃而不是乱迁；
  C. 闸门双向：旧表红牌在新代际能拦到对的新编号，且不误拦新裸 08（趋势质量）。
"""
import json
import os

import pytest

import core.red_card_gate as rcg
import core.strategy_generations as sg


# ---------------------------------------------------------------------------
# A. 脏字符串抽取
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ('"P5-13C"', {"P5-13C"}),
    ('["P5-12A"', {"P5-12A"}),
    ('"P5-05A"]', {"P5-05A"}),
    ('["P5-12B"', {"P5-12B"}),
    ('"P5-13B"]', {"P5-13B"}),
    # 一条人话战法串
    ("P5-09·★趋势确认 P5-08·★趋势质量 P5-07·★趋势结构",
     {"P5-09", "P5-08", "P5-07"}),
])
def test_parse_ids_extracts_atoms_from_dirty_strings(raw, expected):
    assert rcg.parse_ids(raw) == expected, f"{raw!r} -> {rcg.parse_ids(raw)}"


def test_parse_ids_none_and_empty():
    assert rcg.parse_ids(None) == set()
    assert rcg.parse_ids("") == set()
    assert rcg.parse_ids([]) == set()


# ---------------------------------------------------------------------------
# B. 代际折算（核心：旧号必须迁到对的新号，废别名必须丢弃）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("legacy, current", [
    ("P5-05A", "P5-07"),   # 趋势结构
    ("P5-05B", "P5-08"),   # 趋势质量
    ("P5-05C", "P5-09"),   # 趋势确认
    ("P5-13B", "P5-18"),   # 均线发散起点（统计最差之一，旧代码漏拦）
    ("P5-13C", "P5-19"),   # 均线发散确认（全表最差，旧代码漏拦）
    ("P5-12A", "P5-15"),   # 箱体突破
    ("P5-12B", "P5-16"),   # 箱体回踩
    ("P5-08", "P5-13"),    # 裸 08：旧=超级中军点火
    ("P5-20", "P5-14"),    # 裸 20：旧=欧奈尔趋势模板
    ("P5-14", "P5-20"),    # 裸 14：旧=缩量分歧低吸（与新 14 对调）
])
def test_legacy_red_id_maps_to_current(legacy, current):
    assert sg.legacy_red_id_to_current(legacy) == current


@pytest.mark.parametrize("dead", ["P5-02", "P5-03", "P5-05", "P5-12", "P5-13", "P5-07"])
def test_dead_aliases_are_dropped_not_migrated(dead):
    """已删除的家族聚合别名 / 已删除战法 → None（不能迁到任何成员，否则重复计样本）。"""
    assert sg.legacy_red_id_to_current(dead) is None


def test_era2_ids_pass_through_unchanged():
    """ERA2 区间（20261120）按 ERA2→ERA3 链：删除号→None，迁移号→ERA3 新号。"""
    assert sg.canonical_for_era("P5-13", "20261120") == "P5-10"
    assert sg.canonical_for_era("P5-07", "20261120") is None
    assert sg.canonical_for_era("P5-19", "20261120") == "P5-14"


def test_era3_ids_pass_through_unchanged():
    """ERA3 区间（>=20261221）的现行编号一律原样返回。"""
    for sid in ["P5-07", "P5-08", "P5-09", "P5-13", "P5-18", "P5-19"]:
        assert sg.canonical_for_era(sid, "20261221") == sid


def test_era1_bare_numbers_are_remapped():
    assert sg.canonical_for_era("P5-08", "20261110") == "P5-10"     # 旧裸08→ERA2 P5-13→ERA3 P5-10
    assert sg.canonical_for_era("P5-09", "20261110") is None        # 旧代际无09，三代链丢弃
    assert sg.canonical_for_era("P5-13B", "20261110") is None       # 旧13B→ERA2 P5-18→ERA3 已删


def test_era_boundary_is_20261117():
    assert sg.is_era2("20261116") is False
    assert sg.is_era2("20261117") is True
    assert sg.is_era2("") is True   # 无法解析 → fail-open 按新代际
    assert sg.is_era3("") is True
    assert sg.is_era3("20261220") is False
    assert sg.is_era3("20261221") is True


def test_canonicalize_many_dedups_and_drops():
    got = sg.canonicalize_many(["P5-05A", "P5-07", "P5-13", "P5-05A"], "20261110")
    # 旧05A→ERA2 07(趋势结构)→ERA3已删；旧裸07(外资已删)、旧13(聚合别名)均丢弃
    assert got == []


# ---------------------------------------------------------------------------
# C. 闸门双向（用临时红牌表文件，不碰生产状态文件）
# ---------------------------------------------------------------------------

@pytest.fixture
def gate_json(tmp_path, monkeypatch):
    p = tmp_path / "go_live_gate.json"

    def _write(payload):
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(rcg, "_GATE_JSON", str(p))
        rcg._MEMO.update(mtime=None, ids=frozenset(), loaded_at=0.0)
        return p

    return _write


def test_legacy_table_blocks_mapped_current_ids(gate_json):
    """旧口径红牌表（含 13B/13C/裸08 碎片）→ 应拦到 P5-18/P5-19/P5-13。"""
    gate_json({"red_cards": [
        {"strategy_id": '"P5-13C"'},
        {"strategy_id": '"P5-13B"]'},
        {"strategy_id": '"P5-08"'},
    ]})
    ids = rcg.load_red_card_ids(force=True)
    assert {"P5-19", "P5-18", "P5-13"}.issubset(set(ids)), sorted(ids)
    # 现行信号被拦
    assert rcg.match_red_card(["P5-19·★均线发散确认"]) == "P5-19"
    assert rcg.match_red_card(["P5-18·★均线发散起点"]) == "P5-18"
    assert rcg.match_red_card(["P5-13·★超级中军点火"]) == "P5-13"
    # 关键回归：新裸 08（趋势质量）绝不能因为旧裸 08 的红牌而被误拦
    assert rcg.match_red_card(["P5-08·★趋势质量"]) is None


def test_current_table_reads_directly(gate_json):
    """新口径表（strategy_id_era=current）→ 编号直接使用，不做任何折算。"""
    gate_json({"strategy_id_era": "current", "red_cards": [
        {"strategy_id": "P5-18"},
        {"strategy_id": "P5-19"},
    ]})
    ids = rcg.load_red_card_ids(force=True)
    assert set(ids) == {"P5-18", "P5-19"}, sorted(ids)
    assert rcg.match_red_card(["P5-19·★均线发散确认"]) == "P5-19"
    assert rcg.match_red_card(["P5-08·★趋势质量"]) is None


def test_missing_file_fails_open(tmp_path, monkeypatch):
    monkeypatch.setattr(rcg, "_GATE_JSON", str(tmp_path / "nope.json"))
    rcg._MEMO.update(mtime=None, ids=frozenset(), loaded_at=0.0)
    assert rcg.load_red_card_ids(force=True) == frozenset()
    assert rcg.match_red_card(["P5-19·★均线发散确认"]) is None


def test_corrupt_file_fails_open(tmp_path, monkeypatch):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(rcg, "_GATE_JSON", str(p))
    rcg._MEMO.update(mtime=None, ids=frozenset(), loaded_at=0.0)
    assert rcg.load_red_card_ids(force=True) == frozenset()
