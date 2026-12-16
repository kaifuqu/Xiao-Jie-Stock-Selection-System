# -*- coding: utf-8 -*-
"""core.agent.model_panel — 多模型共识面板（3 家顶尖模型表决 → 达标才模拟买入）

流程：
    对一只票，向 3 家不同厂商的强模型分别发起独立裁决（要求返回结构化 JSON）：
        {"action":"buy|watch|avoid","position_pct":0-100,"confidence":0-100,"reason":"..."}
    → 统计"同意小仓位买入"的家数（action=buy 且 position_pct<=small_max）
    → ≥ min_buy_votes 家同意 → 记为一次"模拟买入"（纸面账本，advisory）

要点（结合本机实测）：
- 本机 vibe 端点**只有 stream=True 才真推理**（非流式回占位 "hi"），故这里强制流式 SSE 解析；
- 解析失败/超时/占位一律视为"弃权"（保守，不参与买入票数）；
- LLM 不可用则整面板返回 no_buy（绝不盲目买入）；
- 只写 data/runtime/agent/panel_paper.jsonl，绝不写主库、绝不真实下单（ADR-20）。

可注入 caller(model)->{ok,text,model,error} 便于离线测试。
配置（可选，优先 config.yaml 的 model_panel 段，其次环境变量）：
    model_panel:
      base_url: http://127.0.0.1:9182/v1/chat/completions
      api_key: local
      models: [claude-opus-5-5-xhigh, gpt-6.2-sol, gemini-4-neon]
      min_buy_votes: 2
      small_max: 40          # 小仓位上限（%）
      timeout_seconds: 90
  环境变量：MODEL_PANEL_BASE_URL / MODEL_PANEL_API_KEY / MODEL_PANEL_MODELS / MODEL_PANEL_MIN_BUY /
            MODEL_PANEL_SMALL_MAX / MODEL_PANEL_TIMEOUT
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
PANEL_PAPER_PATH = os.path.join(AGENT_DIR, "panel_paper.jsonl")
PANEL_EVAL_PATH = os.path.join(AGENT_DIR, "panel_paper_eval.jsonl")

DEFAULT_MODELS = ["claude-opus-5-5-xhigh", "gpt-6.2-sol", "gemini-4-neon"]
DEFAULT_SMALL_MAX = 40
DEFAULT_MIN_BUY_VOTES = 2
DEFAULT_TIMEOUT = 90.0
DEFAULT_MAX_CANDIDATES = 5
# 观察提权门槛（仅给建议，绝不自动改权重）
MIN_OBS_N = 30
OBS_WIN_RATE = 55.0

RESULTS_DIR = os.path.join(AGENT_DIR, "panel_results")          # 当日面板结果缓存
RESULTS_LATEST = os.path.join(AGENT_DIR, "panel_results_latest.json")
PAPER_QUEUE_PATH = os.path.join(AGENT_DIR, "panel_paper_queue.jsonl")  # 交接给纸盘（daemon 消费）
OBSERVATION_PATH = os.path.join(AGENT_DIR, "panel_observation.json")

_SYSTEM_PROMPT = (
    "你是顶级交易大师。对给定股票给出独立判断，只返回一个JSON对象："
    "{\"action\":\"buy|watch|avoid\",\"position_pct\":0-100,\"confidence\":0-100,\"reason\":\"20字内理由\"}。"
    "若认为可小仓位参与，用 action=buy 且 position_pct 给一个较小的值；不确定/风险大用 watch/avoid。"
    "不得编造给定数据里没有的信息。"
)

_ACTION_SYNONYMS = {
    "buy": "buy", "买入": "buy", "买": "buy", "建仓": "buy", "可以买": "buy", "小仓位买入": "buy",
    "watch": "watch", "观望": "watch", "观察": "watch", "等": "watch", "中性": "watch",
    "avoid": "avoid", "放弃": "avoid", "回避": "avoid", "不买": "avoid", "不建议": "avoid",
}


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


# ---------- 配置 ----------

def _truthy_env(name: str) -> bool:
    return str(os.environ.get(name, "")).strip().lower() in ("1", "true", "yes", "on")


def _panel_config() -> Dict[str, Any]:
    cfg: Dict[str, Any] = {}
    try:
        import yaml
        with open(os.path.join(_ROOT, "config.yaml"), encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        section = data.get("model_panel") or {}
        if isinstance(section, dict):
            cfg = section
    except Exception:
        cfg = {}

    base = os.environ.get("MODEL_PANEL_BASE_URL", "").strip() or str(cfg.get("base_url") or "").strip()
    api = os.environ.get("MODEL_PANEL_API_KEY", "").strip() or str(cfg.get("api_key") or "").strip()
    models_env = os.environ.get("MODEL_PANEL_MODELS", "").strip()
    if models_env:
        models = [m.strip() for m in models_env.split(",") if m.strip()]
    elif isinstance(cfg.get("models"), list) and cfg.get("models"):
        models = [str(m).strip() for m in cfg["models"] if str(m).strip()]
    else:
        models = list(DEFAULT_MODELS)
    try:
        min_votes = int(os.environ.get("MODEL_PANEL_MIN_BUY", cfg.get("min_buy_votes", DEFAULT_MIN_BUY_VOTES)))
    except (TypeError, ValueError):
        min_votes = DEFAULT_MIN_BUY_VOTES
    try:
        small_max = int(os.environ.get("MODEL_PANEL_SMALL_MAX", cfg.get("small_max", DEFAULT_SMALL_MAX)))
    except (TypeError, ValueError):
        small_max = DEFAULT_SMALL_MAX
    try:
        timeout = float(os.environ.get("MODEL_PANEL_TIMEOUT", cfg.get("timeout_seconds", DEFAULT_TIMEOUT)))
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    try:
        max_cands = int(os.environ.get("MODEL_PANEL_MAX_CANDIDATES",
                                       cfg.get("max_candidates", DEFAULT_MAX_CANDIDATES)))
    except (TypeError, ValueError):
        max_cands = DEFAULT_MAX_CANDIDATES
    env_enabled = str(os.environ.get("MODEL_PANEL_ENABLED", "")).strip().lower() in ("1", "true", "yes", "on")
    enabled = env_enabled or bool(cfg.get("enabled"))
    return {
        "enabled": enabled,
        "base_url": base or "http://127.0.0.1:9182/v1/chat/completions",
        "api_key": api or "local",
        "models": models,
        "min_buy_votes": max(1, min_votes),
        "small_max": max(1, min(100, small_max)),
        "max_candidates": max(1, min(64, max_cands)),
        "timeout_seconds": max(5.0, min(240.0, timeout)),
    }


# ---------- 单模型流式调用 ----------

def query_model_stream(model: str, prompt: str, *, base_url: str, api_key: str,
                       timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """强制流式调用单个模型，累计 SSE 增量内容。返回 {model, ok, text, error}。"""
    try:
        import requests
    except ImportError:
        return {"model": model, "ok": False, "text": "", "error": "requests 未安装"}
    payload = {
        "model": model,
        "max_tokens": 512,
        "stream": True,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    headers = {"Authorization": f"Bearer {api_key or 'local'}", "Content-Type": "application/json; charset=utf-8"}
    try:
        resp = requests.post(base_url, json=payload, headers=headers, timeout=(8, timeout), stream=True)
    except Exception as e:  # noqa: BLE001
        return {"model": model, "ok": False, "text": "", "error": f"{type(e).__name__}: {str(e)[:80]}"}
    if not (200 <= int(getattr(resp, "status_code", 0)) < 300):
        return {"model": model, "ok": False, "text": "", "error": f"HTTP {getattr(resp, 'status_code', '?')}"}
    parts: List[str] = []
    try:
        for raw in resp.iter_lines():
            if not raw:
                continue
            line = raw.decode("utf-8", "ignore").strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if line == "[DONE]":
                break
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                continue
            ch = obj.get("choices") or []
            if ch:
                delta = ch[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    parts.append(str(piece))
    except Exception:  # noqa: BLE001 - 读取中断保留已收内容
        pass
    text = "".join(parts).strip()
    return {"model": model, "ok": bool(text), "text": text, "error": "" if text else "empty"}


# ---------- 解析裁决 ----------

def _to_num(v) -> Optional[float]:
    if v is None:
        return None
    try:
        if isinstance(v, str):
            v = v.replace("%", "").strip()
        return float(v)
    except (TypeError, ValueError):
        return None


def _norm_action(v) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    if s.lower() in ("buy", "watch", "avoid"):
        return s.lower()
    for k, a in _ACTION_SYNONYMS.items():
        if k in s:
            return a
    return None


def _build_user_prompt(case: Dict[str, Any]) -> str:
    code = case.get("code")
    name = case.get("name")
    parts = [f"股票：{name or ''}({code or ''})"]
    if case.get("pool"):
        parts.append(f"池：{case.get('pool')}")
    if case.get("strategy"):
        parts.append(f"战法：{case.get('strategy')}")
    for k, label in (("score", "综合分"), ("pct_chg", "涨幅%"), ("price", "现价"),
                     ("volume_ratio", "量比"), ("mainline_score", "主线分")):
        v = case.get(k)
        if v is not None:
            parts.append(f"{label}={v}")
    parts.append("请按系统要求只返回JSON裁决。")
    return "；".join(parts)


def parse_verdict(text: str, model: str = "") -> Dict[str, Any]:
    """把模型输出解析成裁决 dict。先抽 JSON；抽不到用关键词兜底；都失败按弃权 watch。"""
    obj = None
    try:
        from core.agent.deliberation import _extract_json
        obj = _extract_json(text or "")
    except Exception:
        obj = None
    action = None
    pos = None
    conf = None
    reason = ""
    if isinstance(obj, dict):
        action = _norm_action(obj.get("action"))
        pos = _to_num(obj.get("position_pct") if obj.get("position_pct") is not None else obj.get("position"))
        conf = _to_num(obj.get("confidence"))
        reason = str(obj.get("reason") or obj.get("verdict_reason") or "")[:120]
    if action is None and text:
        t = text
        if any(k in t for k in ("放弃", "回避", "不建议", "avoid", "不买", "别买")):
            action = "avoid"
        elif any(k in t for k in ("观望", "观察", "watch", "再等", "等待")):
            action = "watch"
        elif any(k in t for k in ("买入", "可以买", "建仓", "buy", "小仓")):
            action = "buy"
        m = re.search(r"(\d{1,3})\s*%", t)
        if m and pos is None:
            pos = float(m.group(1))
    return {
        "model": model,
        "ok": bool(text),
        "action": action or "watch",
        "position_pct": pos,
        "confidence": conf,
        "reason": reason,
    }


# ---------- 面板表决 ----------

def _safe_call(caller: Callable, model: str) -> Dict[str, Any]:
    try:
        r = caller(model)
        return r if isinstance(r, dict) else {"model": model, "ok": False, "text": "", "error": "bad return"}
    except Exception as e:  # noqa: BLE001
        return {"model": model, "ok": False, "text": "", "error": f"{type(e).__name__}: {str(e)[:80]}"}


def panel_decision(case: Dict[str, Any], *, caller: Callable = None, models: List[str] = None,
                   min_buy_votes: int = None, small_max: int = None, parallel: bool = True) -> Dict[str, Any]:
    """3 家模型独立表决 → 多数票小仓位买入决策。

    返回 {code,name,decision(buy/no_buy),approvals,min_buy_votes,small_max,position_pct,
          models,votes[]}。
    """
    cfg = _panel_config()
    models = list(models or cfg["models"])
    mbv = cfg["min_buy_votes"] if min_buy_votes is None else int(min_buy_votes)
    sm = cfg["small_max"] if small_max is None else int(small_max)
    prompt = _build_user_prompt(case if isinstance(case, dict) else {})

    if caller is None:
        caller = lambda m: query_model_stream(m, prompt, base_url=cfg["base_url"],
                                              api_key=cfg["api_key"], timeout=cfg["timeout_seconds"])

    raw = []
    if parallel and len(models) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(models)) as ex:
            futures = [ex.submit(_safe_call, caller, m) for m in models]
            raw = [f.result() for f in futures]
    else:
        raw = [_safe_call(caller, m) for m in models]

    verdicts = []
    for r in raw:
        v = parse_verdict((r or {}).get("text") or "", (r or {}).get("model") or "")
        v["ok"] = bool((r or {}).get("ok")) and v.get("ok")
        if not v["ok"]:
            v["action"] = "watch"
            v["position_pct"] = 0
            v["error"] = (r or {}).get("error")
        verdicts.append(v)

    approvals = [v for v in verdicts
                 if v["ok"] and v["action"] == "buy"
                 and (v["position_pct"] is not None) and v["position_pct"] <= sm]

    decision = "buy" if len(approvals) >= mbv else "no_buy"
    sim_pos = 0
    if decision == "buy":
        ps = [float(v["position_pct"]) for v in approvals]
        sim_pos = int(round(min(ps)))  # 保守：取同意者里最小的仓位
        sim_pos = max(5, min(sm, sim_pos))
    return {
        "code": (case or {}).get("code"),
        "name": (case or {}).get("name"),
        "decision": decision,
        "approvals": len(approvals),
        "min_buy_votes": mbv,
        "small_max": sm,
        "position_pct": sim_pos,
        "models": models,
        "votes": verdicts,
        "ts": _now(),
    }


# ---------- 模拟买入（纸面账本） ----------

def _entry_price(case: Dict[str, Any]) -> Optional[float]:
    for k in ("price", "现价", "entry_price"):
        if case.get(k) is not None:
            v = _to_num(case.get(k))
            if v is not None:
                return v
    return None


def simulate_panel_buy(case: Dict[str, Any], panel: Dict[str, Any], *, write: bool = True) -> Dict[str, Any]:
    """面板达 buy 时记一次模拟买入。返回 {ok, row} 或 {ok:False, reason}。"""
    if not isinstance(panel, dict) or panel.get("decision") != "buy":
        return {"ok": False, "reason": "共识未达买入阈值，不模拟买入"}
    row = {
        "ts": _now(),
        "kind": "panel_sim_buy",
        "code": (case or {}).get("code"),
        "name": (case or {}).get("name"),
        "pool": (case or {}).get("pool"),
        "strategy": (case or {}).get("strategy"),
        "entry_price": _entry_price(case or {}),
        "position_pct": panel.get("position_pct"),
        "approvals": panel.get("approvals"),
        "min_buy_votes": panel.get("min_buy_votes"),
        "votes": [{k: v.get(k) for k in ("model", "action", "position_pct", "confidence", "ok")}
                  for v in (panel.get("votes") or [])],
    }
    if write:
        try:
            os.makedirs(AGENT_DIR, exist_ok=True)
            with open(PANEL_PAPER_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
    return {"ok": True, "row": row}


def run_for_candidates(candidates: List[Dict[str, Any]], *, caller: Callable = None,
                       models: List[str] = None, write: bool = True,
                       date_str: str = None, save_cache: bool = False) -> Dict[str, Any]:
    """对一组候选逐只跑面板；达 buy 即模拟买入。返回汇总；save_cache=True 时落当日结果缓存。"""
    decisions = []
    buy_count = 0
    results = {}
    d8 = date_str or _today_compact()
    for case in (candidates or []):
        if not isinstance(case, dict):
            continue
        p = panel_decision(case, caller=caller, models=models)
        rec = {"code": p.get("code"), "name": p.get("name"), "decision": p.get("decision"),
               "approvals": p.get("approvals"), "position_pct": p.get("position_pct"),
               "min_buy_votes": p.get("min_buy_votes"), "votes": p.get("votes") or []}
        results[str(p.get("code") or "")] = rec
        if p.get("decision") == "buy":
            buy_count += 1
            sim = simulate_panel_buy(case, p, write=write)
            rec["simulated"] = bool(sim.get("ok"))
            rec["entry_price"] = (sim.get("row") or {}).get("entry_price") if sim.get("ok") else None
        decisions.append({k: rec.get(k) for k in ("code", "name", "decision", "approvals",
                                                   "position_pct", "simulated", "entry_price")})
    summary = {"date": d8, "n": len(decisions), "buy_count": buy_count, "decisions": decisions}
    if save_cache:
        save_results(d8, results)
        summary["cache_path"] = _results_path(d8)
    return summary


# ---------- 开关 / 当日结果缓存 / advisory 文案 ----------

def _today_compact() -> str:
    return datetime.now(BJ_TZ).strftime("%Y%m%d")


def is_enabled() -> bool:
    """面板总开关：环境变量 MODEL_PANEL_ENABLED 或 config.yaml model_panel.enabled。"""
    try:
        return bool(_panel_config().get("enabled"))
    except Exception:
        return False


def _results_path(d8: str) -> str:
    return os.path.join(RESULTS_DIR, f"panel_results_{d8}.json")


def save_results(d8: str, results: Dict[str, Any]) -> str:
    """写当日面板结果缓存（每只票一条），并刷新 latest 快照。ADR-20：只写 agent 目录。"""
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = _results_path(d8)
    payload = {"date": d8, "saved_at": _now(), "results": results}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str, indent=1)
        tmp = RESULTS_LATEST + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, default=str)
        os.replace(tmp, RESULTS_LATEST)
    except Exception:
        pass
    return path


def load_results(d8: str = None) -> Dict[str, Any]:
    """读当日（或最新）面板结果缓存，返回 {date, saved_at, results}。"""
    if d8:
        path = _results_path(d8)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f) or {}
            except Exception:
                return {}
    if os.path.exists(RESULTS_LATEST):
        try:
            with open(RESULTS_LATEST, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            return {}
    return {}


def load_panel_paper() -> List[dict]:
    if not os.path.exists(PANEL_PAPER_PATH):
        return []
    out = []
    try:
        with open(PANEL_PAPER_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
    except OSError:
        return []
    return out


def evaluate_panel_paper(price_source: Callable = None, *, write: bool = True) -> Dict[str, Any]:
    """对纸面买入算前瞻表现（T+1/T+3/T+5），汇总胜率/均收益。价格源默认只读快照。"""
    from core.agent import outcome as outcome_mod
    ps = price_source if price_source is not None else outcome_mod.snapshot_price_source
    rows = load_panel_paper()
    evals = []
    for r in rows:
        code = str(r.get("code") or "")
        entry_date = str(r.get("ts") or "")[:10]
        closes = []
        try:
            closes = ps(code, entry_date, len(outcome_mod.HORIZONS) + 2) or []
        except Exception:
            closes = []
        fwd = outcome_mod.compute_forward_returns(closes)
        evals.append({
            "code": code, "name": r.get("name"), "entry_ts": r.get("ts"),
            "entry_price": r.get("entry_price"), "position_pct": r.get("position_pct"),
            "forward_returns": fwd,
        })
    rets = [e["forward_returns"].get(3) for e in evals if e["forward_returns"].get(3) is not None]
    win = sum(1 for x in rets if x > 0)
    summary = {
        "n": len(evals),
        "evaluated": len(rets),
        "win_rate_pct": round(win / len(rets) * 100, 1) if rets else None,
        "avg_ret_pct_t3": round(sum(rets) / len(rets), 2) if rets else None,
        "rows": evals,
    }
    if write and evals:
        try:
            os.makedirs(AGENT_DIR, exist_ok=True)
            with open(PANEL_EVAL_PATH, "a", encoding="utf-8") as f:
                for e in evals:
                    f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
    return summary


def _result_for_code(code: str, d8: str = None) -> Dict[str, Any]:
    payload = load_results(d8)
    results = payload.get("results") if isinstance(payload, dict) else {}
    if not isinstance(results, dict):
        return {}
    return results.get(str(code)) or {}


def advisory_line_for(code: str, d8: str = None) -> str:
    """生成一条给推送/卡片用的 advisory 文案（无结果返回空串）。"""
    r = _result_for_code(code, d8)
    if not r:
        return ""
    decision = r.get("decision")
    approvals = r.get("approvals")
    mbv = r.get("min_buy_votes") or 0
    pos = r.get("position_pct")
    votes = r.get("votes") or []
    total = len(votes) or (r.get("approvals") or 0)
    if decision == "buy":
        tail = f" 小仓位(约{pos}%)" if pos else ""
        return f"多模型共识(advisory)：{approvals}/{mbv} 同意{tail}"
    return f"多模型共识(advisory)：{approvals or 0}/{mbv} 未达买入阈值（观望）"


def panel_digest_md(d8: str = None) -> str:
    """生成面板共识摘要 markdown（供推送/晨报）。无结果显示占位。"""
    payload = load_results(d8)
    results = payload.get("results") if isinstance(payload, dict) else {}
    if not isinstance(results, dict) or not results:
        return "🤝 **【多模型共识面板】** 今日暂无面板结果（面板未运行或数据不足）。\n"
    dstr = payload.get("date") or d8 or ""
    lines = [f"🤝 **【多模型共识面板·advisory】** {dstr}",
             "> 3 家顶尖模型独立表决；≥2 家判定『小仓位买入』才模拟买入。仅研究，非交易指令。", ""]
    for code, r in results.items():
        if not isinstance(r, dict):
            continue
        name = r.get("name") or code
        dec = "✅ 共识买入" if r.get("decision") == "buy" else "○ 未达共识(观望)"
        pos = f"（约{r.get('position_pct')}%）" if r.get("decision") == "buy" and r.get("position_pct") else ""
        n_appr = r.get("approvals")
        n_total = len(r.get("votes") or []) or n_appr
        lines.append(f"- {name}({code})：{dec}{pos}  [{n_appr}/{n_total}]")
    lines.append("")
    lines.append("> 多模型结果仅供研究参考，不构成投资建议；最终决策需人工复核。")
    return "\n".join(lines) + "\n"


# ---------- 纸盘交接队列（agent 写，daemon 消费；ADR-20 不写主库） ----------

def enqueue_paper_buy(case: Dict[str, Any], panel: Dict[str, Any], d8: str = None) -> bool:
    """把达共识的面板买入写成『纸盘交接行』（agent 目录），由主进程消费后进模拟盘。

    行字段对齐模拟盘信号行（代码/名称/现价/综合分/战法/建议仓位/执行层级/pool_tier），
    以便 daemon 侧 on_signals 复用同一套风控/出场/净值跟踪。按 (日期, 代码) 幂等。
    """
    if not isinstance(panel, dict) or panel.get("decision") != "buy":
        return False
    d8 = d8 or _today_compact()
    code = str((case or {}).get("code") or panel.get("code") or "")
    if not code:
        return False
    # 幂等：同日期同代码已入队则跳过
    try:
        if os.path.exists(PAPER_QUEUE_PATH):
            with open(PAPER_QUEUE_PATH, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                        if str(row.get("trade_date")) == d8 and str(row.get("代码")) == code:
                            return False
                    except ValueError:
                        continue
    except OSError:
        pass
    price = _entry_price(case or {}) or 0.0
    pos = panel.get("position_pct") or 0
    row = {
        "trade_date": d8,
        "ts": _now(),
        "代码": code,
        "名称": (case or {}).get("name") or panel.get("name") or code,
        "现价": price,
        "综合分": (case or {}).get("score"),
        "战法": "多模型共识面板(advisory)",
        "建议仓位": f"{pos}%" if pos else "",
        "执行层级": "A",
        "pool_tier": "main",
        "panel_decision": panel.get("decision"),
        "panel_approvals": panel.get("approvals"),
        "panel_min_buy_votes": panel.get("min_buy_votes"),
        "panel_position_pct": pos,
    }
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(PAPER_QUEUE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception:
        return False


def load_paper_queue() -> List[dict]:
    if not os.path.exists(PAPER_QUEUE_PATH):
        return []
    out = []
    try:
        with open(PAPER_QUEUE_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
    except OSError:
        return []
    return out


def consume_paper_queue() -> List[dict]:
    """清空并返回交接队列（由 daemon 持有主库写连接时调用）。"""
    rows = load_paper_queue()
    try:
        if os.path.exists(PAPER_QUEUE_PATH):
            os.remove(PAPER_QUEUE_PATH)
    except OSError:
        pass
    return rows


# ---------- 观察命中率（不改权重，只给建议） ----------

def record_observation(summary: Dict[str, Any], d8: str = None) -> Dict[str, Any]:
    """记录面板纸面的命中率观察（累积），给出是否『可考虑提权』的 advisory 判断。

    门槛：评估样本 ≥ MIN_OBS_N 且 T+3 胜率 ≥ OBS_WIN_RATE 才建议提权重；
    否则一律建议『继续观察』。此函数不改任何权重（权重变更需人工）。
    """
    d8 = d8 or _today_compact()
    n = int(summary.get("n") or 0)
    evaluated = int(summary.get("evaluated") or 0)
    win_rate = summary.get("win_rate_pct")
    avg_ret = summary.get("avg_ret_pct_t3")
    status, advice = "observing", "样本不足，继续观察（不改权重）"
    if evaluated >= MIN_OBS_N and win_rate is not None:
        if win_rate >= OBS_WIN_RATE and (avg_ret or 0) > 0:
            status = "candidate_for_weight_up"
            advice = f"样本{evaluated}、胜率{win_rate}%、T+3均{avg_ret}%，可考虑在人工复核后小幅提权（未自动变更）"
        else:
            status = "below_threshold"
            advice = f"样本{evaluated}、胜率{win_rate}%、T+3均{avg_ret}%，未达提权门槛，维持观察/维持低权重"
    obs = {
        "updated_at": _now(),
        "date": d8,
        "n_paper_buys": n,
        "evaluated": evaluated,
        "win_rate_pct": win_rate,
        "avg_ret_pct_t3": avg_ret,
        "status": status,
        "advice": advice,
    }
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(OBSERVATION_PATH, "w", encoding="utf-8") as f:
            json.dump(obs, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return obs


def load_observation() -> Dict[str, Any]:
    if not os.path.exists(OBSERVATION_PATH):
        return {}
    try:
        with open(OBSERVATION_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


__all__ = [
    "PANEL_PAPER_PATH", "PANEL_EVAL_PATH", "DEFAULT_MODELS",
    "PAPER_QUEUE_PATH", "OBSERVATION_PATH",
    "query_model_stream", "parse_verdict", "panel_decision",
    "simulate_panel_buy", "run_for_candidates",
    "load_panel_paper", "evaluate_panel_paper",
    "is_enabled", "save_results", "load_results", "advisory_line_for",
    "panel_digest_md", "enqueue_paper_buy", "load_paper_queue",
    "consume_paper_queue", "record_observation", "load_observation",
]
