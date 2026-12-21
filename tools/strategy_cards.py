# -*- coding: utf-8 -*-
"""生成 70 条策略卡片 JSON 与 Markdown 目录。"""
import argparse, json
from pathlib import Path
from core.observation.strategy_cards import (
    build_strategy_cards, save_cards, render_cards_markdown, load_state_stats,
)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stats-json", default="")
    ap.add_argument("--out-json", default="data/runtime/state/strategy_cards.json")
    ap.add_argument("--out-md", default="docs/STRATEGY_CARDS.md")
    a = ap.parse_args()
    stats, as_of = load_state_stats()
    if a.stats_json and Path(a.stats_json).exists():
        extra = json.loads(Path(a.stats_json).read_text(encoding="utf-8"))
        for k, v in (extra or {}).items():
            if isinstance(v, dict):
                stats.setdefault(str(k).upper(), {}).update(v)
    cards = build_strategy_cards(stats=stats)
    save_cards(cards, Path(a.out_json))
    md = render_cards_markdown(cards, stats_as_of=as_of)
    Path(a.out_md).write_text(md, encoding="utf-8", newline="\n")
    print(json.dumps({"ok": True, "count": len(cards), "out_json": a.out_json, "out_md": a.out_md,
                      "allowed": sum(1 for c in cards if c["paper_buy_allowed"])}, ensure_ascii=False))

if __name__ == "__main__":
    main()
