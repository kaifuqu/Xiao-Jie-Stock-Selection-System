# -*- coding: utf-8 -*-
"""
P1 前端闸（P1 Front Gate）
=====================================

【要解决的问题】
本系统 P2–P5 的四套战法都跑在同一份「P1 底仓」票源上。
原实现里 P1 不只是「底仓」，还兼任**前端闸门**，在战法跑之前就把票掐掉：

  1. 平滑分闸：`compute_p1_multi_dim_smooth_score` 未达标 →
     `p1_strategies_allowed = False` → P2/P3/P4/P5 战法循环**整段 continue**。
  2. 市值闸（扫描层）：`circ_mv_yi < _p1_scan_min_circ_mv_yi()` → 整票 continue。
  3. 市值闸（战法层）：`strat_p3/strat_p4` 入口各有一份
     `if circ_mv_yi < _p1_min_circ_mv_yi_strat(): return res`。
  4. 综合分权重：`p1_gene`（P1 平滑分）在 P2–P5 综合分里权重 0.30~0.60，
     P1 低分即使不拦截，也会把「战法满分」的票压成低分。

这四层叠起来的效果是：**战法的命中结果不是由战法决定，而是由 P1 决定**。
用户口径（2026-11-27）：P2/P3/P4/P5 战法选出来的票，P1 不作前端拦截，
以战法自身条件为准；P1 参数可以按「底仓」定位适当放宽。

【本模块做什么】
只做一件事：把「P1 底仓门槛」和「P2–P5 准入」解耦，且全部由 config 控制。

  config.yaml → strategies.p1.p2345_front_gate
    · block_on_p1_smooth_fail     P1 平滑分未达标是否中断 P2–P5 战法循环
    · apply_p1_min_circ_mv        P1 底仓市值地板是否作用到 P2–P5
    · p2345_min_circ_mv_wan       P2–P5 专属市值地板（万元；0 = 不设）
    · p1_gene_floor_when_blocked  未过闸放行时，综合分用的 P1 基因分下限

【设计约束】
  · 纯读取 + 纯判断，不写库、不改口径、不持有阈值（阈值全在 config.yaml）。
  · 任何配置缺失/解析失败 → 回落到**旧行为**（拦截、用 P1 地板），
    保证「配置坏了不会把风控放松」。
  · 市值地板只放宽「战法层」；SQL 候选层仍由 select_min_circ_mv_wan 决定，
    本模块不会扩大取数量级（避免把扫描成本打爆）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict

logger = logging.getLogger(__name__)

# 缺省即「旧行为」：拦截 + 用 P1 地板 + 不做基因分补偿。
# 注意 block_on_p1_smooth_fail 默认 True，代表「配置读不到时保守回退」。
DEFAULTS: Dict[str, Any] = {
    "block_on_p1_smooth_fail": True,
    "apply_p1_min_circ_mv": True,
    "p2345_min_circ_mv_wan": 0.0,
    "p1_gene_floor_when_blocked": 0.0,
}

_SECTION_KEY = "p2345_front_gate"
_MEMO: Dict[str, Any] = {"mtime": None, "cfg": None}


def _as_bool(v: Any, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _as_float(v: Any, default: float) -> float:
    try:
        if v is None:
            return default
        f = float(v)
        if not (f == f):  # NaN
            return default
        return f
    except (TypeError, ValueError):
        return default


def _load_raw_section() -> Dict[str, Any]:
    """读 strategies.p1.p2345_front_gate，并叠加策略实验室覆写。"""
    try:
        from core.config_manager import get_strategies_dict, _lab_for

        s = get_strategies_dict() or {}
        p1 = s.get("p1") if isinstance(s.get("p1"), dict) else {}
        yaml_sec = p1.get(_SECTION_KEY) if isinstance(p1.get(_SECTION_KEY), dict) else {}
        lab = _lab_for("p1") or {}
        lab_sec = lab.get(_SECTION_KEY) if isinstance(lab.get(_SECTION_KEY), dict) else {}
        merged = dict(yaml_sec)
        merged.update(lab_sec)
        return merged
    except Exception as e:  # pragma: no cover - 防御性
        logger.debug("[p1-front-gate] 读取配置失败: %s", e)
        return {}


def get_front_gate_config() -> Dict[str, Any]:
    """返回规范化后的闸门配置。

    先按 config.yaml 的 mtime 做一级缓存：`_p1_min_circ_mv_yi_strat()` 会按票调用，
    每票都深拷贝整份 YAML 会直接把 P3/P4 主循环拖慢。
    """
    mtime = None
    try:
        from core.config_manager import get_config_yaml_path

        mtime = os.path.getmtime(get_config_yaml_path())
    except Exception:
        mtime = None
    if mtime is not None and _MEMO.get("mtime") == mtime and isinstance(_MEMO.get("cfg"), dict):
        return dict(_MEMO["cfg"])

    raw = _load_raw_section()
    cfg = {
        "block_on_p1_smooth_fail": _as_bool(
            raw.get("block_on_p1_smooth_fail"), bool(DEFAULTS["block_on_p1_smooth_fail"])
        ),
        "apply_p1_min_circ_mv": _as_bool(
            raw.get("apply_p1_min_circ_mv"), bool(DEFAULTS["apply_p1_min_circ_mv"])
        ),
        "p2345_min_circ_mv_wan": max(
            0.0, _as_float(raw.get("p2345_min_circ_mv_wan"), float(DEFAULTS["p2345_min_circ_mv_wan"]))
        ),
        "p1_gene_floor_when_blocked": max(
            0.0,
            min(
                100.0,
                _as_float(raw.get("p1_gene_floor_when_blocked"), float(DEFAULTS["p1_gene_floor_when_blocked"])),
            ),
        ),
    }
    if mtime is not None:
        _MEMO["mtime"] = mtime
        _MEMO["cfg"] = cfg
    return dict(cfg)


def blocks_on_p1_smooth_fail() -> bool:
    """P1 平滑分未达标时，是否仍然中断 P2–P5 战法循环（True = 旧行为）。"""
    return bool(get_front_gate_config().get("block_on_p1_smooth_fail", True))


def applies_p1_min_circ_mv() -> bool:
    """P1 底仓市值地板是否作用到 P2–P5 战法层（True = 旧行为）。"""
    return bool(get_front_gate_config().get("apply_p1_min_circ_mv", True))


def p1_min_circ_mv_yi() -> float:
    """P1 底仓自身的流通下限（亿元）。与 pool_manager / get_p1_candidate_codes 同源。"""
    try:
        from core.config_manager import get_p1_select_min_circ_mv_wan

        return float(get_p1_select_min_circ_mv_wan()) / 10000.0
    except Exception:
        try:
            import constants as c

            return float(getattr(c, "P1_SELECT_MIN_CIRC_MV_WAN", 1_000_000)) / 10000.0
        except Exception:
            return 100.0


def p2345_min_circ_mv_yi() -> float:
    """P2–P5 战法层实际生效的流通市值地板（亿元；0 = 不设地板）。

    apply_p1_min_circ_mv=true → 沿用 P1 底仓地板（旧行为，行为零变化）。
    false → 用 p2345_min_circ_mv_wan（0 表示完全交给各战法自己的 circ_mv_min_wan）。
    """
    if applies_p1_min_circ_mv():
        return p1_min_circ_mv_yi()
    return float(get_front_gate_config().get("p2345_min_circ_mv_wan", 0.0)) / 10000.0


def p1_gene_floor_when_blocked() -> float:
    """P1 未过闸但允许战法出票时，综合分里使用的 P1 基因分下限（0 = 不补偿）。"""
    return float(get_front_gate_config().get("p1_gene_floor_when_blocked", 0.0))


def effective_gene_for_score(p1_gene: float, p1_ok: bool) -> float:
    """综合分用的 P1 基因分：过闸用真实分；未过闸放行时抬到下限（避免把战法票拖死）。"""
    try:
        g = float(p1_gene)
    except (TypeError, ValueError):
        g = 0.0
    if not (g == g):
        g = 0.0
    if p1_ok:
        return g
    return max(g, p1_gene_floor_when_blocked())


def bypass_tag() -> str:
    """P1 未过闸但按战法条件放行时，打在候选行上的标签。"""
    return "【P1未过闸·战法优先】"


def describe() -> str:
    cfg = get_front_gate_config()
    return (
        f"p2345_front_gate: block_on_p1_smooth_fail={cfg['block_on_p1_smooth_fail']} "
        f"apply_p1_min_circ_mv={cfg['apply_p1_min_circ_mv']} "
        f"p2345_min_circ_mv_wan={cfg['p2345_min_circ_mv_wan']} "
        f"p1_gene_floor_when_blocked={cfg['p1_gene_floor_when_blocked']}"
    )


__all__ = [
    "DEFAULTS",
    "get_front_gate_config",
    "blocks_on_p1_smooth_fail",
    "applies_p1_min_circ_mv",
    "p1_min_circ_mv_yi",
    "p2345_min_circ_mv_yi",
    "p1_gene_floor_when_blocked",
    "effective_gene_for_score",
    "bypass_tag",
    "describe",
]
