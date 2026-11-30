# -*- coding: utf-8 -*-
"""
策略意图登记表 + 救援通道（core.strategy_intent / core.scan.rescue_lane）测试。

【为什么这层必须测】
本系统所有 P2–P5 战法都跑在 P1 底仓（及其并集）上，而 P1 的准入前提是
「中期多头 + 站上 MA60 + 近端没在破 MA20」。这套前提与**一部分战法的设计前提相反**：

  P3-11 RSI 超跌反转    —— RSI≤30 就是「在跌」，与「站上 MA60」数学互斥
  P5-26 首板低开候补    —— 原帖 20 亿小票，与 120 亿地板矛盾
  P5-28 龙回头下影承接  —— 「涨28%后A字回调」，回调本身触发深回撤闸

这类战法挂在这套准入后面 → 恒 0 命中，而且日志里完全看不出来
（看起来只是「今天没合适标的」）。所以必须有一张显式登记表，
并把「哪些是该走救援域的」固定下来。

本文件做四类断言：
  A. 登记表自身的完整性：sid 规范化、relief 标记合法、domain 合法；
  B. 棘轮：每个 screener 注册表里的战法，要么登记过，要么被列入
     KNOWN_UNREGISTERED 白名单（白名单只减不增）；
  C. counter_trend 语义：这些战法必须真的被归入救援域，且 rescue_lane 认为它们可开；
  D. rescue_lane 的安全约束：救援票必须被强制降级为观察、且只允许 counter_trend 命中。
"""
import re

import pytest

import core.strategy_intent as si
from core.scan import rescue_lane as rl


# ---------------------------------------------------------------------------
# A. 登记表自身
# ---------------------------------------------------------------------------

def test_registry_keys_match_sid():
    """REGISTRY 的键必须等于 intent.sid（防止改名只改一半）。"""
    for k, v in si.REGISTRY.items():
        assert k == v.sid, f"REGISTRY[{k}] 的 sid 是 {v.sid}，不一致"


def test_registry_relief_tokens_are_legal():
    for sid, it in si.REGISTRY.items():
        bad = set(it.relief) - si.ALL_RELIEFS
        assert not bad, f"{sid} 含未登记 relief 标记 {sorted(bad)}"


def test_registry_domains_are_legal():
    for sid, it in si.REGISTRY.items():
        assert it.domain in (si.DOMAIN_TREND, si.DOMAIN_COUNTER_TREND, si.DOMAIN_MIXED), (
            f"{sid} domain 非法: {it.domain}"
        )


def test_registry_entries_have_notes():
    """每条登记都必须写清「为什么」，否则下一个人只能猜。"""
    for sid, it in si.REGISTRY.items():
        assert len(it.note.strip()) >= 10, f"{sid} 缺少足够的说明文字"


@pytest.mark.parametrize("raw, expected", [
    ("P4-13·★倍量过左峰", "P4-13"),
    ("p4-13", "P4-13"),
    ("P4-13", "P4-13"),
    ("  P3-11  ", "P3-11"),
    ("P3-11·★RSI超跌反转|备注", "P3-11"),
])
def test_norm_sid(raw, expected):
    assert si._norm_sid(raw) == expected


def test_unknown_strategy_defaults_to_conservative():
    """未登记战法必须是 trend + 无减免 —— 漏登记绝不能变成「放松风控」。"""
    it = si.intent_for("P9-99·未登记")
    assert it.domain == si.DOMAIN_TREND
    assert it.relief == ()
    assert not si.is_counter_trend("P9-99·未登记")


def test_relief_for_hits_only_from_hits():
    """没命中就不该享受减免。"""
    assert si.relief_for_hits([]) == frozenset()
    r = si.relief_for_hits(["P4-13·★倍量过左峰"])
    assert si.R_HIGH_BIAS in r


def test_relief_union_across_hits():
    r = si.relief_for_hits(["P4-13", "P5-27"])
    assert si.R_HIGH_BIAS in r      # 来自 P4-13
    assert si.R_UPPER_SHADOW in r   # 两者都有


# ---------------------------------------------------------------------------
# B. 棘轮：注册表 ↔ 登记表
# ---------------------------------------------------------------------------
# 以下战法在 screener 注册表里存在，但**与 P1 前提没有张力**（纯趋势型），
# 因此不需要登记。它们是白名单，只减不增：
#   · 新增战法若不登记，下面的棘轮测试会变红，强迫你思考它属于哪个域。
KNOWN_UNREGISTERED = {
    # P2（竞价池，全部要求「高开 + 量比 + 站上均线」，与 P1 同向）
    "p2": {"P2-02", "P2-03", "P2-04"},
    # P3
    "p3": {
        "P3-02", "P3-03", "P3-04", "P3-05", "P3-06", "P3-07", "P3-08",
        "P3-10", "P3-12", "P3-13",
    },
    # P4
    "p4": {
        "P4-01", "P4-02", "P4-03", "P4-04", "P4-05", "P4-06", "P4-07",
        "P4-08", "P4-09", "P4-10", "P4-12", "P4-14",
    },
    # P5
    "p5": {
        # P5-00 是「◆VWAP分时防伪」—— 非战法降权掩码，永远不进 hits（见 _P5_NON_STRATEGY_MASKS）
        "P5-00",
        "P5-01", "P5-02", "P5-03", "P5-04", "P5-05", "P5-06",
        "P5-07", "P5-08", "P5-09", "P5-10", "P5-11",
        "P5-13", "P5-14", "P5-15", "P5-16", "P5-17", "P5-18", "P5-19",
        "P5-20", "P5-21", "P5-22", "P5-23", "P5-24", "P5-25",
        "P5-29", "P5-30", "P5-31",
    },
}

_SCREENER_FILES = {
    "p2": "core/strategies/p2_auction_screener.py",
    "p3": "core/strategies/p3_intraday_screener.py",
    "p4": "core/strategies/p4_tail_screener.py",
    "p5": "core/strategies/p5_postmarket_screener.py",
}

_SID_PAT = re.compile(r"\b(P[2-5]-\d{2})\b")


def _registered_ids(pool: str) -> set:
    """从 screener 源文件里抽取该池的原子战法编号。

    只认「两位数字」的完整编号（P4-06），不认 P2-3 / P2-4 这类注释里的
    内部优化编号 —— 那些不是战法 id。
    """
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, _SCREENER_FILES[pool])
    with open(path, "r", encoding="utf-8") as f:
        txt = f.read()
    prefix = pool.upper() + "-"
    return {m for m in _SID_PAT.findall(txt) if m.startswith(prefix)}


@pytest.mark.parametrize("pool", ["p2", "p3", "p4", "p5"])
def test_every_registered_strategy_is_accounted_for(pool):
    """每条注册战法都要么登记了意图、要么在 KNOWN_UNREGISTERED 白名单里。

    变红时的两种正确做法：
      1. 它和 P1 前提有张力 → 在 core/strategy_intent.py 的 REGISTRY 里加一条；
      2. 它是纯趋势型、无张力 → 加进本文件的 KNOWN_UNREGISTERED。
    错误做法：把新战法直接塞进白名单而不思考（白名单只是给存量用的）。
    """
    registered = _registered_ids(pool)
    unaccounted = registered - set(si.REGISTRY) - KNOWN_UNREGISTERED[pool]
    assert not unaccounted, (
        f"{pool} 存在未判定意图的战法: {sorted(unaccounted)}。\n"
        "请在 core/strategy_intent.py 登记（若与 P1 前提有张力），"
        "或加入本文件 KNOWN_UNREGISTERED（若为纯趋势型）。"
    )


@pytest.mark.parametrize("pool", ["p2", "p3", "p4", "p5"])
def test_known_unregistered_is_not_stale(pool):
    """反向棘轮：白名单里的编号必须仍然存在于 screener（删掉的战法要从白名单移除）。"""
    registered = _registered_ids(pool)
    stale = KNOWN_UNREGISTERED[pool] - registered
    assert not stale, (
        f"{pool} 的 KNOWN_UNREGISTERED 有过期条目 {sorted(stale)} —— "
        "这些战法在 screener 里已不存在，请从白名单移除"
    )


def test_registry_ids_exist_in_screener():
    """登记表里的正式编号必须真的存在（防止拼错编号导致登记静默失效）。"""
    all_registered = set()
    for pool in ("p2", "p3", "p4", "p5"):
        all_registered |= _registered_ids(pool)
    for sid in si.REGISTRY:
        if sid.startswith("P3-STRONG"):    # 伪 id，不是独立注册项
            continue
        assert sid in all_registered, f"登记了不存在的战法编号 {sid}"


# ---------------------------------------------------------------------------
# C. counter_trend 语义
# ---------------------------------------------------------------------------

def test_counter_trend_ids_expected():
    """反向域名单是本模块的核心结论，必须显式固定下来。

    只有「在 P1 池里结构性不可能出票」的战法才进反向域。
    P4-11 长下影收回 / P5-28 龙回头 判定为 mixed：
    收回/回调后往往仍在 MA20 附近，P1 的 entry 闸能放行，吃亏的是打分侧 →
    靠 relief 处理，不需要换票源（换票源会让它们失去 P1 的结构保护，得不偿失）。
    """
    assert si.counter_trend_ids() == frozenset({"P3-11", "P5-26"})


def test_long_lower_shadow_is_mixed_not_counter_trend():
    assert si.domain_of("P4-11·★长下影破位收回") == si.DOMAIN_MIXED


def test_dragon_return_is_mixed_not_counter_trend():
    assert si.domain_of("P5-28·★龙回头下影承接") == si.DOMAIN_MIXED


def test_rsi_reversal_is_counter_trend():
    """RSI≤30 与「站上 MA60」数学互斥 —— 必须是反向域。"""
    assert si.is_counter_trend("P3-11·★RSI超跌反转")


def test_trend_strategies_not_counter_trend():
    for sid in ("P4-01", "P4-06", "P5-01", "P2-01"):
        assert not si.is_counter_trend(sid), f"{sid} 不应被归入反向域"


# ---------------------------------------------------------------------------
# D. rescue_lane 安全约束
# ---------------------------------------------------------------------------

def test_rescue_plan_only_for_configured_pools():
    """P2 是竞价池，没有「形态反转」语义，不参与救援。"""
    assert rl.plan_for_pool("p2").enabled is False


def test_p3_rescue_enabled_by_default():
    plan = rl.plan_for_pool("p3")
    assert plan.enabled is True
    assert plan.max_items > 0


def test_rescue_cap_zero_disables_channel():
    """配置成 0 必须真的关掉通道（可运维的开关）。"""
    from core.strategies.p3_intraday_screener import P3IntradayScreenerConfig

    cfg = P3IntradayScreenerConfig()
    cfg.s18_rescue_max_candidates = 0
    plan = rl.plan_for_pool("p3", cfg)
    assert plan.enabled is False
    assert plan.max_items == 0


@pytest.mark.parametrize("pool", ["p3", "p4", "p5"])
def test_tag_rescue_result_forces_observation(pool):
    """救援命中必须被强制降级为观察 —— 这是本模块唯一的硬约束。

    救援域放弃了 P1 的中期结构保护，只剩战法自身形态。
    这类信号必须先经模拟盘实测，绝不能直接进主池或给仓位。
    """
    res = {
        "strategies": ["P3-11·★RSI超跌反转"],
        f"{pool}_core_screener_pass": True,
    }
    out = rl.tag_rescue_result(res, pool)
    assert out["_rescue_lane"] is True
    assert out[f"{pool}_core_screener_pass"] is False
    assert out[f"{pool}_obs_only"] is True


def test_tag_rescue_result_no_hits_means_no_obs():
    res = {"strategies": []}
    out = rl.tag_rescue_result(res, "p3")
    assert out["p3_obs_only"] is False


def test_filter_hits_drops_trend_strategies():
    """救援票只允许展示反向域战法的命中 —— 趋势型战法在低质量票上的「命中」没意义。"""
    kept = rl.filter_hits_to_counter_trend(
        ["P3-11·★RSI超跌反转", "P3-01·★右侧起爆", "P3-05·★平台/二次确认"]
    )
    assert kept == ["P3-11·★RSI超跌反转"]


def test_filter_hits_empty_input():
    assert rl.filter_hits_to_counter_trend([]) == []
    assert rl.filter_hits_to_counter_trend(None) == []


def test_select_rescue_codes_respects_cap(monkeypatch):
    """上限必须被尊重，且底仓里的票不重复进救援域。"""
    import data.db_core as dbc

    monkeypatch.setattr(dbc, "get_p1_candidate_codes",
                        lambda: ["600001.SH", "600002.SH", "600003.SH", "600004.SH"])
    monkeypatch.setattr(dbc, "get_stock_names", lambda: {})
    out = rl.select_rescue_codes(
        "p3", already_in_base=["600001.SH"], max_items=2
    )
    assert out == ["600002.SH", "600003.SH"]


def test_select_rescue_codes_skips_st(monkeypatch):
    import data.db_core as dbc

    monkeypatch.setattr(dbc, "get_p1_candidate_codes",
                        lambda: ["600001.SH", "600002.SH"])
    monkeypatch.setattr(dbc, "get_stock_names",
                        lambda: {"600001.SH": "*ST某某", "600002.SH": "正常股票"})
    out = rl.select_rescue_codes("p3", already_in_base=[], max_items=5)
    assert out == ["600002.SH"]


def test_select_rescue_codes_zero_cap(monkeypatch):
    import data.db_core as dbc

    monkeypatch.setattr(dbc, "get_p1_candidate_codes", lambda: ["600001.SH"])
    assert rl.select_rescue_codes("p3", already_in_base=[], max_items=0) == []


def test_describe_plan_readable():
    plan = rl.plan_for_pool("p3")
    s = rl.describe_plan(plan)
    assert "rescue[p3]" in s and "max=" in s


# ---------------------------------------------------------------------------
# E. relief 真正改变打分（防「登记了但没人读」的死标记）
# ---------------------------------------------------------------------------
# 这一段是本文件最重要的部分：登记表 + relief 标记如果只是躺在 config 里
# 而没有人读，那和没修一样 —— 表面上有了一套机制，实际打分一点没变。
# 所以必须端到端验证「命中战法 → 惩罚下降」。

def _bias_df(bias_pct: float, n: int = 60):
    """构造一只价格比 MA20 高 bias_pct% 的票。"""
    import pandas as pd

    px = 10.0
    ma20 = px / (1.0 + bias_pct / 100.0)
    rows = [{
        "close": px, "open": px, "high": px * 1.01, "low": px * 0.99,
        "vol": 1e6, "ma20": ma20, "ma60": ma20 * 0.9, "ma5": ma20 * 1.02,
        "ma20_slope_5": 0.5, "pct_chg": 1.0, "vol_ratio": 1.2,
    } for _ in range(n)]
    return pd.DataFrame(rows)


def test_relief_wired_into_crowding_penalty():
    """倍量过左峰命中时，拥挤度不应再降权（量比/涨幅过热正是它的前提）。"""
    from core.scan.detectors_market import _calc_crowding_penalty

    kwargs = dict(pool_key="p4", pct=6.5, vol_ratio=4.5, turnover_f=20.0,
                  upper_shadow_pct=1.0, circ_mv_yi=200.0)
    _, mult_plain, _ = _calc_crowding_penalty(**kwargs, relief=frozenset())
    relief = si.relief_for_hits(["P4-13·★倍量过左峰"])
    _, mult_relief, label = _calc_crowding_penalty(**kwargs, relief=relief)
    assert mult_relief > mult_plain, "relief 未接入拥挤度惩罚"
    assert "豁免" in label


def test_relief_wired_into_safety_factor():
    """高位乖离惩罚必须能被 high_bias 标记豁免。"""
    from core.scan.detectors_market import _calc_safety_factor

    df = _bias_df(16.0)
    rt = {"price": 10.0}
    _, tags_plain = _calc_safety_factor(df, rt, "震荡市", "电子", [], 0, False,
                                        relief=frozenset())
    relief = si.relief_for_hits(["P4-13·★倍量过左峰"])
    _, tags_relief = _calc_safety_factor(df, rt, "震荡市", "电子", [], 0, False,
                                          relief=relief)
    assert any("高位乖离" in t and "豁免" not in t for t in tags_plain)
    assert not any("高位乖离" in t and "豁免" not in t for t in tags_relief)


def test_no_hits_means_no_relief_applied():
    """没命中战法时，打分结果必须与「无 relief 参数」完全一致。"""
    from core.scan.detectors_market import _calc_crowding_penalty

    kwargs = dict(pool_key="p4", pct=6.5, vol_ratio=4.5, turnover_f=20.0,
                  upper_shadow_pct=1.0, circ_mv_yi=200.0)
    _, mult_none, _ = _calc_crowding_penalty(**kwargs, relief=None)
    _, mult_empty, _ = _calc_crowding_penalty(**kwargs, relief=si.relief_for_hits([]))
    assert mult_none == mult_empty


def test_safety_factor_default_arg_backward_compatible():
    """不传 relief 时（老调用方）行为必须与改造前一致。"""
    from core.scan.detectors_market import _calc_safety_factor

    df = _bias_df(16.0)
    rt = {"price": 10.0}
    s_no_arg, tags_no_arg = _calc_safety_factor(df, rt, "震荡市", "电子", [], 0, False)
    s_explicit, tags_explicit = _calc_safety_factor(
        df, rt, "震荡市", "电子", [], 0, False, relief=None
    )
    assert s_no_arg == s_explicit
    assert tags_no_arg == tags_explicit
