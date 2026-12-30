# -*- coding: utf-8 -*-
"""live_panel.queries — 缓存快照库 + 运行时 JSON 的只读聚合层。

所有函数返回纯 dict/list，供 FastAPI 直接 JSON 化。原则：
- 收益数字统一用「悲观口径」相关字段（paper_order.pnl / pnl_pct 已是含费口径）；
- 每个聚合带 as_of（源数据时间）与 n（样本量），不裸给胜率；
- 运行时小文件读取失败一律降级为 None，绝不抛给 HTTP 层。
"""
from __future__ import annotations

import bisect
import json
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import duckdb

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PANEL = os.path.dirname(os.path.abspath(__file__))
LIVE_DB = os.path.join(_PANEL, "cache", "live.duckdb")
INDEX_RT_CACHE = os.path.join(_PANEL, "cache", "index_rt.json")

BJ_TZ = timezone(timedelta(hours=8))
RT = os.path.join(_ROOT, "data", "runtime")
AGENT_DIR = os.path.join(RT, "agent")
NEWS_DB = os.path.join(AGENT_DIR, "news.duckdb")

_INDEX_NAMES = {"000001.SH": "上证指数", "000300.SH": "沪深300",
                "399001.SZ": "深证成指", "399006.SZ": "创业板指"}

_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF]")


def _dash(d) -> str:
    """20261210 → 2026-12-10（已是横线格式则原样返回）。"""
    s = str(d or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def _clean_name(raw, code: str, sec_name) -> str:
    """去掉池标签表情与多余空格；名字缺失/等于代码时回落到证券主数据。"""
    base = _EMOJI_RE.sub("", str(raw or "")).strip()
    if not base or base == str(code) or base.replace(" ", "") == str(code):
        base = str(sec_name or "").strip() or str(code)
    return base.replace(" ", "")


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def _age_min(path: str) -> float | None:
    try:
        return round((datetime.now(BJ_TZ).timestamp() - os.path.getmtime(path)) / 60.0, 1)
    except OSError:
        return None


def _load_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _connect() -> duckdb.DuckDBPyConnection | None:
    if not os.path.exists(LIVE_DB):
        return None
    try:
        return duckdb.connect(LIVE_DB, read_only=True)
    except Exception:
        return None


def _rows(con, sql: str, params=None):
    try:
        return con.execute(sql, params or []).fetchall()
    except Exception:
        return []


def _one(con, sql: str, params=None, default=None):
    r = _rows(con, sql, params)
    return r[0][0] if r and r[0] else default


def _dict_rows(con, sql: str, params=None):
    try:
        cur = con.execute(sql, params or [])
        cols = [d[0] for d in cur.description] if cur.description else []
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# P0 状态条
# ---------------------------------------------------------------------------
def status() -> dict:
    lock = _load_json(os.path.join(RT, "state", "daemon.lock")) or {}
    hb_file = os.path.join(RT, "observability", "daemon_heartbeat.jsonl")
    hb_last = None
    try:
        with open(hb_file, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            tail = f.read().decode("utf-8", "ignore").strip().splitlines()
        if tail:
            hb_last = json.loads(tail[-1])
    except (OSError, ValueError):
        pass

    tasks_raw = _load_json(os.path.join(RT, "observability", "daemon_task_matrix.json")) or {}
    tasks = []
    for name, t in (tasks_raw.items() if isinstance(tasks_raw, dict) else []):
        if isinstance(t, dict):
            tasks.append({
                "name": name,
                "status": t.get("last_status"),
                "last_ok": t.get("last_ok_bj"),
                "last_fail": t.get("last_fail_bj"),
            })

    sentiment = _load_json(os.path.join(RT, "state", "h1_sentiment_latest.json")) or {}
    breaker = _load_json(os.path.join(RT, "state", "intraday_breaker.json")) or {}
    gate = _load_json(os.path.join(RT, "state", "go_live_gate.json")) or {}
    project_stop = _load_json(os.path.join(RT, "state", "project_stop.json")) or {}

    hb_age = _age_min(hb_file)
    items = {
        "daemon": {
            "ok": bool(lock) and hb_age is not None and hb_age < 5,
            "pid": lock.get("pid"),
            "started_at": lock.get("started_at_human"),
            "heartbeat_age_min": hb_age,
            "rss_mb": (hb_last or {}).get("rss_mb"),
        },
        "sentiment": {
            "state": sentiment.get("state"),
            "score": sentiment.get("score"),
            "shadow_only": sentiment.get("shadow_only"),
            "as_of": sentiment.get("ts"),
        },
        "breaker": {
            "triggered": bool(breaker.get("full_exit_done") or breaker.get("pending_next_day")),
            "day_pct": breaker.get("day_pct"),
            "mode": breaker.get("mode"),
            "as_of": breaker.get("last_check"),
        },
        "gate": {
            "allowed": gate.get("allowed"),
            "reasons_count": len(gate.get("reasons") or []),
            "checked_at": gate.get("checked_at"),
            "n_trades": (gate.get("metrics") or {}).get("n_trades"),
            "avg_pnl_pct": (gate.get("metrics") or {}).get("avg_pnl_pct"),
            "pf": (gate.get("metrics") or {}).get("profit_factor"),
            "red_cards": len(gate.get("red_cards") or []),
        },
        "project_stop": {
            "triggered": project_stop.get("tuition_triggered"),
            "current_mdd_pct": project_stop.get("current_mdd_pct"),
            "as_of": project_stop.get("checked_at"),
        },
        "tasks": sorted(tasks, key=lambda x: str(x.get("last_ok") or ""), reverse=True)[:16],
    }
    degraded = [k for k, v in items.items() if isinstance(v, dict) and v.get("ok") is False] \
        if "daemon" in items else []
    return {"now": _bj_now().strftime("%Y-%m-%d %H:%M:%S"), "items": items, "degraded": degraded}


# ---------------------------------------------------------------------------
# P1 模拟仓
# ---------------------------------------------------------------------------
def overview() -> dict:
    out = {"ok": False}
    con = _connect()
    if con is None:
        out["error"] = "缓存库不存在或不可读，等待导出器首次运行"
        return out
    try:
        acct = _rows(con, """
            select account_id, cash, trading_day_index, last_equity_date, initial_capital
            from paper_account limit 1
        """)
        if not acct:
            out["error"] = "paper_account 为空"
            return out
        aid, cash, day_no, last_eq_date, init_cap = acct[0]

        eq_rows = _rows(con, """
            select trade_date, total_asset, cum_return, drawdown_pct, daily_pnl_pct, position_count
            from paper_equity_daily order by trade_date
        """)
        equity = [{
            "date": _dash(r[0]), "total_asset": r[1], "cum_return": r[2],
            "drawdown_pct": r[3], "daily_pnl_pct": r[4], "positions": r[5],
        } for r in eq_rows]

        # 【2026-12-22 P0-3】基准对比（可选列：老快照可能没有 bench_* 列，缺失则留空）
        bench_map = {}
        try:
            for r in _rows(con, """
                select trade_date, bench_return, bench2_return
                from paper_equity_daily order by trade_date
            """):
                bench_map[_dash(r[0])] = (r[1], r[2])
        except Exception:  # noqa: BLE001
            bench_map = {}
        _ic = init_cap or 3_000_000
        _cum_hs = 1.0
        _cum_c5 = 1.0
        _hit_hs = _hit_c5 = False
        _bench_hs_pct = _bench_c5_pct = None
        _peak = 0.0
        for e in equity:
            # 真·累计：用 total_asset/初始本金，避免历史 cum_return 列的口径问题
            e["cum_return"] = (e["total_asset"] / _ic - 1.0) if (_ic and e["total_asset"]) else 0.0
            # 回撤：滚动峰值口径（含当日），恒 ≤ 0；与治理停机阀（check_tuition_stop）同源，
            # 避免展示历史错值（旧代码在创新高日会写出正回撤）。
            _ta = e["total_asset"]
            if _ta and _ta > _peak:
                _peak = _ta
            e["drawdown_pct"] = (((_ta - _peak) / _peak) if (_peak and _ta) else 0.0)
            b1, b2 = bench_map.get(e["date"], (None, None))
            if b1 is not None:
                _cum_hs *= (1.0 + b1)
                _hit_hs = True
            if b2 is not None:
                _cum_c5 *= (1.0 + b2)
                _hit_c5 = True
            e["bench_hs300_cum"] = (_cum_hs - 1.0) if _hit_hs else None
            e["bench_csi500_cum"] = (_cum_c5 - 1.0) if _hit_c5 else None
            e["excess_hs300_cum"] = (e["cum_return"] - e["bench_hs300_cum"]) if (e["bench_hs300_cum"] is not None) else None
            if _hit_hs:
                _bench_hs_pct = (_cum_hs - 1.0) * 100
            if _hit_c5:
                _bench_c5_pct = (_cum_c5 - 1.0) * 100

        # 最近开市日序列（降序，'YYYY-MM-DD'），用于计算持仓交易日数
        cal = [r[0] for r in _rows(con, """
            select trade_date from dim_trade_calendar
            where is_open order by trade_date desc limit 400
        """)]
        latest_open = cal[0] if cal else None

        pos_rows = _rows(con, """
            select p.code, p.name, p.pool, p.strategy_ids, p.buy_date, p.buy_price_exec,
                   p.shares, p.stop_loss_price, p.take_profit_price, p.last_price,
                   p.unrealized_pnl, p.unrealized_pnl_pct, p.leg1_done, p.leg2_done,
                   p.unrealized_pnl_pct is not null and p.unrealized_pnl_pct >= 0,
                   s.name, p.stop_width_pct, p.atr_pct, p.leg1_price, p.leg2_price,
                   p.breakeven_price, p.max_price_since_buy, p.rule_version
            from paper_position p
            left join dim_security s on s.symbol = p.code
            order by p.unrealized_pnl_pct desc nulls last
        """)
        positions = []
        norm_cal = [str(x).replace("-", "") for x in cal]
        latest = norm_cal[0] if norm_cal else None
        for r in pos_rows:
            buy_date = _dash(r[4])
            hold_days = None
            if buy_date and latest:
                bd = buy_date.replace("-", "")
                if bd > latest:
                    hold_days = 1      # 日历尚未覆盖到买入日：买入当日计第 1 天
                else:
                    hold_days = sum(1 for d in norm_cal if bd <= d <= latest)
            positions.append({
                "code": r[0],
                "name": _clean_name(r[1], r[0], r[15]),
                "pool": r[2], "strategies": r[3],
                "buy_date": buy_date, "buy_price": r[5], "shares": r[6],
                "stop_loss": r[7], "take_profit": r[8], "last_price": r[9],
                "pnl": round(r[10], 2) if r[10] is not None else None,
                "pnl_pct": round(r[11] * 100, 2) if r[11] is not None else None,
                "stop_dist_pct": (round((r[9] / r[7] - 1) * 100, 2)
                                  if (r[9] and r[7]) else None),
                "leg1_done": r[12], "leg2_done": r[13],
                "stop_width_pct": (round(r[16] * 100, 2) if r[16] is not None and r[16] <= 1
                                   else (_r2(r[16]) if r[16] is not None else None)),
                "atr_pct": _r2(r[17]), "leg1_price": _r2(r[18]), "leg2_price": _r2(r[19]),
                "breakeven_price": _r2(r[20]), "peak_price": _r2(r[21]),
                "rule_version": r[22],
                "hold_days": hold_days,
                "latest_open": latest_open,
            })

        market_value = sum((p["last_price"] or p["buy_price"] or 0) * (p["shares"] or 0)
                           for p in positions) if positions else 0.0
        total_asset = (cash or 0) + (market_value or 0)
        unreal_pnl = sum(p["pnl"] or 0 for p in positions)

        # 今日已实现
        last_date = _one(con, "select max(trade_date) from paper_order where side='SELL'")
        today_realized = _one(con, """
            select coalesce(sum(pnl),0) from paper_order
            where side='SELL' and trade_date = ?
        """, [last_date], 0.0) if last_date else 0.0
        sells_n = _one(con, """
            select count(*) from paper_order where side='SELL' and trade_date = ?
        """, [last_date], 0) if last_date else 0

        # 浮动盈亏当日变化（相对昨收）由前端另行着色；此处仅给累计
        init_cap = init_cap or 3_000_000
        max_dd = min((e["drawdown_pct"] or 0) for e in equity) if equity else 0.0

        out.update({
            "ok": True,
            "account_id": aid,
            "cash": round(cash or 0, 2),
            "market_value": round(market_value, 2),
            "total_asset": round(total_asset, 2),
            "initial_capital": init_cap,
            "cum_return_pct": round((total_asset / init_cap - 1) * 100, 3),
            "unrealized_pnl": round(unreal_pnl, 2),
            "today_realized": round(today_realized, 2),
            "today_sells": sells_n,
            "mdd_pct": round(max_dd * 100, 2),
            # 【2026-12-22 P0-3】基准与超额（累计，%）
            "bench_hs300_pct": round(_bench_hs_pct, 3) if _bench_hs_pct is not None else None,
            "bench_csi500_pct": round(_bench_c5_pct, 3) if _bench_c5_pct is not None else None,
            "excess_hs300_pct": (round((total_asset / init_cap - 1) * 100 - _bench_hs_pct, 3)
                                 if _bench_hs_pct is not None else None),
            "trading_day_index": day_no,
            "last_equity_date": _dash(last_eq_date),
            "latest_open": latest_open,
            "equity": equity,
            "positions": positions,
        })
        return out
    finally:
        con.close()


# ---------------------------------------------------------------------------
# P2 今日信号/成交/被拦
# ---------------------------------------------------------------------------
def activity(limit: int = 60) -> dict:
    con = _connect()
    if con is None:
        return {"ok": False, "error": "缓存库不可用"}
    try:
        last_date = _one(con, "select max(trade_date) from paper_order")

        orders = [{
            "date": _dash(r[0]), "side": r[1], "code": r[2],
            "name": _clean_name(r[3], r[2], r[10]),
            "strategies": r[4], "price": r[5], "shares": r[6],
            "pnl": round(r[7], 2) if r[7] is not None else None,
            "pnl_pct": round(r[8] * 100, 2) if r[8] is not None else None,
            "exit_reason": r[9],
            "ts": str(r[11]) if r[11] is not None else None,
            "strategy_names": r[12],
        } for r in _rows(con, """
            select o.trade_date, o.side, o.code, o.name, o.strategy_ids, o.exec_price, o.shares,
                   o.pnl, o.pnl_pct, o.exit_reason, s.name, o.order_ts, o.strategy_names
            from paper_order o
            left join dim_security s on s.symbol = o.code
            where o.side in ('BUY','SELL')
            order by o.order_ts desc limit ?
        """, [limit])]

        skips = [{
            "code": r[0], "name": _clean_name(r[1], r[0], r[5]),
            "strategies": r[2], "reason": r[3], "score": r[4],
            "strategy_names": r[6],
        } for r in _rows(con, """
            select o.code, o.name, o.strategy_ids, coalesce(o.skip_reason, o.note), o.signal_score,
                   s.name, o.strategy_names
            from paper_order o
            left join dim_security s on s.symbol = o.code
            where o.side='SKIP' and o.trade_date = ?
            order by o.signal_score desc nulls last limit 40
        """, [last_date])] if last_date else []

        pending = [{
            "date": _dash(r[0]), "pool": r[1], "code": r[2],
            "name": _clean_name(r[3], r[2], r[8]),
            "score": r[4], "status": r[5], "is_obs": r[6], "drop_reason": r[7],
        } for r in _rows(con, """
            select ps.signal_date, ps.pool, ps.code, ps.name, ps.score, ps.status, ps.is_obs,
                   ps.drop_reason, s.name
            from paper_pending_signal ps
            left join dim_security s on s.symbol = ps.code
            order by ps.signal_date desc, ps.created_ts desc limit 40
        """)]

        p5 = _load_json(os.path.join(RT, "state", "p5_last_session.json")) or {}
        p5_items = (p5.get("items") or [])[:15]

        return {
            "ok": True, "last_trade_date": _dash(last_date),
            "orders": orders, "skips": skips, "pending": pending,
            "p5": {"date": _dash(p5.get("p5_trade_date")), "regime": p5.get("regime"),
                   "items": p5_items, "written_at": p5.get("written_at_bj")},
        }
    finally:
        con.close()


# ---------------------------------------------------------------------------
# P3 判卷角
# ---------------------------------------------------------------------------
def judge() -> dict:
    gate = _load_json(os.path.join(RT, "state", "go_live_gate.json")) or {}
    snap = _load_json(os.path.join(_ROOT, "data", "strategy_effectiveness_ui_snapshot.json")) or {}
    scoreboard = _load_json(os.path.join(RT, "state", "scoreboard.json")) or None

    strategies = []
    stats = snap.get("stats") or {}
    maturity = snap.get("maturity") or {}
    for sid, s in sorted(stats.items(), key=lambda kv: -(kv[1].get("n_evaluated") or 0)):
        n = s.get("n_evaluated") or 0
        strategies.append({
            "id": sid, "n": n,
            "win_rate": round(s["win_rate"] * 100, 1) if s.get("win_rate") is not None else None,
            "avg_return": round(s["avg_return"], 2) if s.get("avg_return") is not None else None,
            "avg_net_return": round(s["avg_net_ret"], 2) if s.get("avg_net_ret") is not None else None,
            "n_days": s.get("primary_n_days"),
        })
        if len(strategies) >= 40:
            break

    # 双账本对照：信号账本(T+5 净收益, 研究口径) vs 模拟盘已平仓(资金口径)
    ledger = []
    con = _connect()
    if con is not None:
        try:
            ledger = [{
                "id": r[0], "n_signals": r[1],
                "sig_net5": round(r[2], 2) if r[2] is not None else None,
                "paper_n": r[3] or 0,
                "paper_pnl": round(r[4], 2) if r[4] is not None else None,
            } for r in _rows(con, """
                select l.strategy_id,
                       count(distinct l.log_id),
                       avg(p.net_return_pct),
                       count(distinct o.order_id),
                       avg(o.pnl_pct)*100
                from signal_strategy_ledger l
                left join signal_pnl p on p.log_id = l.log_id and p.n_days = 5
                left join paper_order o
                       on o.side='SELL' and o.pnl is not null
                      and list_contains(string_split(o.strategy_ids, ','), l.strategy_id)
                group by 1 having count(distinct l.log_id) >= 10
                order by 2 desc limit 20
            """)]
        finally:
            con.close()

    red_cards = [{"id": r.get("strategy_id"), "n": r.get("n"),
                  "avg_pnl_pct": r.get("avg_pnl_pct"), "reason": r.get("reason")}
                 for r in (gate.get("red_cards") or [])]

    return {
        "ok": True,
        "gate": {
            "allowed": gate.get("allowed"),
            "checked_at": gate.get("checked_at"),
            "metrics": gate.get("metrics"),
            "reasons": gate.get("reasons") or [],
            "red_cards": red_cards,
        },
        "strategies": strategies,
        "caliber": ledger,
        "snapshot": {
            "generated_at": snap.get("generated_at"),
            "stat_date": snap.get("stat_date"),
            "mode": snap.get("mode"),
            "maturity": {"total_evaluated": maturity.get("total_evaluated"),
                         "signals_total": maturity.get("signals_total")},
            "notice": snap.get("notice"),
            "index_quotes": snap.get("index_quotes") or [],
        },
        "scoreboard": scoreboard,
    }


# ---------------------------------------------------------------------------
# 市场指数条
# ---------------------------------------------------------------------------
# A 股实时指数（Sina 行情快照；失败自动回落 index_daily 昨收）
#   · 面板只读，但指数报价不属于"库写"，允许短超时直连；任何异常都降级
#   · 12 秒进程内缓存 + 磁盘缓存，保证 15 秒自动刷新时最多 1 次外呼
# ---------------------------------------------------------------------------
_INDEX_RT_CODES = {
    "sh000001": "000001.SH", "sz399001": "399001.SZ",
    "sz399006": "399006.SZ", "sh000300": "000300.SH",
    "sh000905": "000905.SH",
}
_INDEX_RT_TTL = 12.0
_INDEX_RT_TTL_FAIL = 30.0
_INDEX_RT_LOCK = threading.Lock()
_INDEX_RT_MEM = {"at": 0.0, "items": {}, "quote_ts": None, "error": "", "stale": False,
                 "fail_until": 0.0}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"\d{2}:\d{2}:\d{2}")


def _parse_tencent_index(raw_text: str) -> dict:
    """解析 qt.gtimg.cn 指数返回。

    格式：v_sh000001="1~上证指数~000001~最新~昨收~今开~...~20261222133654~涨跌~涨跌%~高~低~..."
    """
    items: dict = {}
    for m in re.finditer(r'v_(sh|sz)(\d{6})="([^"]*)"', raw_text or ""):
        code = m.group(1) + m.group(2)
        ts_code = _INDEX_RT_CODES.get(code)
        fields = [x.strip() for x in m.group(3).split("~")]
        if not ts_code or len(fields) < 35:
            continue
        try:
            cur = float(fields[3])
            prev = float(fields[4])
        except (TypeError, ValueError):
            continue
        if cur <= 0:
            continue
        pct = float(fields[32]) if fields[32] not in ("", "-") else None
        if pct is None:
            pct = round((cur / prev - 1) * 100, 2) if prev > 0 else 0.0
        ts = fields[30]
        quote_ts = None
        if re.fullmatch(r"\d{14}", ts):
            quote_ts = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}:{ts[12:]}"
        items[ts_code] = {
            "name": fields[1], "close": cur, "prev_close": prev,
            "pct": round(pct, 2), "quote_ts": quote_ts,
        }
    return items


def _index_realtime(force: bool = False) -> dict:
    now = time.time()
    with _INDEX_RT_LOCK:
        ttl = _INDEX_RT_TTL_FAIL if _INDEX_RT_MEM.get("fail_until", 0.0) > now else _INDEX_RT_TTL
        if not force and _INDEX_RT_MEM["items"] and (now - _INDEX_RT_MEM["at"]) < ttl:
            return dict(_INDEX_RT_MEM)
        if not _INDEX_RT_MEM["items"]:
            cached = _load_json(INDEX_RT_CACHE) or {}
            if cached.get("items"):
                _INDEX_RT_MEM.update({"items": cached["items"], "quote_ts": cached.get("quote_ts"),
                                      "stale": True, "at": float(cached.get("at") or 0.0)})
        url = "https://qt.gtimg.cn/q=" + ",".join(_INDEX_RT_CODES)
        items: dict = {}
        err = ""
        try:
            req = urllib.request.Request(url, headers={
                "Referer": "https://gu.qq.com",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            })
            raw_bytes = urllib.request.urlopen(req, timeout=4.0).read()
            text = ""
            for enc in ("gbk", "gb18030", "utf-8"):
                try:
                    cand = raw_bytes.decode(enc)
                except UnicodeDecodeError:
                    continue
                if "上证" in cand or "深证" in cand or "沪深" in cand:
                    text = cand
                    break
                text = text or cand
            items = _parse_tencent_index(text)
        except Exception as exc:  # noqa: BLE001 —— 面板渲染绝不因行情源失败而报错
            err = f"{type(exc).__name__}: {str(exc)[:120]}"
        if items:
            quote_ts = max((v.get("quote_ts") or "" for v in items.values()), default="") or None
            _INDEX_RT_MEM.update({"at": now, "items": items, "quote_ts": quote_ts,
                                  "error": "", "stale": False, "fail_until": 0.0})
            try:
                os.makedirs(os.path.dirname(INDEX_RT_CACHE), exist_ok=True)
                with open(INDEX_RT_CACHE, "w", encoding="utf-8") as f:
                    json.dump({"at": now, "quote_ts": quote_ts, "items": items}, f,
                              ensure_ascii=False, indent=1)
            except OSError:
                pass
        else:
            _INDEX_RT_MEM.update({"error": err or "行情源无返回", "stale": bool(_INDEX_RT_MEM["items"]),
                                  "fail_until": now + _INDEX_RT_TTL_FAIL, "at": now})
        return dict(_INDEX_RT_MEM)


def market() -> dict:
    out = {"ok": True, "indices": [], "as_of": None, "sentiment": None, "breaker": None}
    con = _connect()
    if con is not None:
        try:
            rows = _rows(con, """
                select ts_code, trade_date, close, pct_chg
                from index_daily where ts_code in ('000001.SH','000300.SH','399001.SZ','399006.SZ')
                order by trade_date desc limit 20
            """)
        finally:
            con.close()
    else:
        rows = []
    per: dict = {}
    for ts, td, close, pct in rows:
        per.setdefault(ts, []).append({"date": str(td), "close": close, "pct": pct})
    dates = []
    rt = _index_realtime()
    rt_items = rt.get("items") or {}
    for ts in _INDEX_NAMES:
        lst_desc = per.get(ts) or []
        lst = lst_desc[::-1]  # 升序
        chg5 = None
        entry = None
        if lst:
            if len(lst) >= 6 and lst[-6]["close"]:
                chg5 = round((lst[-1]["close"] / lst[-6]["close"] - 1) * 100, 2)
            dates.append(lst[-1]["date"])
            entry = {
                "code": ts, "name": _INDEX_NAMES.get(ts, ts),
                "close": lst[-1]["close"], "pct": lst[-1]["pct"], "chg5": chg5,
                "date": lst[-1]["date"], "source": "daily", "quote_ts": None, "stale": False,
            }
        live = rt_items.get(ts)
        if live:
            if entry is None:
                entry = {"code": ts, "name": live.get("name") or _INDEX_NAMES.get(ts, ts),
                         "close": live.get("close"), "pct": live.get("pct"), "chg5": None,
                         "date": (live.get("quote_ts") or "")[:10], "source": "realtime",
                         "quote_ts": live.get("quote_ts"), "stale": bool(rt.get("stale"))}
            else:
                entry.update({"close": live.get("close"), "pct": live.get("pct"),
                              "source": "realtime", "quote_ts": live.get("quote_ts"),
                              "stale": bool(rt.get("stale"))})
        if entry:
            out["indices"].append(entry)
    if dates:
        out["as_of"] = max(dates)
    out["quote_as_of"] = rt.get("quote_ts")
    out["realtime"] = {
        "ok": bool(rt_items), "stale": bool(rt.get("stale")),
        "error": rt.get("error") or "", "quote_ts": rt.get("quote_ts"),
    }
    out["sentiment"] = _load_json(os.path.join(RT, "state", "h1_sentiment_latest.json"))
    out["breaker"] = _load_json(os.path.join(RT, "state", "intraday_breaker.json"))

    # 外盘（日经/KOSPI/纳指期货）：只读 data/cache/global_board.json（面板不发网络请求）
    out["global"] = []
    out["global_cache"] = None
    gb = _load_json(os.path.join(_ROOT, "data", "cache", "global_board.json"))
    if gb:
        out["global_cache"] = {"at": gb.get("at"), "saved_at": gb.get("_saved_at"),
                               "stale": bool(gb.get("stale"))}
        # 固定顺序：日韩打头（用户重点），其后纳指期货/综合/金/油
        want = {"jp_n225": "日经225", "kr_kospi": "KOSPI",
                "us_nq": "纳指期货(23h)", "us_ixic": "纳指综合",
                "gold_comex": "COMEX金", "oil_wti": "WTI原油"}
        kv: dict = {}
        for g in (gb.get("groups") or {}).values():
            for it in (g.get("items") or []):
                k = it.get("key")
                if k in want:
                    kv[k] = it
        for k in ("jp_n225", "kr_kospi", "us_nq", "us_ixic", "gold_comex", "oil_wti"):
            it = kv.get(k)
            if it:
                out["global"].append({
                    "key": k, "label": want[k], "close": it.get("close"),
                    "pct": it.get("pct_chg"), "quote_ts": it.get("quote_ts"),
                    "source": it.get("source"),
                })
    return out


# ---------------------------------------------------------------------------
# 市场热度：板块（当日行业加权涨幅 + 近 1 周 / 近 1 月累计涨幅，现算）
# 展示口径：最强板块（best）与最弱板块（worst）同时给出，不再展示热股榜。
# ---------------------------------------------------------------------------
PERIOD_WEEK_DAYS = 5
PERIOD_MONTH_DAYS = 21
SECTOR_EXTREME_K = 6


def _sector_period_returns(con) -> dict:
    """行业近 5 / 21 个交易日「市值加权日涨跌幅」的累计值（收盘口径，%）。

    口径说明：先按每个交易日对行业内个股做 circ_mv 市值加权，再对加权日收益做乘法累乘，
    因此与当日「行业加权涨幅」同源、可相加阅读；不含分红与成分调整，
    仅用于横向比较板块强弱，不作为指数官方收益。
    """
    try:
        rows = _rows(con, """
            WITH dates AS (
                SELECT DISTINCT trade_date FROM daily_data ORDER BY trade_date DESC LIMIT ?
            ),
            pd_day AS (
                SELECT d.trade_date, s.industry,
                       sum(d.pct_chg * d.circ_mv) / nullif(sum(d.circ_mv), 0) AS pw
                FROM daily_data d
                JOIN dim_security s ON s.ts_code = d.ts_code
                WHERE d.trade_date IN (SELECT trade_date FROM dates)
                  AND d.pct_chg IS NOT NULL
                  AND s.industry IS NOT NULL
                  AND s.industry <> ''
                  AND d.circ_mv > 0
                GROUP BY 1, 2
            ),
            rn AS (
                SELECT industry, pw,
                       row_number() OVER (PARTITION BY industry ORDER BY trade_date DESC) AS rk
                FROM pd_day
            )
            SELECT industry,
                   round((exp(sum(CASE WHEN rk <= ? THEN ln(1 + pw / 100.0) END)) - 1) * 100, 2) AS pct_5d,
                   round((exp(sum(ln(1 + pw / 100.0))) - 1) * 100, 2) AS pct_21d,
                   count(*) AS days
            FROM rn
            GROUP BY 1
            HAVING count(*) >= ?
        """, [PERIOD_MONTH_DAYS, PERIOD_WEEK_DAYS, PERIOD_WEEK_DAYS])
        return {
            str(r[0]): {"pct_5d": r[1], "pct_21d": r[2], "days": int(r[3] or 0)}
            for r in rows if r and r[0]
        }
    except Exception:  # noqa: BLE001
        return {}


def _decorate_sectors(sectors, periods: dict) -> list:
    """把 5 日 / 21 日累计涨跌并入板块行（缺数据留 None，不编造）。"""
    out = []
    for s in sectors or []:
        p = periods.get(str((s or {}).get("name") or "")) or {}
        row = dict(s)
        row["pct_5d"] = p.get("pct_5d")
        row["pct_21d"] = p.get("pct_21d")
        row["period_days"] = p.get("days")
        out.append(row)
    return out


def _split_sector_extremes(sectors, k: int = SECTOR_EXTREME_K) -> tuple:
    """按当日加权涨幅排序，返回（最强 k 条降序，最弱 k 条升序）。"""
    ranked = sorted(
        [s for s in (sectors or []) if s.get("pct_w") is not None],
        key=lambda s: float(s.get("pct_w") or 0.0), reverse=True,
    )
    if len(ranked) <= k:
        return ranked, []
    return ranked[:k], ranked[-k:][::-1]


def heat() -> dict:
    out = {"ok": True, "as_of": None, "sectors": [], "sectors_best": [], "sectors_worst": [],
           "source": "daily",
           "quote_ts": None, "age_min": None, "universe_n": None, "limit_up_total": None,
           "period_as_of": None,
           "period_window": {"week": PERIOD_WEEK_DAYS, "month": PERIOD_MONTH_DAYS},
           "capital_flow": {"available": False,
                            "reason": "raw_daily_quotes.net_main_amount 等资金流字段全表为空"
                                      "（数据中心未灌该字段），页面不编造数字；成交额分位仅作替代观察"},
           "disclosures": []}
    # ---- 盘中 30 分钟采样优先（live_panel/heat_rt.py 由看板线程刷新）----
    try:
        from . import heat_rt as _heat_rt  # noqa: WPS433 —— 包内导入（测试/包方式）
    except Exception:
        try:
            import heat_rt as _heat_rt  # 面板 server.py 直接运行时的同级导入
        except Exception:
            _heat_rt = None
    cached = (_heat_rt.read() if _heat_rt else None) or {}
    today = _bj_now().strftime("%Y-%m-%d")
    if cached.get("ok") and cached.get("as_of") == today and (cached.get("sectors") or []):
        con = _connect()
        periods: dict = {}
        period_as_of = None
        try:
            if con is not None:
                periods = _sector_period_returns(con)
                period_as_of = _one(con, "select max(trade_date) from daily_data")
        except Exception:  # noqa: BLE001
            periods = {}
        finally:
            if con is not None:
                con.close()
        sectors = _decorate_sectors(cached.get("sectors") or [], periods)
        best, worst = _split_sector_extremes(sectors)
        rt_bd = breadth_snapshot()
        out.update({
            "sectors": sectors,
            "sectors_best": best,
            "sectors_worst": worst,
            "as_of": cached.get("as_of"),
            "period_as_of": str(period_as_of) if period_as_of else None,
            "source": "intraday",
            "quote_ts": cached.get("quote_ts"),
            "universe_n": cached.get("universe_n"),
            "limit_up_total": (rt_bd.get("limit_up")
                               if rt_bd.get("realtime")
                               else cached.get("limit_up_total")),
            "age_min": round((_bj_now().timestamp() - float(cached.get("ts") or 0)) / 60.0, 1),
        })
        out["disclosures"].append(
            "盘中热度：各行业成交额前列个股按昨日成交额加权，每 10 分钟刷新一次（抽样口径，非全市场）")
        out["disclosures"].append(
            f"近 1 周 / 1 月涨跌幅：行业市值加权日收益累乘（收盘口径，截至 {out['period_as_of'] or '—'}），"
            "盘中当日未计入")
        return out

    # ---- 日线兜底：上一交易日全市场口径 ----
    con = _connect()
    if con is None:
        out["ok"] = False
        out["error"] = "缓存库不可用"
        return out
    try:
        latest = _one(con, "select max(trade_date) from daily_data")
        out["as_of"] = str(latest) if latest else None
        if latest:
            # 板块：当日各行业「市值加权涨幅 + 成交额（amount 千元 → 亿元 = ÷1e5）」
            for r in _rows(con, """
                select s.industry,
                       count(*) n,
                       round(sum(d.pct_chg * d.circ_mv) / nullif(sum(d.circ_mv), 0), 2) pct_w,
                       round(sum(d.amount) / 1e5, 1) amount_yi,
                       round(avg(d.pct_chg), 2) pct_avg
                from daily_data d
                join dim_security s on s.ts_code = d.ts_code
                where d.trade_date = ? and s.industry is not null and d.pct_chg is not null
                group by 1
                having count(*) >= 3
                order by pct_w desc limit 40
            """, [latest]):
                out["sectors"].append({"name": r[0], "n": r[1], "pct_w": r[2],
                                       "amount_yi": r[3], "pct_avg": r[4]})
            periods = _sector_period_returns(con)
            out["period_as_of"] = str(latest)
            out["sectors"] = _decorate_sectors(out["sectors"], periods)
            out["sectors_best"], out["sectors_worst"] = _split_sector_extremes(out["sectors"])
            out["disclosures"].append(
                f"板块为 {out['as_of']} 当日行业市值加权涨幅（现算）；sw_sector_daily 表截至 2026-11-20（陈旧），未采用")
            out["disclosures"].append(
                f"近 1 周 / 1 月涨跌幅：行业市值加权日收益累乘（收盘口径，截至 {out['period_as_of'] or '—'}）")
    finally:
        con.close()
    return out


# ---------------------------------------------------------------------------
# 新闻流 + 公告日历（A1 产物；news.duckdb 被 worker 写时读失败自动降级）
# ---------------------------------------------------------------------------
_MACRO_POLICY_RE = re.compile(
    "央行|降准|降息|LPR|MLF|逆回购|社融|CPI|PPI|GDP|PMI|美联储|关税|汇率|人民币|国债|"
    "财政|证监会|国务院|发改委|工信部|商务部|财政部|监管|新规|规划|补贴|出口|进口|"
    "贸易|退税|专项债|中央经济|政治局|国常会|IPO|注册制"
)
_STOCK_REPORT_RE = re.compile(
    "评级|目标价|首予|维持|增持|减持|买入|卖出|研报|调研|公告|拟推出|拟|回购|中标|签约|"
    "达成|签署|协议|业绩预告|股东|高管|涨停|跌停|龙虎榜|涨超|涨逾|跌超|跌逾|盘中|早盘|午后"
)
_INDUSTRY_RE = re.compile(
    "原油|黄金|铜|锂|稀土|半导体|芯片|新能源|光伏|储能|人工智能|算力|机器人|汽车|医药|"
    "创新药|军工|有色|煤炭|钢铁|航运|集运|运价|房地产|地产|消费|零售|金融|券商|保险|银行|"
    "电力|通信|5G|农业|化工|机械|电池|风电|氢能|核电|并购|重组|分红|退市|市值管理|"
    "板块|行业|概念|指数|大盘|两市|A股|港股|美股|北向|南向|资金|净流入|净流出|涨幅居前|跌幅居前|集体|全线"
)


_STOCK_CODE_RE = re.compile(r"\d{6}")
_ST_NAME_RE = re.compile(r"ST[\u4e00-\u9fa5A-Za-z]")
_STRONG_MACRO_RE = re.compile(
    "央行|证监会|国务院|发改委|工信部|商务部|财政部|美联储|LPR|降准|降息|逆回购|社融|"
    "关税|政治局|国常会|中央经济|专项债|注册制"
)
_COMPANY_VERB_RE = re.compile(
    "评级|目标价|首予|维持|增持|减持|买入|卖出|研报|调研|公告|拟推出|拟|回购|中标|签约|"
    "达成|签署|协议|业绩预告|股东|高管|涨停|跌停|龙虎榜|涨超|涨逾|跌超|跌逾|盘中|早盘|午后|"
    "看涨|看跌|首选|停牌|复牌|筹划|解禁|质押|定增|可转债|问询|处罚|立案|诉讼|仲裁|破产|重整|"
    "结算日|年度|股份|分红|退市|收购|重组|项目中标"
)
_SECTOR_BREADTH_RE = re.compile(
    "板块|行业|概念|股早盘|涨幅居前|跌幅居前|集体|全线|集运|运价|指数|大盘|两市|"
    "涨停潮|跌停潮|主力资金|北向|南向|净流入|净流出"
)


def _news_category(title: str) -> str | None:
    """只保留宏观/政策/行业资讯；个股研报、公告、ST/代码类一律剔除。"""
    t = str(title or "")
    if not t:
        return None
    if _STOCK_CODE_RE.search(t) or _ST_NAME_RE.search(t):
        return None
    if (_COMPANY_VERB_RE.search(t) and not _STRONG_MACRO_RE.search(t)
            and not _SECTOR_BREADTH_RE.search(t)):
        return None
    if _MACRO_POLICY_RE.search(t):
        return "宏观/政策"
    if _INDUSTRY_RE.search(t):
        return "行业"
    return None


def news_feed(limit: int = 40) -> dict:
    out = {"ok": True, "events": [], "coverage": None, "disclosures": []}
    if not os.path.exists(NEWS_DB):
        out["ok"] = False
        out["error"] = "news.duckdb 未建：先运行 agent_worker --task news_poll"
        return out
    try:
        c = duckdb.connect(NEWS_DB, read_only=True)
        try:
            rows = c.execute("""
                select news_id, code, ts_code, title, published_at, impact, impact_score, reasons, url
                from news_events order by published_at desc limit ?
            """, [limit * 6]).fetchall()
            seen_id, seen_title = set(), set()
            for r in rows:
                if r[0] in seen_id:
                    continue
                seen_id.add(r[0])
                title = str(r[3] or "").strip()
                norm = re.sub(r"[\s　]+", "", title)
                if not norm or norm in seen_title:
                    continue
                cat = _news_category(title)
                if not cat:
                    continue  # 个股研报/公告/公告日历类：用户明确不需要，丢弃
                seen_title.add(norm)
                imp = _fnum(r[6])
                if _STRONG_MACRO_RE.search(title):
                    imp += 20.0
                if cat == "宏观/政策":
                    imp += 8.0
                out["events"].append({
                    "news_id": r[0], "code": r[1], "ts_code": r[2], "title": title,
                    "published_at": str(r[4]), "impact": r[5], "score": r[6],
                    "importance": round(imp, 1),
                    "reasons": r[7], "url": r[8], "category": cat,
                })
                if len(out["events"]) >= limit:
                    break
        finally:
            c.close()
        out["events"].sort(key=lambda e: str(e.get("published_at") or ""), reverse=True)
        out["events"].sort(key=lambda e: -(e.get("importance") or 0))
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"news 查询失败（可能 A1 正在写库）: {exc}"
        return out
    # 覆盖率：读最近一条 metrics_only 摘要
    try:
        with open(os.path.join(AGENT_DIR, "news_run_summary.jsonl"), "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("metrics_only"):
                    out["coverage"] = row.get("coverage")
    except OSError:
        pass
    return out


# ---------------------------------------------------------------------------
# Agent 角落（状态 / 预算用量 / 最近卡片 / 台账 / 考卷）
# ---------------------------------------------------------------------------
def agent_view() -> dict:
    out = {"ok": True, "status": {}, "usage": None, "cards": [], "ledger": [],
           "quiz": None, "reports": []}
    out["status"] = _load_json(os.path.join(AGENT_DIR, "agent_status.json")) or {}
    # 用量：今日 calls / est_tokens
    calls, tokens = 0, 0
    usage_lines = []
    try:
        today = _bj_now().strftime("%Y-%m-%d")
        with open(os.path.join(AGENT_DIR, "gateway_usage.jsonl"), "r", encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("date") == today:
                    calls += 1
                    tokens += int(row.get("est_tokens") or 0)
                    usage_lines.append(row)
    except OSError:
        pass
    out["usage"] = {"calls_today": calls, "est_tokens_today": tokens,
                    "last": usage_lines[-3:]}
    # 最近卡片
    try:
        cards_root = os.path.join(AGENT_DIR, "cards")
        dirs = sorted(os.listdir(cards_root)) if os.path.isdir(cards_root) else []
        if dirs:
            d = os.path.join(cards_root, dirs[-1])
            for name in sorted(os.listdir(d))[:15]:
                if not name.endswith(".json"):
                    continue
                card = _load_json(os.path.join(d, name)) or {}
                v = card.get("verdict") or {}
                out["cards"].append({
                    "code": card.get("code"), "name": card.get("name"),
                    "label": v.get("label"), "confidence": v.get("confidence"),
                    "model": card.get("model"), "as_of": card.get("as_of"),
                    "date_dir": dirs[-1],
                })
    except OSError:
        pass
    # 台账最近 10 行
    try:
        with open(os.path.join(AGENT_DIR, "agent_ledger.jsonl"), "r", encoding="utf-8") as f:
            lines = f.readlines()[-10:]
        for line in lines:
            try:
                out["ledger"].append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        pass
    # 最新考卷
    try:
        quiz_dir = os.path.join(AGENT_DIR, "quiz")
        mds = sorted(n for n in os.listdir(quiz_dir) if n.startswith("quiz_") and n.endswith(".md"))
        if mds:
            out["quiz"] = {"file": mds[-1]}
    except OSError:
        pass
    # 最近报告
    try:
        rd = os.path.join(AGENT_DIR, "reports")
        files = sorted(os.listdir(rd)) if os.path.isdir(rd) else []
        out["reports"] = files[-4:]
    except OSError:
        pass
    return out


def evolve_view() -> dict:
    """自我进化全貌：学习态 / 提案 / 影子门禁 / regime advisory / 面板观察 / 决策台账统计。

    全部只读：以 agent 目录下 JSON 为主；决策台账统计尝试只读 duckdb，失败则降级为 None。
    """
    d = AGENT_DIR
    out = {
        "ok": True,
        "as_of": _bj_now().strftime("%Y-%m-%d %H:%M:%S"),
        "learning_state": _load_json(os.path.join(d, "learning_state.json")) or {},
        "proposals": _load_json(os.path.join(d, "proposals.json")) or {},
        "shadow_gate": _load_json(os.path.join(d, "shadow_gate_state.json")) or {},
        "regime_advisory": _load_json(os.path.join(d, "regime_advisory.json")) or {},
        "panel_observation": _load_json(os.path.join(d, "panel_observation.json")) or {},
        "override": _load_json(os.path.join(d, "config_override.json")) or {},
        "decision_log": None,
    }
    # 决策台账统计（agent 自有 decisions.duckdb，只读；并发写时可能锁 → 降级）
    try:
        dbp = os.path.join(d, "decisions.duckdb")
        if os.path.exists(dbp):
            con = duckdb.connect(dbp, read_only=True)
            try:
                total = con.execute("SELECT count(*) FROM fact_decision_log").fetchone()[0]
                ev = con.execute(
                    "SELECT count(*), avg(t3_ret), avg(t3_net_ret), avg(excess_t3_ret), "
                    "sum(CASE WHEN excess_t3_ret > 0 THEN 1 ELSE 0 END), "
                    "sum(CASE WHEN excess_t3_ret IS NOT NULL THEN 1 ELSE 0 END) "
                    "FROM fact_decision_log WHERE evaluated = TRUE"
                ).fetchone()
                cnt, avg_t3, avg_net, avg_ex, ex_w, ex_n = ev
                out["decision_log"] = {
                    "total": int(total or 0), "evaluated": int(cnt or 0),
                    "avg_ret_pct_t3": round(avg_t3, 2) if avg_t3 is not None else None,
                    "avg_net_ret_pct_t3": round(avg_net, 2) if avg_net is not None else None,
                    "avg_excess_pct_t3": round(avg_ex, 2) if avg_ex is not None else None,
                    "excess_win_rate_pct": round((ex_w or 0) / ex_n * 100, 1) if ex_n else None,
                    "excess_n": int(ex_n or 0),
                }
            finally:
                con.close()
    except Exception:
        out["decision_log"] = None
    return out


# ===========================================================================
# ERA4 看板聚合层（O2 服务端聚合）：风险 / 成本 / 退出计划 / 交易质量 / 护照 /
# 分桶归因 / 市场宽度 / 板块资金流。全部只读，异常一律降级，不阻塞主链路。
# ===========================================================================
def _fnum(v, default=0.0):
    try:
        if v is None:
            return default
        x = float(v)
        return default if (x != x or x in (float("inf"), float("-inf"))) else x
    except (TypeError, ValueError):
        return default


def _r2(v, nd=2):
    return round(v, nd) if v is not None else None


def _biz_days_between(d1: str, d2: str, con=None) -> int:
    """两个 YYYYMMDD 之间的开市日数（无日历则退化为自然日差）。"""
    a = str(d1 or "").replace("-", "")[:8]
    b = str(d2 or "").replace("-", "")[:8]
    if not (len(a) == 8 and a.isdigit() and len(b) == 8 and b.isdigit()):
        return 0
    if con is not None:
        try:
            n = _one(con, """
                select count(*) from dim_trade_calendar
                where is_open and trade_date > ? and trade_date <= ?
            """, [a, b], None)
            if n is not None:
                return int(n)
        except Exception:
            pass
    try:
        return max(0, (datetime.strptime(b, "%Y%m%d") - datetime.strptime(a, "%Y%m%d")).days)
    except ValueError:
        return 0


def _rt_breadth():
    """包内/同级导入实时宽度模块；失败返回 None（降级收盘口径）。"""
    try:
        from . import rt_breadth as _mod  # noqa: WPS433
    except Exception:
        try:
            import rt_breadth as _mod  # noqa: WPS433
        except Exception:
            _mod = None
    return _mod


def passport_snapshot(con=None) -> dict:
    """A5 数据护照/新鲜度：门禁护照（daemon 收盘口径）+ 实时观测护照（盘中行情）。"""
    pp = _load_json(os.path.join(RT, "state", "data_passport_current.json")) or {}
    today = _bj_now().strftime("%Y%m%d")
    td = str(pp.get("trade_date") or "").replace("-", "")[:8]
    own = con is None
    if own:
        con = _connect()
    try:
        lag = _biz_days_between(td, today, con) if td else None
    finally:
        if own and con is not None:
            con.close()
    permission = None
    reasons = []
    try:
        from core.observation.passport import evaluate_passport
        ev = evaluate_passport(pp, expected_trade_date=today)
        permission = ev.get("permission")
        reasons = list(ev.get("reasons") or [])
    except Exception:
        if not td or lag is None or lag > 1:
            permission = "data_insufficient"
            reasons = ["数据日期滞后或缺失"]
        else:
            permission = "buy"
    # evaluate_passport 把 DATE_MISMATCH 归到 incomplete，导致覆盖率 100% 也报
    # "coverage=1.0000<0.9500"；面板层纠正这句误导性文案，不改门禁判定。
    cov = pp.get("coverage_ratio")
    reasons = [
        r for r in reasons
        if not (r.startswith("DATA_INSUFFICIENT:coverage=") and cov is not None
                and _fnum(cov) >= 0.95)
    ]
    stale = (permission != "buy") or (lag is None or lag > 1) or (pp.get("quality_status") not in (None, "ok"))
    if permission != "buy" and (lag is None or lag == 0):
        lag = max(1, (datetime.strptime(today, "%Y%m%d") - datetime.strptime(td, "%Y%m%d")).days) if td else None
    gate_pending = (permission != "buy" and (lag or 99) <= 1
                    and pp.get("quality_status") in (None, "ok")
                    and any(r.startswith("PASSPORT_DATE_MISMATCH") for r in reasons))
    if gate_pending:
        reasons.append("今日日线待落库（19:45 晚间增量），买入闸门暂未放行")
    rt = (_rt_breadth().get() if _rt_breadth() else None) or {}
    rt_pp = rt.get("rt_passport") or {}
    rt_live = bool(rt_pp.get("observation_ok") and rt.get("source") == "realtime")
    out = {
        "ok": True,
        "trade_date": _dash(td) if td else None,
        "today": _dash(today),
        "lag_biz_days": lag,
        "coverage_ratio": cov,
        "covered_count": pp.get("covered_count"),
        "universe_count": pp.get("universe_count"),
        "quality_status": pp.get("quality_status"),
        "quality_flags": pp.get("quality_flags") or [],
        "fetched_at": pp.get("fetched_at"),
        "permission": permission,
        "allow_buy": permission == "buy",
        "stale": bool(stale),
        "gate_pending": bool(gate_pending),
        "reasons": reasons,
        "realtime": rt_pp if rt_live else None,
        "realtime_ok": rt_live,
    }
    return out


def risk_snapshot() -> dict:
    """A1 仓位与风险使用率 + A3 退出计划可视化。"""
    con = _connect()
    if con is None:
        return {"ok": False, "error": "缓存库不可用"}
    try:
        acct = _dict_rows(con, "select * from paper_account limit 1")
        a = acct[0] if acct else {}
        cash = _fnum(a.get("cash"))
        init_cap = _fnum(a.get("initial_capital"))
        eq = _dict_rows(con, "select * from paper_equity_daily order by trade_date desc limit 1")
        e = eq[0] if eq else {}
        pos = _dict_rows(con, """
            select p.*, s.industry
            from paper_position p
            left join dim_security s on s.symbol = p.code
            order by p.unrealized_pnl_pct desc nulls last
        """)
        mv = 0.0
        positions = []
        ind_map: dict = {}
        for p in pos:
            px = _fnum(p.get("last_price")) or _fnum(p.get("buy_price_exec"))
            shares = _fnum(p.get("shares"))
            val = px * shares
            mv += val
            bp = _fnum(p.get("buy_price_exec"))
            sl = _fnum(p.get("stop_loss_price"))
            sw = _fnum(p.get("stop_width_pct"))
            mfe = _fnum(p.get("max_price_since_buy"))
            entry_risk = (bp - sl) * shares if sl > 0 and bp > sl else (bp * sw / 100.0 * shares if sw > 0 else 0.0)
            cur_r = ((px - bp) / entry_risk) if entry_risk > 0 else None
            dist_stop = ((px / sl - 1.0) * 100.0) if (px > 0 and sl > 0) else None
            ind = str(p.get("sector") or p.get("industry") or "未分类")
            ind_map[ind] = ind_map.get(ind, 0.0) + val
            positions.append({
                "code": p.get("code"), "name": p.get("name"),
                "pool": p.get("pool"), "shares": int(shares),
                "last_price": px, "buy_price": bp, "market_value": round(val, 2),
                "industry": ind,
                "pnl_pct": round(_fnum(p.get("unrealized_pnl_pct")) * 100.0, 2) if p.get("unrealized_pnl_pct") is not None else None,
                "r_multiple": round(cur_r, 2) if cur_r is not None else None,
                "entry_risk": round(entry_risk, 2),
                "stop_dist_pct": round(dist_stop, 2) if dist_stop is not None else None,
                "stop_width_pct": round(sw * 100.0, 2) if sw and sw <= 1 else (round(sw, 2) if sw else None),
                "atr_pct": _r2(p.get("atr_pct")),
                "leg1_price": _r2(p.get("leg1_price")), "leg2_price": _r2(p.get("leg2_price")),
                "leg1_done": bool(p.get("leg1_done")), "leg2_done": bool(p.get("leg2_done")),
                "breakeven_price": _r2(p.get("breakeven_price")),
                "stop_loss_price": _r2(sl), "take_profit_price": _r2(p.get("take_profit_price")),
                "peak_price": _r2(mfe),
                "buy_date": _dash(p.get("buy_date")),
                "rule_version": p.get("rule_version"),
                "strategy_ids": p.get("strategy_ids"),
            })
        total = cash + mv
        weight = (mv / total * 100.0) if total > 0 else 0.0
        cash_pct = _fnum(e.get("cash_pct"), (cash / total * 100.0) if total > 0 else 100.0)
        heat_pct = _fnum(e.get("risk_heat_pct"))
        ind_rows = sorted(
            [{"industry": k, "market_value": round(v, 2),
              "pct_of_asset": round(v / total * 100.0, 2) if total > 0 else 0.0}
             for k, v in ind_map.items()],
            key=lambda x: x["market_value"], reverse=True,
        )
        max_w = max((x["pct_of_asset"] for x in positions), default=0.0)
        top3 = sum(x["pct_of_asset"] for x in sorted(positions, key=lambda z: z["market_value"], reverse=True)[:3])
        return {
            "ok": True,
            "as_of": _dash(e.get("trade_date")) if e.get("trade_date") else None,
            "cash": round(cash, 2), "market_value": round(mv, 2), "total_asset": round(total, 2),
            "initial_capital": round(init_cap, 2),
            "cash_pct": round(cash_pct, 2), "position_pct": round(weight, 2),
            "risk_heat_pct": round(heat_pct, 2),
            "position_count": len(positions),
            "max_single_pct": round(max_w, 2), "top3_pct": round(top3, 2),
            "industry_top3_pct": round(sum(x["pct_of_asset"] for x in ind_rows[:3]), 2),
            "industry_count": len(ind_rows),
            "industries": ind_rows[:8],
            "near_stop_count": sum(1 for x in positions if x["stop_dist_pct"] is not None and x["stop_dist_pct"] <= 1.0),
            "losing_count": sum(1 for x in positions if x["pnl_pct"] is not None and x["pnl_pct"] < 0),
            "exit_plan": positions,
            "passport": passport_snapshot(con),
        }
    finally:
        con.close()


def cost_snapshot() -> dict:
    """A2 成本与滑点 + A4 交易质量（胜率/PF/期望/MFE-MAE 捕获率）。"""
    con = _connect()
    if con is None:
        return {"ok": False, "error": "缓存库不可用"}
    try:
        acct = _rows(con, "select initial_capital from paper_account limit 1")
        init_cap = _fnum(acct[0][0]) if acct else 1000000.0
        fills = _rows(con, """
            select side, count(*) n, coalesce(sum(gross_amount),0) gross,
                   coalesce(sum(commission),0) comm, coalesce(sum(stamp_tax),0) stamp,
                   coalesce(sum(transfer_fee),0) trans, coalesce(sum(total_fee),0) fee,
                   coalesce(sum(pnl),0) pnl
            from paper_order where side in ('BUY','SELL') group by side
        """)
        d = {r[0]: {"n": int(r[1] or 0), "gross": _fnum(r[2]), "comm": _fnum(r[3]),
                    "stamp": _fnum(r[4]), "trans": _fnum(r[5]), "fee": _fnum(r[6]), "pnl": _fnum(r[7])}
             for r in fills}
        b, s = d.get("BUY", {}), d.get("SELL", {})
        total_fee = b.get("fee", 0.0) + s.get("fee", 0.0)
        realized = s.get("pnl", 0.0)
        gross = b.get("gross", 0.0) + s.get("gross", 0.0)
        sells = _rows(con, """
            select pnl, pnl_pct, holding_days, r_multiple, mfe_pct, mae_pct, mfe_capture_ratio
            from paper_order where side='SELL' and pnl is not null
        """)
        pnls = [_fnum(r[0]) for r in sells]
        wins = [x for x in pnls if x > 0]
        losses = [x for x in pnls if x <= 0]
        pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else (None if not wins else 999.0)
        consec = 0
        max_consec = 0
        for x in pnls:
            if x <= 0:
                consec += 1
                max_consec = max(max_consec, consec)
            else:
                consec = 0
        def _avg(values):
            return sum(values) / len(values) if values else None
        slip = _load_json(os.path.join(RT, "state", "slippage_ledger.json")) or {}
        srows = list((slip.get("rows") or {}).values())
        slips = [abs(_fnum(r.get("slip_pct"))) for r in srows if r.get("slip_pct") is not None]
        return {
            "ok": True,
            "as_of": _dash(_one(con, "select max(trade_date) from paper_order")),
            "fee": {
                "total": round(total_fee, 2),
                "commission": round(b.get("comm", 0) + s.get("comm", 0), 2),
                "stamp_tax": round(s.get("stamp", 0), 2),
                "transfer_fee": round(b.get("trans", 0) + s.get("trans", 0), 2),
                "buy_fee": round(b.get("fee", 0), 2),
                "sell_fee": round(s.get("fee", 0), 2),
                "buy_n": b.get("n", 0), "sell_n": s.get("n", 0),
                "realized_pnl": round(realized, 2),
                "fee_to_pnl_pct": round(total_fee / abs(realized) * 100, 2) if realized else None,
                "turnover_x": round(gross / init_cap, 2) if init_cap > 0 else None,
            },
            "slippage": {
                "n": len(slips),
                "avg_abs_pct": round(_avg(slips), 4) if slips else None,
                "updated_at": slip.get("updated_at"),
            },
            "quality": {
                "n": len(pnls),
                "sample_ok": len(pnls) >= 20,
                "win_rate_pct": round(len(wins) / len(pnls) * 100, 1) if pnls else None,
                "profit_factor": round(pf, 2) if pf is not None else None,
                "avg_pnl": round(_avg(pnls), 2) if pnls else None,
                "avg_pnl_pct": round(_avg([_fnum(r[1]) * 100 for r in sells]), 2) if sells else None,
                "avg_r": round(_avg([_fnum(r[3]) for r in sells if r[3] is not None]), 2) if any(r[3] is not None for r in sells) else None,
                "avg_hold_days": round(_avg([_fnum(r[2]) for r in sells if r[2] is not None]), 1) if sells else None,
                "max_consec_losses": max_consec,
                "avg_mfe_pct": round(_avg([_fnum(r[4]) for r in sells if r[4] is not None]), 2) if any(r[4] is not None for r in sells) else None,
                "avg_mae_pct": round(_avg([_fnum(r[5]) for r in sells if r[5] is not None]), 2) if any(r[5] is not None for r in sells) else None,
                "avg_mfe_capture_pct": round(_avg([_fnum(r[6]) * 100 for r in sells if r[6] is not None]), 1) if any(r[6] is not None for r in sells) else None,
            },
        }
    finally:
        con.close()


def _limit_ratio(ts_code: str, name: str = "") -> float:
    """按板块/ST 判涨跌停幅度（北交所 30% / 双创 20% / ST 5% / 主板 10%）。"""
    s = str(ts_code or "")
    code = s.split(".")[0]
    if code.startswith(("8", "4", "920")):
        return 0.30
    if code.startswith(("30", "688")):
        return 0.20
    if "ST" in str(name or "").upper():
        return 0.05
    return 0.10


def breadth_snapshot() -> dict:
    """A9 市场宽度：盘中优先实时全市场行情；非交易时段回落 daily_data 自算。

    实时依赖 live_panel/rt_breadth.py（腾讯行情，覆盖 5932 只，每 120 秒刷新）；
    收盘口径基于 daily_data 涨跌停价自算，不依赖 hithink 破板/连板空表。
    """
    mod = _rt_breadth()
    if mod is not None:
        rt = mod.get() or {}
        if rt.get("ok") and rt.get("source") == "realtime" and rt.get("as_of") == _bj_now().strftime("%Y-%m-%d"):
            crop = ("ok", "as_of", "source", "quote_ts", "age_sec", "coverage", "universe_n",
                    "covered_n", "limit_up", "limit_down", "broken_board", "seal_rate_pct",
                    "max_ladder", "ladder_dist", "yesterday_limit_up_premium_pct", "avg_pct")
            return {k: rt.get(k) for k in crop} | {"realtime": True}
    con = _connect()
    if con is None:
        return {"ok": False, "error": "缓存库不可用"}
    try:
        dates = [str(r[0]) for r in _rows(con, """
            select distinct trade_date from daily_data order by trade_date desc limit 30
        """)]
        if not dates:
            return {"ok": False, "error": "daily_data 无数据"}
        latest = dates[0]
        names = {str(r[0]).split(".")[0]: str(r[1] or "") for r in _rows(con, "select ts_code, name from dim_security")}
        rows = _rows(con, """
            select ts_code, trade_date, pre_close, high, close, pct_chg
            from daily_data where trade_date >= ? order by trade_date asc
        """, [dates[-1]])
        by_date: dict = {}
        for ts, td, pre, hi, cl, pct in rows:
            td = str(td)
            pre, hi, cl = _fnum(pre), _fnum(hi), _fnum(cl)
            if pre <= 0 or cl <= 0:
                continue
            code = str(ts).split(".")[0]
            lim = _limit_ratio(ts, names.get(code, ""))
            up_px = round(pre * (1.0 + lim), 2)
            dn_px = round(pre * (1.0 - lim), 2)
            is_lu = cl >= up_px - 0.005
            is_ld = cl <= dn_px + 0.005
            is_brk = (hi >= up_px - 0.005) and not is_lu
            by_date.setdefault(td, []).append({
                "code": code, "pct": _fnum(pct), "lu": is_lu, "ld": is_ld, "brk": is_brk,
            })

        cur = by_date.get(latest, [])
        lu = sum(1 for x in cur if x["lu"])
        ld = sum(1 for x in cur if x["ld"])
        brk = sum(1 for x in cur if x["brk"])

        # 连板梯队：逐股从最新交易日往前数连续涨停天数
        streak: dict = {}
        for td in dates:
            for x in by_date.get(td, []):
                if x["lu"]:
                    streak[x["code"]] = streak.get(x["code"], 0) + 1
                else:
                    streak[x["code"]] = 0
        ladder = {}
        for n in streak.values():
            if n >= 2:
                ladder[n] = ladder.get(n, 0) + 1
        max_ladder = max(ladder.keys(), default=0)

        # 昨日涨停今日溢价
        premium = None
        if len(dates) >= 2:
            prev_lu = {x["code"] for x in by_date.get(dates[1], []) if x["lu"]}
            today_pcts = [x["pct"] for x in cur if x["code"] in prev_lu]
            if today_pcts:
                premium = round(sum(today_pcts) / len(today_pcts), 2)

        return {
            "ok": True,
            "as_of": _dash(latest),
            "source": "daily_data",
            "limit_up": lu, "limit_down": ld, "broken_board": brk,
            "seal_rate_pct": round(lu / (lu + brk) * 100, 1) if (lu + brk) > 0 else None,
            "max_ladder": max_ladder,
            "ladder_dist": {str(k): v for k, v in sorted(ladder.items(), reverse=True)},
            "yesterday_limit_up_premium_pct": premium,
            "realtime": False,
        }
    finally:
        con.close()


def attribution_snapshot() -> dict:
    """A7 四桶分桶归因 + A10 板块资金流与 5日/21日相对强度。"""
    con = _connect()
    if con is None:
        return {"ok": False, "error": "缓存库不可用"}
    try:
        # ---- A7 四桶归因 ----
        sleeves = []
        try:
            rows = _rows(con, """
                select sleeve, sum(n_trades) n, sum(realized_pnl) realized,
                       max(unrealized_pnl) unreal, max(gross_exposure) exposure,
                       avg(avg_hold_days) hold
                from paper_sleeve_attribution
                where trade_date >= (select max(trade_date) - 30 from paper_sleeve_attribution)
                group by 1 order by exposure desc nulls last
            """)
            sleeves = [{"sleeve": r[0], "n_trades": int(r[1] or 0),
                        "realized_pnl": round(_fnum(r[2]), 2),
                        "unrealized_pnl": round(_fnum(r[3]), 2),
                        "gross_exposure": round(_fnum(r[4]), 2),
                        "avg_hold_days": round(_fnum(r[5]), 1)} for r in rows]
        except Exception:
            pass
        # ---- A10 板块资金流 + 5日/21日相对强度 ----
        latest = _one(con, "select max(trade_date) from daily_data")
        periods = _sector_period_returns(con)
        sectors = []
        if latest:
            try:
                rows = _rows(con, """
                    select s.industry,
                           count(*) n,
                           round(sum(d.pct_chg * d.circ_mv) / nullif(sum(d.circ_mv),0), 2) pct_w,
                           round(sum(d.net_main_amount)/1e8, 2) main_yi,
                           round(sum(d.amount)/1e5, 1) amount_yi
                    from daily_data d join dim_security s on s.ts_code=d.ts_code
                    where d.trade_date=? and s.industry is not null and s.industry<>''
                    group by 1 having count(*)>=3 order by main_yi desc limit 40
                """, [latest])
                for r in rows:
                    p = periods.get(str(r[0])) or {}
                    sectors.append({
                        "name": r[0], "n": int(r[1] or 0), "pct_w": r[2],
                        "main_yi": r[3], "amount_yi": r[4],
                        "pct_5d": p.get("pct_5d"), "pct_21d": p.get("pct_21d"),
                    })
            except Exception:
                pass
        # 板块内领涨股（资金净流入 TOP3 板块）
        leaders = {}
        for sec in sectors[:3]:
            try:
                rows = _rows(con, """
                    select d.ts_code, s.name, d.pct_chg, round(d.net_main_amount/1e8,2)
                    from daily_data d join dim_security s on s.ts_code=d.ts_code
                    where d.trade_date=? and s.industry=? and d.pct_chg is not null
                    order by d.pct_chg desc limit 3
                """, [latest, sec["name"]])
                leaders[sec["name"]] = [
                    {"code": str(r[0]).split(".")[0], "name": r[1], "pct": r[2], "main_yi": r[3]}
                    for r in rows
                ]
            except Exception:
                pass
        ranked_5d = sorted([s for s in sectors if s.get("pct_5d") is not None], key=lambda x: x["pct_5d"], reverse=True)
        ranked_21d = sorted([s for s in sectors if s.get("pct_21d") is not None], key=lambda x: x["pct_21d"], reverse=True)
        pos5 = {s["name"]: i + 1 for i, s in enumerate(ranked_5d)}
        pos21 = {s["name"]: i + 1 for i, s in enumerate(ranked_21d)}
        for s in sectors:
            s["rank_5d"] = pos5.get(s["name"])
            s["rank_21d"] = pos21.get(s["name"])
        return {
            "ok": True,
            "as_of": _dash(latest),
            "sleeves": sleeves,
            "sector_flow": sectors[:12],
            "sector_leaders": leaders,
            "rel_strength_top5d": ranked_5d[:6],
            "rel_strength_top21d": ranked_21d[:6],
        }
    finally:
        con.close()


def _file_sizes(p: str):
    """返回 {path, size_mb, wal_mb}；文件不存在返回 None。"""
    try:
        if not p or not os.path.exists(p):
            return None
        d = {"path": os.path.basename(p), "size_mb": round(os.path.getsize(p) / 1048576.0, 1)}
        wal = p + ".wal"
        if os.path.exists(wal):
            d["wal_mb"] = round(os.path.getsize(wal) / 1048576.0, 1)
        return d
    except OSError:
        return None


def db_health() -> dict:
    """DB 健康（只读观测）：单写者写队列/时长/慢写/撞锁重试 + 主库/WAL/快照体积。

    指标来自 agent 目录外的 data/runtime/state/db_write_metrics.json（由 daemon 写路径节流落盘）。
    """
    out = {"ok": True, "as_of": _bj_now().strftime("%Y-%m-%d %H:%M:%S"),
           "metrics": None, "main_db": None, "live_snapshot": None}
    out["metrics"] = _load_json(os.path.join(RT, "state", "db_write_metrics.json"))
    # 主库（默认 data/quant_data.duckdb，可用 data.db_core.get_duckdb_path 解析）
    mainp = None
    try:
        from data.db_core import get_duckdb_path
        mainp = get_duckdb_path()
    except Exception:
        mainp = os.path.join(_ROOT, "data", "quant_data.duckdb")
    out["main_db"] = _file_sizes(mainp)
    out["live_snapshot"] = _file_sizes(LIVE_DB)
    return out
