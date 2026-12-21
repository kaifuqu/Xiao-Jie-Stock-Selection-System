# -*- coding: utf-8 -*-
"""每日收盘市场快照：宽度、涨跌停、连板高度、成交前排、题材异动时间线。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "data" / "runtime" / "state"
SNAPSHOT_PATH = STATE_DIR / "market_snapshot.json"


def _f(v):
    try:
        return float(v)
    except Exception:
        return None


def build_market_snapshot(rows: Iterable[Dict[str, Any]], *, trade_date: str = "",
                          source: str = "daily_data", source_time: str = "unknown",
                          fetched_at: str = "", timeline: Optional[List[Dict[str, Any]]] = None,
                          coverage_ratio: Optional[float] = None,
                          fallback_used: bool = False, stale: bool = False) -> Dict[str, Any]:
    """rows 至少含 pct_chg / amount / close / ts_code；可选 name/limit_times/high/low。"""
    data = [r for r in (rows or []) if isinstance(r, dict)]
    up = down = flat = limit_up = limit_down = 0
    turnover: List[Dict[str, Any]] = []
    ladder: Dict[int, int] = {}
    for r in data:
        pct = _f(r.get("pct_chg"))
        if pct is not None:
            if pct > 0: up += 1
            elif pct < 0: down += 1
            else: flat += 1
        lim = r.get("limit_times") or r.get("boards") or r.get("board_height")
        try:
            lim = int(lim or 0)
        except Exception:
            lim = 0
        try:
            from constants import get_limit_up_pct
            _limit_pct = float(get_limit_up_pct(str(r.get("ts_code") or r.get("code") or ""), str(r.get("name") or "")))
        except Exception:
            _limit_pct = 10.0
        if pct is not None and (lim > 0 or pct >= _limit_pct - 0.2):
            limit_up += 1
            if lim > 0: ladder[lim] = ladder.get(lim, 0) + 1
        if pct is not None and pct <= -(_limit_pct - 0.2):
            limit_down += 1
        amt = _f(r.get("amount"))
        if amt is not None:
            turnover.append({"code": str(r.get("ts_code") or r.get("code") or ""),
                             "name": str(r.get("name") or ""),
                             "amount": round(amt, 2),
                             "turnover_rate": _f(r.get("turnover_rate")),
                             "pct_chg": pct})
    turnover.sort(key=lambda x: x["amount"], reverse=True)
    dates = [str(r.get("trade_date") or "") for r in data if r.get("trade_date")]
    date = trade_date or (max(dates) if dates else "")
    from core.observation.passport import make_passport
    passport = make_passport(source=source, trade_date=date, source_time=source_time,
                             fetched_at=fetched_at, coverage_ratio=coverage_ratio,
                             fallback_used=fallback_used, stale=stale,
                             missing_fields=[] if data else ["market_rows"])
    return {
        "schema": "market_snapshot.v1",
        "trade_date": date,
        "fetched_at": passport["fetched_at"],
        "data_passport": passport,
        "breadth": {"up": up, "down": down, "flat": flat, "total": len(data)},
        "limit": {"up": limit_up, "down": limit_down,
                  "max_height": max(ladder) if ladder else 0,
                  "ladder": {str(k): v for k, v in sorted(ladder.items())}},
        "top_turnover": turnover[:10],
        "top_amount": turnover[:10],
        "timeline": list(timeline or [])[:20],
        "missing": not bool(data),
    }


def save_snapshot(snapshot: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else SNAPSHOT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(target)
    return snapshot


def load_snapshot(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else SNAPSHOT_PATH
    try:
        if target.exists():
            return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def format_snapshot(snapshot: Dict[str, Any]) -> str:
    if not snapshot:
        return ""
    b = snapshot.get("breadth") or {}
    l = snapshot.get("limit") or {}
    lines = [
        f"数据日期 {snapshot.get('trade_date') or '—'}｜更新时间 {snapshot.get('fetched_at') or '—'}",
        f"市场宽度：涨 {b.get('up', 0)} / 跌 {b.get('down', 0)} / 平 {b.get('flat', 0)}；"
        f"涨停 {l.get('up', 0)} / 跌停 {l.get('down', 0)}，最高 {l.get('max_height', 0)} 板",
    ]
    top = snapshot.get("top_amount") or []
    if top:
        lines.append("成交额前排：" + "、".join(f"{x.get('name') or x.get('code')} {x.get('amount', 0)/1e8:.1f}亿" for x in top[:5]))
    tl = snapshot.get("timeline") or []
    if tl:
        lines.append("题材时间线：" + "；".join(f"{x.get('time', '')} {x.get('theme', '')} {x.get('direction', '')}".strip() for x in tl[:6]))
    return "\n".join(lines)
