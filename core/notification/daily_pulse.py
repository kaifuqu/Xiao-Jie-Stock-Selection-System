# -*- coding: utf-8 -*-
"""每日一句话 · 风控与数据健康（D 落地）

回答两个每天必须知道的问题，用一句话：
  1) 「现在能不能上真钱？」—— 实盘门禁放行否 + 悲观期望/PF/样本 + 止血阀 + 学费回撤
  2) 「系统数据还健康吗？」—— 日线同步到哪天 + 期货/回填状态 + 守护心跳

数据源（全部只读状态文件，不碰 DuckDB 写锁）：
  data/runtime/state/{go_live_gate,project_stop,strategy_stop,h1_sentiment_latest,
                      intraday_breaker,sniper_pipeline_state}.json
  data/runtime/observability/daemon_heartbeat.jsonl（读最后一行）

纪律：
  · 只读、只推一条、不改任何权重/阈值/仓位；
  · 幂等：state 文件按日期去重（catchup 重跑不重复轰炸）；
  · 受「通知配置 enabled + webhook + 企微推送总闸」三重开关控制；
  · 任何异常吞掉，绝不影响主链路。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
_STATE_DIR = _ROOT / "data" / "runtime" / "state"
_HB_PATH = _ROOT / "data" / "runtime" / "observability" / "daemon_heartbeat.jsonl"
STATE_PATH = _STATE_DIR / "daily_pulse_push.json"


def _load(name: str) -> Dict[str, Any]:
    try:
        p = _STATE_DIR / name
        if not p.exists():
            return {}
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _f(v: Any, d: Optional[float] = None) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _last_heartbeat() -> Dict[str, Any]:
    """读心跳文件最后一行（只读尾部 16KB，避免整文件读入）。"""
    try:
        if not _HB_PATH.exists():
            return {}
        size = _HB_PATH.stat().st_size
        with open(_HB_PATH, "r", encoding="utf-8", errors="ignore") as f:
            f.seek(max(0, size - 16384))
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        if not lines:
            return {}
        obj = json.loads(lines[-1])
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _hb_age_min(hb: Dict[str, Any], now: datetime) -> Optional[float]:
    ts = str(hb.get("ts") or "")
    if not ts:
        return None
    try:
        t = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
        return round((now - t).total_seconds() / 60.0, 1)
    except Exception:  # noqa: BLE001
        return None


def _lag_days(sync_date: str, now: datetime) -> Optional[int]:
    d = str(sync_date or "")
    if len(d) != 8 or not d.isdigit():
        return None
    try:
        sd = datetime.strptime(d, "%Y%m%d").date()
        return max(0, (now.date() - sd).days)
    except Exception:  # noqa: BLE001
        return None


def build_pulse(now: Optional[datetime] = None) -> Dict[str, Any]:
    """汇总「一句话」所需数据（纯读取，可测试）。"""
    now = now or datetime.now()
    gate = _load("go_live_gate.json")
    m = gate.get("metrics") or {}
    ps = _load("project_stop.json")
    ss = _load("strategy_stop.json")
    h1 = _load("h1_sentiment_latest.json")
    pipe = _load("sniper_pipeline_state.json")
    hb = _last_heartbeat()
    hb_age = _hb_age_min(hb, now)
    sync_date = str(pipe.get("last_sync_ok_bj_date") or "")
    lag = _lag_days(sync_date, now)

    allowed = bool(gate.get("allowed"))
    avg = _f(m.get("avg_pnl_pct"))
    pf = _f(m.get("profit_factor"))
    n_trades = int(_f(m.get("n_trades"), 0) or 0)
    indep = int(_f(m.get("independent_days"), 0) or 0)
    mdd = _f(ps.get("current_mdd_pct"))
    tuition = _f(ps.get("tuition_mdd_pct"), 12.0)
    stop_active = bool(ss.get("active"))

    # 能不能上真钱：不能就直说「只做模拟」
    can_live = allowed and not stop_active and not bool(ps.get("tuition_triggered"))
    risk_bits = []
    if not gate:
        risk_bits.append("门禁状态缺失")
    elif allowed:
        risk_bits.append("门禁已放行")
    else:
        risk_bits.append("门禁未放行")
    if avg is not None:
        risk_bits.append(f"悲观 {avg:+.2f}%/笔")
    if pf is not None:
        risk_bits.append(f"PF {pf:.2f}")
    risk_bits.append(f"样本 {n_trades} 笔/{indep} 独立日")
    if stop_active:
        risk_bits.append("止血阀已触发")
    if mdd is not None:
        risk_bits.append(f"回撤 {mdd:.2f}%/上限 {tuition:.0f}%")

    data_bits = []
    if sync_date:
        data_bits.append(f"日线同步至 {sync_date}" + (f"（滞后 {lag} 自然日）" if lag is not None else ""))
    else:
        data_bits.append("日线同步状态缺失")
    bf = str(pipe.get("last_signal_backfill_bj_date") or "")
    if bf:
        data_bits.append(f"回填 {bf}")
    if hb_age is not None:
        data_bits.append(f"心跳 {hb_age:.0f} 分钟前")
    elif hb:
        data_bits.append("心跳时间不可读")
    else:
        data_bits.append("无心跳记录")

    hb_bad = hb_age is not None and hb_age > 30
    lag_bad = lag is not None and lag >= 4

    return {
        "date": now.strftime("%Y-%m-%d"),
        "can_live": can_live,
        "allowed": allowed,
        "stop_active": stop_active,
        "risk_bits": risk_bits,
        "data_bits": data_bits,
        "hb_bad": hb_bad,
        "lag_bad": lag_bad,
        "h1": {"score": h1.get("score"), "state": h1.get("state")},
    }


def format_pulse(p: Dict[str, Any]) -> str:
    """一句话文本（企微 markdown）。"""
    head = "🟢 可考虑实盘小资金试水" if p.get("can_live") else "🔴 只做模拟盘、不上真钱"
    flags = []
    if p.get("hb_bad"):
        flags.append("⚠️心跳超时")
    if p.get("lag_bad"):
        flags.append("⚠️数据滞后")
    flag_txt = ("｜" + " ".join(flags)) if flags else ""
    h1 = p.get("h1") or {}
    h1_txt = ""
    if h1.get("score") is not None:
        h1_txt = f"｜情绪 {h1.get('score')}（{h1.get('state') or '—'}）"
    return (
        f"**🩺 每日一句话 {p.get('date')}**\n"
        f"- 结论：**{head}**{flag_txt}\n"
        f"- 风控：{'｜'.join(p.get('risk_bits') or [])}{h1_txt}\n"
        f"- 数据：{'｜'.join(p.get('data_bits') or [])}\n"
        f"> 只读研究输出，不构成投资建议。"
    )


def notify_daily_pulse(*, force: bool = False, now: Optional[datetime] = None) -> bool:
    """推送每日一句话。返回是否真的发了。全程异常隔离。"""
    try:
        now = now or datetime.now()
        d = now.strftime("%Y%m%d")
        state: Dict[str, Any] = {}
        try:
            if STATE_PATH.exists():
                state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
        if not force and str(state.get("done_date") or "") == d:
            logger.debug("[每日一句话] 当日已推送过（%s），跳过", d)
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
            logger.debug("[每日一句话] 通知配置读取失败: %s", e)
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                return False
        except Exception:  # noqa: BLE001
            pass
        body = format_pulse(build_pulse(now))
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(
                json.dumps({"done_date": d, "done_at": now.strftime("%Y-%m-%d %H:%M:%S")},
                           ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
        logger.info("[每日一句话] 已推送（%s）", d)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[每日一句话] 推送异常（已吞）: %s", e)
        return False


def _self_test() -> None:
    global _load, _last_heartbeat
    fake_now = datetime(2026, 12, 16, 15, 20, 0)
    orig = (_load, _last_heartbeat)
    try:
        def _fake_load(name: str):
            return {
                "go_live_gate.json": {"allowed": False, "metrics": {
                    "n_trades": 569, "independent_days": 33, "avg_pnl_pct": -0.87,
                    "profit_factor": 0.63}},
                "project_stop.json": {"current_mdd_pct": 0.63, "tuition_mdd_pct": 12.0,
                                      "tuition_triggered": False},
                "strategy_stop.json": {"active": False},
                "h1_sentiment_latest.json": {"score": 55, "state": "平稳期"},
                "sniper_pipeline_state.json": {"last_sync_ok_bj_date": "20261215",
                                               "last_signal_backfill_bj_date": "20261216"},
            }.get(name, {})

        _load = _fake_load  # type: ignore[assignment]
        _last_heartbeat = lambda: {"ts": "2026-12-16 15:18:00", "rss_mb": 500}  # type: ignore[assignment]
        p = build_pulse(fake_now)
        assert p["can_live"] is False
        assert p["hb_bad"] is False and p["lag_bad"] is False
        txt = format_pulse(p)
        assert "只做模拟盘" in txt and "门禁未放行" in txt and "569" in txt
        # 心跳超时 → 警示
        _last_heartbeat = lambda: {"ts": "2026-12-16 12:00:00"}  # type: ignore[assignment]
        p2 = build_pulse(fake_now)
        assert p2["hb_bad"] is True and "心跳超时" in format_pulse(p2)
        # 门禁放行 + 无止血 → 可试水
        def _fake_allow(name: str):
            v = _fake_load(name)
            if name == "go_live_gate.json":
                v = dict(v)
                v["allowed"] = True
            return v

        _load = _fake_allow  # type: ignore[assignment]
        _last_heartbeat = lambda: {"ts": "2026-12-16 15:15:00"}  # type: ignore[assignment]
        assert build_pulse(fake_now)["can_live"] is True
    finally:
        _load, _last_heartbeat = orig  # type: ignore[assignment]
    print("[daily_pulse] self-test OK")


if __name__ == "__main__":
    _self_test()
