# -*- coding: utf-8 -*-
"""tools/exit_gate_shadow_diff.py — exit 闸 shadow 差集对比（只读；不改交易行为）

背景：paper_trading.day_exit_mode 默认 shadow —— 当日跌幅/涨幅线触发时，只把"若执行会在何价卖出"
写进 data/runtime/observability/day_line_shadow.jsonl，**不真的卖**。本工具只读这份账本，回答：
"如果把 day_exit_mode 从 shadow 切到 enforce，会多卖多少笔？卖点之后是卖早了还是帮到了？"

记录类型（同文件混合）：
  1) 触发记录（无 type）：{trade_date, code, name, line(DAY_DROP/DAY_RISE), trigger_px, price, pre_close, pnl_pct_at_trigger}
  2) 盘后复盘（type=daily_review）：{line, trigger_px, close_or_exit_px, delta_vs_trigger_pct, would_have_missed_recovery}
     would_have_missed_recovery=True ≈ 卖出后价格又回到触发价同向 → 卖早了。

判据（每 line）：
  - missed_recovery_rate 高 → 这条线卖太早 → 不建议 enforce（甚至考虑删）。
  - missed_recovery_rate 低 → 这条线起到了保护/止盈作用 → 可考虑 enforce。
  - 复盘样本不足 → 结论"先攒"，保持 shadow。

红线：只读文件 + 只把报告写到 data/runtime/observability/；不写库、不改任何交易参数、不下单。

用法：
  python tools\\exit_gate_shadow_diff.py
  python tools\\exit_gate_shadow_diff.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from typing import Any, Dict, List

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OBS_DIR = os.path.join(_ROOT, "data", "runtime", "observability")
DAY_LINE = os.path.join(OBS_DIR, "day_line_shadow.jsonl")
TIME_STOP = os.path.join(OBS_DIR, "time_stop_shadow.jsonl")

MIN_REVIEW_SAMPLE = 20  # 复盘样本少于这个数 → 结论"先攒"


def _load_jsonl(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return out
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return out


def _mean(xs: List[float]) -> float | None:
    return round(sum(xs) / len(xs), 2) if xs else None


def analyze(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    triggers = [r for r in records if r.get("type") != "daily_review"]
    reviews = [r for r in records if r.get("type") == "daily_review"]

    per_line: Dict[str, Any] = {}
    for line in ("DAY_DROP", "DAY_RISE"):
        trg = [r for r in triggers if str(r.get("line")) == line]
        # 去重（同票同日同线，引擎本就只记一次，这里稳妥再兜一次）
        seen = set()
        dedup = []
        for r in trg:
            k = (str(r.get("trade_date")), str(r.get("code")), line)
            if k in seen:
                continue
            seen.add(k)
            dedup.append(r)
        pnl = [float(r.get("pnl_pct_at_trigger")) for r in dedup
               if r.get("pnl_pct_at_trigger") is not None]
        rv = [r for r in reviews if str(r.get("line")) == line]
        missed = [1.0 if r.get("would_have_missed_recovery") else 0.0 for r in rv]
        deltas = [float(r.get("delta_vs_trigger_pct")) for r in rv
                  if r.get("delta_vs_trigger_pct") is not None]
        n_rv = len(rv)

        if n_rv == 0:
            verdict = "样本不足（只有触发、无盘后复盘）→ 先攒，保持 shadow"
        elif n_rv < MIN_REVIEW_SAMPLE:
            verdict = f"复盘样本不足（{n_rv}/{MIN_REVIEW_SAMPLE}）→ 先攒，保持 shadow"
        else:
            rate = sum(missed) / n_rv
            if rate >= 0.5:
                verdict = "卖早了（多数会错失反弹/续涨）→ 不建议 enforce，甚至考虑删"
            elif rate <= 0.2:
                verdict = "起到了保护/止盈作用 → 可考虑 enforce（仍需成本/滑点复核）"
            else:
                verdict = "中性/观望（卖早与帮到接近）"

        per_line[line] = {
            "would_be_extra_sells": len(dedup),
            "pnl_at_trigger_mean": _mean(pnl),
            "pnl_at_trigger_min": round(min(pnl), 2) if pnl else None,
            "pnl_at_trigger_max": round(max(pnl), 2) if pnl else None,
            "reviews": n_rv,
            "missed_recovery_rate": round(sum(missed) / n_rv, 3) if n_rv else None,
            "delta_vs_trigger_mean": _mean(deltas),
            "verdict": verdict,
        }

    total_extra = sum(per_line[l]["would_be_extra_sells"] for l in per_line)
    total_reviews = len(reviews)
    if total_reviews < MIN_REVIEW_SAMPLE:
        global_verdict = (f"复盘样本合计 {total_reviews}，低于门槛 {MIN_REVIEW_SAMPLE} → "
                          "结论：先攒样本，day_exit_mode 保持 shadow")
    else:
        global_verdict = "复盘样本达到门槛，见上方逐线判定"

    ts_n = len(_load_jsonl(TIME_STOP))
    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "day_line_file": os.path.relpath(DAY_LINE, _ROOT),
        "total_records": len(records),
        "total_triggers_would_be_extra_sells": total_extra,
        "total_reviews": total_reviews,
        "time_stop_shadow_records": ts_n,
        "global_verdict": global_verdict,
        "per_line": per_line,
    }


def render_markdown(rep: Dict[str, Any]) -> str:
    L = []
    L.append("# exit 闸 shadow 差集对比（只读）")
    L.append("")
    L.append(f"- 生成时间：{rep['generated_at']}")
    L.append(f"- 数据文件：`{rep['day_line_file']}`")
    L.append(f"- 触发记录（若切换会多卖）：{rep['total_triggers_would_be_extra_sells']} 笔")
    L.append(f"- 盘后复盘记录：{rep['total_reviews']} 条（门槛 {MIN_REVIEW_SAMPLE}）")
    L.append(f"- 结论：{rep['global_verdict']}")
    L.append("")
    L.append("| 线 | 多卖笔数 | 触发时盈亏均值 | 复盘数 | 卖早率 | 卖点后Δ均值 | 判定 |")
    L.append("|---|---|---|---|---|---|---|")
    for line, s in rep["per_line"].items():
        L.append("| {line} | {w} | {pnl} | {rv} | {mr} | {d} | {v} |".format(
            line=line, w=s["would_be_extra_sells"], pnl=s["pnl_at_trigger_mean"],
            rv=s["reviews"],
            mr=s["missed_recovery_rate"] if s["missed_recovery_rate"] is not None else "-",
            d=s["delta_vs_trigger_mean"] if s["delta_vs_trigger_mean"] is not None else "-",
            v=s["verdict"]))
    L.append("")
    L.append("> 只读结论；是否切 enforce 见 docs/EXIT_GATE_SWITCH_RUNBOOK.md，不在本工具里改。")
    return "\n".join(L)


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="exit 闸 shadow 差集对比（只读）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--out", default="", help="额外写报告到此路径（默认不写盘，仅打印）")
    args = ap.parse_args(argv)

    rep = analyze(_load_jsonl(DAY_LINE))
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(render_markdown(rep))
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(render_markdown(rep))
        print(f"\n[saved] {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
