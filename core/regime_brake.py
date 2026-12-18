# -*- coding: utf-8 -*-
"""core/regime_brake.py — 环境刹车（Regime Brake）· 影子模式先行

【问题背景 2026-11-19】
市场收缩度（market_contraction_score，0~1，scan 引擎每轮计算）的旧用法是
「收缩度 ≥0.7 时**放宽**金分发层门禁」（pipeline.adaptive_relaxed_golden_gate_ok）——
行情越差，成交越积极，方向可疑。交易常识相反：收缩期应减量或禁新开仓。

【本模块职责（当前阶段）】
纯逻辑 + 影子记录：
  · decide() 把收缩度映射为建议动作档位（normal / half_size / no_new_buy）；
  · shadow_record() 把「收缩期本来会进池的信号」写入 jsonl（只记录，绝不拦截）；
  · mode=enforce 的语义已定义好，但**拦截接线在第二阶段**，当前任何 mode
    都不会改变现有执行路径 —— 先拿 2 周数据对比 blocked vs allowed 的 T+N 收益。

【评估口径（两周后）】
  data/runtime/observability/regime_brake_shadow.jsonl 按 (trade_date, code) 与
  signal_log 的 T+1/T+3/T+5 收益回填 join，比较：
    · verdict=half_size 群体的平均 T+N 超额收益
    · verdict=no_new_buy 群体的平均 T+N 超额收益
  若两组期望显著为负 → 切 enforce（收缩期减半/禁新开），并同步撤掉
  pipeline 里「收缩期放宽门禁」的反向逻辑。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from functools import lru_cache
from typing import Any, Dict, Optional

_log = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LEVEL_NORMAL = "normal"
LEVEL_HALF = "half_size"
LEVEL_BLOCK = "no_new_buy"

_DEFAULT_CFG = {
    "mode": "shadow",
    "half_at": 0.60,
    "block_at": 0.75,
}


def _shadow_path() -> str:
    return os.path.join(PROJECT_ROOT, "data", "runtime", "observability", "regime_brake_shadow.jsonl")


@lru_cache(maxsize=1)
def _load_cfg() -> Dict[str, Any]:
    """读取 config.yaml → paper_trading.regime_brake；失败一律回落默认（shadow）。

    lru_cache：守护进程常驻，配置改动随重启生效（与 paper_trading 其余参数同生命周期）。
    """
    cfg = dict(_DEFAULT_CFG)
    try:
        import yaml  # type: ignore

        with open(os.path.join(PROJECT_ROOT, "config.yaml"), "r", encoding="utf-8") as f:
            doc = yaml.safe_load(f) or {}
        sec = (doc.get("paper_trading") or {}).get("regime_brake") or {}
        if isinstance(sec, dict):
            mode = str(sec.get("mode", cfg["mode"])).strip().lower()
            cfg["mode"] = mode if mode in ("shadow", "enforce") else "shadow"
            for k in ("half_at", "block_at"):
                try:
                    v = float(sec.get(k))
                    if 0.0 <= v <= 1.0:
                        cfg[k] = v
                except (TypeError, ValueError):
                    pass
    except Exception as e:  # noqa: BLE001
        _log.debug("[环境刹车] 配置读取失败（回落默认 shadow）: %s", e)
    return cfg


def decide(contraction_score: Any, *, half_at: Optional[float] = None, block_at: Optional[float] = None) -> Dict[str, Any]:
    """收缩度 → 建议动作。纯函数，永不抛异常。

    返回 {"level": normal/half_size/no_new_buy, "buy_multiplier": 1.0/0.5/0.0, "mode": shadow/enforce}
    非法/缺失分数按 normal 处理（保守失败：缺数据不拦任何东西）。
    """
    cfg = _load_cfg()
    ha = float(cfg["half_at"] if half_at is None else half_at)
    ba = float(cfg["block_at"] if block_at is None else block_at)
    try:
        c = float(contraction_score)
        if c != c:  # NaN
            c = 0.0
    except (TypeError, ValueError):
        c = 0.0
    if c >= ba:
        level, mult = LEVEL_BLOCK, 0.0
    elif c >= ha:
        level, mult = LEVEL_HALF, 0.5
    else:
        level, mult = LEVEL_NORMAL, 1.0
    return {"level": level, "buy_multiplier": mult, "mode": str(cfg["mode"]), "score": c}


def shadow_record(
    *,
    pool: str,
    code: str,
    name: str,
    contraction_score: float,
    verdict: Dict[str, Any],
    row_score: Optional[float] = None,
    path: Optional[str] = None,
) -> None:
    """把一条「收缩期信号」写入影子账本（append-only jsonl）。任何失败静默吞掉。

    只在 verdict.level != normal 时调用（normal 不记，控制文件体积）。
    """
    try:
        rec = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pool": str(pool or ""),
            "code": str(code or ""),
            "name": str(name or ""),
            "contraction": float(contraction_score or 0.0),
            "verdict": str(verdict.get("level") or ""),
            "row_score": None if row_score is None else float(row_score),
            "mode": str(verdict.get("mode") or "shadow"),
        }
        p = path or _shadow_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        _log.debug("[环境刹车] 影子记录失败（已忽略）: %s", e)


def should_block(contraction_score: Any, *, half_at: Optional[float] = None,
                 block_at: Optional[float] = None) -> bool:
    """enforce 模式下是否应拦截新开仓（仅 no_new_buy 档拦截；normal/half_size 不拦）。

    shadow 模式恒返回 False（= 现有行为不变，只记账）。这是把 enforce 真正接到开仓决策的钩子。
    """
    v = decide(contraction_score, half_at=half_at, block_at=block_at)
    return bool(str(v.get("mode")) == "enforce" and v.get("level") == LEVEL_BLOCK)


def size_multiplier(contraction_score: Any, *, half_at: Optional[float] = None,
                    block_at: Optional[float] = None) -> float:
    """enforce 模式下的建议仓位乘子（normal=1.0 / half_size=0.5 / no_new_buy=0.0）；shadow 恒为 1.0。"""
    v = decide(contraction_score, half_at=half_at, block_at=block_at)
    if str(v.get("mode")) != "enforce":
        return 1.0
    try:
        return float(v.get("buy_multiplier"))
    except (TypeError, ValueError):
        return 1.0


def _self_test() -> None:
    # 阈值映射：normal / half_size / no_new_buy 三段边界
    assert decide(0.0, half_at=0.60, block_at=0.75)["level"] == LEVEL_NORMAL
    assert decide(0.599, half_at=0.60, block_at=0.75)["level"] == LEVEL_NORMAL
    assert decide(0.60, half_at=0.60, block_at=0.75)["level"] == LEVEL_HALF
    assert decide(0.749, half_at=0.60, block_at=0.75)["level"] == LEVEL_HALF
    assert decide(0.75, half_at=0.60, block_at=0.75)["level"] == LEVEL_BLOCK
    assert decide(0.95, half_at=0.60, block_at=0.75)["buy_multiplier"] == 0.0
    # 缺数据/非法值 → normal 放行（保守失败）
    assert decide(None, half_at=0.60, block_at=0.75)["level"] == LEVEL_NORMAL
    assert decide("bad", half_at=0.60, block_at=0.75)["level"] == LEVEL_NORMAL
    assert decide(float("nan"), half_at=0.60, block_at=0.75)["level"] == LEVEL_NORMAL
    # 影子记录写入临时文件
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".jsonl")
    os.close(fd)
    try:
        shadow_record(pool="p3", code="600000", name="测试", contraction_score=0.8,
                      verdict=decide(0.8, half_at=0.60, block_at=0.75), row_score=66.6, path=tmp)
        with open(tmp, "r", encoding="utf-8") as f:
            rec = json.loads(f.readline())
        assert rec["verdict"] == LEVEL_BLOCK and rec["code"] == "600000", rec
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    print("[regime_brake] self-test OK | 三段阈值 + 缺数据放行 + 影子写入 全通过")


if __name__ == "__main__":
    _self_test()
