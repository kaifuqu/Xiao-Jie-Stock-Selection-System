# -*- coding: utf-8 -*-
"""tools/agent_golden_quiz.py — agent 季度考卷（P5 治理）

三类考题（全部可在本地快照库上机检，无需人工出题）：
- A2：随机抽 100 笔已平仓交易，用 `as_of` 历史切片重建"买入前夜的审查卡"，
  比对判词方向 vs 实际盈亏方向，命中率 ≥55% 为过（样本<60 只标 provisional）。
- A1：读最近 run summary（去重率 ≥95%）+ 链接自洽率（每条链接的标题确实含该
  代码或名称）100% + 导出 20 条链接供人工抽检（人工项不计分）。
- A3：解析最近日报/周报的 self_check 数字块，与快照库重算值逐项比对，
  全部一致为过。

结果：data/runtime/agent/quiz/quiz_YYYYMMDD.md + agent_status.json（不达标→downgraded）。
用法：python tools/agent_golden_quiz.py [--n 100] [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import duckdb

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
QUIZ_DIR = os.path.join(AGENT_DIR, "quiz")
NEWS_DB = os.path.join(AGENT_DIR, "news.duckdb")
RUN_SUMMARY = os.path.join(AGENT_DIR, "news_run_summary.jsonl")
REPORTS_DIR = os.path.join(AGENT_DIR, "reports")
SNAPSHOT_DB = os.path.join(_ROOT, "live_panel", "cache", "live.duckdb")

A2_PASS_HIT = 0.55
A2_MIN_N = 60


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def _con():
    return duckdb.connect(SNAPSHOT_DB, read_only=True)


def _dash(d) -> str:
    s = str(d or "")
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


# ---------------------------------------------------------------------------
# A2 考卷：历史切片判词 vs 实际结果
# ---------------------------------------------------------------------------
def quiz_a2(n: int = 100) -> dict:
    from core.agent.analyst import analyze

    con = _con()
    try:
        sells = con.execute("""
            select code, trade_date, pnl_pct
            from paper_order
            where side='SELL' and pnl_pct is not null and code is not null
            order by trade_date desc
        """).fetchall()
        if len(sells) > n * 3:
            step = max(1, len(sells) // n)
            sells = sells[::step][:n]
        items = []
        for code, sell_date, pnl_pct in sells:
            # 入场日 = 同代码最近一笔 BUY；信号日 = 入场日之前最近交易日（as_of 信息集）
            try:
                buy_row = con.execute("""
                    select trade_date from paper_order
                    where side='BUY' and code = ? and trade_date < ?
                    order by trade_date desc limit 1
                """, [code, str(sell_date)]).fetchall()
            except Exception:
                buy_row = []
            if not buy_row:
                continue
            entry8 = str(buy_row[0][0])
            entry_dash = _dash(entry8)
            asof = con.execute("""
                select max(trade_date) from daily_data
                where ts_code like ? and trade_date < ?
            """, [code + "%", entry_dash]).fetchone()[0]
            if not asof:
                continue
            items.append({"code": code, "entry_date": entry_dash, "as_of": str(asof),
                          "actual_pnl_pct": round(float(pnl_pct) * 100, 2),
                          "sell_date": _dash(sell_date)})
    finally:
        con.close()

    hits = 0
    scored = 0
    details = []
    for it in items:
        try:
            card = analyze(it["code"], as_of_date=it["as_of"], persist=False)
        except Exception:
            continue
        if not card.get("ok"):
            continue
        score = (card.get("verdict") or {}).get("score")
        if score is None or score == 0:
            details.append({**it, "score": score, "hit": None})
            continue
        scored += 1
        hit = (score > 0) == (it["actual_pnl_pct"] > 0)
        hits += 1 if hit else 0
        details.append({**it, "score": score,
                        "label": (card.get("verdict") or {}).get("label"), "hit": hit})

    hit_rate = round(hits / scored, 3) if scored else None
    scored_details = [d for d in details if d.get("hit") is not None]
    outcomes = [bool(d["hit"]) for d in scored_details]
    clusters = [str(d.get("entry_date") or "") for d in scored_details]
    truths = [(float(d.get("actual_pnl_pct") or 0.0) > 0) for d in scored_details]
    try:
        from core.validation.quiz_stats import compare_hit_rate, majority_baseline

        stat = compare_hit_rate(outcomes, clusters, baseline=majority_baseline(truths),
                                min_n=A2_MIN_N, seed=42, iters=2000)
    except Exception as exc:  # 回退旧判据（不应发生）
        stat = {"passed": bool(hit_rate is not None and scored >= A2_MIN_N and hit_rate >= A2_PASS_HIT),
                "detail": f"quiz_stats 不可用，回退旧判据: {exc}"}

    passed = bool(stat.get("passed"))
    return {"agent": "A2", "items": len(items), "scored": scored, "hits": hits,
            "hit_rate": hit_rate, "pass_threshold": A2_PASS_HIT,
            "min_n": A2_MIN_N, "passed": passed,
            "provisional": scored < A2_MIN_N,
            "stat_passed": passed, "baseline": stat.get("baseline"),
            "excess_vs_baseline": stat.get("excess"),
            "wilson_ci": [stat.get("wilson_low"), stat.get("wilson_high")],
            "clustered_ci": [stat.get("ci_low"), stat.get("ci_high")],
            "independent_days": stat.get("independent_days"),
            "stat_detail": stat.get("detail"),
            "details": details[:60]}


# ---------------------------------------------------------------------------
# A1 考卷：去重率 + 链接自洽 + 人工抽检导出
# ---------------------------------------------------------------------------
def quiz_a1() -> dict:
    dedup_rate = None
    try:
        with open(RUN_SUMMARY, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("dedup_rate") is not None:
                    dedup_rate = row["dedup_rate"]
    except OSError:
        pass

    links_total = 0
    self_consistent = 0
    export_rows = []
    if os.path.exists(NEWS_DB):
        try:
            con = duckdb.connect(NEWS_DB, read_only=True)
            try:
                rows = con.execute("""
                    select e.news_id, e.code, e.title, e.impact, e.published_at
                    from news_events e order by e.published_at desc limit 300
                """).fetchall()
                nmap = {}
                try:
                    snap = duckdb.connect(SNAPSHOT_DB, read_only=True)
                    for sym, nm in snap.execute(
                            "select symbol, name from dim_security where name is not null").fetchall():
                        nmap[str(sym)] = str(nm or "")
                    snap.close()
                except Exception:
                    pass
                for r in rows:
                    links_total += 1
                    nm = nmap.get(r[1]) or ""
                    if r[1] in r[2] or (nm and len(nm) >= 2 and nm in r[2]):
                        self_consistent += 1
                        if len(export_rows) < 20:
                            export_rows.append({"code": r[1], "impact": r[3],
                                                "title": r[2][:60], "published_at": r[4]})
            finally:
                con.close()
        except Exception:
            pass

    consistent_rate = round(self_consistent / links_total, 3) if links_total else None
    dedup_ok = dedup_rate is not None and dedup_rate >= 0.95
    link_ok = consistent_rate is not None and consistent_rate >= 0.999
    passed = dedup_ok and link_ok

    try:
        os.makedirs(QUIZ_DIR, exist_ok=True)
        with open(os.path.join(QUIZ_DIR, f"a1_links_spotcheck_{_bj_now().strftime('%Y%m%d')}.jsonl"),
                  "w", encoding="utf-8") as f:
            for r in export_rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    except OSError:
        pass

    return {"agent": "A1", "dedup_rate": dedup_rate, "dedup_ok": dedup_ok,
            "links_total": links_total, "links_consistent_rate": consistent_rate,
            "link_ok": link_ok, "passed": passed,
            "manual_spotcheck_rows": len(export_rows),
            "note": "人工抽检 20 条已导出，人工项不计分；判据仅为去重率与链接自洽率"}


# ---------------------------------------------------------------------------
# A3 考卷：草稿 self_check 数字 vs 库内重算
# ---------------------------------------------------------------------------
def quiz_a3() -> dict:
    results = []
    if not os.path.isdir(REPORTS_DIR):
        return {"agent": "A3", "passed": False, "error": "reports 目录不存在"}
    files = sorted(os.listdir(REPORTS_DIR))
    weekly = [f for f in files if f.startswith("weekly_scoreboard_draft_")][-1:] or \
             [f for f in files if f.startswith("daily_review_")][-1:]
    for name in weekly:
        path = os.path.join(REPORTS_DIR, name)
        try:
            text = open(path, "r", encoding="utf-8").read()
            m = re.search(r"<!-- self_check: (\{.*?\}) -->", text, re.S)
            if not m:
                results.append({"file": name, "ok": False, "reason": "无 self_check 块"})
                continue
            declared = json.loads(m.group(1))
        except Exception as exc:
            results.append({"file": name, "ok": False, "reason": str(exc)[:80]})
            continue
        # 重算
        try:
            con = _con()
            try:
                if declared.get("kind") == "A3-weekly":
                    gate = json.loads(open(os.path.join(_ROOT, "data", "runtime", "state",
                                                        "go_live_gate.json"),
                                           encoding="utf-8").read())
                    met = gate.get("metrics") or {}
                    recomputed = {"n_trades": met.get("n_trades"),
                                  "avg_pnl_pct": met.get("avg_pnl_pct"),
                                  "pf": round(met.get("profit_factor") or 0, 2),
                                  "red_cards": len(gate.get("red_cards") or [])}
                    checks = {k: (declared.get(k) == recomputed.get(k))
                              for k in recomputed if k in declared}
                else:
                    date8 = (declared.get("date") or "").replace("-", "")
                    sells = con.execute("""
                        select count(*), coalesce(sum(pnl),0) from paper_order
                        where side='SELL' and trade_date = ? and pnl is not null
                    """, [date8]).fetchall()[0]
                    recomputed = {"sells": sells[0], "realized_pnl": round(sells[1], 2)}
                    checks = {k: (declared.get(k) == recomputed.get(k))
                              for k in recomputed if k in declared}
            finally:
                con.close()
        except Exception as exc:
            results.append({"file": name, "ok": False, "reason": f"重算失败 {exc}"[:100]})
            continue
        ok = bool(checks) and all(checks.values())
        results.append({"file": name, "ok": ok, "checks": checks,
                        "declared": declared, "recomputed": recomputed})
    return {"agent": "A3", "files": results,
            "passed": bool(results) and all(r.get("ok") for r in results)}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--apply", action="store_true", help="把结果写入 agent_status.json")
    args = ap.parse_args()

    now = _bj_now()
    print(f"== golden quiz {now.strftime('%Y-%m-%d %H:%M')} ==")

    results = {}
    print("\n[A2] 历史切片考卷进行中…")
    try:
        results["A2"] = quiz_a2(args.n)
    except Exception as exc:
        results["A2"] = {"agent": "A2", "passed": False, "error": str(exc)[:160]}
    r2 = results["A2"]
    print(f"  items={r2.get('items')} scored={r2.get('scored')} hits={r2.get('hits')} "
          f"hit_rate={r2.get('hit_rate')} passed={r2.get('passed')}"
          f"{' (provisional)' if r2.get('provisional') else ''}")

    print("\n[A1] 去重与链接自洽…")
    try:
        results["A1"] = quiz_a1()
    except Exception as exc:
        results["A1"] = {"agent": "A1", "passed": False, "error": str(exc)[:160]}
    r1 = results["A1"]
    print(f"  dedup_rate={r1.get('dedup_rate')} links={r1.get('links_total')} "
          f"consistent={r1.get('links_consistent_rate')} passed={r1.get('passed')}")

    print("\n[A3] 草稿数字对账…")
    try:
        results["A3"] = quiz_a3()
    except Exception as exc:
        results["A3"] = {"agent": "A3", "passed": False, "error": str(exc)[:160]}
    r3 = results["A3"]
    print(f"  passed={r3.get('passed')} files={len(r3.get('files') or [])}")

    # 报告落盘
    os.makedirs(QUIZ_DIR, exist_ok=True)
    stamp = now.strftime("%Y%m%d")
    jpath = os.path.join(QUIZ_DIR, f"quiz_{stamp}.json")
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1, default=str)
    lines = [f"# Golden Quiz Report（{now.strftime('%Y-%m-%d %H:%M')}）", "",
             "> 机检考卷；人工抽检项不计分。通过线：A2 命中率 ≥55%（样本≥60），"
             "A1 去重率 ≥95% 且链接自洽 100%，A3 草稿数字 100% 可重算。", ""]
    for k in ("A2", "A1", "A3"):
        v = results[k]
        lines.append(f"## {k} — {'通过' if v.get('passed') else '未通过'}")
        for field in ("hit_rate", "scored", "dedup_rate", "links_consistent_rate"):
            if v.get(field) is not None:
                lines.append(f"- {field}: {v[field]}")
        if v.get("error"):
            lines.append(f"- error: {v['error']}")
        lines.append("")
    mpath = os.path.join(QUIZ_DIR, f"quiz_{stamp}.md")
    with open(mpath, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\n报告：{mpath}")

    if args.apply:
        from core.agent import governance
        for agent, v in results.items():
            if v.get("passed"):
                governance.set_status(agent, "active", "quiz passed")
            elif v.get("provisional"):
                governance.set_status(agent, "provisional", "quiz 样本不足")
            else:
                governance.set_status(agent, "downgraded", "quiz failed")
        print("agent_status.json 已更新")

    overall = all(v.get("passed") or v.get("provisional") for v in results.values())
    sys.exit(0 if overall else 2)


if __name__ == "__main__":
    main()
