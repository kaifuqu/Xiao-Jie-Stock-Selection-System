# -*- coding: utf-8 -*-
"""模拟盘盘后复盘（AI 人话复盘）— 只读研究输出，不构成投资建议。

数据源（全部只读）：
  · core.paper_trading.reporting.build_snapshot()  → 账户 / 持仓 / 平仓 / today 块
  · 闸门状态文件（go_live_gate / project_stop / strategy_stop / h1_sentiment / intraday_breaker）

产出：
  一条企微 markdown「盘后人话复盘」——今天买卖了什么、赚亏在哪、闸门放不放行、
  被拦了什么；可选 LLM 短评（失败回落确定性模板，绝不编造数字）。

纪律：
  · 纯只读，不改权重、不改评分、不下单。
  · 每个数字都来自快照/状态文件；LLM 只做「点评段」，不允许输出新的数字。
  · 幂等：state 文件按 trade_date 去重；catchup 重跑不重复轰炸。
  · 通知受「通知配置 enabled + webhook + 企微总闸」三重开关控制。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = _ROOT / "data" / "runtime" / "state" / "paper_review_push.json"

_LLM_SYSTEM = (
    "你是A股模拟盘复盘助理（只读研究层）。只用用户给出的数字做不超过120字的中文点评："
    "说清今天做得对的一点、错的一点、明天要盯的风险。禁止编造数字、禁止给出买入/卖出指令、"
    "禁止承诺收益。证据不足就直接说。"
)


def _f(v: Any, d: float = 0.0) -> float:
    try:
        if v is None:
            return d
        return float(v)
    except (TypeError, ValueError):
        return d


def _fmt_money(v: Any) -> str:
    return f"{_f(v):+,.0f}"


def _load_current_passport_optional() -> Dict[str, Any]:
    try:
        from core.observation.passport import load_current_passport
        return load_current_passport() or {}
    except Exception:
        return {}


def _load_market_snapshot_optional() -> Dict[str, Any]:
    try:
        from core.observation.market_snapshot import load_snapshot
        return load_snapshot() or {}
    except Exception:
        return {}


def _load_market_context_optional() -> Dict[str, Any]:
    try:
        from core.observation.market_context import load_context
        return load_context() or {}
    except Exception:
        return {}


def build_payload(snap: Dict[str, Any]) -> Dict[str, Any]:
    """从快照抽出复盘所需的数字摘要（纯函数，便于测试）。"""
    snap = snap if isinstance(snap, dict) else {}
    acct = snap.get("account") or {}
    today = snap.get("today") or {}
    gates = today.get("gates") or {}
    gl = gates.get("go_live") or {}
    ps = gates.get("project_stop") or {}
    ss = gates.get("strategy_stop") or {}
    h1 = gates.get("h1_sentiment") or {}
    buys = today.get("buys_today") or []
    sells = today.get("sells_today") or []
    realized_today = sum(_f(x.get("pnl")) for x in sells)
    win_n = sum(1 for x in sells if _f(x.get("pnl")) > 0)
    exits: Dict[str, int] = {}
    for x in sells:
        k = str(x.get("exit_reason") or "UNKNOWN")
        exits[k] = exits.get(k, 0) + 1
    worst = min(sells, key=lambda x: _f(x.get("pnl")), default=None)
    best = max(sells, key=lambda x: _f(x.get("pnl")), default=None)
    positions = snap.get("positions") or []
    pos_brief = [
        {
            "code": p.get("code"),
            "name": p.get("name"),
            "pool": p.get("pool") or "—",
            "shares": int(p.get("shares") or 0),
            "buy_price": round(_f(p.get("buy_price")), 3),
            "price": round(_f(p.get("price")), 3),
            "market_value": round(_f(p.get("market_value")), 2),
            "unrealized_pnl": round(_f(p.get("unrealized_pnl")), 2),
            "unrealized_pnl_pct": round(_f(p.get("unrealized_pnl_pct")) * 100.0, 2),
        }
        for p in positions
    ]
    return {
        "date": str(today.get("date") or ""),
        "buys": [{"code": b.get("code"), "name": b.get("name"), "pool": b.get("pool"),
                  "strategy_names": b.get("strategy_names")} for b in buys][:12],
        "n_buys": len(buys),
        "n_sells": len(sells),
        "positions": pos_brief,
        "n_positions": len(pos_brief),
        "realized_today": round(realized_today, 2),
        "win_today_n": win_n,
        "exit_dist": exits,
        "best": best, "worst": worst,
        "account": {
            "total_asset": round(_f(acct.get("total_asset")), 2),
            "total_pnl": round(_f(acct.get("total_pnl")), 2),
            "total_return_pct": round(_f(acct.get("total_return")) * 100.0, 2),
            "day_pnl": round(_f(acct.get("day_pnl")), 2),
            "position_count": int(acct.get("position_count") or 0),
        },
        "progress": snap.get("progress") or {},
        "gates": {
            "allowed": bool(gl.get("allowed")),
            "reasons": list(gl.get("reasons") or [])[:2],
            "n_trades": gl.get("n_trades"),
            "avg_pnl_pct": gl.get("avg_pnl_pct"),
            "pf": gl.get("pf"),
            "mdd_pct": ps.get("current_mdd_pct"),
            "tuition_triggered": bool(ps.get("tuition_triggered")),
            "strategy_stop": bool(ss.get("active")),
            "h1_score": h1.get("score"),
            "h1_state": h1.get("state"),
        },
        "signals_today": (today.get("signals_today") or {}).get("total", 0),
        "orders_today": today.get("orders_today") or {},
        "skip_reasons": (today.get("skip_reasons") or [])[:2],
        "pending": today.get("pending") or {},
        "data_passport": (snap.get("data_passport") if isinstance(snap.get("data_passport"), dict)
                          and snap.get("data_passport") else _load_current_passport_optional()),
        "market_snapshot": (snap.get("market_snapshot") if isinstance(snap.get("market_snapshot"), dict)
                            and snap.get("market_snapshot") else _load_market_snapshot_optional()),
        "market_context": (snap.get("market_context") if isinstance(snap.get("market_context"), dict)
                           and snap.get("market_context") else _load_market_context_optional()),
    }


def fallback_narrative(p: Dict[str, Any]) -> str:
    """确定性人话点评（LLM 不可用时的兜底）。"""
    g = p.get("gates") or {}
    parts: List[str] = []
    if p.get("n_sells"):
        parts.append(
            f"今天平仓 {p['n_sells']} 笔，实现 {p['realized_today']:+.0f} 元，"
            f"其中盈利 {p.get('win_today_n', 0)} 笔"
        )
    else:
        parts.append("今天没有平仓，盈亏未落地")
    if p.get("n_buys"):
        parts.append(f"新开 {p['n_buys']} 只（{', '.join(str(b.get('name') or b.get('code')) for b in (p.get('buys') or [])[:3])}）")
    if g.get("strategy_stop"):
        parts.append("止血阀已触发：暂停新开仓，只让存量按规则退出")
    elif not g.get("allowed"):
        parts.append("实盘门禁仍未放行，继续只用模拟盘积累证据")
    if g.get("mdd_pct") is not None:
        parts.append(f"纸面回撤 {_f(g.get('mdd_pct')):.2f}%（学费上限 {_f((p.get('gates') or {}).get('tuition_mdd_pct')) or 12:.0f}%）")
    if g.get("h1_score") is not None:
        parts.append(f"情绪 {g.get('h1_score')}（{g.get('h1_state') or '—'}）")
    return "；".join(parts) + "。"


def _deepseek_narrative(payload: str, timeout_s: float = 20.0) -> Optional[str]:
    """兜底：用 config.yaml 的 deepseek_analysis（已配置）发一次简短 chat/completions。

    仅在 agent_llm 未配置/不可用时兜底；失败/超时返回 None（调用方走确定性模板）。
    遵守 XJ_NO_DEEPSEEK 只读演练开关；不记录 api_key。
    """
    try:
        import os
        import urllib.request

        if str(os.environ.get("XJ_NO_DEEPSEEK") or "").strip() not in ("", "0", "false", "False"):
            return None
        cfg_path = _ROOT / "config.yaml"
        if not cfg_path.exists():
            return None
        try:
            import yaml
        except Exception:  # noqa: BLE001
            return None
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        ds = cfg.get("deepseek_analysis") or {}
        if not isinstance(ds, dict) or not ds.get("enabled", True):
            return None
        url = str(ds.get("base_url") or "").strip()
        key = str(ds.get("api_key") or "").strip()
        model = str(ds.get("model") or "").strip()
        if not (url and key and model):
            return None
        if not url.endswith("/chat/completions"):
            url = url.rstrip("/") + "/chat/completions"
        body = {
            "model": model,
            "temperature": 0.3,
            "max_tokens": 240,
            "stream": False,
            # 【2026-12-16】deepseek-v4-pro 是思考模型：不关思考时 240 token 预算会被
            # reasoning_content 吃光，message.content 为空。点评只需要一句短评，关思考即可。
            "thinking": {"type": "disabled"},
            "messages": [
                {"role": "system", "content": _LLM_SYSTEM},
                {"role": "user", "content": payload},
            ],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            obj = json.loads(resp.read().decode("utf-8", "ignore"))
        try:
            text = str(obj["choices"][0]["message"]["content"] or "").strip()
        except Exception:  # noqa: BLE001
            text = ""
        return text[:240] if text else None
    except Exception as e:  # noqa: BLE001
        logger.debug("[盘后复盘] DeepSeek 兜底点评不可用（走模板）: %s", e)
        return None


def _llm_narrative(p: Dict[str, Any], timeout_s: float = 20.0) -> Optional[str]:
    """可选 LLM 短评；先走 agent_llm（gateway），未配置则用 deepseek_analysis 兜底；
    全部失败返回 None（调用方走确定性模板）。"""
    payload = json.dumps(
        {
            "date": p.get("date"),
            "account": p.get("account"),
            "today": {"n_buys": p.get("n_buys"), "n_sells": p.get("n_sells"),
                      "realized_today": p.get("realized_today"),
                      "exit_dist": p.get("exit_dist")},
            "gates": p.get("gates"),
            "skip_reasons": p.get("skip_reasons"),
        },
        ensure_ascii=False, default=str,
    )[:2400]
    try:
        from core.agent import gateway

        resp = gateway.chat("postmortem", _LLM_SYSTEM, payload, timeout_s=timeout_s, max_tokens=320)
        if resp and resp.get("text"):
            return str(resp["text"])[:240]
    except Exception as e:  # noqa: BLE001
        logger.debug("[盘后复盘] agent_llm 点评不可用: %s", e)
    return _deepseek_narrative(payload, timeout_s=timeout_s)


def format_paper_review(p: Dict[str, Any], narrative: Optional[str] = None) -> str:
    """把 payload 格式化成企微 markdown「人话复盘」。"""
    g = p.get("gates") or {}
    acct = p.get("account") or {}
    lines: List[str] = [f"## 🧭 模拟盘盘后复盘 · {p.get('date') or '—'}"]
    lines.append("")
    lines.append(
        f"**一句话**：今天买入 {p.get('n_buys', 0)} 只、平仓 {p.get('n_sells', 0)} 笔"
        f"（实现 {p['realized_today']:+.0f} 元）· 总资产 {acct.get('total_asset', 0):,.0f} 元"
        f"（累计 {acct.get('total_return_pct', 0):+.2f}%）· 在仓 {acct.get('position_count', 0)} 只"
    )
    lines.append("")
    # 今日操作
    if p.get("buys"):
        lines.append(f"**🟢 今日买入（{p.get('n_buys')}）**")
        for b in p["buys"][:8]:
            lines.append(f"· {b.get('code')} {b.get('name')}（{b.get('pool')}）{b.get('strategy_names') or '—'}")
        lines.append("")
    if p.get("n_sells"):
        exits = "、".join(f"{k}×{v}" for k, v in sorted((p.get("exit_dist") or {}).items(), key=lambda kv: -kv[1]))
        lines.append(f"**🔴 今日平仓（{p.get('n_sells')}，其中盈利 {p.get('win_today_n', 0)}）**：{exits}")
        worst, best = p.get("worst"), p.get("best")
        if best:
            lines.append(f"· 最好：{best.get('name') or best.get('code')} {_fmt_money(best.get('pnl'))} 元（{_f(best.get('pnl_pct')):.2f}%）· {best.get('exit_reason')}")
        if worst and worst is not best:
            lines.append(f"· 最差：{worst.get('name') or worst.get('code')} {_fmt_money(worst.get('pnl'))} 元（{_f(worst.get('pnl_pct')):.2f}%）· {worst.get('exit_reason')}")
        lines.append("")
    # 当前持仓（P3/P4/P5；已退役池历史行按池过滤，不展示但保留库内审计留痕）
    _retired = frozenset({"p2", "p6", "p6_midterm", "p6_longterm", "p6l"})
    pos_list = [x for x in (p.get("positions") or [])
                if str(x.get("pool") or "").strip().lower() not in _retired]
    if pos_list:
        order = ("p3", "p4", "p5", "panel")
        pool_names = {
            "p3": "P3盘中", "p4": "P4尾盘", "p5": "P5盘后", "panel": "面板",
        }
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for pos in pos_list:
            k = str(pos.get("pool") or "—").strip() or "—"
            groups.setdefault(k, []).append(pos)
        ordered_keys = [k for k in order if k in groups] + [k for k in groups if k not in order]
        lines.append(f"**📦 当前持仓（P3–P5，{len(pos_list)} 只）**")
        for k in ordered_keys:
            rows = groups.get(k) or []
            lines.append(f"· **{pool_names.get(k, k)}**（{len(rows)}只）")
            for r in rows:
                code = r.get("code") or ""
                name = r.get("name") or code
                sh = int(r.get("shares") or 0)
                pnl = _f(r.get("unrealized_pnl"))
                pct = _f(r.get("unrealized_pnl_pct"))
                lines.append(f"  - {code} {name} {sh}股 浮盈 {pnl:+,.0f} 元（{pct:+.2f}%）")
        lines.append("")
    if p.get("skip_reasons"):
        sk = "；".join(f"{s.get('reason')}×{s.get('count')}" for s in p["skip_reasons"])
        lines.append(f"**🚧 今日被拦**：{sk}")
        lines.append("")
    # 闸门
    if g.get("allowed"):
        gate_txt = "实盘门禁已放行（但本系统不接券商，仍仅模拟）"
    else:
        why = "；".join(str(x) for x in (g.get("reasons") or [])[:2]) or "未放行"
        gate_txt = f"实盘门禁未放行（{why}）"
    lines.append(
        f"**🛡 闸门**：{gate_txt}｜样本 {g.get('n_trades')} 笔 · 悲观 {_f(g.get('avg_pnl_pct')):+.2f}%/笔 · PF {g.get('pf')}"
        f"｜回撤 {_f(g.get('mdd_pct')):.2f}%｜止血阀 {'触发' if g.get('strategy_stop') else '未触发'}"
    )
    if g.get("h1_score") is not None:
        lines.append(f"**🌡 情绪**：H1 {g.get('h1_score')}（{g.get('h1_state') or '—'}）")
    lines.append("")
    # 数据护照 / 市场快照
    pp = p.get("data_passport") or {}
    if pp:
        lines.append(
            f"**🗂 数据状态**：{pp.get('quality_status', 'unknown')}｜来源 {pp.get('source', '—')}"
            f"｜交易日 {pp.get('trade_date', '—')}｜覆盖 {_f(pp.get('coverage_ratio')) * 100:.1f}%"
            f"｜采集 {pp.get('fetched_at', '—')}"
        )
    ms = p.get("market_snapshot") or {}
    if ms:
        b = ms.get("breadth") or {}
        lm = ms.get("limit") or {}
        lines.append(
            f"**📊 市场快照**{'（上一交易日快照）' if str(ms.get('trade_date') or '') != str(p.get('date') or '') else ''}："
            f"涨 {b.get('up', 0)} / 跌 {b.get('down', 0)}｜"
            f"涨停 {lm.get('up', 0)} / 跌停 {lm.get('down', 0)}｜最高 {lm.get('max_height', 0)} 板"
            f"｜数据日 {ms.get('trade_date', '—')}"
        )
    ctx = p.get("market_context") or {}
    if ctx:
        try:
            from core.observation.market_context import format_context
            lines.extend(format_context(ctx).splitlines())
        except Exception:
            lines.append(f"**🗺 市场环境**：{ctx.get('regime', '—')}｜数据日 {ctx.get('trade_date', '—')}")
    lines.append("")
    # 点评
    text = (narrative or "").strip() or fallback_narrative(p)
    src = "AI 点评" if (narrative or "").strip() else "模板点评"
    lines.append(f"**🤖 {src}**：{text}")
    lines.append("")
    lines.append("> 只读研究输出，不构成投资建议；不改权重、不下单。")
    return "\n".join(lines)


def _today_str() -> str:
    try:
        from core.paper_trading.store import today_yyyymmdd

        return today_yyyymmdd()
    except Exception:  # noqa: BLE001
        return datetime.now().strftime("%Y%m%d")


def notify_paper_review(
    *,
    force: bool = False,
    use_llm: bool = True,
    snap: Optional[Dict[str, Any]] = None,
) -> bool:
    """生成并推送盘后复盘。返回是否真的推了。全程异常隔离。"""
    try:
        cn = _today_str()
        state: Dict[str, Any] = {}
        try:
            if STATE_PATH.exists():
                state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
        # 先读快照拿 trade_date 再判幂等（快照失败直接跳过）
        if snap is None:
            from core.paper_trading.reporting import build_snapshot

            snap = build_snapshot()
        if not snap or not snap.get("available"):
            logger.debug("[盘后复盘] 快照不可用，跳过")
            return False
        payload = build_payload(snap)
        trade_date = payload.get("date") or cn
        if not force and str(state.get("done_date") or "") == trade_date:
            logger.debug("[盘后复盘] 当日已推送过（%s），跳过", trade_date)
            return False
        # 通知开关
        try:
            from core.config_manager import get_notification_config

            ncfg = get_notification_config()
            if not ncfg.get("enabled"):
                return False
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if not url:
                return False
        except Exception as e:  # noqa: BLE001
            logger.debug("[盘后复盘] 通知配置读取失败: %s", e)
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                return False
        except Exception:  # noqa: BLE001
            pass
        narrative = _llm_narrative(payload) if use_llm else None
        body = format_paper_review(payload, narrative=narrative)
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(
                json.dumps(
                    {"done_date": trade_date, "done_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                     "narrative_src": "llm" if narrative else "template"},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
        logger.info("[盘后复盘] 已推送（%s）", trade_date)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[盘后复盘] 推送异常（已吞）: %s", e)
        return False


def _self_test() -> None:
    fake = {
        "account": {"total_asset": 3000000, "total_pnl": -1200, "total_return": -0.0004,
                    "day_pnl": -50, "position_count": 23},
        "today": {
            "date": "20261216",
            "gates": {"go_live": {"allowed": False, "reasons": ["期望值为负：-0.87%/笔"], "n_trades": 569,
                                  "avg_pnl_pct": -0.87, "pf": 0.63},
                      "project_stop": {"current_mdd_pct": 0.63, "tuition_triggered": False},
                      "strategy_stop": {"active": False},
                      "h1_sentiment": {"score": 55, "state": "平稳期"}},
            "buys_today": [{"code": "600000", "name": "测试股", "pool": "p3", "strategy_names": "★均线回踩低吸"}],
            "sells_today": [{"code": "600001", "name": "测试二", "pool": "p4", "pnl": -120.0, "pnl_pct": -0.03,
                             "exit_reason": "STOP_LOSS"}],
            "signals_today": {"total": 5, "by_pool": {"p3": 2, "p4": 3}},
            "orders_today": {"BUY": 1, "SELL": 1, "SKIP": 2},
            "skip_reasons": [{"reason": "ALREADY_HELD", "count": 2}],
            "pending": {"PENDING": 1},
        },
        "progress": {"day_index": 14, "cohort_days": 100},
    }
    p = build_payload(fake)
    assert p["n_buys"] == 1 and p["n_sells"] == 1
    assert p["realized_today"] == -120.0 and p["win_today_n"] == 0
    body = format_paper_review(p)
    assert "模拟盘盘后复盘" in body and "今日平仓" in body and "闸门" in body
    body2 = format_paper_review(p, narrative="AI 写完的点评")
    assert "AI 点评" in body2 and "AI 写完的点评" in body2
    assert "不构成投资建议" in body2
    print("[paper_review] self-test OK")


if __name__ == "__main__":
    _self_test()
