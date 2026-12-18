# -*- coding: utf-8 -*-
"""tools/replay_entry_timing.py — 入场时序对照实验（E 系列 · 只读重放）

问题（ADR-19 已定位）：出场参数空间已封存（改出场救不了），病灶在「追涨入场」。
本工具用同一套出场规则（ATR 阶梯 v3，与引擎同源）+ 同一套成本口径，只换「买入时点」：

  A 现口径        = push_price（信号时刻价，P3/P4 引擎实际口径，偏乐观）
  B 次日开盘      = next_open（buy_delay=1，门禁主口径）
  C 延迟入场代理  = 次日收盘（next_close）。本地无分钟线，无法还原 09:45 精确价，
                    用「次日收盘」作为「放弃开盘 15 分钟抢价」的日线代理（诚实披露）
  D 回踩限价单    = pullback_next：次日挂 limit = push_price × (1 - pullback_pct%)，
                    触及则成交（跳空低开按开盘价），未触及 → no_fill（空仓，单列成交率）

口径纪律：
  · 每个臂都跑「乐观（基准滑点）」与「悲观（+0.49pp/边，与 T1 重放同口径）」两档；
  · 配对比较按 (ts_code, signal_date) 取交集，只比共同成交的样本；
  · 预注册判据（跑数前冻结在报告页眉）：悲观期望 ≥ +0.15%/笔 且 PF ≥ 1.2 且
    独立信号日 ≥ 60 → 该臂「可转 enforce 候选」；否则仅 provisional。
  · 本工具只读、只写 docs/ 与 data/runtime/state/，不碰主库、不碰实盘。

用法：
  python tools/replay_entry_timing.py [--db live_panel/cache/live.duckdb] [--pullback-pct 1.0]
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb

sys.path.insert(0, r"D:\xiaojie")

from core.stop_rule_backtest import (  # noqa: E402
    StopRuleConfig,
    _load_bars,
    exit_cfg_kwargs_from_paper,
    load_signal_entries,
    simulate_one,
)

ROOT = Path(r"D:\xiaojie")
DOCS = ROOT / "docs"
STATE = ROOT / "data" / "runtime" / "state"
PESS_ADD = 0.49       # pp/边，与 T1 重放同口径（EXP_U9 实测）
MIN_DAYS = 60         # 预注册：独立信号日门槛（与 U18 判卷一致）
GATE_AVG_PCT = 0.15   # 预注册：悲观期望下限 %/笔
GATE_PF = 1.2         # 预注册：悲观 PF 下限


def _base_cfg() -> StopRuleConfig:
    """与模拟盘同源的出场/费用配置（唯一真值：paper_trading 配置 + exit_cfg_kwargs_from_paper）。"""
    from core.paper_trading.config import load_config

    pc = load_config()
    return StopRuleConfig(
        take_profit_pct=pc.take_profit_pct,
        stop_loss_pct=pc.stop_loss_pct,
        day_drop_exit_pct=float(getattr(pc, "day_drop_exit_pct", -3.0)),
        day_rise_exit_pct=float(getattr(pc, "day_rise_exit_pct", 6.0)),
        max_hold_days=int(getattr(pc, "max_hold_days", 0)),
        slippage_pct=pc.slippage_pct,
        commission_rate=pc.commission_rate,
        commission_min=pc.commission_min,
        stamp_tax_rate=pc.stamp_tax_rate,
        transfer_fee_rate=pc.transfer_fee_rate,
        **exit_cfg_kwargs_from_paper(pc),
    )


def _override(cfg: StopRuleConfig, **ov: Any) -> StopRuleConfig:
    from dataclasses import replace

    return replace(cfg, **ov)


def _fingerprint(con: Any, db: str) -> List[str]:
    try:
        sl = con.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
        dd = con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0]
        h = hashlib.sha256()
        with open(db, "rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        return [f"> 快照指纹：sha256={h.hexdigest()}｜signal_log {sl} 行｜daily_data {dd} 行｜库={Path(db).name}"]
    except Exception:  # noqa: BLE001
        return [f"> 快照指纹：{Path(db).name}（统计失败）"]


def _run_arm(cfg: StopRuleConfig, entries: List[Dict[str, Any]], bars: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    """跑一个臂：返回逐笔结果（ok / no_fill / pending）。"""
    out: Dict[str, Any] = {"ok": [], "no_fill": 0, "pending": 0}
    for e in entries:
        b = bars.get(e["ts_code"]) or []
        if not b:
            out["pending"] += 1
            continue
        tr = simulate_one(e, b, cfg)
        if tr.status == "ok":
            out["ok"].append({
                "ts_code": tr.ts_code, "signal_date": tr.signal_date,
                "entry_date": tr.entry_date, "exit_date": tr.exit_date,
                "exit_reason": tr.exit_reason, "holding_days": tr.holding_days,
                "net_pnl_pct": tr.net_pnl_pct,
            })
        elif tr.status == "no_fill":
            out["no_fill"] += 1
        else:
            out["pending"] += 1
    return out


def _metrics(ok: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(ok)
    if n == 0:
        return {"n": 0}
    pcts = [t["net_pnl_pct"] for t in ok]
    wins = sum(p for p in pcts if p > 0)
    losses = -sum(p for p in pcts if p < 0)
    pf = (wins / losses) if losses > 0 else None
    cum, peak, mdd = 0.0, 0.0, 0.0
    for p in pcts:
        cum += p
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    holds = [t["holding_days"] for t in ok]
    return {
        "n": n,
        "independent_days": len({t["signal_date"] for t in ok}),
        "win_rate": round(sum(1 for p in pcts if p > 0) / n * 100, 1),
        "pf": round(pf, 3) if pf is not None else None,
        "avg_net_pct": round(sum(pcts) / n, 3),
        "sum_net_pct": round(sum(pcts), 1),
        "curve_trough_pct": round(mdd, 1),
        "avg_holding_days": round(sum(holds) / n, 1),
    }


def _paired(a_ok: List[Dict[str, Any]], b_ok: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按 (ts_code, signal_date) 交集配对，返回配对均值与差（b − a）。"""
    am = {(t["ts_code"], t["signal_date"]): t["net_pnl_pct"] for t in a_ok}
    bm = {(t["ts_code"], t["signal_date"]): t["net_pnl_pct"] for t in b_ok}
    keys = sorted(set(am) & set(bm))
    if not keys:
        return {"n_pair": 0}
    av = sum(am[k] for k in keys) / len(keys)
    bv = sum(bm[k] for k in keys) / len(keys)
    return {"n_pair": len(keys), "a_avg": round(av, 3), "b_avg": round(bv, 3), "delta_pct": round(bv - av, 3)}


def run(db: str, pullback_pct: float) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    fp = _fingerprint(con, db)
    entries, since = load_signal_entries(con, lookback_days=3650)
    codes = sorted({e["ts_code"] for e in entries if e["ts_code"]})
    bars = _load_bars(con, codes, since)

    base = _override(_base_cfg(), exit_mode="atr")
    arms = {
        "A_信号价(现口径)": _override(base, entry_mode="push_price"),
        "B_次日开盘": _override(base, entry_mode="next_open"),
        f"C_次日收盘(延迟代理)": _override(base, entry_mode="next_close"),
        f"D_回踩{pullback_pct:g}%限价": _override(base, entry_mode="pullback_next", pullback_pct=pullback_pct),
    }

    results: Dict[str, Any] = {}
    for name, cfg in arms.items():
        opt = _run_arm(cfg, entries, bars)
        pess = _run_arm(_override(cfg, slippage_pct=cfg.slippage_pct + PESS_ADD), entries, bars)
        m_opt = _metrics(opt["ok"])
        m_pess = _metrics(pess["ok"])
        results[name] = {
            "optimistic": {**m_opt, "no_fill": opt["no_fill"], "pending": opt["pending"]},
            "pessimistic": {**m_pess, "no_fill": pess["no_fill"], "pending": pess["pending"]},
            "_ok_opt": opt["ok"],
            "_ok_pess": pess["ok"],
        }

    # 配对：各臂 vs B 次日开盘（乐观口径），共同成交样本
    b_ok = results["B_次日开盘"]["_ok_opt"]
    paired: Dict[str, Any] = {}
    for name, r in results.items():
        paired[name] = _paired(b_ok, r["_ok_opt"])

    # 判定（预注册）
    verdicts: Dict[str, str] = {}
    for name, r in results.items():
        mp = r["pessimistic"]
        if not mp.get("n"):
            verdicts[name] = "无样本"
            continue
        ok_avg = (mp.get("avg_net_pct") is not None and mp["avg_net_pct"] >= GATE_AVG_PCT)
        ok_pf = (mp.get("pf") and mp["pf"] >= GATE_PF)
        ok_days = mp.get("independent_days", 0) >= MIN_DAYS
        if ok_avg and ok_pf and ok_days:
            verdicts[name] = "可转 enforce 候选（达标）"
        elif ok_avg and ok_pf:
            verdicts[name] = f"方向为正但独立日不足（{mp.get('independent_days')}/{MIN_DAYS}）→ provisional"
        else:
            verdicts[name] = "未达标（继续观察/否决）"

    # 写报告
    lines = [
        "## 入场时序对照实验（E 系列 · 只读重放）", "",
        *fp,
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}｜信号样本 n={len(entries)}（lookback 3650 天）",
        "> 预注册判据（跑数前冻结）：**悲观期望 ≥ +0.15%/笔 且 PF ≥ 1.2 且 独立信号日 ≥ 60 → 该臂可转 enforce 候选**；否则 provisional。",
        "> 口径披露：①出场规则统一为 ATR 阶梯 v3（与引擎同源）；②悲观口径 = 基准滑点 + 0.49pp/边（与 T1 重放同口径）；"
        "③**本地无分钟线**，C 臂「延迟到 09:45」用「次日收盘价」做日线代理；④D 臂未触及限价 → no_fill（空仓，单列成交率）；"
        "⑤配对比较按 (ts_code, signal_date) 取交集，只比共同成交样本。",
        "",
        "### 总览（乐观口径 / 悲观口径）", "",
        "| 臂 | n | 独立日 | 胜率% | PF | 期望%/笔 | 悲观n | 悲观PF | 悲观期望%/笔 | Σ净收益%（乐观） | 均持仓日 | no_fill | 判定 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, r in results.items():
        mo, mp = r["optimistic"], r["pessimistic"]
        lines.append(
            f"| {name} | {mo.get('n', 0)} | {mo.get('independent_days', 0)} | {mo.get('win_rate', 0)} | "
            f"{mo.get('pf')} | {mo.get('avg_net_pct')} | {mp.get('n', 0)} | {mp.get('pf')} | "
            f"{mp.get('avg_net_pct')} | {mo.get('sum_net_pct')} | {mo.get('avg_holding_days')} | "
            f"{r['optimistic'].get('no_fill', 0)} | {verdicts[name]} |"
        )
    lines += [
        "",
        "### 配对比较（vs B_次日开盘 · 乐观口径 · 共同成交样本）", "",
        "| 臂 | 配对n | B(配对)% | 本臂(配对)% | Δ pp |", "| --- | --- | --- | --- | --- |",
    ]
    for name, p in paired.items():
        if p.get("n_pair"):
            lines.append(f"| {name} | {p['n_pair']} | {p['a_avg']} | {p['b_avg']} | {p['delta_pct']} |")
        else:
            lines.append(f"| {name} | 0 | — | — | — |")
    lines += [
        "",
        "### 判读（诚实条款）", "",
        "- 若某臂悲观期望明显更优 → 优先把「入场时点」做成 shadow 开关（先记账两周再 enforce，见白皮书影子五步法）；",
        "- 独立日 < 60 时任何结论只能是 provisional，不得据此改实盘规则；",
        "- D 臂的高收益若伴随低成交率，需要连同「空仓机会成本」一起看，不得只看成交样本的均值；",
        "- 本实验只改「何时买」，不改战法/评分/仓位/出场——任何改动都不进真钱（go_live_gate 仍为唯一放行门禁）。",
        "",
    ]
    report = DOCS / "REPLAY_ENTRY_TIMING.md"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 去内部字段后落 json
    clean = {name: {k: v for k, v in r.items() if not k.startswith("_")} for name, r in results.items()}
    out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db": db, "n_signals": len(entries), "pullback_pct": pullback_pct,
        "pess_add": PESS_ADD, "gate": {"avg_pct": GATE_AVG_PCT, "pf": GATE_PF, "min_days": MIN_DAYS},
        "arms": clean, "paired_vs_B": paired, "verdicts": verdicts,
    }
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "replay_entry_timing.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    con.close()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="")
    ap.add_argument("--pullback-pct", type=float, default=1.0)
    args = ap.parse_args()
    db = args.db
    if not db:
        cand = ROOT / "live_panel" / "cache" / "live.duckdb"
        if cand.exists():
            db = str(cand)
        else:
            snaps = sorted(glob.glob(str(ROOT / "_snapshots" / "db_snap_*.duckdb")))
            if not snaps:
                raise SystemExit("未找到可用快照库（live_panel/cache/live.duckdb 或 _snapshots/db_snap_*.duckdb）")
            db = snaps[-1]
    res = run(db, args.pullback_pct)
    print("ENTRY TIMING REPLAY DONE ->", str(DOCS / "REPLAY_ENTRY_TIMING.md"))
    for name, v in res["verdicts"].items():
        mp = res["arms"][name]["pessimistic"]
        print(f"  {name}: n={mp.get('n')} 悲观期望={mp.get('avg_net_pct')}% PF={mp.get('pf')} → {v}")


if __name__ == "__main__":
    main()
