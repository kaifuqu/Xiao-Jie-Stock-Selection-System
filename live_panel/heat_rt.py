# -*- coding: utf-8 -*-
"""live_panel.heat_rt — 盘中市场热度（每 10 分钟采样一次）。

问题背景
--------
`daily_data` 只有收盘后才同步，盘中「市场热度」一直显示上一交易日。
本模块用腾讯实时行情对「各行业成交额前列个股」做抽样，算出一个盘中热度快照：

- 行业热度：行业成交额前列个股按昨日成交额加权的实时涨跌幅 + 实时成交额合计；
- 热股：抽样范围里实时成交额前 10；
- 涨停家数：读库内 HiThink 涨停池（盘中已有当日数据）。

设计约束
--------
- 只读：不改主库、不 import 任何扫描/交易模块；只做 HTTP 行情采样 + 只读快照库查询。
- 失败即降级：任何异常都写 `ok=False`，由 `queries.heat()` 回落到 daily_data 口径。
- 盘后不刷新：09:20–15:40 之外不跑网络，但缓存里的「今日收盘采样」在当日仍可继续展示。
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime

import duckdb

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PANEL = os.path.dirname(os.path.abspath(__file__))
LIVE_DB = os.path.join(_PANEL, "cache", "live.duckdb")
CACHE_PATH = os.path.join(_PANEL, "cache", "heat_rt.json")

BATCH_SIZE = 60
PER_INDUSTRY = 8
MAX_UNIVERSE = 320
REFRESH_SEC = 600           # 10 分钟
_TX_RE = None

_LOCK = threading.Lock()


def _tx_code(ts_code: str) -> str | None:
    s = str(ts_code or "").strip()
    if "." not in s:
        return None
    code, ex = s.split(".", 1)
    ex = ex.upper()
    if ex == "SH":
        return "sh" + code
    if ex == "SZ":
        return "sz" + code
    if ex == "BJ":
        return "bj" + code
    return None


def _connect():
    try:
        return duckdb.connect(LIVE_DB, read_only=True)
    except Exception:
        return None


def _universe(con) -> list[dict]:
    rows = con.execute("""
        select ts_code, industry, amount from (
            select q.ts_code, s.industry, q.amount,
                   row_number() over (partition by s.industry order by q.amount desc) rn
            from daily_data q
            join dim_security s on s.ts_code = q.ts_code
            where q.trade_date = (select max(trade_date) from daily_data)
              and q.amount is not null
              and s.industry is not null
              and s.industry <> ''
        ) where rn <= ?
        order by amount desc
        limit ?
    """, [PER_INDUSTRY, MAX_UNIVERSE]).fetchall()
    return [{"ts_code": r[0], "industry": r[1], "w": float(r[2] or 0.0)} for r in rows]


def _limit_up_counts(con) -> dict:
    try:
        rows = con.execute("""
            select industry, count(*) from hithink_special_limit_up_pool
            where trade_date = (select max(trade_date) from hithink_special_limit_up_pool)
            group by industry
        """).fetchall()
        return {str(r[0] or "未知"): int(r[1] or 0) for r in rows}
    except Exception:
        return {}


def _parse_quotes(text: str) -> dict:
    out = {}
    for chunk in (text or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        key, val = chunk.split("=", 1)
        key = key.strip()
        f = val.strip().strip('"').split("~")
        if len(f) < 39 or not key.startswith("v_"):
            continue
        try:
            cur = float(f[3]); prev = float(f[4]); amount_wan = float(f[37] or 0)
        except (TypeError, ValueError):
            continue
        if cur <= 0:
            continue
        try:
            pct = float(f[32])
        except (TypeError, ValueError):
            pct = ((cur / prev - 1) * 100.0) if prev > 0 else 0.0
        out[key[2:]] = {
            "name": f[1], "cur": cur, "pct": round(pct, 2),
            "amount_wan": amount_wan, "quote_ts": f[30] or "",
        }
    return out


def _fetch_batch(codes: list[str]) -> dict:
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    req = urllib.request.Request(url, headers={
        "Referer": "https://gu.qq.com",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    })
    raw = urllib.request.urlopen(req, timeout=6.0).read()
    text = ""
    for enc in ("gbk", "gb18030", "utf-8"):
        try:
            cand = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "~" in cand:
            text = cand
            break
    return _parse_quotes(text)


def _in_trading_window(now: datetime) -> bool:
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 20) <= hm <= (15 * 60 + 40)


def refresh(force: bool = False) -> dict:
    """采样一次盘中热度并落盘。返回 meta（ok/verse 见下）。"""
    with _LOCK:
        now = datetime.now()
        if not force and not _in_trading_window(now):
            prev = read()
            if prev.get("as_of") == now.strftime("%Y-%m-%d"):
                return {"ok": True, "skipped": "off_window_keep_today", "as_of": prev.get("as_of")}
            return {"ok": False, "skipped": "off_window", "error": "非交易时段不采样"}

        con = _connect()
        if con is None:
            return {"ok": False, "error": "快照库不可用"}
        try:
            uni = _universe(con)
            lu = _limit_up_counts(con)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"universe: {type(exc).__name__}: {str(exc)[:120]}"}
        finally:
            con.close()

        if not uni:
            return {"ok": False, "error": "universe 为空（daily_data 无数据）"}

        tx_codes = []
        meta_i = {}
        for u in uni:
            tc = _tx_code(u["ts_code"])
            if not tc:
                continue
            tx_codes.append(tc)
            meta_i[tc] = u
        quotes = {}
        err = ""
        for i in range(0, len(tx_codes), BATCH_SIZE):
            try:
                quotes.update(_fetch_batch(tx_codes[i:i + BATCH_SIZE]))
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {str(exc)[:120]}"

        if not quotes:
            return {"ok": False, "error": err or "行情源无返回"}

        # ---- 行业热度 ----
        sec: dict = {}
        for tc, q in quotes.items():
            u = meta_i.get(tc)
            if not u:
                continue
            ind = u["industry"]
            w = max(u["w"], 1.0)
            d = sec.setdefault(ind, {"wsum": 0.0, "pctsum": 0.0, "amt": 0.0, "n": 0})
            d["wsum"] += w
            d["pctsum"] += q["pct"] * w
            d["amt"] += q["amount_wan"]
            d["n"] += 1
        sectors = []
        for ind, d in sec.items():
            if d["wsum"] <= 0 or d["n"] < 3:
                continue
            sectors.append({
                "name": ind,
                "pct_w": round(d["pctsum"] / d["wsum"], 2),
                "amount_yi": round(d["amt"] / 1e4, 1),
                "n": d["n"],
                "limit_up": lu.get(ind, 0),
            })
        sectors.sort(key=lambda s: s["pct_w"], reverse=True)

        # ---- 热股（实时成交额前 10）----
        hot = []
        for tc, q in quotes.items():
            u = meta_i.get(tc)
            if not u:
                continue
            hot.append({
                "code": tc[2:],
                "name": q["name"],
                "pct": q["pct"],
                "amount_yi": round(q["amount_wan"] / 1e4, 1),
                "industry": u["industry"],
            })
        hot.sort(key=lambda h: h["amount_yi"], reverse=True)
        hot = hot[:10]

        quote_ts = max((q.get("quote_ts") or "" for q in quotes.values()), default="")
        as_of = now.strftime("%Y-%m-%d")
        if len(quote_ts) >= 8 and quote_ts[:8].isdigit():
            as_of = f"{quote_ts[:4]}-{quote_ts[4:6]}-{quote_ts[6:8]}"

        payload = {
            "ok": True,
            "ts": time.time(),
            "ts_human": now.strftime("%Y-%m-%d %H:%M:%S"),
            "as_of": as_of,
            "quote_ts": quote_ts,
            "source": "intraday",
            "universe_n": len(quotes),
            "sectors": sectors,
            "hot_stocks": hot,
            "limit_up_total": sum(lu.values()),
            "error": err,
        }
        try:
            os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
            tmp = CACHE_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, CACHE_PATH)
        except OSError:
            pass
        return payload


def read() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
