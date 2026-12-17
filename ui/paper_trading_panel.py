# -*- coding: utf-8 -*-
"""
ui/paper_trading_panel.py — 模拟盘只读面板（Streamlit）

【设计约束】
  · 唯一数据源 = core.paper_trading.reporting.build_snapshot()（只读 DuckDB）。
  · 不写库、不下单、不触发回填、不改任何实盘策略或权重。
  · 面板内任何异常都不得冒泡到五池扫描主流程（全部 try/except 包裹）。
  · 口径冻结：收益率一律「净」（含佣金 + 印花税 + 过户费）。

【展示结构（对标实盘券商 App）】
  ① 账户总览卡：总资产 / 现金 / 市值 / 持仓盈亏 / 今日盈亏 / 累计费用 / 实验进度
  ② 当前持仓表：含距止损、距止盈、仓位占比
  ③ 已平仓明细表：净收益、持有天数、出场原因
  ④ 战法排行榜：100 天实验的核心产出（样本重叠提示）
  ⑤ 日净值表 + 净值曲线
  ⑥ 费用汇总
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List

import pandas as pd
import streamlit as st

logger = logging.getLogger(__name__)

_POOL_CN = {"p3": "P3 盘中", "p4": "P4 尾盘", "p5": "P5 盘后"}
# 【2026-11-17 用户调整】止盈文案 8% → +6%，并新增「当日涨幅 +6%」离场标签。
#   系统止盈口径已调整为 +6%（与回测、推送、止损 -3% 同源），
#   此处显示文案必须与执行口径一致，否则会误导看模拟盘面板的用户。
_EXIT_CN = {
    "STOP_LOSS": "止损（ATR宽度/legacy -3%）",
    "TAKE_PROFIT": "止盈 +6%",
    # ---- ATR 阶梯 v3 的腿级出场码（engine decision.reason_code 原样落库）----
    "TAKE_PROFIT_LEG1": "第一腿 +0.8R",
    "TAKE_PROFIT_LEG2": "第二腿 +1.5R",
    "BREAKEVEN_STOP": "保本出场（含费成本线）",
    "TRAIL_STOP": "ATR 移动止盈",
    "TIME_STOP": "时间止损 T+3",
    "BREAKER_EXIT": "盘中熔断全清",
    "DAY_DROP": "当日跌幅 -3%",
    "DAY_RISE": "当日涨幅 +6%",
    "MA20_BREAK": "破20日线",
    "MA10_LATE_BREAK": "破10日线(14:55未收回)",
    "TIMEOUT": "到期强平",
    "END_OF_EXPERIMENT": "实验结束",
}
_STATUS_CN = {"RUNNING": "运行中", "PAUSED": "已暂停", "COHORT_CLOSED": "100 日实验已封板"}


def _f(v: Any, digits: int = 2, suffix: str = "") -> str:
    if v is None:
        return "—"
    try:
        return ("%." + str(digits) + "f") % float(v) + suffix
    except (TypeError, ValueError):
        return "—"


def _money(v: Any) -> str:
    if v is None:
        return "—"
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return "—"
    return f"{fv:+,.2f}"


def _pool_cn(p: Any) -> str:
    return _POOL_CN.get(str(p or "").strip().lower(), str(p or "—"))


# 【V29.3 修复】原先把 @st.cache_data 定义在函数体内，每次 rerun 都会生成一个新的
# 缓存函数对象 → Streamlit 认为缓存 key 变了 → 缓存永远不命中，ttl=10 形同虚设，
# 且 _cached_snapshot.clear() 会作用在「临时对象」上，刷新按钮实际无效。
# 改为模块级缓存函数；强制刷新靠 cache_salt 变化绕过旧 key（旧条目由 ttl 淘汰）。
@st.cache_data(ttl=10, show_spinner=False)
def _cached_snapshot(cache_salt: float, force_quotes: bool):
    """只读快照缓存。cache_salt 由刷新按钮递增，用于强制绕过旧缓存条目。"""
    from core.paper_trading.reporting import build_snapshot

    quotes = None
    if force_quotes:
        try:
            from core.paper_trading.engine import _fetch_quotes_for_positions

            quotes = _fetch_quotes_for_positions()
        except Exception as e:  # noqa: BLE001
            logger.debug("[paper-panel] 拉取持仓实时报价失败: %s", e)
    return build_snapshot(quotes=quotes)


def _clear_snapshot_cache() -> None:
    """清空快照缓存（st.cache_data 全局 .clear()，模块级函数才可靠）。"""
    try:
        _cached_snapshot.clear()
    except Exception as e:  # noqa: BLE001
        logger.debug("[paper-panel] 清理快照缓存失败（忽略）: %s", e)


def _card_html(title: str, value: str, color: str = "#1e293b", sub: str = "") -> str:
    sub_html = (
        f'<div style="font-size:.75em;opacity:.85;margin-top:2px;">{sub}</div>' if sub else ""
    )
    return (
        '<div style="border-radius:8px;padding:10px 12px;color:#fff;text-align:center;'
        'box-shadow:0 4px 6px -1px rgba(0,0,0,.1);min-height:82px;'
        'display:flex;flex-direction:column;justify-content:center;background:%s;">'
        '<div style="font-size:.85em;opacity:.9;font-weight:600;">%s</div>'
        '<div style="font-size:1.3em;font-weight:700;margin-top:4px;">%s</div>%s</div>'
        % (color, title, value, sub_html)
    )


def render_status_banner(snap: Dict[str, Any]) -> None:
    """顶部开关 / 实验状态提示。"""
    cfg = snap.get("config")
    enabled = bool(snap.get("enabled"))
    acct = snap.get("account") or {}
    status = _STATUS_CN.get(str(acct.get("status") or "RUNNING"), str(acct.get("status") or ""))
    prog = snap.get("progress") or {}
    day = int(prog.get("day_index") or 0)
    total = int(prog.get("cohort_days") or 100)
    if not enabled:
        st.info(
            "ℹ️ 模拟盘当前为**关闭**状态。开启方式：把 `config.yaml` 的 "
            "`paper_trading.enabled` 置为 `true`，并重启守护进程。"
        )
        return
    if not acct:
        st.info(
            "ℹ️ 模拟盘已开启，但尚未建立账户（守护进程 08:40 的「模拟盘初始化」任务尚未跑过，"
            "或首次 P3 / P4 正式信号还没出现）。下方各表均为空态，属正常。"
        )
        return
    st.success(
        f"🟢 模拟盘运行中 · 状态：{status} · 实验进度：**第 {day} / {total} 个交易日**"
        + ("（已封板，停止新开仓）" if prog.get("closed") else "")
    )


def render_account_cards(snap: Dict[str, Any]) -> None:
    """① 账户总览：7 个指标卡。"""
    acct = snap.get("account")
    if not acct:
        st.caption("尚未建立模拟账户（首次买入后自动创建）。")
        return
    fee = snap.get("fee_summary") or {}
    prog = snap.get("progress") or {}
    day = int(prog.get("day_index") or 0)
    total = int(prog.get("cohort_days") or 100)
    pnl = float(acct.get("total_pnl") or 0.0)
    day_pnl = float(acct.get("day_pnl") or 0.0)
    c = st.columns(7)
    c[0].markdown(_card_html("总资产", _money(acct.get("total_asset")), "#1e293b"), unsafe_allow_html=True)
    c[1].markdown(_card_html("可用现金", _f(acct.get("cash")), "#334155"), unsafe_allow_html=True)
    c[2].markdown(_card_html("持仓市值", _f(acct.get("market_value")), "#334155"), unsafe_allow_html=True)
    c[3].markdown(
        _card_html(
            "持仓盈亏",
            _money(acct.get("unrealized_pnl")),
            "#dc2626" if float(acct.get("unrealized_pnl") or 0.0) < 0 else "#16a34a",
        ),
        unsafe_allow_html=True,
    )
    c[4].markdown(
        _card_html("今日盈亏", _money(day_pnl), "#dc2626" if day_pnl < 0 else "#16a34a"),
        unsafe_allow_html=True,
    )
    c[5].markdown(_card_html("累计费用", _f(fee.get("total")), "#b45309"), unsafe_allow_html=True)
    c[6].markdown(
        _card_html(
            "实验进度",
            f"{day} / {total}",
            "#0f766e",
            f"{_f(prog.get('pct'), 1, '%')} · 持仓 {int(acct.get('position_count') or 0)} 只",
        ),
        unsafe_allow_html=True,
    )


def render_positions_table(snap: Dict[str, Any]) -> None:
    """② 当前持仓表。"""
    rows: List[Dict[str, Any]] = snap.get("positions") or []
    st.markdown("#### 📦 当前持仓")
    if not rows:
        st.caption("当前无持仓。P3/P4 出现正式信号且现金充足时会自动买入。")
        return
    df = pd.DataFrame(
        [
            {
                "代码": r["code"],
                "名称": r["name"],
                "来源池": _pool_cn(r["pool"]),
                "触发战法": r["strategy_names"] or r["strategy_ids"] or "—",
                "买入日期": r["buy_date"],
                "买入时间": r["buy_time"],
                "买入价": float(r["buy_price"]),
                "现价": float(r["price"]),
                "股数": int(r["shares"]),
                "净成本": round(float(r["net_cost"]), 2),
                "市值": round(float(r["market_value"]), 2),
                "浮动盈亏": round(float(r["unrealized_pnl"]), 2),
                "浮动收益率%": round(float(r["unrealized_pnl_pct"]) * 100.0, 2),
                "仓位占比%": round(float(r["weight_pct"]), 2),
                "止损价": round(float(r["stop_loss_price"]), 2),
                "止盈价": round(float(r["take_profit_price"]), 2),
                "距止损%": round(float(r["dist_to_stop_pct"]), 2),
                "距止盈%": round(float(r["dist_to_take_pct"]), 2),
                "持有天数": int(r["holding_days"]),
            }
            for r in rows
        ]
    )
    # ATR 阶梯仓位没有「固定止盈价」：take_profit_price 只镜像第一腿价（+0.8R），
    # 真正的分批价在 leg1_price / leg2_price。混在两列里必须说明，否则读者会
    # 把「止盈价」当成 legacy 的 +6% 单点止盈，误判出场计划。
    st.caption(
        "ATR 阶梯仓位：止损价 = 入场价 − max(1.2×ATR14, 结构位)（宽度上限 4.5%）；"
        "「止盈价」仅镜像第一腿 +0.8R 价，实际分批为 +0.8R 卖 1/3 → +1.5R 再卖 1/3 → 余仓 ATR 移动止盈。"
        "legacy 仓位为 −3% 止损 / +6% 止盈。"
    )
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        alt="模拟盘当前持仓明细，含买入价、现价、浮动盈亏与距止损止盈距离",
        column_config={
            "买入价": st.column_config.NumberColumn("买入价", format="%.2f"),
            "现价": st.column_config.NumberColumn("现价", format="%.2f"),
            "净成本": st.column_config.NumberColumn("净成本", format="%.2f"),
            "市值": st.column_config.NumberColumn("市值", format="%.2f"),
            "浮动盈亏": st.column_config.NumberColumn("浮动盈亏", format="%+.2f"),
            "浮动收益率%": st.column_config.NumberColumn("浮动收益率", format="%+.2f%%"),
            "仓位占比%": st.column_config.NumberColumn("仓位占比", format="%.2f%%"),
            "止损价": st.column_config.NumberColumn("止损价", format="%.2f"),
            "止盈价": st.column_config.NumberColumn("止盈价", format="%.2f"),
            "距止损%": st.column_config.NumberColumn("距止损", format="%+.2f%%"),
            "距止盈%": st.column_config.NumberColumn("距止盈", format="%+.2f%%"),
        },
    )


def render_trades_table(snap: Dict[str, Any]) -> None:
    """③ 已平仓明细表。"""
    rows: List[Dict[str, Any]] = snap.get("trades") or []
    st.markdown("#### 🧾 已平仓记录")
    if not rows:
        st.caption(
            "尚无平仓记录。持仓触发 ATR 阶梯（硬止损 / 分批止盈 / 移动止盈 / 时间止损 / 破均线）"
            "或 legacy −3%止损 / +6%止盈 / 当日涨跌线离场后自动记录。"
        )
        return
    df = pd.DataFrame(
        [
            {
                "平仓日期": r["trade_date"],
                "代码": r["code"],
                "名称": r["name"],
                "来源池": _pool_cn(r["pool"]),
                "战法": r["strategy_names"] or r["strategy_ids"] or "—",
                "买入价": round(float(r["buy_price"]), 2),
                "卖出价": round(float(r["sell_price"]), 2),
                "持有天数": int(r["holding_days"]),
                "费用合计": round(float(r["total_fee"]), 2),
                "净收益": round(float(r["pnl"]), 2),
                "净收益率%": round(float(r["pnl_pct"]) * 100.0, 2),
                "出场原因": _EXIT_CN.get(str(r["exit_reason"]), str(r["exit_reason"] or "—")),
            }
            for r in rows
        ]
    )
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        alt="模拟盘已平仓交易明细，含净收益与出场原因",
        column_config={
            "买入价": st.column_config.NumberColumn("买入价", format="%.2f"),
            "卖出价": st.column_config.NumberColumn("卖出价", format="%.2f"),
            "费用合计": st.column_config.NumberColumn("费用合计", format="%.2f"),
            "净收益": st.column_config.NumberColumn("净收益", format="%+.2f"),
            "净收益率%": st.column_config.NumberColumn("净收益率", format="%+.2f%%"),
        },
    )


def render_leaderboard(snap: Dict[str, Any]) -> None:
    """④ 战法排行榜（100 天实验核心产出）。"""
    rows: List[Dict[str, Any]] = snap.get("leaderboard") or []
    st.markdown("#### 🏆 战法排行榜（按净收益率）")
    st.caption(
        "口径：收益率为**净收益**（已扣佣金 / 印花税 / 过户费）；胜率 = 净收益 > 0 的平仓占比。"
        "一个信号可能同时命中多个原子战法，因此**各战法样本相互重叠，累计盈亏不可相加**。"
        "样本 < 20 笔标记「样本不足」（≥60 笔才标「样本充足」），不作可信排名。"
        "注：本表按 SELL 流水行统计，ATR 分批仓位的一条腿会单独成行（精确的「按仓位聚合」"
        "与 Wilson 置信区间见每日企微推送的「战法归因报告」，以那份为准）。"
    )
    if not rows:
        st.caption("尚无已平仓样本，排行榜暂无数据。")
        return
    df = pd.DataFrame(
        [
            {
                "战法ID": r["strategy_id"],
                "战法名称": r["strategy_names"],
                "归属池": _pool_cn(r["pool"]),
                "信号数": int(r["signal_count"]),
                "已平仓": int(r["closed_count"]),
                "胜率%": round(float(r["win_rate"]), 2),
                "平均净收益": round(float(r["avg_pnl"]), 2),
                "中位净收益": round(float(r["median_pnl"]), 2),
                "平均净收益率%": round(float(r["avg_pnl_pct"]) * 100.0, 2),
                "累计净盈亏": round(float(r["total_pnl"]), 2),
                "止损率%": round(float(r["stop_rate"]), 2),
                "止盈率%": round(float(r["take_rate"]), 2),
                "当日跌幅离场率%": round(float(r.get("day_drop_rate") or 0.0), 2),
                "当日涨幅离场率%": round(float(r.get("day_rise_rate") or 0.0), 2),
                "平均持有天数": round(float(r["avg_holding_days"]), 2),
                "样本可信度": r["sample_label"],
            }
            for r in rows
        ]
    )
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        alt="战法排行榜，按净收益率排序，含样本数与止损止盈比例",
        column_config={
            "胜率%": st.column_config.NumberColumn("胜率", format="%.2f%%"),
            "平均净收益": st.column_config.NumberColumn("平均净收益", format="%+.2f"),
            "中位净收益": st.column_config.NumberColumn("中位净收益", format="%+.2f"),
            "平均净收益率%": st.column_config.NumberColumn("平均净收益率", format="%+.2f%%"),
            "累计净盈亏": st.column_config.NumberColumn("累计净盈亏", format="%+.2f"),
            "止损率%": st.column_config.NumberColumn("止损率", format="%.2f%%"),
            "止盈率%": st.column_config.NumberColumn("止盈率", format="%.2f%%"),
            "当日跌幅离场率%": st.column_config.NumberColumn("当日跌幅离场率", format="%.2f%%"),
            "当日涨幅离场率%": st.column_config.NumberColumn("当日涨幅离场率", format="%.2f%%"),
        },
    )


def render_equity_section(snap: Dict[str, Any]) -> None:
    """⑤ 日净值表 + 净值曲线。"""
    st.markdown("#### 📈 日净值")
    rows: List[Dict[str, Any]] = snap.get("equity") or []
    if not rows:
        st.caption("尚无收盘净值记录（每个交易日 15:05 自动结算一次）。")
        return
    df = pd.DataFrame(
        [
            {
                "交易日": r["trade_date"],
                "现金": round(float(r["cash"]), 2),
                "市值": round(float(r["market_value"]), 2),
                "总资产": round(float(r["total_asset"]), 2),
                "当日盈亏": round(float(r["daily_pnl"]), 2),
                "当日收益率%": round(float(r["daily_pnl_pct"]) * 100.0, 2),
                "累计盈亏": round(float(r["cum_pnl"]), 2),
                "累计收益率%": round(float(r["cum_return"]) * 100.0, 2),
                "回撤%": round(float(r["drawdown_pct"]) * 100.0, 2),
                "持仓数": int(r["position_count"]),
                "成交笔数": int(r["trade_count"]),
                "当日费用": round(float(r["total_fee"]), 2),
            }
            for r in rows
        ]
    ).sort_values("交易日")
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        alt="模拟盘每日净值记录，含总资产、累计收益率与回撤",
        column_config={
            "现金": st.column_config.NumberColumn("现金", format="%.2f"),
            "市值": st.column_config.NumberColumn("市值", format="%.2f"),
            "总资产": st.column_config.NumberColumn("总资产", format="%.2f"),
            "当日盈亏": st.column_config.NumberColumn("当日盈亏", format="%+.2f"),
            "当日收益率%": st.column_config.NumberColumn("当日收益率", format="%+.2f%%"),
            "累计盈亏": st.column_config.NumberColumn("累计盈亏", format="%+.2f"),
            "累计收益率%": st.column_config.NumberColumn("累计收益率", format="%+.2f%%"),
            "回撤%": st.column_config.NumberColumn("回撤", format="%.2f%%"),
            "当日费用": st.column_config.NumberColumn("当日费用", format="%.2f"),
        },
    )
    chart_df = df[["交易日", "总资产"]].rename(columns={"交易日": "date", "总资产": "total_asset"})
    st.line_chart(
        chart_df,
        x="date",
        y="total_asset",
        alt="模拟盘总资产日净值曲线",
    )


def render_fee_section(snap: Dict[str, Any]) -> None:
    """⑥ 费用汇总。"""
    fee = snap.get("fee_summary") or {}
    st.markdown("#### 💰 费用汇总（A股实际口径）")
    c = st.columns(4)
    c[0].markdown(_card_html("佣金合计", _f(fee.get("commission")), "#334155"), unsafe_allow_html=True)
    c[1].markdown(_card_html("印花税合计", _f(fee.get("stamp_tax")), "#334155"), unsafe_allow_html=True)
    c[2].markdown(_card_html("过户费合计", _f(fee.get("transfer_fee")), "#334155"), unsafe_allow_html=True)
    c[3].markdown(_card_html("费用总计", _f(fee.get("total")), "#b45309"), unsafe_allow_html=True)
    st.caption(
        "口径：佣金 = max(成交额 × 佣金率, 最低 5 元)，买卖双边；印花税 = 成交额 × 0.05%，仅卖出；"
        "过户费 = 成交额 × 0.001%，买卖双边。参数可在 `config.yaml → paper_trading.fee` 调整。"
    )


def render_today_buys(snap: Dict[str, Any]) -> None:
    """🅱️ 买了什么：今日买入明细（只读 today.buys_today）。"""
    today = snap.get("today") or {}
    rows: List[Dict[str, Any]] = today.get("buys_today") or []
    st.markdown("#### 🟢 今日买入")
    if not rows:
        st.caption("今日无买入成交（可能无信号、被闸门拦截、或信号价不满足成交约束）。")
        return
    df = pd.DataFrame(
        [
            {
                "时间": str(r.get("order_ts") or "")[-8:],
                "代码": r["code"],
                "名称": r["name"],
                "来源池": _pool_cn(r.get("pool")),
                "战法": r.get("strategy_names") or "—",
                "成交价": round(float(r["exec_price"]), 2),
                "股数": int(r["shares"]),
                "成交额": round(float(r["gross_amount"]), 2),
            }
            for r in rows
        ]
    )
    st.dataframe(df, hide_index=True, width="stretch", alt="今日买入明细")


def render_today_sells(snap: Dict[str, Any]) -> None:
    """🅲 错了没：今日卖出/平仓明细（只读 today.sells_today）。"""
    today = snap.get("today") or {}
    rows: List[Dict[str, Any]] = today.get("sells_today") or []
    st.markdown("#### 🔴 今日卖出（按腿流水）")
    if not rows:
        st.caption("今日无卖出成交。")
        return
    df = pd.DataFrame(
        [
            {
                "时间": str(r.get("order_ts") or "")[-8:],
                "代码": r["code"],
                "名称": r["name"],
                "来源池": _pool_cn(r.get("pool")),
                "战法": r.get("strategy_names") or "—",
                "卖出价": round(float(r["exec_price"]), 2),
                "股数": int(r["shares"]),
                "净盈亏": round(float(r["pnl"]), 2),
                "净收益率%": round(float(r["pnl_pct"]) * 100.0, 2),
                "持有天数": int(r["holding_days"]),
                "出场原因": _EXIT_CN.get(str(r["exit_reason"]), str(r["exit_reason"] or "—")),
            }
            for r in rows
        ]
    )
    st.dataframe(
        df,
        hide_index=True,
        width="stretch",
        alt="今日卖出明细",
        column_config={
            "卖出价": st.column_config.NumberColumn("卖出价", format="%.2f"),
            "净盈亏": st.column_config.NumberColumn("净盈亏", format="%+.2f"),
            "净收益率%": st.column_config.NumberColumn("净收益率", format="%+.2f%%"),
        },
    )


def render_today_decision(snap: Dict[str, Any]) -> None:
    """🅰️ 今日该不该买（第一屏）：闸门状态 + 今日信号/订单/拦截原因 + 待执行队列。

    全部来自 snapshot.today（reporting._build_today 只读汇总）。缺字段一律按空/未知展示，
    绝不因为某张状态文件缺失把页面打红。
    """
    today = snap.get("today") or {}
    gates = today.get("gates") or {}
    st.markdown(f"#### 🅰️ 今日该不该买 · {today.get('date') or '—'}")

    # ---- 一句话结论（保守口径：任何硬闸门触发都提示别开新仓）----
    notes: List[str] = []
    gl = gates.get("go_live") or {}
    ps = gates.get("project_stop") or {}
    ss = gates.get("strategy_stop") or {}
    h1 = gates.get("h1_sentiment") or {}
    br = gates.get("intraday_breaker") or {}
    mc = gates.get("master_control") or {}

    if gl.get("allowed"):
        notes.append("✅ 实盘门禁已放行（仍仅模拟盘，不接券商）")
    else:
        notes.append("🔒 实盘门禁未放行：只跑模拟盘（go_live_gate allowed=false）")
    if ps.get("tuition_triggered"):
        notes.append(f"⛔ 学费上限已触发（回撤 {_f(ps.get('current_mdd_pct'), 2, '%')} ≥ {_f(ps.get('tuition_mdd_pct'), 1, '%')}）：项目应归档")
    if ss.get("active"):
        notes.append(f"⛔ 止血阀已触发（{ss.get('reason') or '—'}）：暂停新开仓")
    try:
        score = float(h1.get("score")) if h1.get("score") is not None else None
    except (TypeError, ValueError):
        score = None
    if score is not None:
        if score <= 35:
            notes.append(f"⛔ 情绪冰点（H1 score={score:g} ≤35）：全池禁新开仓")
        elif score <= 45:
            notes.append(f"⚠️ 情绪偏冷（H1 score={score:g} ≤45）：仅 P5 禁入队")
        else:
            notes.append(f"🟢 情绪温度 {score:g}（{h1.get('state') or '—'}）")
    if br.get("full_exit_done"):
        notes.append("⛔ 盘中熔断已全清单（full_exit_done=true）")
    elif br.get("pending_next_day"):
        notes.append("⚠️ 盘中熔断待次日处理（pending_next_day=true）")
    if mc.get("maintenance_mode"):
        notes.append("🛠 维护模式开启中：后台暂停写库/扫描")
    if mc.get("auto_cruise") is False:
        notes.append("⏸ 全自动巡航总闸已关闭")

    verdict_color = "#b91c1c" if any(n.startswith("⛔") for n in notes) else ("#b45309" if any(n.startswith("⚠️") for n in notes) else "#15803d")
    st.markdown(
        f'<div style="background:{verdict_color};color:#fff;border-radius:8px;padding:10px 14px;font-size:.95em;">'
        + " ｜ ".join(notes[:6]) + "</div>",
        unsafe_allow_html=True,
    )

    # ---- 闸门小卡片 ----
    gcols = st.columns(4)
    gcols[0].markdown(
        _card_html(
            "实盘门禁", "放行" if gl.get("allowed") else "未放行",
            "#15803d" if gl.get("allowed") else "#475569",
            f"n={gl.get('n_trades')} 悲观期望 {_f(gl.get('avg_pnl_pct'), 2, '%')} · PF {gl.get('pf')}",
        ),
        unsafe_allow_html=True,
    )
    gcols[1].markdown(
        _card_html(
            "学费回撤", _f(ps.get("current_mdd_pct"), 2, "%"), "#475569",
            f"上限 {_f(ps.get('tuition_mdd_pct'), 1, '%')} · 判卷日 {ps.get('reversal_review_date') or '—'}",
        ),
        unsafe_allow_html=True,
    )
    gcols[2].markdown(
        _card_html(
            "止血阀", "触发" if ss.get("active") else "未触发",
            "#b91c1c" if ss.get("active") else "#15803d",
            f"60窗均值 {ss.get('window60_mean_pct')}% · PF {ss.get('window60_pf')}",
        ),
        unsafe_allow_html=True,
    )
    gcols[3].markdown(
        _card_html(
            "盘中熔断", "已全清" if br.get("full_exit_done") else "未触发",
            "#b91c1c" if br.get("full_exit_done") else "#475569",
            f"当日 {_f(br.get('day_pct'), 2, '%')}",
        ),
        unsafe_allow_html=True,
    )

    # ---- 今日信号 / 订单 / 待执行 ----
    sig = today.get("signals_today") or {}
    by_pool = sig.get("by_pool") or {}
    ordt = today.get("orders_today") or {}
    pending = today.get("pending") or {}
    c = st.columns(4)
    pool_txt = " · ".join(f"{k}:{v}" for k, v in sorted(by_pool.items())) or "—"
    c[0].markdown(_card_html("今日信号", str(sig.get("total", 0)), "#334155", pool_txt), unsafe_allow_html=True)
    c[1].markdown(
        _card_html("今日成交", f"买 {ordt.get('BUY', 0)} / 卖 {ordt.get('SELL', 0)}", "#334155",
                   f"跳过 {ordt.get('SKIP', 0)}"),
        unsafe_allow_html=True,
    )
    c[2].markdown(
        _card_html("P5 待执行队列", f"待处理 {pending.get('PENDING', 0)}", "#334155",
                   f"已执行 {pending.get('EXECUTED', 0)} · 丢弃 {pending.get('DROPPED', 0)} · 过期 {pending.get('EXPIRED', 0)}"),
        unsafe_allow_html=True,
    )
    c[3].markdown(
        _card_html("模拟盘开关", "开" if snap.get("enabled") else "关",
                   "#15803d" if snap.get("enabled") else "#b45309",
                   f"全自动巡航 {'开' if mc.get('auto_cruise') else '关'} · 推送 {'开' if mc.get('wechat_push') else '关'}"),
        unsafe_allow_html=True,
    )

    # ---- 今日被拦下来的原因（SKIP）----
    skips = today.get("skip_reasons") or []
    st.markdown("##### 🚧 今日被拦原因（SKIP 流水）")
    if not skips:
        st.caption("今日没有被 SKIP 的买入尝试（或尚无 SKIP 记录）。")
    else:
        import pandas as pd
        st.dataframe(
            pd.DataFrame([{"原因": s["reason"], "次数": s["count"]} for s in skips]),
            hide_index=True,
            width="stretch",
            alt="今日被拦截的买入尝试按原因分组统计",
        )


def render_paper_trading_panel() -> None:
    """面板入口：三屏（今日该不该买 / 买了什么 / 错了没），全程异常隔离。"""
    try:
        # 强制刷新开关放最前面：本次 rerun 就能拉实时报价，不再等到下一次交互
        force = st.button("♻️ 刷新实时报价", width="content")
        if force:
            _clear_snapshot_cache()
            st.session_state["paper_force_quotes"] = not bool(
                st.session_state.get("paper_force_quotes", False)
            )
        force_quotes = bool(st.session_state.get("paper_force_quotes", False))
        salt = float(st.session_state.get("paper_cache_salt", 0.0))
        snap = _cached_snapshot(salt, force_quotes)
        if not snap or not snap.get("available"):
            st.warning(
                "⚠️ 模拟盘数据读取异常：%s"
                % (str((snap or {}).get("error", "未知错误"))[:200])
            )
            return
        render_status_banner(snap)
        st.divider()
        tab_today, tab_bought, tab_result = st.tabs(
            ["🅰️ 今日该不该买", "🅱️ 买了什么", "🅲 错了没"]
        )
        with tab_today:
            render_today_decision(snap)
        with tab_bought:
            render_account_cards(snap)
            st.divider()
            render_today_buys(snap)
            st.divider()
            render_positions_table(snap)
        with tab_result:
            render_account_cards(snap)
            st.divider()
            render_today_sells(snap)
            st.divider()
            render_trades_table(snap)
            st.divider()
            render_leaderboard(snap)
            st.divider()
            render_equity_section(snap)
            st.divider()
            render_fee_section(snap)
    except Exception as e:
        logger.exception("[paper-panel] 模拟盘面板异常（已吞掉，不影响五池扫描）: %s", e)
        st.warning("⚠️ 模拟盘面板渲染异常，已自动降级（不影响五池扫描）。详情见日志。")
