# -*- coding: utf-8 -*-
"""tools/panel_bridge_selftest.py — 面板交接队列→模拟盘 桥接离线自测

不触发真实下单引擎：monkeypatch core.paper_trading.engine.on_signals，
验证桥接把 agent 交接队列正确读入、传实时价、按 (panel) 池调用引擎、归档清空。
台账路径全部指向临时目录。
"""
import os
import sys
import json
import shutil
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0
FAILS = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILS.append(f"{name} {detail}")
        print(f"  [FAIL] {name}  {detail}")


def section(t):
    print(f"\n== {t} ==")


def main():
    tmp = tempfile.mkdtemp(prefix="panel_bridge_test_")
    try:
        import core.paper_trading.panel_bridge as PB
        PB.PANEL_QUEUE_PATH = os.path.join(tmp, "panel_paper_queue.jsonl")
        PB.PROCESSED_PATH = os.path.join(tmp, "panel_paper_queue.processed.jsonl")

        # 写两行交接（字段须对齐模拟盘信号行）
        rows = [
            {"trade_date": "20261216", "代码": "600801", "名称": "华新建材", "现价": 27.32,
             "综合分": 83.4, "战法": "多模型共识面板(advisory)", "建议仓位": "20%",
             "执行层级": "A", "pool_tier": "main", "panel_decision": "buy",
             "panel_approvals": 2, "panel_min_buy_votes": 2, "panel_position_pct": 20},
            {"trade_date": "20261216", "代码": "600690", "名称": "海尔智家", "现价": 23.7,
             "综合分": 79.1, "战法": "多模型共识面板(advisory)", "建议仓位": "15%",
             "执行层级": "A", "pool_tier": "main", "panel_decision": "buy",
             "panel_approvals": 2, "panel_min_buy_votes": 2, "panel_position_pct": 15},
        ]
        with open(PB.PANEL_QUEUE_PATH, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

        # 桩：替换引擎 on_signals，记录被调用与入参
        captured = {}

        def fake_on_signals(pool_key, passed_rows, *a, **k):
            captured["pool"] = pool_key
            captured["rows"] = passed_rows
            return {"pool": pool_key, "bought": len(passed_rows), "skipped": 0, "reason": "OK"}

        import core.paper_trading.engine as ENG
        orig = ENG.on_signals
        ENG.on_signals = fake_on_signals
        try:
            # 实时价桩：600801 用 27.5，600690 无价（应用交接价）
            def price_lookup(codes):
                return {"600801": 27.50}

            out = PB.consume_panel_queue(price_lookup=price_lookup, enabled_check=lambda: True)
            check("消费执行并送达引擎", captured.get("pool") == "panel" and len(captured.get("rows") or []) == 2)
            check("panel 池传入", out and out.get("reason") == "OK")
            # 实时价覆盖：有价用实时价，无价用交接价
            by_code = {r["代码"]: r["现价"] for r in captured["rows"]}
            check("实时价覆盖 600801→27.5", by_code.get("600801") == 27.5, by_code)
            check("无实时价沿用交接价 600690→23.7", by_code.get("600690") == 23.7, by_code)
            # 归档清空
            check("交接队列已删除", not os.path.exists(PB.PANEL_QUEUE_PATH))
            check("processed 已归档 2 行",
                  os.path.exists(PB.PROCESSED_PATH) and
                  sum(1 for _ in open(PB.PROCESSED_PATH, encoding="utf-8")) == 2)
        finally:
            ENG.on_signals = orig

        # 空队列→None
        check("空队列返回 None", PB.consume_panel_queue(enabled_check=lambda: True) is None)
        # 未启用→None
        with open(PB.PANEL_QUEUE_PATH, "w", encoding="utf-8") as f:
            f.write(json.dumps(rows[0], ensure_ascii=False) + "\n")
        check("模拟盘未启用→返回 None", PB.consume_panel_queue(enabled_check=lambda: False) is None)

        print("\n" + "=" * 60)
        print(f"panel_bridge 自测: PASS={PASS} FAIL={FAIL}")
        if FAILS:
            for f in FAILS:
                print("  -", f)
        print("=" * 60)
        return 0 if FAIL == 0 else 1
    except Exception:
        traceback.print_exc()
        print("自测异常")
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
