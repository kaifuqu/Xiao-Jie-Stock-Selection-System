# -*- coding: utf-8 -*-
"""生成每日市场快照（读取 daily_data 最近交易日；失败安全退出）。"""
import argparse
import json
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trade-date", default="")
    ap.add_argument("--out", default="data/runtime/state/market_snapshot.json")
    ap.add_argument("--wait-sec", type=float, default=5.0)
    a = ap.parse_args()
    try:
        from data.db_core import get_read_conn
        from core.observation.market_snapshot import build_market_snapshot, save_snapshot

        with get_read_conn(max_wait_sec=float(a.wait_sec)) as con:
            if con is None:
                print(json.dumps({
                    "ok": False,
                    "error": "READ_CONN_UNAVAILABLE: 主库被 daemon 占用且 live 快照不可用/已过期；"
                             "请在收盘后快照更新后重试或停止 daemon 后执行。",
                }, ensure_ascii=False))
                return 2
            d = a.trade_date.replace("-", "")
            if not d:
                row = con.execute(
                    "SELECT MAX(REPLACE(CAST(trade_date AS VARCHAR),'-','')) FROM daily_data"
                ).fetchone()
                d = str(row[0] or "") if row else ""
            rows = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM daily_data WHERE REPLACE(CAST(trade_date AS VARCHAR),'-','') = ?",
                    [d],
                ).fetchdf().to_dict("records")
            ]
            # 覆盖率分母：P1 可投资域（当日 daily_data 收盘 circ_mv>=120 亿，单位万元）；避免用 stock_basic 全市场。
            try:
                row_total = con.execute(
                    "SELECT COUNT(DISTINCT ts_code) FROM daily_data "
                    "WHERE REPLACE(CAST(trade_date AS VARCHAR),'-','') = ? AND circ_mv >= 1200000",
                    [d],
                ).fetchone()
                total = int(row_total[0] or 0) if row_total else 0
            except Exception:
                total = len({r.get("ts_code") for r in rows})
            if total <= 0:
                total = len({r.get("ts_code") for r in rows})
        snap = build_market_snapshot(
            rows,
            trade_date=d,
            source="daily_data",
            source_time="15:00",
            coverage_ratio=(len({r.get("ts_code") for r in rows}) / max(1, total)) if rows else 0.0,
            stale=False,
        )
        save_snapshot(snap, Path(a.out))
        print(json.dumps({"ok": True, "trade_date": d, "rows": len(rows), "out": a.out}, ensure_ascii=False))
        return 0
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
