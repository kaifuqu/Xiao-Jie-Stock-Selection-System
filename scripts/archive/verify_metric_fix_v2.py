# -*- coding: utf-8 -*-
"""tools/verify_metric_fix_v2.py
口径修复（A2/A3/A4/A6）执行验证脚本 —— 全程不碰主库：
1) A6 单位探针：paper_order.pnl_pct / signal_pnl.return_pct / strategy_effectiveness.avg_net_return 的取值范围；
   并做"同池重复推送"前置校验（唯一索引能否干净建成）。
2) A2/A3/A4 迁移：在**临时副本**上执行（唯一索引 (ts_code, log_date, pool) + v_trade 视图 + paper_order.is_reject 回填），
   并验证：v_trade 行数 = 314 / 同池重复 = 0 / is_reject = 537 / 二次执行幂等。
主库上执行同样逻辑的正是同一脚本（W1 窗口用 --db 指向主库）。
"""
import argparse
import os
import shutil
import tempfile

import duckdb

AUDIT_COPY = r"D:\xiaojie\data\_audit_20261119.duckdb"
EXPECTED_TRADE_ROWS = 314
EXPECTED_REJECT_ROWS = 537


def probe_units(db_path: str) -> None:
    con = duckdb.connect(db_path, read_only=True)
    print("== A6 单位探针（值域判 fraction/percent）==")
    print("paper_order pnl_pct(SELL):(n,min,max,avg) =", con.execute(
        "select count(*), round(min(pnl_pct),4), round(max(pnl_pct),4), round(avg(pnl_pct),4) "
        "from paper_order where side='SELL' and pnl is not null").fetchone())
    print("signal_pnl return_pct:(n,min,max,avg) =", con.execute(
        "select count(*), round(min(return_pct),2), round(max(return_pct),2), round(avg(return_pct),2) "
        "from signal_pnl").fetchone())
    print("effc avg_net_return:(n,min,max) =", con.execute(
        "select count(*), round(min(avg_net_return),2), round(max(avg_net_return),2) "
        "from strategy_effectiveness").fetchone())
    dup_pool = con.execute(
        "select count(*) from (select ts_code, log_date, pool, count(*) c from signal_log"
        " group by 1,2,3 having c>1)").fetchone()[0]
    print(f"同池重复(ts_code,log_date,pool) = {dup_pool}  （唯一索引前置校验，须为 0）")
    con.close()


def migrate(db_path: str, with_index: bool = False) -> None:
    """幂等迁移：v_trade 视图 + is_reject 回填（默认）；唯一索引仅 --with-index 时建立。

    索引决定（2026-11-20 定版）：既有 PK(trade_date, pool, ts_code) 已是幂等键，
    且实测 log_date ≡ trade_date（0 例外）→ 新建 UNIQUE(ts_code, log_date, pool) 属逻辑重复，
    增加写入维护成本且未来列分叉时与 ON CONFLICT 目标不一致可能抛异常 → **默认不建**；
    --with-index 仅为"未来允许 log_date 与 trade_date 分叉"场景预留。
    """
    con = duckdb.connect(db_path)
    if with_index:
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS signal_log_uk_signal "
            "ON signal_log(ts_code, log_date, pool)"
        )
    con.execute(
        "CREATE OR REPLACE VIEW v_trade AS "
        "SELECT DISTINCT ts_code, log_date FROM signal_log"
    )
    cols = [r[0] for r in con.execute(
        "select column_name from information_schema.columns "
        "where table_name='paper_order'").fetchall()]
    if "is_reject" not in cols:
        con.execute("ALTER TABLE paper_order ADD COLUMN is_reject BOOLEAN DEFAULT FALSE")
    con.execute("UPDATE paper_order SET is_reject = TRUE WHERE side='SKIP'")
    con.close()


def validate(db_path: str) -> bool:
    con = duckdb.connect(db_path, read_only=True)
    trade_rows = con.execute("select count(*) from v_trade").fetchone()[0]
    dup_pool = con.execute(
        "select count(*) from (select ts_code, log_date, pool, count(*) c from signal_log"
        " group by 1,2,3 having c>1)").fetchone()[0]
    reject_rows = con.execute(
        "select count(*) from paper_order where is_reject").fetchone()[0]
    non_skip_reject = con.execute(
        "select count(*) from paper_order where is_reject and side != 'SKIP'").fetchone()[0]
    print("== A2/A3/A4 迁移后校验 ==")
    print(f"v_trade 行数          = {trade_rows}（期望 {EXPECTED_TRADE_ROWS}）")
    print(f"同池重复              = {dup_pool}（期望 0）")
    print(f"is_reject=TRUE 行数   = {reject_rows}（期望 {EXPECTED_REJECT_ROWS}）")
    print(f"非 SKIP 被误标拒绝    = {non_skip_reject}（期望 0）")
    ok = (trade_rows == EXPECTED_TRADE_ROWS and dup_pool == 0
          and reject_rows == EXPECTED_REJECT_ROWS and non_skip_reject == 0)
    print("RESULT:", "PASS" if ok else "FAIL")
    con.close()
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="", help="目标库路径；缺省=临时副本演练（不碰主库/审计副本）")
    ap.add_argument("--with-index", action="store_true",
                    help="额外建立 UNIQUE(ts_code, log_date, pool)（默认不建：PK 已是幂等键）")
    args = ap.parse_args()
    if not os.path.exists(AUDIT_COPY):
        print(f"[ERROR] 审计副本不存在: {AUDIT_COPY}\n"
              f"        该副本已于 2026-11-22 清理释放空间。需要复现时，请先从主库复制一份：\n"
              f"        copy data\\quant_data.duckdb data\\_audit_<日期>.duckdb，再改 AUDIT_COPY 或重跑。")
        return 2
    print(f"[source] {AUDIT_COPY}")
    probe_units(AUDIT_COPY)
    if args.db:
        target = args.db
        print(f"[migrate] 直接迁移目标库: {target}")
        migrate(target, args.with_index)
        migrate(target, args.with_index)  # 幂等复核
        return 0 if validate(target) else 1
    tmp = os.path.join(tempfile.gettempdir(), "metric_fix_test.duckdb")
    if os.path.exists(tmp):
        os.remove(tmp)
    shutil.copyfile(AUDIT_COPY, tmp)
    print(f"[migrate] 临时副本: {tmp}")
    migrate(tmp)
    migrate(tmp)  # 幂等复核：二次执行不报错、不重复回填
    ok = validate(tmp)
    os.remove(tmp)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
