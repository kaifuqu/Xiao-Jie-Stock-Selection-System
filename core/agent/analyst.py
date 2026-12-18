# -*- coding: utf-8 -*-
"""core.agent.analyst — A2 个股分析师（结构化审查卡）

输入一只股票代码，从本地快照库组装证据（技术位/信号上下文/持仓上下文/财报/同类交易类比/新闻命中），
输出结构化审查卡。红线（ADR-20）：
- 纯只读，不写主库、不产生交易指令；卡片措辞只允许「研究/观察」档，禁止「买入/卖出」字样；
- 每张卡必须带 evidence 列表（source+ref），无证据的结论视为无效；
- 有 LLM 配置时经 gateway 生成一段叙事（advisory），无配置/失败时用模板叙事，两者都在卡里标注来源。
"""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timedelta, timezone

import duckdb

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
CARDS_DIR = os.path.join(AGENT_DIR, "cards")
NEWS_DB = os.path.join(AGENT_DIR, "news.duckdb")

PROMPT_VERSION = "a2-card-v1"

_SYSTEM_PROMPT = (
    "你是A股研究助理（只读研究层）。基于给出的结构化证据写一段不超过120字的中文观察笔记。"
    "禁止给出买入/卖出指令，禁止编造证据之外的信息；证据不足时必须直说不确定。"
)


def _bj_now() -> datetime:
    return datetime.now(BJ_TZ)


def find_snapshot_db(explicit: str | None = None) -> str | None:
    """找只读快照库：优先 live_panel 缓存副本，其次最新 _snapshots/db_snap_*.duckdb。"""
    if explicit and os.path.exists(explicit):
        return explicit
    live = os.path.join(_ROOT, "live_panel", "cache", "live.duckdb")
    if os.path.exists(live):
        return live
    snaps = sorted(glob.glob(os.path.join(_ROOT, "_snapshots", "db_snap_*.duckdb")))
    return snaps[-1] if snaps else None


def _ts_code(code: str, con) -> str:
    """6 位代码 → 带交易所后缀（优先 dim_security，其次按代码规则）。"""
    try:
        row = con.execute("select ts_code from dim_security where symbol = ? limit 1", [code]).fetchall()
        if row:
            return row[0][0]
    except Exception:
        pass
    if code.startswith(("60", "68", "9")):
        return code + ".SH"
    if code.startswith(("0", "3", "2")):
        return code + ".SZ"
    return code + ".BJ"


def _name_of(code: str, con) -> str:
    try:
        row = con.execute(
            "select name from dim_security where symbol = ? and name is not null limit 1", [code]).fetchall()
        if row and row[0][0]:
            return str(row[0][0])
    except Exception:
        pass
    return code


def _atr14_pct(rows) -> float | None:
    """rows: [(high, low, close, pre_close)] 升序，后 14 根 TR 均值 / 最新 close。"""
    trs = []
    prev = None
    for h, l, c, p in rows:
        if h is None or l is None or c is None:
            prev = c if c is not None else prev
            continue
        base = p if p is not None else prev
        if base is None:
            trs.append(h - l)
        else:
            trs.append(max(h - l, abs(h - base), abs(l - base)))
        prev = c
    if not trs:
        return None
    tail = trs[-14:]
    close = rows[-1][2]
    if not close:
        return None
    return (sum(tail) / len(tail)) / close * 100.0


def _technical(con, ts_code: str, asof: str | None = None) -> dict:
    asof_filter = "and trade_date <= ?" if asof else ""
    params = [ts_code] + ([asof] if asof else [])
    rows = con.execute(f"""
        select trade_date, close, high, low, pre_close, ma20, ma60, ma120,
               vol, vol_ratio, amount, pct_chg, pe_ttm, pb, total_mv
        from daily_data where ts_code = ? {asof_filter} order by trade_date desc limit 120
    """, params).fetchall()
    if not rows:
        return {"available": False}
    rows = rows[::-1]  # 升序
    last = rows[-1]
    close = last[1]
    section = {
        "available": True, "as_of": str(last[0]), "close": close,
        "ma20": last[5], "ma60": last[6], "ma120": last[7],
        "vol_ratio": last[9], "pe_ttm": last[12], "pb": last[13], "total_mv": last[14],
    }
    def _r(x, y):
        try:
            return round((x / y - 1) * 100.0, 2) if x and y else None
        except Exception:
            return None
    section["vs_ma20_pct"] = _r(close, last[5])
    section["vs_ma60_pct"] = _r(close, last[6])
    section["vs_ma120_pct"] = _r(close, last[7])
    high20 = max((r[2] for r in rows[-20:] if r[2]), default=None)
    section["from_high20_pct"] = _r(close, high20)
    if len(rows) > 60:
        section["ret60_pct"] = _r(close, rows[-61][1])
    atr = _atr14_pct([(r[2], r[3], r[1], r[4]) for r in rows[-40:]])
    section["atr14_pct"] = round(atr, 2) if atr else None
    try:
        pr = con.execute("""
            select pr from (
                select ts_code, percent_rank() over (order by amount) pr
                from daily_data where trade_date = ?
            ) where ts_code = ?
        """, [last[0], ts_code]).fetchall()
        section["amount_rank"] = round(pr[0][0], 3) if pr else None
    except Exception:
        section["amount_rank"] = None
    return section


def _signal_ctx(con, code: str, asof: str | None = None) -> dict:
    asof_filter = "and log_date <= ?" if asof else ""
    params = [code + "%"] + ([asof] if asof else [])
    try:
        rows = con.execute(f"""
            select log_date, score, strategies, pushed, is_observation, pool, red_card_blocked
            from signal_log where ts_code like ? {asof_filter}
            order by log_date desc, id desc limit 5
        """, params).fetchall()
    except Exception:
        rows = []
    if not rows:
        return {"available": False}
    r = rows[0]
    return {
        "available": True, "log_date": str(r[0]), "score": r[1], "strategies": r[2],
        "pushed": r[3], "observation": r[4], "pool": r[5], "red_card_blocked": r[6],
        "recent": [str(x[0]) for x in rows],
    }


def _position_ctx(con, code: str, asof: str | None = None) -> dict:
    if asof:
        return {"held": False}
    try:
        rows = con.execute("""
            select buy_date, buy_price_exec, shares, unrealized_pnl, unrealized_pnl_pct,
                   stop_loss_price, leg1_done, leg2_done
            from paper_position where code = ? limit 1
        """, [code]).fetchall()
    except Exception:
        rows = []
    if not rows:
        return {"held": False}
    r = rows[0]
    return {
        "held": True, "buy_date": str(r[0]), "buy_price": r[1], "shares": r[2],
        "unrealized_pnl": r[3],
        "unrealized_pnl_pct": round(r[4] * 100, 2) if r[4] is not None else None,
        "stop_loss": r[5], "leg1_done": r[6], "leg2_done": r[7],
    }


def _financial(con, ts_code: str, asof: str | None = None) -> dict:
    asof_filter = "and ann_date <= ?" if asof else ""
    params = [ts_code] + ([asof] if asof else [])
    try:
        rows = con.execute(f"""
            select ann_date, report_period, revenue_yoy, net_profit_yoy, deduct_net_profit_yoy,
                   roe_pct, gross_margin, net_margin, debt_to_eqt, risk_flags, summary_text
            from fact_financial_reports where ts_code = ? {asof_filter}
            order by ann_date desc limit 1
        """, params).fetchall()
    except Exception:
        rows = []
    if not rows:
        return {"available": False}
    r = rows[0]
    return {
        "available": True, "ann_date": str(r[0]), "period": r[1],
        "revenue_yoy": r[2], "net_profit_yoy": r[3], "deduct_net_yoy": r[4],
        "roe": r[5], "gross_margin": r[6], "net_margin": r[7], "debt_to_eqt": r[8],
        "risk_flags": r[9], "summary": (r[10] or "")[:180],
    }


def _analogs(con, code: str, signal: dict, position: dict, asof: str | None = None) -> dict:
    """同类交易类比：按战法重叠挑已平仓样本，报 p25/p50/p75 与胜率；样本<5 标注不足。"""
    strat_list = []
    if signal.get("available") and signal.get("strategies"):
        strat_list = [s.strip() for s in str(signal["strategies"]).replace("，", ",").split(",") if s.strip()]
    where = "o.side='SELL' and o.pnl_pct is not null"
    params = []
    if asof:
        where += " and o.trade_date < ?"
        params.append(str(asof).replace("-", ""))  # paper_order 日期为 8 位格式
    if strat_list:
        conds = " or ".join(["list_contains(string_split(o.strategy_ids, ','), ?)"] * len(strat_list))
        sql = f"""
            select o.pnl_pct from paper_order o
            where {where} and ({conds})
            order by o.trade_date desc limit 400
        """
        params = params + strat_list
    else:
        sql = f"select o.pnl_pct from paper_order o where {where} order by o.trade_date desc limit 400"
    try:
        vals = [r[0] * 100.0 for r in con.execute(sql, params).fetchall()]
    except Exception:
        vals = []
    if not vals:
        return {"available": False}
    import statistics
    vals.sort()
    def q(p):
        return round(vals[min(len(vals) - 1, int(len(vals) * p))], 2)
    return {
        "available": True, "n": len(vals), "basis": "strategy" if strat_list else "pool_all",
        "p25": q(0.25), "p50": q(0.50), "p75": q(0.75),
        "win_rate": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1),
        "mean": round(statistics.mean(vals), 2),
        "samples_sufficient": len(vals) >= 5,
    }


def _news(con_note: str, code: str, asof: str | None = None) -> dict:
    """新闻命中：news.duckdb 存在则查「asof 之前 7 天、且当时已可见」的新闻（point-in-time）。

    point-in-time：用 coalesce(first_seen_at, published_at) 作为「当时可知时间」，
    避免把「发布在更早、但今天才抓到」的新闻泄漏进历史切片。
    """
    if not os.path.exists(NEWS_DB):
        return {"available": False, "reason": "news.duckdb 未建（A1 情报侦察未上线）"}
    try:
        c = duckdb.connect(NEWS_DB, read_only=True)
        try:
            try:
                cols = {str(r[1]) for r in c.execute("PRAGMA table_info('news_events')").fetchall()}
            except Exception:
                cols = set()
            has_first = "first_seen_at" in cols
            ts_expr = "coalesce(first_seen_at, published_at)" if has_first else "published_at"
            sel_extra = ""
            if "event_type" in cols:
                sel_extra += ", event_type"
            if "direction" in cols:
                sel_extra += ", direction"
            base_dt = _bj_now()
            if asof:
                try:
                    base_dt = datetime.strptime(str(asof)[:10], "%Y-%m-%d").replace(tzinfo=BJ_TZ)
                except ValueError:
                    base_dt = _bj_now()
            lower = (base_dt - timedelta(days=7)).strftime("%Y-%m-%d")
            upper = f"and {ts_expr} <= '{asof}'" if asof else ""
            rows = c.execute(f"""
                select title, published_at, impact, url{sel_extra} from news_events
                where ts_code like ? and {ts_expr} >= ? {upper}
                order by {ts_expr} desc limit 5
            """, [code + "%", lower]).fetchall()
        finally:
            c.close()
        hits = []
        for r in rows:
            h = {"title": r[0], "published_at": str(r[1]), "impact": r[2], "url": r[3]}
            idx = 4
            if "event_type" in cols:
                h["event_type"] = r[idx]
                idx += 1
            if "direction" in cols:
                h["direction"] = r[idx]
            hits.append(h)
        return {"available": True, "hits": hits}
    except Exception as exc:
        return {"available": False, "reason": f"news 查询失败: {exc}"}


def _template_narrative(verdict: dict, tech: dict, fin: dict, ana: dict, sig: dict, pos: dict) -> str:
    parts = [f"标签：{verdict['label']}（证据分 {verdict['score']}，置信 {verdict['confidence']}）。"]
    if tech.get("available"):
        parts.append(f"价格 {tech.get('close')}，距20日高点 {tech.get('from_high20_pct')}%，"
                     f"距MA20 {tech.get('vs_ma20_pct')}%，ATR14 {tech.get('atr14_pct')}%。")
    if fin.get("available"):
        parts.append(f"最新财报（{fin.get('period')}）：营收同比 {fin.get('revenue_yoy')}%、"
                     f"净利同比 {fin.get('net_profit_yoy')}%。")
    if sig.get("available"):
        parts.append(f"战法信号：{sig.get('log_date')} 分数 {sig.get('score')}（{sig.get('strategies')}）。")
    if pos.get("held"):
        parts.append(f"模拟盘持有中：买入价 {pos.get('buy_price')}，浮盈 {pos.get('unrealized_pnl_pct')}%，"
                     f"止损位 {pos.get('stop_loss')}。")
    if ana.get("available"):
        parts.append(f"同类交易 n={ana['n']}，均值 {ana['mean']}%，胜率 {ana['win_rate']}%。")
    parts.append("以上仅为证据摘要，非交易指令。")
    return "".join(parts)


def analyze(code: str, db_path: str | None = None, use_llm: bool = False,
            as_of_date: str | None = None, persist: bool = True) -> dict:
    """构建一张审查卡。返回 card dict（永不抛出：出错也返回降级卡）。

    as_of_date：历史切片（YYYY-MM-DD），所有证据只用该日及之前的数据（golden quiz 用）；
    persist=False：不落卡片目录、不写台账（quiz 不污染正式账本）。
    """
    code = str(code).strip()
    now = _bj_now()
    card = {
        "schema_version": "a2.card.v1",
        "generated_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "code": code, "prompt_version": PROMPT_VERSION,
        "model": "template", "narrative_source": "template",
    }
    db = find_snapshot_db(db_path)
    if not db:
        card.update({"ok": False, "error": "未找到快照库（live_panel/cache 与 _snapshots 均为空）",
                     "evidence": [], "sections": {}, "factors": [], "disclosures": ["无数据源"]})
        return card
    try:
        con = duckdb.connect(db, read_only=True)
    except Exception as exc:
        card.update({"ok": False, "error": f"快照库打开失败: {exc}", "evidence": [], "sections": {},
                     "factors": [], "disclosures": ["无数据源"]})
        return card
    try:
        ts_code = _ts_code(code, con)
        card["ts_code"] = ts_code
        card["name"] = _name_of(code, con)
        tech = _technical(con, ts_code, as_of_date)
        sig = _signal_ctx(con, code, as_of_date)
        pos = _position_ctx(con, code, as_of_date)
        fin = _financial(con, ts_code, as_of_date)
        ana = _analogs(con, code, sig, pos, as_of_date)
        news = _news("", code, as_of_date)
        card["as_of"] = as_of_date or (tech.get("as_of") or "—")
    finally:
        con.close()

    verdict, disclosures, factors = _verdict(tech, fin, ana, sig)
    card["verdict"] = verdict
    card["sections"] = {"technical": tech, "signal": sig, "position": pos,
                        "financial": fin, "analogs": ana, "news": news}
    card["factors"] = factors
    card["disclosures"] = disclosures

    # evidence 汇总
    ev = []
    if tech.get("available"):
        ev.append({"source": "daily_data", "ref": f"{ts_code}@{tech['as_of']}", "note": "日线技术位"})
    if fin.get("available"):
        ev.append({"source": "fact_financial_reports", "ref": f"{ts_code}@{fin['ann_date']}", "note": "最新财报摘要"})
    if sig.get("available"):
        ev.append({"source": "signal_log", "ref": f"{code}@{sig['log_date']}", "note": "最近战法信号"})
    if pos.get("held"):
        ev.append({"source": "paper_position", "ref": f"{code}@held", "note": "模拟盘持仓上下文"})
    if ana.get("available"):
        ev.append({"source": "paper_order", "ref": f"sell-n={ana['n']}", "note": "同类交易类比样本"})
    if news.get("available"):
        ev.append({"source": "news_events", "ref": f"{code}@7d", "note": "最近新闻命中"})
    card["evidence"] = ev

    # 叙事：模板 or LLM
    narrative = _template_narrative(verdict, tech, fin, ana, sig, pos)
    if use_llm:
        try:
            from core.agent import gateway  # 延迟导入：无 LLM 配置时零额外依赖
            payload = json.dumps({k: card[k] for k in ("code", "name", "verdict", "sections")},
                                 ensure_ascii=False, default=str)[:3200]
            resp = gateway.chat("review", _SYSTEM_PROMPT, payload)
            if resp and resp.get("text"):
                narrative = resp["text"][:240]
                card["model"] = resp.get("model") or "unknown"
                card["narrative_source"] = "llm"
        except Exception:
            pass
    card["narrative"] = narrative

    # 落盘 + 台账（persist=False 时跳过：quiz 不污染正式账本）
    card["artifact"] = None
    if persist:
        try:
            day_dir = os.path.join(CARDS_DIR, now.strftime("%Y%m%d"))
            os.makedirs(day_dir, exist_ok=True)
            path = os.path.join(day_dir, f"{code}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(card, f, ensure_ascii=False, indent=1, default=str)
            card["artifact"] = path
            from core.agent import ledger
            ledger.emit("A2", code, model=card["model"], prompt_version=PROMPT_VERSION,
                        evidence_count=len(ev), verdict=verdict["label"],
                        confidence=verdict["confidence"], artifact=path)
        except Exception:
            card["artifact"] = None
    card["ok"] = True
    return card


def _verdict(tech: dict, fin: dict, ana: dict, sig: dict) -> tuple:
    """多因素判词：返回 (verdict, disclosures, factors)。只出研究档，不出指令。"""
    factors = []
    def add(name, value, direction, note):
        factors.append({"name": name, "value": value, "dir": direction, "note": note})

    if tech.get("available"):
        c20, c60 = tech.get("vs_ma20_pct"), tech.get("vs_ma60_pct")
        if c20 is not None and c60 is not None:
            if c20 > 0 and c60 > 0:
                add("均线结构", f"距MA20 {c20}% / 距MA60 {c60}%", "+", "价在两条均线之上")
            elif c20 < 0 and c60 < 0:
                add("均线结构", f"距MA20 {c20}% / 距MA60 {c60}%", "-", "价在两条均线之下")
            else:
                add("均线结构", f"距MA20 {c20}% / 距MA60 {c60}%", "0", "均线间震荡")
        fh = tech.get("from_high20_pct")
        if fh is not None:
            if fh > -1.5:
                add("位置（追高提示）", f"距20日高点 {fh}%", "-", "贴近20日高点，注意脉冲诱多画像")
            else:
                add("位置", f"距20日高点 {fh}%", "0" if fh < -8 else "+", "离高点有回撤空间" if fh < -8 else "中位区")
        r60 = tech.get("ret60_pct")
        if r60 is not None:
            add("60日动量", f"{r60}%", "+" if r60 > 0 else "-", "60日方向上行" if r60 > 0 else "60日方向下行")
        vr = tech.get("vol_ratio")
        if vr is not None:
            add("量比", round(float(vr), 2), "+" if vr > 1.3 else ("-" if vr < 0.6 else "0"), "放量" if vr > 1.3 else ("缩量" if vr < 0.6 else "平量"))
        ar = tech.get("amount_rank")
        if ar is not None:
            add("成交额分位", f"{round(ar * 100, 1)}%", "+" if ar >= 0.8 else "0", "全市场前20%流动性" if ar >= 0.8 else "流动性普通")
    else:
        add("技术面", "无日线数据", "0", "该代码不在本地日线库")

    if fin.get("available"):
        ry, ny = fin.get("revenue_yoy"), fin.get("net_profit_yoy")
        if ry is not None and ny is not None:
            d = "+" if (ry > 0 and ny > 0) else ("-" if (ry < 0 or ny < 0) else "0")
            add("财报（同比）", f"营收 {ry}% / 净利 {ny}%", d, f"报告期 {fin.get('period')}")
        flags = str(fin.get("risk_flags") or "").strip()
        if flags and "未见明显" not in flags:
            add("财务风险标记", flags[:60], "-", "财报摘要含风险项")
    else:
        add("财报", "无最新财报记录", "0", "财务面证据缺失")

    if ana.get("available"):
        d = "+" if (ana.get("mean") or 0) > 0 else "-"
        add("同类交易类比", f"n={ana['n']} 均{ana['mean']}% 胜率{ana['win_rate']}%（{ana.get('basis')}）",
            d if ana.get("samples_sufficient") else "0",
            "样本充分" if ana.get("samples_sufficient") else "样本<5，仅参考")

    pos = sum(1 for f in factors if f["dir"] == "+")
    neg = sum(1 for f in factors if f["dir"] == "-")
    score = round((pos - neg) / max(pos + neg, 1), 3)
    if pos + neg == 0:
        label = "数据不足"
    elif score >= 0.4:
        label = "偏多（仅研究）"
    elif score <= -0.4:
        label = "偏空（仅研究）"
    else:
        label = "中性（仅研究）"

    completeness = sum([bool(tech.get("available")), bool(fin.get("available")),
                        bool(ana.get("available")), bool(sig.get("available"))])
    conf = "高" if (fin.get("available") and ana.get("available") and ana.get("samples_sufficient")) else \
           ("中" if completeness >= 2 else "低")
    disclosures = []
    if not fin.get("available"):
        disclosures.append("财务面证据缺失（fact_financial_reports 无该代码记录）")
    if ana.get("available") and not ana.get("samples_sufficient"):
        disclosures.append("同类交易样本 <5，类比结论不可用于任何决策")
    if not tech.get("available"):
        disclosures.append("技术面证据缺失（代码不在本地日线库）")
    return {"label": label, "score": score, "confidence": conf, "positives": pos, "negatives": neg}, disclosures, factors
