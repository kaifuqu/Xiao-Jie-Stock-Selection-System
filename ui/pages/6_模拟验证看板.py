# -*- coding: utf-8 -*-
"""ui/pages/6_模拟验证看板.py — 2~3 个月全模拟验证只读看板（读 CSV 导出包，不碰 DuckDB）。

数据来源：tools/export_validation_pack.py 产出的 data/exports/<YYYYMMDD>/*.csv。
本页不连接 DuckDB、不写库、不下单，因此 daemon 运行时也可安全查看。
"""
from __future__ import annotations

import csv
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from core import _pyarrow_compat as _pyarrow_compat

    _pyarrow_compat.disable_pyarrow()
except Exception:  # noqa: BLE001
    pass

import pandas as pd
import streamlit as st

st.set_page_config(page_title="模拟验证看板 · 小杰AI选股系统", page_icon="🧪", layout="wide")

EXPORTS_ROOT = os.path.join(_ROOT, "data", "exports")
TABS = (
    "总览", "分池", "分战法/因子", "逐笔明细", "入场质量",
    "推送与执行偏差", "时间与环境", "A/B 对照",
)

try:
    from ui import theme as _xj_theme

    _xj_theme.inject_theme()
    _xj_theme.hero("模拟验证看板", "40–60 交易日全模拟 · 只读导出包",
                   badges=[("只读", ""), ("不碰 DuckDB", ""), ("来源", "data/exports/")])
except Exception:  # noqa: BLE001
    st.markdown("## 🧪 模拟验证看板（只读导出包）")


def _latest_export_dir() -> str:
    if not os.path.isdir(EXPORTS_ROOT):
        return ""
    dirs = sorted((d for d in os.listdir(EXPORTS_ROOT)
                   if os.path.isdir(os.path.join(EXPORTS_ROOT, d))), reverse=True)
    return os.path.join(EXPORTS_ROOT, dirs[0]) if dirs else ""


def _read(name: str, exp_dir: str) -> pd.DataFrame:
    p = os.path.join(exp_dir, f"{name}.csv")
    if not os.path.isfile(p):
        return pd.DataFrame()
    try:
        return pd.read_csv(p, encoding="utf-8-sig", dtype=str)
    except Exception:
        return pd.DataFrame()


def _num(df: pd.DataFrame, col: str) -> pd.DataFrame:
    if col in df.columns:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _download(df: pd.DataFrame, exp_dir: str, name: str) -> None:
    p = os.path.join(exp_dir, f"{name}.csv")
    if os.path.isfile(p):
        with open(p, "rb") as f:
            st.download_button(f"⬇ 导出 {name}.csv", f.read(), file_name=f"{name}.csv",
                               mime="text/csv", key=f"dl_{name}")


exp_dir = st.sidebar.selectbox(
    "导出包目录",
    options=sorted((d for d in os.listdir(EXPORTS_ROOT)
                    if os.path.isdir(os.path.join(EXPORTS_ROOT, d))), reverse=True) if os.path.isdir(EXPORTS_ROOT) else [],
    format_func=lambda d: d,
)
if not exp_dir:
    exp_dir = _latest_export_dir()

if not exp_dir:
    st.warning("尚未找到导出包。请先执行：")
    st.code("python tools/export_validation_pack.py", language="bash")
    st.caption("daemon 运行时会导出运行时快照；停机窗口重跑可得到完整 8 张宽表。")
    st.stop()

st.caption(f"数据源：`{exp_dir}`（只读 CSV，不连接 DuckDB）；刷新导出包请重跑 `tools/export_validation_pack.py`。")

ov = _num(_read("overview_daily", exp_dir), "total_asset")
sig = _read("signals_all", exp_dir)
orders = _num(_read("orders_all", exp_dir), "pnl")
trades = _num(_read("trades_closed", exp_dir), "net_pnl_pct")
pending = _read("pending_queue", exp_dir)
gate = _num(_read("entry_gate_shadow", exp_dir), "t1_ret_pct")
push = _num(_read("push_vs_fill", exp_dir), "not_enq")
attr = _num(_read("attribution_by_strategy", exp_dir), "expectancy_pct")

rv_opts = sorted({str(x) for x in trades.get("rule_version", []) if str(x) not in ("", "nan")})
rv_sel = st.sidebar.multiselect("规则版本过滤", rv_opts, default=rv_opts)
if rv_sel and not trades.empty and "rule_version" in trades.columns:
    trades_f = trades[trades["rule_version"].isin(rv_sel)]
    orders_f = orders[orders["rule_version"].isin(rv_sel)] if "rule_version" in orders.columns else orders
    attr_f = attr[attr["rule_version"].isin(rv_sel)] if "rule_version" in attr.columns else attr
else:
    trades_f, orders_f, attr_f = trades, orders, attr

tabs = st.tabs(list(TABS))

with tabs[0]:
    st.subheader("总览：净值 / 收益 / 回撤 / 费用")
    if not ov.empty:
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("最后总资产", f"{ov['total_asset'].dropna().iloc[-1]:,.2f}" if ov["total_asset"].notna().any() else "—")
        c2.metric("累计收益", f"{ov['cum_return'].dropna().iloc[-1]*100:.2f}%" if "cum_return" in ov and ov["cum_return"].notna().any() else "—")
        c3.metric("最大回撤", f"{ov['drawdown_pct'].dropna().min():.2f}%" if "drawdown_pct" in ov and ov["drawdown_pct"].notna().any() else "—")
        c4.metric("完整交易笔数", f"{len(trades_f)}")
        if "total_asset" in ov and ov["total_asset"].notna().any():
            st.line_chart(ov.set_index("trade_date")[["total_asset"]].dropna())
        if "cum_return" in ov and ov["cum_return"].notna().any():
            st.line_chart(ov.set_index("trade_date")[["cum_return", "excess_return"]].dropna() if "excess_return" in ov else ov.set_index("trade_date")[["cum_return"]].dropna())
        st.dataframe(ov.tail(60), use_container_width=True)
    else:
        st.info("overview_daily 为空（daemon 运行时导出为运行时快照，停机窗口重跑导出脚本可补全）。")
    _download(ov, exp_dir, "overview_daily")

with tabs[1]:
    st.subheader("分池：P3 / P4 / P5 交易笔数、胜率、期望、贡献占比")
    if not trades_f.empty and "pool" in trades_f.columns:
        rows = []
        for pool, g in trades_f.groupby("pool"):
            wins = int((g["net_pnl"] > 0).sum()) if "net_pnl" in g.columns else 0
            rows.append({
                "pool": pool, "trades": len(g), "win_rate_pct": round(wins / len(g) * 100, 2),
                "expectancy_pct": round(g["net_pnl_pct"].mean(), 4) if "net_pnl_pct" in g else None,
                "pnl": round(g["net_pnl"].sum(), 2) if "net_pnl" in g else None,
                "independent_days": g["buy_date"].nunique() if "buy_date" in g else None,
            })
        st.dataframe(pd.DataFrame(rows), use_container_width=True)
    else:
        st.info("trades_closed 暂无数据。")
    _download(trades_f, exp_dir, "trades_closed")

with tabs[2]:
    st.subheader("分战法 / 分因子：命中、胜率、期望、Wilson 95% 下界")
    if not attr_f.empty:
        st.dataframe(attr_f, use_container_width=True)
        if "expectancy_pct" in attr_f.columns:
            st.bar_chart(attr_f.set_index("strategy_id")[["expectancy_pct"]].head(30))
    else:
        st.info("attribution_by_strategy 暂无数据。")
    _download(attr_f, exp_dir, "attribution_by_strategy")

with tabs[3]:
    st.subheader("逐笔明细：信号日 → 买入 → 卖出 → 盈亏 / 出场原因")
    cols = [c for c in ("signal_date", "code", "name", "pool", "strategy_ids", "score",
                        "buy_date", "buy_price_raw", "buy_price_exec", "sell_price",
                        "sell_date", "holding_days", "net_pnl", "net_pnl_pct", "exit_reason",
                        "hit_stop", "hit_take", "mfe_pct", "mae_pct", "entry_phase", "rule_version")
            if c in trades_f.columns]
    st.dataframe(trades_f[cols] if cols else trades_f, use_container_width=True)
    _download(trades_f, exp_dir, "trades_closed")
    _download(orders_f, exp_dir, "orders_all")

with tabs[4]:
    st.subheader("入场质量：不追高 / 回踩闸拦截原因与被拦票事后表现")
    if not gate.empty:
        st.dataframe(gate.head(500), use_container_width=True)
        if "drop_reason" in gate.columns:
            st.bar_chart(gate["drop_reason"].value_counts().head(20))
        if "t1_ret_pct" in gate.columns:
            st.caption("按拦截原因分组的 T+1 / T+3 事后收益（仅用于验证闸是否有效，不参与交易）：")
            st.dataframe(gate.groupby("drop_reason")[["t1_ret_pct", "t3_ret_pct"]].mean().round(4), use_container_width=True)
    else:
        st.info("entry_gate_shadow 暂无数据。")
    _download(gate, exp_dir, "entry_gate_shadow")

with tabs[5]:
    st.subheader("推送与执行偏差：推了没买 / 买了没推")
    if not push.empty:
        st.dataframe(push.head(500), use_container_width=True)
        st.caption("偏差合计：")
        st.dataframe(push[["not_enq", "not_pushed"]].sum().to_frame("笔数"), use_container_width=True)
    else:
        st.info("push_vs_fill 暂无数据（daemon 运行时可看 data/runtime/reconcile/*.json_detail.csv）。")
    _download(push, exp_dir, "push_vs_fill")
    _download(pending, exp_dir, "pending_queue")

with tabs[6]:
    st.subheader("时间与环境维度：时段 / 大盘 / 情绪 / 行业")
    if not trades_f.empty:
        for key in ("entry_phase", "regime_primary", "regime_sentiment", "sector"):
            if key in trades_f.columns:
                st.markdown(f"**按 {key} 分组**")
                g = trades_f.groupby(key).agg(
                    n=("net_pnl_pct", "count") if "net_pnl_pct" in trades_f.columns else ("code", "count"),
                    avg_pnl_pct=("net_pnl_pct", "mean") if "net_pnl_pct" in trades_f.columns else ("code", "count"),
                ).round(4)
                st.dataframe(g, use_container_width=True)
    else:
        st.info("暂无逐笔明细。")

with tabs[7]:
    st.subheader("A/B 对照：按 rule_version 分桶（不跨版本合并）")
    if not rv_opts:
        st.info("尚无 rule_version 数据。")
    else:
        for rv in rv_sel:
            g = trades_f[trades_f["rule_version"] == rv] if "rule_version" in trades_f.columns else pd.DataFrame()
            if g.empty:
                continue
            st.markdown(f"**{rv}**：{len(g)} 笔，胜率 "
                        f"{(g['net_pnl'] > 0).mean()*100:.2f}%" if "net_pnl" in g.columns else f"**{rv}**")
            if "net_pnl_pct" in g.columns:
                st.line_chart(g.reset_index(drop=True)[["net_pnl_pct"]])
        st.caption("严格按 rule_version 分桶；每次仅启用一个开关，禁止跨版本合并样本。")
