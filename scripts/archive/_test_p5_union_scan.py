# -*- coding: utf-8 -*-
"""
tools/_test_p5_union_scan.py — P5 名单落盘闭环 + P3/P4 并扫 union 专项测试（2026-11-17）

覆盖：
1. write_p5_last_session_from_rows → read_p5_last_session_codes 往返（去脏行/去重）
2. 名单日期与上一交易日不符 / 非法日期 → 空列表（陈旧名单拒绝）
3. union loader：底仓覆盖去重、名单增补、构建失败跳过、开关关闭=纯底仓、异常降级=纯底仓
4. 增补项按日缓存（多次调用不重复构建）
5. 硬性项拦截：ST/退市名称、停牌（最新K线早于上一交易日）、无有效K线
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pandas as pd

import core.p5_morning_validation as pmv

_FAILS = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"[PASS] {name}")
    else:
        _FAILS.append(name)
        print(f"[FAIL] {name} {detail}")


def _stub_df(last_td: str) -> pd.DataFrame:
    return pd.DataFrame({"trade_date": [last_td], "close": [10.0], "vol": [1_000_000.0]})


def _reset_memo(d) -> None:
    d._UNION_P5_MEMO.update(
        {
            "cfg_day": "", "cfg_on": True, "cal_day": "", "prev_td": "",
            "union_key": "", "extra": None, "names": {},
        }
    )


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="p5_union_")
    pmv._state_path = lambda name: os.path.join(tmp, name)  # noqa: SLF001 测试专用注入

    # ---- 1) 落盘 → 读取往返 ----
    rows = [
        {"代码": "300604.SZ", "名称": "长川科技", "综合分": 88.5, "涨幅": "3.2%", "现价": "52.10"},
        {"代码": "688372.SH", "名称": "伟测科技", "综合分": 66.0, "涨幅": "1.1%", "现价": "80.50"},
        {"代码": None, "名称": "无代码脏行"},
        "not-a-dict",
        {"代码": "300604.SZ", "名称": "重复行", "综合分": 10.0},
    ]
    pmv.write_p5_last_session_from_rows(rows, p5_trade_date="20261116", regime="trend")
    codes = pmv.read_p5_last_session_codes("20261116")
    check("落盘→读取 往返（去脏行/去重）", codes == ["300604.SZ", "688372.SH"], str(codes))

    # ---- 2) 日期口径 ----
    check("名单日期不符（20261113）应拒绝", pmv.read_p5_last_session_codes("20261113") == [])
    check("非法日期应拒绝", pmv.read_p5_last_session_codes("2026-11") == [])

    # ---- 3) union loader ----
    import auto_sniper_daemon as d

    build_orig = d._build_union_scan_item
    base = [
        {"code": "600206.SH", "p1_score": 70.0, "df": pd.DataFrame(), "hist": {}},
        {"code": "002222.SZ", "p1_score": 80.0, "df": pd.DataFrame(), "hist": {}},
    ]

    _reset_memo(d)
    d.load_base_items_latest = lambda: list(base)
    d._union_p5_enabled = lambda: True
    d._p5_watchlist_prev_trade_date = lambda: "20261116"
    d._build_union_scan_item = lambda code, prev: (
        {"code": code, "p1_score": 0.0, "df": pd.DataFrame(), "hist": {"trade_date": prev}}
        if code != "688372.SH" else None
    )
    items = d.load_scan_items_with_p5_union()
    got = [it["code"] for it in items]
    check("union=底仓+增补（688372 构建失败跳过）",
          got == ["600206.SH", "002222.SZ", "300604.SZ"], str(got))

    _reset_memo(d)
    base2 = list(base) + [
        {"code": "300604.SZ", "p1_score": 90.0, "df": pd.DataFrame(), "hist": {}}
    ]
    d.load_base_items_latest = lambda: list(base2)
    items = d.load_scan_items_with_p5_union()
    got = [it["code"] for it in items]
    check("union 去重（名单票已在底仓时不重复）",
          got == ["600206.SH", "002222.SZ", "300604.SZ"], str(got))

    _reset_memo(d)
    d.load_base_items_latest = lambda: list(base)
    d._union_p5_enabled = lambda: False
    items = d.load_scan_items_with_p5_union()
    check("开关关闭=纯底仓", [it["code"] for it in items] == ["600206.SH", "002222.SZ"])

    _reset_memo(d)
    d.load_base_items_latest = lambda: list(base)
    d._union_p5_enabled = lambda: True

    def _boom_prev():
        raise RuntimeError("boom")

    d._p5_watchlist_prev_trade_date = _boom_prev
    items = d.load_scan_items_with_p5_union()
    check("异常降级为纯底仓", [it["code"] for it in items] == ["600206.SH", "002222.SZ"])

    # ---- 4) 增补项按日缓存 ----
    _reset_memo(d)
    calls = {"n": 0}

    def _counting_builder(code, prev):
        calls["n"] += 1
        return {"code": code, "p1_score": 0.0, "df": pd.DataFrame(), "hist": {"trade_date": prev}}

    d.load_base_items_latest = lambda: list(base)
    d._p5_watchlist_prev_trade_date = lambda: "20261116"
    d._build_union_scan_item = _counting_builder
    d.load_scan_items_with_p5_union()
    d.load_scan_items_with_p5_union()
    check("增补项按日缓存（两次加载只构建一轮）", calls["n"] == 2, str(calls["n"]))

    # ---- 5) 硬性项拦截（真实构建器 + 打桩数据层） ----
    import data.db_core as dbc

    d._build_union_scan_item = build_orig

    _reset_memo(d)
    d._union_st_name_map = lambda: {"300604.SZ": "*ST长川"}
    check("ST 名称拦截", d._build_union_scan_item("300604.SZ", "20261116") is None)

    _reset_memo(d)
    d._union_st_name_map = lambda: {}
    dbc.get_stock_data_qfq = lambda ts, limit=120: _stub_df("20261113")
    check("停牌（最新K线早于上一交易日）拦截",
          d._build_union_scan_item("600000.SH", "20261116") is None)

    _reset_memo(d)
    d._union_st_name_map = lambda: {}
    dbc.get_stock_data_qfq = lambda ts, limit=120: _stub_df("20261116")
    item = d._build_union_scan_item("600000.SH", "20261116")
    check("正常票构建出同构数据包",
          isinstance(item, dict)
          and item.get("code") == "600000.SH"
          and float(item.get("p1_score", -1)) == 0.0
          and isinstance(item.get("df"), pd.DataFrame)
          and isinstance(item.get("hist"), dict))

    _reset_memo(d)
    d._union_st_name_map = lambda: {}
    dbc.get_stock_data_qfq = lambda ts, limit=120: pd.DataFrame()
    check("无有效K线拦截", d._build_union_scan_item("600000.SH", "20261116") is None)

    if _FAILS:
        print(f"\n[FAIL] {len(_FAILS)} 项未通过: {_FAILS}")
        return 1
    print("\n[OK] P5 名单落盘闭环与 P3/P4 并扫专项测试全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
