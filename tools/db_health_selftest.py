# -*- coding: utf-8 -*-
"""tools/db_health_selftest.py — 单写者写指标 + DB 健康 离线自测

覆盖：
- _write_metrics 记录/快照/节流落盘（临时路径，不碰生产）
- 慢写阈值计数
- live_panel.queries.db_health() 结构（临时指标文件）
退出码 0=全过。
"""
import os
import sys
import json
import shutil
import tempfile
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0
FAILS = []


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILS.append(f"{name} {detail}")
        print(f"  [FAIL] {name}  {detail}")


def section(t):
    print(f"\n== {t} ==")


def main():
    tmp = tempfile.mkdtemp(prefix="db_health_test_")
    try:
        import data.db_core._write_metrics as W

        W.STATE_DIR = tmp
        W.METRICS_PATH = os.path.join(tmp, "db_write_metrics.json")

        section("_write_metrics（记录 + 快照 + 落盘）")
        W.reset()
        import time as _t
        W.note_lock_request()
        t0 = W.pf()
        _t.sleep(0.02)
        W.record_lock_wait(W.ms_since(t0))
        W.record_tx(150.0, "unit")
        W.record_tx(4000.0, "slow")  # > 3000 阈值 → 记一次慢写
        W.record_conn_open(8.0)
        W.record_lock_retry()

        s = W.snapshot()
        check("写等待 avg>0", (s["lock_wait"]["avg_ms"] or 0) > 0, s["lock_wait"]["avg_ms"])
        check("排队 pending 归零", s["lock_wait"]["pending"] == 0, s["lock_wait"]["pending"])
        check("事务 count=2", s["tx"]["count"] == 2, s["tx"]["count"])
        check("慢写 count=1", s["tx"]["slow_count"] == 1, s["tx"]["slow_count"])
        check("撞锁重试 count=1", s["lock_retry"]["count"] == 1, s["lock_retry"]["count"])

        W.flush(force=True)
        check("指标落盘存在", os.path.exists(W.METRICS_PATH))
        data = json.loads(open(W.METRICS_PATH, encoding="utf-8").read())
        check("落盘含 tx/slow", data.get("tx", {}).get("slow_count") == 1)

        section("queries.db_health（结构 + 读取）")
        import live_panel.queries as Q
        old_rt = Q.RT
        Q.RT = tmp  # db_health 读 os.path.join(RT,"state","db_write_metrics.json")
        os.makedirs(os.path.join(tmp, "state"), exist_ok=True)
        shutil.copy(W.METRICS_PATH, os.path.join(tmp, "state", "db_write_metrics.json"))
        dh = Q.db_health()
        Q.RT = old_rt
        check("db_health ok", dh.get("ok") is True)
        check("db_health 读到 metrics", isinstance(dh.get("metrics"), dict) and dh["metrics"].get("tx", {}).get("count") == 2)
        check("db_health 含 main_db 字段", "main_db" in dh)
        check("db_health 含 live_snapshot 字段", "live_snapshot" in dh)

        print("\n" + "=" * 60)
        print(f"db_health 自测: PASS={PASS} FAIL={FAIL}")
        if FAILS:
            for f in FAILS:
                print("  -", f)
        print("=" * 60)
        return 0 if FAIL == 0 else 1
    except Exception:
        traceback.print_exc()
        print("自测异常")
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
