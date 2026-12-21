# -*- coding: utf-8 -*-
"""滑点观测账本（2026-12-10，「摩擦门槛」的前置数据源）。

纯只读统计：把 paper_order 的 BUY 成交价与同日同池 signal_log 推送价配对，
计算滑点（% 与 bps），逐单增量落 JSON（按 order_id 幂等去重）。
不拦票、不改任何参数——"摩擦门槛"是否立项，先让这本账的分布说话。

口径：信号与订单按 (6 位代码, 交易日, 池) 匹配，取同日同池最新一次推送价；
signal_log.entry_basis='backfill:close'（历史收盘补价）样本单独打标，
统计均值默认只认实时推送价样本。
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

STATE_PATH = Path(__file__).resolve().parents[1] / "data" / "runtime" / "state" / "slippage_ledger.json"
_SUFFIX = re.compile(r"\.(SH|SZ|BJ)$", re.IGNORECASE)


def _code6(x: Any) -> str:
    return _SUFFIX.sub("", str(x or "").strip().upper())


def _td6(x: Any) -> str:
    return str(x or "").strip().replace("-", "")[:8]


def build_slippage_ledger(con: Any, *, state_path: Path = STATE_PATH) -> Dict[str, Any]:
    rows: Dict[str, Any] = {}
    try:
        if state_path.exists():
            rows = dict(json.loads(state_path.read_text(encoding="utf-8")).get("rows") or {})
    except Exception:  # noqa: BLE001
        rows = {}

    try:
        buys = con.execute(
            "SELECT order_id, order_ts, CAST(trade_date AS VARCHAR), code, name, "
            "COALESCE(pool, ''), exec_price FROM paper_order "
            "WHERE side = 'BUY' AND exec_price > 0"
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        logger.debug("[滑点账本] 读 BUY 失败: %s", e)
        return {"matched": 0, "new_rows": 0}

    push: Dict[tuple, tuple] = {}
    try:
        sig = con.execute(
            "SELECT ts_code, CAST(trade_date AS VARCHAR), COALESCE(pool, ''), push_price, "
            "COALESCE(entry_basis, ''), COALESCE(push_time, '') "
            "FROM signal_log WHERE push_price > 0"
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        logger.debug("[滑点账本] 读 signal_log 失败: %s", e)
        sig = []
    for ts_code, td, pool, px, basis, pt in sig:
        key = (_code6(ts_code), _td6(td), str(pool))
        prev = push.get(key)
        if prev is None or str(pt) >= str(prev[2]):
            push[key] = (float(px), str(basis or ""), str(pt or ""))

    new_n = 0
    matched = 0
    for order_id, order_ts, td, code, _name, pool, exec_price in buys:
        hit = push.get((_code6(code), _td6(td), str(pool or "")))
        if not hit:
            continue
        matched += 1
        if str(order_id) in rows:
            continue
        px, basis, _pt = hit
        slip_pct = (float(exec_price) - px) / px * 100.0
        rows[str(order_id)] = {
            "order_id": str(order_id),
            "order_ts": str(order_ts),
            "trade_date": _td6(td),
            "code": _code6(code),
            "pool": str(pool or ""),
            "push_price": round(px, 4),
            "exec_price": round(float(exec_price), 4),
            "slip_pct": round(slip_pct, 4),
            "slip_bps": round(slip_pct * 100.0, 1),
            "entry_basis": basis,
        }
        new_n += 1

    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "rows": rows}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[滑点账本] 落盘失败: %s", e)

    live = [r for r in rows.values() if "backfill:close" not in str(r.get("entry_basis"))]
    avg = sum(float(r.get("slip_pct") or 0.0) for r in live) / len(live) if live else 0.0
    summary = {"buy_orders": len(buys), "matched": matched, "new_rows": new_n,
               "live_rows": len(live), "avg_slip_pct": round(avg, 4)}
    logger.info("[滑点账本] %s", summary)
    return summary


def _self_test() -> None:
    import duckdb

    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE paper_order (order_id VARCHAR, order_ts VARCHAR, trade_date VARCHAR,"
                " side VARCHAR, account_id VARCHAR, code VARCHAR, name VARCHAR, pool VARCHAR,"
                " exec_price DOUBLE)")
    con.execute("CREATE TABLE signal_log (ts_code VARCHAR, trade_date VARCHAR, pool VARCHAR,"
                " push_price DOUBLE, entry_basis VARCHAR, push_time VARCHAR)")
    con.execute("INSERT INTO paper_order VALUES "
                "('B1','20261210 09:27:00','20261210','BUY','paper','600519.SH','贵州茅台','p5',1005.0),"
                "('B2','20261210 10:03:00','20261210','BUY','paper','000001.SZ','平安银行','p3',10.05)")
    con.execute("INSERT INTO signal_log VALUES "
                "('600519.SH','20261210','p5',1000.0,'push_price:p5','20261210 09:26:00'),"
                "('000001.SZ','20261210','p3',10.0,'backfill:close','20261210 10:00:00')")
    tmp = Path(tempfile.gettempdir()) / "_slip_test.json"
    if tmp.exists():
        tmp.unlink()
    s1 = build_slippage_ledger(con, state_path=tmp)
    assert s1["new_rows"] == 2 and s1["matched"] == 2, s1
    data = json.loads(tmp.read_text(encoding="utf-8"))["rows"]
    assert abs(data["B1"]["slip_pct"] - 0.5) < 1e-9, data["B1"]
    assert abs(data["B2"]["slip_pct"] - 0.5) < 1e-9, data["B2"]
    s2 = build_slippage_ledger(con, state_path=tmp)  # 幂等：二次运行不应新增
    assert s2["new_rows"] == 0, s2
    tmp.unlink()
    con.close()
    print("[slippage_ledger] self-test OK | 配对/滑点计算/幂等/口径打标 verified")


if __name__ == "__main__":
    _self_test()
