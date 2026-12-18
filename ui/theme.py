# -*- coding: utf-8 -*-
"""ui/theme.py — Streamlit 统一视觉层（跟随「A股跟踪分析平台」截图的橙白浅色语言）

设计原则：
  1. 浅色底 + 暖橙强调：截图同款橙白界面，白色卡片、浅灰页面底、橙色作为主强调；
  2. A 股语义固定：红涨 / 绿跌 / 橙黄警示，绝不混用；
  3. 数字等宽（tabular-nums），避免刷新时跳动；
  4. 卡片靠「1px 描边 + 轻投影」分层，不靠厚阴影和大色块；
  5. 信息层级：Hero（我是谁 / 现在什么状态）→ KPI（今天怎么样）→ 明细表（为什么）。

用法（流式页面里一句话接上）：
    from ui import theme
    theme.inject_theme()                     # 注入全局 CSS（幂等）
    theme.hero("小杰选股系统", "航母指挥舱", ["只读视图", "V33.0"])
    theme.kpi_row([...])                     # KPI 卡片行
    theme.section_header("五池扫描", "P1 底仓 · P2-P5 战法命中")
    theme.pill_row([("状态", "运行中"), ("样本", 619)])

红线：本模块只渲染，不读库、不参与任何业务判断；任何异常降级为「不注入样式」，
绝不影响页面主流程。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import streamlit as st

logger = logging.getLogger(__name__)

# 与白皮书/引擎一致的 A 股语义色（浅色主题版本）
C_UP = "#e5483f"      # 红涨
C_DOWN = "#1f9d63"    # 绿跌
C_WARN = "#d9822b"    # 橙黄警示
C_ACCENT = "#ef8422"  # 主橙（强调 / 主色）
C_ACCENT2 = "#ffb45c" # 浅橙（渐变副色）
C_FG = "#1f2733"
C_MUTED = "#7c8494"
C_DIM = "#aab2bd"

_CSS_KEY = "_xj_theme_css_v2"

_CSS = """
<style>
:root{
  --xj-bg:#f6f7f9; --xj-panel:#ffffff; --xj-line:rgba(15,23,42,.08);
  --xj-line-2:rgba(15,23,42,.16); --xj-fg:#1f2733; --xj-muted:#7c8494;
  --xj-accent:#ef8422; --xj-accent-2:#ffb45c; --xj-up:#e5483f; --xj-down:#1f9d63; --xj-warn:#d9822b;
}
html, body, .stApp{
  background:
    radial-gradient(1200px 360px at 50% -160px, rgba(239,132,34,.10), transparent 70%),
    var(--xj-bg) !important;
  color: var(--xj-fg) !important;
}
[data-testid="stAppViewContainer"]{background: transparent !important;}
[data-testid="stHeader"]{background: transparent !important;}
[data-testid="stToolbar"]{right: .6rem;}
[data-testid="stSidebar"]{
  background: #ffffff !important;
  border-right: 1px solid var(--xj-line) !important;
}
[data-testid="stSidebar"] > div:first-child{padding-top:.6rem;}
[data-testid="stSidebar"] h3{letter-spacing:.3px; color: var(--xj-fg) !important;}
blockquote, .stMarkdown p{color: var(--xj-fg);}

/* 按钮 */
.stButton > button{
  border-radius: 10px !important;
  border: 1px solid var(--xj-line) !important;
  background: #ffffff !important;
  color: var(--xj-fg) !important;
  transition: transform .18s, border-color .18s, background .18s !important;
}
.stButton > button:hover{border-color: rgba(239,132,34,.55) !important; background: #fff7ef !important; transform: translateY(-1px);}
.stButton > button[kind="primary"]{
  background: linear-gradient(135deg, var(--xj-accent), #f59f59) !important;
  color: #ffffff !important; border: none !important; font-weight: 700 !important;
  box-shadow: 0 8px 20px -10px rgba(239,132,34,.6) !important;
}
.stButton > button p{font-size: 13.5px !important; font-weight: 600 !important;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;}

/* 表单控件 */
[data-baseweb="input"], [data-baseweb="select"], .stTextInput input, .stNumberInput input{
  background: #ffffff !important; color: var(--xj-fg) !important;
  border-radius: 10px !important;
}
.stRadio label, .stCheckbox label, .stSelectbox label{color: var(--xj-fg) !important;}

/* metric */
[data-testid="stMetric"]{
  background: #ffffff !important;
  border: 1px solid var(--xj-line) !important; border-radius: 14px !important;
  padding: 12px 14px !important;
  box-shadow: 0 1px 2px rgba(16,24,40,.04), 0 10px 26px -22px rgba(16,24,40,.30) !important;
}
[data-testid="stMetricLabel"] p{color: var(--xj-muted) !important; font-size: 12px !important;}
[data-testid="stMetricValue"]{color: var(--xj-fg) !important; font-variant-numeric: tabular-nums;}

/* tabs */
[data-baseweb="tab-list"]{gap: 6px !important; background: transparent !important;}
[data-baseweb="tab"]{
  border-radius: 10px 10px 0 0 !important;
  padding: 8px 14px !important;
  background: #ffffff !important;
  color: var(--xj-muted) !important;
}
[data-baseweb="tab"][aria-selected="true"]{
  background: #ffffff !important; color: var(--xj-accent) !important; font-weight: 600 !important;
  border-bottom: 2px solid var(--xj-accent) !important;
}

/* expander */
[data-testid="stExpander"]{
  background: #ffffff !important;
  border: 1px solid var(--xj-line) !important; border-radius: 14px !important; overflow: hidden;
}
[data-testid="stExpander"] details summary{color: var(--xj-fg) !important;}

/* dataframe / 表 */
[data-testid="stDataFrame"]{border: 1px solid var(--xj-line); border-radius: 12px; overflow: hidden; background: #ffffff;}
[data-testid="stDataFrame"] div[role="grid"]{font-variant-numeric: tabular-nums;}

/* 提示条（Streamlit 原生 alert） */
[data-testid="stAlert"]{
  border-radius: 12px !important;
  border: 1px solid var(--xj-line) !important;
  background: #ffffff !important;
  color: var(--xj-fg) !important;
}
hr{border: 0; border-top: 1px solid var(--xj-line) !important; margin: 1.1em 0 !important;}
.stCaption, [data-testid="stCaptionContainer"] p{color: var(--xj-muted) !important;}

/* ---- 自建组件：hero / KPI / section / pills ---- */
.xj-hero{
  position: relative; overflow: hidden;
  border-radius: 16px; padding: 20px 24px; margin: 2px 0 14px;
  background: linear-gradient(135deg, #f5933b 0%, #ee7a2b 100%);
  border: none;
  box-shadow: 0 16px 34px -18px rgba(238,122,43,.55);
}
.xj-hero .eyebrow{
  font-size: 11.5px; letter-spacing: .18em; text-transform: uppercase;
  color: rgba(255,255,255,.85); margin-bottom: 8px; font-weight: 600;
}
.xj-hero h1{
  font-size: 26px; line-height: 1.2; letter-spacing: -.3px; margin: 0; color: #ffffff;
}
.xj-hero .sub{color: rgba(255,255,255,.92); font-size: 13px; margin-top: 8px;}
.xj-hero .badges{display:flex; flex-wrap:wrap; gap:8px; margin-top: 12px;}
.xj-badge{
  display:inline-flex; align-items:center; gap:6px;
  padding: 4px 10px; border-radius: 999px; font-size: 11.5px;
  background: rgba(255,255,255,.18); border: 1px solid rgba(255,255,255,.38); color: #ffffff;
}
.xj-badge .dot{width:7px;height:7px;border-radius:50%;background:#ffffff;}

.xj-kpi{
  position: relative; overflow: hidden; border-radius: 14px;
  padding: 14px 16px 13px; height: 100%;
  background: #ffffff;
  border: 1px solid var(--xj-line);
  box-shadow: 0 1px 2px rgba(16,24,40,.04), 0 10px 26px -22px rgba(16,24,40,.30);
}
.xj-kpi::before{
  content:""; position:absolute; left:0; right:0; top:0; height:3px;
  background: linear-gradient(90deg, transparent, var(--kpi-accent,#ef8422), transparent);
  opacity:.95;
}
.xj-kpi .k{font-size: 11.5px; color: var(--xj-muted); letter-spacing:.4px;}
.xj-kpi .v{font-size: 24px; font-weight: 800; letter-spacing:-.5px; margin-top: 6px;
  font-variant-numeric: tabular-nums; line-height:1.2; color: var(--xj-fg);}
.xj-kpi .s{font-size: 11.5px; color: var(--xj-muted); margin-top: 3px;}
.xj-kpi .v.up{color: var(--xj-up);} .xj-kpi .v.down{color: var(--xj-down);}
.xj-kpi .v.flat{color: var(--xj-fg);}

.xj-sec{display:flex; align-items:baseline; gap:10px; margin: 6px 0 10px;}
.xj-sec .bar{width:4px; height:16px; border-radius:3px;
  background: linear-gradient(180deg, var(--xj-accent), var(--xj-accent-2));}
.xj-sec .t{font-size: 15px; font-weight: 700; letter-spacing:.2px; color: var(--xj-fg);}
.xj-sec .s{font-size: 11.5px; color: var(--xj-muted);}

.xj-pills{display:flex; flex-wrap:wrap; gap:8px; margin: 2px 0 10px;}
.xj-pill{
  display:inline-flex; align-items:center; gap:6px;
  padding: 5px 11px; border-radius: 999px; font-size: 11.5px;
  background: #ffffff; border: 1px solid var(--xj-line); color: var(--xj-muted);
}
.xj-pill b{color: var(--xj-fg); font-weight:600; font-variant-numeric: tabular-nums;}

.xj-note{
  font-size: 11px; color: #8a5a2b; line-height: 1.65;
  border-left: 3px solid rgba(239,132,34,.6);
  padding: 8px 12px; margin-top: 10px; background: #fff7ef;
  border-radius: 0 10px 10px 0;
}

/* 兼容历史 metric-card 类（统一为白卡） */
.metric-card{
  background: #ffffff !important;
  border: 1px solid var(--xj-line); border-radius: 14px; padding: 12px 14px;
  color: var(--xj-fg); box-shadow: 0 1px 2px rgba(16,24,40,.04), 0 10px 26px -22px rgba(16,24,40,.30);
  min-height: 85px; display: flex; flex-direction: column; justify-content: center;
}
.metric-title{color: var(--xj-muted); font-size: 11.5px; font-weight: 600; letter-spacing: .4px;}
.metric-value{font-size: 22px; font-weight: 800; letter-spacing: -.4px;
  color: var(--xj-fg); font-variant-numeric: tabular-nums;}

/* 首屏骨架屏（先出框架、后填数据） */
.xj-sk-hero{border-radius:16px;padding:20px 24px;margin:2px 0 14px;border:1px solid var(--xj-line);
  background:#ffffff;position:relative;overflow:hidden}
.xj-sk-line{height:14px;border-radius:6px;background:#e8ebf0;margin:8px 0;
  position:relative;overflow:hidden}
.xj-sk-line.w40{width:40%}.xj-sk-line.w60{width:60%}
.xj-sk-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:14px}
.xj-sk-card{height:88px;border-radius:14px;border:1px solid var(--xj-line);
  background:#ffffff;position:relative;overflow:hidden}
.xj-sk-block{height:210px;border-radius:14px;border:1px solid var(--xj-line);
  background:#ffffff;position:relative;overflow:hidden;margin-bottom:14px}
.xj-sk-line::after,.xj-sk-card::after,.xj-sk-block::after{content:"";position:absolute;inset:0;
  background:linear-gradient(90deg,transparent,rgba(239,132,34,.08),transparent);
  animation:xjsk 1.35s infinite}
@keyframes xjsk{0%{transform:translateX(-100%)}100%{transform:translateX(100%)}}
</style>
"""


def inject_theme(force: bool = False) -> None:
    """注入全局 CSS（同一 session 只注入一次；异常静默降级）。"""
    try:
        if not force and st.session_state.get(_CSS_KEY):
            return
        st.markdown(_CSS, unsafe_allow_html=True)
        st.session_state[_CSS_KEY] = True
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] CSS 注入失败（降级为默认样式）: %s", e)


def _esc(v: Any) -> str:
    s = str(v if v is not None else "")
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))


def tone_of(value: Any) -> str:
    """按 A 股语义给数值打标签：>0 红（up）/ <0 绿（down）/ 其余 flat。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "flat"
    if v > 0:
        return "up"
    if v < 0:
        return "down"
    return "flat"


def hero(title: str, subtitle: str = "", badges: Optional[Sequence[Any]] = None,
         eyebrow: str = "XIAOJIE · QUANT TERMINAL") -> None:
    """渲染页面 Hero 头（品牌 + 一句话状态 + 徽标行）。"""
    try:
        badge_html = ""
        if badges:
            items = []
            for b in badges:
                if isinstance(b, (list, tuple)) and len(b) >= 2:
                    items.append(f"<span class='xj-badge'><span class='dot'></span>{_esc(b[0])}{_esc(b[1])}</span>")
                else:
                    items.append(f"<span class='xj-badge'>{_esc(b)}</span>")
            badge_html = "<div class='badges'>" + "".join(items) + "</div>"
        sub_html = f"<div class='sub'>{_esc(subtitle)}</div>" if subtitle else ""
        st.markdown(
            "<div class='xj-hero'>"
            f"<div class='eyebrow'>{_esc(eyebrow)}</div>"
            f"<h1>{_esc(title)}</h1>"
            f"{sub_html}"
            f"{badge_html}</div>",
            unsafe_allow_html=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] hero 渲染失败: %s", e)


def kpi_card_html(label: str, value: Any, sub: str = "", tone: Optional[str] = None,
                  accent: str = C_ACCENT, value_color: Optional[str] = None) -> str:
    """单个 KPI 卡 HTML（供 kpi_row 或自定义列拼接）。"""
    t = str(tone) if tone else tone_of(value)
    vcls = f"v {t}" if t in ("up", "down", "flat") and value_color is None else "v"
    color = f"color:{value_color};" if value_color else ""
    sub_html = f"<div class='s'>{_esc(sub)}</div>" if sub else ""
    return (
        f"<div class='xj-kpi' style='--kpi-accent:{accent};'>"
        f"<div class='k'>{_esc(label)}</div>"
        f"<div class='{vcls}' style='{color}'>{_esc(value)}</div>"
        f"{sub_html}"
        f"</div>"
    )


def kpi_row(items: Sequence[Dict[str, Any]], columns: int = 4) -> None:
    """一行 KPI 卡（items: {label, value, sub, tone, accent, value_color}）。"""
    try:
        if not items:
            return
        cols = st.columns([1] * columns if columns else [1] * len(items))
        for i, it in enumerate(items):
            if i >= len(cols):
                break
            with cols[i]:
                st.markdown(
                    kpi_card_html(
                        it.get("label", ""), it.get("value", "—"), it.get("sub", ""),
                        tone=it.get("tone"), accent=it.get("accent", C_ACCENT),
                        value_color=it.get("value_color"),
                    ),
                    unsafe_allow_html=True,
                )
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] kpi_row 渲染失败: %s", e)


def metric_card_html(label: str, value: Any, sub: str = "", tone: Optional[str] = None,
                     accent: str = C_ACCENT) -> str:
    """兼容旧 `metric-card` 语义的白卡片（供历史代码直接替换 white 内联样式时使用）。"""
    return kpi_card_html(label, value, sub, tone=tone, accent=accent)


def section_header(title: str, subtitle: str = "") -> None:
    """小节标题（竖条 + 标题 + 副标题）。"""
    try:
        sub_html = f"<span class='s'>· {_esc(subtitle)}</span>" if subtitle else ""
        st.markdown(
            "<div class='xj-sec'><span class='bar'></span>"
            f"<span class='t'>{_esc(title)}</span>"
            f"{sub_html}</div>",
            unsafe_allow_html=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] section_header 渲染失败: %s", e)


def pill_row(items: Iterable[Tuple[Any, Any]]) -> None:
    """一行状态胶囊（(label, value) 序列）。"""
    try:
        html = "<div class='xj-pills'>" + "".join(
            f"<span class='xj-pill'>{_esc(k)} <b>{_esc(v)}</b></span>" for k, v in (items or [])
        ) + "</div>"
        st.markdown(html, unsafe_allow_html=True)
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] pill_row 渲染失败: %s", e)


def note(text: str) -> None:
    """小字说明块（左橙竖线）。"""
    try:
        st.markdown(f"<div class='xj-note'>{_esc(text)}</div>", unsafe_allow_html=True)
    except Exception:  # noqa: BLE001
        pass


def read_source_banner() -> None:
    """数据来源提示条：当只读数据回退到 live_panel 快照库时，在页面顶部明示。

    安全性：只读展示用，任何异常静默；不参与业务判断。
    """
    try:
        from data.db_core import get_read_source

        info = get_read_source() or {}
        src = str(info.get("source") or "")
        if src == "snapshot":
            age = info.get("age_sec")
            age_txt = f"≈{int(age)}s 前" if age is not None else "未知时间"
            st.markdown(
                "<div class='xj-note' style='border-left-color:rgba(217,152,43,.7);"
                "background:#fff7e6;color:#8a6417;'>"
                f"⚠️ 数据来源：live_panel 快照库（{_esc(age_txt)}，每 60 秒刷新；当前 daemon 独占主库）。"
                "只读视图，最多约 60s 旧；扫描/洗盘等写操作请先停 daemon。"
                "</div>",
                unsafe_allow_html=True,
            )
        elif src == "none" and info.get("fallback_enabled"):
            st.markdown(
                "<div class='xj-note' style='border-left-color:rgba(217,83,79,.7);"
                "background:#fdecea;color:#a13b35;'>"
                "⚠️ 主库当前被外部进程（daemon）独占，且快照库不可用/已过期——本页暂无可读数据。"
                "请启动 live_panel 刷新快照，或停 daemon 后重试。"
                "</div>",
                unsafe_allow_html=True,
            )
    except Exception:  # noqa: BLE001
        pass


def skeleton(placeholder: Any = None, kpis: int = 4, blocks: int = 1) -> None:
    """首屏骨架屏：先出框架、后填数据。

    placeholder: st.empty() 返回的占位对象（为 None 时直接渲染到当前容器）。
    调用方在真实内容即将渲染前对同一占位调用 .empty() 清掉骨架，避免上下重复。
    """
    try:
        html = [
            "<div class='xj-sk-hero'>",
            "<div class='xj-sk-line w40'></div>",
            "<div class='xj-sk-line w60'></div>",
            "</div>",
            "<div class='xj-sk-grid'>",
        ]
        for _ in range(max(1, int(kpis))):
            html.append("<div class='xj-sk-card'></div>")
        html.append("</div>")
        for _ in range(max(0, int(blocks))):
            html.append("<div class='xj-sk-block'></div>")
        payload = "".join(html)
        target = placeholder if placeholder is not None else st
        target.markdown(payload, unsafe_allow_html=True)
    except Exception as e:  # noqa: BLE001
        logger.debug("[theme] skeleton 渲染失败: %s", e)


__all__ = [
    "inject_theme", "hero", "kpi_row", "kpi_card_html", "metric_card_html",
    "section_header", "pill_row", "note", "skeleton", "tone_of", "read_source_banner",
    "C_UP", "C_DOWN", "C_WARN", "C_ACCENT", "C_ACCENT2", "C_FG", "C_MUTED", "C_DIM",
]
