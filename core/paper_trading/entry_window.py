# -*- coding: utf-8 -*-
"""模拟盘分池买入时间窗（2026-12-21B）。

用户口径（北京时间）：
  · P2 竞价池：维持上一版规则（11:00 前只入队；11:00–14:30 常规；14:30–14:57 优先）。
  · P3 盘中池：10:30–14:29（11:30–13:00 午休自动阻断）。
  · P4 尾盘池：14:30–14:56（14:57 起停止新开仓，保留收盘竞价卖出）。
  · P5 盘后池：次日 09:35 早盘二次验证后买入，最晚不超过 10:29；不受 10:30 前限制。
  · P6 中线池：先满足自身“回踩 MA5/10/20”触发，再于次日 09:26–10:29 成交。
  · P6 长线池：盘后因子信号入队，次日 09:26–10:29 首批可成交（通常 09:26 开盘即成交）。
  · 已持仓卖出不受此限制（保护利润优先）。

设计原则：
  1) 时间窗只回答“当天什么时刻允许执行”，不改变各策略自身的入场触发条件；
  2) P3/P4 是盘中/尾盘信号，按用户指定时间段执行，未到窗口只入队、不丢信号；
  3) P5 的 09:35 验证是系统既有“次日验证”，验证后买入；验证不可用时 09:45 起兜底买入；
  4) P6 中线只买已触发回踩的候选，未触发继续等待下一交易日产物，不用开盘价追高；
  5) P6 长线是收盘后因子选股，次日开盘是第一个无前视的可执行价。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

P5_VALIDATION_START_MIN = 9 * 60 + 35  # 09:35（P5 早盘验证完成后再买）
P5_ENTRY_END_MIN = 10 * 60 + 29        # 10:29（P5/P6 不受 10:30 前禁买限制）
P5_VALIDATION_FALLBACK_MIN = 9 * 60 + 45  # 09:45 验证仍不可用则兜底买入
P6_OPEN_START_MIN = 9 * 60 + 26        # 09:26
P6_OPEN_END_MIN = 10 * 60 + 29         # 10:29
P3_START_MIN = 10 * 60 + 30            # 10:30
P3_END_MIN = 14 * 60 + 29              # 14:29
P4_START_MIN = 14 * 60 + 30            # 14:30
P4_END_MIN = 14 * 60 + 57              # 14:57
LEGACY_START_MIN = 11 * 60             # 11:00（仅 panel/未知池兼容）
MORNING_END_MIN = 11 * 60 + 30         # 11:30
AFTERNOON_START_MIN = 13 * 60          # 13:00

PHASE_AUCTION = "auction_0926_0935"  # 历史/兼容标签；P2 现行仍沿用旧全局窗口
PHASE_OPEN = "open_0926_1029"
PHASE_P5_VALIDATION = "p5_validation_0935_1029"
PHASE_P3 = "p3_1030_1429"
PHASE_P4 = "p4_1430_1457"
PHASE_REGULAR = "regular_1100_1430"
PHASE_PRIORITY = "priority_1430_1457"
PHASE_BLOCKED = "blocked"

NEXT_DAY_POOLS = frozenset({"p5", "p6_midterm", "p6_longterm"})
P6_POOLS = frozenset({"p6_midterm", "p6_longterm"})
DEFAULT_POOL = "panel"


def normalize_pool(pool_key: Any) -> str:
    p = str(pool_key or "").strip().lower()
    if p in ("p6", "p6l", "p6_long"):
        return "p6_longterm"
    return p or DEFAULT_POOL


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


def _blocked(reason: str) -> Dict[str, Any]:
    return {"allowed": False, "phase": PHASE_BLOCKED, "reason": reason}


def _allowed(phase: str, reason: str) -> Dict[str, Any]:
    return {"allowed": True, "phase": phase, "reason": reason}


def classify_pool_entry_minute(minute: int, pool_key: Any) -> Dict[str, Any]:
    """把当日分钟数映射为该池的买入许可阶段（不含交易日/信号日判断）。"""
    m = int(minute)
    p = normalize_pool(pool_key)

    if p == "p5":
        if P5_VALIDATION_START_MIN <= m <= P5_ENTRY_END_MIN:
            return _allowed(PHASE_P5_VALIDATION, "P5_VALIDATION_0935_1029")
        if m < P5_VALIDATION_START_MIN:
            return _blocked("WAIT_P5_VALIDATION_0935")
        return _blocked("P5_ENTRY_WINDOW_PASSED")

    if p in P6_POOLS:
        if P6_OPEN_START_MIN <= m <= P6_OPEN_END_MIN:
            return _allowed(PHASE_OPEN, "P6_NEXT_OPEN_0926_1029")
        if m < P6_OPEN_START_MIN:
            return _blocked("WAIT_P6_OPEN_0926")
        return _blocked("P6_ENTRY_WINDOW_PASSED")

    if p == "p3":
        if MORNING_END_MIN <= m < AFTERNOON_START_MIN:
            return _blocked("NO_NEW_ENTRY_MIDDAY")
        if m < P3_START_MIN:
            return _blocked("BEFORE_P3_1030")
        if m > P3_END_MIN:
            return _blocked("AFTER_P3_1429")
        return _allowed(PHASE_P3, "P3_1030_1429")

    if p == "p4":
        if m < P4_START_MIN:
            return _blocked("BEFORE_P4_1430")
        if m >= P4_END_MIN:
            return _blocked("AFTER_P4_1457")
        return _allowed(PHASE_P4, "P4_1430_1457")

    # p2 / panel / 未知池：保留旧全局窗口语义，避免影响未分池的辅助入口。
    if MORNING_END_MIN < m < AFTERNOON_START_MIN:
        return _blocked("NO_NEW_ENTRY_MIDDAY")
    if m < LEGACY_START_MIN:
        return _blocked("NO_NEW_ENTRY_BEFORE_1100")
    if m >= P4_END_MIN:
        return _blocked("NO_NEW_ENTRY_AFTER_1457")
    if m >= P4_START_MIN:
        return _allowed(PHASE_PRIORITY, "PRIORITY_1430")
    return _allowed(PHASE_REGULAR, "REGULAR_1100_1430")


def classify_pool_entry_time(now_bj: Any, pool_key: Any) -> Dict[str, Any]:
    return classify_pool_entry_minute(minute_of_day(now_bj), pool_key)


def classify_entry_minute(minute: int, pool_key: Any = None) -> Dict[str, Any]:
    """兼容入口：不传池名时按 panel/旧窗口口径。"""
    return classify_pool_entry_minute(minute, pool_key or DEFAULT_POOL)


def classify_entry_time(now_bj: Any, pool_key: Any = None) -> Dict[str, Any]:
    return classify_pool_entry_time(now_bj, pool_key or DEFAULT_POOL)


def is_buy_allowed(now_bj: Any, cfg: Any = None, pool_key: Any = None) -> bool:
    """是否允许该池新开仓。缺省开启；cfg.entry_window_enabled=False 时全池关闭。"""
    if cfg is not None and not bool(getattr(cfg, "entry_window_enabled", True)):
        return True
    return bool(classify_pool_entry_time(now_bj, pool_key or DEFAULT_POOL).get("allowed"))
