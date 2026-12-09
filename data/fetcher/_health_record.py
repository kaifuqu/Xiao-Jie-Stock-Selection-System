# -*- coding: utf-8 -*-
"""
data/fetcher/_health_record.py
原 data/data_fetcher.py L2010-L2088（V26.88 拆分）

【职责】
- 接口健康账本常量（_DOWNLOAD_HEALTH_MAX_DAYS / CRITICAL_FETCH）
- 接口健康账本落盘（_record_download_health）

【公开 API】
- CRITICAL_FETCH（critical 接口集合：daily_basic / daily / daily_basic_retry）

【跨文件依赖】
- 仅标准库（json / os / logging / datetime）
- core.runtime_data_paths（lazy）
"""
import json as _json_mod
import logging
import os
from typing import Any, Dict

import pandas as pd

logging.basicConfig(level=logging.INFO, format='%(asctime)s [数据管道] %(message)s')

# download_health.json 保留天数
_DOWNLOAD_HEALTH_MAX_DAYS = 30

# critical 接口集合：失败则整日生肉失败。
CRITICAL_FETCH = frozenset({"daily_basic", "daily", "daily_basic_retry"})


# ============================================================================
# 三态数据质量（ok / degraded / failed）
# ============================================================================
# 【2026-11-13】为什么需要这一层：
#   当晚 P1/P5 期间 HiThink 全线 TLS 握手失败，涨停池熔断后记成 0 只，
#   整条流程照常跑完并标 ok —— 交易决策缺了一整路情绪信号，却没有任何地方记录。
#
# 【为什么判据必须取「最终 df」而不是 fetch_results】
#   fetch_results 里 limit_list / kpl_list / resume 只是执行标记：
#       fetch_results["limit_list"] = pd.DataFrame({"att": [1]})
#   恒为 1 行，无论涨停池实际取到 0 只还是 200 只。真实账本里 limit_list
#   连续三天都是 ok=True rows=1，对情绪类接口完全不具备判别力。
#   所以这里一律看「产出 df 里该特征组是否整组为 NULL」。
#
# 【为什么不把两融(margin_detail)计入】
#   两融数据通常 T+1 才完整，19:45 时取不到是常态。计入会导致每天误报降级。
#   forecast（业绩预告）同理，多数交易日本就为空。
#
# 级别含义：
#   failed   = 行情缺失，算不出任何信号（严重于"没信号"）→ 不得标 ok
#   degraded = 行情在，但某个特征组整组为 NULL，信号维度残缺 → 不得标 ok
#   ok       = 关键特征组都有供数
QUALITY_GROUPS = (
    # (key, 中文名, 判据列（任一列有非空值即视为该组有供数）, 缺失级别)
    ("quote",     "行情",   ("close", "vol"),              "failed"),
    ("adj",       "复权",   ("adj_factor",),               "degraded"),
    ("valuation", "估值",   ("circ_mv", "pe_ttm"),         "degraded"),
    ("fundflow",  "资金流", ("net_main_amount",),          "degraded"),
    ("chip",      "筹码",   ("winner_rate", "cost_50th"),  "degraded"),
    ("mood",      "情绪",   ("limit_times", "strth"),      "degraded"),
)

_QUALITY_STATUS_RANK = {"ok": 0, "degraded": 1, "failed": 2}


def assess_frame_quality(
    trade_date: str,
    df: "pd.DataFrame",
    fetch_errors: Dict[str, str] = None,
) -> Dict[str, Any]:
    """把一天的取数结果归为 ok / degraded / failed 三态（纯函数，不落盘）。

    返回：{"date", "status", "reasons": [...], "groups": {...}, "rows"}
    """
    errors = dict(fetch_errors or {})

    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return {
            "date": str(trade_date),
            "status": "failed",
            "reasons": ["取数结果为空（df 为空），当日无法产出任何信号"],
            "groups": {},
            "rows": 0,
        }

    n = int(len(df))
    reasons: list = []
    groups: Dict[str, Any] = {}
    worst = "ok"

    def _raise_to(level: str) -> None:
        nonlocal worst
        if _QUALITY_STATUS_RANK[level] > _QUALITY_STATUS_RANK[worst]:
            worst = level

    for key, label, cols, severity in QUALITY_GROUPS:
        present = [c for c in cols if c in df.columns]
        if not present:
            groups[key] = {"label": label, "status": "missing", "nonnull": 0, "rows": n}
            reasons.append(f"{label}：列 {', '.join(cols)} 均不存在")
            _raise_to(severity)
            continue

        nonnull = 0
        for c in present:
            try:
                nonnull = max(nonnull, int(df[c].notna().sum()))
            except Exception:
                continue

        if nonnull <= 0:
            groups[key] = {"label": label, "status": "missing", "nonnull": 0, "rows": n}
            reasons.append(
                f"{label}：整组为 NULL（{', '.join(present)} 全空），数据源本轮未供数"
            )
            _raise_to(severity)
        elif key == "quote" and nonnull < max(1, int(0.5 * n)):
            groups[key] = {"label": label, "status": "partial", "nonnull": nonnull, "rows": n}
            reasons.append(f"{label}：仅 {nonnull}/{n} 行有值（不足 50%），疑似半量供数")
            _raise_to("failed")
        else:
            groups[key] = {"label": label, "status": "ok", "nonnull": nonnull, "rows": n}

    # 显式异常：只用于补充说明，级别已由上面的 df 判据决定。
    # （某个接口抛错但 df 仍有值，说明兜底成功，不必降级。）
    if errors:
        hit = [k for k in errors if k in {
            "limit_list", "kpl_list", "resume", "moneyflow", "cyq_perf", "adj_factor"
        }]
        if hit:
            reasons.append("相关接口异常：" + ", ".join(sorted(hit)))

    return {
        "date": str(trade_date),
        "status": worst,
        "reasons": reasons,
        "groups": groups,
        "rows": n,
    }


def _load_day_frame_for_quality(trade_date: str) -> "pd.DataFrame":
    """从库内取某交易日的特征组判据列，供"事后补判质量"使用。

    【V32.2 2026-12-02】为什么需要这条路径：
      quality 账本原先只在 `_record_download_health` 里写，而那条路径只在
      **真的发起下载**时才走。以下三种情况都不会经过它，于是账本没有当日记录：
        ① 19:45 晚间链走「库内已是最新 → 跳过拉取」；
        ② 断点续传把「已在库」的交易日直接跳过；
        ③ 08:50 早盘补位发现晚间已同步成功 → 整段跳过。
      而 19:55 的 P1、20:05 的 P5 都要读当日 quality 来决定标 ok 还是 degraded。
      结果就是：数据明明完整躺在库里，P1 却被判成 degraded 并写
      `last_p1_degraded_reasons="当日无数据质量记录"`，`last_p1_ok_bj_date`
      连续多日推进不了 —— 下游 09:26/盘中 P2~P5 全部退回旧池。
    这里用「库里真实存在的当日数据」重算一次同口径判定，让状态由事实决定，
    而不是由「今天有没有走下载」这条过程决定。
    """
    d8 = str(trade_date or "").replace("-", "")[:8]
    if len(d8) != 8 or not d8.isdigit():
        return pd.DataFrame()
    dash = f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"
    con = None
    owned = False
    try:
        # ① 进程内单例（daemon 运行时通常就是写单例，零额外锁开销）
        try:
            from data.db_core import get_read_conn_singleton

            con = get_read_conn_singleton(max_wait_sec=5.0)
        except Exception:
            con = None
        # ② 单例不可用（如独立进程 + daemon 独占写锁）→ 原生只读直连。
        #    没有这一层，补判链路在「非 daemon 进程」里永远返回空 DataFrame，
        #    等于把「读不到」伪装成「库里没数据」，退回 unknown 判降级的老路。
        if con is None:
            try:
                import duckdb

                from data.db_core import get_duckdb_path

                con = duckdb.connect(get_duckdb_path(), read_only=True)
                owned = True
            except Exception as e:
                logging.debug("补判质量：只读直连失败 day=%s: %s", d8, e)
                con = None
        if con is None:
            return pd.DataFrame()
        have = {
            str(r[0])
            for r in con.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = 'daily_data'"
            ).fetchall()
        }
        if not have:
            return pd.DataFrame()
        wanted: list = []
        for _k, _label, cols, _sev in QUALITY_GROUPS:
            for c in cols:
                if c in have and c not in wanted:
                    wanted.append(c)
        if not wanted:
            return pd.DataFrame()
        sql = (
            "SELECT "
            + ", ".join(f'"{c}"' for c in wanted)
            + " FROM daily_data WHERE trade_date IN (?, ?)"
        )
        df = con.execute(sql, [dash, d8]).fetchdf()
        return df if isinstance(df, pd.DataFrame) else pd.DataFrame()
    except Exception as e:
        logging.debug("按库内数据补判质量失败 day=%s: %s", d8, e)
        return pd.DataFrame()
    finally:
        if owned and con is not None:
            try:
                con.close()
            except Exception:
                pass


def ensure_day_quality_record(trade_date: str, *, persist: bool = True) -> Dict[str, Any]:
    """保证某交易日有质量记录：账本没有就用库内真实数据补判并落盘。

    返回该日的 quality dict（补不出来时返回 {}，调用方仍须按 unknown 处理）。
    这是「状态由事实决定」的唯一入口 —— 所有需要读当日质量的调用方都应先走这里。
    """
    d8 = str(trade_date or "").replace("-", "")[:8]
    existing = read_day_quality(d8)
    if str(existing.get("status") or "").strip():
        return existing
    df = _load_day_frame_for_quality(d8)
    if df is None or df.empty:
        return {}
    try:
        quality = assess_frame_quality(d8, df, {})
    except Exception as e:
        logging.debug("补判质量异常 day=%s: %s", d8, e)
        return {}
    quality["source"] = "DB_BACKFILL"
    quality["note"] = "账本无当日记录（未走下载路径），按库内数据补判"
    if persist:
        try:
            _record_download_health(d8, {}, {}, quality=quality, preserve_apis=True)
        except Exception as e:
            logging.debug("补判质量落盘失败 day=%s: %s", d8, e)
    return quality


def read_day_quality(trade_date: str) -> Dict[str, Any]:
    """读某交易日的三态质量判定。读不到返回 {}（调用方须按 unknown 处理，不得当 ok）。"""
    try:
        from core.runtime_data_paths import path_download_health_json

        with open(path_download_health_json(), "r", encoding="utf-8") as fh:
            doc = _json_mod.load(fh)
    except Exception:
        return {}

    target = str(trade_date or "").replace("-", "")[:8]
    for entry in reversed(doc.get("entries") or []):
        if str(entry.get("date") or "") == target:
            return dict(entry.get("quality") or {})
    return {}


def _record_download_health(
    trade_date: str,
    fetch_results: Dict[str, Any],
    fetch_errors: Dict[str, str],
    quality: Dict[str, Any] = None,
    preserve_apis: bool = False,
) -> None:
    """【V26.88+10-1 ST-DL-N3】落盘接口健康账本。

    结构：{"entries": [{"date": "20261001", "ts": "2026-10-01T18:00:00",
             "apis": [{"name": "cyq_perf", "ok": false, "rows": 0,
                       "error": "timeout", "critical": false}, ...],
             "quality": {"status": "degraded", "reasons": [...], "groups": {...}}}, ...]}

    quality 为 2026-11-13 新增的三态判定（见 assess_frame_quality）。
    apis[].rows 对 limit_list / kpl_list / resume 无参考价值（取数层写的是执行占位，
    恒为 1 行），判别一律看 quality.groups。
    """
    try:
        from core.runtime_data_paths import path_download_health_json
        path = path_download_health_json()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                doc = _json_mod.load(fh)
        else:
            doc = {"entries": []}
    except Exception:
        doc = {"entries": []}

    from datetime import datetime as _dt
    entry = {
        "date": trade_date,
        "ts": _dt.now().isoformat(timespec="seconds"),
        "apis": [],
    }
    for name, df in fetch_results.items():
        ok = df is not None and not (isinstance(df, pd.DataFrame) and df.empty)
        rows = int(len(df)) if isinstance(df, pd.DataFrame) else 0
        err = fetch_errors.get(name) or None
        entry["apis"].append({
            "name": name,
            "ok": bool(ok),
            "rows": rows,
            "error": err,
            "critical": name in CRITICAL_FETCH,
        })
    # 【V26.88+10-1 ST-DL-N3】补齐「失败但完全没进入 fetch_results」的接口
    recorded_names = {a["name"] for a in entry["apis"]}
    for err_name, err_msg in fetch_errors.items():
        if err_name not in recorded_names:
            entry["apis"].append({
                "name": err_name,
                "ok": False,
                "rows": 0,
                "error": err_msg,
                "critical": err_name in CRITICAL_FETCH,
            })
    # 【P1-5 2026-11-14】daily 主接口退化归一：自 11-05 起 Tushare daily(ts_code 分块)
    # 持续返回空、由 daily_by_date 整日回退兜底（数据本身完整）。原健康账本仍记
    # daily ok=false/critical=true，天天制造"假告警疲劳"。这里把「回退链已顶住」的
    # 情况归一为 ok=true + fallback 标注；回退也失败时保持 ok=false 不洗白。
    try:
        by_name = {a.get("name"): a for a in entry["apis"]}
        _d = by_name.get("daily")
        _bd = by_name.get("daily_by_date")
        if _d and not _d.get("ok") and _bd and _bd.get("ok") and int(_bd.get("rows") or 0) > 0:
            _d["ok"] = True
            _d["fallback"] = "daily_by_date"
            _d["note"] = "主接口(ts_code 分块)失败，已由整日回退补齐；关注 Tushare 侧恢复"
    except Exception:
        pass

    # 移除同日旧记录（重跑覆盖）
    _prev = [e for e in doc["entries"] if e.get("date") == trade_date]
    doc["entries"] = [e for e in doc["entries"] if e.get("date") != trade_date]

    # 【V32.2】补判路径（preserve_apis=True）是「账本里本来就没这一天」的情况，
    # 或者只想补写 quality：此时不能把 apis 清空成 []，否则 UI 侧「近 7 日接口
    # 健康矩阵」会凭空少掉一天本来完整的数据。
    if preserve_apis and _prev and not entry["apis"]:
        entry["apis"] = _prev[-1].get("apis") or []

    # 三态判定：本次没算就沿用同日旧结论，避免重跑时把已知的降级"洗白"成空。
    if quality is None and _prev:
        quality = _prev[-1].get("quality")
    if quality is not None:
        entry["quality"] = quality

    doc["entries"].append(entry)
    # 裁剪到最近 N 天
    if len(doc["entries"]) > _DOWNLOAD_HEALTH_MAX_DAYS:
        doc["entries"] = doc["entries"][-int(_DOWNLOAD_HEALTH_MAX_DAYS):]

    try:
        from core.runtime_data_paths import path_download_health_json
        path = path_download_health_json()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            _json_mod.dump(doc, fh, ensure_ascii=False, indent=None, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        logging.debug("download_health.json 写入失败: %s", e)