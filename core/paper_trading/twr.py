# -*- coding: utf-8 -*-
"""
core/paper_trading/twr.py — 时间加权收益率（TWR）【2026-11-19 审计补丁B·B2】

【口径钉死，勿改】
  · 买入/卖出不是 flow：资金在现金与持仓之间转移，NAV 不变；
    flow 只有外部注资/撤资（capital_event 表：INJECT / WITHDRAW）。
    —— 这一点不钉死，TWR 会把 11-18 的 200 万注资算成 +207.9% 的"收益"。
  · 日收益：r_t = (NAV_t − flow_t) / NAV_{t-1} − 1。
  · 累计：cum_t = Π(1+r) − 1，链起点 = 净值序列首行（11-04，NAV=1,000,000，cum=0）。
  · 断档日（watchdog 停机，净值水平不可信、路径缺失）：r_t = 0 且 stale=1，
    不进指数、不插值。断档清单见 KNOWN_STALE_DATES（后续由心跳 gap 自动推导，见补丁B·B4）。

验收标准（tools/twr_replay.py 自动校验）：
  重放 11-18：当日收益从库里存的伪 +207.9% 变为 ≈0.00%，累计仍在 −3.8% 附近。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set

_log = logging.getLogger(__name__)

# 【2026-11-19】11-09~11-13 守护断档（整机停机，净值全靠回填补齐 → 水平可信、路径不可信）。
# 补丁B·B4（心跳告警）落地后改为从 health/*.jsonl 的 gap 自动推导，此常量退役。
KNOWN_STALE_DATES: Set[str] = {"20261109", "20261110", "20261111", "20261112", "20261113"}


def net_flows_by_date(events: List[Dict[str, Any]]) -> Dict[str, float]:
    """把资金事件折成「按日净流入」：INJECT 为正，WITHDRAW 为负。"""
    flows: Dict[str, float] = {}
    for ev in events or []:
        d = str(ev.get("event_date") or "").replace("-", "")
        try:
            amt = float(ev.get("amount") or 0.0)
        except (TypeError, ValueError):
            amt = 0.0
        etype = str(ev.get("event_type") or "").upper()
        if not d or amt <= 0:
            continue
        if etype == "WITHDRAW":
            flows[d] = flows.get(d, 0.0) - amt
        elif etype == "INJECT":
            flows[d] = flows.get(d, 0.0) + amt
    return flows


def compute_twr(
    equity_rows_asc: List[Dict[str, Any]],
    flows: Optional[Dict[str, float]] = None,
    stale_dates: Optional[Set[str]] = None,
    base_capital: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """按日计算 TWR 序列。equity_rows_asc 必须按 trade_date 升序。

    返回每行: {trade_date, nav, flow, r_t(小数), cum(小数), stale(bool)}。

    base_capital（默认 None = 旧行为）：
      · None：首行视为链起点（cum=0，首行收益不计入）——回放/验收口径不变；
      · 给定正数：首行收益按 (nav − flow)/base_capital − 1 计入，累计收益率
        从「本金」起算，与 cum_pnl 口径一致，**不会把首日收益吞掉**。
        （2026-12-22 审计修复：原实现首行 cum 恒为 0，导致结算时 cum_return 在
        第 2 天退化为当日收益、且永不含首日收益。）
    """
    flows = flows or {}
    stale: Set[str] = stale_dates if stale_dates is not None else KNOWN_STALE_DATES
    out: List[Dict[str, Any]] = []
    base_nav: Optional[float] = None
    prev_nav: Optional[float] = None
    cum = 0.0
    seeded = False
    for row in equity_rows_asc:
        d = str(row.get("trade_date") or "").replace("-", "")
        try:
            nav = float(row.get("total_asset") or 0.0)
        except (TypeError, ValueError):
            nav = 0.0
        if not d or nav <= 0:
            continue
        flow = float(flows.get(d, 0.0) or 0.0)
        if base_nav is None:
            base_nav = nav
            prev_nav = nav
            if base_capital is not None and float(base_capital) > 0:
                r0 = (nav - flow) / float(base_capital) - 1.0
                cum = r0
                seeded = True
                out.append({"trade_date": d, "nav": nav, "flow": flow, "r_t": r0,
                            "cum": cum, "stale": False, "is_base": True})
            else:
                out.append({"trade_date": d, "nav": nav, "flow": flow, "r_t": 0.0,
                            "cum": 0.0, "stale": False, "is_base": True})
            continue
        is_stale = d in stale
        if is_stale or prev_nav is None or prev_nav <= 0:
            # 断档日：r=0、不进指数；且「不更新链基准」——缺口期间的涨跌（水平可信）
            # 并入恢复后首个交易日的收益，路径不插值。若不跳过基准，缺口期收益会
            # 从指数中永久丢失（复盘口径：961,979/1,000,000 = −3.80%，不能被断档吃掉）。
            r_t = 0.0
        else:
            r_t = (nav - flow) / prev_nav - 1.0
            cum = (1.0 + cum) * (1.0 + r_t) - 1.0
        out.append({"trade_date": d, "nav": nav, "flow": flow, "r_t": r_t,
                    "cum": cum, "stale": is_stale})
        if not is_stale:
            prev_nav = nav
    return out


def load_twr(con: Any, *, stale_dates: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """从库中读取净值序列 + 资金事件，算好 TWR 序列（升序）。"""
    from core.paper_trading import store

    rows_desc = store.load_equity_series(con, limit=10000)
    rows_asc = list(reversed(rows_desc))
    flows = net_flows_by_date(store.load_capital_events(con))
    return compute_twr(rows_asc, flows, stale_dates)


# ==================== 自检 ====================

def _self_test() -> None:
    """纯逻辑自检：注资日收益归零 / 断档日 r=0 且不进指数 / 累计复利正确。"""
    rows = [
        {"trade_date": "20260101", "total_asset": 1000000.0},   # 起点
        {"trade_date": "20260102", "total_asset": 990000.0},    # -1.00%
        {"trade_date": "20260105", "total_asset": 2990000.0},   # 注入 200 万且当日零收益
    ]
    flows = {"20260105": 2000000.0}
    series = compute_twr(rows, flows, stale_dates=set())
    assert abs(series[0]["cum"]) < 1e-12
    assert abs(series[1]["r_t"] - (-0.01)) < 1e-9, series[1]["r_t"]
    assert abs(series[2]["r_t"]) < 1e-9, ("注资日收益必须归零", series[2]["r_t"])
    assert abs(series[2]["cum"] - (-0.01)) < 1e-9, ("注资不得污染累计", series[2]["cum"])

    # 断档日：r=0、标记 stale、不进指数、不更新链基准（缺口涨跌并入恢复后首个交易日）
    rows2 = [
        {"trade_date": "20260101", "total_asset": 100.0},
        {"trade_date": "20260102", "total_asset": 110.0},   # +10%
        {"trade_date": "20260103", "total_asset": 115.0},   # 断档（水平存在但路径不可信）
        {"trade_date": "20260106", "total_asset": 121.0},   # 相对上一有效日 110 为 +10%
    ]
    s2 = compute_twr(rows2, {}, stale_dates={"20260103"})
    assert s2[2]["stale"] is True and abs(s2[2]["r_t"]) < 1e-12
    assert abs((1 + s2[3]["cum"]) - 1.10 * (121.0 / 110.0)) < 1e-9
    assert abs(s2[2]["cum"] - 0.10) < 1e-12   # 断档日 cum 不动

    # 撤资为负 flow
    assert net_flows_by_date([
        {"event_date": "20260105", "event_type": "INJECT", "amount": 100.0},
        {"event_date": "20260106", "event_type": "WITHDRAW", "amount": 40.0},
    ]) == {"20260105": 100.0, "20260106": -40.0}
    print("[twr] self-test OK | 注资归零/断档不进指数/撤资负flow verified")


if __name__ == "__main__":
    _self_test()
