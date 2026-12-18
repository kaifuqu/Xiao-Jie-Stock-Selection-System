"""负面事件「避雷 veto」影子评估（P1）。

思路：把「个股负面事件（立案/问询/减持/解禁/业绩预亏/ST/商誉/诉讼/停牌…）」当作
**买入回避标记**，在历史成交上做反事实回放：
- 对每笔已成交交易，若「建仓日之前 lookback 天内、该代码、方向=negative 的事件」存在（且当时已可见），
  则这笔交易「会被 veto」；
- 量化：避免了多少钱的亏损（vetoed 且实际亏损）vs 错过了多少钱的收益（vetoed 且实际盈利），
  以及 veto 精度（vetoed 中实际亏损占比）对比基线（非 vetoed 的亏损率）。

纪律：只做 shadow 统计，**不自动进入交易路径**；是否 enforce 由人 + 门禁决定。
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Iterable, List, Optional, Tuple

DEFAULT_POLICY = {"directions": ("negative",), "min_strength": 1, "event_types": None}


def _code_of(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("code", "ts_code", "代码"):
            v = obj.get(k)
            if v:
                return str(v).strip()
        return ""
    for k in ("code", "ts_code"):
        v = getattr(obj, k, None)
        if v:
            return str(v).strip()
    return ""


def _ts_code_of(obj: Any) -> str:
    raw = _code_of(obj)
    raw = raw.split(".")[0]
    if raw.isdigit() and len(raw) == 6:
        if raw.startswith(("6", "9")):
            return raw + ".SH"
        if raw.startswith(("0", "3")):
            return raw + ".SZ"
        return raw + ".BJ"
    return raw


def _pnl_of(trade: Any) -> Optional[float]:
    v = None
    if isinstance(trade, dict):
        for k in ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct"):
            if trade.get(k) is not None:
                v = trade.get(k)
                break
    else:
        for k in ("pnl_pct", "net_pnl_pct", "net_return_pct", "return_pct"):
            v = getattr(trade, k, None)
            if v is not None:
                break
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _entry8(trade: Any) -> str:
    v = None
    if isinstance(trade, dict):
        for k in ("entry_date", "trade_date", "signal_date", "entry"):
            if trade.get(k):
                v = trade.get(k)
                break
    else:
        for k in ("entry_date", "trade_date", "signal_date", "entry"):
            v = getattr(trade, k, None)
            if v:
                break
    s = str(v or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _event_date8(ev: Dict[str, Any]) -> str:
    for k in ("first_seen_at", "published_at", "event_date", "ts", "date"):
        v = ev.get(k)
        s = str(v or "").replace("-", "").split(" ")[0].strip()
        if s and len(s) >= 8 and s[:8].isdigit():
            return s[:8]
    return ""


def _to_dt(d8: str) -> Optional[_dt.date]:
    try:
        return _dt.datetime.strptime(d8, "%Y%m%d").date()
    except ValueError:
        return None


def _event_strength(ev: Dict[str, Any]) -> int:
    try:
        return int(ev.get("strength") or ev.get("impact_score") or 1)
    except (TypeError, ValueError):
        return 1


def _norm_event(ev: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(ev, dict):
        return None
    code6 = _code_of(ev).split(".")[0]
    code6 = code6[-6:] if len(code6) > 6 else code6
    d8 = _event_date8(ev)
    direction = str(ev.get("direction") or "").lower() or "unknown"
    return {
        "code": code6,
        "date8": d8,
        "direction": direction,
        "event_type": str(ev.get("event_type") or ev.get("impact") or "unknown"),
        "strength": _event_strength(ev),
    }


def match_events(trades: Iterable[Any], events: Iterable[Any], *, policy: Optional[Dict[str, Any]] = None,
                 lookback_days: int = 5) -> List[List[Dict[str, Any]]]:
    """对每笔交易返回其窗口内命中的事件列表（保持 trades 原顺序）。"""
    pol = dict(DEFAULT_POLICY)
    if policy:
        pol.update(policy)
    dirs = set(str(x).lower() for x in (pol.get("directions") or ("negative",)))
    min_strength = int(pol.get("min_strength") or 1)
    etypes = pol.get("event_types")
    etypes = set(str(x) for x in etypes) if etypes else None

    ev_by_code: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events or []:
        ne = _norm_event(ev)
        if not ne or not ne["date8"] or not ne["code"]:
            continue
        if ne["direction"] not in dirs:
            continue
        if ne["strength"] < min_strength:
            continue
        if etypes is not None and ne["event_type"] not in etypes:
            continue
        ev_by_code.setdefault(ne["code"], []).append(ne)

    out: List[List[Dict[str, Any]]] = []
    for tr in trades or []:
        code6 = _code_of(tr).split(".")[0]
        code6 = code6[-6:] if len(code6) > 6 else code6
        entry8 = _entry8(tr)
        d = _to_dt(entry8) if entry8 else None
        if not code6 or d is None:
            out.append([])
            continue
        hits = []
        for ne in ev_by_code.get(code6, []):
            ed = _to_dt(ne["date8"])
            if ed is None:
                continue
            if ed <= d and (d - ed).days <= int(lookback_days):
                hits.append(ne)
        out.append(hits)
    return out


def evaluate_veto(trades: Iterable[Any], events: Iterable[Any], *, policy: Optional[Dict[str, Any]] = None,
                  lookback_days: int = 5) -> Dict[str, Any]:
    """反事实回放：负面事件 veto 的收益/代价。只读、纯函数。"""
    trades_list = list(trades or [])
    matched = match_events(trades_list, events, policy=policy, lookback_days=lookback_days)

    n_trades = 0
    n_vetoed = 0
    n_vetoed_loss = 0
    n_vetoed_win = 0
    avoided_loss_pct = 0.0
    missed_gain_pct = 0.0
    n_kept = 0
    n_kept_loss = 0
    by_type: Dict[str, Dict[str, Any]] = {}
    examples: List[Dict[str, Any]] = []

    for tr, hits in zip(trades_list, matched):
        pnl = _pnl_of(tr)
        if pnl is None:
            continue
        n_trades += 1
        if hits:
            n_vetoed += 1
            etype = hits[0]["event_type"]
            slot = by_type.setdefault(etype, {"n": 0, "n_loss": 0, "net_avoided_pct": 0.0})
            slot["n"] += 1
            if pnl < 0:
                n_vetoed_loss += 1
                avoided_loss_pct += (-pnl)
                slot["n_loss"] += 1
            else:
                n_vetoed_win += 1
                missed_gain_pct += pnl
            slot["net_avoided_pct"] += -pnl
            if len(examples) < 10:
                examples.append({"code": _code_of(tr), "entry_date": _entry8(tr),
                                 "pnl_pct": round(pnl, 3), "event_type": etype,
                                 "event_date": hits[0]["date8"]})
        else:
            n_kept += 1
            if pnl < 0:
                n_kept_loss += 1

    net_avoided = avoided_loss_pct - missed_gain_pct
    precision = (n_vetoed_loss / n_vetoed) if n_vetoed else None
    base_loss_rate = (n_kept_loss / n_kept) if n_kept else None
    return {
        "n_trades": n_trades, "n_vetoed": n_vetoed,
        "n_vetoed_loss": n_vetoed_loss, "n_vetoed_win": n_vetoed_win,
        "avoided_loss_pct": round(avoided_loss_pct, 3),
        "missed_gain_pct": round(missed_gain_pct, 3),
        "net_avoided_pct": round(net_avoided, 3),
        "veto_precision": round(precision, 4) if precision is not None else None,
        "baseline_loss_rate_kept": round(base_loss_rate, 4) if base_loss_rate is not None else None,
        "precision_excess_vs_baseline": (round(precision - base_loss_rate, 4)
                                         if (precision is not None and base_loss_rate is not None) else None),
        "by_event_type": {k: {"n": v["n"], "n_loss": v["n_loss"],
                              "net_avoided_pct": round(v["net_avoided_pct"], 3)} for k, v in by_type.items()},
        "examples": examples, "lookback_days": int(lookback_days),
        "note": "shadow 回放，仅研究；不等于建议 enforce。",
    }
