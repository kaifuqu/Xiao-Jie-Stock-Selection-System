# -*- coding: utf-8 -*-
"""core/midterm/p6.py — P6 中线/波段持仓池：候选组装（只读产物）

P6 是独立于 P1–P5 的「中线/波段持仓池」：日线级、可解释、参数少、可回测。
它把 midterm 包的纯函数串成一条候选清单：

    阶段(温斯坦 S2 家族 + 3 日确认) → 关键点突破 + 六维质量分(A/B/C/D)
    → 回踩 MA(5/10/20) 入场（不追高）→ 四合一止损/止盈 → 量能异动风险提示

产出是一份 **只读 JSON 产物**（data/runtime/p6_midterm/YYYY-MM-DD.json），由只读页面渲染；
不进现有评分/扫描/下单主链路，不写主库。

红线：只产出「候选/标签/风险提示」，不构成买卖建议；异常一律降级。
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence

from . import anomaly, bars as bars_mod, pivot, pullback, stage, stops
from .config import P6Config, grade_rank

DEFAULT_OUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "runtime", "p6_midterm",
)


def _platform_low(b: Sequence[Mapping[str, Any]], sig_idx: int, lookback: int) -> Optional[float]:
    lo = max(0, int(sig_idx) - int(lookback))
    if sig_idx <= lo:
        return None
    try:
        return min(float(x["close"]) for x in b[lo:sig_idx])
    except (TypeError, ValueError, KeyError):
        return None


def _latest_buy(buys: Sequence[Mapping[str, Any]], date_to_idx: Mapping[str, int],
                last_idx: int, lookback_days: int):
    for s in reversed(list(buys)):
        idx = date_to_idx.get(str(s.get("date")))
        if idx is None:
            continue
        if last_idx - idx <= int(lookback_days):
            return s, idx
    return None


def build_p6_candidates(con, cfg: Optional[P6Config] = None, codes: Optional[Sequence[str]] = None,
                        asof: Optional[str] = None) -> Dict[str, Any]:
    """读取只读连接 con，构建 P6 候选清单（不写库）。"""
    cfg = cfg or P6Config()
    asof = (str(asof).strip() or None) if asof else None
    code_list = list(codes or [])
    if not code_list:
        code_list = bars_mod.load_universe_codes(con, limit=cfg.universe_limit)

    bench = bars_mod.load_bench(con, cfg.bench_code, cfg.bars_lookback)
    items: List[Dict[str, Any]] = []
    scanned = 0

    for code in code_list:
        try:
            b = bars_mod.load_bars(con, code, cfg.bars_lookback)
            if asof:
                b = [x for x in b if x["date"] <= asof]
            if len(b) < 130:  # 至少需要 MA120
                continue
            series = stage.compute_series(b, bench)
            if not series:
                continue
            scanned += 1
            summ = stage.stage_summary(series)
            if cfg.stage_require_s2 and not summ.get("s2_family"):
                continue

            pivots, signals = pivot.scan(b, series)
            buys = [s for s in signals if s.get("type") == "buy"]
            if not buys:
                continue
            date_to_idx = {str(x["date"]): i for i, x in enumerate(b)}
            last_idx = len(b) - 1
            latest = _latest_buy(buys, date_to_idx, last_idx, cfg.signal_lookback_days)
            if latest is None:
                continue
            sig, sig_idx = latest
            if grade_rank(sig.get("grade")) < grade_rank(cfg.min_grade):
                continue

            pb = pullback.find_pullback_entry(b, sig_idx, ma_days=cfg.pullback_ma_days,
                                              window=cfg.pullback_window)
            anchor = float(pb["entry_price"]) if pb.get("triggered") else float(b[last_idx]["close"])
            plat_low = _platform_low(b, sig_idx, cfg.platform_lookback)
            levels = stops.stop_levels(anchor, sig.get("pivot"), sig.get("atr20"), plat_low, cfg)
            anom = anomaly.classify_anomaly(b, code=code, vr_min=cfg.anomaly_vr_min)

            status = "回踩可入场" if pb.get("triggered") else "待回踩"
            reasons: List[str] = [
                f"阶段={summ.get('sub')}（{summ.get('stage_name')}，连续3日确认）",
                f"关键点突破：前60日高 {sig.get('pivot')}，量比 {sig.get('vol_ratio')}x（≥1.3x）",
            ]
            if pb.get("triggered"):
                reasons.append(f"回踩 MA{pb.get('ma_days_used')} 于 {pb.get('entry_date')} "
                               f"以 {pb.get('entry_price')}（较买点回落 {pb.get('days_after')} 日）")
            else:
                reasons.append("尚未回踩均线（待回踩 MA5/10/20 首日以均线价入场）")
            reasons.append(
                f"止损：成本 {levels.get('cost_stop')} / ATR {levels.get('atr_stop')} / "
                f"平台破位 {levels.get('platform_break')}"
            )
            if anom.get("is_anomaly"):
                reasons.append(f"量能：{anom.get('tag')}（风险/情绪观测，不构成买入）")

            items.append({
                "code": code,
                "date": b[last_idx]["date"],
                "close": round(float(b[last_idx]["close"]), 2),
                "sub": summ.get("sub"),
                "stage": summ.get("stage"),
                "stage_name": summ.get("stage_name"),
                "position_band": summ.get("position_band"),
                "grade": sig.get("grade"),
                "grade_rank": grade_rank(sig.get("grade")),
                "quality": sig.get("quality"),
                "pivot": sig.get("pivot"),
                "atr20": sig.get("atr20"),
                "signal_date": sig.get("date"),
                "signal_status": sig.get("status"),
                "signal_vol_ratio": sig.get("vol_ratio"),
                "status": status,
                "entry": {
                    "triggered": bool(pb.get("triggered")),
                    "date": pb.get("entry_date"),
                    "price": pb.get("entry_price"),
                    "ma_days": pb.get("ma_days_used"),
                    "days_after": pb.get("days_after"),
                },
                "stops": levels,
                "platform_low": round(plat_low, 2) if plat_low is not None else None,
                "anomaly": anom,
                "reasons": reasons,
            })
        except Exception:  # noqa: BLE001
            continue

    items.sort(key=lambda it: (-int(it.get("grade_rank") or 0), -(it.get("quality") or 0), str(it.get("code"))))
    report = {
        "as_of": asof or (items[0]["date"] if items else bars_mod.latest_trade_date(con)),
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "universe": len(code_list),
        "scanned": scanned,
        "count": len(items),
        "items": items,
        "config": cfg.to_dict(),
        "advisory_only": True,
        "not_trade_advice": True,
        "disclaimer": "P6 中线池仅为候选/风险/持仓参考，不构成任何买卖建议；样本与门禁见 validate_release。",
    }
    return report


def write_artifact(report: Mapping[str, Any], out_dir: Optional[str] = None) -> str:
    """把候选清单写成只读 JSON 产物；返回文件路径。"""
    out_dir = out_dir or DEFAULT_OUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    date_tag = str(report.get("as_of") or datetime.now().strftime("%Y%m%d")).replace("-", "")
    path = os.path.join(out_dir, f"{date_tag}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)
    return path


__all__ = ["build_p6_candidates", "write_artifact", "DEFAULT_OUT_DIR"]
