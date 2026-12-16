# -*- coding: utf-8 -*-
"""core.agent.proposal — 归因 → 受控变体提案（P0 自我进化的"提案"环节）

把 decision_log_db 的归因汇总，转成**受控的**参数变体提案：
- 每个 `strategy|regime|action` 桶，按胜率映射到一个**乘法系数**（对策略权重/战斗力）；
  win_rate 55% → 1.00，70% → 1.15，45% → 0.90。
- 系数再经 `guardrails.clamp_adjustment`（默认 ±10%/次）夹逼 —— 防止一次大改把系统带歪。
- 样本 < min_sample 的桶**不提案**（宁缺毋滥，拒绝拿噪声调参）。
- 提案只"产出建议"（写 proposals.json），**绝不自动改任何生产配置**。

ADR-20：只写 data/runtime/agent/，绝不写主库、不进下单判定。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from core.agent import guardrails

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
PROPOSALS_PATH = os.path.join(AGENT_DIR, "proposals.json")

DEFAULT_MIN_SAMPLE = 20
DEFAULT_MAX_STEP = 0.10
BASELINE_WIN_RATE = 55.0  # 命中率基准线（对应系数 1.0）


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _target_mult(win_rate_pct: float) -> float:
    """胜率 → 目标乘法系数（每百分点 0.01，围绕 55% 基准）。"""
    return 1.0 + (float(win_rate_pct) - BASELINE_WIN_RATE) / 100.0


def build_proposals(summary: Dict[str, Any], *, min_sample: int = DEFAULT_MIN_SAMPLE,
                    max_step: float = DEFAULT_MAX_STEP) -> List[Dict[str, Any]]:
    """归因汇总 → 受控变体提案列表。返回 [{bucket, strategy, regime, action, n, win_rate_pct, target_mult, clamped_delta, reason}]。

    target_mult 经过 clamp_adjustment 围绕 1.0 夹逼：[1-max_step, 1+max_step]。
    """
    proposals: List[Dict[str, Any]] = []
    for key, v in (summary or {}).items():
        if not isinstance(v, dict):
            continue
        n = int(v.get("n") or 0)
        wr = v.get("win_rate_pct")
        if wr is None or n < int(min_sample):
            continue
        strategy, regime, action = (key.split("|") + ["-", "-", "-"])[:3]
        tgt = _target_mult(wr)
        clamped = guardrails.clamp_adjustment(1.0, tgt, max_step=max_step)
        if abs(clamped - 1.0) < 1e-9:
            continue  # 无需调整
        direction = "up" if clamped > 1.0 else "down"
        proposals.append({
            "bucket": key,
            "strategy": strategy,
            "regime": regime,
            "action": action,
            "n": n,
            "win_rate_pct": wr,
            "avg_ret_pct_t3": v.get("avg_ret_pct_t3"),
            "target_mult": round(tgt, 3),
            "clamped_mult": round(clamped, 3),
            "direction": direction,
            "reason": f"胜率{wr}% (样本{n}, 基准{BASELINE_WIN_RATE}%) → 系数 {round(clamped,3)}（已夹逼±{max_step}）",
        })
    # 强证据优先（样本大、偏离大）
    proposals.sort(key=lambda p: (-int(p.get("n") or 0), -abs(p.get("clamped_mult", 1.0) - 1.0)))
    return proposals


def save_proposals(proposals: List[Dict[str, Any]], *, d8: str = None, path: str = None,
                   meta: Dict[str, Any] = None) -> str:
    """写 proposals.json（含时间戳与摘要）。返回路径。"""
    path = path or PROPOSALS_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "generated_at": _now(),
        "date": d8 or datetime.now(BJ_TZ).strftime("%Y%m%d"),
        "n_proposals": len(proposals or []),
        "proposals": proposals or [],
        "meta": meta or {},
        "disclaimer": "仅研究建议，未自动应用；应用需人工复核 + 影子验证。",
    }
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, path)
    except Exception:
        pass
    return path


def load_proposals(path: str = None) -> Dict[str, Any]:
    path = path or PROPOSALS_PATH
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def proposals_to_policy(proposals: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把提案压成一份"挑战者策略"（供影子对比回放）：{weight_mult: {strategy: mult}}。

    同一 strategy 多个桶时取偏离小者（更保守），避免过度调整。
    """
    wm: Dict[str, float] = {}
    for p in proposals or []:
        s = str(p.get("strategy") or "")
        if not s or s == "-":
            continue
        m = float(p.get("clamped_mult") or 1.0)
        if s in wm:
            if abs(m - 1.0) < abs(wm[s] - 1.0):
                wm[s] = m
        else:
            wm[s] = m
    return {"min_confidence": 0.0, "min_score": 0.0, "weight_mult": wm}


__all__ = [
    "PROPOSALS_PATH", "DEFAULT_MIN_SAMPLE", "DEFAULT_MAX_STEP",
    "build_proposals", "save_proposals", "load_proposals", "proposals_to_policy",
]
