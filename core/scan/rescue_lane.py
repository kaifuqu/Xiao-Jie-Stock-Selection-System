# -*- coding: utf-8 -*-
"""
反向域救援通道（Rescue Lane）
================================

【要解决的问题】
P2–P5 的所有战法都跑在同一个票池上：当日 P1 底仓 ∪ P5 观察名单 ∪ 动量直通车。
而 P1 的准入门槛（站上 MA60、ma20>ma60、近端没在破 MA20、深海防线、MACD 斩杀线……）
描述的是「中期多头且右侧确认」。这对趋势延续型战法是必要的，
但对**设计前提正好相反**的战法却是致命的：

  P3-11 RSI 超跌反转      —— RSI≤30 意味着「在跌」，与「站上 MA60」数学互斥
  P4-11 长下影破位收回    —— 要求盘中跌破 20 日支撑，与深海防线冲突
  P5-26 首板低开候补      —— 原帖 20 亿小票，与 120 亿地板矛盾
  P5-28 龙回头下影承接    —— 要求「涨 28% 后 A 字回调」，回调本身触发深回撤闸

这些战法挂在这套准入后面 → 恒 0 命中。而且不是「不出票」，是**永远**不出票：
注册表里有、单测能过、日志看起来只是「今天没合适标的」。

【本模块做什么】
对 core/strategy_intent.py 里登记为 counter_trend 的战法，
额外准备一份「救援票源」（rescue universe）：
  · 不经过 P1 单票准入闸（但**仍然**经过 ST/退市/停牌/无K线 等致命项拦截）；
  · 只跑该战法自己的硬条件；
  · 命中后标记 rescue=True，由 pipeline 强制走「观察信号」路径（👁️），
    绝不进入主池、不占用当天名额、不放行黄金门禁。

【为什么必须是观察信号而不是正式信号】
救援域放弃了 P1 的中期结构保护，等于把「趋势过滤」整个拿掉，
只剩战法自己的形态条件。这种信号的胜率必须先用模拟盘实测，
不能因为「想让策略出票」就直接给仓位。这是本模块唯一的硬约束。

【成本控制】
救援域每轮额外取数上限由各战法自己的 sXX_rescue_max_candidates 控制（默认 120）。
取数复用 P1 候选代码列表（data.db_core.get_p1_candidate_codes —— 只按市值 SQL 过滤，
不跑打分），因此不会引入全表扫描。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from core.strategy_intent import counter_trend_ids, is_counter_trend

logger = logging.getLogger(__name__)

# 救援域只服务这些池（P2 是竞价池，没有「形态反转」语义，不参与）
RESCUE_POOLS: Tuple[str, ...] = ("p3", "p4", "p5")

# 救援票的通用致命项拦截：这些与策略意图无关，任何票都不该碰。
_FATAL_NAME_TOKENS = ("ST", "退")


@dataclass(frozen=True)
class RescuePlan:
    """一轮扫描的救援计划。

    pool        目标池
    max_items   本轮最多取多少只救援票
    reason      为什么开/不开（写进漏斗，便于回答「为什么今天救援通道没出票」）
    """

    pool: str
    max_items: int = 0
    reason: str = ""

    @property
    def enabled(self) -> bool:
        return self.max_items > 0


def _rescue_cap_for_pool(pool: str, cfg: Any = None) -> int:
    """各池救援票上限。0/负值 = 关闭该池救援通道。"""
    pool = str(pool or "").lower()
    try:
        if pool == "p3":
            # P3 只有 RSI 一条反向域战法，上限由它自己的键控制
            if cfg is None:
                from core.config_manager import get_p3_intraday_screener_config

                cfg = get_p3_intraday_screener_config()
            return int(getattr(cfg, "s18_rescue_max_candidates", 120) or 0)
        if pool in ("p4", "p5"):
            # P4/P5 的反向域战法（P4-11 / P5-26 / P5-28）不需要额外票源：
            # 它们的形态（长下影收回 / 首板 / 龙回头）在 P1 池里本来就存在，
            # 只是被「打分惩罚」压下去了 —— 那部分由 strategy_intent 的 relief 处理。
            # 因此 P4/P5 的救援通道默认关闭，避免无谓的取数成本。
            return 0
    except Exception as e:  # pragma: no cover - 防御性
        logger.debug("[rescue] 读取 %s 上限失败: %s", pool, e)
        return 0
    return 0


def plan_for_pool(pool: str, pool_cfg: Any = None) -> RescuePlan:
    """给出某池本轮该不该开救援通道。"""
    pool = str(pool or "").lower()
    if pool not in RESCUE_POOLS:
        return RescuePlan(pool=pool, max_items=0, reason=f"{pool} 不参与救援通道")
    ids = counter_trend_ids()
    if not ids:
        return RescuePlan(pool=pool, max_items=0, reason="无 counter_trend 战法登记")
    cap = _rescue_cap_for_pool(pool, pool_cfg)
    if cap <= 0:
        return RescuePlan(pool=pool, max_items=0, reason=f"{pool} 救援上限为 0（配置关闭）")
    return RescuePlan(pool=pool, max_items=cap, reason=f"{pool} 救援通道开启，上限 {cap} 只")


def _is_fatal_name(name: str) -> bool:
    upper = str(name or "").upper()
    return any(tok in upper for tok in _FATAL_NAME_TOKENS)


def _norm6(code: Any) -> str:
    return str(code or "").strip().split(".")[0][:6]


def select_rescue_codes(
    pool: str,
    *,
    already_in_base: Iterable[str],
    max_items: int,
    limit: Optional[int] = None,
) -> List[str]:
    """从 P1 候选代码里挑出「不在底仓、也不在直通车」的救援票。

    只做市值层 SQL（get_p1_candidate_codes 本身就是按市值过滤后的代码表），
    不跑 P1 打分 —— 这正是救援通道的意义：绕开 P1 的形态前提，只保留市值/流动性底。
    """
    if max_items <= 0:
        return []
    try:
        from data.db_core import get_p1_candidate_codes, get_stock_names
    except Exception as e:  # pragma: no cover - 防御性
        logger.debug("[rescue] import 失败: %s", e)
        return []

    try:
        candidates = list(get_p1_candidate_codes() or [])
    except Exception as e:
        logger.debug("[rescue] 取候选代码失败: %s", e)
        return []
    if not candidates:
        return []

    base_set = {_norm6(c) for c in (already_in_base or ()) if c}
    try:
        names = get_stock_names() or {}
    except Exception:
        names = {}

    out: List[str] = []
    hard_cap = int(limit) if limit and int(limit) > 0 else len(candidates)
    scanned = 0
    for ts_code in candidates:
        if len(out) >= int(max_items):
            break
        if scanned >= hard_cap:
            break
        scanned += 1
        ts = str(ts_code or "").strip()
        if not ts or ts.upper().endswith(".BJ"):
            continue
        if _norm6(ts) in base_set:
            continue
        nm = str(names.get(ts) or names.get(_norm6(ts)) or "")
        if _is_fatal_name(nm):
            continue
        out.append(ts)
    return out


def tag_rescue_result(res: Dict[str, Any], pool: str) -> Dict[str, Any]:
    """给救援域的引擎结果打标。

    关键：把命中强制降级为「观察」——
      · p3: 置 p3_obs_only=True、p3_core_screener_pass=False
      · p4: 置 p4_obs_only=True、p4_core_screener_pass=False
      · p5: 置 p5_obs_only=True、p5_core_screener_pass=False
    这样 pipeline 的既有观察档路径会接手（打 👁️、进模拟盘验证、不进主池）。
    """
    if not isinstance(res, dict):
        return res
    pk = str(pool or "").lower()
    res["_rescue_lane"] = True
    if pk == "p3":
        res["p3_core_screener_pass"] = False
        res["p3_obs_only"] = bool(res.get("strategies"))
    elif pk == "p4":
        res["p4_core_screener_pass"] = False
        res["p4_obs_only"] = bool(res.get("strategies"))
    elif pk == "p5":
        res["p5_core_screener_pass"] = False
        res["p5_obs_only"] = bool(res.get("strategies"))
    return res


def filter_hits_to_counter_trend(hits: Sequence[str]) -> List[str]:
    """救援票只允许展示反向域战法的命中。

    救援域放弃 P1 结构保护后，趋势型战法在低质量票上也可能「命中」——
    那些命中没有意义（同样的形态在 P1 池里早就被筛掉了）。
    因此只保留登记为 counter_trend 的战法，其余一律丢弃。
    """
    return [h for h in (hits or ()) if is_counter_trend(h)]


def describe_plan(plan: RescuePlan) -> str:
    return f"rescue[{plan.pool}] enabled={plan.enabled} max={plan.max_items} ({plan.reason})"


__all__ = [
    "RESCUE_POOLS", "RescuePlan", "plan_for_pool", "select_rescue_codes",
    "tag_rescue_result", "filter_hits_to_counter_trend", "describe_plan",
]
