# -*- coding: utf-8 -*-
"""
小杰AI选股系统 Pro V26.88 - UI 组件库（终极宽屏实战与路径贯通版）
【细节修复】：
1. 指数 DuckDB 兜底：`data.db_core.get_index_latest_from_daily_data`（腾讯失败时用）。
2. 去除涨幅列多余的正号 (+)，保持视觉极致清爽，跌幅 (-) 完美保留。
3. 全面兼容 Streamlit 新版 width 参数（width="stretch" 替代 use_container_width=True）。
4. 植入全局搜索过滤逻辑，支持通过股票代码或名称秒级定位。
5. 植入 A股实战级 Pandas Styler（涨红跌绿，烈马高亮）。
"""
import logging
import math
import time
import urllib.request

import pandas as pd
import streamlit as st

from core.stock_name_utils import normalize_stock_display_name

try:
    from data.db_core import get_index_latest_from_daily_data
except Exception as e:
    logging.warning("指数 DuckDB 兜底导入失败，顶部看板将依赖腾讯或空白: %s", e)

    def get_index_latest_from_daily_data(_ts_code):  # type: ignore
        return None

def inject_custom_css():
    st.markdown("""
    <style>
        .stApp {background-color: #f8fafc; color: #1e293b;} 
        .metric-card {border-radius: 8px; padding: 12px; color: white; text-align: center; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); min-height: 85px; display: flex; flex-direction: column; justify-content: center;} 
        .metric-title { font-size: 0.9em; opacity: 0.9; margin-bottom: 6px; font-weight: 600; text-transform: uppercase;}
        .metric-value { font-size: 1.5em; font-weight: 700; margin-bottom: 2px; }
        
        .stButton > button { padding: 0.4rem 0.2rem; }
        .stButton > button p { 
            font-size: 14px !important; 
            font-weight: 600 !important; 
            white-space: nowrap !important; 
            overflow: hidden !important; 
            text-overflow: ellipsis !important;
        }
    </style>
    """, unsafe_allow_html=True)

def _fetch_tencent_indices_sync():
    """
    腾讯行情：上证 + 创业板（涨跌幅按昨收计算）。
    解析失败返回 None。
    """
    url = "http://qt.gtimg.cn/q=sh000001,sz399006"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            text = resp.read().decode("gbk", errors="replace")
    except Exception as e:
        logging.warning("腾讯指数行情请求失败: %s", e)
        return None
    lines = [ln for ln in text.strip().split("\n") if ln.strip() and '="' in ln]
    keys = ("000001.SH", "399006.SZ")
    out = {}
    for i, line in enumerate(lines[:2]):
        try:
            body = line.split('="', 1)[1].strip().strip('";')
            parts = body.split("~")
            if len(parts) < 5:
                continue
            price = float(parts[3])
            pre = float(parts[4])
            if price <= 0 or pre <= 0 or not math.isfinite(price) or not math.isfinite(pre):
                continue
            pct = (price - pre) / pre * 100.0
            out[keys[i]] = {"close": price, "pct_chg": pct}
        except Exception:
            continue
    return out if len(out) == 2 else None


def _series_or_dict_to_idx_dict(row):
    """统一为 format_idx 可用的 dict。"""
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    try:
        d = row.to_dict() if hasattr(row, "to_dict") else dict(row)
        return d
    except Exception:
        return None


def fetch_dashboard_indices_safe():
    now = time.time()
    if "dash_idx_cache" in st.session_state:
        cache_time, data = st.session_state["dash_idx_cache"]
        if now - cache_time < 45:
            return data

    data = _fetch_tencent_indices_sync()
    if data is not None:
        data = (data.get("000001.SH"), data.get("399006.SZ"))
    else:
        try:
            sz = _series_or_dict_to_idx_dict(get_index_latest_from_daily_data("000001.SH"))
            cy = _series_or_dict_to_idx_dict(get_index_latest_from_daily_data("399006.SZ"))
            data = (sz, cy)
        except Exception as e:
            logging.warning("fetch_dashboard_indices_safe DuckDB 指数兜底失败: %s", e)
            data = (None, None)

    st.session_state["dash_idx_cache"] = (now, data)
    return data


def fetch_global_board_safe(ttl_sec=60):
    """外盘看板数据（session 缓存；任何异常返回 None → 卡片显示占位）。"""
    now = time.time()
    if "dash_global_cache" in st.session_state:
        cache_time, data = st.session_state["dash_global_cache"]
        if now - cache_time < ttl_sec:
            return data
    try:
        from data.global_market_quotes import fetch_global_board

        data = fetch_global_board()
    except Exception as e:
        logging.warning("外盘看板取数失败（顶部卡片降级）: %s", e)
        data = None
    st.session_state["dash_global_cache"] = (now, data)
    return data

def _fmt_pct_html(pct):
    """涨跌幅 HTML（红涨绿跌；None → 灰色 —）。"""
    try:
        if pct is None:
            return "<span style='color:#94a3b8;'>—</span>"
        v = float(pct)
        c = "#ef4444" if v > 0 else ("#10b981" if v < 0 else "#64748b")
        return f"<span style='color:{c}; font-weight:700;'>{v:+.2f}%</span>"
    except (TypeError, ValueError):
        return "<span style='color:#94a3b8;'>—</span>"


def _global_card_html(title, badge, items):
    """外盘/黄金卡：标题 + 市场状态徽标 + 每项「名称 数值 涨跌%」。"""
    rows = []
    for it in items or []:
        close = it.get("close")
        try:
            cv = f"{float(close):,.{int(it.get('digits') or 2)}f}"
        except (TypeError, ValueError):
            cv = "—"
        src = it.get("source") or ""
        src_note = " <span style='font-size:0.75em; color:#f59e0b;'>现货</span>" if src == "eastmoney_spot" else ""
        rows.append(
            f"<div style='display:flex; justify-content:space-between; align-items:baseline; margin-top:2px;'>"
            f"<span style='color:#64748b; font-size:0.82em;'>{it.get('label', '')}{src_note}</span>"
            f"<span style='font-weight:700; font-size:1.02em; color:#0f172a;'>{cv} {_fmt_pct_html(it.get('pct_chg'))}</span></div>"
        )
    if not rows:
        rows.append("<div style='color:#94a3b8; font-size:0.85em; margin-top:6px;'>行情不可达</div>")
    return (
        "<div class='metric-card' style='background:white; border-left:4px solid #e2e8f0; color:#1e293b;'>"
        f"<div class='metric-title' style='color:#64748b;'>{title}"
        f"<span style='margin-left:6px; font-size:0.85em;'>{badge}</span></div>"
        f"{''.join(rows)}</div>"
    )


def _sentiment_banner_html(sent):
    """「隔夜→今日 A 股情绪」联动条。仅提示，不参与选股/风控。"""
    lv = (sent or {}).get("level") or "unknown"
    text = (sent or {}).get("text") or "外围情绪待获取"
    palette = {
        "warm":    ("#fef2f2", "#fecaca", "#dc2626"),
        "cold":    ("#f0fdf4", "#bbf7d0", "#16a34a"),
        "neutral": ("#f8fafc", "#e2e8f0", "#64748b"),
        "unknown": ("#f8fafc", "#e2e8f0", "#94a3b8"),
    }
    bg, bd, fg = palette.get(lv, palette["unknown"])
    hint = {
        "warm": "隔夜外围风险偏好回升，可适度积极，仍需看 A 股自身量能与板块承接",
        "cold": "隔夜外围避险情绪升温，注意开盘分歧与高位股回撤，轻仓等待企稳",
        "neutral": "隔夜外围无显著方向，按既有大盘环境（Regime）纪律执行",
        "unknown": "外盘数据暂不可达，按既有纪律执行，勿因未知情绪改动作战计划",
    }.get(lv, "")
    return (
        f"<div style='background:{bg}; border:1px solid {bd}; border-radius:8px; padding:8px 12px; "
        f"margin:4px 0 2px 0; display:flex; align-items:baseline; gap:8px; flex-wrap:wrap;'>"
        f"<span style='display:inline-block; width:9px; height:9px; border-radius:50%; background:{fg};'></span>"
        f"<span style='font-weight:700; color:{fg}; font-size:0.95em;'>{text}</span>"
        f"<span style='color:#64748b; font-size:0.82em;'>· 隔夜→今日 A 股联动提示（仅供参考，不参与选股与风控）</span>"
        f"<span style='color:#94a3b8; font-size:0.80em;'>· {hint}</span>"
        f"</div>"
    )


def render_top_dashboard(p1_count, p1_fallback_date=None):
    safe_p1_count = str(p1_count) if p1_count is not None else "0"
    # [V26.88+9-29 ST-P0-10] 当日 P1 缓存空、走 fallback 时显示旧日标记，避免误读为「今日 0 只」
    _fb_note = ""
    if p1_fallback_date:
        _fb_date_human = f"{str(p1_fallback_date)[:4]}-{str(p1_fallback_date)[4:6]}-{str(p1_fallback_date)[6:]}"
        _fb_note = f" <span style='font-size:0.55em; color:#f59e0b; font-weight:600;'>↩︎ {_fb_date_human} 缓存</span>"
    sz, cy = fetch_dashboard_indices_safe()
    gboard = fetch_global_board_safe()
    
    def format_idx(idx_data):
        if idx_data is None: return "---", ""
        try:
            pct = float(idx_data.get('pct_chg', 0))
            close_val = float(idx_data.get('close', 0))
            color = "color: #ef4444;" if pct > 0 else "color: #10b981;"
            return f"{close_val:.2f}", f"<span style='{color}'>{pct:+.2f}%</span>"
        except Exception as e:
            logging.debug(f"format_idx 解析指数数据异常: {e}")
            return "---", ""
            
    sz_val, sz_pct = format_idx(sz)
    cy_val, cy_pct = format_idx(cy)

    def _simple_card(col, title, val, pct, accent="#e2e8f0"):
        with col:
            st.markdown(f"<div class='metric-card' style='background:white; border-left:4px solid {accent}; color:#1e293b;'><div class='metric-title' style='color:#64748b;'>{title}</div><div class='metric-value'>{val} <span style='font-size:0.6em'>{pct}</span></div></div>", unsafe_allow_html=True)

    def _board_group(key):
        if not gboard:
            return {"title": "", "open": False, "items": []}
        return (gboard.get("groups") or {}).get(key) or {"title": "", "open": False, "items": []}

    us_g = _board_group("us")
    asia_g = _board_group("asia")
    gold_g = _board_group("gold")

    def _badge(open_):
        if gboard is None:
            return "<span style='color:#94a3b8;'>· 取数失败</span>"
        if gboard.get("stale"):
            at = str(gboard.get("_saved_at") or gboard.get("at") or "")
            return f"<span style='color:#f59e0b;'>↩︎ {at} 快照</span>"
        return ("<span style='color:#10b981;'>● 交易中</span>"
                if open_ else "<span style='color:#94a3b8;'>○ 休市/昨收</span>")

    col1, col2, col3, col4, col5, col6 = st.columns([1, 1, 1.35, 1.2, 1.35, 0.95])
    _simple_card(col1, "上证指数", sz_val, sz_pct)
    _simple_card(col2, "创业板指", cy_val, cy_pct)
    with col3:
        st.markdown(_global_card_html(us_g.get("title") or "纳指", _badge(us_g.get("open")), us_g.get("items")), unsafe_allow_html=True)
    with col4:
        st.markdown(_global_card_html("日韩", _badge(asia_g.get("open")), asia_g.get("items")), unsafe_allow_html=True)
    with col5:
        st.markdown(_global_card_html("黄金", _badge(gold_g.get("open")), gold_g.get("items")), unsafe_allow_html=True)
    with col6:
        st.markdown(f"<div class='metric-card' style='background:white; border-left:4px solid #3b82f6; color:#1e293b;'><div class='metric-title' style='color:#64748b;'>底仓锁定数量 (P1)</div><div class='metric-value' style='color:#3b82f6;'>{safe_p1_count} 只{_fb_note}</div></div>", unsafe_allow_html=True)
    if gboard:
        st.markdown(_sentiment_banner_html(gboard.get("sentiment")), unsafe_allow_html=True)
        if gboard.get("stale"):
            st.caption(f"⚠️ 外盘实时源暂不可达，展示最近成功快照（{gboard.get('_saved_at', gboard.get('at', ''))}）· 多源：Yahoo Finance / 腾讯 / 东方财富，证书链失败自动降级重试 · 快照仅展示，不参与 A 股选股与风控。")
        else:
            st.caption(f"外盘行情（Yahoo Finance / 腾讯 / 东方财富 多源自动降级）· 取数 {gboard.get('at', '')} · 纳指双口径：期货 NQ 近 23 小时交易（A 股盘中即实时盘前方向，常规时段与现货同步）＋综合现货（仅美股常规时段更新，白天显示最近收盘，时间戳为美东 ET）。日韩为亚洲时段现货；黄金 COMEX 美元/盎司、沪金 元/克。隔夜情绪仅提示，不参与 A 股选股与风控。")

def _normalize_name_for_display(name):
    return normalize_stock_display_name(name)

# 🎨 修复1：抛弃依赖 '+' 号的字符串判断，采用直接纯数字大小比较
def _color_pct(val):
    try:
        v = float(val)
        if v > 0: return 'color: #ef4444; font-weight: bold;'
        if v < 0: return 'color: #10b981; font-weight: bold;'
    except (TypeError, ValueError) as e:
        logging.debug(f"_color_pct 数值解析失败: {e}")
    return ''

def _color_nature(val):
    val_str = str(val)
    if '烈马' in val_str: return 'color: #ef4444; font-weight: bold;'
    if '慢牛' in val_str or '基石' in val_str: return 'color: #3b82f6; font-weight: bold;'
    return ''

def show_pool(col, title, key, data, display_cols=None, search_query="", empty_msg="等待雷达扫描..."):
    with col:
        if not data:
            st.markdown(f"#### {title} (0)")
            st.info(empty_msg)
            return

        filtered_list = []
        for row in data:
            c_code = str(row.get("代码", ""))
            c_name = str(row.get("名称", ""))
            if search_query and (search_query not in c_code and search_query not in c_name):
                continue
            filtered_list.append(row)
        
        st.markdown(f"#### {title} ({len(filtered_list)})")
        if not filtered_list:
            st.warning("⚠️ 未找到匹配标的")
            return

        if display_cols:
            clean_list = [{k: row.get(k, "") for k in display_cols if k in row} for row in filtered_list]
            df = pd.DataFrame(clean_list)
            cols_order = [c for c in display_cols if c in df.columns]
        else:
            df = pd.DataFrame(filtered_list)
            base_cols = ['代码', '名称', '现价', '综合分', '战法', '涨幅', '连板', '机构', '量比', '真换手', '集中度']
            cols_order = [c for c in base_cols if c in df.columns]
            for c in df.columns:
                if c not in cols_order and c != '建议仓位': cols_order.append(c)

        num_cols = ['涨幅', '现价', '量比', '真换手', '集中度', '综合分', '连板', '机构']
        for c in df.columns:
            if c in num_cols:
                df[c] = pd.to_numeric(df[c].astype(str).replace(['%', '\\+', '＋', ','], '', regex=True), errors='coerce')

        def highlight_fn(df_to_style):
            styles = pd.DataFrame('', index=df_to_style.index, columns=df_to_style.columns)
            for i in range(len(df_to_style)):
                row = df_to_style.iloc[i]
                try:
                    score = float(row.get('综合分', 0))
                except (TypeError, ValueError):
                    score = 0
                try:
                    pct = float(row.get('涨幅', 0))
                except (TypeError, ValueError):
                    pct = 0
                nature_str = str(row.get('股性', ''))
                
                if score >= 135: row_style = 'color: #7e22ce; font-weight: 900; font-size: 1.05em;' 
                elif score >= 120: row_style = 'color: #dc2626; font-weight: bold;' 
                elif score >= 110: row_style = 'color: #2563eb; font-weight: bold;' 
                else: row_style = 'color: #d97706; font-weight: 500;' 
                styles.iloc[i, :] = row_style
                
                if pct < 0:
                    green_style = 'color: #10b981; font-weight: 600;' 
                    for col_name in ['代码', '名称', '涨幅', '现价']:
                        if col_name in styles.columns: styles.loc[df_to_style.index[i], col_name] = green_style

                if '股性' in styles.columns:
                    if '烈马' in nature_str: styles.loc[df_to_style.index[i], '股性'] = 'color: #ef4444; font-weight: bold;'
                    elif '慢牛' in nature_str or '基石' in nature_str: styles.loc[df_to_style.index[i], '股性'] = 'color: #3b82f6; font-weight: bold;'
            return styles

        col_cfg = {
            "综合分": st.column_config.NumberColumn(format="%.2f"), 
            "涨幅": st.column_config.NumberColumn(format="%.2f%%"), 
            "真换手": st.column_config.NumberColumn(format="%.1f%%"), 
            "集中度": st.column_config.NumberColumn(format="%.1f"), 
            "现价": st.column_config.NumberColumn(format="%.2f"), 
            "量比": st.column_config.NumberColumn(format="%.1f"),
            "连板": st.column_config.NumberColumn(format="%d"),
            "机构": st.column_config.NumberColumn(format="%d")
        }
        
        _tc = [
            {"selector": "th", "props": [("text-align", "center")]},
            {"selector": "td", "props": [("text-align", "center")]},
        ]
        st.dataframe(
            df[cols_order]
            .style.set_table_styles(_tc)
            .apply(highlight_fn, axis=None)
            .map(_color_pct, subset=["涨幅"] if "涨幅" in cols_order else []),
            width="stretch",
            hide_index=True,
            column_config=col_cfg,
        )

def push_snapshot_to_mobile(scan_results, limit_up_count=0): 
    pass
