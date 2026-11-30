# -*- coding: utf-8 -*-
"""
core/strategy_generations.py — P5 战法编号「代际」对照（V35 编号重整）单一来源

【为什么需要这个模块】
2026-11-16/17 之间 P5 战法做过一次全量编号重整：A/B/C 档位字母与家族聚合别名全部取消，
26 个原子战法重排为 P5-01~P5-25。问题在于：
  · signal_log 的 strategy_ids 是列表字符串，按逗号 split 后每个战法被拆成 3~4 个碎片桶
    （'"P5-05A"]' / '["P5-13B"' …），红牌表因此以脏字符串分段落库；
  · 裸号跨代际含义冲突：旧 08 = 超级中军点火，新 08 = 趋势质量；
    旧 13 是均线家族聚合别名（已删除），新 13 是超级中军点火。
    同一个 "P5-08" 桶里混着两个完全不同的战法 —— 直接拿它算期望值，
    得出的红牌会「拦错方向」。

【本模块的职责（唯一的职责）】
把「某条历史信号行上的战法编号」折算到**现行编号**。规则：
  · 业务日 >= ERA2_START（2026-11-17）→ 已是现行编号，原样返回；
  · 业务日 <  ERA2_START → 按 OLD_TO_NEW 迁移；落在已删除的聚合别名上 → 返回 None（丢弃）；
  · 无法识别的编号原样返回（不猜、不丢，交由调用方决定）。

【红线】
纯函数、零副作用、不读写库、不依赖任何运行态文件。
统计层（stop_rule_backtest）与闸门层（red_card_gate）都必须从这里取映射，
禁止在别处再抄一份对照表 —— 两处各抄一份，就是下一次「同一编号两个含义」的来源。
"""
from __future__ import annotations

from typing import Iterable, List, Optional

# V35 新编号生效的第一个业务日（含）。2026-11-16 及以前 = 旧代际。
ERA2_START_YYYYMMDD = "20261117"

# 旧编号 → 现行编号（对照来源：core/strategies/p5_postmarket_screener.py 模块头 docstring，
# 2026-11 编号重整时由用户确认的官方对照）。
OLD_TO_NEW_P5 = {
    # 量价家族（旧 02A/B/C）
    "P5-02A": "P5-01",   # 量价趋势
    "P5-02B": "P5-02",   # 量价放量
    "P5-02C": "P5-03",   # 量价确认
    # 资金家族（旧 03A/B/C）
    "P5-03A": "P5-04",   # 资金方向
    "P5-03B": "P5-05",   # 资金质量
    "P5-03C": "P5-06",   # 资金确认
    # 趋势家族（旧 05A/B/C）
    "P5-05A": "P5-07",   # 趋势结构
    "P5-05B": "P5-08",   # 趋势质量
    "P5-05C": "P5-09",   # 趋势确认
    # 裸号
    "P5-01": "P5-10",    # 核心四因子共振
    "P5-04": "P5-11",    # 单峰密集突破
    "P5-06": "P5-12",    # 机构龙虎缩量回踩
    "P5-08": "P5-13",    # 超级中军点火
    "P5-20": "P5-14",    # 欧奈尔趋势模板
    # 箱体家族（旧 12A/B）
    "P5-12A": "P5-15",   # 箱体突破
    "P5-12B": "P5-16",   # 箱体回踩
    # 均线家族（旧 13A/B/C）
    "P5-13A": "P5-17",   # 均线粘合
    "P5-13B": "P5-18",   # 均线发散起点
    "P5-13C": "P5-19",   # 均线发散确认
    # 裸号（旧 14~19）
    "P5-14": "P5-20",    # 缩量分歧低吸
    "P5-15": "P5-21",    # 高位旗形蓄势
    "P5-16": "P5-22",    # 双均线金叉
    "P5-17": "P5-23",    # 布林上轨突破
    "P5-18": "P5-24",    # 量价新高突破
    "P5-19": "P5-25",    # MACD金叉趋势
}

# 旧代际里存在、但属于「家族聚合别名」的编号：重整时被删除（与档位 mask 完全重复）。
# 统计时必须丢弃而不是迁移 —— 迁到任何一个成员都会把聚合样本重复计入单成员。
OLD_FAMILY_ALIASES_P5 = frozenset({"P5-02", "P5-03", "P5-05", "P5-12", "P5-13"})

# 旧代际里存在、但战法本身被删除的编号（旧 07 外资连续建仓：北向数据源下线，命中恒 0）。
OLD_DELETED_P5 = frozenset({"P5-07"})

# 旧代际**从未存在**的编号（重整后才引入）。如果它们出现在旧期次的数据里，
# 说明该行标签已按新编号写入（例如 11-16 当天两代并存），原样保留即可。
ERA2_ONLY_P5 = frozenset({"P5-09", "P5-21", "P5-22", "P5-23", "P5-24", "P5-25"})


def is_era2(yyyymmdd: Optional[str]) -> bool:
    """业务日是否属于新代际（>= 2026-11-17）。无法解析时按新代际处理（fail-open）。"""
    s = str(yyyymmdd or "").replace("-", "").strip()[:8]
    if not (len(s) == 8 and s.isdigit()):
        return True
    return s >= ERA2_START_YYYYMMDD


def canonical_for_era(sid: Optional[str], yyyymmdd: Optional[str]) -> Optional[str]:
    """把历史信号行上的战法编号折算到现行编号。

    返回 None 表示「该编号在现行体系里没有对应战法」（已删除的别名/战法），
    调用方应丢弃该样本而不是归到别的战法上。
    """
    if not sid:
        return None
    s = str(sid).strip().upper()
    if not s:
        return None
    if is_era2(yyyymmdd):
        return s
    if s in OLD_FAMILY_ALIASES_P5 or s in OLD_DELETED_P5:
        return None
    if s in ERA2_ONLY_P5:
        return s
    return OLD_TO_NEW_P5.get(s, s)


def canonicalize_many(ids: Iterable[Optional[str]], yyyymmdd: Optional[str]) -> List[str]:
    """批量折算（保序去重；已删除编号被剔除）。"""
    out: List[str] = []
    seen = set()
    for raw in ids or ():
        cid = canonical_for_era(raw, yyyymmdd)
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def legacy_red_id_to_current(sid: Optional[str]) -> Optional[str]:
    """红牌表（旧代际口径生成）里的编号 → 现行编号。

    与 canonical_for_era 的区别：不依赖日期，因为红牌表本身没有采样日期；
    旧代际语义是唯一确定的解释（该表是在旧代际数据上算出来的）。
    """
    if not sid:
        return None
    s = str(sid).strip().upper()
    if not s:
        return None
    if s in OLD_FAMILY_ALIASES_P5 or s in OLD_DELETED_P5:
        return None
    if s in ERA2_ONLY_P5:
        return s
    return OLD_TO_NEW_P5.get(s, s)


def describe() -> str:
    return (
        f"strategy_generations: ERA2>={ERA2_START_YYYYMMDD} "
        f"| 旧→新 {len(OLD_TO_NEW_P5)} 条 | 废别名 {sorted(OLD_FAMILY_ALIASES_P5)}"
    )


__all__ = [
    "ERA2_START_YYYYMMDD",
    "OLD_TO_NEW_P5",
    "OLD_FAMILY_ALIASES_P5",
    "OLD_DELETED_P5",
    "ERA2_ONLY_P5",
    "is_era2",
    "canonical_for_era",
    "canonicalize_many",
    "legacy_red_id_to_current",
    "describe",
]
