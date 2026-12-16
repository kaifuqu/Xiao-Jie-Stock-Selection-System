# -*- coding: utf-8 -*-
"""core.agent.gateway — LLM 网关（OpenAI-compatible 多后端）

设计要点（ADR-20）：
- 任意 OpenAI-compatible 端点（vibe 本机 / DeepSeek / 其它），端点与模型按「角色」路由；
- 配置来源优先级：agent_llm.<role>.{base_url,api_key,model} → 环境变量 AGENT_LLM_* → 无配置=模板模式；
- 一切失败（无配置/超时/HTTP 错/解析错）返回 None，调用方必须有无模型的模板降级路径；
- 不抛异常、不重试超过 1 次、单次默认 5 秒超时（与 DeepSeek 预算一致）；
- 每次调用记录 outcome 供台账与预算闸统计。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("core.agent.gateway")

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DEFAULT_TIMEOUT_S = 5.0

_LOCK = threading.Lock()
_STATS: Dict[str, Any] = {"calls": 0, "ok": 0, "fail": 0, "latency_ms_sum": 0.0, "by_model": {}}

# 按模型 id 的串行锁：用户本机模型为单线程使用，同一模型绝不允许并发调用
_MODEL_LOCKS: Dict[str, threading.Lock] = {}


def _model_lock(model: str) -> threading.Lock:
    with _LOCK:
        if model not in _MODEL_LOCKS:
            _MODEL_LOCKS[model] = threading.Lock()
        return _MODEL_LOCKS[model]


def _load_agent_llm_config() -> Dict[str, Dict[str, Any]]:
    """读 config.yaml 的 agent_llm 节（可选），失败返回 {}。不 import config_manager（避免重依赖）。"""
    try:
        import yaml  # type: ignore

        path = os.path.join(_ROOT, "config.yaml")
        with open(path, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        section = cfg.get("agent_llm") or {}
        if isinstance(section, dict):
            return {str(k): v for k, v in section.items() if isinstance(v, dict)}
    except Exception:
        return {}
    return {}


def _resolve_role(role: str) -> Optional[Dict[str, Any]]:
    """角色 → {base_url, api_key, model}；未配置返回 None。"""
    cfgs = _load_agent_llm_config()

    def _norm(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        base = str(entry.get("base_url") or "").strip()
        model = str(entry.get("model") or "").strip()
        if not base or not model:
            return None
        return {"base_url": base.rstrip("/"), "api_key": str(entry.get("api_key") or ""), "model": model}

    entry = cfgs.get(role)
    resolved = _norm(entry) if isinstance(entry, dict) else None
    if resolved:
        return resolved
    entry = cfgs.get("default")
    resolved = _norm(entry) if isinstance(entry, dict) else None
    if resolved:
        return resolved

    base = os.environ.get("AGENT_LLM_BASE_URL", "").strip()
    if not base:
        return None
    # 每角色独立模型：AGENT_LLM_MODEL_<ROLE> 优先，其次 AGENT_LLM_MODEL
    model = (os.environ.get(f"AGENT_LLM_MODEL_{role.upper()}", "").strip()
             or os.environ.get("AGENT_LLM_MODEL", "").strip())
    if not model:
        return None
    return {"base_url": base.rstrip("/"),
            "api_key": os.environ.get("AGENT_LLM_API_KEY", "").strip(),
            "model": model}


def _record(model: str, ok: bool, latency_ms: float) -> None:
    global _STATS
    with _LOCK:
        _STATS["calls"] += 1
        _STATS["ok" if ok else "fail"] += 1
        _STATS["latency_ms_sum"] += latency_ms
        m = _STATS["by_model"].setdefault(model or "unknown", {"ok": 0, "fail": 0})
        m["ok" if ok else "fail"] += 1


def chat(role: str, system: str, user: str, timeout_s: float = _DEFAULT_TIMEOUT_S,
         temperature: float = 0.2, max_tokens: int = 800) -> Optional[Dict[str, Any]]:
    """调用 LLM；成功返回 {text, model}；失败/无配置返回 None（调用方走模板）。"""
    target = _resolve_role(role)
    if not target:
        logger.debug("agent_llm role=%s 未配置，走模板模式", role)
        return None

    # 预算闸（fail-closed 仅作用于 agent 层；交易路径从不经过这里）
    est_tokens = (len(system) + len(user)) // 4 + max_tokens
    try:
        from core.agent import governance
        allowed, why = governance.budget_check(est_tokens)
        if not allowed:
            logger.warning("agent_llm role=%s 预算熔断（降级模板）: %s", role, why)
            governance.log_usage(role, target["model"], False, 0.0, 0, "budget_blocked", why)
            return None
    except Exception:
        pass

    payload = {
        "model": target["model"],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,  # 部分本地端点默认流式（SSE），显式关掉才能按 JSON 解析
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(
        target["base_url"] + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {target['api_key']}" if target["api_key"] else "",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        # 单线程模型：同一模型 id 串行化（不同模型互不阻塞）
        with _model_lock(target["model"]):
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8", "ignore"))
        text = ""
        try:
            text = str(body["choices"][0]["message"]["content"] or "").strip()
        except Exception:
            text = ""
        latency = (time.time() - t0) * 1000.0
        _record(target["model"], bool(text), latency)
        _log_usage_safe(role, target["model"], bool(text), latency, est_tokens,
                        "ok" if text else "empty")
        if not text:
            return None
        return {"text": text, "model": target["model"], "latency_ms": round(latency, 0)}
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        latency = (time.time() - t0) * 1000.0
        _record(target["model"], False, latency)
        _log_usage_safe(role, target["model"], False, latency, est_tokens, "error", str(exc)[:120])
        logger.warning("agent_llm role=%s 调用失败（降级模板）: %s", role, exc)
        return None


def _log_usage_safe(role: str, model: str, ok: bool, latency_ms: float,
                    est_tokens: int, outcome: str, note: str = "") -> None:
    try:
        from core.agent import governance
        governance.log_usage(role, model, ok, latency_ms, est_tokens, outcome, note)
    except Exception:
        pass


def stats_snapshot() -> Dict[str, Any]:
    with _LOCK:
        snap = json.loads(json.dumps(_STATS))
    snap["avg_latency_ms"] = round(snap["latency_ms_sum"] / max(snap["calls"], 1), 1)
    return snap


def role_available(role: str) -> bool:
    return _resolve_role(role) is not None
