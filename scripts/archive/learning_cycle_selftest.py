# -*- coding: utf-8 -*-
"""tools/learning_cycle_selftest.py — 自我进化夜间学习循环 离线自测

临时 DuckDB + 临时 JSON 路径，不碰生产；覆盖：
- 决策入库（自思考/面板）幂等
- 结果回填（fake 价格源）
- 归因汇总
- 受控提案（幅度上限 + 最小样本门槛）
- 影子对比（冠军 vs 挑战者，含 should_promote 判定）
- 漂移阈值
- 端到端 run_nightly
退出码 0=全过。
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
    tmp = tempfile.mkdtemp(prefix="learning_test_")
    try:
        import core.agent.decision_log_db as DL
        import core.agent.proposal as P
        import core.agent.shadow_compare as SC
        import core.agent.learning as L
        import core.agent.guardrails as G
        from core.agent import decision as D

        DL.AGENT_DIR = tmp
        DL.DB_PATH = os.path.join(tmp, "decisions.duckdb")
        P.PROPOSALS_PATH = os.path.join(tmp, "proposals.json")
        SC.LEARNING_STATE_PATH = os.path.join(tmp, "learning_state.json")
        G.EVENTS_PATH = os.path.join(tmp, "events.jsonl")
        import core.agent.shadow_gate as SG
        import core.agent.regime_link as RL
        SG.STATE_PATH = os.path.join(tmp, "shadow_gate_state.json")
        SG.OVERRIDE_PATH = os.path.join(tmp, "config_override.json")
        RL.ADVISORY_PATH = os.path.join(tmp, "regime_advisory.json")

        # 25 个 buy 决策（不同代码 → 不同 decision_id），策略 S1 / regime range
        decisions = []
        for i in range(25):
            code = f"{100000 + i:06d}"
            d = D.build_decision(
                code=code, name=f"票{i}", pool="p3", strategy="S1", action="buy",
                raw_confidence=80, horizon_days=3, regime="range", position_pct=20,
                evidence=[{"field": "score", "value": 80}, {"field": "pct_chg", "value": 1.5}],
            )
            decisions.append(d)

        # ---------- 入库存(幂等) ----------
        section("decision_log_db（入库幂等 + 回填 + 归因）")
        n1 = DL.sync_agent_ledger(decisions=decisions)
        check("入库 25 条", n1 == 25, n1)
        n2 = DL.sync_agent_ledger(decisions=decisions)  # 重复
        stats_after_dup = DL.table_stats()
        check("重复入库按 decision_id 去重（总数仍 25）", stats_after_dup["total"] == 25, stats_after_dup)

        # 真实信号派生：给一个不存在的快照路径 → 快速返回 0
        n_sig = DL.ingest_signal_log(snapshot_path=os.path.join(tmp, "none.duckdb"))
        check("无快照派生 0（不误伤）", n_sig == 0)

        # 回填：fake 价格源，所有 buy 正收益 → hit True
        def pos_ps(code, after, la=0):
            return [10.0, 10.5, 11.0, 12.0, 11.5]  # t1=5%, t3=20%

        n_eval = DL.evaluate_outcomes(price_source=pos_ps, snapshot_path=os.path.join(tmp, "none.duckdb"))
        check("回填 25 条", n_eval == 25, n_eval)
        agg = DL.summary()
        key = "S1|range|buy"
        check("归因含 S1|range|buy", key in agg, list(agg.keys()))
        check("归因 n=25 且胜率100%", agg.get(key, {}).get("n") == 25 and agg.get(key, {}).get("win_rate_pct") == 100.0)

        # ---------- 受控提案（幅度 + 门槛） ----------
        section("proposal（受控幅度 + 最小样本）")
        props = P.build_proposals(agg, min_sample=20, max_step=0.10)
        check("产出 1 条提案", len(props) == 1, len(props))
        if props:
            cm = props[0]["clamped_mult"]
            check("系数被夹到 ≤1.10（±10%上限）", 1.0 <= cm <= 1.1001, cm)
            check("提案方向 up", props[0]["direction"] == "up")
        # 小样本不提案
        small = {"S9|range|buy": {"n": 10, "win_rate_pct": 90.0, "avg_ret_pct_t3": 3.0}}
        check("样本不足(10<20)不提案", P.build_proposals(small, min_sample=20) == [])
        # 直接越界输入：胜率90% → 目标1.35 → 夹到1.10
        big = {"S8|range|buy": {"n": 40, "win_rate_pct": 90.0}}
        bp = P.build_proposals(big, min_sample=20, max_step=0.10)
        check("90%胜率目标1.35 但夹到1.10", bp and abs(bp[0]["clamped_mult"] - 1.10) < 1e-6, bp)

        pol = P.proposals_to_policy(props)
        check("提案→挑战者策略 weight_mult S1=1.10", pol.get("weight_mult", {}).get("S1") == 1.1, pol)

        # ---------- 影子对比（晋级判定） ----------
        section("shadow_compare（冠军 vs 挑战者）")
        # 构造：10 个高置信命中 + 10 个低置信未命中
        recs = [{"action": "buy", "confidence": 80, "score": 60, "strategy": "S1", "t3_ret": 5.0, "hit": True} for _ in range(10)]
        recs += [{"action": "buy", "confidence": 40, "score": 60, "strategy": "S1", "t3_ret": -2.0, "hit": False} for _ in range(10)]
        champ = {"min_confidence": 0, "min_score": 0, "weight_mult": {}}
        chall = {"min_confidence": 60, "min_score": 0, "weight_mult": {}}
        rc = SC.compare(recs, champ, chall, min_sample=5, margin_pct=5.0)
        check("挑战者靠门槛筛掉弱票后胜率更高→可晋级", rc.get("decision") is True, rc)
        check("冠军样本20/挑战者样本10", rc["champion"]["n_taken"] == 20 and rc["challenger"]["n_taken"] == 10)
        rc2 = SC.compare(recs, champ, chall, min_sample=30, margin_pct=5.0)
        check("样本不足(挑战者10<30)→不晋级", rc2.get("decision") is False, rc2.get("reason"))

        # ---------- 漂移 ----------
        section("漂移阈值")
        d1 = L._drift_check(recs)  # 样本20
        check("漂移结构完整", "drift" in d1)
        d2 = L._drift_check(recs[:10])  # <20
        check("样本不足不判漂移", d2.get("drift") is False, d2.get("reason"))

        # ---------- 影子门禁 + regime 联动 ----------
        section("shadow_gate + regime_link")
        for i in range(20):
            SG.record_shadow_day(d8=f"202601{i+1:02d}", excess_pct=0.8, win_rate_pct=60, n=20, note="test")
        st = SG.status()
        check("影子满20日→eligible", bool(st.get("eligible")), st.get("status"))
        check("影子进度=100%", st.get("progress_pct") == 100.0, st.get("progress_pct"))
        bad = SG.apply({"x": 1}, confirm="WRONG")
        check("错令牌→拒绝", bad.get("ok") is False, bad.get("reason"))
        ok = SG.apply({"strategy_weight_mult": {"S1": 1.1}}, confirm=SG.expected_token())
        check("正确令牌+eligible→写覆盖文件", ok.get("ok") is True and os.path.exists(SG.OVERRIDE_PATH), ok)
        adv = RL.build_advisory(regime="range", proposals=props, shadow=SG.status())
        RL.save_advisory(adv)
        check("regime advisory can_apply=True(已eligible)", (adv.get("advisory") or {}).get("can_apply") is True)
        check("regime advisory 落盘", os.path.exists(RL.ADVISORY_PATH))

        # ---------- 端到端 run_nightly ----------
        section("learning.run_nightly（端到端）")
        # 用新库重跑，避免上面已评估的数据干扰“新评估”计数判断（这里只校验结构与落盘）
        out = L.run_nightly(decisions=decisions, price_source=pos_ps,
                            snapshot_path=os.path.join(tmp, "none.duckdb"))
        steps = out.get("steps") or {}
        check("run_nightly 返回 sync/evaluate/attribution/proposals/shadow_compare/drift",
              all(k in steps for k in ("sync", "evaluate", "attribution", "proposals", "shadow_compare", "drift")))
        check("proposals 落盘存在", os.path.exists(P.PROPOSALS_PATH))
        check("learning_state 落盘存在", os.path.exists(SC.LEARNING_STATE_PATH))
        check("table 统计存在", (out.get("table") or {}).get("total", 0) >= 25, out.get("table"))

        print("\n" + "=" * 60)
        print(f"learning_cycle 自测: PASS={PASS} FAIL={FAIL}")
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
