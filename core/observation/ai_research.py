# -*- coding: utf-8 -*-
"""受控 AI 研究服务：Prompt 版本、引用快照、耗时/费用、密钥脱敏、禁止下单。"""
from __future__ import annotations

import os

import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / "data" / "runtime" / "state"
PROMPT_DIR = STATE_DIR / "ai_prompts"
SNAPSHOT_DIR = STATE_DIR / "ai_research_sessions"
PROVIDERS = {
    "deepseek": {"env_key": "XJ_DEEPSEEK_API_KEY", "legacy_env_key": "DEEPSEEK_API_KEY", "label": "DeepSeek"},
    "kimi": {"env_key": "XJ_MOONSHOT_API_KEY", "legacy_env_key": "MOONSHOT_API_KEY", "label": "Kimi"},
    "qwen": {"env_key": "XJ_DASHSCOPE_API_KEY", "legacy_env_key": "DASHSCOPE_API_KEY", "label": "Qwen"},
    "glm": {"env_key": "XJ_ZHIPU_API_KEY", "legacy_env_key": "ZHIPU_API_KEY", "label": "GLM"},
}
PROMPTS = {
    "postmortem": "基于给定引用做只读复盘，禁止编造数字和买卖指令。",
    "theme_brief": "只做题材与资金线索梳理，标明引用与缺失数据。",
    "strategy_explain": "解释策略规则和风险，不评价或生成交易指令。",
}


def mask_key(value: str) -> str:
    s = str(value or "")
    if not s:
        return ""
    return (s[:3] + "***" + s[-2:]) if len(s) > 6 else "***"


def provider_status() -> Dict[str, Any]:
    """返回每个 provider 的配置状态；XJ_ 前缀优先，绝不回传密钥。"""
    out = {}
    for k, v in PROVIDERS.items():
        key = os.environ.get(v.get("env_key") or "") or os.environ.get(v.get("legacy_env_key") or "")
        out[k] = {"label": v.get("label", k), "env_key": v.get("env_key"),
                  "configured": bool(key), "hashed_key": ""}
    return out


def save_prompt(name: str, version: str, text: str) -> Dict[str, Any]:
    rec = {"name": str(name), "version": str(version), "text": str(text)}
    p = PROMPT_DIR / f"{name}@{version}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def load_prompt(name: str, version: str = "latest") -> Dict[str, Any]:
    files = sorted((PROMPT_DIR).glob(f"{name}@*.json")) if PROMPT_DIR.exists() else []
    if files:
        p = files[-1] if version == "latest" else (PROMPT_DIR / f"{name}@{version}.json")
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    return {"name": name, "version": "builtin-v1", "text": PROMPTS.get(name, "只读研究，不构成投资建议。")}


def guard_ai_output(result: Dict[str, Any]) -> Dict[str, Any]:
    """AI 输出永远不可直接进入交易门禁，只可作为研究引用。"""
    out = dict(result or {})
    out["trade_eligible"] = False
    out["must_pass_deterministic_gate"] = True
    out["disclaimer"] = "AI 研究仅供参考，不构成买卖建议，不直接进入交易门禁。"
    return out


def run_research(*, prompt_name: str, inputs: Dict[str, Any], provider: str = "deepseek",
                 version: str = "latest", citations: Optional[List[Dict[str, Any]]] = None,
                 client: Optional[Callable[[str, str], str]] = None,
                 max_cost_cny: float = 0.0, confirm_cost: bool = False) -> Dict[str, Any]:
    """不直接联网；client 可注入。未提供 client 时返回受控研究上下文，避免隐式扣费。"""
    prompt = load_prompt(prompt_name, version)
    mask = provider_status().get(provider, {"env_key": "?", "label": provider})
    if max_cost_cny > 0 and not confirm_cost:
        return guard_ai_output({"ok": False, "reason": "COST_CONFIRM_REQUIRED", "provider": provider})
    snapshot = {
        "schema": "ai_research_snapshot.v1",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "provider": provider, "provider_label": mask.get("label", provider),
        "key": mask.get("hashed_key", ""), "prompt": prompt,
        "inputs": inputs, "citations": list(citations or []),
    }
    t0 = time.monotonic()
    text = ""
    if client is not None:
        try:
            text = str(client(str(prompt.get("text") or ""), json.dumps(inputs, ensure_ascii=False, default=str)))
        except Exception as e:
            return guard_ai_output({"ok": False, "reason": f"CLIENT_ERROR:{e}", "snapshot": snapshot})
    else:
        text = "未发起外部模型调用（未提供受控 client）；已完成研究上下文与引用快照。"
    snapshot["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 2)
    snapshot["output_chars"] = len(text)
    try:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        sid = f"research_{int(time.time())}"
        (SNAPSHOT_DIR / (sid + ".json")).write_text(
            json.dumps({**snapshot, "output": text}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except Exception:
        sid = ""
    return guard_ai_output({"ok": True, "text": text, "session_id": sid,
                            "snapshot": snapshot, "elapsed_ms": snapshot["elapsed_ms"]})
