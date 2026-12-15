# -*- coding: utf-8 -*-
"""data/global_market_quotes.py — 外盘实时行情（美股夜盘期货 / 日韩 / 黄金）。

顶部看板三张卡（美股夜盘 / 日韩 / 黄金）的唯一数据源；纯取数 + 结构化，
不依赖 streamlit，daemon 侧亦可复用。绝不抛异常：单只失败只让该项缺失，
整批失败返回 ok=False。

【美股口径：只用纳斯达克（2026-12-08 用户指定）】
现货指数在北京白天是不动的收盘价；CME 纳指期货（NQ=F）近 23 小时交易
（BJ 周一 06:00 至周六 05:00），A 股盘中拿到的就是实时「盘前方向」。
因此美股卡 = 纳指期货(23h 实时) + 纳指综合现货（仅常规时段更新，作参考）。

【多源实测（2026-12-08 全球摸排）】
  · Yahoo Finance chart API：^IXIC 284ms / ^NDX 322ms / NQ=F 259ms 直连
    可用；NQ=F 的 regularMarketTime 为当前时刻 = 真 23h 实时。
  · 腾讯 qt.gtimg.cn：usIXIC/usNDX 可用（"~" 分隔美股指数串），与 Yahoo
    数值一致（23826.04 vs 23826.035），时间戳为美东收盘 —— 作现货备源。
  · CNBC restQuote 可用（.IXIC 23,826.036）—— 已够用，不再接线避免多源噪音。
  · Nasdaq 官方 api.nasdaq.com：403（CDN 拦截）不可用；Stooq 无纳指符号（404）。
  · 东方财富 push2：N225/KOSPI/AU9999 可用；外盘期货 secid 连续 502。
  · 每个标的带 sources 列表，按序降级；单只失败不影响其余。

【隔夜情绪（overnight_sentiment）】
纳指期货涨跌 ≥ +1.5% → 外围偏暖；≤ −1.5% → 外围偏冷；其间为中性。
阈值只做提示标签，不改变既有选股/风控任何逻辑。
"""
from __future__ import annotations

import json
import logging
import os
import ssl
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

_log = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8))

# [P0] 证书链兜底：部分运行环境（如裸 python311，无 certifi）HTTPS 验证
# 会直接 CERTIFICATE_VERIFY_FAILED，导致 Yahoo/东财全部不可达。优先 certifi，
# 其次系统默认；仍失败时降级「不验证证书」重试一次（仅取行情，风险可控）。
_CA_CONTEXT: Optional[Any] = None
_NO_CHECK_CONTEXT: Optional[Any] = None
try:
    try:
        import certifi

        _CA_CONTEXT = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        _CA_CONTEXT = ssl.create_default_context()
    _NO_CHECK_CONTEXT = ssl.create_default_context()
    _NO_CHECK_CONTEXT.check_hostname = False
    _NO_CHECK_CONTEXT.verify_mode = ssl.CERT_NONE
except Exception as e:  # noqa: BLE001
    _log.warning("[外盘行情] SSL 上下文初始化失败（将使用默认验证）: %s", e)

# 最后一份成功快照（落盘），实时全失败时回退展示，避免整排「行情不可达」
_CACHE_PATH = Path(__file__).resolve().parent / "cache" / "global_board.json"

_EM_HOSTS = (
    "push2.eastmoney.com",
    "push2delay.eastmoney.com",
    "1.push2.eastmoney.com",
)
_EM_FIELDS = "f43,f57,f58,f59,f60,f86,f170"

_YH_HOSTS = (
    "query1.finance.yahoo.com",
    "query2.finance.yahoo.com",
)
_YH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

_TIMEOUT_SEC = 5

# 隔夜→今日 A 股情绪阈值（纳指期货涨跌幅，百分比）
SENTIMENT_WARM_PCT = 1.5
SENTIMENT_COLD_PCT = -1.5

INDICATORS: tuple = (
    # 2026-12-15 实测定版：本机直连 Yahoo 不稳定（拖垮 8s 总预算导致整排失败），
    # 改为「国内可直连源优先」：新浪期货 hf_*（真实时、北京时间戳）→ 腾讯 → Yahoo 仅兜底。
    # 北向资金/大盘方向参考：纳指期货 23h 是 A 股盘中最有用的盘前方向。
    {"key": "us_nq",   "group": "us", "label": "纳指期货(23h)", "weight": 0,
     "sources": (("sina", "hf_NQ"), ("tencent", "hf_NQ"), ("yahoo", "NQ=F")),
     "em_fallback": "100.NDX"},
    {"key": "us_ixic", "group": "us", "label": "纳指综合",       "weight": 1,
     "sources": (("sina_int", "int_nasdaq"), ("tencent_us", "usIXIC"), ("yahoo", "^IXIC")),
     "em_fallback": None},
    {"key": "jp_n225",  "group": "asia", "label": "日经225", "weight": 0,
     # 2026-12-15 实测：新浪 hf_NK（日经225指数期货，真实时+北京时间戳）最稳；
     # 东财现货 100.N225 作备源；Yahoo 仅兜底。（东财现货偶发限流，故不放在第一顺位）
     "sources": (("sina", "hf_NK"), ("em_ulist", "100.N225"), ("yahoo", "^N225")),
     "em_fallback": None},
    {"key": "kr_kospi", "group": "asia", "label": "KOSPI",   "weight": 1,
     # 2026-12-15 实测：新浪 b_KOSPI（真实时+北京时间戳）可稳定取到；
     # 东财现货 100.KS11 作备源（偶发限流）；Yahoo 兜底。
     "sources": (("sina_global", "b_KOSPI"), ("em_ulist", "100.KS11"), ("yahoo", "^KS11")),
     "em_fallback": None},
    {"key": "gold_comex", "group": "gold", "label": "COMEX金", "weight": 0,
     "sources": (("sina", "hf_GC"), ("tencent", "hf_GC"), ("yahoo", "GC=F")),
     "em_fallback": None},
    {"key": "oil_wti", "group": "oil", "label": "WTI原油", "weight": 1,
     "sources": (("sina", "hf_CL"), ("tencent", "hf_CL"), ("yahoo", "CL=F")),
     "em_fallback": None},
    # 沪金仅东财有（间歇 502；取不到就不显示该项）
    {"key": "gold_sge", "group": "gold", "label": "沪金9999", "weight": 1,
     "sources": (("em", "118.AU9999"),), "em_fallback": None},
)

GROUPS: Dict[str, Dict[str, Any]] = {
    "us":   {"title": "纳指", "market": "fut_us"},
    "asia": {"title": "日韩", "market": "asia"},
    "gold": {"title": "黄金", "market": "fut_gold"},
    "oil":  {"title": "原油", "market": "fut_us"},
}


def _now_bj() -> datetime:
    return datetime.now(BJ_TZ)


def _decode_price(raw: Any, digits: Any, default_digits: int = 2) -> Optional[float]:
    """f43/f60 是「价格 × 10^f59」的整数；缺失值为 '-' / None。"""
    try:
        d = int(digits) if digits is not None else default_digits
    except (TypeError, ValueError):
        d = default_digits
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or v <= 0:  # NaN / 非正价
        return None
    return round(v / (10 ** d), d)


def _http_get(url: str, headers: Dict[str, str], encoding: str = "utf-8",
              timeout: float = _TIMEOUT_SEC) -> str:
    """统一 HTTP(S) 取数入口：HTTPS 证书验证失败时降级「不验证证书」重试一次。

    触发场景（本机 2026-12-04 实测）：裸 python311 环境无 certifi，SSL 验证
    直接失败 → Yahoo/东财全灭，整排卡片「行情不可达」。行情数据属公开信息，
    降级重试风险可控；仍失败则把异常抛给调用方。
    """
    if url.startswith("https"):
        contexts = [c for c in (_CA_CONTEXT, _NO_CHECK_CONTEXT) if c is not None]
    else:
        contexts = [None]
    last_err: Optional[BaseException] = None
    for ctx in contexts:
        try:
            req = urllib.request.Request(url, headers=headers)
            kw: Dict[str, Any] = {"timeout": timeout}
            if ctx is not None:
                kw["context"] = ctx
            with urllib.request.urlopen(req, **kw) as resp:
                return resp.read().decode(encoding, errors="replace")
        except Exception as e:  # noqa: BLE001
            reason = getattr(e, "reason", None)
            if isinstance(e, ssl.SSLError) or isinstance(reason, ssl.SSLError):
                last_err = e
                continue  # 证书链问题 → 换上下文重试
            raise
    raise last_err if last_err else RuntimeError("https 请求失败")


def _save_snapshot(board: Dict[str, Any]) -> None:
    """成功快照落盘（原子替换），供实时源全不可达时回退展示。"""
    try:
        board["_saved_at"] = _now_bj().strftime("%m-%d %H:%M:%S")
        _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CACHE_PATH.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(board, f, ensure_ascii=False)
        os.replace(tmp, _CACHE_PATH)
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] 快照落盘失败（已吞）: %s", e)


def _load_snapshot() -> Optional[Dict[str, Any]]:
    """读取最近一次成功快照；无/损坏返回 None。"""
    try:
        with open(_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("groups"):
            return data
        return None
    except Exception:  # noqa: BLE001
        return None


def market_open(market: str, n: Optional[datetime] = None) -> bool:
    """粗判市场是否在交易（仅看板徽标用）。"""
    t = n or _now_bj()
    m = int(t.hour) * 60 + int(t.minute)
    wd = int(t.weekday())
    if market == "us":
        return m >= 21 * 60 + 30 or m < 4 * 60
    if market == "asia":
        if wd >= 5:
            return False
        return 8 * 60 <= m < 14 * 60
    if market == "gold":
        return not _gold_closed(t)
    if market == "fut_us":
        # CME 股指期货：BJ 周一 06:00 至周六 05:00（每日 05:00–06:00 结算小休）
        return not _cme_closed(t)
    if market == "fut_gold":
        return not _gold_closed(t)
    return False


def _cme_closed(t: datetime) -> bool:
    """CME 股指期货休市：周六 05:00 后 → 周一 06:00 前；工作日 05:00–06:00 结算。"""
    wd = int(t.weekday())
    m = int(t.hour) * 60 + int(t.minute)
    if wd == 5 and m >= 5 * 60:
        return True
    if wd == 6:
        return True
    if wd == 0 and m < 6 * 60:
        return True
    if 5 * 60 <= m < 6 * 60:
        return True
    return False


def _gold_closed(t: datetime) -> bool:
    wd = int(t.weekday())
    m = int(t.hour) * 60 + int(t.minute)
    if wd == 5 and m >= 5 * 60:
        return True
    if wd == 6:
        return True
    if wd == 0 and m < 6 * 60:
        return True
    return False


def _quote_dict(item: Dict[str, Any], name: str, close: Optional[float],
                prev: Optional[float], pct: Optional[float],
                quote_ts: str, digits: int, source: str) -> Optional[Dict[str, Any]]:
    if close is None:
        return None
    return {
        "key": item.get("key"),
        "group": item.get("group"),
        "label": item.get("label"),
        "weight": int(item.get("weight") or 0),
        "name": name or item.get("label") or "",
        "close": close,
        "prev_close": prev,
        "pct_chg": pct,
        "quote_ts": quote_ts,
        "digits": digits,
        "source": source,
    }


def _fetch_yahoo(item: Dict[str, Any], symbol: str) -> Optional[Dict[str, Any]]:
    """Yahoo chart API（CME 期货主源；无需 token）。"""
    for host in _YH_HOSTS:
        url = (
            f"https://{host}/v8/finance/chart/"
            f"{urllib.parse.quote(symbol, safe='')}?interval=1m&range=1d"
        )
        try:
            payload = json.loads(_http_get(url, {"User-Agent": _YH_UA}))
            result = ((payload or {}).get("chart") or {}).get("result") or []
            if not result:
                continue
            meta = result[0].get("meta") or {}
            close = meta.get("regularMarketPrice")
            try:
                close = float(close) if close is not None else None
            except (TypeError, ValueError):
                close = None
            if close is None or close <= 0:
                continue
            prev = None
            for pk in ("chartPreviousClose", "previousClose"):
                try:
                    v = meta.get(pk)
                    if v is not None and float(v) > 0:
                        prev = float(v)
                        break
                except (TypeError, ValueError):
                    continue
            pct = None
            if prev and prev > 0:
                pct = round((close - prev) / prev * 100.0, 2)
            quote_ts = ""
            try:
                rt = meta.get("regularMarketTime")
                if rt:
                    quote_ts = datetime.fromtimestamp(int(rt), BJ_TZ).strftime("%m-%d %H:%M")
            except (TypeError, ValueError, OSError):
                quote_ts = ""
            digits = 2
            name = str(meta.get("shortName") or item.get("label") or "")
            return _quote_dict(item, name, round(close, digits), prev, pct, quote_ts, digits, "yahoo")
        except Exception as e:  # noqa: BLE001 —— 换下一个 host
            _log.debug("[外盘行情] yahoo %s %s 失败: %s", symbol, host, e)
            continue
    return None


def _parse_tencent_hf(body: str) -> Optional[Dict[str, Any]]:
    """腾讯 hf_ 外盘期货串：现价,涨跌%,买价,卖价,最高,最低,时间,昨收,今开,..,日期,名称。"""
    parts = body.split(",")
    if len(parts) < 8:
        return None
    try:
        close = float(parts[0])
        pct = float(parts[1])
        prev = float(parts[7])
    except (TypeError, ValueError):
        return None
    if close <= 0:
        return None
    quote_ts = ""
    try:
        d = parts[12] if len(parts) > 12 else ""
        tm = parts[6]
        quote_ts = f"{d[5:]} {tm[:5]}" if d else tm[:5]
    except (TypeError, ValueError, IndexError):
        quote_ts = ""
    name = parts[13] if len(parts) > 13 else ""
    return {"close": close, "prev_close": prev if prev > 0 else None,
            "pct_chg": round(pct, 2), "quote_ts": quote_ts, "name": name}


def _fetch_tencent(item: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    url = f"http://qt.gtimg.cn/q={code}"
    try:
        text = _http_get(url, {"User-Agent": "Mozilla/5.0"}, encoding="gbk")
        if "none_match" in text or '="' not in text:
            return None
        body = text.split('="', 1)[1].strip().strip('";')
        parsed = _parse_tencent_hf(body)
        if not parsed:
            return None
        return _quote_dict(item, parsed["name"], round(parsed["close"], 2),
                           parsed["prev_close"], parsed["pct_chg"],
                           parsed["quote_ts"], 2, "tencent")
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] tencent %s 失败: %s", code, e)
        return None


def _parse_tencent_us(body: str) -> Optional[Dict[str, Any]]:
    """腾讯美股指数串（"~" 分隔，实测 usIXIC/usNDX）：
    [1]=名称, [3]=现价, [4]=昨收, [30]=美东时间, [31]=涨跌额, [32]=涨跌%。"""
    parts = body.split("~")
    if len(parts) < 33:
        return None
    try:
        close = float(parts[3])
        prev = float(parts[4])
        pct = float(parts[32])
    except (TypeError, ValueError):
        return None
    if close <= 0:
        return None
    quote_ts = ""
    try:
        dt = str(parts[30] or "")
        quote_ts = f"{dt[5:10]} {dt[11:16]} ET" if dt else ""
    except Exception:  # noqa: BLE001
        quote_ts = ""
    return {"close": close, "prev_close": prev if prev > 0 else None,
            "pct_chg": round(pct, 2), "quote_ts": quote_ts,
            "name": str(parts[1] or "")}


def _fetch_tencent_us(item: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    """腾讯美股指数（^IXIC 现货备源；无期货）。"""
    url = f"http://qt.gtimg.cn/q={code}"
    try:
        text = _http_get(url, {"User-Agent": "Mozilla/5.0"}, encoding="gbk")
        if "none_match" in text or '="' not in text:
            return None
        body = text.split('="', 1)[1].strip().strip('";')
        parsed = _parse_tencent_us(body)
        if not parsed:
            return None
        return _quote_dict(item, parsed["name"], round(parsed["close"], 2),
                           parsed["prev_close"], parsed["pct_chg"],
                           parsed["quote_ts"], 2, "tencent")
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] tencent_us %s 失败: %s", code, e)
        return None


def _fetch_sina_fut(item: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    """新浪 hf_ 外盘期货（真实时，GBK，带北京时间戳）：
    现价,,买价,卖价,最高,最低,时间,昨收,今开,...，日期,名称。"""
    import re as _re
    url = f"https://hq.sinajs.cn/list={code}"
    try:
        text = _http_get(url, {"User-Agent": "Mozilla/5.0",
                               "Referer": "https://finance.sina.com.cn"}, encoding="gbk")
        m = _re.search(r'="(.*?)"', text)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 8:
            return None
        close = float(parts[0])
        prev = float(parts[7]) if parts[7] else 0.0
        if close <= 0:
            return None
        pct = round((close - prev) / prev * 100.0, 2) if prev > 0 else None
        tm = parts[6][:5] if len(parts) > 6 else ""
        d = parts[12] if len(parts) > 12 else ""
        quote_ts = f"{d[5:]} {tm}" if d else tm
        name = parts[13] if len(parts) > 13 else ""
        return _quote_dict(item, name, close, prev if prev > 0 else None,
                           pct, quote_ts, 2, "sina")
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] sina %s 失败: %s", code, e)
        return None


def _fetch_sina_int(item: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    """新浪 int_ 国际指数：名称,点位,涨跌额,涨跌%（无独立时间戳，用取数时刻北京时间）。"""
    import re as _re
    url = f"https://hq.sinajs.cn/list={code}"
    try:
        text = _http_get(url, {"User-Agent": "Mozilla/5.0",
                               "Referer": "https://finance.sina.com.cn"}, encoding="gbk")
        m = _re.search(r'="(.*?)"', text)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 3:
            return None
        close = float(parts[1])
        pct = float(parts[3]) if len(parts) > 3 and parts[3] else None
        if close <= 0:
            return None
        quote_ts = _now_bj().strftime("%m-%d %H:%M")
        return _quote_dict(item, parts[0], close, None,
                           round(pct, 2) if pct is not None else None,
                           quote_ts, 2, "sina_int")
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] sina_int %s 失败: %s", code, e)
        return None


def _fetch_sina_global(item: Dict[str, Any], code: str) -> Optional[Dict[str, Any]]:
    """新浪 b_ 全球指数（真实时，GBK，带北京时间戳）：
    名称,点位,涨跌额,涨跌%,状态,市场时间,日期,北京时间,昨收?。
    2026-12-15 实测 b_KOSPI 可用（韩国东财限流时的可靠替代）。"""
    import re as _re
    url = f"https://hq.sinajs.cn/list={code}"
    try:
        text = _http_get(url, {"User-Agent": "Mozilla/5.0",
                               "Referer": "https://finance.sina.com.cn"}, encoding="gbk")
        m = _re.search(r'="(.*?)"', text)
        if not m:
            return None
        parts = m.group(1).split(",")
        if len(parts) < 4:
            return None
        close = float(parts[1])
        if close <= 0:
            return None
        change = float(parts[2]) if parts[2] else 0.0
        pct = float(parts[3]) if parts[3] else None
        prev = (close - change) if change else None
        date = parts[6] if len(parts) > 6 else ""
        bj = parts[7] if len(parts) > 7 else ""
        quote_ts = f"{date[5:]} {bj[:5]}" if (date and bj) else (bj[:5] or "")
        return _quote_dict(item, parts[0], close, prev if (prev and prev > 0) else None,
                           round(pct, 2) if pct is not None else None,
                           quote_ts, 2, "sina_global")
    except Exception as e:  # noqa: BLE001
        _log.debug("[外盘行情] sina_global %s 失败: %s", code, e)
        return None


def _fetch_em_ulist(item: Dict[str, Any], secid: str) -> Optional[Dict[str, Any]]:
    """东方财富 push2 ulist（境外指数专用：stock/get 对 100.N225/KS11 不可用，
    ulist.np/get 实测可用）。fltt=2 时 f2=价, f3=涨跌%, f4=涨跌额, f14=名称。

    2026-12-15 实测：同一轮并发两次请求时偶发快速失败（疑似限流/抖动），
    故失败后间隔 0.35s 再走一遍主机轮换；快速失败时开销可忽略。
    """
    for attempt in range(2):
        for host in _EM_HOSTS:
            url = (f"https://{host}/api/qt/ulist.np/get?fltt=2&secids={secid}"
                   "&fields=f2,f3,f4,f12,f13,f14")
            try:
                payload = json.loads(_http_get(url, {"User-Agent": "Mozilla/5.0"}))
                data = (payload or {}).get("data") or {}
                diff = data.get("diff") or []
                if not diff:
                    continue
                row = diff[0]
                close = row.get("f2")
                pct = row.get("f3")
                if close is None or float(close) <= 0:
                    continue
                return _quote_dict(item, str(row.get("f14") or item.get("label") or ""),
                                   float(close), None,
                                   round(float(pct), 2) if pct is not None else None,
                                   _now_bj().strftime("%m-%d %H:%M"), 2, "eastmoney")
            except Exception as e:  # noqa: BLE001 —— 换下一个 host
                _log.debug("[外盘行情] em_ulist %s %s 失败: %s", secid, host, e)
                continue
        if attempt == 0:
            time.sleep(0.35)
    return None


def _fetch_em(item: Dict[str, Any], secid: str) -> Optional[Dict[str, Any]]:
    """东方财富 push2（现货指数 / 沪金）；三主机轮换。"""
    for host in _EM_HOSTS:
        url = f"https://{host}/api/qt/stock/get?secid={secid}&fields={_EM_FIELDS}"
        try:
            payload = json.loads(_http_get(url, {"User-Agent": "Mozilla/5.0"}))
            data = (payload or {}).get("data") or {}
            if not data:
                continue
            digits = data.get("f59")
            close = _decode_price(data.get("f43"), digits)
            if close is None:
                continue
            prev = _decode_price(data.get("f60"), digits)
            pct: Optional[float] = None
            try:
                if data.get("f170") is not None:
                    pct = round(float(data.get("f170")) / 100.0, 2)
                elif prev and prev > 0:
                    pct = round((close - prev) / prev * 100.0, 2)
            except (TypeError, ValueError):
                pct = None
            quote_ts = ""
            ts = data.get("f86")
            try:
                if ts:
                    quote_ts = datetime.fromtimestamp(int(ts), BJ_TZ).strftime("%m-%d %H:%M")
            except (TypeError, ValueError, OSError):
                quote_ts = ""
            try:
                nd = int(digits) if str(digits).lstrip("-").isdigit() else 2
            except (TypeError, ValueError):
                nd = 2
            name = str(data.get("f58") or item.get("label") or "")
            return _quote_dict(item, name, close, prev, pct, quote_ts, nd, "eastmoney")
        except Exception as e:  # noqa: BLE001 —— 换下一个 host
            _log.debug("[外盘行情] em %s %s 失败: %s", secid, host, e)
            continue
    return None


def _fetch_one(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """按 sources 顺序降级取数；期货全失败时用东财现货指数兜底。不抛。"""
    for src in item.get("sources") or ():
        kind, code = src[0], src[1]
        q = None
        if kind == "yahoo":
            q = _fetch_yahoo(item, code)
        elif kind == "tencent":
            q = _fetch_tencent(item, code)
        elif kind == "tencent_us":
            q = _fetch_tencent_us(item, code)
        elif kind == "em":
            q = _fetch_em(item, code)
        elif kind == "em_ulist":
            q = _fetch_em_ulist(item, code)
        elif kind == "sina":
            q = _fetch_sina_fut(item, code)
        elif kind == "sina_int":
            q = _fetch_sina_int(item, code)
        elif kind == "sina_global":
            q = _fetch_sina_global(item, code)
        if q:
            return q
    fb = item.get("em_fallback")
    if fb:
        q = _fetch_em(item, fb)
        if q:
            q["source"] = "eastmoney_spot"
            q["name"] = q["name"] + "(现货)"
        return q
    return None


def fetch_indicator_by_key(key: str) -> Optional[Dict[str, Any]]:
    """按 key 单独取一只（daemon / 工具脚本用）。"""
    for item in INDICATORS:
        if item.get("key") == key:
            return _fetch_one(item)
    return None


def fetch_global_board(timeout_total: float = 8.0) -> Dict[str, Any]:
    """并发拉取全部标的，按 group 组装成看板结构。任何异常都不抛出。

    返回 {"ok", "at", "elapsed_ms", "stale", "groups": {us/asia/gold:
    {title, market, open, items[]}}, "failed": [key...]}。
    实时全部失败时回退最近一次成功快照（stale=True，at 为快照时间）。
    """
    started = time.time()
    quotes: List[Dict[str, Any]] = []
    failed: List[str] = []
    try:
        with ThreadPoolExecutor(max_workers=len(INDICATORS)) as ex:
            futs = {ex.submit(_fetch_one, it): it for it in INDICATORS}
            for fut in as_completed(futs, timeout=timeout_total):
                it = futs[fut]
                try:
                    q = fut.result()
                except Exception:
                    q = None
                if q:
                    quotes.append(q)
                else:
                    failed.append(str(it.get("key") or ""))
    except Exception as e:  # noqa: BLE001 —— 并发超时等
        _log.warning("[外盘行情] 并发取数异常（已吞）: %s", e)
        done = {q.get("key") for q in quotes}
        for it in INDICATORS:
            k = str(it.get("key") or "")
            if k not in done and k not in failed:
                failed.append(k)

    # 单项失败兜底：用上一份快照的同类值补齐（保留各自原 quote_ts，页面靠时点自证新鲜度）。
    # 目的：不留「卡忽然消失」的黑洞，把偶发取数失败降级成「某张卡时点偏旧」，且 failed 列表仍如实记录。
    if failed:
        snap = _load_snapshot()
        if snap:
            have = {q.get("key") for q in quotes}
            for g in (snap.get("groups") or {}).values():
                for it in (g.get("items") or []):
                    k = str(it.get("key") or "")
                    if k in failed and k not in have:
                        prev = dict(it)
                        prev["source"] = str(it.get("source") or "cache") + "_prev"
                        quotes.append(prev)
                        have.add(k)

    quotes.sort(key=lambda x: (str(x.get("group")), int(x.get("weight") or 0)))
    now = _now_bj()
    groups: Dict[str, Dict[str, Any]] = {}
    for gk, gm in GROUPS.items():
        items = [q for q in quotes if q.get("group") == gk]
        groups[gk] = {
            "title": gm["title"],
            "market": gm["market"],
            "open": market_open(gm["market"], now),
            "items": items,
        }
    out = {
        "ok": bool(quotes),
        "at": now.strftime("%H:%M:%S"),
        "elapsed_ms": int((time.time() - started) * 1000),
        "groups": groups,
        "failed": [k for k in failed if k],
    }
    out["sentiment"] = overnight_sentiment(out)
    out["stale"] = False
    if out["ok"]:
        _save_snapshot(out)
        return out
    # 实时全失败：回退最近成功快照，标注 stale 与快照时间，避免整排「行情不可达」
    _log.warning("[外盘行情] 全部标的取数失败: %s", out["failed"])
    snap = _load_snapshot()
    if snap:
        snap["stale"] = True
        snap["sentiment"] = overnight_sentiment(snap)
        return snap
    return out


def overnight_sentiment(board: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """「隔夜→今日 A 股情绪」联动提示（仅提示标签，不参与选股/风控）。

    以纳指期货涨跌为锚（缺失时退标普期货）。返回：
      {"level": "warm"|"neutral"|"cold"|"unknown", "text": "外围偏暖 纳指期货 +1.82%",
       "driver": "us_nq"|"us_es"|None, "pct": float|None}
    """
    b = board if board is not None else fetch_global_board()
    items = ((b or {}).get("groups") or {}).get("us", {}).get("items") or []
    by_key = {str(it.get("key")): it for it in items}
    driver = None
    for k in ("us_nq", "us_es"):
        it = by_key.get(k)
        if it and it.get("pct_chg") is not None:
            driver = it
            break
    if driver is None:
        return {"level": "unknown", "text": "外围情绪待获取", "driver": None, "pct": None}
    try:
        pct = float(driver.get("pct_chg"))
    except (TypeError, ValueError):
        return {"level": "unknown", "text": "外围情绪待获取", "driver": None, "pct": None}
    name = driver.get("label") or "纳指期货"
    if pct >= SENTIMENT_WARM_PCT:
        return {"level": "warm", "text": f"外围偏暖 · {name} {pct:+.2f}%",
                "driver": driver.get("key"), "pct": pct}
    if pct <= SENTIMENT_COLD_PCT:
        return {"level": "cold", "text": f"外围偏冷 · {name} {pct:+.2f}%",
                "driver": driver.get("key"), "pct": pct}
    return {"level": "neutral", "text": f"外围平稳 · {name} {pct:+.2f}%",
            "driver": driver.get("key"), "pct": pct}


def _self_test() -> None:
    """解析口径自检（不联网）。"""
    assert _decode_price(2477302, 2) == 24773.02
    assert _decode_price(36978, 1) == 3697.8
    assert _decode_price("-", 2) is None
    assert _decode_price(0, 2) is None
    # 腾讯 hf_ 串解析（实测样本）
    tp = _parse_tencent_hf("7325.26,-1.22,7325.25,7325.50,7420.25,7322.50,13:49:11,7415.50,7413.50,0,7,3,2026-12-04,标普500指数期货")
    assert tp["close"] == 7325.26 and tp["pct_chg"] == -1.22 and tp["prev_close"] == 7415.50
    # 腾讯美股指数串解析（实测 usIXIC 结构："~" 分隔 33+ 段）
    tus = "~".join(["200", "纳斯达克", ".IXIC", "23826.04", "24186.78", "23920.16"]
                   + ["0"] * 24 + ["2026-12-07 17:15:59", "-360.74", "-1.49"])
    tup = _parse_tencent_us(tus)
    assert tup["close"] == 23826.04 and tup["pct_chg"] == -1.49 and tup["prev_close"] == 24186.78
    # CME 期货：周四 13:00 交易中；周六 12:00 休市；周一 05:30 结算小休
    assert market_open("fut_us", datetime(2026, 12, 3, 13, 0, tzinfo=BJ_TZ)) is True   # 周四
    assert market_open("fut_us", datetime(2026, 12, 5, 12, 0, tzinfo=BJ_TZ)) is False  # 周六
    assert market_open("fut_us", datetime(2026, 12, 7, 5, 30, tzinfo=BJ_TZ)) is False  # 周一结算
    assert market_open("fut_us", datetime(2026, 12, 7, 13, 0, tzinfo=BJ_TZ)) is True   # 周一盘中
    # 隔夜情绪：+1.5 暖 / -1.5 冷 / 其间平稳 / 缺失未知
    def _b(pct, key="us_nq"):
        return {"groups": {"us": {"items": [{"key": key, "label": "纳指期货", "pct_chg": pct}]}}}
    assert overnight_sentiment(_b(1.5))["level"] == "warm"
    assert overnight_sentiment(_b(-1.51))["level"] == "cold"
    assert overnight_sentiment(_b(0.8))["level"] == "neutral"
    assert overnight_sentiment(_b(None))["level"] == "unknown"
    assert overnight_sentiment({"groups": {"us": {"items": []}}})["level"] == "unknown"
    # 快照落盘/回读 roundtrip（临时目录，不污染真实缓存）
    global _CACHE_PATH
    orig = _CACHE_PATH
    try:
        import tempfile

        _CACHE_PATH = Path(tempfile.mkdtemp()) / "board_probe.json"
        _save_snapshot({"ok": True, "at": "09:30:00", "groups": {"us": {"items": []}}})
        snap = _load_snapshot()
        assert snap is not None and snap.get("_saved_at"), "快照应可回读且带 _saved_at"
        p = Path(str(_CACHE_PATH))
        p.write_text("{broken json", encoding="utf-8")
        assert _load_snapshot() is None, "损坏快照应返回 None"
    finally:
        _CACHE_PATH = orig
    print("[global_market_quotes] self-test OK | 价格解码/期货串/腾讯美股/市场状态/隔夜情绪/快照回读 verified")


if __name__ == "__main__":
    _self_test()
    print(json.dumps(fetch_global_board(), ensure_ascii=False, indent=2))


__all__ = [
    "INDICATORS",
    "GROUPS",
    "SENTIMENT_WARM_PCT",
    "SENTIMENT_COLD_PCT",
    "fetch_global_board",
    "fetch_indicator_by_key",
    "market_open",
    "overnight_sentiment",
]

