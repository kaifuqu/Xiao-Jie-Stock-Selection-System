# -*- coding: utf-8 -*-
"""core.agent.guardrails — 自我改进的安全阀（P0 护栏）

越是"会自己思考/自己调参"，越需要护栏。本模块提供四个纯函数 + 一份护栏事件账本：
1. should_promote(champion, challenger)  —— 冠军/挑战者：挑战者样本够、且胜率显著超过冠军才晋升；
2. detect_drift(baseline, recent)        —— 漂移检测：近期胜率显著下滑 → 建议回滚/降级；
3. clamp_adjustment(cur, target, step)   —— 单次调参幅度上限（防一次性大改把系统带歪）；
4. record_event(kind, detail)            —— 护栏事件审计账本 guardrails_events.jsonl。

全部纯逻辑、无外部依赖；状态与事件只写 data/runtime/agent/。研究层，不改主库。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
EVENTS_PATH = os.path.join(AGENT_DIR, "guardrails_events.jsonl")

# 默认阈值
MIN_CHALLENGER_SAMPLE = 30
PROMOTE_MARGIN_PCT = 5.0
DRIFT_THRESHOLD_PCT = 12.0
DEFAULT_MAX_STEP = 0.10  # 单次调参幅度上限（权重/阈值类相对量，10%）


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _rate(stat) -> float:
    if not isinstance(stat, dict):
        return None
    v = stat.get("win_rate_pct")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def should_promote(champion_stats: dict, challenger_stats: dict, *,
                   min_sample: int = MIN_CHALLENGER_SAMPLE,
                   margin_pct: float = PROMOTE_MARGIN_PCT) -> dict:
    """冠军/挑战者判定。返回 {promote: bool, reason: str}。"""
    cs = challenger_stats if isinstance(challenger_stats, dict) else {}
    chs = champion_stats if isinstance(champion_stats, dict) else {}
    c_n = int(cs.get("n") or 0)
    if c_n < int(min_sample):
        return {"promote": False, "reason": f"挑战者样本不足({c_n}<{min_sample})"}
    c_rate = _rate(cs)
    if c_rate is None:
        return {"promote": False, "reason": "挑战者无有效胜率"}
    ch_rate = _rate(chs)
    if ch_rate is None or int(chs.get("n") or 0) == 0:
        return {"promote": False, "reason": "冠军无基线样本，保守不自动晋升"}
    if c_rate >= ch_rate + float(margin_pct):
        return {"promote": True, "reason": f"挑战者胜率 {c_rate} ≥ 冠军 {ch_rate} + {margin_pct} 个百分点"}
    return {"promote": False, "reason": f"优势不足(挑战者 {c_rate} vs 冠军 {ch_rate})"}


def detect_drift(baseline_win_rate, recent_win_rate, *,
                 threshold_pct: float = DRIFT_THRESHOLD_PCT,
                 recent_n: int = None, min_samples: int = 10) -> dict:
    """漂移检测：近期胜率相对基线下滑超过阈值 → drift=True（建议回滚/降级）。"""
    try:
        base = float(baseline_win_rate)
        recent = float(recent_win_rate)
    except (TypeError, ValueError):
        return {"drift": False, "reason": "缺少可比对的胜率数据"}
    if recent_n is not None and int(recent_n) < int(min_samples):
        return {"drift": False, "reason": f"近期样本不足({recent_n}<{min_samples})，暂不判定漂移"}
    drop = base - recent
    if drop >= float(threshold_pct):
        return {"drift": True, "reason": f"近期胜率较基线下降 {drop:.1f} 个百分点(≥{threshold_pct}) → 建议回滚/降级"}
    return {"drift": False, "reason": f"未触发漂移(下降 {drop:.1f} 个百分点)"}


def clamp_adjustment(current, target, *, max_step: float = DEFAULT_MAX_STEP) -> float:
    """把一次调参(从 current 到 target)限制在 ±max_step 之内。返回 clamp 后的目标值。"""
    try:
        cur = float(current)
        tgt = float(target)
    except (TypeError, ValueError):
        return current
    if max_step is None:
        return tgt
    step = abs(float(max_step))
    if tgt - cur > step:
        return cur + step
    if cur - tgt > step:
        return cur - step
    return tgt


def record_event(kind: str, detail: dict, *, write: bool = True) -> dict:
    """记录一条护栏事件（晋升/回滚/漂移/调参截断等）。写 guardrails_events.jsonl。"""
    row = {"ts": _now(), "kind": str(kind or ""), "detail": detail if isinstance(detail, dict) else {}}
    if write:
        try:
            os.makedirs(AGENT_DIR, exist_ok=True)
            with open(EVENTS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
    return row


def tail_events(n: int = 50) -> list:
    if not os.path.exists(EVENTS_PATH):
        return []
    out = []
    try:
        with open(EVENTS_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
    except OSError:
        return []
    return out[-n:] if n and n > 0 else out


__all__ = [
    "EVENTS_PATH", "MIN_CHALLENGER_SAMPLE", "PROMOTE_MARGIN_PCT",
    "DRIFT_THRESHOLD_PCT", "DEFAULT_MAX_STEP",
    "should_promote", "detect_drift", "clamp_adjustment",
    "record_event", "tail_events",
]
