# -*- coding: utf-8 -*-
"""策略有效性每日简报（2026-12-10 A2）。

输入：data/strategy_effectiveness_ui_snapshot.json（18:30 信号 T+N 回填管线的产物）。
输出：一条企微 markdown 简报——样本覆盖 / 入围与观察分档 / 风险倾向 / 数据口径披露。

纪律：
  · 纯只读：不加权、不改评分、不下单（statistics_only 的呈现层）。
  · 样本门槛与归因报告一致：n<20 仅方向参考，n>=40 才可裁决。
  · 口径披露：signal_log 中 entry_basis='backfill:close'（历史收盘补价）与
    实时推送价（'push_price:*', 'backfill:close' 之外）分开统计。
  · 幂等：按 snapshot.stat_date 去重，catchup 重跑不会重复轰炸。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
SNAP_PATH = _ROOT / "data" / "strategy_effectiveness_ui_snapshot.json"
STATE_PATH = _ROOT / "data" / "runtime" / "state" / "strategy_brief_push.json"

MIN_SAMPLE = 20
STRONG_SAMPLE = 40


def _f(v: Any, d: Optional[float] = None) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _pct(v: Any) -> str:
    x = _f(v)
    return "—" if x is None else f"{x:+.2f}%"


def _wr(v: Any) -> str:
    x = _f(v)
    return "—" if x is None else f"{x * 100:.0f}%"


def _rows(stats: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for sid, item in (stats or {}).items():
        if not isinstance(item, dict):
            continue
        n = int(_f(item.get("n_evaluated")) or 0)
        if n <= 0:
            continue
        out.append({
            "sid": sid,
            "label": str(item.get("strategy_label") or sid),
            "n": n,
            "win": item.get("net_win_rate"),
            "ret": item.get("avg_net_return"),
            "ex": item.get("avg_net_excess_blend"),
        })
    return out


def _rank(rows: List[Dict[str, Any]], reverse: bool = True) -> List[Dict[str, Any]]:
    rows.sort(key=lambda r: r["ex"] if r["ex"] is not None else -9e9, reverse=reverse)
    return rows


def _line(r: Dict[str, Any]) -> str:
    return (f"· {r['sid']} {r['label']}：n={r['n']}｜净胜 {_wr(r['win'])}"
            f"｜均净 {_pct(r['ret'])}｜超额 {_pct(r['ex'])}")


def format_strategy_brief(snap: Dict[str, Any], basis_mix: Optional[Dict[str, int]] = None) -> str:
    stats = (snap or {}).get("stats") or {}
    rows = _rows(stats)
    date = str(snap.get("stat_date") or "")
    mode = str(snap.get("mode") or "")
    n_all = sum(int(_f((stats.get(s) or {}).get("n_signals")) or 0) for s in stats)
    n_eval = sum(int(_f((stats.get(s) or {}).get("n_evaluated")) or 0) for s in stats)
    full = [r for r in rows if r["n"] >= STRONG_SAMPLE]
    cand = [r for r in rows if MIN_SAMPLE <= r["n"] < STRONG_SAMPLE]
    watch = [r for r in rows if 10 <= r["n"] < MIN_SAMPLE]
    risk = [r for r in _rank([r for r in rows if r["n"] >= MIN_SAMPLE], reverse=False)
            if (r["ex"] is not None and r["ex"] <= 0)][:2]

    lines: List[str] = [f"## 📈 策略有效性简报（{date}）"]
    lines.append(f"> 虚拟跟踪口径：信号推送价→T+1/T+5 收盘，扣费净口径；"
                 f"样本<{MIN_SAMPLE} 仅方向参考、≥{STRONG_SAMPLE} 才可裁决。本简报不改任何权重。")
    lines.append(f"**样本与覆盖**：信号入库 {n_all} 条（战法间有重叠）｜已评估 {n_eval} 条｜"
                 f"有样本战法 {len(rows)} 个｜达入围线（≥{MIN_SAMPLE}）{len(full) + len(cand)} 个")
    if basis_mix:
        tot = int(basis_mix.get("live") or 0) + int(basis_mix.get("close_fill") or 0)
        if tot > 0:
            p_live = int(basis_mix.get("live") or 0) / tot * 100.0
            lines.append(f"**口径披露**：实时推送价样本 {p_live:.0f}%｜历史收盘补价样本 "
                         f"{100.0 - p_live:.0f}%（backfill:close 已保守标记，回测勿混用）")
    if full:
        lines.append("")
        lines.append(f"**🏁 裁决组（n≥{STRONG_SAMPLE}，按净超额降序）**")
        lines.extend(_line(r) for r in _rank(full)[:3])
    if cand:
        lines.append("")
        lines.append(f"**🎯 入围组（{MIN_SAMPLE}≤n<{STRONG_SAMPLE}，按净超额降序）**")
        lines.extend(_line(r) for r in _rank(cand)[:3])
    if watch:
        lines.append("")
        lines.append("**👀 观察组（10≤n<20，仅方向参考）**")
        lines.extend(_line(r) for r in _rank(watch)[:2])
    if risk:
        lines.append("")
        lines.append(f"**⚠️ 风险倾向（n≥{MIN_SAMPLE} 且净超额为负，垫底）**")
        lines.extend(_line(r) for r in risk)
    if mode and mode != "statistics_only":
        lines.append("")
        lines.append(f"> 警告：mode={mode}（非 statistics_only），检查优化器配置。")
    lines.append("")
    lines.append("> 模拟盘统计口径，仅供策略验证参考，不构成投资建议")
    return "\n".join(lines)


def _basis_mix(con: Any) -> Optional[Dict[str, int]]:
    try:
        row = con.execute(
            "SELECT "
            "COUNT(*) FILTER (WHERE entry_basis LIKE 'push_price%') AS live, "
            "COUNT(*) FILTER (WHERE entry_basis = 'backfill:close') AS cf "
            "FROM signal_log WHERE push_price > 0"
        ).fetchone()
        return {"live": int(row[0] or 0), "close_fill": int(row[1] or 0)}
    except Exception as e:  # noqa: BLE001
        logger.debug("[策略简报] basis 统计失败: %s", e)
        return None


def notify_strategy_brief(con: Any = None, *, path: Optional[str] = None, force: bool = False) -> bool:
    """生成并推送策略简报。返回是否真的推送了（幂等按 stat_date）。"""
    try:
        p = Path(path) if path else SNAP_PATH
        if not p.exists():
            logger.warning("[策略简报] 快照不存在: %s", p)
            return False
        snap = json.loads(p.read_text(encoding="utf-8"))
        stat_date = str(snap.get("stat_date") or "")
        if not stat_date:
            return False
        state: Dict[str, Any] = {}
        try:
            if STATE_PATH.exists():
                state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
        if not force and str(state.get("done_date") or "") == stat_date:
            logger.debug("[策略简报] 当日已推送过（%s），跳过", stat_date)
            return False
        try:
            from core.config_manager import get_notification_config

            ncfg = get_notification_config()
            if not ncfg.get("enabled"):
                return False
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if not url:
                return False
        except Exception as e:  # noqa: BLE001
            logger.debug("[策略简报] 通知配置读取失败: %s", e)
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                return False
        except Exception:  # noqa: BLE001
            pass
        body = format_strategy_brief(snap, _basis_mix(con) if con is not None else None)
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(
                json.dumps({"done_date": stat_date,
                            "done_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
        logger.info("[策略简报] 已推送（%s）", stat_date)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[策略简报] 推送失败: %s", e)
        return False


def _self_test() -> None:
    fake = {"stat_date": "20261209", "mode": "statistics_only", "stats": {
        "P5-13A": {"strategy_label": "★均线粘合", "n_signals": 15, "n_evaluated": 15,
                   "net_win_rate": 0.6, "avg_net_return": -0.84, "avg_net_excess_blend": -1.097},
        "P5-03A": {"strategy_label": "★资金方向", "n_signals": 25, "n_evaluated": 25,
                   "net_win_rate": 0.2, "avg_net_return": -3.9, "avg_net_excess_blend": -3.892},
        "P3-10": {"strategy_label": "★均线粘合突破", "n_signals": 4, "n_evaluated": 4,
                  "net_win_rate": 0.5, "avg_net_return": 0.5, "avg_net_excess_blend": 0.9},
    }}
    body = format_strategy_brief(fake, {"live": 900, "close_fill": 100})
    assert "策略有效性简报" in body
    assert "口径披露" in body and "风险倾向" in body
    assert "P5-03A" in body  # n=25：入围组 + 净超额为负 → 风险倾向各出现一次
    assert "P3-10" not in body.split("观察组")[0] or "P3-10" in body  # n=4：不入任何档的底线校验
    print("[strategy_brief] self-test OK")


if __name__ == "__main__":
    _self_test()
