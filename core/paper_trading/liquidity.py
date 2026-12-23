# -*- coding: utf-8 -*-
"""core/paper_trading/liquidity.py — 流动性 / 冲击成本模型（P1-7）。

【2026-12-22 审计补丁】原成交价只有「现价 ± slippage_pct(0.1%)」，对小盘票/大单
会低估冲击成本。本模块按近 N 日成交额估算参与率（participation），并给出：
  · 是否允许成交（参与率超上限 → SKIP_LIQUIDITY，或按上限缩量）；
  · 额外滑点（参与率越高，滑点越大，线性模型，有上限）；
纯函数 + 只读连接读 daily_data，失败一律降级为「放行、不加滑点」（不阻塞交易）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

_log = logging.getLogger(__name__)

DEFAULT_ADV_WINDOW = 20
DEFAULT_MAX_PARTICIPATION_PCT = 1.0     # 单笔不超过近 20 日成交额的 1%
DEFAULT_IMPACT_COEF = 0.5               # 参与率每 1% → 额外滑点 0.5×...（见 effective_slippage）
DEFAULT_IMPACT_CAP_PCT = 0.5            # 额外滑点上限（百分点）


def adv_amount(con: Any, code: str, trade_date: str, *, window: int = DEFAULT_ADV_WINDOW) -> float:
    """近 window 日成交额均值（元）。daily_data.amount 单位=千元，这里换算成元。"""
    try:
        rows = con.execute(
            "SELECT AVG(amount) FROM ("
            "  SELECT amount FROM daily_data WHERE CAST(ts_code AS VARCHAR)=? "
            "    AND REPLACE(CAST(trade_date AS VARCHAR),'-','')<? "
            "  ORDER BY REPLACE(CAST(trade_date AS VARCHAR),'-','') DESC LIMIT ?"
            ") t",
            [code, str(trade_date), int(window)],
        ).fetchone()
        if rows and rows[0] is not None:
            return float(rows[0]) * 1000.0
    except Exception as e:  # noqa: BLE001
        _log.debug("[liquidity] adv 取数失败 code=%s: %s", code, e)
    return 0.0


def evaluate(
    con: Any,
    *,
    code: str,
    trade_date: str,
    price: float,
    shares: int,
    max_participation_pct: float = DEFAULT_MAX_PARTICIPATION_PCT,
    impact_coef: float = DEFAULT_IMPACT_COEF,
    impact_cap_pct: float = DEFAULT_IMPACT_CAP_PCT,
) -> Dict[str, Any]:
    """评估一笔买入的流动性与冲击成本。返回：
    {allowed, reason, notional, adv, participation_pct, slippage_addon_pct, max_shares}
    """
    notional = float(price) * int(shares)
    adv = adv_amount(con, code, trade_date)
    out: Dict[str, Any] = {
        "allowed": True, "reason": "", "notional": notional, "adv": adv,
        "participation_pct": 0.0, "slippage_addon_pct": 0.0, "max_shares": int(shares),
    }
    if adv <= 0:
        return out  # 无 ADV 数据 → 放行、不加滑点（降级）
    max_notional = adv * (max_participation_pct / 100.0)
    part = notional / adv * 100.0 if adv > 0 else 0.0
    out["participation_pct"] = part
    out["max_shares"] = int(max_notional / price) if price > 0 else int(shares)
    if part > max_participation_pct:
        out["allowed"] = False
        out["reason"] = f"LIQUIDITY_PARTCIPATION({part:.2f}% > {max_participation_pct:.2f}%)"
        return out
    addon = min(impact_cap_pct, impact_coef * part)
    out["slippage_addon_pct"] = max(0.0, addon)
    return out


def _self_test() -> None:
    con = {"adv": None}
    import duckdb
    c = duckdb.connect(":memory:")
    c.execute("CREATE TABLE daily_data (ts_code VARCHAR, trade_date VARCHAR, amount DOUBLE)")
    for i in range(25):
        c.execute("INSERT INTO daily_data VALUES ('000001.SZ', ?, 100000)", [f"202612{i:02d}"])
    adv = adv_amount(c, "000001.SZ", "20261231")
    assert abs(adv - 100000 * 1000.0) < 1e-6, adv
    r = evaluate(c, code="000001.SZ", trade_date="20261231", price=10.0, shares=1000,
                 max_participation_pct=1.0)
    assert r["allowed"] is True
    r2 = evaluate(c, code="000001.SZ", trade_date="20261231", price=10.0, shares=1000000,
                  max_participation_pct=1.0)
    assert r2["allowed"] is False, r2
    print("[liquidity] self-test OK | adv/participation/skip verified")


if __name__ == "__main__":
    _self_test()
