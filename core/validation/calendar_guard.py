"""交易日 fail-closed 校验：数据日期落在非交易日直接判错，避免「错误日历自证」。

复用 data.signal_logger._is_non_trading_day 的判定（dim_trade_calendar is_open + 周末兜底），
把「这条日线/成交日期到底是不是交易日」做成可批量校验、可抛错的守卫。
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, Iterable, List, Optional, Tuple


def _reason_for(yyyymmdd: str) -> str:
    """返回非交易日原因；交易日/不可判定返回空串。优先复用主库日历，其次周末兜底。"""
    key = str(yyyymmdd or "").replace("-", "")[:8]
    if len(key) != 8 or not key.isdigit():
        return ""
    try:
        from data.signal_logger import _is_non_trading_day as _isd

        return _isd(key) or ""
    except Exception:
        pass
    try:
        if _dt.datetime.strptime(key, "%Y%m%d").weekday() >= 5:
            return "周末（dim_trade_calendar 不可用，按周末兜底）"
    except Exception:
        return ""
    return ""


def find_non_trading_dates(dates: Iterable[Any]) -> List[Tuple[str, str]]:
    """返回 [(date8, reason), ...]；仅列出被判为非交易日的日期。"""
    out: List[Tuple[str, str]] = []
    seen: Dict[str, bool] = {}
    for d in dates or []:
        key = str(d or "").replace("-", "")[:8]
        if len(key) != 8 or not key.isdigit():
            continue
        if key in seen:
            if seen[key]:
                out.append((key, _reason_for(key)))
            continue
        reason = _reason_for(key)
        seen[key] = bool(reason)
        if reason:
            out.append((key, reason))
    return out


def check_trade_dates(dates: Iterable[Any]) -> Dict[str, Any]:
    """校验一批日期是否都落在交易日；返回 {passed, issues}。"""
    issues = find_non_trading_dates(dates)
    return {"passed": not issues, "issues": [f"{d}: {r}" for d, r in issues[:10]],
            "bad_count": len(issues)}


def assert_trading_days(dates: Iterable[Any], *, ignore: bool = False) -> None:
    """fail-closed：存在非交易日则抛 ValueError（ignore=True 时放行）。"""
    if ignore:
        return
    res = check_trade_dates(dates)
    if not res["passed"]:
        raise ValueError("数据日期落在非交易日：" + "; ".join(res["issues"]))
