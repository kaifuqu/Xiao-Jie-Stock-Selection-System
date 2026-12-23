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
                   s.name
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
# 市场热度：板块（当日行业加权涨幅，现算）/ 热股（成交额口径）/ 资金流（缺失披露）
# ---------------------------------------------------------------------------
def heat() -> dict:
    out = {"ok": True, "as_of": None, "sectors": [], "hot_stocks": [], "source": "daily",
           "quote_ts": None, "age_min": None, "universe_n": None, "limit_up_total": None,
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
        out.update({
            "sectors": cached.get("sectors") or [],
            "hot_stocks": cached.get("hot_stocks") or [],
            "as_of": cached.get("as_of"),
            "source": "intraday",
            "quote_ts": cached.get("quote_ts"),
            "universe_n": cached.get("universe_n"),
            "limit_up_total": cached.get("limit_up_total"),
            "age_min": round((_bj_now().timestamp() - float(cached.get("ts") or 0)) / 60.0, 1),
        })
        out["disclosures"].append(
            "盘中热度：各行业成交额前列个股按昨日成交额加权，每 10 分钟刷新一次（抽样口径，非全市场）")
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
            # 热股：当日成交额前 10（附涨幅），名称走证券主数据
            for r in _rows(con, """
                select d.ts_code, d.close, d.pct_chg, round(d.amount / 1e5, 1) amount_yi,
                       s.name, s.symbol
                from daily_data d
                left join dim_security s on s.ts_code = d.ts_code
                where d.trade_date = ? and d.pct_chg is not null
                order by d.amount desc limit 10
            """, [latest]):
                out["hot_stocks"].append({
                    "code": r[5] or r[0].split(".")[0],
                    "name": _clean_name(None, r[5] or "", r[4]),
                    "close": r[1], "pct": r[2], "amount_yi": r[3],
                })
            out["disclosures"].append(
                f"板块为 {out['as_of']} 当日行业市值加权涨幅（现算）；sw_sector_daily 表截至 2026-11-20（陈旧），未采用")
            out["disclosures"].append("热股榜为成交额前 10 口径；hithink 热股榜 snapshot_time/heat_score 全空（脏数据），未采用")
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
                out["events"].append({
                    "news_id": r[0], "code": r[1], "ts_code": r[2], "title": title,
                    "published_at": str(r[4]), "impact": r[5], "score": r[6],
                    "reasons": r[7], "url": r[8], "category": cat,
                })
                if len(out["events"]) >= limit:
                    break
        finally:
            c.close()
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
