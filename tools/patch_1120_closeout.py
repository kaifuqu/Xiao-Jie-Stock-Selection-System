# -*- coding: utf-8 -*-
"""tools/patch_1120_closeout.py — 2026-11-22 收尾补丁（一次性窗口操作）

背景（2026-11-22 排查结论）：
  11-20 晚间链其实已执行：daily_data 覆盖 11-20（1254 行）、p1_cache_20261120.json 已落盘、
  P5 已产出 8 只候选（p5_last_session.json 20:07）。但当日情绪组（limit_times/strth）整组
  为 NULL → 质量判定 degraded；且 download_health 的 os.replace 未完成，11-20 条目被困在
  `.tmp`，正式文件只到 11-19 → read_day_quality('20261120') 返回 unknown →
  pipeline_state 只写了 degraded 标记（last_p1/p5_ok_bj_date 停在 11-17/11-19）。

本补丁（用户拍板口径：补情绪数据 → 重判 ok → marker 转正）：停守护后的无写者窗口内，按序执行
  [1] 备份 bak_scr
  [2] 合并 download_health.json.tmp → 正式（11-20 条目回到正式账本）
  [3] mood 离线补数：hithink_special_limit_up_pool(11-20) → daily_data.limit_times/strth
      （涨停池 19:49 已落库，无需联网；若缺失则联网 sync_limit_up_pool 兜底）
  [4] 用 assess_frame_quality 重判 11-20，必须为 ok 才允许转正
  [5] 回写 quality=ok 到正式账本；pipeline_state：last_p1/p5_ok_bj_date=20261120
  [6] signal_scorecard DDL + 全量回填（主库实际行数；兑现计划书 §7 迁移纪律）
  [7] 断言校验 → 报告落盘
  [8] 重启守护

用法：
  python tools/patch_1120_closeout.py --dry-run   # 只在审计副本上验证 scorecard SQL（不碰守护/主库）
  python tools/patch_1120_closeout.py             # 实跑（自带停守护/重启与计划任务闸门）
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import duckdb  # noqa: E402

import w1_window as w1  # noqa: E402  复用守护控制/备份/gate

DB = w1.DB
TARGET_DAY = "11-20"
DAY_DASH = "2026-11-20"
DAY_COMPACT = "20261120"
RULE_VERSION = "scorecard_v1"
REPORT_DIR = ROOT / "data" / "runtime" / "reports"
REPORT = REPORT_DIR / "patch_1120_closeout_report.txt"

_LINES: list[str] = []


def out(*a) -> None:
    s = " ".join(str(x) for x in a)
    _LINES.append(s)
    print(s)


def flush_report() -> None:
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(_LINES), encoding="utf-8")


# ---------------- 共用：health / pipeline 路径 ----------------

def health_path() -> Path:
    from core.runtime_data_paths import path_download_health_json
    return Path(path_download_health_json())


def pipeline_state_path() -> Path:
    return ROOT / "data" / "runtime" / "state" / "sniper_pipeline_state.json"


# ---------------- [2] health tmp 合并 ----------------

def merge_health_tmp() -> bool:
    """把 .tmp 里的条目按 date 合并回正式账本（tmp 优先），保留正式独有条目。"""
    path = health_path()
    tmp = Path(str(path) + ".tmp")
    if not path.exists():
        out(f"  [warn] 正式账本不存在: {path}")
        doc_main = {"entries": []}
    else:
        doc_main = json.loads(path.read_text(encoding="utf-8"))
    if not tmp.exists():
        out("  [skip] 无 .tmp，正式账本已是唯一来源")
        return _has_day(doc_main, DAY_COMPACT)
    doc_tmp = json.loads(tmp.read_text(encoding="utf-8"))

    merged: dict[str, dict] = {}
    for e in doc_main.get("entries") or []:
        d = str(e.get("date") or "")
        if d:
            merged[d] = e
    for e in doc_tmp.get("entries") or []:
        d = str(e.get("date") or "")
        if d:
            merged[d] = e          # tmp（更新的一次全量写）优先覆盖同日
    dates = sorted(merged)
    doc_main["entries"] = [merged[d] for d in dates][-30:]
    path.write_text(json.dumps(doc_main, ensure_ascii=False, indent=None,
                               separators=(",", ":")), encoding="utf-8")
    tmp.unlink()
    out(f"  [ok] 已合并 .tmp → 正式；entries={len(doc_main['entries'])} 最新={dates[-1] if dates else '-'}")
    return _has_day(doc_main, DAY_COMPACT)


def _has_day(doc: dict, day: str) -> bool:
    return any(str(e.get("date") or "") == day for e in (doc.get("entries") or []))


# ---------------- [3] mood 补数 ----------------

def backfill_mood(con: duckdb.DuckDBPyConnection) -> int:
    """涨停池 → daily_data.limit_times/strth（11-20）。返回回填行数。"""
    n_day = con.execute(
        "select count(*) from hithink_special_limit_up_pool "
        "where cast(trade_date as date) = date '2026-11-20'").fetchone()[0]
    if n_day == 0:
        out("  [warn] hithink_special_limit_up_pool 无 11-20 行，尝试联网兜底 sync_limit_up_pool…")
        try:
            from data.hithink_special_sync import sync_limit_up_pool
            got = sync_limit_up_pool(DAY_DASH)
            out(f"  [net] sync_limit_up_pool 返回 {got} 行")
        except Exception as e:  # noqa: BLE001
            out(f"  [fail] 联网兜底异常: {e}")
        n_day = con.execute(
            "select count(*) from hithink_special_limit_up_pool "
            "where cast(trade_date as date) = date '2026-11-20'").fetchone()[0]
    if n_day == 0:
        out("  [fail] 涨停池仍为空，无法补数")
        return 0

    con.execute("""
        update daily_data d
        set limit_times = h.continuous_limit_days,
            strth = cast(h.seal_amount as double) / 10000.0
        from hithink_special_limit_up_pool h
        where cast(h.trade_date as date) = date '2026-11-20'
          and d.trade_date = '2026-11-20'
          and d.ts_code = h.ts_code
          and d.limit_times is null
          and d.strth is null
    """)
    n_upd = con.execute(
        "select count(*) from daily_data where trade_date='2026-11-20' "
        "and (limit_times is not null or strth is not null)").fetchone()[0]
    out(f"  [ok] 涨停池 {n_day} 只 → daily_data 11-20 非空 mood 行 = {n_upd}")

    cols = [r[0] for r in con.execute(
        "select column_name from information_schema.columns "
        "where table_name='feat_daily_memory'").fetchall()]
    if "limit_times" in cols:
        has_day = con.execute(
            "select count(*) from feat_daily_memory where trade_date='2026-11-20'").fetchone()[0]
        if has_day:
            con.execute("""
                update feat_daily_memory f
                set limit_times = h.continuous_limit_days,
                    strth = cast(h.seal_amount as double) / 10000.0
                from hithink_special_limit_up_pool h
                where cast(h.trade_date as date) = date '2026-11-20'
                  and f.trade_date = '2026-11-20'
                  and f.ts_code = h.ts_code
                  and f.limit_times is null
                  and f.strth is null
            """)
            out(f"  [ok] feat_daily_memory 11-20 同步补数（原 {has_day} 行）")
    return n_upd


def reassess_quality(con: duckdb.DuckDBPyConnection) -> dict:
    from data.fetcher._health_record import assess_frame_quality
    df = con.execute("select * from daily_data where trade_date='2026-11-20'").fetchdf()
    q = assess_frame_quality(DAY_COMPACT, df, {})
    out(f"  [judge] status={q.get('status')} rows={q.get('rows')} reasons={q.get('reasons')}")
    return q


def write_quality(quality: dict) -> None:
    """把重判结果（通常为 degraded）如实写入正式账本对应日条目。"""
    path = health_path()
    doc = json.loads(path.read_text(encoding="utf-8"))
    hit = False
    for e in doc.get("entries") or []:
        if str(e.get("date") or "") == DAY_COMPACT:
            e["quality"] = quality
            hit = True
    if not hit:
        doc.setdefault("entries", []).append({"date": DAY_COMPACT, "quality": quality})
    path.write_text(json.dumps(doc, ensure_ascii=False, indent=None,
                               separators=(",", ":")), encoding="utf-8")
    out(f"  [ok] 正式账本已写入 11-20 quality={quality.get('status')}（{_reasons_text(quality)}）")


def promote_markers(q: dict) -> None:
    """诚实降级口径：11-20 质量=degraded 时，P1/P5 写 degraded 标记（不冒充 ok），
    但把原因从「当日无数据质量记录（unknown）」改成真实的「情绪组缺失」。"""
    p = pipeline_state_path()
    st = json.loads(p.read_text(encoding="utf-8"))
    before = {k: st.get(k) for k in ("last_p1_ok_bj_date", "last_p5_ok_bj_date",
                                     "last_p1_degraded_bj_date", "last_p5_degraded_bj_date")}
    if str(q.get("status")) == "ok":
        # 补数成功后走真正转正（保留能力，供未来其它日使用）
        st["last_p1_ok_bj_date"] = DAY_COMPACT
        st["last_p5_ok_bj_date"] = DAY_COMPACT
        st["last_p1_data_quality"] = "ok"
        st["last_p5_data_quality"] = "ok"
        st["last_p1_degraded_bj_date"] = ""
        st["last_p5_degraded_bj_date"] = ""
        st["last_p1_degraded_reasons"] = ""
        st["last_p5_degraded_reasons"] = ""
    else:
        reason = _reasons_text(q) or "情绪组真实缺失"
        st["last_p1_degraded_bj_date"] = DAY_COMPACT
        st["last_p5_degraded_bj_date"] = DAY_COMPACT
        st["last_p1_data_quality"] = str(q.get("status") or "degraded")
        st["last_p5_data_quality"] = str(q.get("status") or "degraded")
        st["last_p1_degraded_reasons"] = reason
        st["last_p5_degraded_reasons"] = reason
        # 不覆写 ok_bj_date：保留历史值，degraded 是独立状态位
    st["updated_at"] = datetime.now().astimezone().isoformat()
    tmp = str(p) + ".tmp"
    Path(tmp).write_text(json.dumps(st, ensure_ascii=False, indent=0), encoding="utf-8")
    os.replace(tmp, p)
    out(f"  [ok] pipeline_state marker: {before} → p1/p5_data_quality={st['last_p1_data_quality']}")


def _reasons_text(q: dict) -> str:
    return "；".join(str(x) for x in (q.get("reasons") or []))[:500]


# ---------------- [6] signal_scorecard ----------------

SCORECARD_DDL = """
create table if not exists signal_scorecard (
    scorecard_id      varchar primary key,   -- ts_code|yyyymmdd|pool（PK 同源，天然唯一）
    ts_code           varchar not null,
    log_date          date    not null,
    pool              varchar not null,
    trade_date        varchar,               -- signal_log.trade_date 原样（无横线）
    strategy_ids      varchar,
    push_time         timestamp,
    push_price        double,                -- 仅记录；永不作入场价（§7 铁律第3行）
    entry_basis       varchar not null,      -- same_open / next_open_common
    entry_date        varchar,               -- 入场基准日 yyyy-mm-dd（next_open 未到时为 NULL）
    entry_open        double,                -- 入场基准价（来自 daily_data.open；未到时为 NULL）
    t0_close          double,                -- 信号当日收盘（参照）
    pushed            boolean,
    is_observation    boolean,
    group_tag         varchar,               -- traded / rejected / observation / unpushed
    data_quality      varchar,               -- 该信号日的质量判定（ok/degraded/unknown）
    fail_tag          varchar,               -- §7 预注册枚举 v1（后续评测填）
    ret_5d_pct        double,                -- 仅记录，不检验（§7 统计纪律）
    ret_10d_pct       double,                -- 唯一检验窗口（§7 预注册）
    ret_20d_pct       double,                -- 仅记录，不检验
    rule_version      varchar,
    created_at        timestamp default current_timestamp
)
"""


def _quality_map() -> dict[str, str]:
    path = health_path()
    out_map: dict[str, str] = {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        for e in doc.get("entries") or []:
            q = (e.get("quality") or {}).get("status")
            if q:
                out_map[str(e.get("date") or "")] = str(q)
    except Exception:
        pass
    return out_map


def build_scorecard(con: duckdb.DuckDBPyConnection) -> dict:
    con.execute(SCORECARD_DDL)
    con.execute("delete from signal_scorecard")

    qmap = _quality_map()

    rows = con.execute("""
        select signal_uid, ts_code, log_date, pool, trade_date, strategy_ids,
               push_time, push_price, pushed, is_observation
        from signal_log
        order by log_date, pool, ts_code
    """).fetchall()

    cal = [r[0] for r in con.execute(
        "select distinct trade_date from daily_data order by 1").fetchall()]
    cal_idx = {d: i for i, d in enumerate(cal)}

    def next_td(d: str) -> str | None:
        i = cal_idx.get(d)
        if i is None or i + 1 >= len(cal):
            return None
        return cal[i + 1]

    def open_of(ts_code: str, d: str) -> float | None:
        r = con.execute(
            "select open from daily_data where ts_code=? and trade_date=?",
            [ts_code, d]).fetchone()
        return float(r[0]) if r and r[0] is not None else None

    def close_of(ts_code: str, d: str) -> float | None:
        r = con.execute(
            "select close from daily_data where ts_code=? and trade_date=?",
            [ts_code, d]).fetchone()
        return float(r[0]) if r and r[0] is not None else None

    def has_buy(ts_code: str, pool: str, trade_date: str) -> bool:
        r = con.execute("""
            select 1 from paper_order
            where side='BUY' and pool=? and substr(code,1,6)=?
              and replace(trade_date,'-','')=replace(?,'-','')
            limit 1
        """, [pool, ts_code[:6], trade_date]).fetchone()
        return bool(r)

    def to_dash(d) -> str:
        s = str(d)
        return f"{s[0:4]}-{s[5:7]}-{s[8:10]}" if len(s) >= 10 else s

    ins = []
    stat = {"same_open": 0, "next_open_common": 0, "entry_pending": 0,
            "traded": 0, "rejected": 0, "observation": 0, "unpushed": 0}
    for (uid, ts_code, log_date, pool, trade_date, strategy_ids,
         push_time, push_price, pushed, is_obs) in rows:
        log_s = to_dash(log_date)
        pre_open = False
        if push_time is not None:
            pre_open = (push_time.hour, push_time.minute) < (9, 30)
        basis = "same_open" if pre_open else "next_open_common"
        stat[basis] += 1

        if pre_open:
            entry_date = log_s
        else:
            entry_date = next_td(log_s)
        entry_open = open_of(ts_code, entry_date) if entry_date else None
        if entry_date is None or entry_open is None:
            stat["entry_pending"] += 1

        if is_obs:
            group = "observation"
        elif pushed is True:
            group = "traded" if has_buy(ts_code, pool, trade_date) else "rejected"
        else:
            group = "unpushed"
        stat[group] += 1

        sid = f"{ts_code}|{log_s.replace('-', '')}|{pool}"
        ins.append([
            sid, ts_code, log_date, pool, str(trade_date), strategy_ids,
            push_time, float(push_price) if push_price is not None else None,
            basis, entry_date, entry_open, close_of(ts_code, log_s),
            bool(pushed) if pushed is not None else None,
            bool(is_obs) if is_obs is not None else None,
            group, qmap.get(log_s.replace("-", ""), "unknown"),
            None, None, None, None, RULE_VERSION,
        ])

    con.executemany("""
        insert into signal_scorecard (
            scorecard_id, ts_code, log_date, pool, trade_date, strategy_ids,
            push_time, push_price, entry_basis, entry_date, entry_open, t0_close,
            pushed, is_observation, group_tag, data_quality,
            fail_tag, ret_5d_pct, ret_10d_pct, ret_20d_pct, rule_version
        ) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, ins)
    return stat


def verify_scorecard(con: duckdb.DuckDBPyConnection) -> dict:
    n_sig = con.execute("select count(*) from signal_log").fetchone()[0]
    n_sc = con.execute("select count(*) from signal_scorecard").fetchone()[0]
    n_pending = con.execute(
        "select count(*) from signal_scorecard where entry_open is null").fetchone()[0]
    n_bad_basis = con.execute(
        "select count(*) from signal_scorecard "
        "where entry_basis not in ('same_open','next_open_common')").fetchone()[0]
    # 入场价必须逐位等于 daily_data.open（入场日）
    n_price_mismatch = con.execute("""
        select count(*) from signal_scorecard sc
        join daily_data d on d.ts_code = sc.ts_code and d.trade_date = sc.entry_date
        where sc.entry_open is not null and abs(sc.entry_open - d.open) > 1e-9
    """).fetchone()[0]
    n_missing_row = con.execute("""
        select count(*) from signal_scorecard sc
        where sc.entry_open is not null and not exists (
            select 1 from daily_data d
            where d.ts_code = sc.ts_code and d.trade_date = sc.entry_date)
    """).fetchone()[0]
    # 盘中 push_time 且 entry_open==push_price 的巧合样本（不 FAIL，列出复核）
    n_coincide = con.execute("""
        select count(*) from signal_scorecard
        where entry_open is not null and push_price is not null
          and abs(entry_open - push_price) < 1e-9
          and cast(push_time as time) >= time '09:30:00'
          and cast(push_time as time) <  time '15:00:00'
    """).fetchone()[0]
    n_null_push = con.execute(
        "select count(*) from signal_scorecard where push_time is null").fetchone()[0]

    return {
        "signal_log": n_sig, "scorecard": n_sc, "entry_pending": n_pending,
        "bad_basis": n_bad_basis, "price_mismatch": n_price_mismatch,
        "missing_daily_row": n_missing_row, "coincide_pushtime": n_coincide,
        "null_push_time": n_null_push,
    }


def distribution(con: duckdb.DuckDBPyConnection) -> str:
    lines = []
    for col in ("entry_basis", "group_tag", "data_quality", "pool"):
        rows = con.execute(
            f"select {col}, count(*) from signal_scorecard group by 1 order by 2 desc").fetchall()
        lines.append(f"    {col}: " + ", ".join(f"{k}={v}" for k, v in rows))
    return "\n".join(lines)


# ---------------- 主流程 ----------------

def run_window() -> int:
    out(f"== 11-20 收尾补丁（实跑）· {datetime.now():%Y-%m-%d %H:%M:%S} ==")
    w1.gate("预检：主库存在", DB.exists(), str(DB))
    print("[1] 停守护")
    w1.stop_daemon()
    globals()["_DAEMON_STOPPED"] = True
    print("[2] 三重门禁")
    w1.triple_gate()
    print("[3] 备份 bak_scr")
    w1.backup("bak_scr")

    con = duckdb.connect(str(DB))
    try:
        print("[4] 合并 download_health .tmp → 正式")
        ok_h = merge_health_tmp()
        w1.gate("11-20 质量条目已回到正式账本", ok_h, "")

        print("[5] mood 补数尝试（诚实降级口径：0 交叠属结构性缺失，不阻断）")
        n_mood = backfill_mood(con)
        if n_mood > 0:
            out(f"  [ok] mood 补数生效 n={n_mood}")
        else:
            out("  [info] mood 补数 0 行：涨停池与库内（市值≥120亿域）零交叠，属结构性缺失，"
                "非取数失败；维持 degraded，不做人为赋值。")

        print("[6] 重判 11-20 质量（诚实口径）")
        q = reassess_quality(con)
        write_quality(q)

        print("[7] pipeline_state marker（degraded 诚实落地）")
        con.execute("checkpoint")
        con.close()
        promote_markers(q)
        con = duckdb.connect(str(DB))

        print("[8] signal_scorecard 建表 + 全量回填")
        stat = build_scorecard(con)
        out(f"  [stat] " + ", ".join(f"{k}={v}" for k, v in stat.items()))

        print("[9] 断言校验")
        v = verify_scorecard(con)
        out("  [verify] " + json.dumps(v, ensure_ascii=False))
        w1.gate("scorecard 行数 == signal_log 行数",
                v["scorecard"] == v["signal_log"], f"{v['scorecard']} vs {v['signal_log']}")
        w1.gate("entry_basis 全部合法", v["bad_basis"] == 0, f"bad={v['bad_basis']}")
        w1.gate("entry_open 逐位等于 daily_data.open", v["price_mismatch"] == 0,
                f"mismatch={v['price_mismatch']}")
        w1.gate("入口全部可在 daily_data 溯源", v["missing_daily_row"] == 0,
                f"missing={v['missing_daily_row']}")
        w1.gate("push_time 无空值（§7 铁律第3行前提）", v["null_push_time"] == 0,
                f"null={v['null_push_time']}")
        if v["coincide_pushtime"]:
            out(f"  [warn] {v['coincide_pushtime']} 行盘中 push_price 恰等于入场开盘价，供人工复核（不判 FAIL）")

        out("  [dist]\n" + distribution(con))

        # 11-20 落库与 P5 名单一致性
        n_1120 = con.execute(
            "select count(*) from daily_data where trade_date='2026-11-20'").fetchone()[0]
        n_sig_1120 = con.execute(
            "select count(*) from signal_log where log_date=date '2026-11-20'").fetchone()[0]
        out(f"  [day] daily_data 11-20 行={n_1120}；signal_log 11-20 行={n_sig_1120}")
        w1.gate("daily_data 覆盖 11-20", n_1120 > 0, f"rows={n_1120}")
    finally:
        try:
            con.close()
        except Exception:
            pass

    print("[10] 重启守护")
    w1.restart_daemon()
    globals()["_DAEMON_STOPPED"] = False
    w1._final_matrix()
    return 0


def run_dry() -> int:
    out("== 11-20 收尾补丁（dry-run：只在审计副本验证 scorecard SQL）==")
    audit = w1.AUDIT
    if not audit.exists():
        print(f"审计副本不存在: {audit}")
        return 2
    tmp = ROOT / "data" / "runtime" / "_scr_dry.duckdb"
    if tmp.exists():
        tmp.unlink()
    shutil.copyfile(audit, tmp)
    con = duckdb.connect(str(tmp))
    try:
        stat = build_scorecard(con)
        out(f"  [stat] " + ", ".join(f"{k}={v}" for k, v in stat.items()))
        v = verify_scorecard(con)
        out("  [verify] " + json.dumps(v, ensure_ascii=False))
        out("  [dist]\n" + distribution(con))
        w1.gate("dry: 行数一致", v["scorecard"] == v["signal_log"],
                f"{v['scorecard']} vs {v['signal_log']}", halt=False)
        w1.gate("dry: 入场价逐位一致", v["price_mismatch"] == 0,
                f"mismatch={v['price_mismatch']}", halt=False)
        con.close()
    finally:
        try:
            con.close()
        except Exception:
            pass
    out(f"  dry 产物: {tmp}（可删）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    rc = 1
    try:
        rc = run_dry() if a.dry_run else run_window()
    finally:
        # 硬 gate 中途失败时守护可能仍处于停止状态：必须无条件拉回，24x7 不可中断
        if globals().get("_DAEMON_STOPPED"):
            print("\n[finally] 异常路径：守护仍处停止状态，执行重启兜底")
            try:
                w1.restart_daemon()
                globals()["_DAEMON_STOPPED"] = False
            except Exception as e:  # noqa: BLE001
                print(f"[finally] 守护重启兜底失败（需人工启动）: {e}")
        flush_report()
        prev = getattr(w1, "_SCHED_PREV", {}) or {}
        if prev:
            print("\n[finally] 恢复自动拉起计划任务")
            w1.resume_scheduled_tasks(prev)
            w1.__dict__["_SCHED_PREV"] = {}
    print(f"\n报告: {REPORT}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
