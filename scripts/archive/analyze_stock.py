# -*- coding: utf-8 -*-
"""tools/analyze_stock.py — A2 个股审查卡 CLI

用法：
    python tools/analyze_stock.py 600079            # 读取快照库，输出审查卡（模板叙事）
    python tools/analyze_stock.py 600079 --llm      # 尝试经 agent_llm 配置的模型生成叙事（失败降级模板）
    python tools/analyze_stock.py 600079 --json     # 输出完整 JSON
    python tools/analyze_stock.py 600079 --db X.duckdb

红线（ADR-20）：纯只读研究输出，非交易指令；卡片落盘 data/runtime/agent/cards/ 并写台账。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _print_markdown(card: dict) -> None:
    print(f"\n{'='*64}")
    print(f"  A2 个股审查卡 · {card.get('name','?')}（{card.get('code')} / {card.get('ts_code','?')}）")
    print(f"  数据 as_of: {card.get('as_of')} ｜ 生成: {card.get('generated_at')}")
    v = card.get("verdict") or {}
    print(f"  判读: {v.get('label')}  证据分 {v.get('score')}  置信 {v.get('confidence')}")
    print(f"  叙事来源: {card.get('narrative_source')}（model={card.get('model')}）")
    print(f"{'='*64}")

    secs = card.get("sections") or {}
    tech = secs.get("technical") or {}
    if tech.get("available"):
        print(f"\n[技术面] 收盘 {tech.get('close')}  量比 {tech.get('vol_ratio')}  "
              f"距MA20 {tech.get('vs_ma20_pct')}%  距MA60 {tech.get('vs_ma60_pct')}%  "
              f"距20日高 {tech.get('from_high20_pct')}%  ATR14 {tech.get('atr14_pct')}%")
        print(f"        60日动量 {tech.get('ret60_pct')}%  成交额分位 {tech.get('amount_rank')}  "
              f"PE(TTM) {tech.get('pe_ttm')}  PB {tech.get('pb')}")
    sig = secs.get("signal") or {}
    if sig.get("available"):
        print(f"\n[信号] {sig.get('log_date')} 分 {sig.get('score')}（{sig.get('strategies')}）"
              f"  池={sig.get('pool')} 推送={sig.get('pushed')} 观察={sig.get('observation')}")
    pos = secs.get("position") or {}
    if pos.get("held"):
        print(f"\n[模拟盘持仓] 买入 {pos.get('buy_date')} @ {pos.get('buy_price')}  "
              f"浮盈 {pos.get('unrealized_pnl_pct')}%  止损 {pos.get('stop_loss')}  "
              f"腿1={pos.get('leg1_done')} 腿2={pos.get('leg2_done')}")
    fin = secs.get("financial") or {}
    if fin.get("available"):
        print(f"\n[财报 {fin.get('period')}] 营收同比 {fin.get('revenue_yoy')}%  净利同比 {fin.get('net_profit_yoy')}%  "
              f"ROE {fin.get('roe')}%  毛利率 {fin.get('gross_margin')}%  负债率 {fin.get('debt_to_eqt')}%")
        print(f"        风险标记: {fin.get('risk_flags')}")
    ana = secs.get("analogs") or {}
    if ana.get("available"):
        print(f"\n[同类交易类比] n={ana.get('n')}（{ana.get('basis')}）"
              f"  p25/p50/p75 = {ana.get('p25')}/{ana.get('p50')}/{ana.get('p75')}%  "
              f"胜率 {ana.get('win_rate')}%  均值 {ana.get('mean')}%"
              f"（{'样本充分' if ana.get('samples_sufficient') else '样本<5，仅参考'}）")
    news = secs.get("news") or {}
    if news.get("available"):
        for h in (news.get("hits") or []):
            print(f"\n[新闻] {h.get('published_at')} [{h.get('impact')}] {h.get('title')}")
    else:
        print(f"\n[新闻] 不可用：{news.get('reason')}")

    print("\n[因素明细]")
    for f in (card.get("factors") or []):
        print(f"  {f['dir']:1s} {f['name']:10s} {str(f['value'])[:46]:48s} {f['note']}")

    print(f"\n[叙事]\n  {card.get('narrative')}")
    print("\n[证据]")
    for e in (card.get("evidence") or []):
        print(f"  - {e['source']}:{e['ref']}（{e['note']}）")
    if card.get("disclosures"):
        print("\n[披露]")
        for d in card["disclosures"]:
            print(f"  ! {d}")
    if card.get("artifact"):
        print(f"\n卡片已落盘: {card['artifact']}")
    print("\n（仅研究输出，非交易指令）\n")


def main() -> None:
    ap = argparse.ArgumentParser(description="A2 个股审查卡")
    ap.add_argument("code", help="6 位股票代码，如 600079")
    ap.add_argument("--llm", action="store_true", help="尝试 LLM 叙事（需 agent_llm 配置，失败降级模板）")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    ap.add_argument("--db", default=None, help="指定快照库路径（默认 live_panel/cache/live.duckdb）")
    args = ap.parse_args()

    from core.agent.analyst import analyze

    card = analyze(args.code, db_path=args.db, use_llm=args.llm)
    if args.json:
        print(json.dumps(card, ensure_ascii=False, indent=1, default=str))
    else:
        if not card.get("ok"):
            print(f"[ERROR] {card.get('error')}")
            sys.exit(1)
        _print_markdown(card)


if __name__ == "__main__":
    main()
