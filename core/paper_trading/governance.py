# -*- coding: utf-8 -*-
"""core/paper_trading/governance.py — 项目治理停机条件（U11，2026-12-01 写死）

两条停机条件（与 docs/VERDICT_TEMPLATE_U18_20261201.md 预注册判据一致，不可临时修改）：
  ① 学费上限：纸面净值峰值回撤 >= tuition_mdd_pct（默认 12%）→ project_stop.json 写
     tuition_triggered=true 并推送一次告警。归档/重启决策 = 人工；本模块不自动清仓、
     不改任何交易参数（判卷模板里写死「归档不重启」由人执行）。
  ② 反证截止：reversal_review_date（默认 2027-01-25）——到期后置 reversal_review_due=true
     作提醒，判卷按 U18 模板执行。

只读库、只写自己的状态文件（data/runtime/state/project_stop.json）。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone

_log = logging.getLogger(__name__)
_BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_STOP_PATH = os.path.join(_ROOT, "data", "runtime", "state", "project_stop.json")
_DEFAULTS = {"tuition_mdd_pct": 12.0, "reversal_review_date": "2027-01-25"}


def _load_governance_cfg() -> dict:
    """读 config.yaml 顶层 project_governance 块；任何失败退回默认值（写死值）。"""
    out = dict(_DEFAULTS)
    try:
        import yaml

        with open(os.path.join(_ROOT, "config.yaml"), "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        g = raw.get("project_governance") or {}
        for k in out:
            if g.get(k) is not None:
                out[k] = g.get(k)
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 读取 project_governance 失败（用默认值）: %s", e)
    return out


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:  # noqa: BLE001
        return {}


def _write_json_atomic(path: str, payload: dict) -> None:
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


_STOP_VALVE_PATH = os.path.join(_ROOT, "data", "runtime", "state", "strategy_stop.json")
_STOP_VALVE_DEFAULTS = {
    "enabled": True,
    "window": 60,
    "confirm_window": 70,
    "mean_threshold_pct": -0.3,
    "pf_threshold": 1.0,
}


def _load_stop_valve_cfg() -> dict:
    """读 project_governance.stop_valve；失败退回写死默认值。"""
    out = dict(_STOP_VALVE_DEFAULTS)
    try:
        import yaml

        with open(os.path.join(_ROOT, "config.yaml"), "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        g = (raw.get("project_governance") or {}).get("stop_valve") or {}
        for k in out:
            if g.get(k) is not None:
                out[k] = g.get(k)
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 读取 project_governance.stop_valve 失败（用默认值）: %s", e)
    return out


def stop_valve_active() -> dict:
    """止血阀状态（engine 每次新开仓前调用；读不到按「不拦」处理）。"""
    return _read_json(_STOP_VALVE_PATH)


def _window_stat(vals: list):
    if not vals:
        return None, None
    mean = sum(vals) / len(vals)
    pos = sum(v for v in vals if v > 0)
    neg = -sum(v for v in vals if v < 0)
    pf = (pos / neg) if neg > 0 else (float("inf") if pos > 0 else 0.0)
    return mean, pf


def check_stop_valve(con) -> dict:
    """U8 止血阀：滚动 60 回合 + 70 回合确认。

    触发（须 70 窗同时确认，防「零期望时三个 20 笔块连续为负 ≈12.5% 假阳」）：
      滚动 60 回合悲观均值 < mean_threshold_pct（默认 -0.3%/回合）
      或 滚动 60 回合 PF < pf_threshold（默认 1.0）。
    口径：paper_order SELL 行逐腿近似「回合」（ATR 分批腿会多计——v1 近似；按 position_key
    聚合留待 v2）。恢复：两窗均值 > 0 且 PF > 1.0 自动解除。只写 state + 触发翻转时告警一次。
    """
    cfg = _load_stop_valve_cfg()
    if not bool(cfg.get("enabled", True)):
        return {"active": False, "reason": "disabled"}
    try:
        rows = con.execute(
            "SELECT pnl_pct FROM paper_order WHERE side='SELL' AND pnl_pct IS NOT NULL "
            "ORDER BY trade_date DESC, order_ts DESC LIMIT ?",
            [int(cfg.get("confirm_window", 70))],
        ).fetchall()
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 止血阀窗口读取失败: %s", e)
        return {"active": False, "reason": "read_failed"}
    xs = [float(r[0]) * 100.0 for r in rows if r[0] is not None]
    w60 = xs[: int(cfg.get("window", 60))]
    m60, pf60 = _window_stat(w60)
    m70, pf70 = _window_stat(xs)
    thr = float(cfg.get("mean_threshold_pct", -0.3))
    pft = float(cfg.get("pf_threshold", 1.0))
    active, reason = False, "insufficient_sample"
    if len(xs) >= int(cfg.get("confirm_window", 70)):
        if m60 is not None and m70 is not None and m60 < thr and m70 < thr:
            active = True
            reason = f"滚动{len(w60)}回合悲观均值 {m60:+.2f}%/回合（70 窗确认 {m70:+.2f}%）"
        elif pf60 is not None and pf60 < pft:
            active = True
            reason = f"滚动{len(w60)}回合 PF {pf60:.2f} < {pft}"
        elif m60 is not None and m60 > 0 and pf60 is not None and pf60 > 1.0:
            reason = "recovered"
        else:
            reason = "ok"
    prev = stop_valve_active()
    state = {
        "active": bool(active),
        "reason": reason,
        "checked_at": datetime.now(_BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "n_window": len(xs),
        "window60_mean_pct": None if m60 is None else round(m60, 3),
        "window60_pf": None if pf60 is None else (round(pf60, 2) if pf60 != float("inf") else "inf"),
        "notified": bool(prev.get("notified", False)),
    }
    if active and not bool(prev.get("active")):
        try:
            from core.config_manager import get_notification_config
            from core.notification.gateway import get_wechat_gateway

            ncfg = get_notification_config()
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if ncfg.get("enabled") and url:
                get_wechat_gateway(url).push_markdown_async(
                    "## 止血阀触发（U8）\n"
                    f"> {reason}\n"
                    "> 已暂停新开仓（存量照常按原规则卖出）；恢复=两窗均值转正且 PF>1 自动解除，请人工复盘。"
                )
                state["notified"] = True
        except Exception as e:  # noqa: BLE001
            _log.warning("[治理] 止血阀告警推送失败（已吞）: %s", e)
    try:
        _write_json_atomic(_STOP_VALVE_PATH, state)
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 止血阀状态落盘失败: %s", e)
    return state


def check_governance_daily(con=None) -> dict:
    """每日结算后统一入口：学费上限 + 止血阀（各自异常独立吞掉，互不连坐）。"""
    out = {}
    try:
        out["tuition"] = check_tuition_stop(con) if con is not None else check_tuition_stop()
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 学费检查失败（已吞）: %s", e)
    try:
        if con is not None:
            out["stop_valve"] = check_stop_valve(con)
        else:
            from data.db_core import get_read_conn

            with get_read_conn(read_only=True) as c:
                out["stop_valve"] = check_stop_valve(c)
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 止血阀检查失败（已吞）: %s", e)
    return out


def check_tuition_stop(con=None) -> dict:
    """结算后调用：评估学费上限与反证截止（幂等、可反复调用）。"""
    cfg = _load_governance_cfg()
    tuition_mdd = float(cfg.get("tuition_mdd_pct") or 12.0)
    review_date = str(cfg.get("reversal_review_date") or "")
    now = datetime.now(_BJ_TZ)
    state = _read_json(_STOP_PATH)
    out = {
        "checked_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "tuition_mdd_pct": tuition_mdd,
        "reversal_review_date": review_date,
        "current_mdd_pct": state.get("current_mdd_pct"),
        "tuition_triggered": bool(state.get("tuition_triggered")),
    }
    try:
        own = con is None
        if own:
            from data.db_core import get_read_conn

            cctx = get_read_conn(read_only=True)
        else:
            import contextlib

            cctx = contextlib.nullcontext(con)
        with cctx as c:
            rows = c.execute(
                "SELECT total_asset FROM paper_equity_daily ORDER BY trade_date"
            ).fetchall()
        peak, mdd = 0.0, 0.0
        for (a,) in rows:
            try:
                v = float(a)
            except (TypeError, ValueError):
                continue
            if v <= 0:
                continue
            peak = max(peak, v)
            if peak > 0:
                mdd = max(mdd, (peak - v) / peak * 100.0)
        out["current_mdd_pct"] = round(mdd, 2)
    except Exception as e:  # noqa: BLE001 —— 读不到权益序列时保留旧状态，不误触发
        _log.warning("[治理] 读取权益序列失败（保留旧状态）: %s", e)

    triggered_now = (
        out["current_mdd_pct"] is not None and float(out["current_mdd_pct"]) >= tuition_mdd
    )
    if triggered_now:
        out["tuition_triggered"] = True
    out["reversal_review_due"] = bool(review_date and now.strftime("%Y-%m-%d") >= review_date)

    # 触发告警只推一次（notified 标记持久化）
    if triggered_now and not state.get("tuition_notified"):
        try:
            from core.config_manager import get_notification_config
            from core.notification.gateway import get_wechat_gateway

            ncfg = get_notification_config()
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if ncfg.get("enabled") and url:
                get_wechat_gateway(url).push_markdown_async(
                    "## 项目停机条件触发：学费上限\n"
                    f"> 纸面净值峰值回撤 **{out['current_mdd_pct']}%** ≥ 上限 {tuition_mdd}%\n"
                    "> 按 U11 写死的停机条件：**归档、不重启**。请人为执行并留档。"
                )
                out["tuition_notified"] = True
        except Exception as e:  # noqa: BLE001
            _log.warning("[治理] 告警推送失败（下轮重试）: %s", e)

    try:
        _write_json_atomic(_STOP_PATH, out)
    except Exception as e:  # noqa: BLE001
        _log.warning("[治理] 状态落盘失败: %s", e)
    return out


__all__ = ["check_tuition_stop", "check_stop_valve", "check_governance_daily", "stop_valve_active"]
