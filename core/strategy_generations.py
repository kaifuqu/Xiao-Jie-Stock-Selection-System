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
# ERA3：2026-12-19 删 5 条负 P5、全量连续重编号后的新代际；首个实际交易日取 2026-12-21。
ERA3_START_YYYYMMDD = "20261221"

# ERA2 → ERA3 的 P5 显式对照（33 个键，不得写成区间；None = 该 ERA2 战法已删除）。
V35_TO_V36_P5 = {
    "P5-01": "P5-01", "P5-02": "P5-02", "P5-03": "P5-03",
    "P5-04": "P5-04", "P5-05": "P5-05", "P5-06": "P5-06",
    "P5-07": None,    "P5-08": None,    "P5-09": None,
    "P5-10": "P5-07", "P5-11": "P5-08", "P5-12": "P5-09",
    "P5-13": "P5-10", "P5-14": "P5-11", "P5-15": "P5-12",
    "P5-16": "P5-13", "P5-17": None,    "P5-18": None,
    "P5-19": "P5-14", "P5-20": "P5-15", "P5-21": "P5-16",
    "P5-22": "P5-17", "P5-23": "P5-18", "P5-24": "P5-19",
    "P5-25": "P5-20", "P5-26": "P5-21", "P5-27": "P5-22",
    "P5-28": "P5-23", "P5-29": "P5-24", "P5-30": "P5-25",
    "P5-31": "P5-26", "P5-32": "P5-27", "P5-33": "P5-28",
}
ERA3_ONLY_P5 = frozenset({"P5-29", "P5-30", "P5-31"})
V35_DELETED_P5 = frozenset({"P5-07", "P5-08", "P5-09", "P5-17", "P5-18"})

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
    """ERA3 口径（2026-12-21 起）：走三代链；空即 None。"""
    vals = canonicalize_many_v3([sid], yyyymmdd)
    return vals[0] if vals else None

def _canonical_for_era_legacy(sid: Optional[str], yyyymmdd: Optional[str]) -> Optional[str]:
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
    """ERA3 口径：两段串联 + 空即丢弃（不兜底）。"""
    return canonicalize_many_v3(ids, yyyymmdd)

def _canonicalize_many_legacy(ids: Iterable[Optional[str]], yyyymmdd: Optional[str]) -> List[str]:
    """批量折算（保序去重；已删除编号被剔除）。"""
    out: List[str] = []
    seen = set()
    for raw in ids or ():
        cid = canonical_for_era(raw, yyyymmdd)
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def is_era3(yyyymmdd: Optional[str]) -> bool:
    """业务日是否属于 ERA3（>= 2026-12-21）。空日期 fail-open 归 ERA3。"""
    s = str(yyyymmdd or "").replace("-", "").strip()[:8]
    if not (len(s) == 8 and s.isdigit()):
        return True
    return s >= ERA3_START_YYYYMMDD


def _era2_to_era3(sid: str) -> Optional[str]:
    """ERA2 编号 → ERA3 编号；None 表示已删除。

    注意：ERA3_ONLY_P5 是「ERA3 新号集合」，不同于 ERA2 的 P5-29~31（那三个在 ERA2
    是首板回踩/高量柱/金叉回踩，需映射到 ERA3 P5-24/25/26）。所以映射必须只查
    V35_TO_V36_P5，不能用 ERA3_ONLY_P5 短路；ERA3 行由日期分支原样通过。
    """
    s = str(sid or "").strip().upper()
    if not s:
        return None
    if s in V35_DELETED_P5:
        return None
    return V35_TO_V36_P5.get(s, s)


def canonicalize_many_v3(ids: Iterable[Optional[str]], yyyymmdd: Optional[str]) -> List[str]:
    """两段串联折算：ERA1 → OLD_TO_NEW_P5 → V35_TO_V36_P5；空即丢弃（不兜底）。"""
    out: List[str] = []
    seen = set()
    for raw in ids or ():
        s = str(raw or "").strip().upper()
        if not s:
            continue
        # 先判日期代际：ERA3 原样；ERA2 直接走 ERA2→ERA3；ERA1 走两段串联
        if is_era3(yyyymmdd):
            cid = s
        elif is_era2(yyyymmdd):
            cid = _era2_to_era3(s)
        else:
            if s in OLD_FAMILY_ALIASES_P5 or s in OLD_DELETED_P5:
                cid = None
            elif s in ERA2_ONLY_P5:
                cid = _era2_to_era3(s)
            else:
                cid = OLD_TO_NEW_P5.get(s, s)
                cid = _era2_to_era3(cid) if cid else None
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def red_id_to_current_v3(sid: Optional[str], trade_date: Optional[str]) -> Optional[str]:
    """红牌 v4：按 trade_date 四代链折算到 ERA4 现行编号。"""
    vals = canonicalize_many_v4([sid], trade_date or "")
    return vals[0] if vals else None


def legacy_red_id_to_current(sid: Optional[str]) -> Optional[str]:
    """红牌表（旧代际口径生成）里的编号 → ERA4 现行编号。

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
        return to_era4(s)
    return to_era4(OLD_TO_NEW_P5.get(s, s))


def describe() -> str:
    return (
        f"strategy_generations: ERA2>={ERA2_START_YYYYMMDD} "
        f"| 旧→新 {len(OLD_TO_NEW_P5)} 条 | 废别名 {sorted(OLD_FAMILY_ALIASES_P5)}"
    )


# ============================================================================
# ERA4：2026-12-29 全局审计优化后的统一编号（按因子族分组、连续无空洞）
# 生效起始业务日：20261229（与模拟盘清零、100 万本金重置同日）
# 总计 75 条 = P3×18 + P4×23 + P5×34（原 66 条全部保留 + 新增 9 条）
# ============================================================================
ERA4_START_YYYYMMDD = "20261229"

ERA3_TO_ERA4_P3 = {
    "P3-01": "P3-01", "P3-02": "P3-06", "P3-03": "P3-03", "P3-04": "P3-10",
    "P3-05": "P3-04", "P3-06": "P3-11", "P3-07": "P3-02", "P3-08": "P3-09",
    "P3-09": "P3-08", "P3-10": "P3-05", "P3-11": "P3-13", "P3-12": "P3-14",
    "P3-13": "P3-15", "P3-14": "P3-12", "P3-15": "P3-07",
    "P3-16": "P3-16", "P3-17": "P3-17", "P3-18": "P3-18",
}

ERA3_TO_ERA4_P4 = {
    "P4-01": "P4-01", "P4-02": "P4-02", "P4-03": "P4-07", "P4-04": "P4-12",
    "P4-05": "P4-03", "P4-06": "P4-06", "P4-07": "P4-13", "P4-08": "P4-09",
    "P4-09": "P4-19", "P4-10": "P4-20", "P4-11": "P4-14", "P4-12": "P4-10",
    "P4-13": "P4-04", "P4-14": "P4-11", "P4-15": "P4-15", "P4-16": "P4-17",
    "P4-17": "P4-08", "P4-18": "P4-18", "P4-19": "P4-05", "P4-20": "P4-16",
    "P4-21": "P4-21", "P4-22": "P4-22", "P4-23": "P4-23",
}

ERA3_TO_ERA4_P5 = {
    "P5-01": "P5-01", "P5-02": "P5-02", "P5-03": "P5-03", "P5-04": "P5-04",
    "P5-05": "P5-05", "P5-06": "P5-06", "P5-07": "P5-07", "P5-08": "P5-08",
    "P5-09": "P5-09", "P5-10": "P5-10", "P5-11": "P5-11", "P5-12": "P5-12",
    "P5-13": "P5-13", "P5-14": "P5-14", "P5-15": "P5-15",
    "P5-16": "P5-25", "P5-17": "P5-16", "P5-18": "P5-17", "P5-19": "P5-18",
    "P5-20": "P5-19", "P5-21": "P5-26", "P5-22": "P5-27", "P5-23": "P5-20",
    "P5-24": "P5-21", "P5-25": "P5-22", "P5-26": "P5-23", "P5-27": "P5-24",
    "P5-28": "P5-28", "P5-29": "P5-29", "P5-30": "P5-30", "P5-31": "P5-31",
    "P5-32": "P5-32", "P5-33": "P5-33", "P5-34": "P5-34",
}

ERA3_TO_ERA4: Dict[str, str] = {}
ERA3_TO_ERA4.update(ERA3_TO_ERA4_P3)
ERA3_TO_ERA4.update(ERA3_TO_ERA4_P4)
ERA3_TO_ERA4.update(ERA3_TO_ERA4_P5)


def is_era4(yyyymmdd: Optional[str]) -> bool:
    s = str(yyyymmdd or "").replace("-", "").strip()[:8]
    if not (len(s) == 8 and s.isdigit()):
        return True
    return s >= ERA4_START_YYYYMMDD


def to_era4(sid: Optional[str]) -> Optional[str]:
    """把 ERA3 编号映射到 ERA4 统一编号（已是 ERA4 的编号原样返回）。"""
    s = str(sid or "").strip().upper()
    if not s:
        return None
    if s in ERA3_TO_ERA4:
        return ERA3_TO_ERA4[s]
    return s


def canonicalize_many_v4(ids: Iterable[Optional[str]], yyyymmdd: Optional[str]) -> List[str]:
    """四代串联折算：ERA1 → ERA2 → ERA3 → ERA4；空即丢弃。"""
    out: List[str] = []
    seen = set()
    for raw in ids or ():
        s = str(raw or "").strip().upper()
        if not s:
            continue
        if is_era4(yyyymmdd):
            cid = s
        else:
            v3 = canonicalize_many_v3([s], yyyymmdd)
            cid = to_era4(v3[0]) if v3 else None
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


__all__ = [
    "ERA2_START_YYYYMMDD",
    "ERA4_START_YYYYMMDD", "ERA3_TO_ERA4", "ERA3_TO_ERA4_P3", "ERA3_TO_ERA4_P4",
    "ERA3_TO_ERA4_P5", "is_era4", "to_era4", "canonicalize_many_v4",

    "ERA3_START_YYYYMMDD",
    "V35_TO_V36_P5",
    "ERA3_ONLY_P5",
    "V35_DELETED_P5",
    "is_era3",
    "canonicalize_many_v3",
    "red_id_to_current_v3",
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
