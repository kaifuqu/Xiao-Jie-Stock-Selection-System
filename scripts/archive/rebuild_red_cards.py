# -*- coding: utf-8 -*-
"""
tools/rebuild_red_cards.py — 用修复后的聚合口径重建红牌表（一次性 / 可按需重跑）

【为什么需要这个工具】
2026-11-30 以前，红牌表是把 signal_log.strategy_ids 按逗号 split 后按「碎片」分桶
统计出来的（'"P5-13C"' / '["P5-12A"' …），且裸号跨代际混账（旧 08 与新 08 同桶）。
现在聚合层已归一到现行编号，红牌表必须重算一次才有可信基线 —— 旧表的 8 条红牌
数字（-2.30% 等）与新口径不可横比。

【做什么】
1. 用同一份（修复后的）回测/体检数据跑 go_live_gate.evaluate；
2. 落盘 go_live_gate.json（带 strategy_id_era=current）；
3. 打印重建前后的红牌集合对账，便于人工确认。

【不做】
不改任何交易参数、不改战法、不删历史（只覆盖状态 JSON）。

用法：
    python tools/rebuild_red_cards.py            # 干跑，只打印不落盘
    python tools/rebuild_red_cards.py --apply    # 落盘覆盖 go_live_gate.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _load_old_red_ids() -> list:
    try:
        import core.red_card_gate as rcg

        return sorted(rcg.load_red_card_ids(force=True))
    except Exception:
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="重建红牌表（代际归一后口径）")
    ap.add_argument("--apply", action="store_true", help="落盘覆盖 go_live_gate.json")
    ap.add_argument("--pool", default=None, help="仅评估某池（默认全池）")
    args = ap.parse_args(argv)

    old_ids = _load_old_red_ids()
    print("[rebuild_red_cards] 旧红牌集合（折算后）:", old_ids)

    from data.db_core import get_write_conn
    from core.go_live_gate import evaluate
    import core.go_live_gate as glg

    try:
        with get_write_conn() as con:
            verdict = evaluate(con, pool=args.pool)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "already open" in msg or "另一个程序" in msg or "Cannot open file" in msg:
            print(
                "[rebuild_red_cards] 主库被占用，无法打开写连接。\n"
                "  守护进程（auto_sniper_daemon）正在持有 quant_data.duckdb。\n"
                "  请先停守护进程（或等收盘后无人扫描时）再跑本工具：\n"
                "    · 停：结束 _pyenv\\python311 下持有主库的 python 进程\n"
                "    · 再：python tools/rebuild_red_cards.py --apply"
            )
            return 3
        raise

    new_reds = verdict.get("red_cards") or []
    new_ids = sorted({str(c.get("strategy_id") or "") for c in new_reds if c.get("strategy_id")})
    print(f"[rebuild_red_cards] 新红牌 {len(new_reds)} 条 | 编号: {new_ids}")
    print(f"[rebuild_red_cards] allowed={verdict.get('allowed')} | era={verdict.get('strategy_id_era')}")
    for c in new_reds:
        print("  · %-8s n=%-4s 期望=%+.2f%%/笔 胜率=%.1f%%" % (
            c.get("strategy_id"), c.get("n"), float(c.get("avg_pnl_pct") or 0.0),
            float(c.get("win_rate") or 0.0),
        ))

    if not args.apply:
        print("\n[干跑] 未落盘。确认无误后加 --apply 覆盖 go_live_gate.json。")
        return 0

    path = glg.save_verdict(verdict)
    print(f"\n[已落盘] {path}")

    import core.red_card_gate as rcg

    rcg._MEMO.update(mtime=None, ids=frozenset(), loaded_at=0.0)
    live_ids = sorted(rcg.load_red_card_ids(force=True))
    print(f"[对账] 闸门实际加载: {live_ids}")
    if live_ids == new_ids:
        print("[对账] ✓ 闸门加载集合 == 新红牌集合")
    else:
        print(f"[对账] ✗ 不一致：闸门={live_ids} 新表={new_ids}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
