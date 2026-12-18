"""P0/P1/P2 增强单测：预注册账本 / 数据契约 / 统计学考卷 / 避雷 veto / 事件特征 /
门禁翻译 / 红队审计 / 状态桥 / 事件本体与结构化抽取。"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.validation import preregistration as pr
from core.validation import data_contract as dc
from core.validation.quiz_stats import compare_hit_rate, majority_baseline
from core.validation.veto_shadow import evaluate_veto
from core.validation.event_features import evaluate_event_feature
from core.validation.gate_translation import translate
from core.validation.red_team import audit_trades
from core.validation.release_bridge import save_report, load_latest, is_live_allowed_from_state
from core.agent import event_ontology, event_extraction

BJ = timezone(timedelta(hours=8))


# ---------------- P0: 预注册 ----------------


def test_preregistration_roundtrip(tmp_path):
    ledger = str(tmp_path / "prereg.jsonl")
    rec = pr.register("P4-06 有效", {"min_trades": 80}, strategy="P4-06", params={"k": 1},
                      rule_version="v2026-12-01A", sample_start="2026-09-01",
                      sample_end="2026-12-17", path=ledger)
    assert rec["id"]
    res = pr.check_preregistered(strategy="P4-06", rule_version="v2026-12-01A",
                                 sample_start="20260901", sample_end="20261217", path=ledger)
    assert res["preregistered"] is True
    # 策略不一致 → 不匹配
    assert pr.check_preregistered(strategy="P5-33", sample_start="20260901",
                                  sample_end="20261217", path=ledger)["preregistered"] is False
    # 评估起点早于预注册起点 → 区间不覆盖 → 不匹配
    assert pr.check_preregistered(strategy="P4-06", sample_start="20250101",
                                  sample_end="20261217", path=ledger)["preregistered"] is False
    # 创建时间晚于评估时间 → 无效（先看后注册）
    ok, issues = pr.validate_record(rec, evaluated_at="2000-01-01T00:00:00+00:00")
    assert ok is False and issues


# ---------------- P0: 数据契约 ----------------


def _make_news_db(path, *, fetched_at):
    import duckdb

    con = duckdb.connect(str(path))
    con.execute("""CREATE TABLE news_raw(news_id VARCHAR, source VARCHAR, title VARCHAR, content VARCHAR,
        url VARCHAR, published_at VARCHAR, title_hash VARCHAR, fetched_at VARCHAR,
        first_seen_at VARCHAR, source_grade VARCHAR)""")
    con.execute("""CREATE TABLE news_events(news_id VARCHAR, ts_code VARCHAR, code VARCHAR, title VARCHAR,
        published_at VARCHAR, impact VARCHAR, impact_score INTEGER, reasons VARCHAR, url VARCHAR,
        first_seen_at VARCHAR, fetched_at VARCHAR, source_grade VARCHAR,
        event_type VARCHAR, direction VARCHAR, strength INTEGER)""")
    con.execute("INSERT INTO news_raw VALUES ('n1','eastmoney_724','t','c','u','2026-01-01 09:00:00','h1',?,?, 'B')",
                [fetched_at, fetched_at])
    con.execute("INSERT INTO news_events VALUES ('n1','600000.SH','600000','t','2026-01-01 09:00:00','一般',1,'x','u',?,?, 'B','分红','positive',1)",
                [fetched_at, fetched_at])
    con.close()


def test_data_contract_news_and_compute(tmp_path):
    now = datetime(2026, 12, 17, 15, 0, tzinfo=BJ)
    fetched_at = now.strftime("%Y-%m-%d %H:%M:%S")
    news_db = str(tmp_path / "news.duckdb")
    _make_news_db(news_db, fetched_at=fetched_at)
    rs = str(tmp_path / "news_run_summary.jsonl")
    with open(rs, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": fetched_at, "source_status": {"eastmoney_724": "ok:10:0.2s"},
                            "fetched": 10, "inserted": 1, "dedup_rate": 0.95,
                            "links": 1, "events": 1}, ensure_ascii=False) + "\n")

    res = dc.check_news(news_db, rs, now=now, max_stale_hours=24, min_dedupe_rate=0.9)
    assert res["passed"] is True, res["issues"]
    # 缺失 db → fail-closed
    bad = dc.check_news(str(tmp_path / "none.duckdb"), str(tmp_path / "none.jsonl"), now=now)
    assert bad["passed"] is False

    # 快照库（含财报表）
    import duckdb

    snap = str(tmp_path / "snap.duckdb")
    con = duckdb.connect(snap)
    con.execute("CREATE TABLE fact_financial_reports(ts_code VARCHAR, ann_date VARCHAR, report_period VARCHAR)")
    con.execute("INSERT INTO fact_financial_reports VALUES ('600000.SH','2026-10-30','2026Q3')")
    con.close()
    assert dc.check_financials(snap)["passed"] is True

    comp = dc.compute_data_contract(snapshot_db=snap, news_db=news_db, run_summary=rs,
                                    required=("news", "financials"), now=now)
    assert comp["passed"] is True, comp["issues"]
    # 快照库缺财报表 → financials 不通过 → 整体不通过
    snap2 = str(tmp_path / "snap2.duckdb")
    duckdb.connect(snap2).close()
    assert dc.check_financials(snap2)["passed"] is False
    comp2 = dc.compute_data_contract(snapshot_db=snap2, news_db=news_db, run_summary=rs,
                                     required=("news", "financials"), now=now)
    assert comp2["passed"] is False


# ---------------- P0: 统计学考卷 ----------------


def test_quiz_stats_compare():
    ys = [True] * 130 + [False] * 70  # 65% 命中，200 样本
    clusters = [f"d{i}" for i in range(200)]
    res = compare_hit_rate(ys, clusters, baseline=0.5, min_n=60, iters=500, seed=7)
    assert res["passed"] is True, res
    assert res["ci_low"] > 0.5

    # 多数类基线：永远猜多数方向的命中率
    assert majority_baseline([True] * 80 + [False] * 20) == 0.8
    res2 = compare_hit_rate(ys, clusters, baseline=0.8, min_n=60, iters=500, seed=7)
    assert res2["passed"] is False

    # 样本不足 → provisional 且不通过
    res3 = compare_hit_rate([True] * 10, ["d"] * 10, baseline=0.5, min_n=60, iters=200, seed=1)
    assert res3["provisional"] is True and res3["passed"] is False


# ---------------- P1: 负面事件避雷 veto ----------------


def test_veto_shadow():
    trades = [
        {"code": "600001", "entry_date": "20260110", "pnl_pct": -5.0},
        {"code": "600001", "entry_date": "20260210", "pnl_pct": 3.0},
        {"code": "600002", "entry_date": "20260110", "pnl_pct": -2.0},
    ]
    events = [{"code": "600001", "published_at": "2026-01-08 10:00:00",
               "direction": "negative", "event_type": "立案调查", "strength": 3}]
    res = evaluate_veto(trades, events, lookback_days=5)
    assert res["n_trades"] == 3
    assert res["n_vetoed"] == 1
    assert res["n_vetoed_loss"] == 1
    assert res["avoided_loss_pct"] == 5.0
    assert res["missed_gain_pct"] == 0.0
    assert res["net_avoided_pct"] == 5.0
    assert res["veto_precision"] == 1.0
    assert res["baseline_loss_rate_kept"] == 0.5


# ---------------- P1: 事件特征影子 ----------------


def test_event_feature_shadow():
    trades = [
        {"entry_date": "20260110", "pnl_pct": 5.0},
        {"entry_date": "20260110", "pnl_pct": 6.0},
        {"entry_date": "20260110", "pnl_pct": -1.0},
        {"entry_date": "20260110", "pnl_pct": -2.0},
    ]
    events = [
        {"code": "600001", "published_at": "2026-01-08 10:00:00", "direction": "positive",
         "event_type": "业绩预增", "strength": 2},
        {"code": "600002", "published_at": "2026-01-09 10:00:00", "direction": "positive",
         "event_type": "回购", "strength": 2},
    ]
    # 让每笔交易按 index 对应不同代码：需要为 trade 提供 code
    for t, c in zip(trades, ["600001", "600002", "600003", "600004"]):
        t["code"] = c
    res = evaluate_event_feature(trades, events, direction="positive", lookback_days=5,
                                 n_trials=1, min_n=2)
    assert res["n_in"] == 2 and res["n_out"] == 2
    assert res["mean_in"] == 5.5 and res["mean_out"] == -1.5
    assert res["diff"] == 7.0
    assert res["shadow_passed"] is True


# ---------------- P2: 门禁翻译 ----------------


def test_gate_translation():
    report = {"verdict": "REJECT", "checks": [
        {"name": "min_trades", "passed": False, "value": 10, "threshold": 80, "detail": ""},
        {"name": "preregistered", "passed": False, "value": False, "threshold": True, "detail": ""},
        {"name": "metrics_trades_consistency", "passed": True, "value": "OK", "threshold": "一致"},
    ]}
    out = translate(report)
    names = [m["name"] for m in out["missing"]]
    assert "min_trades" in names and "preregistered" in names
    assert "metrics_trades_consistency" not in names
    assert out["next_steps"]
    assert "门禁翻译" in out["summary_md"]


# ---------------- P2: 红队审计 ----------------


def test_red_team_lookahead_and_clean():
    bad = [{"code": "600001", "entry_date": "20260101", "signal_date": "20260105", "pnl_pct": 1.0}]
    res = audit_trades(bad)
    codes = [i["code"] for i in res["issues"]]
    assert "lookahead" in codes
    assert res["passed"] is False

    base = datetime(2025, 1, 1)
    clean = []
    for i in range(30):
        d = (base + timedelta(days=15 * i)).strftime("%Y%m%d")
        clean.append({"code": f"600{i:03d}", "entry_date": d, "pnl_pct": 1.0})
    meta = {"n_trials": 1, "params": {"a": 1}, "metrics": {"n_trades": 30},
            "benchmark": "CSI300", "delisted_included": True}
    res2 = audit_trades(clean, meta)
    assert res2["passed"] is True, res2["issues"]
    assert res2["clean"] is True, res2["issues"]


# ---------------- P0: 状态桥 ----------------


def test_release_bridge(tmp_path):
    path = str(tmp_path / "state.json")
    ok = {"verdict": "PASS", "checks": [{"name": "a", "passed": True}], "live_approved": True,
          "generated_at": "2026-12-17T00:00:00Z", "failing": []}
    save_report(ok, path)
    st = load_latest(path)
    assert st and st["verdict"] == "PASS"
    assert is_live_allowed_from_state(path) is True

    rej = {"verdict": "REJECT", "checks": [{"name": "a", "passed": False}], "live_approved": True,
           "generated_at": "t", "failing": ["a"]}
    save_report(rej, path)
    assert is_live_allowed_from_state(path) is False
    assert is_live_allowed_from_state(str(tmp_path / "missing.json")) is False


# ---------------- P1: 事件本体 ----------------


def test_event_ontology_classify_and_source_grade():
    c = event_ontology.classify("某公司因涉嫌信息披露违法被证监会立案调查", "")
    assert c["direction"] == "negative"
    assert c["event_type"] == "立案调查"
    assert c["strength"] == 3 and c["impact"] == "重大"

    c2 = event_ontology.classify("公司发布业绩预增公告", "")
    assert c2["direction"] == "positive" and c2["event_type"] == "业绩预增"

    assert event_ontology.source_grade("announcement") == "A"
    assert event_ontology.source_grade("eastmoney_724") == "B"
    assert event_ontology.source_grade("weibo") == "C"


# ---------------- P2: 结构化抽取 ----------------


def test_event_extraction_rule_and_validation():
    ex = event_extraction.extract_rule_based("600519 因业绩预增", source="announcement",
                                             event_time="2026-01-01 10:00:00")
    assert ex["ts_code"] == "600519.SH"
    assert ex["direction"] == "positive" and ex["event_type"] == "业绩预增"
    ok, errs = event_extraction.validate_extraction(ex)
    assert ok is True, errs

    bad = {"event_type": "x", "direction": "maybe", "strength": 9, "source": "s", "event_time": "t"}
    ok2, errs2 = event_extraction.validate_extraction(bad)
    assert ok2 is False and len(errs2) >= 2

    # LLM 输出带噪声 + 含非法字段 → 提取出对象但校验报错
    obj, errs3 = event_extraction.parse_llm_extraction(
        'noise {"event_type":"x","direction":"buy","strength":1,"source":"s","event_time":"t"}')
    assert obj is not None and errs3

    # 合法 LLM 输出（带 ```json 包裹）
    good_text = ('```json\n{"event_type":"业绩预增","direction":"positive","strength":2,'
                 '"source":"eastmoney_724","event_time":"2026-01-01"}\n```')
    obj2, errs4 = event_extraction.parse_llm_extraction(good_text)
    assert obj2 is not None and errs4 == []


# ---------------- P0/P1: 借鉴点新增测试 ----------------


def test_preregistration_count_family(tmp_path):
    ledger = str(tmp_path / "prereg.jsonl")
    for i in range(2):
        pr.register(f"hyp{i}", {"min_trades": 80}, strategy="P4-06", rule_version="v1",
                    sample_start="2026-09-01", sample_end="2026-12-17", path=ledger)
    pr.register("other", {"min_trades": 80}, strategy="P5-33", sample_start="2026-09-01",
                sample_end="2026-12-17", path=ledger)
    assert pr.count_family(strategy="P4-06", rule_version="v1",
                           sample_start="2026-09-01", sample_end="2026-12-17", path=ledger) == 2
    assert pr.count_family(strategy="P5-33", sample_start="2026-09-01",
                           sample_end="2026-12-17", path=ledger) == 1


def test_walkforward_fold_metrics():
    from core.validation.walkforward import walk_forward_stability
    from core.validation.config import ValidationConfig

    trades = []
    base = datetime(2025, 1, 1)
    outs = [0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, -5.0, -5.0]
    for i, p in enumerate(outs):
        d = (base + timedelta(days=10 * i)).strftime("%Y%m%d")
        trades.append({"entry_date": d, "pnl_pct": p, "excess_pct": 0.5})
    cfg = ValidationConfig()
    cfg.min_oos_trades = 5
    cfg.max_drawdown_pct = 100.0
    res = walk_forward_stability(trades, cfg, n_folds=3, min_per_fold=2, required_positive_ratio=0.8)
    assert "folds" in res and "worst_drawdown_pct" in res and "benchmark_excess_avg_pct" in res
    assert res["passed"] is False
    res2 = walk_forward_stability(trades, cfg, n_folds=3, min_per_fold=2, required_positive_ratio=0.6)
    assert res2["passed"] is True
    assert res2["benchmark_excess_avg_pct"] == 0.5


def test_data_contract_warnings(tmp_path):
    import duckdb

    snap = str(tmp_path / "snap2.duckdb")
    con = duckdb.connect(snap)
    con.execute("CREATE TABLE dim_security(symbol VARCHAR, industry VARCHAR)")
    con.execute("INSERT INTO dim_security VALUES ('600000','银行'),('600001','')")
    con.close()
    ind = dc.check_industry(snap)
    assert ind["passed"] is True
    assert any("非历史时点" in w for w in ind.get("warnings", []))

    news_db = str(tmp_path / "news2.duckdb")
    con = duckdb.connect(news_db)
    con.execute("CREATE TABLE news_raw(news_id VARCHAR, title_hash VARCHAR, fetched_at VARCHAR)")
    con.execute("CREATE TABLE news_events(news_id VARCHAR, code VARCHAR, title VARCHAR, published_at VARCHAR)")
    con.execute("INSERT INTO news_raw VALUES ('n1','h1','2026-12-17 15:00:00')")
    con.execute("INSERT INTO news_events VALUES ('n1','600000','t','2026-12-17 15:00:00')")
    con.close()
    rs = str(tmp_path / "rs.jsonl")
    with open(rs, "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": "2026-12-17 15:00:00", "dedup_rate": 0.95}, ensure_ascii=False) + "\n")
    now = datetime(2026, 12, 17, 15, 30, tzinfo=BJ)
    res = dc.check_news(news_db, rs, now=now)
    assert res["passed"] is True, res["issues"]
    assert any("first_seen_at" in w for w in res.get("warnings", []))

    comp = dc.compute_data_contract(snapshot_db=snap, news_db=news_db, run_summary=rs,
                                    required=("news",), now=now)
    assert comp["passed"] is True
    assert any(("非历史时点" in w) or ("first_seen_at" in w) for w in comp.get("warnings", []))


def test_gates_data_contract_warnings_detail():
    from core.validation.gates import evaluate_gates
    from core.validation.config import ValidationConfig

    trades = [{"entry_date": "20250102", "pnl_pct": 1.0}]
    dc_payload = {"passed": True, "issues": [], "warnings": ["行业分类来自 dim_security（非历史时点 PIT）"]}
    report = evaluate_gates(trades, ValidationConfig(), data_contract=dc_payload)
    item = [c for c in report.checks if c.name == "data_contract"][0]
    assert item.passed is True
    assert "warnings" in item.detail
