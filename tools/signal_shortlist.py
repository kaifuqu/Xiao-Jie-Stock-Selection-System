# -*- coding: utf-8 -*-
"""
tools/signal_shortlist.py — 信号层短名单筛选（先筛后测，不是先测后筛）

【要解决的问题】
原先流程是「全量信号 → 全部买入 → 事后按战法归因 → 看哪个赚」。
这有三个致命缺陷：
  1) **多重比较陷阱**：60 个战法里必然有几个「看起来赢」的（纯运气），
     用事后归因挑出来的最优战法，在实盘里几乎不复现（选择偏差）。
  2) **资金被稀释**：60 只满仓意味着每只只占 1.7% 净值，
     最好的 3 个战法贡献的收益被 57 个平庸战法摊薄成看不见的数字。
  3) **样本污染**：坏信号（追高、流动性差、板块拥挤）混进样本，
     把「出场规则好不好」这个问题和「选股好不好」搅在一起，两个都测不出。

正确顺序（这也是所有严肃量化台子的做法）：
  信号层先做**可解释的硬筛**（流动性/趋势/位置/拥挤度）→ 短名单（10~20 只/日）
  → 进入模拟盘测出场规则 → 归因。

【筛选条件（每条都有明确的经济含义，不是拟合出来的魔法数）】
  H1 流动性  成交额 ≥ min_amount（默认 1 亿）：低于此的票买得到卖不掉，滑点吃掉全部 alpha。
  H2 趋势    收盘 > MA20 且 MA20 > MA60：只在多头排列里做多。逆势抢反弹的胜率
             在 A股 T+1 制度下极低（当天买了跌不能卖）。
  H3 位置    距 60 日高点回撤 ≤ max_drawdown（默认 15%）：避免在下跌中继接刀。
             同时要求近 5 日涨幅 ≥ min_rise_5d（默认 0）：不买正在阴跌的票。
  H4 拥挤    ATR% ≤ max_atr_pct（默认 6%）：过热的票止损宽度会撞上限，
             风险预算被迫压到极小 → 变成「买了个寂寞」。
  H5 不追高 当日涨幅 ≤ max_day_gain（默认 6%）：买入价离昨收太远时，
             真实止损宽度会被放大（买入价−昨收的差就是额外的风险敞口）。
  H6 非涨停  当日涨幅 < 9.5%：涨停买不进去（引擎也有这道拦，此处提前剔掉省样本）。

【输出】
  · 短名单 CSV / 控制台表（按综合分排序，带每条筛选的通过/失败原因）
  · 漏斗统计：每个条件淘汰了多少（这是最有价值的诊断 —— 如果 H2 淘汰 90%，
    说明当前市场里「多头排列」稀缺，该降低新开仓频率，而不是放宽条件去凑数）

【纪律】
  筛选条件必须**预注册**（写进 config.yaml 或本脚本的默认值），不许看结果再调。
  每调一次等于新增一个假设，FDR 校正的分母就变大一次。
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

DEFAULTS: Dict[str, Any] = {
    "min_amount": 1e8,        # 最小成交额（元）
    "ma_short": 20,
    "ma_long": 60,
    "high_lookback": 60,      # 距高点回撤的回看窗口
    "max_drawdown_pct": 15.0, # 距 60 日高点最大回撤（%）
    "min_rise_5d_pct": 0.0,   # 近 5 日最小涨幅（%）
    "max_atr_pct": 6.0,       # ATR% 上限（%）
    "max_day_gain_pct": 6.0,  # 当日涨幅上限（%）
    "limit_up_guard_pct": 9.5,
    "top_n": 20,              # 短名单容量
}


def _f(v: Any, d: float = 0.0) -> float:
    try:
        if v is None:
            return d
        fv = float(v)
        return d if fv != fv else fv
    except (TypeError, ValueError):
        return d


def load_candidates(con: Any, *, lookback_days: int = 120, pool: Optional[str] = None) -> List[Dict[str, Any]]:
    """从 signal_log 取近期信号（唯一事实源：与模拟盘消费的是同一批条目）。"""
    import datetime as _dt

    since = (_dt.date.today() - _dt.timedelta(days=int(lookback_days))).strftime("%Y%m%d")
    sql = (
        "SELECT ts_code, name, pool, strategy_ids, push_price, "
        "REPLACE(CAST(log_date AS VARCHAR), '-', '') AS sig_date "
        "FROM signal_log WHERE push_price > 0 "
        "AND REPLACE(CAST(log_date AS VARCHAR), '-', '') >= ? "
    )
    params: List[Any] = [since]
    if pool:
        sql += " AND pool = ?"
        params.append(pool)
    sql += " ORDER BY log_date DESC, ts_code"
    rows = con.execute(sql, params).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        out.append({
            "ts_code": str(r[0] or ""),
            "name": str(r[1] or ""),
            "pool": str(r[2] or ""),
            "strategy_ids": str(r[3] or ""),
            "push_price": _f(r[4], 0.0),
            "signal_date": str(r[5] or ""),
        })
    return out


def load_features(con: Any, codes: List[str], *, lookback_bars: int = 80) -> Dict[str, Dict[str, Any]]:
    """批量构造筛选特征（每只票只查一次，避免 N+1）。

    返回 {ts_code: {close, amount, ma20, ma60, high60, atr_pct, rise5d, day_gain, ...}}。
    数据不足的票特征缺项 → 调用方按「未通过」处理（fail-closed：没数据不买）。
    """
    import re as _re

    uniq = sorted({str(c) for c in codes if c})
    if not uniq:
        return {}
    ph = ",".join(["?"] * len(uniq))
    rows = con.execute(
        f"SELECT ts_code, trade_date, open, high, low, close, vol, amount, pre_close "
        f"FROM ("
        f"  SELECT ts_code, REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS trade_date,"
        f"         open, high, low, close, vol, amount, pre_close,"
        f"         ROW_NUMBER() OVER (PARTITION BY ts_code ORDER BY REPLACE(CAST(trade_date AS VARCHAR), '-', '') DESC) rn"
        f"  FROM daily_data WHERE ts_code IN ({ph})"
        f") t WHERE rn <= ? ORDER BY ts_code, trade_date ASC",
        [*uniq, int(max(lookback_bars, 65))],
    ).fetchall()
    bars: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        bars.setdefault(str(r[0]), []).append({
            "trade_date": str(r[1] or ""),
            "open": _f(r[2]), "high": _f(r[3]), "low": _f(r[4]), "close": _f(r[5]),
            "vol": _f(r[6]), "amount": _f(r[7]), "pre_close": _f(r[8]),
        })

    out: Dict[str, Dict[str, Any]] = {}
    for code, bs in bars.items():
        if len(bs) < 30:
            out[code] = {"bars": len(bs), "insufficient": True}
            continue
        closes = [b["close"] for b in bs if b["close"] > 0]
        if len(closes) < 30:
            out[code] = {"bars": len(bs), "insufficient": True}
            continue
        last = bs[-1]
        close = last["close"]
        # 成交额缺失时用 vol × close 近似（vol 单位手 → ×100）
        amount = last["amount"]
        if amount <= 0 and last["vol"] > 0:
            amount = last["vol"] * 100.0 * close

        def _ma(n: int) -> float:
            if len(closes) < n:
                return 0.0
            return sum(closes[-n:]) / float(n)

        n_high = min(len(bs), 65)
        high_n = max((b["high"] for b in bs[-n_high:]), default=0.0)
        # ATR14（用真实 TR，不用简单振幅：跳空日的真实风险更高）
        trs: List[float] = []
        for i in range(max(1, len(bs) - 15), len(bs)):
            h, l, pc = bs[i]["high"], bs[i]["low"], bs[i - 1]["close"]
            if h <= 0 or l <= 0 or pc <= 0:
                continue
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        atr_abs = (sum(trs) / len(trs)) if trs else 0.0
        atr_pct = (atr_abs / close * 100.0) if close > 0 else 0.0
        rise5 = ((closes[-1] / closes[-6] - 1.0) * 100.0) if len(closes) >= 6 and closes[-6] > 0 else 0.0
        # 当日涨幅：优先 pre_close，缺失用前一根收盘
        ref = last["pre_close"] if last["pre_close"] > 0 else (bs[-2]["close"] if len(bs) >= 2 else 0.0)
        day_gain = ((close / ref - 1.0) * 100.0) if ref > 0 else 0.0
        drawdown = ((high_n - close) / high_n * 100.0) if high_n > 0 else 0.0
        out[code] = {
            "bars": len(bs),
            "close": close,
            "amount": amount,
            "ma20": _ma(20),
            "ma60": _ma(60),
            "high60": high_n,
            "atr_pct": atr_pct,
            "rise5d": rise5,
            "day_gain": day_gain,
            "drawdown_pct": drawdown,
            "insufficient": False,
        }
    return out


def evaluate_one(cand: Dict[str, Any], feat: Optional[Dict[str, Any]], params: Dict[str, Any]) -> Dict[str, Any]:
    """单条信号过六道硬筛。返回带 failed 列表的结构（永不抛异常）。"""
    res = dict(cand)
    fails: List[str] = []
    if not feat or feat.get("insufficient"):
        fails.append("H0数据不足")
        res["failed"] = fails
        res["passed"] = False
        return res
    close = _f(feat.get("close"))
    amount = _f(feat.get("amount"))
    ma20 = _f(feat.get("ma20"))
    ma60 = _f(feat.get("ma60"))
    atr_pct = _f(feat.get("atr_pct"))
    rise5 = _f(feat.get("rise5d"))
    day_gain = _f(feat.get("day_gain"))
    dd = _f(feat.get("drawdown_pct"))

    # H1 流动性
    if amount < float(params["min_amount"]):
        fails.append(f"H1流动性({amount/1e8:.2f}亿<{float(params['min_amount'])/1e8:.2f}亿)")
    # H2 趋势：多头排列
    if not (close > ma20 > 0):
        fails.append("H2未站上MA20")
    elif not (ma20 > ma60 > 0):
        fails.append("H2非多头排列")
    # H3 位置：不接刀 + 不是阴跌
    if dd > float(params["max_drawdown_pct"]):
        fails.append(f"H3回撤{dd:.1f}%>{float(params['max_drawdown_pct']):.0f}%")
    if rise5 < float(params["min_rise_5d_pct"]):
        fails.append(f"H3近5日{rise5:+.1f}%")
    # H4 拥挤度
    if atr_pct > float(params["max_atr_pct"]):
        fails.append(f"H4ATR{atr_pct:.1f}%>{float(params['max_atr_pct']):.0f}%")
    # H5 不追高
    if day_gain > float(params["max_day_gain_pct"]):
        fails.append(f"H5当日{day_gain:+.1f}%>{float(params['max_day_gain_pct']):.0f}%")
    # H6 非涨停
    if day_gain >= float(params["limit_up_guard_pct"]):
        fails.append(f"H6涨停区{day_gain:+.1f}%")

    res.update({
        "close": close, "amount_yi": amount / 1e8,
        "ma20": ma20, "ma60": ma60, "atr_pct": atr_pct,
        "rise5d": rise5, "day_gain": day_gain, "drawdown_pct": dd,
        "failed": fails,
        "passed": not fails,
    })
    return res


def _fail_key(label: str) -> str:
    """把失败标签归一成漏斗键：取 H1~H6 前缀 + 短名，丢掉具体数值。

    label 形如 "H1流动性(0.50亿<1.00亿)" / "H4ATR9.0%>6%" —— 数值部分必须剥离，
    否则每个不同的数值都会变成一个独立的漏斗桶，统计彻底失效。
    """
    s = str(label or "")
    for code, name in (
        ("H0", "H0数据不足"), ("H1", "H1流动性"), ("H2", "H2趋势"),
        ("H3", "H3位置"), ("H4", "H4拥挤度"), ("H5", "H5追高"), ("H6", "H6涨停"),
    ):
        if s.startswith(code):
            return name
    return s.split("(")[0].strip() or "OTHER"


def funnel(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """漏斗统计：每个条件各自淘汰了多少（并行统计，不是顺序淘汰）。

    为什么并行：顺序淘汰的「第 2 条淘汰 N」取决于第 1 条先砍了什么，
    读不出「哪条最苛刻」。并行统计每条对**全量**的淘汰数，才能回答
    「现在放宽哪一条能真的多出候选」。
    """
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        for f in (r.get("failed") or []):
            key = _fail_key(f)
            b = out.setdefault(key, {"rejected": 0})
            b["rejected"] += 1
    return out


def run(
    *,
    db: Optional[str] = None,
    pool: Optional[str] = None,
    lookback_days: int = 120,
    params: Optional[Dict[str, Any]] = None,
    top_n: Optional[int] = None,
    write_csv: Optional[str] = None,
) -> Dict[str, Any]:
    """跑一遍筛选。返回 {rows, shortlist, funnel, stats}。任何异常吞掉返回 available=False。"""
    import duckdb

    p = dict(DEFAULTS)
    p.update(params or {})
    if top_n is not None:
        p["top_n"] = int(top_n)
    path = db or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "quant_data.duckdb"
    )
    try:
        con = duckdb.connect(path, read_only=True)
    except Exception as e:  # noqa: BLE001
        return {"available": False, "error": f"无法打开库（{path}）: {e}"}
    try:
        cands = load_candidates(con, lookback_days=lookback_days, pool=pool)
        if not cands:
            return {"available": True, "rows": [], "shortlist": [], "funnel": {},
                    "stats": {"total": 0, "passed": 0}}
        feats = load_features(con, [c["ts_code"] for c in cands])
        rows = [evaluate_one(c, feats.get(c["ts_code"]), p) for c in cands]
    except Exception as e:  # noqa: BLE001
        return {"available": False, "error": str(e)[:300]}
    finally:
        try:
            con.close()
        except Exception:  # noqa: BLE001
            pass

    passed = [r for r in rows if r.get("passed")]
    # 短名单排序：ATR% 低的优先（止损窄 → 同样的风险预算能买更多仓位 →
    # 同样的 alpha 下赚更多），其次成交额大的（滑点小）。
    passed.sort(key=lambda r: (_f(r.get("atr_pct"), 99.0), -_f(r.get("amount"), 0.0)))
    shortlist = passed[: int(p["top_n"])]
    out = {
        "available": True,
        "params": p,
        "rows": rows,
        "shortlist": shortlist,
        "funnel": funnel(rows),
        "stats": {
            "total": len(rows),
            "passed": len(passed),
            "pass_rate_pct": (len(passed) / len(rows) * 100.0) if rows else 0.0,
            "shortlist": len(shortlist),
        },
    }
    if write_csv:
        try:
            _write_csv(shortlist, write_csv)
            out["csv"] = write_csv
        except Exception as e:  # noqa: BLE001
            out["csv_error"] = str(e)[:200]
    return out


def _write_csv(rows: List[Dict[str, Any]], path: str) -> None:
    import csv

    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    cols = ["ts_code", "name", "pool", "signal_date", "close", "amount_yi",
            "atr_pct", "rise5d", "day_gain", "drawdown_pct", "ma20", "ma60", "strategy_ids"]
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k) for k in cols})


def format_report(res: Dict[str, Any]) -> str:
    """控制台报告：短名单 + 漏斗 + 结论。"""
    if not res.get("available"):
        return f"[信号筛选] 不可用: {res.get('error')}"
    s = res.get("stats") or {}
    rows = res.get("rows") or []
    lines: List[str] = []
    p = res.get("params") or {}
    lines.append("=" * 78)
    lines.append("信号层短名单筛选（先筛后测）")
    lines.append("=" * 78)
    lines.append(
        f"候选 {int(s.get('total') or 0)} 条 → 通过 {int(s.get('passed') or 0)} 条 "
        f"（通过率 {float(s.get('pass_rate_pct') or 0.0):.1f}%）→ 短名单 {int(s.get('shortlist') or 0)} 只"
    )
    lines.append(
        f"参数：成交额≥{float(p.get('min_amount') or 0)/1e8:.1f}亿 / "
        f"MA{p.get('ma_short')}>MA{p.get('ma_long')} / "
        f"回撤≤{p.get('max_drawdown_pct')}% / ATR≤{p.get('max_atr_pct')}% / "
        f"当日涨幅≤{p.get('max_day_gain_pct')}%"
    )
    lines.append("")
    fl = res.get("funnel") or {}
    if fl:
        lines.append("【淘汰漏斗（并行统计，每条对全量计数）】")
        for k, v in sorted(fl.items(), key=lambda kv: -kv[1]["rejected"]):
            pct = (v["rejected"] / len(rows) * 100.0) if rows else 0.0
            lines.append(f"  {k:<22} 淘汰 {v['rejected']:>5} 条 ({pct:5.1f}%)")
        worst = max(fl.items(), key=lambda kv: kv[1]["rejected"], default=(None, None))
        if worst[0]:
            lines.append(
                f"  → 最苛刻的是 {worst[0]}。若它淘汰超过 60%，说明当前市场结构不适合正常开仓，"
                f"应当降低开仓频率（而不是放宽这条条件去凑名单）。"
            )
        lines.append("")
    sl = res.get("shortlist") or []
    if not sl:
        lines.append("短名单为空：今日没有同时满足六条硬筛的标的。这是有效结论，不是故障。")
        return "\n".join(lines)
    lines.append("【短名单（按 ATR% 升序：止损最窄的优先，同等 alpha 下收益最高）】")
    lines.append(
        f"{'代码':<12}{'名称':<10}{'收盘':>8}{'成交额亿':>10}{'ATR%':>7}"
        f"{'5日%':>7}{'当日%':>7}{'回撤%':>7}"
    )
    for r in sl:
        lines.append(
            f"{str(r.get('ts_code'))[:12]:<12}{str(r.get('name'))[:8]:<10}"
            f"{_f(r.get('close')):>8.2f}{_f(r.get('amount_yi')):>10.2f}"
            f"{_f(r.get('atr_pct')):>7.2f}{_f(r.get('rise5d')):>7.2f}"
            f"{_f(r.get('day_gain')):>7.2f}{_f(r.get('drawdown_pct')):>7.1f}"
        )
    lines.append("")
    lines.append(
        "纪律：这些条件必须预注册（改动前先写下假设），不许看结果反复调参 —— "
        "每调一次就多一个假设，FDR 校正的分母随之变大，最终什么都证明不了。"
    )
    return "\n".join(lines)


def _self_test() -> None:
    """纯逻辑自检：六道硬筛的边界 + 漏斗计数 + 排序口径。"""
    p = dict(DEFAULTS)

    def _base(**kw):
        f = {
            "close": 10.0, "amount": 5e8, "ma20": 9.8, "ma60": 9.5,
            "atr_pct": 2.5, "rise5d": 3.0, "day_gain": 1.5,
            "drawdown_pct": 5.0, "insufficient": False, "bars": 70,
        }
        f.update(kw)
        return f

    c = {"ts_code": "600000.SH", "name": "测试", "pool": "p3",
         "strategy_ids": "P3-01", "push_price": 10.0, "signal_date": "20261120"}

    # 全部通过
    r = evaluate_one(c, _base(), p)
    assert r["passed"] is True, r["failed"]
    # 数据不足 → 直接拒（fail-closed）
    assert evaluate_one(c, None, p)["passed"] is False
    assert evaluate_one(c, {"insufficient": True}, p)["passed"] is False
    # H1 流动性
    r = evaluate_one(c, _base(amount=5e7), p)
    assert not r["passed"] and any("H1" in x for x in r["failed"]), r["failed"]
    # H2 趋势（跌破 MA20 / 空头排列）
    r = evaluate_one(c, _base(close=9.0), p)
    assert any("H2" in x for x in r["failed"]), r["failed"]
    r = evaluate_one(c, _base(ma20=9.0, ma60=9.5), p)
    assert any("H2" in x for x in r["failed"]), r["failed"]
    # H3 回撤与阴跌
    r = evaluate_one(c, _base(drawdown_pct=25.0), p)
    assert any("H3" in x for x in r["failed"]), r["failed"]
    r = evaluate_one(c, _base(rise5d=-3.0), p)
    assert any("H3" in x for x in r["failed"]), r["failed"]
    # H4 过热
    r = evaluate_one(c, _base(atr_pct=9.0), p)
    assert any("H4" in x for x in r["failed"]), r["failed"]
    # H5 追高
    r = evaluate_one(c, _base(day_gain=7.5), p)
    assert any("H5" in x for x in r["failed"]), r["failed"]
    # H6 涨停区
    r = evaluate_one(c, _base(day_gain=9.8), p)
    assert any("H6" in x for x in r["failed"]), r["failed"]

    # 漏斗：并行计数（一条被多条淘汰会分别计入）
    rows = [
        evaluate_one(c, _base(amount=5e7, atr_pct=9.0), p),   # H1+H4
        evaluate_one(c, _base(), p),                         # 通过
    ]
    f = funnel(rows)
    assert f["H1流动性"]["rejected"] == 1, f
    assert f["H4拥挤度"]["rejected"] == 1, f
    assert set(f) == {"H1流动性", "H4拥挤度"}, list(f)

    # 短名单排序：ATR 低的在前
    rows2 = [
        evaluate_one(c, _base(atr_pct=4.0, amount=9e8), p),
        evaluate_one(c, _base(atr_pct=1.5, amount=2e8), p),
    ]
    passed = [r for r in rows2 if r["passed"]]
    passed.sort(key=lambda r: (_f(r.get("atr_pct"), 99.0), -_f(r.get("amount"), 0.0)))
    assert passed[0]["atr_pct"] == 1.5, passed
    print("[signal_shortlist] self-test OK | 六道硬筛边界/漏斗并行计数/排序口径 验证通过")


def main() -> int:
    ap = argparse.ArgumentParser(description="信号层短名单筛选（先筛后测）")
    ap.add_argument("--db", default=None, help="DuckDB 路径（建议用副本）")
    ap.add_argument("--pool", default=None, help="只筛某个池（p3/p4/p5）")
    ap.add_argument("--lookback", type=int, default=120, help="回看自然日数")
    ap.add_argument("--top-n", type=int, default=None, help="短名单容量")
    ap.add_argument("--csv", default=None, help="导出短名单 CSV 路径")
    ap.add_argument("--self-test", action="store_true", help="只跑纯逻辑自检")
    args = ap.parse_args()
    if args.self_test:
        _self_test()
        return 0
    res = run(db=args.db, pool=args.pool, lookback_days=args.lookback,
              top_n=args.top_n, write_csv=args.csv)
    print(format_report(res))
    if res.get("csv"):
        print(f"\n短名单已写出: {res['csv']}")
    return 0 if res.get("available") else 1


if __name__ == "__main__":
    sys.exit(main())
