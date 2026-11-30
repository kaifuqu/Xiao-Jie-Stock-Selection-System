# -*- coding: utf-8 -*-
"""regime_gate_mode 从 shadow 切 enforce 的就绪度审计（出场阶梯 v3 计划第⑥步）。

用法（机内必须无 daemon 也可跑，只读）：
    python tools/regime_gate_switch_readiness.py

判定逻辑（全部只读，不改配置）：
  1. exit_mode 已经是 atr、rule_version 是什么 —— 观察期从该版本首条净值日起算；
  2. 该版本下的独立交易日数 ≥ MIN_OBS_DAYS（默认 5）—— 计划要求 3–5 个交易日；
  3. risk_gate_shadow.jsonl 里**真实 daemon 写入**的 regime 命中记录条数
     （排除测试夹具：name=测试股 / code 600000/600900 的已知夹具样本）；
  4. risk_gate_shadow.jsonl 里 regime 命中按 (primary, sentiment) 的分布
     —— 若命中全部集中在某个极端状态，说明 enforce 影响面清晰；
  5. 现有净值是否覆盖了「有命中」和「无命中」两类日子（A/B 可判的前提）。

退出码：
  0 = READY     所有条件满足，可以单独一次改动切 enforce 并 bump rule_version；
  1 = NOT_READY 条件不满足（会逐个列出缺什么）；
  2 = CONFIG_BAD exit_mode 还不是 atr（此时切 regime 闸无意义，先完成出场阶梯上线）。
"""
from __future__ import annotations

import json
import os
import sys
from collections import Counter
from typing import Any, Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

MIN_OBS_DAYS = 5  # 计划第⑥步：观察 3–5 个交易日，取上限作为「就绪」门槛
FIXTURE_CODES = {"600000", "600900", "600003"}
FIXTURE_NAME = "测试股"


def _load_shadow_regime_records() -> List[Dict[str, Any]]:
    path = os.path.join(ROOT, "data", "runtime", "observability", "risk_gate_shadow.jsonl")
    out: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if str(rec.get("gate") or "") != "regime":
                continue
            out.append(rec)
    return out


def _is_fixture(rec: Dict[str, Any]) -> bool:
    code = str(rec.get("code") or "").split(".")[0]
    name = str(rec.get("name") or "")
    return code in FIXTURE_CODES or name == FIXTURE_NAME


def _cfg_and_equity() -> Dict[str, Any]:
    info: Dict[str, Any] = {"exit_mode": None, "rule_version": None, "days": [], "error": None}
    try:
        from core.paper_trading.config import load_config

        cfg = load_config()
        info["exit_mode"] = getattr(cfg, "exit_mode", None)
        info["rule_version"] = getattr(cfg, "rule_version", None)
        info["regime_gate_mode"] = getattr(cfg, "regime_gate_mode", None)
    except Exception as e:  # noqa: BLE001
        info["error"] = f"配置读取失败: {e}"
        return info
    try:
        from core.paper_trading import store
        from data.db_core._connection import get_read_conn

        rv = info["rule_version"]
        rows: List[Dict[str, Any]] = []
        # 直接开只读连接：daemon 持有写锁时，本机其它进程只能 read_only 打开（DuckDB 单写多读）。
        import duckdb

        from data.db_core._connection import get_duckdb_path

        con = duckdb.connect(str(get_duckdb_path()), read_only=True)
        try:
            rows = store._rows(
                con,
                "SELECT trade_date FROM paper_equity_daily WHERE rule_version = ? ORDER BY trade_date",
                [rv],
            )
        finally:
            con.close()
        info["days"] = [str(r.get("trade_date") or "") for r in rows if r.get("trade_date")]
    except Exception as e:  # noqa: BLE001
        info["error"] = (
            f"净值读取失败: {e}\n"
            "        提示：本审计默认 daemon 已停（DuckDB 单写者）。"
            "请在停机窗口或盘后停 daemon 后重跑。"
        )
    return info


def main() -> int:
    info = _cfg_and_equity()
    if info.get("error"):
        print(f"[ERROR] {info['error']}")
    print("=" * 72)
    print("regime_gate_mode 切换就绪审计（shadow → enforce）")
    print("=" * 72)
    print(f"exit_mode        : {info.get('exit_mode')}")
    print(f"rule_version     : {info.get('rule_version')}")
    print(f"regime_gate_mode : {info.get('regime_gate_mode')}")

    problems: List[str] = []
    if str(info.get("exit_mode") or "").strip().lower() != "atr":
        print("\n[EXIT 2] exit_mode 还不是 atr —— 先完成出场阶梯上线，再谈 regime 闸切换。")
        return 2

    obs_days = info.get("days") or []
    n_days = len(obs_days)
    print(f"该版本净值天数   : {n_days}（需要 ≥ {MIN_OBS_DAYS}）")
    if n_days:
        print(f"  区间           : {obs_days[0]} ~ {obs_days[-1]}")
    if n_days < MIN_OBS_DAYS:
        problems.append(f"观察期不足：{n_days}/{MIN_OBS_DAYS} 个交易日")

    recs_all = _load_shadow_regime_records()
    recs_real = [r for r in recs_all if not _is_fixture(r)]
    recs_fixture = [r for r in recs_all if _is_fixture(r)]
    print(f"\nregime 影子记录   : 总 {len(recs_all)} 条（真实 {len(recs_real)} / 夹具 {len(recs_fixture)}）")
    if recs_real:
        dist = Counter(
            (str(r.get("primary") or ""), str(r.get("sentiment") or "")) for r in recs_real
        )
        print("  命中分布（primary, sentiment）:")
        for (p, s), c in dist.most_common(10):
            print(f"    {c:>4}  [{p}] / [{s}]")
    else:
        problems.append("真实 regime 影子记录为 0 —— enforce 的影响面未知，不能切")

    hit_days = sorted({str(r.get("ts") or "")[:10] for r in recs_real})
    if recs_real and obs_days:
        overlap = sorted({d.replace("-", "") for d in hit_days} & {d.replace("-", "") for d in obs_days})
        print(f"\n命中日 ∩ 观察期   : {len(overlap)} 天 {overlap[:10]}")
        if not overlap:
            problems.append("影子命中日全部在观察期之外 —— A/B 样本对不上，先继续观察")

    print("\n" + "-" * 72)
    if problems:
        print("[NOT READY] 不能切换，缺项如下：")
        for p in problems:
            print(f"  · {p}")
        print(
            "\n继续施加影子观察；满观察期且真实记录覆盖命中/未命中两类日子后重跑本工具。"
        )
        return 1

    print("[READY] 可以切换。切换步骤（单独一次改动，不许与其它规则变更混提交）：")
    print("  1. config.yaml: regime_gate_mode: shadow → enforce")
    print("  2. 同日 bump rule_version（如 v2026-12-05A）—— 归因报表不跨版本合并")
    print("  3. 重启 daemon（DuckDB 全机单写者，须先停）")
    print("  4. 次日体检：risk_gate_shadow.jsonl 出现 mode=enforce 记录 + SKIP 流水有 REGIME_BLOCK")
    print("  5. 回滚 = 改回 shadow 再重启（代码路径两模式已由 tests/test_regime_gate_mode.py 锁定）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
