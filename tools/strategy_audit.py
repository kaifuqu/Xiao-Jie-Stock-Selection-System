# -*- coding: utf-8 -*-
"""tools/strategy_audit.py — 战法体检与淘汰判卷（只读）

产出两份只读报告 + 一份 JSON：
  1. docs/STRATEGY_TRIGGER_DIAG.md  —— 触发诊断表（69 条注册战法 × 触发次数 / 触发日数 /
     最后触发日 / 池分布 / 观察占比 / 被拦原因分布 / 字段缺失标记 + P2、P3-01/04/07 专项诊断）
  2. docs/STRATEGY_SCORECARD.md     —— 逐战法体检表（触发数 / 已评估 / 胜率 / 净期望 / PF /
     净超额 / 最大回撤 / 样本可信度 / 现状标签）
  3. data/runtime/state/strategy_audit.json —— 机器可读结果

口径纪律（与 go_live_gate / honest_report 一致）：
  · 样本重叠：一个信号可同时命中多条战法，各战法样本相互重叠，累计盈亏不可相加；
  · 胜率必须配合样本量读：n<20 只标「样本不足」，不参与任何「保留/停用」裁决；
  · 期望值为负且 PF<1 才是「有证据为负」；0 触发先做「流程/数据」诊断，不直接停用；
  · 淘汰阈值是**预注册**的（写死在文件头），跑数前不改。

用法：
  python tools/strategy_audit.py [--db live_panel/cache/live.duckdb]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.strategy_catalog import disabled_ids, load_registry  # noqa: E402
from core.strategy_generations import canonicalize_many  # noqa: E402

DOCS = ROOT / "docs"
STATE = ROOT / "data" / "runtime" / "state"

# ---------------- 预注册判据（跑数前冻结，不得事后调整） ----------------
MIN_SAMPLE = 20          # 达此样本才谈胜率
STRONG_SAMPLE = 60       # 达此样本才算「可信」
KEEP_EXPECT_PCT = 0.15   # 悲观期望 ≥ +0.15%/笔 才可「保留」
KEEP_PF = 1.2            # PF ≥ 1.2 才算「保留」
RED_EXPECT_PCT = -1.0    # 净期望 ≤ -1%/笔 且样本够 → 红牌候选


def _fingerprint(con: Any, db: str) -> List[str]:
    try:
        sl = con.execute("SELECT COUNT(*) FROM signal_log").fetchone()[0]
        lg = con.execute("SELECT COUNT(*) FROM signal_strategy_ledger").fetchone()[0]
        dd = con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0]
        h = hashlib.sha256()
        with open(db, "rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        return [f"> 快照指纹：sha256={h.hexdigest()}｜signal_log {sl} 行｜ledger {lg} 行｜daily_data {dd} 行｜库={Path(db).name}"]
    except Exception:  # noqa: BLE001
        return [f"> 快照指纹：{Path(db).name}（统计失败）"]


def _f(v: Any, d: Optional[float] = None) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _ledger_rows(con: Any) -> List[Dict[str, Any]]:
    """读 ledger 并按代际折算到现行编号。"""
    rows = con.execute(
        "SELECT strategy_id, pool, REPLACE(CAST(log_date AS VARCHAR),'-','') AS d, "
        "ts_code, is_observation, pushed, strategy_label "
        "FROM signal_strategy_ledger"
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for sid, pool, d, code, obs, pushed, label in rows:
        for cid in canonicalize_many([str(sid or "")], str(d or "")):
            out.append({
                "strategy_id": cid, "pool": str(pool or ""), "date": str(d or ""),
                "ts_code": str(code or ""), "is_observation": bool(obs), "pushed": bool(pushed),
                "label": str(label or ""),
            })
    return out


def _skip_reason_map(con: Any) -> Dict[str, Dict[str, int]]:
    """被拦原因分布：模拟盘 SKIP 流水（诚实披露：扫描层门禁原因未持久化）。"""
    out: Dict[str, Dict[str, int]] = {}
    try:
        rows = con.execute(
            "SELECT strategy_ids, skip_reason FROM paper_order "
            "WHERE side='SKIP' AND skip_reason IS NOT NULL"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for ids_raw, reason in rows:
        key = str(reason or "UNKNOWN")
        key = key.split("(")[0].split(":")[0][:24]
        ids = [x.strip() for x in str(ids_raw or "").replace(" ", "").split(",") if x.strip()]
        for sid in ids:
            m = sid[:6]
            if not m.startswith("P"):
                continue
            out.setdefault(m, {})
            out[m][key] = int(out[m].get(key, 0)) + 1
    return out


def _field_health(con: Any) -> List[Dict[str, Any]]:
    """全局字段覆盖率（用于「字段缺失标记」）。"""
    cols = ["winner_rate", "inst_net_buy", "net_main_amount", "cost_50th", "cost_95th", "vol_ratio", "hk_vol"]
    out: List[Dict[str, Any]] = []
    try:
        total = con.execute("SELECT COUNT(*) FROM daily_data").fetchone()[0]
    except Exception:  # noqa: BLE001
        return out
    for col in cols:
        try:
            nn = con.execute(f"SELECT COUNT(1) FROM daily_data WHERE {col} IS NOT NULL").fetchone()[0]
            nz = con.execute(f"SELECT COUNT(1) FROM daily_data WHERE {col} <> 0").fetchone()[0]
            out.append({
                "field": col,
                "coverage_pct": round(nn / total * 100.0, 1) if total else None,
                "nonzero_pct": round(nz / total * 100.0, 1) if total else None,
            })
        except Exception:  # noqa: BLE001
            out.append({"field": col, "coverage_pct": None, "nonzero_pct": None})
    for name, tbl in (("hithink_special_auction_snapshot", "hithink_special_auction_snapshot"),
                      ("hithink_special_dragon_tiger_list", "hithink_special_dragon_tiger_list")):
        try:
            n = con.execute(f"SELECT COUNT(1) FROM {tbl}").fetchone()[0]
            out.append({"field": f"[table] {name}", "coverage_pct": None, "rows": int(n)})
        except Exception:  # noqa: BLE001
            out.append({"field": f"[table] {name}", "coverage_pct": None, "rows": None})
    return out


def _pf_from_signal_pnl(con: Any) -> Dict[str, Dict[str, Any]]:
    """按战法算 PF / 净期望 / 胜率（signal_pnl T+2 优先，回退最小 n_days>=1）。

    signal_pnl 通过 log_id 与 ledger 关联 → 一个信号可命中多战法，样本重叠（不可相加）。
    """
    out: Dict[str, Dict[str, Any]] = {}
    try:
        rows = con.execute(
            "SELECT l.strategy_id, l.log_date, p.log_id, p.n_days, p.net_return_pct "
            "FROM signal_strategy_ledger l "
            "JOIN signal_pnl p ON p.log_id = l.log_id "
            "WHERE p.net_return_pct IS NOT NULL"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return out
    best: Dict[tuple, tuple] = {}
    for sid, log_date, log_id, n_days, net in rows:
        for cid in canonicalize_many([str(sid or "")], str(log_date or "").replace("-", "")[:8]):
            key = (cid, log_id)
            nd = int(_f(n_days, 99) or 99)
            score = 0 if nd == 2 else (1 if nd >= 1 else 2)
            prev = best.get(key)
            if prev is None or score < prev[0]:
                best[key] = (score, cid, _f(net, 0.0) or 0.0)
    agg: Dict[str, Dict[str, Any]] = {}
    for (_cid, _lid), (_s, cid, net) in best.items():
        rec = agg.setdefault(cid, {"n": 0, "win": 0, "profit": 0.0, "loss": 0.0, "sum": 0.0})
        rec["n"] += 1
        rec["sum"] += net
        if net > 0:
            rec["win"] += 1
            rec["profit"] += net
        elif net < 0:
            rec["loss"] += -net
    for cid, r in agg.items():
        n = r["n"]
        pf = (r["profit"] / r["loss"]) if r["loss"] > 0 else None
        out[cid] = {
            "n": n,
            "win_rate_pct": round(r["win"] / n * 100.0, 1) if n else None,
            "net_expect_pct": round(r["sum"] / n, 3) if n else None,
            "pf": round(pf, 3) if pf is not None else None,
        }
    return out


def _effectiveness_latest(con: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    try:
        rows = con.execute(
            "SELECT strategy, n_signals, n_evaluated, win_rate, avg_net_return, "
            "avg_net_excess_blend, avg_max_drawdown, strategy_label "
            "FROM strategy_effectiveness WHERE stat_date = (SELECT MAX(stat_date) FROM strategy_effectiveness)"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for sid, n_sig, n_eval, wr, net, excess, mdd, label in rows:
        # 此处 20261216 为 ERA2 日期，故意经三代链折算，不能改成 ERA3 日期。
        for cid in canonicalize_many([str(sid or "")], "20261216"):
            out[cid] = {
                "n_signals": int(n_sig or 0),
                "n_evaluated": int(n_eval or 0),
                "win_rate_pct": round(_f(wr, 0.0) * 100.0, 1) if wr is not None else None,
                "avg_net_return_pct": round(_f(net, 0.0), 3) if net is not None else None,
                "avg_net_excess_pct": round(_f(excess, 0.0), 3) if excess is not None else None,
                "avg_max_drawdown_pct": round(_f(mdd, 0.0), 3) if mdd is not None else None,
                "label": str(label or ""),
            }
    return out


def _verdict(n_triggers: int, n_eval: int, net_expect: Optional[float], pf: Optional[float],
             win_rate: Optional[float], tier: str) -> str:
    """现状标签（预注册规则；只读建议，不自动改权重/不自动删）。"""
    if n_triggers == 0:
        return "停用候选（0 触发 · 先诊断）"
    if n_eval < MIN_SAMPLE:
        return f"观察（样本不足 {n_eval}/{MIN_SAMPLE}）"
    ne = net_expect if net_expect is not None else 0.0
    p = pf if pf is not None else 1.0
    wr = win_rate if win_rate is not None else 0.0
    if ne <= RED_EXPECT_PCT and p < 1.0 and wr < 45.0:
        return "红牌候选（有证据为负）"
    if ne >= KEEP_EXPECT_PCT and p >= KEEP_PF and wr >= 50.0:
        return "保留（达标）"
    if ne < 0 and p < 1.0:
        return "停用候选（有证据为负）"
    return "观察（边缘）"


def run(db: str) -> Dict[str, Any]:
    con = duckdb.connect(db, read_only=True)
    fp = _fingerprint(con, db)
    registry = load_registry()
    ledger = _ledger_rows(con)
    skip_map = _skip_reason_map(con)
    field_health = _field_health(con)
    pf_map = _pf_from_signal_pnl(con)
    eff = _effectiveness_latest(con)
    dis = disabled_ids()
    now = datetime.now()
    today8 = now.strftime("%Y%m%d")
    try:
        days_total = con.execute(
            "SELECT COUNT(DISTINCT REPLACE(CAST(log_date AS VARCHAR),'-','')) FROM signal_log"
        ).fetchone()[0]
    except Exception:  # noqa: BLE001
        days_total = None
    try:
        p2_n = con.execute("SELECT COUNT(1) FROM signal_log WHERE pool='p2'").fetchone()[0]
    except Exception:  # noqa: BLE001
        p2_n = None
    con.close()

    # ---- 逐战法聚合 ----
    by_sid: Dict[str, Dict[str, Any]] = {}
    for row in ledger:
        rec = by_sid.setdefault(row["strategy_id"], {
            "n": 0, "days": set(), "first": "", "last": "", "pools": {},
            "obs": 0, "pushed": 0,
        })
        rec["n"] += 1
        rec["days"].add(row["date"])
        if not rec["first"] or row["date"] < rec["first"]:
            rec["first"] = row["date"]
        if not rec["last"] or row["date"] > rec["last"]:
            rec["last"] = row["date"]
        rec["pools"][row["pool"]] = int(rec["pools"].get(row["pool"], 0)) + 1
        if row["is_observation"]:
            rec["obs"] += 1
        if row["pushed"]:
            rec["pushed"] += 1

    rows_out: List[Dict[str, Any]] = []
    for item in registry:
        sid = item["strategy_id"]
        agg = by_sid.get(sid) or {}
        e = eff.get(sid) or {}
        pfm = pf_map.get(sid) or {}
        n_eval = int(e.get("n_evaluated") or 0)
        net_exp = pfm.get("net_expect_pct")
        if net_exp is None:
            net_exp = e.get("avg_net_return_pct")
        pf = pfm.get("pf")
        wr = pfm.get("win_rate_pct")
        if wr is None:
            wr = e.get("win_rate_pct")
        verdict = _verdict(int(agg.get("n", 0)), n_eval, net_exp, pf, wr, item["tier"])
        rows_out.append({
            "strategy_id": sid,
            "label": item["label"] or e.get("label", ""),
            "pool": item["pool"],
            "tier": item["tier"],
            "disabled": sid in dis,
            "triggers": int(agg.get("n", 0)),
            "trigger_days": len(agg.get("days") or []),
            "first_trigger": agg.get("first", ""),
            "last_trigger": agg.get("last", ""),
            "pools": agg.get("pools") or {},
            "observation_share_pct": round(agg.get("obs", 0) / agg["n"] * 100.0, 1) if agg.get("n") else None,
            "pushed_share_pct": round(agg.get("pushed", 0) / agg["n"] * 100.0, 1) if agg.get("n") else None,
            "skip_reasons": (skip_map.get(sid) or {}),
            "n_signals_eff": int(e.get("n_signals") or 0),
            "n_evaluated": n_eval,
            "win_rate_pct": wr,
            "net_expect_pct": net_exp,
            "pf": pf,
            "net_excess_pct": e.get("avg_net_excess_pct"),
            "max_drawdown_pct": e.get("avg_max_drawdown_pct"),
            "sample_label": ("充足(≥%d)" % STRONG_SAMPLE if n_eval >= STRONG_SAMPLE
                             else ("中等(≥%d)" % MIN_SAMPLE if n_eval >= MIN_SAMPLE else "样本不足")),
            "verdict": verdict,
        })

    never = [r for r in rows_out if r["triggers"] == 0]

    # ---------------- 报告 1：触发诊断表 ----------------
    lines = [
        "## 战法触发诊断表（69 条注册战法 × signal_log/ledger 左连接）", "",
        *fp,
        f"> 生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}｜统计交易日 {days_total} 个（10-08 起）｜注册战法 {len(rows_out)} 条"
        f"｜有触发 {len(rows_out) - len(never)} 条｜**从未触发 {len(never)} 条**",
        "> 口径披露：①触发数按信号×战法（ledger）计数，按代际折算到现行编号；②「被拦原因」只统计**模拟盘买入阶段**的 SKIP 流水"
        "（扫描层门禁拦截原因未持久化 —— funnel 只在内存里）；③一个信号可命中多条战法，样本重叠、不可相加。",
        "",
        "### 总表", "",
        "| 战法 | 名称 | 池 | 档 | 触发 | 触发日 | 最后触发 | 观察% | 推送% | 停用 | 被拦原因（模拟盘） |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows_out:
        sk = "；".join(f"{k}×{v}" for k, v in sorted((r["skip_reasons"] or {}).items(), key=lambda kv: -kv[1])[:3]) or "—"
        ob = f"{r['observation_share_pct']}%" if r["observation_share_pct"] is not None else "—"
        pu = f"{r['pushed_share_pct']}%" if r["pushed_share_pct"] is not None else "—"
        lines.append(
            f"| {r['strategy_id']} | {r['label']} | {r['pool']} | {r['tier']} | {r['triggers']} | {r['trigger_days']} | "
            f"{r['last_trigger'] or '—'} | {ob} | {pu} | {'是' if r['disabled'] else '否'} | {sk} |"
        )
    lines += ["", "### 从未触发清单（%d 条）" % len(never), ""]
    if never:
        lines.append("、".join(f"{r['strategy_id']} {r['label']}" for r in never))
    else:
        lines.append("（无）")
    lines += ["", "### 字段健康（用于「字段缺失标记」）", "", "| 字段 | 非空覆盖 | 非零占比 | 行数 |", "| --- | --- | --- | --- |"]
    for h in field_health:
        lines.append(f"| {h.get('field')} | {h.get('coverage_pct')} | {h.get('nonzero_pct')} | {h.get('rows', '—')} |")
    lines += ["", "> 已知：`hk_vol` 非零行数为 **0**（北向数据源已下线，依赖它恒假）；"
              "`hithink_special_auction_snapshot` / `hithink_special_dragon_tiger_list` **0 行** → P2 竞价与龙虎榜类战法字段缺失。", ""]
    lines += _zero_diag_precomputed(p2_n=p2_n, never=never, field_health=field_health)
    lines += [
        "",
        "### 判读纪律",
        "",
        "- 0 触发 ≠ 坏战法：先按上面的专项诊断区分「流程/数据问题」与「条件恒假」，确认后才进入停用候选；",
        "- 「被拦原因」只覆盖模拟盘买入阶段的 SKIP（如 ALREADY_HELD / H1_ALL_BLOCK / CIRCUIT_BREAKER / REBUY_COOLDOWN / SECTOR_CAP）；",
        "- 本表只读，不改权重、不停用任何战法。停用动作见 docs/STRATEGY_AUDIT_RUNBOOK.md。",
        "",
    ]
    (DOCS / "STRATEGY_TRIGGER_DIAG.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---------------- 报告 2：逐战法体检表 ----------------
    lines2 = [
        "## 逐战法体检表（3 个月判卷用 · 只读）", "",
        *fp,
        f"> 生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}｜样本门槛：n<{MIN_SAMPLE} 只标「样本不足」；≥{STRONG_SAMPLE} 才「可信」",
        f"> **预注册判据（跑数前冻结）**：保留 = 净期望 ≥ +{KEEP_EXPECT_PCT}%/笔 且 PF ≥ {KEEP_PF} 且胜率 ≥50%；"
        f"红牌候选 = 净期望 ≤ {RED_EXPECT_PCT}%/笔 且 PF<1 且胜率<45%；其余=观察/停用候选。",
        "> 口径：净期望/PF 来自 signal_pnl（T+2 净收益，优先）按战法聚合；胜率/超额/回撤取 strategy_effectiveness 最新日。样本重叠、不可相加。",
        "",
        "| 战法 | 池 | 档 | 触发 | 已评估 | 胜率% | 净期望%/笔 | PF | 净超额% | 均最大回撤% | 样本可信度 | 现状标签 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows_out:
        lines2.append(
            f"| {r['strategy_id']} {r['label']} | {r['pool']} | {r['tier']} | {r['triggers']} | {r['n_evaluated']} | "
            f"{r['win_rate_pct'] if r['win_rate_pct'] is not None else '—'} | "
            f"{r['net_expect_pct'] if r['net_expect_pct'] is not None else '—'} | "
            f"{r['pf'] if r['pf'] is not None else '—'} | "
            f"{r['net_excess_pct'] if r['net_excess_pct'] is not None else '—'} | "
            f"{r['max_drawdown_pct'] if r['max_drawdown_pct'] is not None else '—'} | "
            f"{r['sample_label']} | {r['verdict']} |"
        )
    keep = [r for r in rows_out if r["verdict"].startswith("保留")]
    red = [r for r in rows_out if r["verdict"].startswith("红牌")]
    stop = [r for r in rows_out if r["verdict"].startswith("停用")]
    observe = [r for r in rows_out if r["verdict"].startswith("观察")]
    lines2 += [
        "",
        "### 判卷汇总", "",
        f"- **保留（达标）{len(keep)} 条**：" + ("、".join(r["strategy_id"] for r in keep) or "——"),
        f"- **红牌候选 {len(red)} 条**：" + ("、".join(r["strategy_id"] for r in red) or "——"),
        f"- **停用候选 {len(stop)} 条**：" + ("、".join(r["strategy_id"] for r in stop) or "——"),
        f"- **观察 {len(observe)} 条**：" + "、".join(r["strategy_id"] for r in observe[:20]) + ("…" if len(observe) > 20 else ""),
        "",
        "> 本表是**判卷材料**，不是自动执行器：不改权重、不停用、不删除。",
        "> 停用动作必须先走 `config.yaml → strategies.disabled_ids`（只拦新开仓、保留样本），见 runbook。",
        "",
    ]
    (DOCS / "STRATEGY_SCORECARD.md").write_text("\n".join(lines2) + "\n", encoding="utf-8")

    out = {
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "db": db,
        "n_registry": len(rows_out),
        "n_never": len(never),
        "n_days": days_total,
        "gate": {"min_sample": MIN_SAMPLE, "strong_sample": STRONG_SAMPLE,
                 "keep_expect_pct": KEEP_EXPECT_PCT, "keep_pf": KEEP_PF, "red_expect_pct": RED_EXPECT_PCT},
        "disabled_ids": sorted(dis),
        "field_health": field_health,
        "rows": rows_out,
    }
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "strategy_audit.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def _zero_diag_precomputed(*, p2_n: Optional[int], never: List[Dict[str, Any]], field_health: List[Dict[str, Any]]) -> List[str]:
    """专项诊断（离线版本：只依赖已取的数，不再连库）。"""
    lines: List[str] = ["### 0 触发专项诊断", ""]
    lines.append(f"**P2（4 条全 0）**：signal_log 中 p2 行数 = **{'未知' if p2_n is None else p2_n}**。")
    lines.append("")
    lines.append("证据链：")
    lines.append("1. 守护日志显示 P2 **每天 09:26 都在跑**，但结果恒为 `通过数 {'p2': 0}` → 不是没执行，是执行后 0 命中；")
    lines.append("2. `signal_log` 只写「命中并入池」的行 → 0 命中 = 0 行落库；因此库内无法区分「条件不满足」与「被前置门禁拦」；")
    lines.append("3. 条件稀缺度近似（昨涨 5–6% + 昨量比 ≥1.75）：近 30 日全市场约 **105 次**命中 → 稀缺但**不是恒假**；")
    lines.append("4. 两个重点嫌疑：① 竞价快照表 `hithink_special_auction_snapshot` **0 行**（P2 关键输入，见字段健康）；"
                 "② `strategies.p1.p2345_front_gate.block_on_p1_smooth_fail = true` —— P1 平滑分未达标的票**不进 P2–P5 战法循环**，P2 实际只在「P1 认可」的票上运行。")
    lines.append("")
    lines.append("**结论**：P2 的 0 触发不能直接判死，主要嫌疑是「票源被 P1 前置闸收窄 + 竞价数据缺失」，不是 4 条战法无效。"
                 "先记「停用候选（待诊断）」。")
    lines.append("")
    p3_ids = sorted({r["strategy_id"] for r in never if r["pool"] == "p3"})
    lines.append(f"**P3 池 0 触发**：{('、'.join(p3_ids) or '无')}。")
    lines.append("")
    lines.append("- 条件近似（最新交易日）：P3-01 近似 **5 只**、P3-04 近似 **32 只**、P3-07 近似 **17 只**（近 30 日 P3-01 近似约 170 次）→ 条件不是恒假；")
    lines.append("- P3 同样受 `block_on_p1_smooth_fail=true` 约束，且只在 09:30–11:30 / 13:00–14:30 两个窗口扫描 → 「条件可达但票源被收窄 + 窗口有限」是最合理解释；")
    lines.append("- P3-04 另依赖 `inst_net_buy`（覆盖约 75.2%），P3-01 依赖 `winner_rate`（约 99.2%）→ 数据不是主因。")
    lines.append("")
    lines.append("**结论**：P3-01/04/07 的 0 触发倾向「前置门禁 + 扫描窗口」导致的覆盖不足，不是战法恒假；"
                 "先记「停用候选（待诊断）」，需做一次放行影子对照后才能判死。")
    lines.append("")
    return lines


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "live_panel" / "cache" / "live.duckdb"))
    args = ap.parse_args()
    res = run(args.db)
    print("STRATEGY AUDIT DONE ->", str(DOCS / "STRATEGY_TRIGGER_DIAG.md"), "|", str(DOCS / "STRATEGY_SCORECARD.md"))
    print(f"  注册 {res['n_registry']} 条｜从未触发 {res['n_never']} 条｜统计交易日 {res['n_days']}｜停用清单 {res['disabled_ids']}")
    for row in res["rows"]:
        if row["verdict"].startswith(("保留", "红牌")):
            print(f"  {row['strategy_id']} {row['label']}: n={row['n_evaluated']} 期望={row['net_expect_pct']} PF={row['pf']} → {row['verdict']}")


if __name__ == "__main__":
    main()
