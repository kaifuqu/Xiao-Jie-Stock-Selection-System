# -*- coding: utf-8 -*-
"""脉冲影子账本（2026-12-10）：防「量化脉冲诱多」的观测层。

背景：量化脉冲的签名是「1 分钟急拉 ≥2.5% + 量能尖刺 + 随即冲高回落」，
追进去的人就是出货对手盘；真趋势的签名是「5 分钟逐级推进、回踩近高位收盘」。
本模块对当日 official 信号逐个抓腾讯分时逐分钟数据，打出
「快脉冲 / 慢启动 / 中性」标签，并附带「若启用执行防护后的影子拦截标记」
（脉冲冷却 5 分钟、09:30-09:45 与 14:50 后开仓黑名单）——全部只记账，
不改任何成交行为。两周后用本账本的 T+N 实际表现决定防护是否 enforce。

幂等：同一 (交易日, 代码, 池) 只记一次；网络失败逐票跳过，绝不阻塞 18:30 管线。
"""

from __future__ import annotations

import json
import logging
import socket
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

LEDGER_PATH = Path(__file__).resolve().parents[1] / "data" / "runtime" / "state" / "pulse_shadow.jsonl"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

MAX_SYMBOLS_PER_RUN = 40
SPIKE_1M_PCT = 2.5      # 单分钟急拉阈值
FADE_PCT = 2.0          # 冲高回落阈值（自当日最高点回撤）
COOLDOWN_MIN = 5        # 脉冲后冷却分钟数


def _fetch_minutes(ts_code: str) -> List[Tuple[str, float, float]]:
    """腾讯分时逐分钟数据 → [(HHMM, price, cum_volume)]；失败返回 []。"""
    symbol = str(ts_code or "").strip()
    if "." in symbol:
        code, mkt = symbol.split(".", 1)
        symbol = ("sh" if mkt.upper() == "SH" else "sz" if mkt.upper() == "SZ" else "bj") + code
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={symbol}"
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=6) as r:
            payload = json.loads(r.read().decode("utf-8", errors="replace"))
        data = ((payload.get("data") or {}).get(symbol.lower()) or {}).get("data") or {}
        rows = data.get("data") or []
        out: List[Tuple[str, float, float]] = []
        for line in rows:
            fields = str(line).split(" ")
            if len(fields) < 3:
                continue
            try:
                out.append((fields[0].strip(), float(fields[1]), float(fields[2])))
            except (TypeError, ValueError):
                continue
        return out
    except Exception as e:  # noqa: BLE001
        logger.debug("[脉冲账本] %s 分时抓取失败: %s", ts_code, e)
        return []


def _in_blackout(hhmm: str) -> bool:
    return ("0930" <= hhmm < "0945") or (hhmm >= "1450")


def _analyze(prices: List[float], cum_vols: List[float],
             push_hhmm: str = "") -> Dict[str, Any]:
    """分时序列 → 脉冲签名与影子拦截标记（纯函数，可离线测试）。"""
    if len(prices) < 8:
        return {}
    rets_1m = [(prices[i] / prices[i - 1] - 1.0) * 100.0 for i in range(1, len(prices))]
    rets_1m = [max(min(r, 11.0), -11.0) for r in rets_1m]
    max_1m = max(rets_1m) if rets_1m else 0.0
    max_5m = 0.0
    for i in range(4, len(prices)):
        max_5m = max(max_5m, (prices[i] / prices[i - 4] - 1.0) * 100.0)
    day_high = max(prices)
    fade_pct = (day_high - prices[-1]) / day_high * 100.0 if day_high > 0 else 0.0
    vols = [
        max(cum_vols[i] - cum_vols[i - 1], 0.0) for i in range(1, len(cum_vols))
    ] if len(cum_vols) >= 2 else []
    total_vol = sum(vols) or 1.0
    vol_spike_pct = (max(vols) / total_vol * 100.0) if vols else 0.0
    if max_1m >= SPIKE_1M_PCT and fade_pct >= FADE_PCT:
        tag = "快脉冲"
    elif max_5m < 4.0 and fade_pct <= 1.5 and prices[-1] > prices[0] * 1.003:
        tag = "慢启动"
    else:
        tag = "中性"
    would_block: List[str] = []
    if push_hhmm and _in_blackout(push_hhmm):
        would_block.append("时段黑名单")
    if push_hhmm and rets_1m:
        try:
            minutes_of_day = (int(push_hhmm[:2]) - 9) * 60 + int(push_hhmm[2:])
            if int(push_hhmm[:2]) >= 13:
                minutes_of_day -= 90  # 午休
            idx = minutes_of_day - 30  # 09:30 开盘起算
            if 0 < idx < len(rets_1m):
                lo = max(0, idx - COOLDOWN_MIN)
                if any(r >= SPIKE_1M_PCT for r in rets_1m[lo:idx]):
                    would_block.append("脉冲冷却")
        except (TypeError, ValueError):
            pass
    return {
        "max_1m_pct": round(max_1m, 2),
        "max_5m_pct": round(max_5m, 2),
        "vol_spike_pct": round(vol_spike_pct, 1),
        "fade_pct": round(fade_pct, 2),
        "pulse_tag": tag,
        "would_block": would_block,
    }


def _push_hhmm(push_time: Any) -> str:
    s = str(push_time or "").strip().replace(":", "").replace("-", " ")
    for token in s.split():
        if token.isdigit() and len(token) >= 5:
            token = token.zfill(6) if len(token) >= 4 else token
            if len(token) == 5:
                token = token[:2] + token[2:]  # 原样
    joined = "".join(ch for ch in s if ch.isdigit())
    if len(joined) >= 14:
        return joined[8:12]  # YYYYMMDD + HHMM…
    if len(joined) >= 4:
        return joined[-4:].zfill(4)
    return ""


def build_pulse_shadow(con: Any, *, ledger_path: Path = LEDGER_PATH) -> Dict[str, Any]:
    today = datetime.now().strftime("%Y%m%d")
    try:
        sig = con.execute(
            "SELECT ts_code, CAST(trade_date AS VARCHAR), COALESCE(pool, ''), push_price, "
            "COALESCE(push_time, '') FROM signal_log WHERE push_price > 0"
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        logger.debug("[脉冲账本] 读 signal_log 失败: %s", e)
        return {"signals": 0, "pulse": 0, "slow": 0, "neutral": 0, "blocked": 0}
    todo = []
    for ts_code, td, pool, _px, pt in sig:
        if str(td or "").replace("-", "")[:8] != today:
            continue
        todo.append((str(ts_code), str(pool or ""), pt))
    done: set = set()
    try:
        if ledger_path.exists():
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                    done.add((row.get("trade_date"), row.get("ts_code"), row.get("pool")))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    todo = [t for t in todo if (today, t[0], t[1]) not in done][:MAX_SYMBOLS_PER_RUN]
    counts = {"pulse": 0, "slow": 0, "neutral": 0, "blocked": 0}
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        for ts_code, pool, pt in todo:
            rows = _fetch_minutes(ts_code)
            if not rows:
                continue
            metrics = _analyze([r[1] for r in rows], [r[2] for r in rows], _push_hhmm(pt))
            if not metrics:
                continue
            record = {
                "trade_date": today, "ts_code": ts_code, "pool": pool,
                "push_time": str(pt or ""), **metrics,
            }
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            if metrics["pulse_tag"] == "快脉冲":
                counts["pulse"] += 1
            elif metrics["pulse_tag"] == "慢启动":
                counts["slow"] += 1
            else:
                counts["neutral"] += 1
            if metrics["would_block"]:
                counts["blocked"] += 1
    summary = {"trade_date": today, "signals": len(todo), **counts}
    logger.info("[脉冲账本] %s", summary)
    return summary


def _self_test() -> None:
    slow = [10.0 + i * 0.03 for i in range(30)]
    vols = [500.0 * (i + 1) for i in range(30)]
    m = _analyze(slow, vols, "1030")
    assert m["pulse_tag"] == "慢启动" and not m["would_block"], m
    pulse = [10.0] * 48 + [10.0, 10.26] + [10.8 - i * 0.06 for i in range(9)]
    vols2 = [100.0] * 48 + [100.0, 900.0] + [150.0] * 9
    m2 = _analyze(pulse, vols2, "1021")  # 脉冲出现在推送前 5 分钟冷却窗内
    assert m2["pulse_tag"] == "快脉冲", m2
    assert "脉冲冷却" in m2["would_block"], m2
    m3 = _analyze(slow, vols, "1455")  # 尾盘黑名单（14:50 起）
    assert "时段黑名单" in m3["would_block"], m3
    m4 = _analyze(slow, vols, "0940")
    assert "时段黑名单" in m4["would_block"], m4
    assert _push_hhmm("20261210 10:30:12") == "1030", _push_hhmm("20261210 10:30:12")
    print("[pulse_shadow] self-test OK | 快脉冲/慢启动/冷却/黑名单/时间解析 verified")


if __name__ == "__main__":
    _self_test()
