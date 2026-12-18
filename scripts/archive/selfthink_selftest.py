# -*- coding: utf-8 -*-
"""tools/selfthink_selftest.py — 自思考闭环离线自测

- 所有台账路径 monkeypatch 到临时目录（不碰生产 data/）。
- 覆盖 decision / outcome / memory / regime_policy / deliberation / observer /
  guardrails / self_think 八个模块的核心行为。
- 退出码 0=全过，1=有失败。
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


def section(title):
    print(f"\n== {title} ==")


def main():
    tmp = tempfile.mkdtemp(prefix="selfthink_test_")
    try:
        # ---- 引入 + 隔离路径 ----
        import core.agent.decision as D
        import core.agent.outcome as O
        import core.agent.memory as M
        import core.agent.observer as V
        import core.agent.guardrails as G
        import core.agent.regime_policy as R
        import core.agent.deliberation as DL
        import core.agent.self_think as ST

        D.AGENT_DIR = tmp
        D.DECISIONS_PATH = os.path.join(tmp, "decisions.jsonl")
        O.AGENT_DIR = tmp
        O.OUTCOMES_PATH = os.path.join(tmp, "outcomes.jsonl")
        O.REPORTS_DIR = os.path.join(tmp, "reports")
        M.AGENT_DIR = tmp
        M.MEMORY_PATH = os.path.join(tmp, "case_memory.jsonl")
        V.AGENT_DIR = tmp
        V.PLANS_DIR = os.path.join(tmp, "plans")
        G.AGENT_DIR = tmp
        G.EVENTS_PATH = os.path.join(tmp, "guardrails_events.jsonl")

        # ================= decision =================
        section("decision（结构化决策 + 置信度校准 + 台账）")
        check("证据0条→置信度上限0", D.calibrated_confidence(95, 0) == 0)
        check("证据1条→上限55", D.calibrated_confidence(95, 1) == 55)
        check("证据2条→上限70", D.calibrated_confidence(95, 2) == 70)
        check("证据3条→上限82", D.calibrated_confidence(95, 3) == 82)
        check("证据≥4→上限90", D.calibrated_confidence(100, 4) == 90)
        check("低于上限不抬高", D.calibrated_confidence(40, 5) == 40)

        bd = D.build_decision(
            code="000700.SZ", name="模塑科技", pool="p3", strategy="主升",
            action="buy", raw_confidence=85, horizon_days=3, regime="range",
            position_pct=20,
            evidence=[{"field": "score", "value": 84}, {"field": "pct_chg", "value": 2.1}],
        )
        check("build_decision 校准置信度=70", bd["confidence"] == 70)
        check("validate 合法决策通过", D.validate_decision(bd) == (True, []))
        ok, errs = D.validate_decision({"code": "x", "action": "buy", "position_pct": 10,
                                        "confidence": 50, "evidence": [], "horizon_days": 3})
        check("无 evidence 判非法", (not ok) and any("evidence" in e for e in errs), errs)
        ok2, _ = D.validate_decision({**bd, "action": "moon"})
        check("非法 action 判非法", not ok2)
        ok3, _ = D.validate_decision({**bd, "position_pct": 150})
        check("仓位越界判非法", not ok3)

        raised = False
        try:
            D.emit_decision({"code": "x"}, strict=True)
        except ValueError:
            raised = True
        check("strict 模式非法决策抛错", raised)

        D.emit_decision(bd)
        D.emit_decision({**bd, "action": "moon"})  # 非法 → 不写
        rows = D.read_decisions(100)
        check("合法决策写入台账(且非法没写进来)", len(rows) == 1 and rows[0]["code"] == "000700.SZ")

        # ================= outcome =================
        section("outcome（结果回流 + 反思）")
        fr = O.compute_forward_returns([10.0, 10.5, 10.8, 11.0], horizons=(1, 3, 5))
        check("前瞻收益 T+1=5.0", abs(fr.get(1, 0) - 5.0) < 1e-6)
        check("前瞻收益 T+3=10.0", abs(fr.get(3, 0) - 10.0) < 1e-6)
        check("数据不足的 T+5 不出现", 5 not in fr)

        check("buy 涨→对", O.judge_outcome("buy", {3: 5.0}, 3)["hit"] is True)
        check("buy 跌→错", O.judge_outcome("buy", {3: -2.0}, 3)["hit"] is False)
        check("avoid 跌→对", O.judge_outcome("avoid", {3: -2.0}, 3)["hit"] is True)
        check("avoid 涨→错", O.judge_outcome("avoid", {3: 2.0}, 3)["hit"] is False)
        check("watch 横盘→对", O.judge_outcome("watch", {3: 1.5}, 3)["hit"] is True)
        check("watch 单边→错", O.judge_outcome("watch", {3: 8.0}, 3)["hit"] is False)
        check("horizon 缺数→退化到可用最大", O.judge_outcome("buy", {1: 2.0}, 5)["horizon_used"] == 1)

        def ps(code, after_date, la=0):
            return [10.0, 10.5, 11.0, 12.0, 11.5]  # T+1=5%, T+3=20%

        ev = O.eval_decision({"code": "000700.SZ", "ts": "2026-12-15 10:00:00",
                              "action": "buy", "horizon_days": 3, "strategy": "主升",
                              "regime": "range"}, price_source=ps)
        check("eval_decision buy→hit", ev["hit"] is True and abs(ev["ret_pct"] - 20.0) < 1e-6)

        ds_for_reflect = [
            {"code": "000700.SZ", "ts": "2026-12-15 10:00:00", "action": "buy",
             "horizon_days": 3, "strategy": "主升", "regime": "range", "confidence": 70},
            {"code": "600177.SH", "ts": "2026-12-15 10:00:00", "action": "avoid",
             "horizon_days": 3, "strategy": "低吸", "regime": "range", "confidence": 55},
        ]
        summ = O.reflect(ds_for_reflect, price_source=ps, write=True)
        check("reflect 新评估2条", summ["new_evaluated"] == 2)
        check("reflect 返回 rows", len(summ.get("rows") or []) == 2)
        check("reflect 产出报告文件", bool(summ.get("report_path")) and os.path.exists(summ["report_path"]))
        agg = summ["aggregate"]
        check("reflect 聚合: 主升|range|buy 在", any("主升|range|buy" in k for k in agg))
        summ2 = O.reflect(ds_for_reflect, price_source=ps, write=True)
        check("重复 reflect 不重复打分", summ2["new_evaluated"] == 0)

        # ================= memory =================
        section("memory（案例记忆 / 相似形态检索）")
        M.clear_cases()
        M.add_case({"code": "A", "extra": {"score": 80, "pct_chg": 2.0, "volume_ratio": 1.1}},
                   {"hit": True, "ret_pct": 3.0})
        M.add_case({"code": "B", "extra": {"score": 20, "pct_chg": -5.0, "volume_ratio": 4.0}},
                   {"hit": False, "ret_pct": -2.0})
        sim = M.similar_cases({"score": 81, "pct_chg": 1.9, "volume_ratio": 1.2}, k=2)
        check("相似检索返回案例", len(sim) >= 1)
        check("最相似的是 A", sim and sim[0]["code"] == "A")
        s = M.summarize_cases(sim[:1])
        check("案例统计: 胜率100%", s["win_rate_pct"] == 100.0)
        mr = M.memory_retrieval({"extra": {"score": 80, "pct_chg": 2.0}}, k=3)
        check("memory_retrieval 结构完整", {"features", "cases", "summary"} <= set(mr.keys()))
        check("零向量检索返回空", M.similar_cases({"score": 0, "pct_chg": 0}, k=3, keys=("score", "pct_chg")) == [])

        # ================= regime_policy =================
        section("regime_policy（元控制器）")
        check("归一化 震荡市→range", R.normalize_regime("震荡市") == "range")
        check("归一化 牛市→trend", R.normalize_regime("牛市") == "trend")
        check("归一化 退潮→bear", R.normalize_regime("退潮") == "bear")
        check("归一化 冰点→panic", R.normalize_regime("冰点") == "panic")
        check("归一化 dict regime 多头→trend", R.normalize_regime({"regime": "多头"}) == "trend")
        check("归一化 未知→range", R.normalize_regime("随便") == "range")

        p_trend = R.policy_for_regime("牛市")
        check("trend 仓位上限80", p_trend["position_cap_pct"] == 80 and p_trend["allow_buy"] is True)
        p_panic = R.policy_for_regime("冰点")
        check("panic 上限10且不许买", p_panic["position_cap_pct"] == 10 and p_panic["allow_buy"] is False)
        p_up = R.policy_for_regime("震荡市", sentiment_state="冰点")
        check("情绪冰点→regime升级panic", p_up["regime"] == "panic")

        adj1 = R.apply_policy({"action": "buy", "position_pct": 100, "confidence": 80}, p_trend)
        check("仓位100%截断到trend上限80", adj1["position_pct"] == 80 and adj1["action"] == "buy")
        adj2 = R.apply_policy({"action": "buy", "position_pct": 30, "confidence": 80}, p_panic)
        check("panic下买入降级观望", adj2["action"] == "watch" and adj2["position_pct"] == 0)
        p_range = R.policy_for_regime("震荡市")
        adj3 = R.apply_policy({"action": "buy", "position_pct": 30, "confidence": 50}, p_range)
        check("置信度<门槛降级观望", adj3["action"] == "watch")
        adj4 = R.apply_policy({"action": "buy", "position_pct": 30, "confidence": 70}, p_range)
        check("置信度达标维持买入", adj4["action"] == "buy")

        # ================= deliberation =================
        section("deliberation（多智能体审议）")
        case_buy = {"code": "000700.SZ", "name": "模塑科技", "pool": "p3", "strategy": "主升",
                    "regime": "range", "score": 85, "pct_chg": 2.0, "volume_ratio": 1.5,
                    "mainline_score": 1.0}
        res = DL.deliberate(case_buy, use_llm=False, emit=False)
        check("模板提案可产出 buy", res["proposal"]["action"] == "buy")
        check("模板裁决为 buy", res["decision"]["action"] == "buy")
        check("决策含证据且 valid", res["decision"].get("_valid") is True and res["decision"].get("evidence"))

        # 反方 veto 降级
        cr = DL._template_critique({"pct_chg": 8.0, "volume_ratio": 6.0}, {"action": "buy"})
        check("反方识别追高/透支并 veto", cr["veto"] is True)
        ar = DL._template_arbiter({}, {"action": "buy", "position_pct": 25, "raw_confidence": 66}, cr)
        check("反方 veto → 裁决降为观望", ar["action"] == "watch" and ar["position_pct"] == 0)

        # 安全兜底：LLM 三者都返回 buy，但反方 veto → 强制 watch
        def fake_chat(role, system, user):
            if role == "proposal":
                return {"text": "{\"action\":\"buy\",\"position_pct\":40,\"raw_confidence\":80,\"invalidation\":\"x\",\"horizon_days\":3,\"reasons\":[\"r\"]}"}
            if role == "red_team":
                return {"text": "{\"objections\":[\"追高\"],\"veto\":true,\"severity\":\"high\"}"}
            return {"text": "{\"action\":\"buy\",\"position_pct\":50,\"raw_confidence\":90,\"invalidation\":\"x\",\"horizon_days\":3,\"verdict_reason\":\"llm\"}"}

        res2 = DL.deliberate(case_buy, chat_fn=fake_chat, use_llm=True, emit=False)
        check("反方veto时即使裁决想buy也强制gg观望", res2["decision"]["action"] == "watch")

        # _extract_json
        check("_extract_json 抽包裹文本", DL._extract_json("看这个：{\"a\":1} 完毕") == {"a": 1})

        # emit=False 不写台账
        n_before = len(D.read_decisions(1000))
        DL.deliberate(case_buy, use_llm=False, emit=False)
        check("emit=False 不落盘", len(D.read_decisions(1000)) == n_before)

        # ================= observer =================
        section("observer（晨会论点 + 晚间复盘）")
        plan = V.morning_plan("20261215", regime={"regime": "多头"}, sentiment="情绪偏暖",
                             watch_candidates=[{"code": "000700.SZ", "name": "模塑科技", "strategy": "主升", "score": 80},
                                               {"code": "000725.SZ", "name": "京东方A", "strategy": "低吸", "score": 66}],
                             save=True)
        check("晨会输出仓位上限80", plan["position_cap_pct"] == 80)
        check("晨会观察池2只", len(plan["watchlist"]) == 2)
        check("晨会文件落盘", os.path.exists(os.path.join(V.PLANS_DIR, "plan_20261215.json")))
        check("load_plan 可读回", (V.load_plan("20261215") or {}).get("date") == "20261215")

        review = V.evening_review(
            "20261215", plan=plan,
            decisions=[{"code": "000700.SZ"}, {"code": "600519.SH"}],
            outcomes=[{"hit": True}, {"hit": False}],
            save=True,
        )
        check("复盘: 计划内兑现1只", review["followed"] == ["000700.SZ"])
        check("复盘: 计划内未行动1只", review["missed"] == ["000725.SZ"])
        check("复盘: 计划外新增1只", review["unplanned"] == ["600519.SH"])
        check("复盘: 命中率50%", review["win_rate_pct"] == 50.0)
        check("复盘报告落盘", os.path.exists(os.path.join(V.PLANS_DIR, "review_20261215.md")))

        # ================= guardrails =================
        section("guardrails（冠军/挑战者 + 漂移 + 调参上限）")
        check("挑战者显著更强→晋升", G.should_promote({"win_rate_pct": 50, "n": 100}, {"win_rate_pct": 56, "n": 40})["promote"] is True)
        check("优势不足→不晋升", G.should_promote({"win_rate_pct": 50, "n": 100}, {"win_rate_pct": 52, "n": 40})["promote"] is False)
        check("挑战者样本不足→不晋升", G.should_promote({"win_rate_pct": 50, "n": 100}, {"win_rate_pct": 70, "n": 10})["promote"] is False)
        check("冠军无基线→不自动晋升", G.should_promote({}, {"win_rate_pct": 70, "n": 40})["promote"] is False)
        check("漂移: 下降15个pct→trigger", G.detect_drift(50, 35)["drift"] is True)
        check("漂移: 下降10个pct→不触发", G.detect_drift(50, 40)["drift"] is False)
        check("漂移: 近期样本不足→不判定", G.detect_drift(50, 30, recent_n=5)["drift"] is False)
        check("调参上限: 上升夹到+step", abs(G.clamp_adjustment(0.5, 0.9, max_step=0.1) - 0.6) < 1e-9)
        check("调参上限: 下降夹到-step", abs(G.clamp_adjustment(0.5, 0.3, max_step=0.1) - 0.4) < 1e-9)
        check("调参上限: 未超限不夹", G.clamp_adjustment(0.5, 0.55, max_step=0.1) == 0.55)
        G.record_event("drift", {"note": "测试"})
        check("护栏事件入账", len(G.tail_events(10)) >= 1)

        # ================= self_think（闭环） =================
        section("self_think（闭环编排）")
        D.DECISIONS_PATH = os.path.join(tmp, "decisions_st.jsonl")  # 新台账，避免上面数据干扰
        out = ST.decide(case_buy, regime={"regime": "多头"}, use_llm=False, emit=True)
        check("decide 落结构决策", out["decision"].get("_valid") is True)
        check("decide 套用元策略(trend上限80)", out["decision"]["position_pct"] <= 80)
        check("decide 在 extra 里带内存摘要+策略", "memory" in out["decision"]["extra"] and "regime_policy" in out["decision"]["extra"])
        check("decide 写入决策台账", len(D.read_decisions(1000)) == 1)

        # 结果回流 + 回填记忆
        M.clear_cases()
        refl = ST.reflect_and_learn(price_source=ps)
        check("reflect_and_learn 评估1条", refl.get("new_evaluated") == 1)
        check("reflect_and_learn 回填记忆1条", refl.get("memory_added") == 1)
        check("案例记忆已有内容", len(M.load_cases()) == 1)

        # nightly_cycle 不抛异常
        nc = ST.nightly_cycle("20261215", price_source=ps, save=True)
        check("nightly_cycle 结构", "reflection" in nc and "review" in nc)

        # 再 decide 一次（panic regime）验证降级
        out2 = ST.decide(case_buy, regime="冰点", use_llm=False, emit=False)
        check("decide 在冰点regime下降级观望", out2["decision"]["action"] == "watch")

        print("\n" + "=" * 60)
        print(f"自测结果: PASS={PASS}  FAIL={FAIL}")
        if FAILS:
            print("失败项:")
            for f in FAILS:
                print("  -", f)
        print("=" * 60)
        return 0 if FAIL == 0 else 1
    except Exception:
        traceback.print_exc()
        print("自测发生未捕获异常")
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
