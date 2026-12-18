# -*- coding: utf-8 -*-
"""ui/pages/4_中线池.py — P6 中线/波段持仓池（Streamlit 原生 multipage · 只读）

【为什么单独开页】
  P6 是独立于 P1–P5 的「中线/波段候选池」，日线级、可解释、参数少、可回测；
  它不参与现有评分/扫描/下单主链路，只消费盘后产物 data/runtime/p6_midterm/*.json。
  与 1_模拟盘.py 一样，本页零耦合挂载：不 import 主 app 任何逻辑，只读产物渲染。

【数据来源】
  只读 tools/p6_midterm.py 生成的 JSON 产物；不写库、不下单、不触发回填。
"""
from __future__ import annotations

import glob
import json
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

st.set_page_config(page_title="P6 中线池 · 小杰AI选股系统", page_icon="🧭", layout="wide")

# DuckDB 单写者铁律：页面只读产物，但仍提示 daemon 状态，避免用户误以为页面可直接取数。
_daemon_alive = False
try:
    from core.process_orchestrator import DAEMON_LOCK_FILE, check_peer_active

    _daemon_alive = bool(check_peer_active(DAEMON_LOCK_FILE)[0])
except Exception:  # noqa: BLE001
    _daemon_alive = False

try:
    from ui import theme as _xj_theme

    _xj_theme.inject_theme()
    _xj_theme.hero(
        "P6 中线池",
        "温斯坦阶段 + 利弗莫尔关键点 + 回踩均线 + 四合一止损 · 只读视图",
        badges=[("只读", ""), ("口径", "S2 家族 + A/B 档"), ("纪律", "异动≠买入")],
    )
    _xj_theme.read_source_banner()
except Exception:  # noqa: BLE001
    st.markdown("## 🧭 P6 中线池（只读）")

st.caption(
    "P6 是独立于 P1–P5 的中线/波段候选池：日线级、可解释、参数少、可回测。"
    "不追逐情绪高点，等回踩 MA(5/10/20) 再入场；风险由「成本8% / 峰值回撤8pp / 时间止损10日 / 平台破位」"
    "四条线共同约束。本页仅展示候选与风险提示，不构成任何买卖建议。"
)
st.divider()

if _daemon_alive:
    st.warning(
        "检测到守护进程正在运行（DuckDB 单写者）。P6 页面只读产物，不会争抢写锁；"
        "若产物缺失或过旧，请在停 daemon 后运行 `python tools\\p6_midterm.py` 重新生成。"
    )


def _latest_artifact():
    """取 data/runtime/p6_midterm 下最新的 JSON 产物。"""
    try:
        from core.midterm.p6 import DEFAULT_OUT_DIR

        files = sorted(glob.glob(os.path.join(DEFAULT_OUT_DIR, "*.json")))
        if not files:
            return None, None
        p = files[-1]
        with open(p, encoding="utf-8") as f:
            return os.path.basename(p), json.load(f)
    except Exception:  # noqa: BLE001
        return None, None


name, data = _latest_artifact()
if not data:
    st.info("尚无 P6 产物。请先在命令行运行一次：`python tools\\p6_midterm.py`（盘后生成只读候选清单）。")
    st.stop()

items = data.get("items") or []
as_of = data.get("as_of")
gen = data.get("generated_at")
grade_a = sum(1 for it in items if it.get("grade") == "A")
can_enter = sum(1 for it in items if it.get("status") == "回踩可入场")
stall = sum(1 for it in items if (it.get("anomaly") or {}).get("tag") == "高位放量滞涨")

try:
    _xj_theme.kpi_row([
        {"label": "候选数", "value": data.get("count", len(items)),
         "sub": f"扫描 {data.get('scanned')} 只"},
        {"label": "A 档", "value": grade_a, "sub": "质量分 ≥ 80"},
        {"label": "回踩可入场", "value": can_enter, "sub": "MA5/10/20 首日"},
        {"label": "高位滞涨警示", "value": stall, "sub": "风险/情绪观测"},
    ])
except Exception:  # noqa: BLE001
    st.write(f"候选 {data.get('count')} / A档 {grade_a} / 可入场 {can_enter} / 滞涨警示 {stall}")

st.caption(f"数据日 {as_of} · 生成时间 {gen} · 产物 {name} · 全量 {data.get('universe')} 只，扫描 {data.get('scanned')} 只")
st.divider()

try:
    import pandas as pd

    rows = []
    for it in items:
        ent = it.get("entry") or {}
        stp = it.get("stops") or {}
        an = it.get("anomaly") or {}
        rows.append({
            "代码": it.get("code"),
            "日期": it.get("date"),
            "阶段": it.get("sub"),
            "档": it.get("grade"),
            "质量分": it.get("quality"),
            "状态": it.get("status"),
            "现价": it.get("close"),
            "关键点": it.get("pivot"),
            "回踩价": ent.get("price"),
            "成本止损": stp.get("cost_stop"),
            "ATR止损": stp.get("atr_stop"),
            "平台破位": stp.get("platform_break"),
            "异动": an.get("tag"),
        })
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True, height=420)
    else:
        st.info("本日无符合 P6 条件的中线候选。")
except Exception as e:  # noqa: BLE001
    st.error(f"候选表渲染失败: {e}")

# 理由查看（只读展开：把「为什么是候选」讲清楚，便于复核，不构成买卖建议）
codes = [it.get("code") for it in items]
if codes:
    sel = st.selectbox("查看候选理由", codes)
    for it in items:
        if it.get("code") == sel:
            for r in (it.get("reasons") or []):
                st.markdown(f"- {r}")
            if (it.get("anomaly") or {}).get("is_anomaly"):
                st.warning("异动只作情绪/风险观测，不构成买入依据（异动≠买入）。")
            break

try:
    _xj_theme.note(
        "P6 为独立中线池：不进 P1–P5 评分与扫描链路；候选仅供研究，"
        "需经 validate_release + 预注册账本带成本/OOS/多重检验后判卷；REJECT 即判死，不调参救活。"
    )
except Exception:  # noqa: BLE001
    st.caption("P6 为独立中线池，不进 P1–P5 评分与扫描链路；仅供研究，需经放行门禁判卷。")
