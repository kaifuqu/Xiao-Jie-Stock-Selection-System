# -*- coding: utf-8 -*-
"""模拟盘买入时间窗：11:00 前不新开仓，14:30 后进入优先执行窗口。

口径（北京时间）：
  · 不允许新买：09:30 前、11:00 前、11:30–13:00、15:00 后
  · 常规买入窗：11:00–11:30、13:00–14:30
  · 优先买入窗：14:30–14:57（14:57 后停止新开仓，保留收盘竞价卖出）
  · 已持仓卖出不受此限制（保护利润优先）。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

REGULAR_START_MIN = 11 * 60          # 11:00
PRIORITY_START_MIN = 14 * 60 + 30    # 14:30
ENTRY_END_MIN = 14 * 60 + 57         # 14:57（不给尾盘竞价追买）
MORNING_END_MIN = 11 * 60 + 30       # 11:30
AFTERNOON_START_MIN = 13 * 60        # 13:00

PHASE_REGULAR = "regular"
PHASE_PRIORITY = "priority"
PHASE_BLOCKED = "blocked"


def minute_of_day(now_bj: Any) -> int:
    """接受 datetime / 字符串 HH:MM / 整数分钟；异常返回 -1。"""
    if isinstance(now_bj, int):
        return now_bj
    if now_bj is None:
        return -1
    try:
        if hasattr(now_bj, "hour"):
            return int(now_bj.hour) * 60 + int(now_bj.minute)
        s = str(now_bj).strip()
        parts = s.split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except Exception:
        return -1


def classify_entry_minute(minute: int) -> Dict[str, Any]:
    """把当日分钟数映射为买入许可阶段。"""
    m = int(minute)
    if MORNING_END_MIN < m < AFTERNOON_START_MIN:
        return {"allowed": False, "phase": PHASE_BLOCKED, "reason": "NO_NEW_ENTRY_MIDDAY"}
    if m < REGULAR_START_MIN:
        return {"allowed": False, "phase": PHASE_BLOCKED, "reason": "NO_NEW_ENTRY_BEFORE_1100"}
    if m >= ENTRY_END_MIN:
        return {"allowed": False, "phase": PHASE_BLOCKED, "reason": "NO_NEW_ENTRY_AFTER_1457"}
    if m >= PRIORITY_START_MIN:
        return {"allowed": True, "phase": PHASE_PRIORITY, "reason": "PRIORITY_1430"}
    if m >= REGULAR_START_MIN and m <= MORNING_END_MIN:
        return {"allowed": True, "phase": PHASE_REGULAR, "reason": "REGULAR_MORNING_AFTER_1100"}
    return {"allowed": True, "phase": PHASE_REGULAR, "reason": "REGULAR_AFTERNOON_1100_1430"}


def classify_entry_time(now_bj: Any) -> Dict[str, Any]:
    return classify_entry_minute(minute_of_day(now_bj))


def is_buy_allowed(now_bj: Any, cfg: Any = None) -> bool:
    """是否允许新开仓。缺省开启；测试可把 cfg.entry_window_enabled=False 关闭。"""
    if cfg is not None and not bool(getattr(cfg, "entry_window_enabled", True)):
        return True
    return bool(classify_entry_time(now_bj).get("allowed"))
