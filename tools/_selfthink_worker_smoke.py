# -*- coding: utf-8 -*-
"""tools/_selfthink_worker_smoke.py — agent_worker 自思考任务接入冒烟测试（离线、临时目录）"""
import os
import sys
import json
import shutil
import tempfile
import traceback
from datetime import datetime, timedelta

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


def main():
    tmp = tempfile.mkdtemp(prefix="selfthink_worker_")
    try:
        import agent_worker as W
        import core.agent.decision as D
        import core.agent.outcome as O
        import core.agent.memory as M
        import core.agent.observer as V
        import core.agent.guardrails as G

        # 隔离路径到临时目录
        D.AGENT_DIR = tmp; D.DECISIONS_PATH = os.path.join(tmp, "decisions.jsonl")
        O.AGENT_DIR = tmp; O.OUTCOMES_PATH = os.path.join(tmp, "outcomes.jsonl"); O.REPORTS_DIR = os.path.join(tmp, "reports")
        M.AGENT_DIR = tmp; M.MEMORY_PATH = os.path.join(tmp, "case_memory.jsonl")
        V.AGENT_DIR = tmp; V.PLANS_DIR = os.path.join(tmp, "plans")
        G.AGENT_DIR = tmp; G.EVENTS_PATH = os.path.join(tmp, "guardrails_events.jsonl")
        W.AGENT_DIR = tmp; W.STATE_PATH = os.path.join(tmp, "worker_state.json"); W.REPORTS_DIR = os.path.join(tmp, "reports")
        # 不读生产库：stub 掉 regime 读取
        W._self_think_regime = lambda: {"regime": "震荡市"}

        # 1) TASKS 已登记
        for t in ("self_think_morning", "self_think_decide", "self_think_nightly"):
            check(f"TASKS 含 {t}", t in W.TASKS)
        # 2) 到点调度时间正确（取一个工作日）
        now = datetime.now(W.BJ_TZ)
        monday = now + timedelta(days=(7 - now.weekday()) % 7)
        def at(hh, mm):
            return monday.replace(hour=hh, minute=mm, second=0, microsecond=0)
        check("_due morning 08:55", W._due("self_think_morning", at(8, 55)) is True)
        check("_due decide 08:58", W._due("self_think_decide", at(8, 58)) is True)
        check("_due nightly 21:05", W._due("self_think_nightly", at(21, 5)) is True)
        check("_due morning 08:56 false", W._due("self_think_morning", at(8, 56)) is False)

        # 3) P5 候选映射（读真实 p5_last_session.json，只读）
        cands = W._p5_candidates()
        check("_p5_candidates 非空", len(cands) >= 1, f"n={len(cands)}")
        if cands:
            c0 = cands[0]
            check("候选项字段完整", {"code", "name", "score", "pct_chg"} <= set(c0.keys()), str(c0))
            check("名称去掉了 emoji 前缀", not c0["name"].startswith("🐎") and not c0["name"].startswith("🐘") and not c0["name"].startswith("🦍"))

        # 4) 通过 run_task 跑三个任务（force=True，写临时目录）
        r1 = W.run_task("self_think_morning", force=True)
        check("晨会任务 ok", r1.get("ok") is True and "watchlist" in r1 and "regime" in r1, str(r1))
        r2 = W.run_task("self_think_decide", force=True)
        check("决策任务 ok 且产出决策", r2.get("ok") is True and r2.get("n", 0) >= 1 and any(d.get("valid") for d in r2.get("decisions", [])), str(r2)[:200])
        r3 = W.run_task("self_think_nightly", force=True)
        check("夜间反思任务 ok", r3.get("ok") is True and "new_evaluated" in r3, str(r3))

        # 5) 幂等：同 key 再跑应被跳过（用非 force）
        key_state = W._load_state().get("done", {})
        check("worker_state 有 done 记录", len(key_state) >= 3, f"n={len(key_state)}")

        # 6) 生产台账目录未被写入 decisions.jsonl 等（仍不存在于生产）
        prod = os.path.join(ROOT, "data", "runtime", "agent")
        check("生产目录无 decisions.jsonl", not os.path.exists(os.path.join(prod, "decisions.jsonl")))
        check("生产目录无 case_memory.jsonl", not os.path.exists(os.path.join(prod, "case_memory.jsonl")))
        check("生产目录无 outcomes.jsonl", not os.path.exists(os.path.join(prod, "outcomes.jsonl")))
        check("生产目录无 plans/", not os.path.exists(os.path.join(prod, "plans")))

        print("\n" + "=" * 60)
        print(f"worker 接入冒烟: PASS={PASS} FAIL={FAIL}")
        if FAILS:
            for f in FAILS:
                print("  -", f)
        print("=" * 60)
        return 0 if FAIL == 0 else 1
    except Exception:
        traceback.print_exc()
        print("冒烟测试异常")
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
