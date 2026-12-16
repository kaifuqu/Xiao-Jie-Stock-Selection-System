# -*- coding: utf-8 -*-
"""tools/model_panel_run.py — 多模型共识面板手动运行器

用法示例：
    python tools/model_panel_run.py --code 600519            # 对单个代码跑 3 家模型表决
    python tools/model_panel_run.py --all-p5                 # 对今日 P5 名单逐只表决
    python tools/model_panel_run.py --code 600519 --dry      # 不联网，确定性桩（全 watch）
    python tools/model_panel_run.py --all-p5 --min-buy 2 --small-max 40 --no-write

说明：达 buy（≥min_buy 家判定小仓位买入）即写模拟买入到
data/runtime/agent/panel_paper.jsonl（advisory，绝不真实下单）。
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)


def _dry_caller(model):
    return {"model": model, "ok": True,
            "text": '{"action":"watch","position_pct":0,"confidence":50,"reason":"dry-run"}'}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--code", action="append", default=[], help="股票代码（可多次）")
    ap.add_argument("--all-p5", action="store_true", help="对今日 P5 名单逐只表决")
    ap.add_argument("--models", default=None, help="逗号分隔的模型名（默认 3 家）")
    ap.add_argument("--min-buy", type=int, default=None, help="达买入所需票数（默认 2）")
    ap.add_argument("--small-max", type=int, default=None, help="小仓位上限%%（默认 40）")
    ap.add_argument("--dry", action="store_true", help="不联网，确定性桩（全 watch）")
    ap.add_argument("--no-write", action="store_true", help="不写纸面账本")
    args = ap.parse_args()

    from core.agent import model_panel

    cases = []
    if args.all_p5:
        try:
            import agent_worker as W
            cases.extend(W._p5_candidates())
        except Exception as e:
            print(f"[WARN] 读取 P5 名单失败: {e}")
    for c in args.code:
        cases.append({"code": c})

    if not cases:
        print("请用 --code 或 --all-p5 指定标的")
        return 2

    models = [m.strip() for m in args.models.split(",")] if args.models else None
    caller = _dry_caller if args.dry else None

    out = []
    for case in cases:
        p = model_panel.panel_decision(case, caller=caller, models=models,
                                       min_buy_votes=args.min_buy, small_max=args.small_max)
        rec = {
            "code": p.get("code"), "name": p.get("name"),
            "decision": p.get("decision"), "approvals": p.get("approvals"),
            "position_pct": p.get("position_pct"),
            "votes": [{"model": v.get("model"), "action": v.get("action"),
                       "pos": v.get("position_pct"), "ok": v.get("ok"), "err": v.get("error")}
                      for v in p.get("votes") or []],
        }
        if p.get("decision") == "buy":
            sim = model_panel.simulate_panel_buy(case, p, write=not args.no_write)
            rec["simulated"] = bool(sim.get("ok"))
            rec["entry_price"] = (sim.get("row") or {}).get("entry_price") if sim.get("ok") else None
        out.append(rec)

    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
