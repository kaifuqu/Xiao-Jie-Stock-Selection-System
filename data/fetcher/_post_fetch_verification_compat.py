# -*- coding: utf-8 -*-
"""data/fetcher/_post_fetch_verification_compat.py

【V26.88+10-8 兜底 shim】原计划的 ``data.fetcher._post_fetch_verification`` 子模块
从未落地 (整个工作区搜不到这 5 个函数的 def 定义), 但 ``data.fetcher.__init__`` 仍
会通过顶层 ``from … import …`` 引用它们, 一旦包被 import 整个 UI / daemon 全挂.

本模块分两档:
- **实现档 (3 个公开 API)**:  daemon/UI 实际在调 — sync_single_day / sync_recent_days /
  sync_missing_days_batch. 这 3 个走 _sync_entry 里已实现的私有函数 (_core_pipeline /
  _upsert_incremental_single_day / _upsert_incremental_days) 拼装, 把"按日下载+UPSERT"
  的完整 pipeline 包出来.
- **stub 档 (2 个公开 API + 6 个私有符号)**:  run_post_fetch_verification / sync_history
  以及 6 个登记在 _LAZY_SYMBOL_MAP 里的私有符号, 业务侧暂无调用方, 退化为 raise
  NotImplementedError 配合友好提示, 至少让包能加载, 不阻塞启动.

长期方案: 真正的"同步后验数"逻辑应在 V26.89+ 拆包时实现到位 — 届时本 shim 改为
``from ._post_fetch_verification_real import * as *`` 即可, 上层 API 不变.
"""
from __future__ import annotations

import logging
import statistics
from typing import Any, Callable, Dict, List, Optional
logger = logging.getLogger(__name__)


# ====================================================================
# 引擎层: 从 _sync_entry 借私有函数 (不重新发明, 避免与 v26 路径分叉)
# ====================================================================
# 延迟 import: _sync_entry 自身会触发 data.fetcher 顶层代码, 这里再调它会
# 形成"包初始化期 import 自身子模块"循环. 故放进函数体内 lazy 调用.
def _engine():
    """Lazy import _sync_entry 的私有函数. 返回 dict {name: callable}."""
    from data.fetcher import _sync_entry as _se
    return {
        "core_pipeline": _se._core_pipeline,
        "upsert_single_day": _se._upsert_incremental_single_day,
        "upsert_days": _se._upsert_incremental_days,
    }


# ====================================================================
# 实现档 1/3: sync_single_day — 单日同步, daemon 救场主路径
# ====================================================================
def sync_single_day(date_str: str, status_callback: Optional[Callable[[str], None]] = None,
                    row_count_out: Optional[List[int]] = None,
                    local_min_rows: Optional[int] = None,
                    **kwargs) -> bool:
    """单日同步: 走 _core_pipeline 抓生肉 + _upsert_incremental_single_day 写库.

    参数:
        date_str: 'YYYYMMDD' 格式的交易日
        status_callback: 文本日志回调 (UI 用 st.session_state / daemon 用 logger)
        row_count_out: 可选, 单元素 list. 若提供, 成功 UPSERT 时会被写入行数 (用于上层聚合).
                       失败/空生肉时不修改 — 上层可通过检查列表长度判断是否有行数.

    返回:
        True = 本日同步成功 (抓到数据且 UPSERT 成功)
        False = 本日跳过/失败 (生肉空 或 落库失败)
    """
    cb = status_callback or (lambda m: logger.info("[sync_single_day] %s", m))
    # 【V32.1 2026-12-02】本地已齐 → 直接计成功，不再把「断点续传跳过」当失败。
    # 根因：断点续传把「已在库」的交易日返回空生肉，与「数据源当日确实无数据」
    # 共用同一个 False，于是每天 08:50 早盘补位再跑一次 sync_recent_days(5) 时，
    # 4 个已齐日 + 1 个盘前尚无数据的今日 = 5/5「全部失败」，连带锁死当日 P1 重建。
    floor = int(local_min_rows) if local_min_rows else _local_row_floor()
    n_local = _local_day_rowcount(date_str)
    if n_local >= floor:
        cb(f"ℹ️ {date_str} 本地已有 {n_local} 行（门槛 {floor}），跳过下载（计为成功）")
        if row_count_out is not None:
            if not row_count_out:
                row_count_out.append(n_local)
            else:
                row_count_out[0] = n_local
        return True
    eng = _engine()
    # 关键: DataFetchCriticalError (无 token/鉴权失败) 必须**穿透**到调用方, 不静默降级
    from data.fetcher import _client as _c
    try:
        raw_df = eng["core_pipeline"](date_str, status_callback=cb)
    except _c.DataFetchCriticalError:
        cb(f"💥 {date_str} 触发 DataFetchCriticalError, 立即向上抛")
        raise
    except _c.DataFetchSkippableError as e:
        cb(f"⚠️ {date_str} 触发 DataFetchSkippableError (接口下线/无权限), 跳过本日: {e}")
        return False
    except Exception as e:
        cb(f"❌ {date_str} 生肉抓取异常: {e}")
        logger.exception("[sync_single_day] %s core_pipeline 异常", date_str)
        return False
    if raw_df is None or raw_df.empty:
        # 走到这里说明本地也不齐（否则上面已短路成成功）：本日确实没拿到数据。
        cb(
            f"⚠️ {date_str} 生肉为空且本地仅 {n_local} 行（门槛 {floor}），"
            "判为失败，等下一轮 sync 补齐"
        )
        return False
    # _upsert_incremental_single_day 期望 trade_date_str 是 'YYYY-MM-DD' 形式,
    # _core_pipeline 拿的是 'YYYYMMDD' (d8) — 转换一下
    if len(str(date_str)) == 8 and "-" not in str(date_str):
        trade_date_str = f"{str(date_str)[:4]}-{str(date_str)[4:6]}-{str(date_str)[6:]}"
    else:
        trade_date_str = str(date_str)
    try:
        ok = bool(eng["upsert_single_day"](raw_df, trade_date_str, status_callback=cb))
        if ok and row_count_out is not None and len(raw_df) > 0:
            # 用规范化前的 raw_df 行数 (UPSERT 内部会按 trade_date 二次过滤但通常一致)
            # 实际写入行数会被 _upsert_v26_layer_safe 进一步筛, 保守用 len(raw_df) 作为下限.
            if not row_count_out:
                row_count_out.append(len(raw_df))
            else:
                row_count_out[0] = len(raw_df)
        return ok
    except Exception as e:
        cb(f"❌ {date_str} UPSERT 异常: {e}")
        logger.exception("[sync_single_day] %s upsert 异常", date_str)
        return False


# ====================================================================
# 实现档 2/3: sync_recent_days — 最近 N 天同步, daemon/scan 通用入口
# ====================================================================
def sync_recent_days(
    days: int = 5,
    status_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[float], None]] = None,
    raise_on_all_days_failed: bool = True,
    **kwargs,
) -> Dict[str, List[str]]:
    """最近 N 天同步: 从 _api_trade_date_str 推最近 N 个交易日 → 逐日 sync_single_day.

    返回:
        dict {downloaded: [...], failed: [...]}
        - download: 成功同步的日期列表 (YYYYMMDD)
        - failed:   失败的日期列表

    raise_on_all_days_failed: 若全部失败是否 raise RuntimeError (daemon 期望它硬失败触发重试)
    """
    cb = status_callback or (lambda m: logger.info("[sync_recent_days] %s", m))
    # 推最近 N 个交易日
    try:
        from data.fetcher._client import _api_trade_date_str  # noqa: F401
        from data.fetcher import _client as _c
        # 用 fetch_prefer_trade_date / fetch_trade_date_fallback 拿 trade_cal
        # [V26.88+10-9 修复] _recent_trade_dates 定义在本文件 (line 221), 之前误从 _client 取导致 AttributeError
        trade_dates = _recent_trade_dates(days=days)  # 见下方辅助
    except Exception as e:
        cb(f"❌ 拉交易日历失败: {e}")
        logger.exception("[sync_recent_days] 推交易日历失败")
        if raise_on_all_days_failed:
            raise
        return {"downloaded": [], "failed": []}

    if not trade_dates:
        # 【V30.16 2026-11-05 假成功修复】交易日历为空 ≠ 今日无待办。
        # 事故：2026-11-05 20:12 Tushare 不可达 → trade_cal 返空 → 这里 return 空结果
        # → 上层看到「无 failed」→ 20:15:55 写成「晚间增量同步完成」+
        # last_sync_ok_bj_date=20261105，而 daily_data 实际缺 11-05，
        # 导致 19:55 P1 / 20:05 P5 用陈旧数据照常出票，且次日体检才暴露。
        # 现在：日历不可用按硬失败处理，绝不据此放行流水线。
        cb("❌ 最近 N 个交易日日历为空（交易日历不可用，不能视为「无待办」）")
        if raise_on_all_days_failed:
            raise RuntimeError(
                "[sync_recent_days] 交易日历为空：无法判定应同步哪些交易日，按失败处理。"
                "（禁止据此写 last_sync_ok，否则会造成「假成功」漏更）"
            )
        return {"downloaded": [], "failed": []}

    return _sync_dates_batch(
        trade_dates,
        status_callback=cb,
        progress_callback=progress_callback,
        raise_on_all_days_failed=raise_on_all_days_failed,
        label="sync_recent_days",
    )


# ====================================================================
# 实现档 3/3: sync_missing_days_batch — 缺失日批量补齐, UI/daemon 通用
# ====================================================================
def sync_missing_days_batch(
    missing_dates: List[str],
    status_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[float], None]] = None,
    **kwargs,
) -> Dict[str, List[str]]:
    """批量补齐缺失日: 逐日 sync_single_day → 聚合结果.

    返回:
        dict {downloaded: [...], failed: [...]} (两个都是 YYYYMMDD 列表)
    """
    cb = status_callback or (lambda m: logger.info("[sync_missing_days_batch] %s", m))
    if not missing_dates:
        cb("ℹ️ 无缺失日, 跳过")
        return {"downloaded": [], "failed": [], "rows": 0}
    cb(f"🔍 开始批量补齐 {len(missing_dates)} 个缺失日: {missing_dates[:5]}{'...' if len(missing_dates) > 5 else ''}")
    return _sync_dates_batch(
        list(missing_dates),
        status_callback=cb,
        progress_callback=progress_callback,
        raise_on_all_days_failed=False,
        label="sync_missing_days_batch",
    )


# ====================================================================
# 本地已齐判定（V32.1 / 2026-12-02）
# ====================================================================
# 【根因】断点续传把「已在库」的交易日返回空生肉，与「数据源当日确实无数据」
# 共用同一个 False 返回值。于是每天 08:50 早盘补位再跑 sync_recent_days(5) 时，
# 4 个已齐日 + 1 个盘前尚无数据的今日 = 5/5「全部失败」，触发 RuntimeError 与
# 三次重试，同时把当日 P1 重建挡在门外（"当日无数据质量记录" → P1 记降级）。
# 现在：下载之前先看本地行数，达到「近 15 个交易日行数中位数的 70%（下限 500 行）」
# 即认定已齐，直接计成功；只有「本地也空」的日子才算失败。
_LOCAL_ROW_FLOOR_MIN = 500
_LOCAL_ROW_FLOOR_RATIO = 0.7


def _d8(date_str: Any) -> str:
    txt = str(date_str or "").strip().replace("-", "")
    return txt[:8] if len(txt) >= 8 else ""


def _local_day_rowcounts(limit: int = 15) -> Dict[str, int]:
    """取 daily_data 最近 N 个交易日的行数。读失败返回 {}（调用方按「本地为空」处理）。"""
    try:
        from data.db_core import get_read_conn_singleton
        con = get_read_conn_singleton()
        if con is None:
            return {}
        rows = con.execute(
            "SELECT REPLACE(CAST(trade_date AS VARCHAR), '-', '') AS d8, COUNT(*) AS n "
            "FROM daily_data GROUP BY 1 ORDER BY d8 DESC LIMIT " + str(int(limit))
        ).fetchall()
    except Exception as e:
        logger.debug("[sync] 读取本地行数失败（按空处理）: %s", e)
        return {}
    out: Dict[str, int] = {}
    for r in rows or []:
        key = _d8(r[0])
        if not key:
            continue
        try:
            out[key] = int(r[1] or 0)
        except Exception:
            out[key] = 0
    return out


def _local_row_floor(counts: Optional[Dict[str, int]] = None) -> int:
    """「本地已齐」的行数门槛：max(500, 0.7 × 近 15 个交易日行数中位数)。"""
    data = _local_day_rowcounts() if counts is None else counts
    vals = [int(v) for v in (data or {}).values() if int(v) > 0]
    if not vals:
        return _LOCAL_ROW_FLOOR_MIN
    return max(_LOCAL_ROW_FLOOR_MIN, int(_LOCAL_ROW_FLOOR_RATIO * statistics.median(vals)))


def _local_day_rowcount(date_str: Any, counts: Optional[Dict[str, int]] = None) -> int:
    key = _d8(date_str)
    if not key:
        return 0
    if counts is not None and key in counts:
        return int(counts[key])
    try:
        from data.db_core import get_read_conn_singleton
        con = get_read_conn_singleton()
        if con is None:
            return 0
        row = con.execute(
            "SELECT COUNT(*) FROM daily_data "
            "WHERE REPLACE(CAST(trade_date AS VARCHAR), '-', '') = ?", [key]
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception as e:
        logger.debug("[sync] 读取 %s 本地行数失败（按空处理）: %s", key, e)
        return 0


# ====================================================================
# 共享辅助: 逐日同步 + 进度回调
# ====================================================================
def _sync_dates_batch(
    trade_dates: List[str],
    status_callback: Callable[[str], None],
    progress_callback: Optional[Callable[[float], None]],
    raise_on_all_days_failed: bool,
    label: str,
) -> Dict[str, Any]:
    downloaded: List[str] = []
    already: List[str] = []
    failed: List[str] = []
    total = len(trade_dates)
    total_rows = 0
    # 【V32.1 2026-12-02】一次取回本地行数快照，逐日判定「已齐 / 待补」，
    # 避免每天早盘把已齐日重复判成失败。
    local_counts = _local_day_rowcounts()
    floor = _local_row_floor(local_counts)
    for i, d in enumerate(trade_dates):
        row_count_holder: List[int] = []  # 单元素 list, sync_single_day 会写入
        n_local = _local_day_rowcount(d, counts=local_counts)
        if n_local >= floor:
            already.append(d)
            status_callback(
                f"ℹ️ {d} 本地已有 {n_local} 行（门槛 {floor}），跳过下载（计为成功）"
            )
        else:
            try:
                ok = sync_single_day(
                    d,
                    status_callback=status_callback,
                    row_count_out=row_count_holder,
                    local_min_rows=floor,
                )
            except Exception as e:
                ok = False
                status_callback(f"❌ {d} 同步异常: {e}")
                logger.exception("[%s] %s 异常", label, d)
            if ok:
                downloaded.append(d)
                if row_count_holder:
                    total_rows += row_count_holder[0]
            else:
                failed.append(d)
        if progress_callback:
            try:
                progress_callback((i + 1) / max(total, 1))
            except Exception:
                pass
    # 【V32.1】只有「既没同步到、本地也没有」才算全败；本地已齐不算失败。
    if raise_on_all_days_failed and total > 0 and not downloaded and not already:
        msg = f"[{label}] {total} 个交易日全部失败（本地无数据且下载失败）: {failed}"
        status_callback(f"❌ {msg}")
        raise RuntimeError(msg)
    if failed:
        status_callback(
            f"⚠️ [{label}] 完成（部分失败）: 新同步 {len(downloaded)} / 本地已齐 {len(already)} / "
            f"失败 {len(failed)} / 共 {total} / 写入 {total_rows:,} 行 | 失败日={failed}"
        )
    else:
        status_callback(
            f"✅ [{label}] 完成: 成功 {len(downloaded)}（含本地已齐 {len(already)}）/ "
            f"失败 0 / 共 {total} / 写入 {total_rows:,} 行"
        )
    return {"downloaded": downloaded, "already": already, "failed": failed, "rows": total_rows}


# ====================================================================
# 工具: 给 sync_recent_days 推最近 N 个交易日 (依赖 _client 的 _norm_cal_date_8)
# ====================================================================
def _recent_trade_dates(days: int) -> List[str]:
    """推最近 N 个交易日（按日期升序）。

    【V32.1 2026-12-02】两处口径修正：
    1) 用北京时间，而不是本机裸时间（daemon 曾按本地日算窗口，时区漂移即错日）；
    2) 盘前/盘中不纳入「今天」——daily_basic 要收盘后才供数，纳入只会造成
       「当日必空 → 全失败」的假告警（08:50 早盘补位每天都会踩这条）。
       与 check_data_completeness 口径一致：>=16:00 才把当日纳入。
    """
    from datetime import timedelta
    from data.fetcher._client import _norm_cal_date_8, _now_bj_naive
    try:
        # [V26.88+10-9 修复] _client 实际提供的是 _ensure_pro_initialized() (PEP 562 __getattr__)
        from data.fetcher._client import _ensure_pro_initialized
        pro = _ensure_pro_initialized()
        now = _now_bj_naive()
        end_dt = now if now.hour >= 16 else now - timedelta(days=1)
        start_dt = end_dt - timedelta(days=days * 2 + 5)
        end = end_dt.strftime("%Y%m%d")
        start = start_dt.strftime("%Y%m%d")
        df = pro.trade_cal(exchange="SSE", start_date=start, end_date=end,
                           is_open="1", fields="cal_date")
        if df is None or df.empty:
            return []
        dates = sorted([_norm_cal_date_8(str(x)) for x in df["cal_date"].tolist()])
        dates = [d for d in dates if d <= end]
        return dates[-days:] if len(dates) > days else dates
    except Exception as e:
        logger.warning("[sync_recent_days] tushare trade_cal 拉取失败, 退化为无交易列表: %s", e)
        return []


# ====================================================================
# stub 档: run_post_fetch_verification / sync_history + 6 个私有符号
# ====================================================================
def run_post_fetch_verification(*args, **kwargs):
    raise NotImplementedError(
        "[data.fetcher] run_post_fetch_verification 尚未实现. "
        "原计划在 data/fetcher/_post_fetch_verification.py 落地, V26.88+10-8 兜底 shim 暂未接业务. "
        "数据底座的【同步后验数】流程会受影响, 但完整性检查 (check_data_completeness) 不依赖此函数."
    )


def sync_history(*args, **kwargs):
    raise NotImplementedError(
        "[data.fetcher] sync_history 尚未实现. "
        "如需历史数据同步, 请用 sync_recent_days / sync_missing_days_batch 走 daemon 流程, "
        "或在 V26.89+ 补齐 _post_fetch_verification 模块."
    )


def _make_stub(attr_name: str):
    def _stub(*args, **kwargs):
        raise NotImplementedError(
            f"[data.fetcher] 私有符号 {attr_name} 来自未落地的 _post_fetch_verification 模块, "
            f"data.fetcher 包的 __init__ 暂时无法 re-export. 业务侧如需, 请先在 V26.89+ 拆包."
        )
    _stub.__name__ = attr_name
    _stub.__qualname__ = attr_name
    return _stub


_persist_partial_raw = _make_stub("_persist_partial_raw")
_consume_partial_raw = _make_stub("_consume_partial_raw")
_notify_data_sync_alert = _make_stub("_notify_data_sync_alert")
_v26_normalize_trade_date = _make_stub("_v26_normalize_trade_date")
_save_v26_layer_tables = _make_stub("_save_v26_layer_tables")


class _PARTIAL_DIR:
    """占位: 真实 _post_fetch_verification 应暴露一个 Path 对象; 此处给个 None 替身."""

    def __getattr__(self, name):
        return None

    def __fspath__(self):
        return ""


_PARTIAL_DIR = _PARTIAL_DIR()


__all__ = [
    # 公开 (3 个实现 + 2 个 stub)
    "run_post_fetch_verification",
    "sync_history",
    "sync_recent_days",
    "sync_single_day",
    "sync_missing_days_batch",
    # 私有 (与 _LAZY_SYMBOL_MAP 一致)
    "_persist_partial_raw",
    "_consume_partial_raw",
    "_notify_data_sync_alert",
    "_v26_normalize_trade_date",
    "_save_v26_layer_tables",
    "_PARTIAL_DIR",
]
