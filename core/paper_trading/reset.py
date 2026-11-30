# -*- coding: utf-8 -*-
"""
core/paper_trading/reset.py — 模拟盘实验重置

【何时用】
参数口径变更（如仓位从「20%总资产」改为「固定5万」、止盈从 +15% 改为 +8%、
止损从「按板差异化」改为「统一 -3%」）后，旧持仓的止损止盈价是按旧口径算的，
混在新实验里会污染「按战法归因」的数据 —— 因为不同口径下的盈亏不可比。
另一类场景：实验整体推倒重来（换本金、重新计第一天），需要把上一轮数据全部清掉。

【重置做什么】
  · 清空持仓（paper_position）
  · 清空订单（paper_order）  ← 归因数据源，必须一起清
  · 清空日净值（paper_equity_daily）
  · 清空 P5 待执行队列（paper_pending_signal）← 不清会在新实验第一天执行旧信号
  · 清空资金事件账（paper_capital_event）← 不清会把上一轮的注资/撤资算进 TWR
  · 账户复位：initial_capital / start_cash / cash = 本轮本金，
    status = RUNNING，trading_day_index = 0，start_date = 本轮首日（可为 NULL，
    则守护进程在首个成交日自动记为第一天），last_equity_date = NULL
  · 保留表结构，不 drop 表

【安全】
  · 必须显式传 confirm=True，否则拒绝执行
  · 只能在本进程持有主库写连接时调用（DuckDB 单写者约束）
  · 全部操作在单个事务内，异常自动回滚
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from core.paper_trading import store
from core.paper_trading.schema import (
    TABLE_CAPITAL_EVENT,
    TABLE_EQUITY,
    TABLE_ORDER,
    TABLE_PENDING_SIGNAL,
    TABLE_POSITION,
)

_log = logging.getLogger(__name__)


def reset_experiment(
    *,
    initial_capital: float,
    confirm: bool = False,
    start_date: Optional[str] = None,
) -> Dict[str, Any]:
    """重置模拟盘实验数据。confirm=False 时直接拒绝，不做任何写操作。

    start_date：本轮实验第一天（YYYYMMDD）。传值则账户启动日固定为该日
    （守护进程不会再改写它）；传 None 则由首个成交日自动落定。
    """
    if not confirm:
        return {
            "ok": False,
            "reason": "需要显式 confirm=True 才会执行重置",
        }
    _start = str(start_date or "").strip() or None
    if _start is not None and not (len(_start) == 8 and _start.isdigit()):
        return {"ok": False, "reason": f"start_date 必须是 YYYYMMDD，收到 {start_date!r}"}
    try:
        @store.write_transaction
        def _tx(con: Any) -> Dict[str, Any]:
            counts: Dict[str, int] = {}
            for label, table in (
                ("positions", TABLE_POSITION),
                ("orders", TABLE_ORDER),
                ("equity", TABLE_EQUITY),
                ("pending", TABLE_PENDING_SIGNAL),
                ("capital_events", TABLE_CAPITAL_EVENT),
            ):
                counts[label] = int(
                    con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0
                )
                con.execute(f"DELETE FROM {table}")
            cap = float(initial_capital)
            con.execute(
                "UPDATE paper_account SET initial_capital = ?, start_cash = ?, cash = ?, "
                "status = 'RUNNING', start_date = ?, trading_day_index = 0, "
                "last_equity_date = NULL, updated_at = ?",
                [cap, cap, cap, _start, store.now_bj().replace(tzinfo=None)],
            )
            # 账户行尚未建立（首次运行）时补建，保证后续 ensure_account 不会用旧本金
            if not store.load_account(con):
                store.ensure_account(con, initial_capital=cap)
            return counts

        cleared = _tx() or {}
        _log.warning(
            "[模拟盘] 实验已重置：清空持仓 %d / 订单 %d / 净值 %d / 待执行 %d / 资金事件 %d，"
            "账户本金 → %.2f，首日 = %s",
            cleared.get("positions", 0), cleared.get("orders", 0),
            cleared.get("equity", 0), cleared.get("pending", 0),
            cleared.get("capital_events", 0), float(initial_capital),
            _start or "(首个成交日自动落定)",
        )
        return {
            "ok": True,
            "cleared": cleared,
            "initial_capital": float(initial_capital),
            "start_date": _start,
        }
    except Exception as e:  # noqa: BLE001
        _log.error("[模拟盘] 实验重置失败: %s", e, exc_info=True)
        return {"ok": False, "reason": str(e)[:300]}


__all__ = ["reset_experiment"]
