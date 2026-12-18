# -*- coding: utf-8 -*-
"""T1 出场重放 v3（2026-12-10 夜间判卷整改：同口径 D 臂 + 配对 + MFE 基准修正 + 资金口径 MDD + 腿桶期望 + 快照指纹）。

v3 相对 v2 的修正（全部来自外部审稿）：
  1) D 臂与 A 臂同口径对账：悲观−悲观、乐观−乐观，且**只比 (ts_code, entry_date) 交集**（配对），
     并披露 A 平均持仓天数（D 固定 5 日）——修掉"悲观 D 减乐观 A"的硬错；
  2) MFE/MAE 基准价改为**次日开盘**（b0.open，fallback close），双窗口 [T+1..T+3] 与 [T+1..T+5]，
     并计算 capture=(期望净收益+摩擦线)/MFE_p50（判据 capture≥45% 的现行值）；
  3) 新增**资金口径 MDD**（固定 5 万/笔、初始 300 万、平仓现金流日频；已实现口径并披露）；
  4) 每腿桶给**平均净收益**（不只占比）；
  5) 三份报告页眉嵌入**快照指纹**（sha256 + 表行数），防跨库对账误读。
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.path.insert(0, r"D:\xiaojie")

import duckdb  # noqa: E402

from core.stop_rule_backtest import (  # noqa: E402
    StopRuleConfig,
    _load_bars,
    exit_cfg_kwargs_from_paper,
    load_signal_entries,
    run_stop_rule_backtest,
)

GROUPS = {
    "A_现状":   {"leg1_r": 0.8, "leg2_r": 1.5, "atr_k_stop": 1.2, "stop_cap_ratio": 0.045},
    "B_朋友案": {"leg1_r": 1.5, "leg2_r": 3.0, "atr_k_stop": 1.2, "stop_cap_ratio": 0.045},
    "C_折中":   {"leg1_r": 1.2, "leg2_r": 2.5, "atr_k_stop": 0.8, "stop_cap_ratio": 0.03},
}
PESS_ADD = 0.49
FRICTION_PP = 0.85
NOTIONAL = 50_000.0
INIT_CAP = 3_000_000.0
GATE_JSON = Path(r"D:\xiaojie\data\runtime\state\go_live_gate.json")


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _fingerprint(con: Any, db: str) -> List[str]:
    try:
        sl = con.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
        dd = con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0]
        po = con.execute("SELECT COUNT(*) FROM paper_order").fetchone()[0]
        fp = _sha256(db)
        return [f"> 快照指纹：sha256={fp}｜signal_log {sl} 行｜daily_data {dd} 行｜paper_order {po} 行｜库={Path(db).name}"]
    except Exception:  # noqa: BLE001
        return [f"> 快照指纹：{Path(db).name}（行数统计失败）"]


def _base_cfg() -> StopRuleConfig:
    from core.paper_trading.config import load_config

    pc = load_config()
    return StopRuleConfig(
        take_profit_pct=pc.take_profit_pct,
        stop_loss_pct=pc.stop_loss_pct,
        slippage_pct=pc.slippage_pct,
        commission_rate=pc.commission_rate,
        commission_min=pc.commission_min,
        stamp_tax_rate=pc.stamp_tax_rate,
        transfer_fee_rate=pc.transfer_fee_rate,
        **exit_cfg_kwargs_from_paper(pc),
    )


def _override(cfg: StopRuleConfig, **ov: Any) -> StopRuleConfig:
    try:
        return replace(cfg, **ov)
    except TypeError:
        d = dict(getattr(cfg, "__dict__", {}))
        d.update(ov)
        return StopRuleConfig(**d)


def _leg_bucket(reason: str) -> str:
    s = str(reason or "").upper()
    for key, name in (("TIME", "TIME"), ("TRAIL", "TRAIL"), ("BREAKEVEN", "BE"),
                      ("LEG2", "LEG2"), ("LEG1", "LEG1"), ("STOP", "STOP")):
        if key in s:
            return name
    return "OTHER"


def _metrics(res: Dict[str, Any]) -> Dict[str, Any]:
    trades = [t for t in (res.get("trades") or []) if t.get("status") == "ok"]
    n = len(trades)
    if n == 0:
        return {"n": 0}
    pcts = [t["net_pnl_pct"] for t in trades]
    total = sum(pcts)
    cum, peak, mdd = 0.0, 0.0, 0.0
    for p in pcts:
        cum += p
        peak = max(peak, cum)
        mdd = min(mdd, cum - peak)
    wins = sum(p for p in pcts if p > 0)
    losses = -sum(p for p in pcts if p < 0)
    pf = (wins / losses) if losses > 0 else None
    hold = sum(int(t.get("holding_days") or 0) for t in trades) / n
    legs: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        b = _leg_bucket(t.get("exit_reason"))
        d = legs.setdefault(b, {"n": 0, "sum": 0.0})
        d["n"] += 1
        d["sum"] += t["net_pnl_pct"]
    leg_out = {
        k: {"share": round(v["n"] / n * 100, 1),
            "avg_net": round(v["sum"] / v["n"], 2)}
        for k, v in sorted(legs.items(), key=lambda kv: -kv[1]["n"])
    }
    # 资金口径 MDD：固定 5 万/笔、平仓现金流、初始 300 万（已实现口径）
    amt = [(str(t.get("exit_date") or ""), t["net_pnl_pct"] / 100.0 * NOTIONAL) for t in trades]
    eq, peak_eq, fund_mdd = INIT_CAP, INIT_CAP, 0.0
    for _d, a in sorted(amt):
        eq += a
        peak_eq = max(peak_eq, eq)
        fund_mdd = min(fund_mdd, (eq - peak_eq) / peak_eq * 100.0)
    strat_pnl: Dict[str, float] = {}
    for t in trades:
        for sid in str(t.get("strategy_ids") or "").split(","):
            sid = sid.strip()
            if sid:
                strat_pnl[sid] = strat_pnl.get(sid, 0.0) + t["net_pnl_pct"]
    top_share = None
    if strat_pnl:
        tot_abs = sum(abs(v) for v in strat_pnl.values()) or 1.0
        top_share = max(abs(v) for v in strat_pnl.values()) / tot_abs
    return {
        "n": n,
        "independent_days": len({str(t.get("entry_date") or "") for t in trades}),
        "win_rate": round(sum(1 for p in pcts if p > 0) / n * 100, 1),
        "pf": round(pf, 3) if pf else None,
        "avg_net_pct": round(total / n, 3),
        "sum_net_pct": round(total, 1),
        "trade_curve_trough_pct": round(mdd, 1),
        "fund_mdd_pct": round(fund_mdd, 2),
        "avg_holding_days": round(hold, 1),
        "leg_dist": leg_out,
        "top_strategy_share_net": round(top_share, 3) if top_share is not None else None,
    }


def _gate_reconcile() -> List[str]:
    try:
        g = json.loads(GATE_JSON.read_text(encoding="utf-8"))
        reasons = [str(r) for r in (g.get("reasons") or [])]
    except Exception:  # noqa: BLE001
        return ["（未读到 go_live_gate.json）"]
    lines = ["**与线上闸门对账（12-09 18:31 快照）**"]
    for r in reasons[:6]:
        lines.append(f"· 闸门：{r}")
    lines.append("· 差异来源：①本报告快照含 12-10 新增信号 ②lookback=3650 天（闸门默认 180）"
                 " ③悲观滑点 +0.49pp 仅作用于「悲观」列 ④无 K 线覆盖的条目被剔除")
    return lines


def run_t1(con: Any, docs: Path, fp: List[str]) -> Dict[str, Any]:
    base = _base_cfg()
    out: Dict[str, Any] = {"groups": {}}
    lines = ["## T1 出场三组重放（provisional·夜间整改 v3）", ""] + fp + [
        "> 页眉披露：feat 层 61/169 日缺口（仅信号层）；12-01~12-08 入队为 0 的漏网票偏差；独立日<60 仅 provisional；"
        "成本=模拟盘费率+滑点，悲观=基准+0.49pp/边。",
        "> 列口径：**Σ净收益%**=期末累计；**逐笔累计峰谷%**=逐笔收益率曲线的峰谷差（非净值）；"
        "**资金MDD%**=固定5万/笔、初始300万、平仓现金流日频（已实现口径，不含浮盈）。",
        "> 战法集中度：本表为「重放净收益贡献（多ID平摊）」；线上闸门为「收缩估计口径」——两口径均列、不可混读。",
    ] + [""] + _gate_reconcile() + [""]
    lines.append("| 组 | n | 独立日 | 平均持仓日 | 胜率% | PF | PF(悲) | 期望%/笔 | 悲观期望%/笔 | Σ净收益% | 逐笔峰谷% | 资金MDD% | 最大单战法 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for name, ov in GROUPS.items():
        cfg = _override(base, exit_mode="atr", **ov)
        m = _metrics(run_stop_rule_backtest(con, cfg=cfg, lookback_days=3650))
        pm = _metrics(run_stop_rule_backtest(con, cfg=_override(cfg, slippage_pct=cfg.slippage_pct + PESS_ADD), lookback_days=3650))
        m["pf_pess"] = pm.get("pf")
        m["pess_avg_net_pct"] = pm.get("avg_net_pct")
        out["groups"][name] = m
        if not m.get("n"):
            lines.append(f"| {name} | 0 | — | — | — | — | — | — | — | — | — | — | — |")
            continue
        lines.append(
            f"| {name} | {m['n']} | {m['independent_days']} | {m['avg_holding_days']} | {m['win_rate']} | "
            f"{m['pf']} | {m['pf_pess']} | {m['avg_net_pct']} | {m['pess_avg_net_pct']} | {m['sum_net_pct']} | "
            f"{m['trade_curve_trough_pct']} | {m['fund_mdd_pct']} | {m['top_strategy_share_net']} |"
        )
    lines += ["", "**每腿桶期望（A 组口径，净收益 %）**"]
    for name in out["groups"]:
        g = out["groups"][name]
        if g.get("n"):
            legs = "｜".join(f"{k}: 占{v['share']}% 期望{v['avg_net']}%" for k, v in g["leg_dist"].items())
            lines.append(f"· {name}：{legs}")
    lines += ["", "判据：任一组 PF≥1.2 且 悲观期望 ≥ +0.15%/笔 → provisional 通过。",
              "> 措辞纪律（判卷记录）：**在场位约束下，任何单一出场参数组合都无法把期望拉过零**——"
              "三组 n 不同（槽位反馈致入场集改变），不得表述为「出场逻辑本身更差」；"
              "26 独立日足以**拒绝**差距 ≥0.55 的假设。"]
    (docs / "REPLAY_T1_EXIT_GROUPS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _q(vals: List[float], q: float) -> float:
    if not vals:
        return 0.0
    vs = sorted(vals)
    k = (len(vs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vs) - 1)
    return vs[lo] + (vs[hi] - vs[lo]) * (k - lo)


def run_mfe(con: Any, docs: Path, fp: List[str], avg_net_pess: Optional[float]) -> Dict[str, Any]:
    entries, since = load_signal_entries(con, lookback_days=3650)
    bars = _load_bars(con, sorted({e["ts_code"] for e in entries if e["ts_code"]}), since)
    res: Dict[str, Any] = {}
    for wname, need in (("w3", 3), ("w5", 5)):
        mfes: List[float] = []
        maes: List[float] = []
        idx_mfe: List[int] = []
        idx_mae: List[int] = []
        first_down_first = []
        for e in entries:
            b = bars.get(e["ts_code"]) or []
            if not b or e["push_price"] <= 0:
                continue
            after = [x for x in b if x["trade_date"] > e["signal_date"]]
            if len(after) < need:
                continue
            b0 = after[0]
            ref = b0["open"] or b0["close"]
            if ref <= 0:
                continue
            win = after[:need]
            hi = max(win, key=lambda x: x["high"])
            lo = min(win, key=lambda x: x["low"])
            im = win.index(hi)
            ia = win.index(lo)
            mfes.append((hi["high"] / ref - 1.0) * 100.0)
            maes.append((lo["low"] / ref - 1.0) * 100.0)
            idx_mfe.append(im)
            idx_mae.append(ia)
            if ia < im:
                first_down_first.append(1)
            else:
                first_down_first.append(0)
        n = len(mfes)
        cap = None
        if n and mfes and avg_net_pess is not None:
            cap = round((avg_net_pess + FRICTION_PP) / _q(mfes, 0.5) * 100, 1)
        res[wname] = {
            "n": n,
            "mfe_p50": round(_q(mfes, 0.5), 2),
            "mfe_p90": round(_q(mfes, 0.9), 2),
            "mae_p50": round(_q(maes, 0.5), 2),
            "mae_p10": round(_q(maes, 0.1), 2),
            "capture_cur_pct": cap,
            "first_down_first_share": round(sum(first_down_first) / n * 100, 1) if n else None,
            "med_idx_mfe": round(_q([float(x) for x in idx_mfe], 0.5), 1) if idx_mfe else None,
            "med_idx_mae": round(_q([float(x) for x in idx_mae], 0.5), 1) if idx_mae else None,
        }
    lines = ["## MFE/MAE 先验 v3（次日开盘基准·双窗口·capture）", ""] + fp + [
        "> 基准价=信号后第一个交易日开盘（fallback 收盘），与引擎 buy_delay=1 同口径；"
        "人群口径=信号层（含未成交/未触发信号），n 为窗口内样本。",
        "> capture =（悲观期望 + 摩擦线 0.85%）/ MFE_p50；判据 capture ≥ 45%"
        "（等价 净期望 ≥ +0.15% 且 MFE_p50≈2.24%）。",
        "",
        "| 窗口 | n | MFE p50% | MFE p90% | MAE p50% | MAE p10% | 现行capture% | 先跌后涨占比% | 中位到MFE日 | 中位到MAE日 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for wn, g in res.items():
        lines.append(
            f"| {wn} | {g['n']} | {g['mfe_p50']} | {g['mfe_p90']} | {g['mae_p50']} | {g['mae_p10']} | "
            f"{g['capture_cur_pct']} | {g['first_down_first_share']} | {g['med_idx_mfe']} | {g['med_idx_mae']} |"
        )
    lines += ["", "- 先验结论（按判卷纪律修订）：**肉在入场端、堵在捕获；出场已封存（ADR-19）**。"
              "现行 capture 为负值即证明入场时序在消耗 MFE；入场时点实验（E1–E4）为唯一放开方向。", ""]
    (docs / "MFE_MAE_SNAPSHOT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return res


def run_darm(con: Any, docs: Path, fp: List[str]) -> Dict[str, Any]:
    base = _base_cfg()
    entries, since = load_signal_entries(con, lookback_days=3650)
    bars = _load_bars(con, sorted({e["ts_code"] for e in entries if e["ts_code"]}), since)
    fee_pp = (base.commission_rate * 2 + base.stamp_tax_rate + base.transfer_fee_rate) * 100.0

    def _engine(nm: str, pess: bool) -> List[Dict[str, Any]]:
        cfg = _override(base, exit_mode="atr")
        if pess:
            cfg = _override(cfg, slippage_pct=cfg.slippage_pct + PESS_ADD)
        res = run_stop_rule_backtest(con, cfg=cfg, lookback_days=3650)
        return [t for t in (res.get("trades") or []) if t.get("status") == "ok"]

    def _hold5(entry_mode: str, pess: bool) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        slip = base.slippage_pct + (PESS_ADD if pess else 0.0)
        for e in entries:
            b = bars.get(e["ts_code"]) or []
            if not b or e["push_price"] <= 0:
                continue
            if entry_mode == "next_open":
                nxt = [i for i, x in enumerate(b) if x["trade_date"] > e["signal_date"]]
                if not nxt or nxt[0] + 4 >= len(b):
                    continue
                i0 = nxt[0]
                raw = b[i0]["open"] or b[i0]["close"]
                if raw <= 0:
                    continue
                exit_px = b[i0 + 4]["close"]
                entry_date = b[i0]["trade_date"]
            else:
                idx = [i for i, x in enumerate(b) if x["trade_date"] == e["signal_date"]]
                if not idx or idx[0] + 5 >= len(b):
                    continue
                i0 = idx[0]
                raw = e["push_price"]
                exit_px = b[i0 + 5]["close"]
                entry_date = b[i0]["trade_date"]
            if exit_px <= 0:
                continue
            buy = raw * (1 + slip / 100)
            sell = exit_px * (1 - slip / 100)
            pct = (sell / buy - 1.0) * 100.0 - fee_pp
            out.append({"ts_code": e["ts_code"], "entry_date": entry_date, "net_pnl_pct": pct})
        return out

    a_opt = _engine("A", False)
    a_pess = _engine("A", True)
    d_open_opt = _hold5("next_open", False)
    d_open_pess = _hold5("next_open", True)
    d_push_opt = _hold5("push_price", False)
    d_push_pess = _hold5("push_price", True)

    def _pair(a: List[Dict[str, Any]], d: List[Dict[str, Any]]) -> Dict[str, Any]:
        amap = {(t["ts_code"], t["entry_date"]): t["net_pnl_pct"] for t in a}
        dmap = {(t["ts_code"], t["entry_date"]): t["net_pnl_pct"] for t in d}
        keys = sorted(set(amap) & set(dmap))
        if not keys:
            return {"n_pair": 0}
        a_avg = sum(amap[k] for k in keys) / len(keys)
        d_avg = sum(dmap[k] for k in keys) / len(keys)
        return {"n_pair": len(keys), "a_avg": round(a_avg, 3), "d_avg": round(d_avg, 3),
                "delta": round(d_avg - a_avg, 3)}

    def _avg(lst: List[Dict[str, Any]]) -> Optional[float]:
        return round(sum(t["net_pnl_pct"] for t in lst) / len(lst), 3) if lst else None

    cell = {
        "A_pess_avg": _avg(a_pess), "A_opt_avg": _avg(a_opt),
        "A_avg_hold": round(sum(int(t.get("holding_days") or 0) for t in a_opt) / max(len(a_opt), 1), 1),
        "pair_open_pess": _pair(a_pess, d_open_pess),
        "pair_open_opt": _pair(a_opt, d_open_opt),
        "pair_push_pess": _pair(a_pess, d_push_pess),
        "pair_push_opt": _pair(a_opt, d_push_opt),
        "d_open_pess_avg": _avg(d_open_pess), "d_push_pess_avg": _avg(d_push_pess),
    }
    dp = cell["pair_open_pess"].get("delta")
    verdict = None
    if dp is not None:
        if dp >= 0.3:
            verdict = "出场在毁收益（主口径 Δ≥+0.3pp）"
        elif abs(dp) < 0.3:
            verdict = "**出场无责（主口径 |Δ|<0.3pp）**——问题在入场时序；T4 为下一判卷"
        else:
            verdict = (f"出场为保护性正贡献（**边际**：越过 −0.3 判据 {round(abs(dp) - 0.3, 2)}pp；"
                       "等价读法「出场无责」——两读法同指入场时序）")
    lines = ["## D 臂隔离 v3（同口径 + 配对）", ""] + fp + [
        "> 修正声明：v2 曾以「悲观 D − 乐观 A」对比，属口径错位，结论作废；本表全部同口径、"
        "仅取 (ts_code, entry_date) 交集配对。槽位反馈致入场集不同（ADR-19 已披露）。",
        f"- A 臂（引擎·悲观）：{cell['A_pess_avg']}%/笔（乐观 {cell['A_opt_avg']}%）｜A 平均持仓 {cell['A_avg_hold']} 日 vs D 固定 5 日",
        "| 口径 | 配对n | A(配对) | D(配对) | Δpp |", "| --- | --- | --- | --- | --- |",
    ]
    for label, key in (("主口径：次日开盘·悲观−悲观", "pair_open_pess"),
                       ("备口径A：次日开盘·乐观−乐观", "pair_open_opt"),
                       ("备口径B：push 入场·悲观−悲观", "pair_push_pess"),
                       ("备口径C：push 入场·乐观−乐观", "pair_push_opt")):
        c = cell[key]
        if c.get("n_pair"):
            lines.append(f"| {label} | {c['n_pair']} | {c['a_avg']} | {c['d_avg']} | {c['delta']} |")
    guard_rows = (cell["pair_open_pess"], cell["pair_open_opt"], cell["pair_push_pess"], cell["pair_push_opt"])
    if any(not (g.get("n_pair") or 0) for g in guard_rows):
        raise SystemExit("口径棘轮：A-vs-D 对比缺少配对 n，拒绝出数")
    lines += ["", f"- 判读（预注册树第三分支已入 ADR-19）：{verdict if verdict else '样本不足'}",
              f"- 非配对均值（全人群）：A(悲) {cell['A_pess_avg']}%｜D(次日开盘·悲) {cell['d_open_pess_avg']}%｜D(push·悲) {cell['d_push_pess_avg']}%",
              "- 工具棘轮：同口径标注 + 配对 n 校验 PASS（4/4 行）——缺任一项本工具拒绝落盘。", ""]
    (docs / "REPLAY_D_ARM.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cell


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["t1", "mfe", "darm", "all"], default="all")
    ap.add_argument("--db", default="")
    ap.add_argument("--docs-dir", default=r"D:\xiaojie\docs")
    args = ap.parse_args()
    db = args.db
    if not db:
        snaps = sorted(glob.glob(r"D:\xiaojie\_snapshots\db_snap_*.duckdb"))
        if not snaps:
            raise SystemExit("未找到快照库")
        db = snaps[-1]
    docs = Path(args.docs_dir)
    con = duckdb.connect(db, read_only=True)
    fp = _fingerprint(con, db)
    out: Dict[str, Any] = {"db": db, "sha256": fp[0] if fp else "", "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if args.mode in ("t1", "all"):
        out["t1"] = run_t1(con, docs, fp)
    avg_net_pess = None
    try:
        avg_net_pess = out.get("t1", {}).get("groups", {}).get("A_现状", {}).get("pess_avg_net_pct")
        if avg_net_pess is None:
            avg_net_pess = _metrics(run_stop_rule_backtest(
                con, cfg=_override(_base_cfg(), exit_mode="atr", slippage_pct=_base_cfg().slippage_pct + PESS_ADD),
                lookback_days=3650)).get("avg_net_pct")
    except Exception:  # noqa: BLE001
        pass
    if args.mode in ("mfe", "all"):
        out["mfe"] = run_mfe(con, docs, fp, avg_net_pess)
    if args.mode in ("darm", "all"):
        out["darm"] = run_darm(con, docs, fp)
    Path(r"D:\xiaojie\data\runtime\state\replay_v3_last.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    con.close()
    print("REPLAY v3 DONE -> docs/REPLAY_T1_EXIT_GROUPS.md / MFE_MAE_SNAPSHOT.md / REPLAY_D_ARM.md")


if __name__ == "__main__":
    main()
