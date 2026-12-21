# -*- coding: utf-8 -*-
"""只读市场环境快照（market_context）：宽度/情绪/炸板/连板/成交/题材/全球/宏观风险。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .passport import make_passport

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "data" / "runtime" / "state"
CONTEXT_PATH = STATE_DIR / "market_context.json"


def _f(v):
    try:
        return float(v)
    except Exception:
        return None


def build_market_context(
    rows: Iterable[Dict[str, Any]], *,
    trade_date: str = "",
    source: str = "daily_data",
    source_time: str = "unknown",
    fetched_at: str = "",
    coverage_ratio: Optional[float] = None,
    fallback_used: bool = False,
    stale: bool = False,
    timeline: Optional[List[Dict[str, Any]]] = None,
    industries: Optional[List[Dict[str, Any]]] = None,
    themes: Optional[List[Dict[str, Any]]] = None,
    global_indices: Optional[List[Dict[str, Any]]] = None,
    macro_risks: Optional[List[Dict[str, Any]]] = None,
    missing_fields: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """构建环境快照。所有排序榜均为只读辅助，不产生交易指令。"""
    data = [r for r in (rows or []) if isinstance(r, dict)]
    up = down = flat = limit_up = limit_down = broken = 0
    ladder: Dict[int, int] = {}
    ranked: List[Dict[str, Any]] = []
    for r in data:
        pct = _f(r.get("pct_chg"))
        if pct is not None:
            if pct > 0:
                up += 1
            elif pct < 0:
                down += 1
            else:
                flat += 1
        lim = r.get("limit_times") or r.get("boards") or r.get("board_height") or 0
        try:
            lim = int(lim)
        except Exception:
            lim = 0
        is_up_limit = lim > 0 or (pct is not None and pct >= 9.8)
        is_down_limit = pct is not None and pct <= -9.8
        if is_up_limit:
            limit_up += 1
            if lim > 0:
                ladder[lim] = ladder.get(lim, 0) + 1
        elif bool(r.get("broken_board") or r.get("limit_failed") or r.get("broken")):
            broken += 1
        if is_down_limit:
            limit_down += 1
        ranked.append({
            "code": str(r.get("ts_code") or r.get("code") or ""),
            "name": str(r.get("name") or ""),
            "pct_chg": pct,
            "amount": _f(r.get("amount")),
            "turnover_rate": _f(r.get("turnover_rate")),
            "net_amount": _f(r.get("net_amount") or r.get("main_net_amount")),
        })
    top_amount = sorted([x for x in ranked if x["amount"] is not None], key=lambda x: x["amount"], reverse=True)[:10]
    top_turnover = sorted([x for x in ranked if x["turnover_rate"] is not None], key=lambda x: x["turnover_rate"], reverse=True)[:10]
    ind_top = sorted([x for x in (industries or []) if isinstance(x, dict)],
                     key=lambda x: _f(x.get("pct_chg")) or -999, reverse=True)[:10]
    thm_top = sorted([x for x in (themes or []) if isinstance(x, dict)],
                     key=lambda x: _f(x.get("pct_chg")) or -999, reverse=True)[:10]
    ind_fund = sorted([x for x in (industries or []) if isinstance(x, dict) and x.get("net_amount") is not None],
                      key=lambda x: _f(x.get("net_amount")) or 0, reverse=True)[:10]
    signals = {"up_limit": limit_up, "down_limit": limit_down, "broken": broken, "max_height": max(ladder) if ladder else 0}
    missing = list(missing_fields or [])
    for name, val in (("industries", industries), ("themes", themes),
                      ("global_indices", global_indices), ("macro_risks", macro_risks),
                      ("timeline", timeline)):
        if not val and name not in missing:
            missing.append(name)
    if not data:
        missing.append("market_rows")
    if up >= max(1, down) * 1.2 and limit_up >= 20:
        regime = "risk_on"
    elif down >= max(1, up) * 1.5 and limit_down >= 20:
        regime = "risk_off"
    else:
        regime = "neutral"
    dates = [str(r.get("trade_date")) for r in data if r.get("trade_date")]
    date = str(trade_date or (max(dates) if dates else ""))
    passport = make_passport(
        source=source, trade_date=date, source_time=source_time, fetched_at=fetched_at,
        coverage_ratio=coverage_ratio, fallback_used=fallback_used, stale=stale,
        missing_fields=missing, missing_reason="missing:" + ",".join(missing) if missing else "",
    )
    return {
        "schema": "market_context.v1",
        "trade_date": date,
        "fetched_at": passport["fetched_at"],
        "data_passport": passport,
        "breadth": {"up": up, "down": down, "flat": flat, "total": len(data)},
        "limit": {"up": limit_up, "down": limit_down, "broken": broken,
                  "max_height": signals["max_height"],
                  "ladder": {str(k): v for k, v in sorted(ladder.items())}},
        "top_amount": top_amount,
        "top_turnover": top_turnover,
        "industries": ind_top,
        "industry_fund_flow": ind_fund,
        "themes": thm_top,
        "timeline": list(timeline or [])[:20],
        "global_indices": list(global_indices or [])[:12],
        "macro_risks": list(macro_risks or [])[:12],
        "regime": regime,
        "read_only": True,
        "trade_signal": False,
        "missing_fields": missing,
        "missing_reason": passport.get("missing_reason", ""),
    }


def save_context(ctx: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else CONTEXT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(ctx, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(target)
    return ctx


def load_context(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else CONTEXT_PATH
    try:
        return json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    except Exception:
        return {}


def format_context(ctx: Dict[str, Any]) -> str:
    if not ctx:
        return ""
    b, l, pp = ctx.get("breadth") or {}, ctx.get("limit") or {}, ctx.get("data_passport") or {}
    lines = [
        f"**🗺 市场环境（{ctx.get('trade_date') or '—'}，{ctx.get('regime') or '—'}）**",
        f"宽度 涨{b.get('up', 0)}/跌{b.get('down', 0)}；涨停{l.get('up', 0)}/跌停{l.get('down', 0)}/炸板{l.get('broken', 0)}；最高{l.get('max_height', 0)}板",
        f"数据：{pp.get('quality_status', '—')}｜覆盖 {(_f(pp.get('coverage_ratio')) or 0) * 100:.1f}%｜缺失 {','.join(ctx.get('missing_fields') or []) or '无'}",
    ]
    if ctx.get("themes"):
        lines.append("题材前排：" + "、".join(str(x.get("name") or x.get("theme") or "—") for x in ctx["themes"][:5]))
    if ctx.get("top_amount"):
        lines.append("成交前排：" + "、".join(str(x.get("name") or x.get("code") or "—") for x in ctx["top_amount"][:5]))
    if ctx.get("timeline"):
        lines.append("异动时间线：" + "；".join(
            f"{x.get('time', '')} {x.get('theme', '')} {x.get('direction', '')}".strip()
            for x in ctx["timeline"][:6]))
    lines.append("> 只读环境层，不产生交易指令。")
    return "\n".join(lines)
