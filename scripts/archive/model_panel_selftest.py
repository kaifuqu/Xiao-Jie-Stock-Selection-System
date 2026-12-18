# -*- coding: utf-8 -*-
"""tools/model_panel_selftest.py — 多模型共识面板离线自测

用可注入的 fake caller 覆盖：解析、多数票、边界、弃权、模拟买入、复查。
台账路径指向临时目录，不碰生产；不联网。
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


def make_caller(mapping):
    def caller(model):
        t = mapping.get(model)
        if isinstance(t, Exception):
            raise t
        if t is None:
            return {"model": model, "ok": False, "text": "", "error": "no-mapping"}
        return {"model": model, "ok": bool(t), "text": t, "error": "" if t else "empty"}
    return caller


MODELS = ["m1", "m2", "m3"]
CASE = {"code": "000700.SZ", "name": "模塑科技", "pool": "p5", "strategy": "p5盘后",
        "score": 84.0, "pct_chg": 2.1, "price": 16.84}


def main():
    tmp = tempfile.mkdtemp(prefix="panel_test_")
    try:
        import core.agent.model_panel as MP
        MP.AGENT_DIR = tmp
        MP.PANEL_PAPER_PATH = os.path.join(tmp, "panel_paper.jsonl")
        MP.PANEL_EVAL_PATH = os.path.join(tmp, "panel_paper_eval.jsonl")
        MP.RESULTS_DIR = os.path.join(tmp, "panel_results")
        MP.RESULTS_LATEST = os.path.join(tmp, "panel_results_latest.json")
        MP.PAPER_QUEUE_PATH = os.path.join(tmp, "panel_paper_queue.jsonl")
        MP.OBSERVATION_PATH = os.path.join(tmp, "panel_observation.json")

        # ---------- 解析 ----------
        section("parse_verdict（解析裁决）")
        v = MP.parse_verdict('{"action":"buy","position_pct":20,"confidence":70,"reason":"r"}', "m1")
        check("JSON buy pos20", v["action"] == "buy" and v["position_pct"] == 20 and v["ok"] is True)
        v2 = MP.parse_verdict("我觉得可以小仓位买入 20%，量能配合", "m2")
        check("中文兜底 buy pos20", v2["action"] == "buy" and v2["position_pct"] == 20)
        v3 = MP.parse_verdict("建议观望，等待企稳", "m3")
        check("中文 观望→watch", v3["action"] == "watch")
        v4 = MP.parse_verdict("风险太大，放弃不买", "m3")
        check("中文 放弃→avoid", v4["action"] == "avoid")
        v5 = MP.parse_verdict("", "m3")
        check("空文本→ok False 且 watch", v5["ok"] is False and v5["action"] == "watch")
        v6 = MP.parse_verdict('前缀 {"action":"avoid","position_pct":0} 后缀', "m1")
        check("包裹文本能抽出 JSON", v6["action"] == "avoid")

        # ---------- 多数票 ----------
        section("panel_decision（多数票）")
        texts_buy_watch = {
            "m1": '{"action":"buy","position_pct":20,"confidence":70}',
            "m2": '{"action":"buy","position_pct":30,"confidence":60}',
            "m3": '{"action":"watch","position_pct":0,"confidence":50}',
        }
        p = MP.panel_decision(CASE, caller=make_caller(texts_buy_watch), models=MODELS, min_buy_votes=2, small_max=40)
        check("2买(小)+1观望→buy", p["decision"] == "buy" and p["approvals"] == 2)
        check("仓位取同意者最小=20", p["position_pct"] == 20)

        # 1小买 + 1大买 + 1avoid → no_buy（大买不算"小仓位"）
        texts_big = {
            "m1": '{"action":"buy","position_pct":20}',
            "m2": '{"action":"buy","position_pct":80}',
            "m3": '{"action":"avoid","position_pct":0}',
        }
        p2 = MP.panel_decision(CASE, caller=make_caller(texts_big), models=MODELS, min_buy_votes=2, small_max=40)
        check("只有1家小仓位买入→no_buy", p2["decision"] == "no_buy" and p2["approvals"] == 1)

        # 3家全小买 → buy，取最小
        texts_all = {
            "m1": '{"action":"buy","position_pct":10}',
            "m2": '{"action":"buy","position_pct":20}',
            "m3": '{"action":"buy","position_pct":30}',
        }
        p3 = MP.panel_decision(CASE, caller=make_caller(texts_all), models=MODELS, min_buy_votes=2, small_max=40)
        check("3家全小买→buy 仓位=10", p3["decision"] == "buy" and p3["position_pct"] == 10)

        # 异常弃权
        texts_err = {"m1": Exception("boom"), "m2": Exception("timeout"),
                     "m3": '{"action":"buy","position_pct":20}'}
        p4 = MP.panel_decision(CASE, caller=make_caller(texts_err), models=MODELS, min_buy_votes=2, small_max=40)
        check("2家异常弃权→只有1票→no_buy", p4["decision"] == "no_buy" and p4["approvals"] == 1)

        # buy 但无仓位 → 不算小仓位买入（保守）
        texts_noPos = {"m1": '{"action":"buy"}', "m2": '{"action":"buy"}',
                       "m3": '{"action":"watch","position_pct":0}'}
        p5 = MP.panel_decision(CASE, caller=make_caller(texts_noPos), models=MODELS, min_buy_votes=1, small_max=40)
        check("buy但无仓位不计入→no_buy", p5["decision"] == "no_buy" and p5["approvals"] == 0)

        # 边界：position==small_max 计入；超一档不计入
        texts_edge = {"m1": '{"action":"buy","position_pct":40}',
                      "m2": '{"action":"buy","position_pct":41}',
                      "m3": '{"action":"watch"}'}
        p6 = MP.panel_decision(CASE, caller=make_caller(texts_edge), models=MODELS, min_buy_votes=1, small_max=40)
        check("边界 40计入/41不计入→approvals=1", p6["approvals"] == 1 and p6["decision"] == "buy")

        # ---------- 模拟买入 ----------
        section("simulate_panel_buy（纸面买入）")
        sim = MP.simulate_panel_buy(CASE, p, write=True)  # p 是 buy
        check("达buy→模拟买入成功", sim.get("ok") is True and sim["row"]["entry_price"] == 16.84)
        rows = MP.load_panel_paper()
        check("纸面账本写入1条", len(rows) == 1 and rows[0]["code"] == "000700.SZ")
        sim_no = MP.simulate_panel_buy(CASE, {"decision": "no_buy"}, write=True)
        check("no_buy→不模拟", sim_no.get("ok") is False and len(MP.load_panel_paper()) == 1)

        # ---------- 批量 ----------
        section("run_for_candidates（批量）")
        # 全部 buy→两只都模拟
        buy_map = {m: '{"action":"buy","position_pct":20}' for m in MODELS}
        r1 = MP.run_for_candidates([CASE, {"code": "600690", "name": "海尔", "price": 23.7}],
                                   caller=make_caller(buy_map), models=MODELS, write=False)
        check("全部buy→buy_count=2", r1["buy_count"] == 2 and r1["n"] == 2)
        # 全部 watch→0
        watch_map = {m: '{"action":"watch","position_pct":0}' for m in MODELS}
        r2 = MP.run_for_candidates([CASE, {"code": "600690"}], caller=make_caller(watch_map),
                                   models=MODELS, write=False)
        check("全watch→buy_count=0", r2["buy_count"] == 0)

        # ---------- 估值 ----------
        section("evaluate_panel_paper（复查）")
        def ps(code, date, la=0):
            return [16.84, 17.0, 17.5, 18.0, 17.8]
        s = MP.evaluate_panel_paper(price_source=ps, write=True)
        check("复查 n=1", s["n"] == 1)
        check("复查 T+3 为正、胜率100%", s["win_rate_pct"] == 100.0 and (s["avg_ret_pct_t3"] or 0) > 0)

        # ---------- 开关 / 结果缓存 / advisory / 交接队列 / 观察 ----------
        section("开关 / 结果缓存 / advisory / 纸盘交接 / 观察")
        import os as _os
        _prev = _os.environ.get("MODEL_PANEL_ENABLED")
        _os.environ["MODEL_PANEL_ENABLED"] = "1"
        check("is_enabled: 环境变量=1 → True", MP.is_enabled() is True)
        if _prev is None:
            _os.environ.pop("MODEL_PANEL_ENABLED", None)
        else:
            _os.environ["MODEL_PANEL_ENABLED"] = _prev

        d8 = "20261216"
        MP.save_results(d8, {
            "000700": {"code": "000700", "name": "模塑科技", "decision": "buy",
                       "approvals": 2, "min_buy_votes": 2, "position_pct": 20,
                       "votes": [{"model": "m1", "action": "buy"}, {"model": "m2", "action": "buy"},
                                 {"model": "m3", "action": "watch"}]},
            "600690": {"code": "600690", "name": "海尔智家", "decision": "no_buy",
                       "approvals": 1, "min_buy_votes": 2, "position_pct": 0, "votes": []},
        })
        lr = MP.load_results(d8)
        check("结果缓存可读回", isinstance(lr.get("results"), dict) and "000700" in lr["results"])
        check("latest 缓存已刷新", os.path.exists(MP.RESULTS_LATEST))
        adv_buy = MP.advisory_line_for("000700", d8)
        check("advisory: buy 文案含 2/2 小仓位", "2/2" in adv_buy and "小仓位" in adv_buy, adv_buy)
        adv_no = MP.advisory_line_for("600690", d8)
        check("advisory: 未达阈值→观望文案", "未达买入阈值" in adv_no, adv_no)
        dig = MP.panel_digest_md(d8)
        check("digest 含两只代码", "000700" in dig and "600690" in dig)

        # 纸盘交接队列（幂等）
        rec_buy = {"code": "000700", "name": "模塑科技", "decision": "buy",
                   "approvals": 2, "min_buy_votes": 2, "position_pct": 20}
        q1 = MP.enqueue_paper_buy(CASE, rec_buy, d8=d8)
        check("交接入队成功", q1 is True)
        q2 = MP.enqueue_paper_buy(CASE, rec_buy, d8=d8)
        check("同日期同代码重复入队→幂等拒绝", q2 is False)
        qrows = MP.load_paper_queue()
        check("交接队列含 1 行且字段就绪", len(qrows) == 1 and qrows[0]["代码"] == "000700.SZ"
              and "现价" in qrows[0] and qrows[0]["建议仓位"] == "20%")
        swallowed = MP.consume_paper_queue()
        check("消费后返回原行并清空文件", len(swallowed) == 1 and not os.path.exists(MP.PAPER_QUEUE_PATH))

        # 观察指标
        obs_up = MP.record_observation({"n": 40, "evaluated": 35, "win_rate_pct": 60.0, "avg_ret_pct_t3": 1.2}, d8)
        check("观察: 样本足+胜率过门槛→建议提权", obs_up["status"] == "candidate_for_weight_up", obs_up["status"])
        obs_low = MP.record_observation({"n": 12, "evaluated": 8, "win_rate_pct": 50.0, "avg_ret_pct_t3": 0.1}, d8)
        check("观察: 样本不足→继续观察", obs_low["status"] == "observing", obs_low["status"])

        # ---------- 配置 ----------
        section("配置默认值")
        cfg = MP._panel_config()
        check("默认 3 家模型", isinstance(cfg["models"], list) and len(cfg["models"]) >= 3)
        check("默认 min_buy_votes>=2", cfg["min_buy_votes"] >= 2)

        print("\n" + "=" * 60)
        print(f"model_panel 自测: PASS={PASS} FAIL={FAIL}")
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
