# -*- coding: utf-8 -*-
"""
ui/pages/1_模拟盘.py — 模拟盘独立一级页面（Streamlit 原生 multipage）

【为什么单独开页】
  主页面 ui/app.py 是五池大屏 + 后勤工具箱，3000+ 行、每次 rerun 都重。
  持仓表需要「随时可查 + 独立刷新」，塞在页面底部 expander 里既不好找，也拖慢主页面。
  Streamlit 1.65 原生 multipage 只认 ui/pages/ 目录，因此这里做零耦合挂载：
  页面本身不 import 主 app 的任何逻辑，只调 render_paper_trading_panel()。

【数据来源】
  只读 core/paper_trading/reporting.build_snapshot()；不写库、不下单、不触发回填。
"""
from __future__ import annotations

import logging
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 与 ui/app.py 保持一致：import streamlit / pandas 之前先关 pyarrow（Win11 SAC 兼容 shim）。
try:
    from core import _pyarrow_compat as _pyarrow_compat

    _pyarrow_compat.disable_pyarrow()
except Exception:  # noqa: BLE001
    pass

import streamlit as st

st.set_page_config(page_title="模拟盘持仓 · 小杰AI选股系统", page_icon="📈", layout="wide")

# 【V29.3】模拟盘页面只读 DuckDB，但仍遵守「UI 与 daemon 不能同时跑」的单写者铁律：
# 复用 ui/app.py 的同一套 sentinel。若 daemon 正在运行，这里直接给出中止提示，
# 避免用户在看板时把 daemon 的 DuckDB 写连接顶掉（表现为 daemon 扫描落库失败）。
_daemon_alive = False
try:
    from core.process_orchestrator import (
        DAEMON_LOCK_FILE,
        check_peer_active,
    )

    _daemon_alive = bool(check_peer_active(DAEMON_LOCK_FILE)[0])
except Exception:
    _daemon_alive = False

try:
    from ui import theme as _xj_theme

    _xj_theme.inject_theme()
    _xj_theme.hero("模拟盘持仓", "P3 / P4 信号自动买卖 · 只读视图",
                   badges=[("只读", ""), ("买入口径", "P3/P4 信号现价 +0.1% 滑点"), ("P5", "盘后入队 · 次日竞价成交")])
    _xj_theme.read_source_banner()
except Exception:  # noqa: BLE001
    st.markdown("## 📈 模拟盘持仓（P3 / P4 信号自动买卖 · 只读）")
st.caption(
    "买入：P3 / P4 正式信号按信号现价（+滑点 0.1%）成交；P5 盘后信号入队，次日竞价价成交。"
    "卖出（ATR 阶梯仓位）：硬止损 = 入场价 − max(1.2×ATR14, 结构位)（宽度上限 4.5%），"
    "+0.8R / +1.5R 各卖 1/3，余仓 ATR 移动止盈，T+3 时间止损，破均线仅保本后生效；"
    "（legacy 仓位）−3% 止损 / +6% 止盈。"
    "强制 T+1；实验满 100 个交易日后停止新开仓，已有持仓继续按规则退出。"
)
st.divider()

if _daemon_alive:
    st.error(
        "⛔ **检测到守护进程正在运行**（DuckDB 单写者模式）。"
        "此时打开看板会与 daemon 争抢 DuckDB 写锁，可能导致扫描信号无法落库。"
        "请先关闭 `start_daemon_24x7.bat` 窗口（Ctrl+C），或只通过 daemon 日志观察模拟盘。"
    )
    st.stop()

try:
    from ui.paper_trading_panel import render_paper_trading_panel

    render_paper_trading_panel()
except Exception as _err:  # noqa: BLE001
    logging.getLogger(__name__).error("模拟盘页面挂载异常: %s", _err, exc_info=True)
    st.error("⚠️ 模拟盘页面加载失败，详情见日志。")
