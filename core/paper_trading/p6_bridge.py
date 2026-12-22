# -*- coding: utf-8 -*-
"""core/paper_trading/p6_bridge.py — P6 中线池 → 模拟盘买入口径桥接

把 P6 候选产物（data/runtime/p6_midterm/YYYY-MM-DD.json）映射成模拟盘 on_signals 需要的
「中式信号行」，再喂给 on_signals("p6_midterm", rows) —— 与 panel_bridge 同构（纯文件/纯函数，
不 import 任何 daemon/agent 代码、不写主库）。

- 每条 P6 候选 → 一条信号行：代码 / 名称 / 现价（入场价或收盘价）/ 综合分（质量分）/ 战法（P6 原子 id）
- 战法 id 按 grade 分档：A→P6-01、B→P6-02、C→P6-03，便于 attribution 按档统计正确率
- 卖出沿用 engine 的既有出场引擎（止损/止盈/时间/均线），命中率由 attribution 按 P6-xx 聚合

红线：本模块不改任何交易参数；是否真下单由 on_signals 的 enabled/门禁决定（关掉则空跑）。
"""
from __future__ import annotations

import glob
import os
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DIR = os.path.join(ROOT, "data", "runtime", "p6_midterm")

POOL_KEY = "p6_midterm"

_GRADE_ID = {"A": "P6-01", "B": "P6-02", "C": "P6-03", "D": "P6-03"}


def grade_to_id(grade: Any) -> str:
    """grade(A/B/C/D) → P6 原子战法 id（未知归 C 档，保证总能聚合）。"""
    return _GRADE_ID.get(str(grade or "").strip().upper(), "P6-03")


def _signal_id_label(grade: Any) -> str:
    gid = grade_to_id(grade)
    g = str(grade or "").strip().upper() or "C"
    return f"{gid}·中线趋势{g}"


def latest_artifact(out_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """读取目录里最新的 P6 候选 JSON 产物；无则返回 None。"""
    d = out_dir or DEFAULT_DIR
    try:
        files = sorted(glob.glob(os.path.join(d, "*.json")))
    except Exception:
        return None
    for path in reversed(files):
        try:
            import json
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict) and isinstance(doc.get("items"), list):
                doc.setdefault("_artifact_path", path)
                return doc
        except Exception:
            continue
    return None


def _entry_price(item: Dict[str, Any]) -> float:
    """执行参考价取最新收盘价；历史回踩价只作为触发证据，不能当作当天现价。"""
    try:
        close = float(item.get("close") or 0.0)
        if close > 0:
            return close
    except (TypeError, ValueError):
        pass
    entry = item.get("entry") or {}
    try:
        return float(entry.get("price") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def to_signal_rows(report: Dict[str, Any], *, include_waiting: bool = False) -> List[Dict[str, Any]]:
    """P6 产物 items → 模拟盘 on_signals 兼容的信号行（中文键，与扫描行一致）。

    默认只输出已触发「回踩 MA5/10/20」的候选；include_waiting=True 用于预览全部候选。
    未触发项不是买入信号，继续等下一交易日产物，不用开盘价追高。
    """
    rows: List[Dict[str, Any]] = []
    if not isinstance(report, dict):
        return rows
    for it in (report.get("items") or []):
        if not isinstance(it, dict):
            continue
        code = str(it.get("code") or "").strip()
        if not code or code.isalpha():  # 需 6 位代码
            continue
        entry = it.get("entry") or {}
        triggered = bool(entry.get("triggered"))
        if not triggered and not include_waiting:
            continue
        price = _entry_price(it)
        if price <= 0:
            continue
        grade = it.get("grade")
        score = it.get("quality")
        try:
            score = float(score)
        except (TypeError, ValueError):
            score = float(it.get("grade_rank") or 0) * 25.0
        rows.append({
            "代码": code,
            "名称": str(it.get("name") or it.get("stock_name") or "").strip(),
            "现价": round(price, 3),
            "综合分": score,
            "战法": _signal_id_label(grade),
            "建议仓位": str(it.get("position_band") or "试仓"),
            "pool_tier": "main",
            "执行层级": "",
            "_p6": {
                "grade": grade,
                "stage": it.get("stage"),
                "sub": it.get("sub"),
                "status": it.get("status"),
                "entry_triggered": triggered,
                "entry_date": entry.get("date"),
                "entry_price": entry.get("price"),
                "entry_ma_days": entry.get("ma_days"),
                "stops": it.get("stops"),
            },
        })
    return rows


def feed(report: Optional[Dict[str, Any]] = None, *, out_dir: Optional[str] = None,
         dry_run: bool = False, cfg: Any = None) -> Dict[str, Any]:
    """把 P6 候选喂进模拟盘（买入）。dry_run=True 只返回将买入的预览，不落库。

    返回 engine.on_signals 的结果 dict，或 {"pool": "p6_midterm", ...} 本地摘要。
    """
    rep = report if report is not None else latest_artifact(out_dir)
    if not rep:
        return {"pool": POOL_KEY, "bought": 0, "skipped": 0, "rows": 0, "reason": "NO_ARTIFACT"}
    rows = to_signal_rows(rep)
    waiting = max(0, len(to_signal_rows(rep, include_waiting=True)) - len(rows))
    if dry_run:
        return {"pool": POOL_KEY, "rows": len(rows), "dry_run": True,
                "waiting_pullback": waiting,
                "preview": [{"code": r["代码"], "price": r["现价"], "战法": r["战法"]} for r in rows],
                "as_of": rep.get("as_of")}
    if not rows:
        return {"pool": POOL_KEY, "bought": 0, "skipped": 0, "rows": 0,
                "waiting_pullback": waiting,
                "reason": "NO_TRIGGERED_ENTRY" if waiting else "NO_CANDIDATE"}
    from core.paper_trading.engine import on_signals  # 延迟导入，避免桥接模块 import 期拖重
    out = on_signals(POOL_KEY, rows, cfg=cfg)
    if isinstance(out, dict):
        out["waiting_pullback"] = waiting
    return out


__all__ = ["POOL_KEY", "DEFAULT_DIR", "grade_to_id", "latest_artifact", "to_signal_rows", "feed"]
