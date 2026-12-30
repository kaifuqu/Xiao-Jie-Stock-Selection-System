# -*- coding: utf-8 -*-
"""live_panel.rt_breadth — 盘中全市场实时宽度与「实时观测护照」。

与交易门禁护照（data_passport_current.json，daemon 权威、收盘日线口径）严格分离：
本模块只做实时行情观测，不写主库、不改门禁、不发任何买单信号。

口径
----
- 全市场 universe：dim_security 5932 只（沪/深/北），腾讯实时行情每 60 只一批并发拉取；
- 涨停/跌停/炸板：直接用行情源给出的涨停价(f[47])/跌停价(f[48])与现价/最高价比较；
- 连板梯队：由 daily_data 近 30 个交易日历史涨停 + 当日实时涨停逐股回溯；
- 昨涨停今溢价：上一交易日涨停股在当日的实时平均涨跌幅；
- 刷新：交易时段 09:20–15:05 每 120 秒一次，异步触发不阻塞看板轮询。
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
import urllib.request
from datetime import datetime

import duckdb

_PANEL = os.path.dirname(os.path.abspath(__file__))
LIVE_DB = os.path.join(_PANEL, "cache", "live.duckdb")
CACHE_PATH = os.path.join(_PANEL, "cache", "rt_breadth.json")

BATCH_SIZE = 60
MAX_WORKERS = 6
REFRESH_SEC = 120
MAX_AGE_SEC = 300
MIN_COVERAGE = 0.90

_LOCK = threading.Lock()
_RUNNING = False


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


def _f(v) -> float:
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _limit_ratio(ts_code: str, name: str = "") -> float:
    code = str(ts_code or "").split(".")[0]
    if code.startswith(("8", "4", "920")):
        return 0.30
    if code.startswith(("30", "688")):
        return 0.20
    if "ST" in str(name or "").upper():
        return 0.05
    return 0.10


def _in_trading_window(now: datetime) -> bool:
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 20) <= hm <= (15 * 60 + 5)


def _connect():
    try:
        return duckdb.connect(LIVE_DB, read_only=True)
    except Exception:
        return None


def _universe(con):
    rows = con.execute("select ts_code, name from dim_security order by ts_code").fetchall()
    out = []
    for ts, name in rows:
        tx = _tx_code(ts)
        if tx:
            out.append((str(ts), tx, str(name or "")))
    return out


def _hist_limit_ups(con):
    """近 30 个交易日涨停记录：{ts_code: [date_desc...]} 及日期列表。"""
    dates = [str(r[0]) for r in con.execute(
        "select distinct trade_date from daily_data order by trade_date desc limit 30"
    ).fetchall()]
    if not dates:
        return {}, []
    names = {str(r[0]).split(".")[0]: str(r[1] or "") for r in
             con.execute("select ts_code, name from dim_security").fetchall()}
    rows = con.execute("""
        select ts_code, trade_date, pre_close, close, pct_chg
        from daily_data where trade_date >= ?
    """, [dates[-1]]).fetchall()
    hist: dict = {}
    for ts, td, pre, cl, pct in rows:
        pre, cl = _f(pre), _f(cl)
        if pre <= 0 or cl <= 0:
            continue
        code = str(ts).split(".")[0]
        lim = _limit_ratio(ts, names.get(code, ""))
        if cl >= round(pre * (1 + lim), 2) - 0.005:
            hist.setdefault(str(ts), []).append(str(td))
    return hist, dates


def _parse_quotes(text: str) -> dict:
    out = {}
    for chunk in (text or "").split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        key, val = chunk.split("=", 1)
        key = key.strip()
        f = val.strip().strip('"').split("~")
        if len(f) < 49 or not key.startswith("v_"):
            continue
        cur = _f(f[3])
        if cur <= 0:
            continue
        out[key[2:]] = {
            "name": f[1], "cur": cur, "prev": _f(f[4]),
            "quote_ts": f[30] or "", "pct": _f(f[32]),
            "high": _f(f[33]), "low": _f(f[34]),
            "lu_px": _f(f[47]), "ld_px": _f(f[48]),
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


def _write_cache(payload: dict) -> None:
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CACHE_PATH)


def read() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def refresh(force: bool = False) -> dict:
    global _RUNNING
    with _LOCK:
        if _RUNNING:
            return read()
        now = datetime.now()
        prev = read()
        if not force and not _in_trading_window(now):
            return prev
        if not force and prev.get("ok") and (now.timestamp() - float(prev.get("ts") or 0)) < REFRESH_SEC:
            return prev
        _RUNNING = True
    try:
        return _do_refresh(now)
    except Exception as exc:  # noqa: BLE001
        prev = read()
        prev["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return prev
    finally:
        with _LOCK:
            _RUNNING = False


def _do_refresh(now: datetime) -> dict:
    con = _connect()
    if con is None:
        return read()
    try:
        uni = _universe(con)
        hist, dates = _hist_limit_ups(con)
    finally:
        con.close()
    if not uni:
        return read()

    batches = [uni[i:i + BATCH_SIZE] for i in range(0, len(uni), BATCH_SIZE)]
    quotes: dict = {}
    err = ""
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futs = {ex.submit(_fetch_batch, [x[1] for x in b]): b for b in batches}
        for fut in concurrent.futures.as_completed(futs):
            try:
                quotes.update(fut.result())
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {str(exc)[:100]}"

    if not quotes:
        return {"ok": False, "error": err or "行情源无返回", "ts": now.timestamp(),
                "ts_human": now.strftime("%Y-%m-%d %H:%M:%S")}

    today = now.strftime("%Y%m%d")
    lu_codes, ld_n, brk_n, pct_sum, pct_n = [], 0, 0, 0.0, 0
    live: dict = {}
    quote_ts_max = ""
    for ts, tx, name in uni:
        q = quotes.get(tx)
        if not q:
            continue
        qts = str(q["quote_ts"] or "")
        if len(qts) >= 8 and qts[:8].isdigit() and qts[:8] != today:
            continue  # 停牌或陈旧报价，不计入当日宽度
        if len(qts) >= 14 and qts > quote_ts_max:
            quote_ts_max = qts
        cur, hi, lu_px, ld_px = q["cur"], q["high"], q["lu_px"], q["ld_px"]
        is_lu = lu_px > 0 and cur >= lu_px - 0.005
        is_ld = ld_px > 0 and cur <= ld_px + 0.005
        is_brk = lu_px > 0 and hi >= lu_px - 0.005 and not is_lu
        if is_lu:
            lu_codes.append(ts)
        if is_ld:
            ld_n += 1
        if is_brk:
            brk_n += 1
        live[ts] = q
        pct_sum += q["pct"]
        pct_n += 1

    # 连板梯队：历史涨停日期 + 当日实时涨停
    lu_set = set(lu_codes)
    ladder: dict = {}
    for ts in lu_set:
        streak = 1
        for d in dates:
            if d in hist.get(ts, []):
                streak += 1
            else:
                break
        if streak >= 2:
            ladder[streak] = ladder.get(streak, 0) + 1
    max_ladder = max(ladder.keys(), default=1 if lu_set else 0)

    # 昨涨停今溢价
    premium = None
    if len(dates) >= 2:
        prev_lu = [ts for ts, ds in hist.items() if dates[1] in ds]
        today_pcts = [live[ts]["pct"] for ts in prev_lu if ts in live]
        if today_pcts:
            premium = round(sum(today_pcts) / len(today_pcts), 2)

    lu_n = len(lu_codes)
    coverage = round(len(live) / max(1, len(uni)), 4)
    qts = quote_ts_max or now.strftime("%Y%m%d%H%M%S")
    quote_hm = f"{qts[8:10]}:{qts[10:12]}:{qts[12:14]}" if len(qts) >= 14 else "—"
    try:
        age_sec = max(0, int(now.timestamp() - datetime.strptime(qts[:14], "%Y%m%d%H%M%S").timestamp()))
    except (ValueError, IndexError):
        age_sec = None

    q_ok = coverage >= MIN_COVERAGE and (age_sec is None or age_sec <= MAX_AGE_SEC)
    rt_passport = {
        "trade_date": qts[:8] if qts[:8] == today else None,
        "quote_ts": quote_hm,
        "age_sec": age_sec,
        "coverage_ratio": coverage,
        "covered_count": len(live),
        "universe_count": len(uni),
        "quality_status": "ok" if q_ok else ("stale" if (age_sec is not None and age_sec > MAX_AGE_SEC) else "incomplete"),
        "source": "tencent_realtime",
        "observation_ok": bool(q_ok),
        "allow_buy": None,  # 永远不替代收盘日线门禁护照
        "note": "实时观测口径，不替代交易门禁护照（门禁仍以 daemon 收盘日线为准）",
    }
    payload = {
        "ok": True,
        "ts": now.timestamp(),
        "ts_human": now.strftime("%Y-%m-%d %H:%M:%S"),
        "as_of": _dash(qts[:8]),
        "source": "realtime",
        "quote_ts": quote_hm,
        "age_sec": age_sec,
        "coverage": coverage,
        "universe_n": len(uni),
        "covered_n": len(live),
        "limit_up": lu_n, "limit_down": ld_n, "broken_board": brk_n,
        "seal_rate_pct": round(lu_n / (lu_n + brk_n) * 100, 1) if (lu_n + brk_n) > 0 else None,
        "max_ladder": max_ladder,
        "ladder_dist": {str(k): v for k, v in sorted(ladder.items(), reverse=True)},
        "yesterday_limit_up_premium_pct": premium,
        "avg_pct": round(pct_sum / pct_n, 2) if pct_n else None,
        "rt_passport": rt_passport,
        "error": err,
    }
    _write_cache(payload)
    return payload


def _dash(s: str) -> str:
    s = str(s or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else s


def get() -> dict:
    """读取缓存；交易时段超期则异步触发刷新，不阻塞调用方。"""
    data = read()
    now = datetime.now()
    if _in_trading_window(now):
        stale = (not data.get("ok")) or (now.timestamp() - float(data.get("ts") or 0) >= REFRESH_SEC)
        if stale:
            t = threading.Thread(target=refresh, kwargs={"force": False}, daemon=True)
            t.start()
    return data


if __name__ == "__main__":
    r = refresh(force=True)
    print(json.dumps({k: v for k, v in r.items() if k != "rt_passport"}, ensure_ascii=False, indent=1))
