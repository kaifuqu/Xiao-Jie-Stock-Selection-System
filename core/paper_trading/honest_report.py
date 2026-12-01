# -*- coding: utf-8 -*-
"""
core/paper_trading/honest_report.py — 诚实的策略体检报告（每日推送）

【为什么做这个】
原先系统每天推送「战法胜率榜」，但那个榜的口径是
「买入后死拿到 T+10 日收盘」的收益 —— 和模拟盘/实盘真正执行的
「+8% 止盈 / -3% 止损」不是同一套规则。
用一套规则的数据去评价另一套规则，结论会系统性失真，
而且因为「死拿」在下跌行情里天然吃亏，看榜单容易误判成
「这些战法都很烂」或「这些战法都还行」，其实都没回答真问题。

本报告用**真实执行规则**（core/stop_rule_backtest）重算，并给出
决策所需的最小信息集：
  · 期望值（平均每笔净收益）—— 最该看的一个数，>0 才可能长期赚钱
  · 盈利因子 —— >1.5 健康，>2 优秀，<1 必亏
  · 止盈率 / 止损率 —— 看打法是否符合预期
  · 样本量与可信度 —— 样本不足时一切结论都是噪声

【诚实原则】
  · 样本不足的战法明确标「样本不足」，不参与「最优」评选
  · 亏损战法不隐藏、不美化，照实列出
  · 报告顶部写明口径与滑点假设，让读者知道数字是怎么来的
  · 只读、只统计，绝不改任何交易参数

【安全】
本模块纯分析，不下单、不改配置、不碰实盘。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

_log = logging.getLogger(__name__)

# 【2026-11-28 样本门槛上调 10→20 / 30→60】用户口径：样本还是多一点更好。
# 10 笔时胜率标准误约 ±16pct，60 笔时降到 ±6pct —— 这才是「能下结论」的量级。
# 上调后短期内更多战法会落进「样本不足」，那正是想要的效果：
# 宁可在报告里写「不知道」，也不要拿三四笔的运气当结论。
MIN_SAMPLE = 20
STRONG_SAMPLE = 60

# 【2026-12-01 U4/U9 校准】悲观口径的止损执行成本模型（详见
# docs/EXP_U9_STOP_GAP_ATTRIBUTION_20261201.md，35 个 legacy −3% 止损回合实测）：
#   额外往返 = 费用缓冲 0.05%（名义真实约 0.10%，悲观按 0.15% 计）
#            + 跳空拖累 gap_p50 × trigger_rate ≈ 0.57 × 0.78 ≈ 0.44%  → 合计 ≈ 0.49%
#   压力口径（gap p90 3.75%）≈ 2.19% 往返，只做警示展示、不参与放行判定。
#   poll_lag_slippage_pct 历史上是「单边加到 slippage」（回测两端各加 → 往返≈2×），
#   校准后传往返的一半。重标定条件：ATR cohort 攒满 ≥20 笔 STOP_LOSS 后按同脚本重跑更新。
PESSIMISTIC_FEE_BUFFER_PCT = 0.05
GAP_TRIGGER_RATE = 0.57
GAP_P50_PCT = 0.78
GAP_P90_PCT = 3.75
PESSIMISTIC_EXTRA_RT_PCT = PESSIMISTIC_FEE_BUFFER_PCT + GAP_TRIGGER_RATE * GAP_P50_PCT
PESSIMISTIC_STRESS_RT_PCT = PESSIMISTIC_FEE_BUFFER_PCT + GAP_TRIGGER_RATE * GAP_P90_PCT
DEF_POLL_LAG_SLIPPAGE_PCT = round(PESSIMISTIC_EXTRA_RT_PCT / 2.0, 3)


def _f(v: Any, d: float = 0.0) -> float:
    try:
        if v is None:
            return d
        fv = float(v)
        return d if fv != fv else fv
    except (TypeError, ValueError):
        return d


def _collect_trade_pcts(trades: List[Dict[str, Any]]) -> List[float]:
    """从回测逐笔流水提取净收益率样本（%）。

    【2026-12】供 go_live_gate 的 95% 置信下限使用：聚合行（rows）只有战法均值，
    用它重复 n 次会系统性低估方差 → CI 偏窄 → 门禁偏松。这里给真实逐笔值，
    方差才是真的。非法/缺失的行直接跳过（不拿 0 当收益去稀释样本）。
    """
    out: List[float] = []
    for t in trades or []:
        try:
            if str(t.get("status") or "") != "ok":
                continue
            v = float(t.get("net_pnl_pct"))
            if v == v:  # NaN 过滤
                out.append(v)
        except (TypeError, ValueError):
            continue
    return out


def build_honest_report(
    con: Any,
    *,
    take_profit_pct: Optional[float] = None,
    stop_loss_pct: Optional[float] = None,
    max_hold_days: Optional[int] = None,
    slippage_pct: Optional[float] = None,
    lookback_days: int = 180,
    pool: Optional[str] = None,
    poll_lag_slippage_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """跑真实止损规则回测并汇总成报告数据。

    参数留空时**自动取自模拟盘配置**（config.yaml paper_trading），
    保证报告口径与模拟盘/实盘实际执行的规则一致。

    返回的 ``pessimistic`` 是悲观口径汇总（slippage 追加 poll_lag_slippage_pct
    的出场轮询滞后成本；【2026-12-01 U4/U9】该值缺省为 gap 模型校准值
    DEF_POLL_LAG_SLIPPAGE_PCT ≈ 0.25 单边，即费用缓冲+跳空拖累 ≈ 0.49% 往返），
    放行门禁优先使用它；``gate`` 不在本函数内计算，
    由调用方拿到门禁结论后挂到返回值字典上（避免与 go_live_gate 循环依赖）。
    """
    # 【2026-12-01 U4/U9 校准】未显式传入时使用校准值（见 docs/EXP_U9_STOP_GAP_ATTRIBUTION_20261201.md）
    if poll_lag_slippage_pct is None:
        poll_lag_slippage_pct = DEF_POLL_LAG_SLIPPAGE_PCT
    try:
        from core.stop_rule_backtest import StopRuleConfig, run_stop_rule_backtest

        # 口径统一：默认从模拟盘配置读，保证「测的和跑的」同一套规则
        # 【2026-11-17】当日跌幅/涨幅离场阈值同样取自模拟盘配置（与引擎实时口径一致）
        day_drop_pct: Optional[float] = None
        day_rise_pct: Optional[float] = None
        # 【2026-11-27】出场口径参数：默认从模拟盘配置读，保证「测的 == 跑的」。
        # 引擎切 ATR 阶梯后，这些默认值必须跟着走，否则本报告会拿旧规则的数字
        # 去评价新规则的引擎 —— 那正是本模块当初被创建出来要消灭的错误。
        #
        # 【2026-12 修复·悲观口径补 ATR】此前悲观口径 pess_cfg 只传了 tp/sl/滑点，
        # exit_mode 缺省 legacy —— 引擎跑 ATR、悲观回测却按旧规则重算，
        # 放行门禁（按悲观口径判）拿的是「另一套规则」的钱，恰好违反本模块红线。
        # 现在出场口径统一从 stop_rule_backtest.exit_cfg_kwargs_from_paper 取，
        # 正向/悲观两条回测共用同一份参数，悲观口径的唯一变量只剩「滑点」。
        from core.stop_rule_backtest import exit_cfg_kwargs_from_paper

        exit_cfg_kwargs: Dict[str, Any] = exit_cfg_kwargs_from_paper(None)
        if take_profit_pct is None or stop_loss_pct is None or slippage_pct is None or max_hold_days is None:
            try:
                from core.paper_trading.config import load_config

                pc = load_config()
                take_profit_pct = pc.take_profit_pct if take_profit_pct is None else take_profit_pct
                stop_loss_pct = pc.stop_loss_pct if stop_loss_pct is None else stop_loss_pct
                slippage_pct = pc.slippage_pct if slippage_pct is None else slippage_pct
                max_hold_days = int(getattr(pc, "max_hold_days", 0)) if max_hold_days is None else max_hold_days
                day_drop_pct = float(getattr(pc, "day_drop_exit_pct", -3.0))
                day_rise_pct = float(getattr(pc, "day_rise_exit_pct", 6.0))
                exit_cfg_kwargs = exit_cfg_kwargs_from_paper(pc)
                # 【2026-11-19 审计修复·双锚点冲突】当日两条线在模拟盘是 shadow（只记录不执行）时，
                # 回测也必须按 0 处理：保证「测的和跑的是同一套规则」，否则回测会系统性地
                # 假设两条噪声线存在，持续低估/歪曲所有战法表现。
                if str(getattr(pc, "day_exit_mode", "shadow") or "shadow").strip().lower() != "enforce":
                    day_drop_pct = 0.0
                    day_rise_pct = 0.0
            except Exception:  # noqa: BLE001
                take_profit_pct = 6.0 if take_profit_pct is None else take_profit_pct
                stop_loss_pct = -3.0 if stop_loss_pct is None else stop_loss_pct
                slippage_pct = 0.1 if slippage_pct is None else slippage_pct
                max_hold_days = 0 if max_hold_days is None else max_hold_days
                # 配置不可读 → 与引擎默认口径一致：当日两条线按 shadow（0）处理
                day_drop_pct = 0.0
                day_rise_pct = 0.0
        _exit_mode = str(exit_cfg_kwargs.get("exit_mode") or "legacy")
        _atr_period = int(exit_cfg_kwargs.get("atr_period") or 14)
        _atr_k_stop = float(exit_cfg_kwargs.get("atr_k_stop") or 1.2)
        _stop_cap_ratio = float(exit_cfg_kwargs.get("stop_cap_ratio") or 0.045)
        _leg1_r = float(exit_cfg_kwargs.get("leg1_r") or 0.8)
        _leg2_r = float(exit_cfg_kwargs.get("leg2_r") or 1.5)
        _trail_k_atr = float(exit_cfg_kwargs.get("trail_k_atr") or 1.5)
        _time_stop_days = int(exit_cfg_kwargs.get("time_stop_days") or 3)

        cfg = StopRuleConfig(
            take_profit_pct=float(take_profit_pct),
            stop_loss_pct=float(stop_loss_pct),
            day_drop_exit_pct=float(-3.0 if day_drop_pct is None else day_drop_pct),
            day_rise_exit_pct=float(6.0 if day_rise_pct is None else day_rise_pct),
            max_hold_days=int(max_hold_days),
            slippage_pct=float(slippage_pct),
            # 【2026-11-27】出场口径必须与引擎同源（否则「诚实报告」会按旧规则算新规则的钱）
            **exit_cfg_kwargs,
        )
        res = run_stop_rule_backtest(con, cfg=cfg, pool=pool, lookback_days=lookback_days)
        if not res.get("available"):
            return {"available": False, "error": res.get("error")}
        s = res.get("summary") or {}
        rows = list(res.get("rows") or [])
        strong = [r for r in rows if r["n"] >= STRONG_SAMPLE]
        best = strong[0] if strong else None
        losing = [r for r in rows if r["n"] >= MIN_SAMPLE and r["avg_pnl_pct"] < 0]
        # 悲观口径：出场监控 30s 一拍，真实成交劣于回测假设价，追加轮询滞后滑点重算一遍。
        # 放行门禁按悲观口径判（go_live_gate），乐观口径只用于和历史数字对齐。
        # 【2026-12 修复】出场口径与正向回测完全同源（exit_cfg_kwargs），唯一变量 = 滑点。
        pess: Optional[Dict[str, Any]] = None
        pess_slippage = float(slippage_pct) + float(poll_lag_slippage_pct)
        try:
            pess_cfg = StopRuleConfig(
                take_profit_pct=float(take_profit_pct),
                stop_loss_pct=float(stop_loss_pct),
                day_drop_exit_pct=float(-3.0 if day_drop_pct is None else day_drop_pct),
                day_rise_exit_pct=float(6.0 if day_rise_pct is None else day_rise_pct),
                max_hold_days=int(max_hold_days),
                slippage_pct=pess_slippage,
                **exit_cfg_kwargs,
            )
            pres = run_stop_rule_backtest(con, cfg=pess_cfg, pool=pool, lookback_days=lookback_days)
            if pres.get("available"):
                _p_avg = _f((pres.get("summary") or {}).get("avg_pnl_pct"), 0.0)
                pess = {
                    "summary": pres.get("summary") or {},
                    "poll_lag_slippage_pct": float(poll_lag_slippage_pct),
                    "slippage_pct": pess_slippage,
                    # 【2026-12】悲观口径的逐笔净收益样本（CI/门禁用它算真实方差，勿再用聚合均值近似）
                    "trade_pcts": _collect_trade_pcts(pres.get("trades") or []),
                    # 【2026-12-01 U4/U9】口径校准明细 + 压力口径解析近似（只警示，不参与放行判定）
                    "calibration": {
                        "fee_buffer_pct": PESSIMISTIC_FEE_BUFFER_PCT,
                        "gap_trigger_rate": GAP_TRIGGER_RATE,
                        "gap_p50_pct": GAP_P50_PCT,
                        "gap_p90_pct": GAP_P90_PCT,
                        "extra_round_trip_pct": round(PESSIMISTIC_EXTRA_RT_PCT, 3),
                        "stress_round_trip_pct": round(PESSIMISTIC_STRESS_RT_PCT, 3),
                        "source": "EXP_U9 2026-12-01 n=35 legacy stops",
                    },
                    "stress_avg_pnl_pct": round(
                        _p_avg - (PESSIMISTIC_STRESS_RT_PCT - PESSIMISTIC_EXTRA_RT_PCT), 2
                    ),
                }
        except Exception as e:  # noqa: BLE001
            _log.warning("[诚实报告] 悲观口径回测失败（已跳过）: %s", e)
        return {
            "available": True,
            "rows": rows,
            "summary": s,
            "best": best,
            "losing": losing,
            "pessimistic": pess,
            # 【2026-12】乐观口径逐笔净收益（与 pessimistic.trade_pcts 同构），
            # go_live_gate 的 CI 用真实逐笔方差，而不是「按战法均值重复 n 次」的假样本。
            "trade_pcts": _collect_trade_pcts(res.get("trades") or []),
            "pending_count": int(res.get("pending_count") or 0),
            "config": {
                "take_profit_pct": take_profit_pct,
                "stop_loss_pct": stop_loss_pct,
                "day_drop_exit_pct": (-3.0 if day_drop_pct is None else day_drop_pct),
                "day_rise_exit_pct": (6.0 if day_rise_pct is None else day_rise_pct),
                "max_hold_days": max_hold_days,
                "slippage_pct": slippage_pct,
                "exit_mode": _exit_mode,
                "atr_period": _atr_period,
                "atr_k_stop": _atr_k_stop,
                "stop_cap_pct": _stop_cap_ratio * 100.0,
                "leg1_r": _leg1_r,
                "leg2_r": _leg2_r,
                "trail_k_atr": _trail_k_atr,
                "time_stop_days": _time_stop_days,
                "pool": pool or "全池",
            },
        }
    except Exception as e:  # noqa: BLE001
        _log.warning("[诚实报告] 构建失败: %s", e, exc_info=True)
        return {"available": False, "error": str(e)[:300]}


def format_honest_report(rep: Dict[str, Any]) -> str:
    """生成企微 markdown（诚实版）。"""
    try:
        from core.notification.core import _esc
    except Exception:  # noqa: BLE001
        def _esc(x: Any) -> str:
            return str(x)

    if not rep.get("available"):
        return f"## 📋 策略诚实体检\n\n> 回测不可用：{rep.get('error')}"

    cfg = rep.get("config") or {}
    s = rep.get("summary") or {}
    rows = list(rep.get("rows") or [])

    n = int(s.get("n_trades") or 0)
    wr = float(s.get("win_rate") or 0.0)
    avg = float(s.get("avg_pnl_pct") or 0.0)
    pf = s.get("profit_factor")
    pf_s = ("∞" if pf == float("inf") else ("%.2f" % pf)) if pf is not None else "—"

    lines: List[str] = ["## 📋 策略诚实体检（按真实交易规则重算）"]
    lines.append("")
    _hold_cfg = int(cfg.get("max_hold_days") or 0)
    _hold_txt = f"最多持有{_hold_cfg}日 / " if _hold_cfg > 0 else "到期强平已关闭（持有不限，仅按原规则卖出） / "
    _dd = float(cfg.get("day_drop_exit_pct") or 0.0)
    _dr = float(cfg.get("day_rise_exit_pct") or 0.0)
    if _dd < 0 or _dr > 0:
        _day_txt = f"当日跌幅{_dd}%离场 / 当日涨幅+{_dr}%离场 / "
    else:
        # 当日两条线未启用时（shadow 只记录不执行）必须说清楚：
        # 报告写着「-3% 离场」而引擎其实不执行，是最典型的自欺。
        _day_txt = "当日涨跌线：影子模式（仅记录不执行） / "
    _exit_mode = str(cfg.get("exit_mode") or "legacy").strip().lower()
    if _exit_mode == "atr":
        # 【2026-11-27】ATR 阶梯口径必须显式写进报告头：
        # 读者只有看到「宽度由波动决定 + 分批 + 保本 + 时间止损」，
        # 才能把这份报告的数字和旧 -3%/+6% 的报告区分开（口径不同不可横比）。
        _rule_txt = (
            f"ATR{int(cfg.get('atr_period') or 14)}止损"
            f"（{float(cfg.get('atr_k_stop') or 1.2):.1f}×ATR，上限{float(cfg.get('stop_cap_pct') or 4.5):.1f}%）"
            f" / 分批 +{float(cfg.get('leg1_r') or 0.8):.1f}R→+{float(cfg.get('leg2_r') or 1.5):.1f}R"
            f"（各自卖 1/3，首腿后保本）/ 余仓 {float(cfg.get('trail_k_atr') or 1.5):.1f}×ATR 移动止盈"
            f" / T+{int(cfg.get('time_stop_days') or 3)} 时间止损 / "
        )
    else:
        _rule_txt = f"+{cfg.get('take_profit_pct')}%止盈 / {cfg.get('stop_loss_pct')}%止损 / "
    lines.append(
        f"> 规则：{_rule_txt}"
        f"{_day_txt}"
        f"{_hold_txt}滑点{cfg.get('slippage_pct')}% / "
        f"次日开盘买入 / 全部费用已扣（净口径）"
    )
    lines.append(
        f"> 范围：{cfg.get('pool')} | 可评估回合 **{n}** 个（建仓→清仓；加仓/分批不重复计数）"
        f" | 未成熟待观察 {int(rep.get('pending_count') or 0)} 条"
    )
    lines.append("")

    gate = rep.get("gate")
    if gate:
        _g_ok = bool(gate.get("allowed"))
        lines.append(f"{'🟢' if _g_ok else '🔴'} **实盘放行门禁：{'已放行' if _g_ok else '未放行'}**")
        if not _g_ok:
            for _gr in [str(x) for x in (gate.get("reasons") or []) if str(x)][:3]:
                lines.append(f"　· {_gr}")
        lines.append("")

    if n == 0:
        lines.append("暂无可评估成交（信号刚产生或样本不足），继续积累。")
        lines.append("")
        lines.append("> 这是保护性提示：样本不足时，任何「哪个战法好」的结论都是噪声。")
        return "\n".join(lines)

    # 全局结论
    verdict = "可继续观察" if avg > 0 else "当前为负期望，需谨慎"
    icon = "✅" if avg > 0 else "⚠️"
    lines.append(f"{icon} **整体期望值：{avg:+.2f}% / 回合**（{verdict}）")
    lines.append(
        f"　胜率 {wr:.1f}% | 盈利因子 {pf_s} | "
        f"累计净盈亏 ¥{float(s.get('total_pnl_amt') or 0.0):,.0f}（按每笔10万名义本金折算）"
    )
    pess = rep.get("pessimistic") or {}
    _p_sum = pess.get("summary") or {}
    if _p_sum:
        _p_pf = _p_sum.get("profit_factor")
        _p_pf_s = ("∞" if _p_pf == float("inf") else ("%.2f" % _p_pf)) if _p_pf is not None else "—"
        _cal = pess.get("calibration") or {}
        if _cal:
            lines.append(
                f"　悲观口径（gap 校准：费用缓冲 {float(_cal.get('fee_buffer_pct') or 0.0):.2f}% + 跳空 "
                f"{float(_cal.get('gap_p50_pct') or 0.0):.2f}%×触发率 {float(_cal.get('gap_trigger_rate') or 0.0):.2f}"
                f" ≈ +{float(_cal.get('extra_round_trip_pct') or 0.0):.2f}% 往返）："
                f"期望 {float(_p_sum.get('avg_pnl_pct') or 0.0):+.2f}% / 回合 | 盈利因子 {_p_pf_s}"
                f"（放行门禁按此口径判定）"
            )
            if pess.get("stress_avg_pnl_pct") is not None:
                lines.append(
                    f"　压力口径（gap p90 {float(_cal.get('gap_p90_pct') or 0.0):.2f}% 解析近似"
                    f" ≈ +{float(_cal.get('stress_round_trip_pct') or 0.0):.2f}% 往返）："
                    f"期望 {float(pess.get('stress_avg_pnl_pct') or 0.0):+.2f}% / 回合"
                    f"（仅警示，不参与放行判定）"
                )
        else:
            # 旧报告兼容：无校准明细时退回历史文案
            lines.append(
                f"　悲观口径（+{float(pess.get('poll_lag_slippage_pct') or 0.0):.1f}% 轮询滞后滑点）："
                f"期望 {float(_p_sum.get('avg_pnl_pct') or 0.0):+.2f}% / 回合 | 盈利因子 {_p_pf_s}"
                f"（放行门禁按此口径判定）"
            )
    lines.append("")
    lines.append(
        "　判读：期望>0 才有长期赚钱可能；盈利因子 >1.5 健康、>2 优秀；<1 意味着每笔平均亏。"
    )
    lines.append("")

    # 最优战法
    best = rep.get("best")
    if best:
        lines.append(f"🏆 **样本充足且期望为正的最优战法：{best.get('strategy_id')}**")
        lines.append(
            "　期望 {e:+.2f}%/笔 | 胜率 {w:.1f}% | 止盈率 {t:.0f}% | 止损率 {s:.0f}% | 样本 {n} 笔 | 盈利因子 {pf}".format(
                e=float(best.get("avg_pnl_pct") or 0.0), w=float(best.get("win_rate") or 0.0),
                t=float(best.get("take_rate") or 0.0), s=float(best.get("stop_rate") or 0.0),
                n=int(best.get("n") or 0),
                pf=("∞" if best.get("profit_factor") == float("inf") else "%.2f" % (best.get("profit_factor") or 0)),
            )
        )
        lines.append("")
    else:
        mx = max([int(r.get("n") or 0) for r in rows], default=0)
        lines.append(
            f"⏳ **暂不评选最优战法**：最高样本仅 {mx} 笔，需满 {STRONG_SAMPLE} 笔才有统计意义。"
        )
        lines.append("")

    # 明细
    lines.append("| 战法 | 笔数 | 胜率 | 期望/笔 | 止盈率 | 止损率 | 当日跌幅 | 当日涨幅 | 均持仓 | 盈利因子 | 评价 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in rows[:12]:
        p = r.get("profit_factor")
        pfs = ("∞" if p == float("inf") else ("%.2f" % p)) if p is not None else "—"
        lines.append(
            "| {sid} | {n} | {w:.1f}% | {e:+.2f}% | {t:.0f}% | {s:.0f}% | {dr:.0f}% | {rr:.0f}% | {d:.1f} | {pf} | {lab} |".format(
                sid=_esc(str(r.get("strategy_id") or "")),
                n=int(r.get("n") or 0),
                w=float(r.get("win_rate") or 0.0),
                e=float(r.get("avg_pnl_pct") or 0.0),
                t=float(r.get("take_rate") or 0.0),
                s=float(r.get("stop_rate") or 0.0),
                dr=float(r.get("day_drop_rate") or 0.0),
                rr=float(r.get("day_rise_rate") or 0.0),
                d=float(r.get("avg_hold_days") or 0.0),
                pf=pfs,
                lab=_esc(str(r.get("sample_label") or "")),
            )
        )
    if len(rows) > 12:
        lines.append(f"> 另有 {len(rows) - 12} 个战法未展示。")

    # 亏损战法（诚实披露）
    losing = list(rep.get("losing") or [])
    if losing:
        losing.sort(key=lambda r: r.get("avg_pnl_pct") or 0.0)
        names = "、".join(
            f"{r.get('strategy_id')}({float(r.get('avg_pnl_pct') or 0.0):+.1f}%)" for r in losing[:6]
        )
        lines.append("")
        lines.append(f"🚫 **样本充足但期望为负的战法（{len(losing)} 个）**：{names}")
        lines.append("　→ 这些在当前规则下是净亏的，不要指望靠它们翻身；可考虑降低权重或暂时停用。")

    weak = [r for r in rows if r["n"] < MIN_SAMPLE]
    if weak:
        lines.append("")
        lines.append(f"ℹ️ **{len(weak)}** 个战法样本不足 {MIN_SAMPLE} 笔，结论不成立，暂不评价。")

    lines.append("")
    lines.append("> 本报告只做统计、不下单、不改任何交易参数；模拟验证，不构成投资建议。")
    lines.append("> 亏损就是亏损，报告不做美化 —— 这是它存在的唯一意义。")
    return "\n".join(lines)


def notify_honest_report(
    con: Any = None,
    *,
    force: bool = False,
    pool: Optional[str] = None,
) -> bool:
    """生成并推送诚实体检报告。"""
    try:
        from core.config_manager import get_notification_config

        ncfg = get_notification_config()
        if not ncfg.get("enabled"):
            return False
        url = str(ncfg.get("wechat_webhook_url") or "").strip()
        if not url:
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                return False
        except Exception:  # noqa: BLE001
            pass

        if con is None:
            from data.db_core import get_read_conn

            with get_read_conn(read_only=True) as c:
                rep = build_honest_report(c, pool=pool)
        else:
            rep = build_honest_report(con, pool=pool)

        if not rep.get("available"):
            _log.warning("[诚实报告] 不可用: %s", rep.get("error"))
            return False
        body = format_honest_report(rep)
        from core.notification.gateway import get_wechat_gateway

        get_wechat_gateway(url).push_markdown_async(body)
        _log.info("[诚实报告] 已推送（成交 %d 笔）", int((rep.get("summary") or {}).get("n_trades") or 0))
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("[诚实报告] 推送异常（已吞）: %s", e)
        return False


def _self_test() -> None:
    """报告格式与口径自检（不碰 DuckDB）。"""
    fake = {
        "available": True,
        "rows": [
            {"strategy_id": "P5-13", "n": 65, "win_rate": 65.7, "avg_pnl_pct": 3.21,
             "take_rate": 60.0, "stop_rate": 25.7, "avg_hold_days": 3.2,
             "profit_factor": 2.4, "sample_ok": True, "sample_label": "样本充足"},
            {"strategy_id": "P5-07", "n": 80, "win_rate": 33.3, "avg_pnl_pct": -5.1,
             "take_rate": 20.0, "stop_rate": 70.0, "avg_hold_days": 2.1,
             "profit_factor": 0.55, "sample_ok": True, "sample_label": "样本充足"},
            {"strategy_id": "P5-19", "n": 4, "win_rate": 75.0, "avg_pnl_pct": 2.0,
             "take_rate": 50.0, "stop_rate": 25.0, "avg_hold_days": 3.0,
             "profit_factor": 3.0, "sample_ok": False, "sample_label": "样本不足"},
        ],
        "summary": {"n_trades": 99, "win_rate": 45.5, "avg_pnl_pct": -1.2,
                    "profit_factor": 0.88, "total_pnl_amt": -12000.0},
        "best": {"strategy_id": "P5-13", "n": 65, "win_rate": 65.7, "avg_pnl_pct": 3.21,
                 "take_rate": 60.0, "stop_rate": 25.7, "avg_hold_days": 3.2,
                 "profit_factor": 2.4, "sample_ok": True, "sample_label": "样本充足"},
        "losing": [{"strategy_id": "P5-07", "n": 80, "win_rate": 33.3, "avg_pnl_pct": -5.1,
                    "take_rate": 20.0, "stop_rate": 70.0, "avg_hold_days": 2.1,
                    "profit_factor": 0.55, "sample_ok": True, "sample_label": "样本充足"}],
        "pending_count": 12,
        "pessimistic": {"summary": {"n_trades": 99, "win_rate": 40.4, "avg_pnl_pct": -1.62,
                                    "profit_factor": 0.84, "total_pnl_amt": -16000.0},
                        "poll_lag_slippage_pct": 0.5, "slippage_pct": 0.6},
        "gate": {"allowed": False, "checked_at": "2026-11-17 18:30:00",
                 "reasons": ["期望值为负：-1.62%/笔（悲观口径），数学上必亏",
                             "盈利因子 0.84 < 1.2（总亏损大于总盈利）"]},
        "config": {"take_profit_pct": 6.0, "stop_loss_pct": -3.0,
                   "day_drop_exit_pct": -3.0, "day_rise_exit_pct": 6.0,
                   "max_hold_days": 10,
                   "slippage_pct": 0.1, "pool": "全池"},
    }
    body = format_honest_report(fake)
    # 整体期望为负 → 必须出现警示，不能美化
    assert "⚠️" in body, body
    assert "诚实" in body
    assert "P5-13" in body and "P5-07" in body
    # 亏损战法必须被点名披露
    assert "🚫" in body, "必须披露净亏战法"
    assert "P5-07" in body.split("🚫")[-1], "亏损战法必须在披露段"
    # 样本不足的战法不参与最优评选
    assert "样本不足" in body
    # 口径说明必须出现
    assert "滑点" in body and "次日开盘买入" in body
    # 门禁结论必须嵌入报告（「不许上实盘」每天由机器复述一遍）
    assert "实盘放行门禁" in body and "未放行" in body
    # 悲观口径必须展示（放行门禁按它判定）
    assert "悲观口径" in body and "-1.62%" in body
    print("[honest_report] self-test OK | 期望为负时正确告警 + 亏损战法被披露 + 门禁/悲观口径已嵌入")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "MIN_SAMPLE",
    "STRONG_SAMPLE",
    "build_honest_report",
    "format_honest_report",
    "notify_honest_report",
]
