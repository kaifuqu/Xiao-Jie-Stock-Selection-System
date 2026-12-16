# -*- coding: utf-8 -*-
"""core.agent.outcome — 结果回流台账 + 夜间反思（P0-2 闭环大脑）

职责：
- 对每条决策计算 T+1/T+3/T+5 前瞻收益，判定"决策对错"（buy 涨对 / avoid 跌对 / watch 横盘对）；
- 汇总成 outcome 台账 data/runtime/agent/outcomes.jsonl；
- 按 (strategy, regime, action) 聚合胜率/平均收益，产出反思报告 reports/reflection_YYYYMMDD.md。

红线（ADR-20）：只读快照库（价格源可注入），只写 data/runtime/agent/ 与 reports/，绝不写主库、绝不进下单判定。
"""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
REPORTS_DIR = os.path.join(AGENT_DIR, "reports")
OUTCOMES_PATH = os.path.join(AGENT_DIR, "outcomes.jsonl")

HORIZONS = (1, 3, 5)
# watch 的"对"定义：前瞻涨跌幅绝对值不超过该阈值（即判断"横盘/无机会"正确）
WATCH_QUIET_PCT = 3.0


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def compute_forward_returns(closes: list, horizons=HORIZONS) -> dict:
    """closes：从决策日开始的收盘价序列（closes[0]=决策日/次日基准）。返回 {h: 收益率%}。

    只对有数据的时点计算；数据不足的 horizon 不出现在结果里。
    """
    res = {}
    if not isinstance(closes, list) or not closes or not closes[0]:
        return res
    base = float(closes[0])
    if base <= 0:
        return res
    n = len(closes)
    for h in horizons:
        idx = int(h)
        if 0 <= idx < n and closes[idx] is not None:
            try:
                res[int(h)] = round((float(closes[idx]) / base - 1.0) * 100.0, 3)
            except (TypeError, ValueError):
                pass
    return res


def judge_outcome(action: str, forward_returns: dict, primary_horizon: int) -> dict:
    """按动作判定对错。返回 {hit: bool|None, ret_pct, horizon_used, reason}。"""
    action = str(action or "watch").lower()
    hz = int(primary_horizon)
    ret = forward_returns.get(hz)
    if ret is None:
        # 该时点缺数，退化到可用 horizon 里最大的
        avail = sorted(forward_returns.keys())
        if not avail:
            return {"hit": None, "ret_pct": None, "horizon_used": None, "reason": "无前瞻数据"}
        hz = avail[-1]
        ret = forward_returns[hz]
    if action == "buy":
        hit = ret > 0
        reason = "买入后上涨，判断正确" if hit else "买入后下跌，判断错误"
    elif action == "avoid":
        hit = ret <= 0
        reason = "回避后下跌/持平，判断正确" if hit else "回避后上涨，错过机会"
    else:  # watch
        hit = abs(ret) <= WATCH_QUIET_PCT
        reason = "横盘兑现，观察判断正确" if hit else "出现单边波动，观察偏保守"
    return {"hit": bool(hit), "ret_pct": ret, "horizon_used": hz, "reason": reason}


# ---------- 价格源 ----------

def snapshot_price_source(ts_code: str, after_date: str, lookahead: int = 6) -> list:
    """默认价格源：只读 live_panel 缓存快照库，取 ts_code 在 after_date 之后的前 lookahead 个交易日收盘价。

    返回 closes（closes[0] 为决策日/次日基准）。失败返回 []（调用方按无数据跳过）。
    """
    live = os.path.join(_ROOT, "live_panel", "cache", "live.duckdb")
    if not os.path.exists(live):
        return []
    try:
        import duckdb
        con = duckdb.connect(live, read_only=True)
    except Exception:
        return []
    try:
        rows = con.execute(
            "select trade_date, close from daily_data where ts_code = ? and trade_date >= ? "
            "order by trade_date asc limit ?",
            [ts_code, after_date, int(lookahead)],
        ).fetchall()
        return [r[1] for r in rows]
    except Exception:
        return []
    finally:
        try:
            con.close()
        except Exception:
            pass


# ---------- 台账 ----------

def _load_outcome_keys() -> set:
    """已评估过的 (code, ts) 集合，避免重复打分。"""
    keys = set()
    if not os.path.exists(OUTCOMES_PATH):
        return keys
    try:
        with open(OUTCOMES_PATH, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    keys.add((str(row.get("code")), str(row.get("decision_ts"))))
                except ValueError:
                    continue
    except OSError:
        pass
    return keys


def _append_outcome(row: dict) -> None:
    try:
        os.makedirs(AGENT_DIR, exist_ok=True)
        with open(OUTCOMES_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def eval_decision(decision: dict, price_source=snapshot_price_source) -> dict:
    """给定单条决策 + 价格源，返回 outcome 记录（不写盘）。"""
    code = str(decision.get("code") or "")
    ts = str(decision.get("ts") or "")
    after_date = ts[:10] or _bj_now().strftime("%Y-%m-%d")
    closes = []
    try:
        closes = price_source(code, after_date, len(HORIZONS) + 2) or []
    except Exception:
        closes = []
    fwd = compute_forward_returns(closes)
    judged = judge_outcome(decision.get("action"), fwd, decision.get("horizon_days") or 1)
    return {
        "code": code,
        "name": decision.get("name"),
        "decision_ts": ts,
        "pool": decision.get("pool"),
        "strategy": decision.get("strategy"),
        "regime": decision.get("regime"),
        "action": decision.get("action"),
        "confidence": decision.get("confidence"),
        "forward_returns": fwd,
        "hit": judged["hit"],
        "ret_pct": judged["ret_pct"],
        "horizon_used": judged["horizon_used"],
        "reason": judged["reason"],
        "evaluated_at": _bj_now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def reflect(decisions: list, price_source=snapshot_price_source, *, write: bool = True) -> dict:
    """批量评估未打分的决策并聚合，可选产出反思报告。返回聚合摘要 dict。"""
    evaluated_keys = _load_outcome_keys()
    new_rows = []
    for d in decisions or []:
        if not isinstance(d, dict):
            continue
        key = (str(d.get("code")), str(d.get("ts")))
        if key in evaluated_keys:
            continue
        row = eval_decision(d, price_source)
        if row["hit"] is None and not row.get("forward_returns"):
            continue  # 无前瞻数据，暂不打分
        evaluated_keys.add(key)
        new_rows.append(row)
        if write:
            _append_outcome(row)

    agg = _aggregate([_safe_json(r) for r in new_rows])
    summary = {"new_evaluated": len(new_rows), "aggregate": agg, "rows": new_rows}
    if write:
        summary["report_path"] = _write_reflection_report(agg, len(new_rows))
    return summary


def _safe_json(r):
    return r


def _aggregate(rows: list) -> dict:
    """按 (strategy, regime, action) 聚合胜率/平均收益。"""
    buckets = {}
    for r in rows:
        if r.get("hit") is None:
            continue
        k = (str(r.get("strategy") or "-"), str(r.get("regime") or "-"), str(r.get("action") or "-"))
        b = buckets.setdefault(k, {"n": 0, "hit": 0, "ret_sum": 0.0, "ret_n": 0})
        b["n"] += 1
        if r.get("hit"):
            b["hit"] += 1
        if r.get("ret_pct") is not None:
            b["ret_sum"] += float(r["ret_pct"])
            b["ret_n"] += 1
    out = {}
    for (strategy, regime, action), b in buckets.items():
        out[f"{strategy}|{regime}|{action}"] = {
            "n": b["n"],
            "win_rate_pct": round(b["hit"] / b["n"] * 100, 1) if b["n"] else None,
            "avg_ret_pct": round(b["ret_sum"] / b["ret_n"], 2) if b["ret_n"] else None,
        }
    return out


def _write_reflection_report(agg: dict, n_new: int) -> str:
    now = _bj_now()
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"reflection_{now.strftime('%Y%m%d')}.md")
    lines = [f"# 决策反思报告（{now.strftime('%Y-%m-%d %H:%M')}）", "",
             f"> 只读研究输出，非交易指令。本次新评估 {n_new} 条。", ""]
    if not agg:
        lines.append("（本次无可评估的决策，或数据不足）")
    else:
        lines.append("## 按 战法|regime|动作 的胜率与平均收益")
        lines.append("")
        lines.append("| 组合 | 样本 | 胜率% | 平均收益% |")
        lines.append("|---|---|---|---|")
        for k, v in sorted(agg.items(), key=lambda kv: -(kv[1]["n"] or 0)):
            lines.append(f"| {k} | {v['n']} | {v['win_rate_pct']} | {v['avg_ret_pct']} |")
        lines.append("")
        weak = [(k, v) for k, v in agg.items() if v["n"] >= 8 and (v["win_rate_pct"] or 0) < 45]
        if weak:
            lines.append("## 需要关注（样本≥8 且胜率<45%）")
            for k, v in weak:
                lines.append(f"- {k}：赢率 {v['win_rate_pct']}%，平均 {v['avg_ret_pct']}%")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


__all__ = [
    "HORIZONS", "OUTCOMES_PATH", "compute_forward_returns", "judge_outcome",
    "snapshot_price_source", "eval_decision", "reflect",
]
