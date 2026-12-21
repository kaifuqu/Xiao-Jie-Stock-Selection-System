# -*- coding: utf-8 -*-
"""数据源健康与只读权限页面（只显示配置状态和脱敏元信息）。"""
from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
try:
    from core import _pyarrow_compat  # noqa: F401
    _pyarrow_compat.disable_pyarrow()
except Exception:
    pass
import streamlit as st

st.set_page_config(page_title="数据源健康 · 小杰AI选股系统", page_icon="🛰", layout="wide")
st.title("🛰 数据源健康状态")
st.caption("只读：展示配置状态、降级、权限、最后成功时间与覆盖率；不显示 Token/API Key 明文，不发送交易指令。")

from core.observation.data_sources import get_source_health, format_health_report, test_connection

if st.button("刷新状态"):
    st.rerun()
health = get_source_health()
cols = st.columns(4)
rows = list(health.get("sources", {}).values())
cols[0].metric("数据源数", len(rows))
cols[1].metric("已配置", sum(1 for r in rows if r.get("configured")))
cols[2].metric("降级中", sum(1 for r in rows if r.get("is_degraded")))
cols[3].metric("最近检查", max([r.get("last_checked_at") or "" for r in rows] or ["—"]) or "—")
st.dataframe(
    [{"数据源": r["label"], "配置": "已配置" if r["configured"] else "未配置",
      "状态": r["status"], "降级": "是" if r["is_degraded"] else "否",
      "最后成功": r.get("last_success_at") or "—",
      "覆盖率": None if r.get("coverage_ratio") is None else round(r["coverage_ratio"] * 100, 1),
      "权限": "; ".join(r["permissions"]), "缺失原因": r.get("missing_reason") or ""} for r in rows],
    use_container_width=True, hide_index=True,
)
st.markdown(format_health_report(health))
st.info("连接测试只在提供受控 probe 时发起；页面不自动联网、不读取密钥明文。")
