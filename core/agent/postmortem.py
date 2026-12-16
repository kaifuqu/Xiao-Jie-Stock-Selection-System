# -*- coding: utf-8 -*-
"""core.agent.postmortem — A3 复盘师

职责（ADR-20/22）：
- 日报：当日已平仓逐笔复盘叙事 + 聚合（胜率/实现盈亏/最大赢家与输家/出场原因分布/MFE 捕获）
- 周报：判卷材料草稿（闸门状态/红牌/实验状态指针/公告日历/下周排期骨架）
- 文件头强制"草稿，签字前不得外发"；每个草稿内嵌 `<!-- self_check: {...} -->`
  可机检数字区块，golden quiz 用它做再生成对账（防叙事与数据库脱节）
红线：纯只读快照库 + 只读运行时 JSON；不写主库；不产生交易建议。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import duckdb

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
REPORTS_DIR = os.path.join(AGENT_DIR, "reports")
RT = os.path.join(_ROOT, "data", "runtime")
PROMPT_VERSION = "a3-v1"

_SYSTEM_PROMPT = (
    "你是A股复盘助理（只读研究层）。基于给出的数字证据写不超过100字的中文复盘笔记，"
    "禁止编造数字、禁止给出买入/卖出指令，证据不足必须直说。"
)


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def _load_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _connect_snapshot():
    live = os.path.join(_ROOT, "live_panel", "cache", "live.duckdb")
    if not os.path.exists(live):
        return None
    try:
        return duckdb.connect(live, read_only=True)
    except Exception:
        import time
        time.sleep(1.0)
        try:
            return duckdb.connect(live, read_only=True)
        except Exception:
            return None


def _daily_stats(con, trade_date: str | None = None) -> dict:
    """当日（默认最近交易日）已平仓聚合。"""
    if con is None:
        return {"available": False}
    try:
        if trade_date is None:
            trade_date = con.execute(
                "select max(trade_date) from paper_order where side='SELL'").fetchone()[0]
        if not trade_date:
            return {"available": False}
        sells = con.execute("""
            select code, name, strategy_ids, pnl, pnl_pct, exit_reason,
                   mfe_pct, mae_pct, holding_days
            from paper_order
            where side='SELL' and trade_date = ? and pnl is not null
            order by pnl desc
        """, [trade_date]).fetchall()
        buys_n = con.execute(
            "select count(*) from paper_order where side='BUY' and trade_date = ?",
            [trade_date]).fetchone()[0]
        eq = con.execute("""
            select trade_date, total_asset, daily_pnl, cum_return, drawdown_pct
            from paper_equity_daily order by trade_date desc limit 1
        """).fetchall()
    except Exception:
        return {"available": False}
    if not sells:
        return {"available": True, "trade_date": str(trade_date), "sells": 0,
                "buys": buys_n, "eq": eq[0] if eq else None}
    pnl_sum = sum(r[3] or 0 for r in sells)
    wins = [r for r in sells if (r[3] or 0) > 0]
    exit_dist: dict[str, int] = {}
    for r in sells:
        k = str(r[5] or "UNKNOWN")
        exit_dist[k] = exit_dist.get(k, 0) + 1
    best = max(sells, key=lambda r: r[3] or -1e9)
    worst = min(sells, key=lambda r: r[3] or 1e9)
    mfe_vals = [r[6] for r in sells if r[6] is not None]
    return {
        "available": True, "trade_date": str(trade_date),
        "sells": len(sells), "buys": buys_n,
        "realized_pnl": round(pnl_sum, 2),
        "win_rate": round(len(wins) / len(sells) * 100, 1),
        "best": {"code": best[0], "name": best[1], "pnl": round(best[3], 2),
                 "pnl_pct": round((best[4] or 0) * 100, 2), "exit": best[5]},
        "worst": {"code": worst[0], "name": worst[1], "pnl": round(worst[3], 2),
                  "pnl_pct": round((worst[4] or 0) * 100, 2), "exit": worst[5]},
        "exit_dist": exit_dist,
        "mfe_mean": round(sum(mfe_vals) / len(mfe_vals), 2) if mfe_vals else None,
        "eq": eq[0] if eq else None,
    }


def daily_review(use_llm: bool = False) -> dict:
    """生成日报复盘。返回 {path, ok, stats}。"""
    now = _bj_now()
    con = _connect_snapshot()
    stats = _daily_stats(con) if con is not None else {"available": False}
    if con is not None:
        try:
            con.close()
        except Exception:
            pass

    gate = _load_json(os.path.join(RT, "state", "go_live_gate.json")) or {}
    lines = [f"# A3 日报复盘（{now.strftime('%Y-%m-%d')}）", "",
             "> **草稿 · 签字前不得外发。** 只读研究输出，非交易指令。", ""]
    narrative = ""
    if not stats.get("available"):
        lines.append("（快照库不可用或当日无平仓记录）")
    else:
        lines.append(f"## 当日平仓概览（{stats['trade_date']}）")
        lines.append("")
        lines.append(f"- 买入 {stats['buys']} 笔 / 卖出平仓 {stats['sells']} 笔")
        lines.append(f"- 已实现盈亏合计 {stats['realized_pnl']:+.2f} 元，胜率 {stats['win_rate']}%")
        if stats.get("eq"):
            eq = stats["eq"]
            lines.append(f"- 权益 {eq[1]:,.0f} 元，累计收益 {eq[3]*100:.2f}%，回撤 {eq[4]*100:.2f}%")
        lines.append(f"- 最大盈利：{stats['best']['name']}（{stats['best']['pnl']:+.0f} 元，"
                     f"{stats['best']['pnl_pct']:+.2f}%，{stats['best']['exit']}）")
        lines.append(f"- 最大亏损：{stats['worst']['name']}（{stats['worst']['pnl']:+.0f} 元，"
                     f"{stats['worst']['pnl_pct']:+.2f}%，{stats['worst']['exit']}）")
        lines.append(f"- 出场原因分布：" + "，".join(
            f"{k}×{v}" for k, v in sorted(stats["exit_dist"].items(), key=lambda x: -x[1])))
        if stats.get("mfe_mean") is not None:
            lines.append(f"- 平均 MFE {stats['mfe_mean']}%（捕获率口径见 MFE_MAE 报告）")
        lines.append("")
        narrative = (
            f"今日平仓 {stats['sells']} 笔，实现 {stats['realized_pnl']:+.0f} 元，"
            f"胜率 {stats['win_rate']}%。最大亏损来自 {stats['worst']['name']}"
            f"（{stats['worst']['exit']}，{stats['worst']['pnl_pct']:+.1f}%）。"
            f"出场原因以 {max(stats['exit_dist'], key=stats['exit_dist'].get)} 为主。"
            "复盘关注：亏损笔是否属于同一出场桶，若是，属结构问题非偶发。"
        )
        if use_llm:
            try:
                from core.agent import gateway
                payload = json.dumps(stats, ensure_ascii=False, default=str)[:2400]
                resp = gateway.chat("postmortem", _SYSTEM_PROMPT, payload)
                if resp and resp.get("text"):
                    narrative = resp["text"][:200]
                    lines.append(f"（叙事来源：llm/{resp.get('model')}）")
            except Exception:
                pass
    if gate:
        lines.append("")
        lines.append(f"## 闸门状态：{'放行' if gate.get('allowed') else '未放行'}"
                     f"（{gate.get('checked_at')}）")
    if narrative:
        lines.append("")
        lines.append(f"## 复盘笔记\n\n{narrative}")
    check = {"kind": "A3-daily", "date": stats.get("trade_date"),
             "sells": stats.get("sells"), "realized_pnl": stats.get("realized_pnl"),
             "win_rate": stats.get("win_rate")}
    lines.append("")
    lines.append(f"<!-- self_check: {json.dumps(check, ensure_ascii=False)} -->")

    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"daily_review_{now.strftime('%Y%m%d')}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        from core.agent import ledger
        ledger.emit("A3", "daily_review", model="template",
                    prompt_version=PROMPT_VERSION,
                    evidence_count=4 if stats.get("available") else 1,
                    verdict="草稿", confidence="—", artifact=path)
    except Exception:
        pass
    return {"ok": True, "path": path, "stats": stats}


def weekly_draft(use_llm: bool = False) -> dict:
    """生成周判卷材料草稿。返回 {path, ok}。"""
    now = _bj_now()
    gate = _load_json(os.path.join(RT, "state", "go_live_gate.json")) or {}
    metrics = gate.get("metrics") or {}
    scoreboard = _load_json(os.path.join(RT, "state", "scoreboard.json")) or {}
    agent_status = _load_json(os.path.join(AGENT_DIR, "agent_status.json")) or {}
    usage = _load_json(os.path.join(AGENT_DIR, "gateway_usage.jsonl")) and None  # 由 governance 统计
    try:
        from core.agent import governance
        usage = governance.usage_snapshot()
    except Exception:
        usage = {}

    con = _connect_snapshot()
    week_stats = {}
    if con is not None:
        try:
            since = (now - timedelta(days=7)).strftime("%Y-%m-%d")
            rows = con.execute("""
                select side, count(*), coalesce(sum(pnl), 0)
                from paper_order
                where trade_date >= ? and side in ('BUY','SELL')
                group by 1
            """, [since]).fetchall()
            week_stats = {r[0]: {"n": r[1], "pnl": round(r[2], 2)} for r in rows}
        except Exception:
            week_stats = {}
        finally:
            try:
                con.close()
            except Exception:
                pass

    lines = [f"# A3 周判卷材料草稿（{now.strftime('%Y-%m-%d')}）", "",
             "> **草稿 · 只由人签字。** 数据为悲观口径快照，两栏不可混读。", "",
             "## 一、闸门与样本（判卷硬数字）", "",
             f"- 放行：{'是' if gate.get('allowed') else '否'}（{gate.get('checked_at')}）",
             f"- 样本 {metrics.get('n_trades')} 笔 / 独立日 {metrics.get('independent_days')} 个",
             f"- 悲观期望 {metrics.get('avg_pnl_pct')}%/笔，PF {round(metrics.get('profit_factor') or 0, 2)}，"
             f"CI 下界 {metrics.get('ci_lower_95')}",
             f"- 红牌：{len(gate.get('red_cards') or [])} 张 "
             + "，".join(str(r.get('strategy_id')) for r in (gate.get('red_cards') or [])),
             "",
             "## 二、本周交易摘要", "",
             ]
    if week_stats:
        for k in ("BUY", "SELL"):
            if k in week_stats:
                lines.append(f"- {k} {week_stats[k]['n']} 笔，实现盈亏 {week_stats[k]['pnl']:+.2f} 元")
    else:
        lines.append("- （近 7 日无成交记录）")
    lines += [
        "",
        "## 三、实验状态指针",
        "",
        "- T1 出场空间：已判负封存（ADR-19）",
        "- T4 简单动量基线：正式反证 → 分支 C（ADR-21）",
        "- 分支 C（低换手 fallback）：候选主路径，待立项预注册",
        "",
        "## 四、agent 层状态",
        "",
        f"- 预算用量：{json.dumps((usage or {}).get('today'), ensure_ascii=False)}",
        f"- 状态：{json.dumps(agent_status, ensure_ascii=False) or '（未评估）'}",
        "",
        "## 五、下周排期（草稿，待签字）",
        "",
        "- [ ] A1 新闻覆盖率复检（5 日 ≥80% / 去重 >95%）",
        "- [ ] A2 审查卡抽查 3 张（人工核对证据链）",
        "- [ ] golden quiz 季度卷是否到期",
        "- [ ] （人工补充）",
        "",
    ]
    narrative = ""
    if use_llm:
        try:
            from core.agent import gateway
            payload = json.dumps({"gate": gate.get("metrics"), "week": week_stats},
                                 ensure_ascii=False, default=str)[:2400]
            resp = gateway.chat("postmortem", _SYSTEM_PROMPT, payload)
            if resp and resp.get("text"):
                narrative = resp["text"][:200]
        except Exception:
            pass
    if narrative:
        lines += ["## 六、复盘笔记（LLM 草拟）", "", narrative, ""]

    check = {"kind": "A3-weekly", "n_trades": metrics.get("n_trades"),
             "avg_pnl_pct": metrics.get("avg_pnl_pct"),
             "pf": round(metrics.get("profit_factor") or 0, 2),
             "red_cards": len(gate.get("red_cards") or []),
             "week_buy_n": (week_stats.get("BUY") or {}).get("n"),
             "week_sell_n": (week_stats.get("SELL") or {}).get("n")}
    lines.append(f"<!-- self_check: {json.dumps(check, ensure_ascii=False)} -->")
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"weekly_scoreboard_draft_{now.strftime('%Y%m%d')}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        from core.agent import ledger
        ledger.emit("A3", "weekly_draft", model="template", prompt_version=PROMPT_VERSION,
                    evidence_count=5, verdict="草稿", confidence="—", artifact=path)
    except Exception:
        pass
    return {"ok": True, "path": path}
