# -*- coding: utf-8 -*-
"""core.agent.shadow_gate — 影子盘 ≥N 日晋级门禁（P0 自我进化的"门禁"环节）

纪律：提案/影子对比即便更优，也**不能自动落生产**。本模块把"晋级"变成一道显式闸：
- 每个交易日把当日影子表现（净超额/胜率/样本）记入 `shadow_gate_state.json`（按日期幂等）；
- 只有累计 ≥ MIN_SHADOW_DAYS（默认 20）个**交易日** 且近期净超额均值为正，才算 "可晋级(eligible)"；
- 真正落地必须**人工**调用 `apply(...)` 并传入与当日匹配的确认令牌，才会写 `config_override.json`
  （**只写覆盖文件，永不改 config.yaml**；由人决定是否合并）。

ADR-20：只写 data/runtime/agent/；不写主库、不改生产配置、不进任何执行判定。永不抛出。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
STATE_PATH = os.path.join(AGENT_DIR, "shadow_gate_state.json")
OVERRIDE_PATH = os.path.join(AGENT_DIR, "config_override.json")

MIN_SHADOW_DAYS = 20
MIN_SHADOW_SAMPLE = 20  # 近期净超额判定的最小样本


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _d8(d8: str = None) -> str:
    return d8 or datetime.now(BJ_TZ).strftime("%Y%m%d")


def _load() -> Dict[str, Any]:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            return {}
    return {}


def _save(state: Dict[str, Any]) -> None:
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def _max_drawdown_guard(days: List[dict]) -> bool:
    """晋级安全阀：近 5 个影子日净超额均值不得为深负（<= -1.5%），否则暂缓。"""
    tail = [d for d in days[-5:] if d.get("excess_pct") is not None]
    if len(tail) < 3:
        return True
    avg = sum(float(d["excess_pct"]) for d in tail) / len(tail)
    return avg > -1.5


def _compute(state: Dict[str, Any]) -> Dict[str, Any]:
    days = state.get("days") or []
    day_list = [v for v in days.values() if isinstance(v, dict)] if isinstance(days, dict) else list(days)
    # 按日期排序
    day_list.sort(key=lambda d: str(d.get("date") or ""))
    n_days = len(day_list)
    eval_days = [d for d in day_list if d.get("excess_pct") is not None]
    avg_excess = (sum(float(d["excess_pct"]) for d in eval_days) / len(eval_days)) if eval_days else None
    eligible = (n_days >= MIN_SHADOW_DAYS and len(eval_days) >= MIN_SHADOW_SAMPLE
                and avg_excess is not None and avg_excess > 0 and _max_drawdown_guard(day_list))
    if n_days < MIN_SHADOW_DAYS:
        status = "collecting"
    elif not _max_drawdown_guard(day_list):
        status = "hold_negative"
    elif eligible:
        status = "eligible"
    else:
        status = "below_net"
    return {
        "status": status,
        "eligible": eligible,
        "shadow_days": n_days,
        "min_shadow_days": MIN_SHADOW_DAYS,
        "progress_pct": round(min(100.0, n_days / MIN_SHADOW_DAYS * 100), 1),
        "avg_excess_pct": round(avg_excess, 2) if avg_excess is not None else None,
        "last_days": day_list[-20:],
    }


def record_shadow_day(*, d8: str = None, excess_pct: float = None, win_rate_pct: float = None,
                      n: int = None, note: str = "") -> Dict[str, Any]:
    """记录一个交易日影子表现（按日期 upsert），返回最新门禁状态。"""
    state = _load()
    d = _d8(d8)
    days = state.get("days") or {}
    if not isinstance(days, dict):
        days = {str(x.get("date")): x for x in days if isinstance(x, dict)}
    days[d] = {
        "date": d,
        "excess_pct": round(float(excess_pct), 2) if excess_pct is not None else None,
        "win_rate_pct": round(float(win_rate_pct), 1) if win_rate_pct is not None else None,
        "n": int(n) if n is not None else None,
        "note": note,
        "recorded_at": _now(),
    }
    state["days"] = days
    state.update(_compute(state))
    state["updated_at"] = _now()
    _save(state)
    return state


def status() -> Dict[str, Any]:
    state = _load()
    if not state:
        return {"status": "collecting", "eligible": False, "shadow_days": 0,
                "min_shadow_days": MIN_SHADOW_DAYS, "progress_pct": 0.0,
                "avg_excess_pct": None, "last_days": []}
    return state


def is_eligible() -> bool:
    return bool(status().get("eligible"))


def _expected_token(d: str) -> str:
    return "CONFIRM-" + hashlib.md5(f"shadow_gate|{d}".encode("utf-8")).hexdigest()[:8]


def expected_token() -> str:
    """当前晋级的确认令牌（网页上会展示，需人工复制后随 apply 提交）。"""
    return _expected_token(datetime.now(BJ_TZ).strftime("%Y%m%d"))


def apply(patch: Dict[str, Any], *, confirm: str = "", d8: str = None,
          override_path: str = None) -> Dict[str, Any]:
    """人工确认后落"覆盖文件"（不是主配置）。未达晋级门禁或令牌不符 → 拒绝。"""
    today = _d8(d8)
    if not is_eligible():
        return {"ok": False, "reason": "未达影子晋级门禁（需≥%d 交易日且净超额为正）" % MIN_SHADOW_DAYS}
    if str(confirm or "").strip() != _expected_token(today):
        return {"ok": False, "reason": "确认令牌不符（应提交今日令牌）", "expected_token": _expected_token(today)}
    path = override_path or OVERRIDE_PATH
    payload = {
        "applied_at": _now(),
        "date": today,
        "confirm": confirm,
        "gate": {k: status().get(k) for k in ("status", "shadow_days", "avg_excess_pct")},
        "patch": patch or {},
        "note": "仅写入覆盖文件，未改 config.yaml；由人决定是否合并。",
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, path)
        return {"ok": True, "path": path, "payload": payload}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"写入失败: {type(e).__name__}: {e}"}


def load_override() -> Dict[str, Any]:
    if not os.path.exists(OVERRIDE_PATH):
        return {}
    try:
        with open(OVERRIDE_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


__all__ = [
    "STATE_PATH", "OVERRIDE_PATH", "MIN_SHADOW_DAYS", "record_shadow_day",
    "status", "is_eligible", "expected_token", "apply", "load_override",
]
