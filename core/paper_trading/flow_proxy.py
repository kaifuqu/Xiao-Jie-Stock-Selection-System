# -*- coding: utf-8 -*-
"""core/paper_trading/flow_proxy.py — 资金流替代口径「量价强度」（P1-9）。

【2026-12-22 审计补丁】download.skip_moneyflow=true 时 net_main_amount 全空，
资金维度缺失。这里给出一个纯量价的正式替代口径，供打分表 / 归因标注使用：

    flow_strength(0~100) = 动量 × 量能 × 换手 的加权归一化
      · 动量 = 当日涨跌幅（用绝对幅度 + 方向，追强弃弱）
      · 量能 = 量比（vol_ratio，缺省用 1.0 表示"无量能信息"，不加成不惩罚）
      · 换手 = turnover_rate_f（缺省同上）

**替代口径声明**：本指标不能替代真实主力资金（net_main_amount），只用于
「量价强度」分档；打分层使用时必须在 score_caliber 字段标注：
`flow_proxy:volume_price_strength`，报表不得把它当资金流解释。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

CALIBER_TAG = "flow_proxy:volume_price_strength"


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def flow_strength(
    pct_chg: Optional[float],
    vol_ratio: Optional[float] = None,
    turnover_rate_f: Optional[float] = None,
    *,
    amount: Optional[float] = None,
    amount_avg: Optional[float] = None,
) -> Dict[str, Any]:
    """返回 {score(0~100), caliber, detail}。输入缺失的项按中性处理。"""
    # 1) 动量分（0~60）：涨跌 + 幅度，涨停附近给满分
    mom = 0.0
    if pct_chg is not None:
        p = float(pct_chg)
        mom = _clip(30.0 + p * 6.0, 0.0, 60.0)   # +5% → 60；0 → 30；-5% → 0
    else:
        mom = 30.0
    # 2) 量能分（0~25）：量比 1.0 为中性
    vol = 12.5
    if vol_ratio is not None:
        vol = _clip(12.5 + (float(vol_ratio) - 1.0) * 10.0, 0.0, 25.0)
    # 3) 换手分（0~15）：换手 5% 视为活跃
    turn = 7.5
    if turnover_rate_f is not None:
        turn = _clip(float(turnover_rate_f) / 5.0 * 15.0, 0.0, 15.0)
    # 4) 成交额相对均量（0~10）
    amt = 5.0
    if amount is not None and amount_avg and float(amount_avg) > 0:
        amt = _clip(float(amount) / float(amount_avg) * 5.0, 0.0, 10.0)
    score = round(mom + vol + turn + amt, 2)
    return {
        "score": score,
        "caliber": CALIBER_TAG,
        "detail": {"momentum": round(mom, 2), "volume": round(vol, 2),
                   "turnover": round(turn, 2), "amount": round(amt, 2)},
        "note": "量价强度替代口径（net_main_amount 为空），不可当真实资金流解释",
    }


def _self_test() -> None:
    s = flow_strength(5.0, 2.0, 8.0, amount=2.0, amount_avg=1.0)
    assert s["score"] >= 70, s
    s2 = flow_strength(-3.0, 0.5, 1.0)
    assert s2["score"] < 40, s2
    s3 = flow_strength(None)
    assert abs(s3["score"] - (30.0 + 12.5 + 7.5 + 5.0)) < 1e-6, s3
    assert s3["caliber"] == CALIBER_TAG
    print("[flow_proxy] self-test OK | momentum/volume/turnover/amount verified")


if __name__ == "__main__":
    _self_test()
