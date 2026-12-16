# -*- coding: utf-8 -*-
"""core.agent.decision_log_db — 决策台账（Agent 自有 DuckDB）

把"评估做成真的、能学习"的第一块地基：一个 **agent 自有** 的 DuckDB
（`data/runtime/agent/decisions.duckdb`，表 `fact_decision_log`），避开主库单写者，永不动主库。

职责：
1. 入库：把 `decisions.jsonl`（自思考/面板的结构化决策）upsert 进表；
   并把**真实扫描路径**的候选从快照库 `signal_log` 派生为决策样本（source='signal_log'）。
2. 回填：对未评估的决策算 T+1/T+3/T+5 前瞻收益 + MAE 代理（窗口内最小收益）+ 对错(hit)。
3. 归因：按 `strategy|regime|action` 汇总 n / 胜率 / 平均收益，供提案与影子对比使用。

口径与 outcome.py 一致（buy 涨对 / avoid 跌对 / watch 横盘对）；价格源默认只读快照、可注入。
ADR-20：只写 data/runtime/agent/，绝不写主库、绝不进下单判定。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from core.agent import decision as decision_mod
from core.agent import outcome as outcome_mod

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
DB_PATH = os.path.join(AGENT_DIR, "decisions.duckdb")

HORIZONS = outcome_mod.HORIZONS  # (1,3,5)
DEFAULT_LOOKBACK_DAYS = 120


def _now() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _today_compact() -> str:
    return datetime.now(BJ_TZ).strftime("%Y%m%d")


def _connect(path: str = None):
    import duckdb

    p = path or DB_PATH
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return duckdb.connect(p)


_DDL = """
CREATE TABLE IF NOT EXISTS fact_decision_log (
    decision_id    VARCHAR PRIMARY KEY,
    source         VARCHAR,
    trade_date     VARCHAR,
    code           VARCHAR,
    name           VARCHAR,
    pool           VARCHAR,
    strategy       VARCHAR,
    action         VARCHAR,
    position_pct   DOUBLE,
    confidence     DOUBLE,
    regime         VARCHAR,
    evidence_json  VARCHAR,
    features_json  VARCHAR,
    model          VARCHAR,
    prompt_version VARCHAR,
    decision_ts    VARCHAR,
    entry_price    DOUBLE,
    created_at     TIMESTAMP,
    t1_ret         DOUBLE,
    t3_ret         DOUBLE,
    t5_ret         DOUBLE,
    mae_t3         DOUBLE,
    hit            BOOLEAN,
    cost_pct       DOUBLE,
    t3_net_ret     DOUBLE,
    bench_t3_ret   DOUBLE,
    excess_t3_ret  DOUBLE,
    horizon_used   INTEGER,
    evaluated      BOOLEAN,
    outcome_ts     VARCHAR
)
"""

# 需保证存在的扩展列（老库/新库都补齐，幂等）
_EXTRA_COLS = (
    ("cost_pct", "DOUBLE"),
    ("t3_net_ret", "DOUBLE"),
    ("bench_t3_ret", "DOUBLE"),
    ("excess_t3_ret", "DOUBLE"),
)


def ensure_table(con) -> None:
    con.execute(_DDL)
    try:
        exist = {r[1] for r in con.execute("PRAGMA table_info('fact_decision_log')").fetchall()}
        for name, typ in _EXTRA_COLS:
            if name not in exist:
                con.execute(f"ALTER TABLE fact_decision_log ADD COLUMN {name} {typ}")
    except Exception:
        pass


def _cols(con, table: str) -> List[str]:
    try:
        return [r[1] for r in con.execute(f"PRAGMA table_info('{table}')").fetchall()]
    except Exception:
        return []


def _decision_id(*parts) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:16]


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return f
    except (TypeError, ValueError):
        return None


# ---------- 入库：自思考/面板决策（decisions.jsonl） ----------

def _row_from_decision(d: dict, source: str = "selfthink") -> Optional[dict]:
    if not isinstance(d, dict):
        return None
    code = str(d.get("code") or "").strip()
    if not code:
        return None
    trade_date = str(d.get("ts") or "")[:10].replace("-", "")[:8] or _today_compact()
    action = str(d.get("action") or "watch").lower()
    extra = d.get("extra") if isinstance(d.get("extra"), dict) else {}
    features = {}
    for k in ("score", "pct_chg", "volume_ratio", "mainline_score", "sector_strength"):
        v = extra.get(k) if extra.get(k) is not None else d.get(k)
        if v is not None:
            features[k] = _num(v)
    return {
        "decision_id": _decision_id(source, trade_date, code, d.get("pool"), action),
        "source": source,
        "trade_date": trade_date,
        "code": code,
        "name": str(d.get("name") or ""),
        "pool": str(d.get("pool") or "").lower(),
        "strategy": str(d.get("strategy") or ""),
        "action": action,
        "position_pct": _num(d.get("position_pct")),
        "confidence": _num(d.get("confidence")),
        "regime": str(d.get("regime") or ""),
        "evidence_json": json.dumps(d.get("evidence") or [], ensure_ascii=False),
        "features_json": json.dumps(features, ensure_ascii=False),
        "model": str(d.get("model") or ""),
        "prompt_version": str(d.get("prompt_version") or ""),
        "decision_ts": str(d.get("ts") or _now()),
        "entry_price": _num(extra.get("price")) if extra else None,
        "created_at": _now(),
        "evaluated": False,
    }


_INSERT_COLS = (
    "decision_id", "source", "trade_date", "code", "name", "pool", "strategy", "action",
    "position_pct", "confidence", "regime", "evidence_json", "features_json", "model",
    "prompt_version", "decision_ts", "entry_price", "created_at", "evaluated",
)


def _upsert(con, row: dict) -> None:
    con.execute(f"DELETE FROM fact_decision_log WHERE decision_id = ?", [row["decision_id"]])
    cols = _INSERT_COLS
    placeholders = ",".join(["?"] * len(cols))
    con.execute(
        f"INSERT INTO fact_decision_log ({','.join(cols)}) VALUES ({placeholders})",
        [row.get(c) for c in cols],
    )


def sync_agent_ledger(con=None, *, decisions: List[dict] = None, limit: int = 5000) -> int:
    """把 decisions.jsonl（自思考/面板）upsert 进来。返回写入行数。"""
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        ds = decisions if decisions is not None else decision_mod.read_decisions(limit=limit)
        n = 0
        for d in ds or []:
            row = _row_from_decision(d, source="selfthink")
            if row is None:
                continue
            _upsert(con, row)
            n += 1
        return n
    finally:
        if own:
            con.close()


# ---------- 入库：真实扫描派生（signal_log） ----------

def _pick(cols: List[str], candidates) -> Optional[str]:
    for c in candidates:
        if c in cols:
            return c
    return None


def ingest_signal_log(con=None, snapshot_path: str = None, *, lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> int:
    """从只读快照库的 signal_log 派生真实扫描决策样本。无可读快照/无表 → 0。"""
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        snap = snapshot_path
        if not snap:
            try:
                from core.agent.analyst import find_snapshot_db
                snap = find_snapshot_db()
            except Exception:
                snap = None
        if not snap or not os.path.exists(snap):
            return 0
        try:
            import duckdb
            rcon = duckdb.connect(snap, read_only=True)
        except Exception:
            return 0
        try:
            scols = _cols(rcon, "signal_log")
            if not scols:
                return 0
            c_code = _pick(scols, ["ts_code", "code"])
            c_name = _pick(scols, ["name"])
            c_pool = _pick(scols, ["pool"])
            c_strat = _pick(scols, ["strategy", "strategies"])
            c_score = _pick(scols, ["score", "pool_score", "burst_score"])
            c_bscore = _pick(scols, ["burst_score", "pool_score", "score"])
            c_regime = _pick(scols, ["regime"])
            c_date = _pick(scols, ["trade_date", "log_date", "push_time"])
            c_price = _pick(scols, ["push_price", "pre_close"])
            c_obs = _pick(scols, ["is_observation"])
            c_spos = _pick(scols, ["suggested_position"])
            if not c_code:
                return 0
            sel = [c_code, c_name or "NULL", c_pool or "NULL", c_strat or "NULL",
                   c_score or "NULL", c_bscore or "NULL", c_regime or "NULL",
                   c_date or "NULL", c_price or "NULL", c_obs or "NULL", c_spos or "NULL"]
            # 只看最近 lookback 天，且只取正式候选池
            cutoff = (datetime.now(BJ_TZ) - timedelta(days=max(1, int(lookback_days)))).strftime("%Y%m%d")
            sql = f"SELECT {','.join(sel)} FROM signal_log"
            rows = rcon.execute(sql).fetchall()
            n = 0
            for r in rows:
                code = str(r[0] or "").strip()
                if not code:
                    continue
                name, pool, strat, score, bscore, regime, date, price, obs, spos = (
                    str(r[1] or ""), str(r[2] or "").lower(), str(r[3] or ""),
                    _num(r[4]), _num(r[5]), str(r[6] or ""),
                    str(r[7] or ""), _num(r[8]), r[9], str(r[10] or ""),
                )
                trade_date = date[:10].replace("-", "")[:8]
                if trade_date and trade_date < cutoff:
                    continue
                if pool and pool not in ("p2", "p3", "p4", "p5"):
                    continue
                is_obs = bool(obs) or spos.startswith("0")
                action = "watch" if is_obs else "buy"
                features = {"score": score, "burst_score": bscore}
                row = {
                    "decision_id": _decision_id("signal_log", trade_date, code, pool),
                    "source": "signal_log",
                    "trade_date": trade_date,
                    "code": code,
                    "name": name,
                    "pool": pool,
                    "strategy": strat,
                    "action": action,
                    "position_pct": None,
                    "confidence": score if score is not None else None,
                    "regime": regime,
                    "evidence_json": "[]",
                    "features_json": json.dumps({k: v for k, v in features.items() if v is not None}, ensure_ascii=False),
                    "model": "signal_log",
                    "prompt_version": "signal_log",
                    "decision_ts": date,
                    "entry_price": price,
                    "created_at": _now(),
                    "evaluated": False,
                }
                _upsert(con, row)
                n += 1
            return n
        finally:
            try:
                rcon.close()
            except Exception:
                pass
    finally:
        if own:
            con.close()


# ---------- 成本 / 基准 / 净超额 ----------

SLIPPAGE_STATE_PATH = os.path.join(_ROOT, "data", "runtime", "state", "slippage_ledger.json")
DEFAULT_COST_PCT = 0.25  # 建模往返成本(%) 默认值（佣金+印花+滑点的兜底）
BENCHMARK_TS_CODE = "000300.SH"  # 沪深300


def _est_cost_pct() -> float:
    """往返成本(%)估计：佣金~0.03%×2 + 卖出印花~0.10% + 滑点(读 slippage_ledger)，封顶1.0%。"""
    comm_stamp = 0.03 * 2 + 0.10  # ≈0.16%
    slip = 0.0
    try:
        if os.path.exists(SLIPPAGE_STATE_PATH):
            with open(SLIPPAGE_STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
            slip = abs(float(data.get("avg_slip_pct") or 0.0))
    except Exception:
        slip = 0.0
    cost = comm_stamp + slip
    if cost <= 0:
        cost = DEFAULT_COST_PCT
    return round(min(cost, 1.0), 3)


def _benchmark_forward(snapshot_path: str, after_date: str, horizon: int = 3) -> Dict[int, float]:
    """从快照库 index_daily（沪深300）取 after_date 之后的收盘序列，算前瞻收益(%)。"""
    try:
        import duckdb
        if not snapshot_path or not os.path.exists(snapshot_path):
            return {}
        con = duckdb.connect(snapshot_path, read_only=True)
    except Exception:
        return {}
    try:
        d = str(after_date or "").replace("-", "")[:8]
        rows = con.execute(
            "SELECT trade_date, close FROM index_daily WHERE ts_code = ? "
            "AND CAST(trade_date AS VARCHAR) >= ? ORDER BY CAST(trade_date AS VARCHAR) ASC",
            [BENCHMARK_TS_CODE, d],
        ).fetchall()
        closes = [float(r[1]) for r in rows if r[1] is not None]
        if not closes:
            return {}
        return outcome_mod.compute_forward_returns(closes)
    except Exception:
        return {}
    finally:
        try:
            con.close()
        except Exception:
            pass


def _bench_from_con(con_snap, after_date: str, horizon: int = 3) -> Dict[int, float]:
    """用已打开的只读快照连接算沪深300前瞻收益（避免逐行重连）。"""
    if con_snap is None:
        return {}
    try:
        d = str(after_date or "").replace("-", "")[:8]
        rows = con_snap.execute(
            "SELECT trade_date, close FROM index_daily WHERE ts_code = ? "
            "AND CAST(trade_date AS VARCHAR) >= ? ORDER BY CAST(trade_date AS VARCHAR) ASC",
            [BENCHMARK_TS_CODE, d],
        ).fetchall()
        closes = [float(r[1]) for r in rows if r[1] is not None]
        if not closes:
            return {}
        return outcome_mod.compute_forward_returns(closes)
    except Exception:
        return {}


def _benchmark_forward(snapshot_path: str, after_date: str, horizon: int = 3) -> Dict[int, float]:
    """（单次便捷版）打开只读快照算沪深300前瞻收益。批量请用 _bench_from_con 复用连接。"""
    try:
        import duckdb
        if not snapshot_path or not os.path.exists(snapshot_path):
            return {}
        c = duckdb.connect(snapshot_path, read_only=True)
    except Exception:
        return {}
    try:
        return _bench_from_con(c, after_date, horizon)
    finally:
        try:
            c.close()
        except Exception:
            pass


# ---------- 回填：结果 ----------

def evaluate_outcomes(con=None, price_source: Callable = None, *, limit: int = 2000,
                      snapshot_path: str = None) -> int:
    """对未评估决策回填 T+1/T+3/T+5、MAE 代理、hit，并计入成本/基准/净超额。返回更新行数。"""
    own = con is None
    con = con or _connect()
    con_snap = None
    try:
        ensure_table(con)
        ps = price_source if price_source is not None else outcome_mod.snapshot_price_source
        cost = _est_cost_pct()
        snap = snapshot_path
        if not snap:
            try:
                from core.agent.analyst import find_snapshot_db
                snap = find_snapshot_db()
            except Exception:
                snap = None
        # 只开一次只读快照，供整批基准计算复用
        if snap and os.path.exists(snap):
            try:
                import duckdb
                con_snap = duckdb.connect(snap, read_only=True)
            except Exception:
                con_snap = None
        rows = con.execute(
            "SELECT decision_id, code, trade_date, action, decision_ts FROM fact_decision_log "
            "WHERE evaluated IS NULL OR evaluated = FALSE LIMIT ?",
            [int(limit)],
        ).fetchall()
        n = 0
        for did, code, trade_date, action, dts in rows:
            after = str(trade_date or "")[:8] or _today_compact()
            closes = []
            try:
                closes = ps(str(code), after, len(HORIZONS) + 2) or []
            except Exception:
                closes = []
            fwd = outcome_mod.compute_forward_returns(closes)
            if not fwd:
                continue
            judged = outcome_mod.judge_outcome(action, fwd, 3)
            vals = [v for v in fwd.values() if v is not None]
            mae = min(vals) if vals else None
            t3 = fwd.get(3)
            net_t3 = round(t3 - cost, 2) if t3 is not None else None
            bench_t3 = _bench_from_con(con_snap, after, 3).get(3)
            excess_t3 = round(net_t3 - bench_t3, 2) if (net_t3 is not None and bench_t3 is not None) else None
            con.execute(
                "UPDATE fact_decision_log SET t1_ret=?, t3_ret=?, t5_ret=?, mae_t3=?, hit=?, "
                "cost_pct=?, t3_net_ret=?, bench_t3_ret=?, excess_t3_ret=?, "
                "horizon_used=?, evaluated=TRUE, outcome_ts=? WHERE decision_id=?",
                [fwd.get(1), t3, fwd.get(5), mae, judged.get("hit"),
                 cost, net_t3, bench_t3, excess_t3,
                 judged.get("horizon_used"), _now(), did],
            )
            n += 1
        return n
    finally:
        if con_snap is not None:
            try:
                con_snap.close()
            except Exception:
                pass
        if own:
            con.close()


# ---------- 归因 ----------

def summary(con=None) -> Dict[str, Any]:
    """按 strategy|regime|action 汇总：n / 胜率 / 平均 T+3 / 平均 MAE / 扣费净收益 / 净超额胜率。"""
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        rows = con.execute(
            "SELECT strategy, regime, action, count(*) AS n, "
            "sum(CASE WHEN hit THEN 1 ELSE 0 END) AS wins, "
            "avg(t3_ret) AS avg_t3, avg(mae_t3) AS avg_mae, "
            "avg(t3_net_ret) AS avg_net_t3, "
            "sum(CASE WHEN excess_t3_ret IS NOT NULL AND excess_t3_ret > 0 THEN 1 ELSE 0 END) AS net_wins, "
            "sum(CASE WHEN excess_t3_ret IS NOT NULL THEN 1 ELSE 0 END) AS net_n "
            "FROM fact_decision_log WHERE evaluated = TRUE GROUP BY strategy, regime, action"
        ).fetchall()
        out = {}
        for strat, regime, action, n, wins, avg_t3, avg_mae, avg_net_t3, net_wins, net_n in rows:
            key = f"{strat or '-'}|{regime or '-'}|{action or '-'}"
            out[key] = {
                "n": int(n or 0),
                "win_rate_pct": round((wins or 0) / n * 100, 1) if n else None,
                "avg_ret_pct_t3": round(avg_t3, 2) if avg_t3 is not None else None,
                "avg_mae_pct_t3": round(avg_mae, 2) if avg_mae is not None else None,
                "avg_net_ret_pct_t3": round(avg_net_t3, 2) if avg_net_t3 is not None else None,
                "net_win_rate_pct": round((net_wins or 0) / net_n * 100, 1) if net_n else None,
                "net_n": int(net_n or 0),
            }
        return out
    finally:
        if own:
            con.close()


def net_stats(con=None) -> Dict[str, Any]:
    """整体扣费净收益 + 净超额汇总（供影子日记录/网页展示）。"""
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        r = con.execute(
            "SELECT count(*) AS n, avg(t3_ret) AS avg_t3, avg(t3_net_ret) AS avg_net_t3, "
            "avg(excess_t3_ret) AS avg_excess, "
            "sum(CASE WHEN excess_t3_ret IS NOT NULL AND excess_t3_ret > 0 THEN 1 ELSE 0 END) AS ex_wins, "
            "sum(CASE WHEN excess_t3_ret IS NOT NULL THEN 1 ELSE 0 END) AS ex_n "
            "FROM fact_decision_log WHERE evaluated = TRUE"
        ).fetchone()
        n, avg_t3, avg_net_t3, avg_excess, ex_wins, ex_n = r
        return {
            "n": int(n or 0),
            "avg_ret_pct_t3": round(avg_t3, 2) if avg_t3 is not None else None,
            "avg_net_ret_pct_t3": round(avg_net_t3, 2) if avg_net_t3 is not None else None,
            "avg_excess_pct_t3": round(avg_excess, 2) if avg_excess is not None else None,
            "excess_win_rate_pct": round((ex_wins or 0) / ex_n * 100, 1) if ex_n else None,
            "excess_n": int(ex_n or 0),
        }
    finally:
        if own:
            con.close()


def load_evaluated_rows(con=None, *, limit: int = 10000) -> List[dict]:
    """读取已评估决策行（供影子对比回放）。"""
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        cur = con.execute(
            "SELECT strategy, regime, action, confidence, t3_ret, hit, features_json "
            "FROM fact_decision_log WHERE evaluated = TRUE LIMIT ?",
            [int(limit)],
        )
        cols = [c[0] for c in cur.description]
        out = []
        for r in cur.fetchall():
            d = {c: r[i] for i, c in enumerate(cols)}
            try:
                feats = json.loads(d.get("features_json") or "{}")
            except ValueError:
                feats = {}
            d["score"] = feats.get("score")
            out.append(d)
        return out
    finally:
        if own:
            con.close()


def table_stats(con=None) -> Dict[str, Any]:
    own = con is None
    con = con or _connect()
    try:
        ensure_table(con)
        total = con.execute("SELECT count(*) FROM fact_decision_log").fetchone()[0]
        ev = con.execute("SELECT count(*) FROM fact_decision_log WHERE evaluated = TRUE").fetchone()[0]
        return {"db": DB_PATH, "total": int(total or 0), "evaluated": int(ev or 0)}
    finally:
        if own:
            con.close()


__all__ = [
    "DB_PATH", "ensure_table", "sync_agent_ledger", "ingest_signal_log",
    "evaluate_outcomes", "summary", "load_evaluated_rows", "table_stats",
]
