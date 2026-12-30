# -*- coding: utf-8 -*-
"""
策略意图登记表（Strategy Intent Registry）
================================================

【为什么需要这一层】
本系统所有 P2–P5 战法都跑在同一个票池上（P1 底仓 / 直通车 / 观察名单），
而 P1 的准入前提是「中期多头 + 站上 MA60 + ma20>ma60 + 近端没在破 MA20」。
这套前提对「趋势延续型」战法是必要的，但它与**一部分战法的设计前提天然相反**：

  · P3-13 RSI 超跌反转：要求 RSI≤30 —— 也就是近期在跌。P1 要求站上 MA60。
  · P4-14 长下影破位收回：要求盘中跌破 20 日支撑 —— P1 把「连续 2 日破 MA20」当死因。
  · P5-26 首板低开候补：原帖是 20 亿小票口径 —— P1 的下限是 120 亿。
  · P5-20 龙回头下影承接：要求「近 20 日涨 ≥28% 后 A 字回调」 —— 回调本身就触发 P1 的深回撤闸。

把这些战法挂在一套反向前提的准入闸后面，结果不是「选得严」，而是**结构性出不了票**：
策略写完了、测试过了、注册表里也有，但生产上永远 0 命中，而且日志里看不出原因
（看起来就是「今天没符合条件」）。

所以需要一张显式的登记表，把「这个战法的前提和 P1 一致 / 相反」写进代码，
让：
  1. 准入层（core.scan.rescue_lane）知道哪些战法该走「反向域救援通道」；
  2. 打分层（core.scan.pipeline / detectors_market）知道哪些全局惩罚对该战法属于误伤；
  3. 测试层能机械地保证「每一条注册战法都被显式判定过意图」——
     新增战法如果忘了登记，tests/test_strategy_intent.py 会直接变红。

【设计约束】
  · 本表只描述「意图」，不持有阈值。阈值仍在 config.yaml / dataclass 里。
  · 任何未知战法 id 默认判为 domain="trend"、relief=()，
    即保守地留在 P1 域内、不享受任何减免 —— 不会因为漏登记而放松风控。
  · relief 是「减免」，不是「放宽阈值」：它只作用于「全局打分惩罚」，
    战法自身的硬条件（core/strategies/*_screener.py 里的 if）一律不动。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, Optional, Tuple

# =============================================================================
# 域（domain）
# =============================================================================
# trend          —— 前提与 P1 一致（中期多头、站上 MA60、ma20>ma60）。
#                    P1 初筛拦掉的票，它本来也不该命中，无需救援。
# counter_trend  —— 前提与 P1 **数学上互斥或高度互斥**。
#                    必须走 rescue lane（观察档）才能出票，否则恒 0 命中。
# mixed          —— 前提与 P1 不互斥，但 P1 的某些全局惩罚会显著压低其得分。
#                    不需要换票源，只需要打分减免。
DOMAIN_TREND = "trend"
DOMAIN_COUNTER_TREND = "counter_trend"
DOMAIN_MIXED = "mixed"

# =============================================================================
# 减免标记（relief）
# =============================================================================
# 每个标记对应「一条会把该战法误伤的全局机制」。
# 标记名与 core/scan 里的实现点一一对应，避免出现「登记了但没人读」的死标记。
R_HIGH_BIAS = "high_bias"          # P1 高位熔断 / 高位乖离（bias20>10~15%）降权
R_CROWDING = "crowding"            # 拥挤度降权（量比/换手/涨幅过热）
R_UPPER_SHADOW = "upper_shadow"    # 长上影 / 一日游高位长上影降分
R_DEEP_SEA = "deep_sea"            # 深海防线（连续 2 日收在 MA20 之下）
R_DRAWDOWN = "drawdown"            # 60 日深幅回撤闸
R_MACD_FLIP = "macd_flip"          # MACD 柱昨日深负 → 撞斩杀线
R_NEGATIVE_PCT = "negative_pct"    # 当日收跌 / 深跌（波段涨幅、势能分项归零）
R_NEAR_MA20 = "near_ma20"          # 「破位洗盘过深」闸（close < ma20×near_ma20_min_ratio）
R_TURNOVER = "turnover"            # 股性呆滞（换手底线）

ALL_RELIEFS: FrozenSet[str] = frozenset({
    R_HIGH_BIAS, R_CROWDING, R_UPPER_SHADOW, R_DEEP_SEA, R_DRAWDOWN,
    R_MACD_FLIP, R_NEGATIVE_PCT, R_NEAR_MA20, R_TURNOVER,
})


@dataclass(frozen=True)
class StrategyIntent:
    """一条战法的意图声明。

    sid      战法编号（与 *_screener.py 注册表里的 "P4-04·★倍量过左峰" 前缀一致）
    domain   trend / counter_trend / mixed
    relief   该战法命中时，可豁免的全局惩罚标记（见 R_* 常量）
    note     为什么要这样声明（写给下一个维护者看，不是写给机器看的）
    """

    sid: str
    domain: str = DOMAIN_TREND
    relief: Tuple[str, ...] = ()
    note: str = ""


def _i(sid: str, domain: str = DOMAIN_TREND, relief: Iterable[str] = (), note: str = "") -> StrategyIntent:
    _r = tuple(sorted(set(relief)))
    bad = set(_r) - ALL_RELIEFS
    if bad:
        raise ValueError(f"{sid}: 未登记的 relief 标记 {sorted(bad)}")
    if domain not in (DOMAIN_TREND, DOMAIN_COUNTER_TREND, DOMAIN_MIXED):
        raise ValueError(f"{sid}: 非法 domain {domain!r}")
    return StrategyIntent(sid=sid, domain=domain, relief=_r, note=note)


# =============================================================================
# 登记表
# =============================================================================
# 说明：这里只登记「与 P1 有张力」的战法。
# 没有出现在表里的战法默认 trend + 无减免（保守口径）。
# tests/test_strategy_intent.py 会扫描四个 screener 的注册表，
# 保证「注册了但没登记」的战法数量不增加（棘轮）。
REGISTRY: Dict[str, StrategyIntent] = {it.sid: it for it in (
    # ---------------- P3 ----------------
    _i("P3-01", DOMAIN_MIXED, (R_MACD_FLIP,),
       "右侧起爆要求 MACD 柱「刚翻红」（昨日柱 ≤0、今日 >0）。"
       "昨日柱越负，翻红信号越强，但越会撞 P1 的 MACD 斩杀线（-0.55% 股价）。"),
    _i("P3-08", DOMAIN_TREND, (R_NEAR_MA20,),
       "缩量分歧低吸允许 bias20 到 -3%，而 P1 的 near_ma20 闸在 -1.5%；"
       "现已在 config 里把 s10_touch_bias_ma20_low 对齐到 -1.5，"
       "此处保留 relief 仅用于兼容用户把该值调回更宽的情形。"),
    _i("P3-13", DOMAIN_COUNTER_TREND, (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_HIGH_BIAS),
       "RSI 超跌反转要求 RSI≤30，等价于「近期在跌、价格在 MA20 下方」。"
       "与 P1 的「站上 MA60 + ma20>ma60 + MA20 前闸 + 深海防线」数学互斥 —— "
       "不解耦则恒 0 命中。"),
    # P3 的 strong/leader 语义（由 _p3_mainline_score 判定），不是独立注册项，
    # 这里用伪 id 声明，供 rescue_lane 在 P3 引擎命中 strong/leader 时查询。
    _i("P3-STRONG-LEADER", DOMAIN_MIXED, (R_DEEP_SEA,),
       "P3 的 strong/leader 档允许「当日跌破 MA20 但板块强 / 是龙头」；"
       "P1 的深海防线（连续 2 日破 MA20）会在第二天把它挡在池外。"),
    # 【2026-11-30 用户定档：直接买入档】全球实践移植的两条 P3 战法。
    # 与 P1 前提同向（都要求均线多头 + 日线动能正），无张力、无减免。
    _i("P3-12", DOMAIN_TREND, (),
       "强势有序（RVOL 1.5~3 + VWAP 上方 + MACD 多头）：与 P1 的追涨前提同向。"
       "2026-11-30 用户明确定档为「直接买入档」，与 P3 既有 aux 档同权参与共振门禁。"),
    _i("P3-07", DOMAIN_TREND, (),
       "MA5 贴线再确认（MA5>MA10>MA20 + 贴线 ±2% + 温和放量）：与 P1 的多头排列前提同向。"
       "2026-11-30 用户明确定档为「直接买入档」，与 P3-06（MA20 回踩）形成短/长均线双层低吸。"),
    # ---------------- P4 ----------------
    _i("P4-14", DOMAIN_MIXED, (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_HIGH_BIAS, R_UPPER_SHADOW),
       "长下影破位收回：前提是「盘中有效跌破 20 日支撑后再收回」。"
       "当日 pct 可到 -5%，P1 的波段涨幅/启动势能分项会大出血。"
       "注：entry 不过不去 —— 收回后收盘仍在 MA20 附近，P1 的 near_ma20 闸大多放行；"
       "真正吃亏的是打分侧，故判 mixed 而非 counter_trend。"),
    _i("P4-04", DOMAIN_MIXED, (R_HIGH_BIAS, R_CROWDING, R_UPPER_SHADOW),
       "倍量过左峰要求「倍量吃掉前期高点阻力」，bias≤18% 是设计允许的。"
       "P1 的高位熔断在 bias>10% 就重罚，两者直接对撞。"),
    _i("P4-15", DOMAIN_MIXED, (R_HIGH_BIAS, R_CROWDING),
       "N 字反转的「再起段」通常已经离开 MA20 一段距离，"
       "高位熔断会把再起力度当成透支。"),
    # 【2026-11-30 用户定档：直接买入档】全球实践移植的两条 P4 战法（在正选 strats 列表里，
    # 单发即进池）。与 P1 前提同向：都要求日线动能正 / 趋势成立，无张力、无减免。
    _i("P4-17", DOMAIN_TREND, (),
       "尾盘放量收高（涨幅 1.5~5% + 收在日高 97.5% + 量比 ≥1.2 + MACD 正）："
       "MOC 建仓逻辑的 A 股映射，与 P1 追涨前提同向。"
       "2026-11-30 用户明确定档为「直接买入档」（正选、单发进池）。"),
    _i("P4-08", DOMAIN_TREND, (),
       "缩量回踩十日线（MA10>MA20 + 回踩触及 MA10 + 收盘站回 + 缩量）："
       "Oneil/Minervini 口径的上升趋势首次回踩，与 P1 多头前提同向。"
       "2026-11-30 用户明确定档为「直接买入档」（正选、单发进池）。"),
    # 【2026-12-19 策略重构新增三条 P4 战法】均与 P1 趋势前提同向
    _i("P4-18", DOMAIN_TREND, (),
       "尾盘资金回流收强（涨幅温和 + 收近日高 + 量比≥1 + 主力净流入 + MA20>MA60 + MACD正）："
       "趋势与资金同向确认。"),
    _i("P4-05", DOMAIN_TREND, (),
       "尾盘放量突破20日新高（收盘突破前20日高点 + 量比≥1.3 + MA20>MA60 + MACD正）："
       "突破追涨口径，与 P1 趋势前提同向。"),
    _i("P4-16", DOMAIN_TREND, (),
       "尾盘强势缩量整理（MA5>MA10>MA20 + 涨幅 -1~2% + 量比≤1 + MACD正）："
       "上升趋势中的缩量蓄势，与 P1 多头前提同向。"),
    # ---------------- P5 ----------------
    _i("P5-09", DOMAIN_MIXED, (R_NEGATIVE_PCT, R_DEEP_SEA, R_NEAR_MA20),
       "机构龙虎缩量回踩的定义就是「当日 pct ≤ 0 的缩量回踩」，"
       "P1 的波段涨幅分项与深海防线都在惩罚这个动作本身。"),
    _i("P5-26", DOMAIN_COUNTER_TREND, (R_TURNOVER, R_HIGH_BIAS),
       "首板低开候补：原帖 20 亿流通市值口径，与 P1 的 120 亿下限直接矛盾（已被票池掩盖）。"
       "已在 config.yaml 把 s26_circ_mv_min_wan 对齐到 120 亿 —— 这是让参数第一次真正生效。"
       "归入反向域是为了在全局地板被下调时仍能被独立评估；"
       "p5 救援通道默认关闭（见 core/scan/rescue_lane.py 的 _rescue_cap_for_pool），"
       "因为首板票在 P1 池里本就存在，问题只在打分。"),
    _i("P5-27", DOMAIN_MIXED, (R_UPPER_SHADOW, R_CROWDING),
       "龙头首阴低吸要求「开盘即最高、收盘回落 ≥2.4%」，这必然生成一根长上影；"
       "P1 的一日游高位长上影扣 4 分正是扣它。"),
    _i("P5-20", DOMAIN_MIXED, (R_DRAWDOWN, R_HIGH_BIAS, R_DEEP_SEA, R_CROWDING, R_UPPER_SHADOW),
       "龙回头下影承接要求「近 20 日涨 ≥28% 后 A 字回调」，"
       "回调阶段必然触发 P1 的 60 日深回撤闸（≥20%）与高位熔断。"
       "判 mixed 而非 counter_trend：回调时往往仍在 MA20 上方，P1 entry 闸能放行，"
       "吃亏的是打分侧 —— 靠 relief 处理已足够，换票源反而会丢掉 P1 的结构保护。"),
    # 【2026-11-30 用户定档：直接买入档】全球实践移植的两条盘后战法。
    # 注意：旧实现它们**不在** _P5_ACTION_PRIORITY 里，而 p5_hits_are_actionable 对
    # 清单外战法「保守放行」⇒ 档位摘要显示「观察」但门禁判「可交易」，两个口径打架。
    # 现已在 _P5_ACTION_PRIORITY 补登为「低吸」，与实际接线一致。
    _i("P5-24", DOMAIN_TREND, (),
       "缩量回踩十日线（MA5>MA10>MA20 + 回踩触及 MA10 + 缩量 + MA20 上行）："
       "与 P1 多头前提同向。2026-11-30 用户明确定档为「直接买入档」（低吸档、单发进池）。"),
    _i("P5-28", DOMAIN_TREND, (),
       "温和放量新高·资金配合（20 日新高 + 量比 1.0~2.2 + 主力/机构净买同向 + MA60 上方）："
       "O'Neil pivot breakout 叠加资金面确认，与 P1 趋势前提同向。"
       "2026-11-30 用户明确定档为「直接买入档」（追涨档、单发进池）。"),
    # 【2026-12-19 策略重构新增三条 P5 战法】均按右侧趋势/资金确认口径，与 P1 前提同向。
    _i("P5-29", DOMAIN_TREND, (),
       "量价齐升·资金回流（主力净流入阈值之上 + 量比≥1.2 + 涨幅 1~6% + 站上 MA20 + 机构/获利盘健康）："
       "趋势与资金同向确认，与 P1 趋势前提一致。"),
    _i("P5-30", DOMAIN_TREND, (),
       "多头缩量回踩十日线（MA5>MA10>MA20>MA60 + 回踩 MA10 缩量企稳 + MACD 柱>0）："
       "强势趋势中的回踩低吸，与 P1 多头前提同向。"),
    _i("P5-31", DOMAIN_TREND, (),
       "低波趋势稳步向上（ATR≤4 + MA20>MA60 + 收盘>MA20 + 温和量比 + 获利盘≥50）："
       "低波动趋势跟随，与 P1 趋势前提同向。"),
    # 【ERA4 2026-12-29 全局审计优化 · 9 条新增策略的意图登记】
    # 统一依据：本机 2026-03-25~2026-12-28 日线因子 IC + 公开研究（低波/反转/52周高点/红利/MAX）
    _i("P3-16", DOMAIN_MIXED, (R_HIGH_BIAS,),
       "52周高点低波启动：距 250 日高点 -1% 内 + ATR≤3.5 + 主力净流入；"
       "高位 proximity 会撞 P1 的高位乖离降权，但不破位，仅需 relief。"),
    _i("P3-17", DOMAIN_COUNTER_TREND,
       (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_DRAWDOWN, R_MACD_FLIP),
       "超跌低波资金回流：ret20<0 + 低 ATR + 主力净流入，属于短期反转域，"
       "与 P1 的高分趋势前提存在张力，需要 relief 避免打分侧误伤。"),
    _i("P3-18", DOMAIN_COUNTER_TREND,
       (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_DRAWDOWN),
       "分红低波温和吸筹：ret20<5 + 股息率>0.5 + 低 ATR + 主力净流入，"
       "属于低波红利/反转域，P1 的波段涨幅与深海防线会误伤。"),
    _i("P4-21", DOMAIN_MIXED, (R_TURNOVER,),
       "尾盘低波资金承接：低 20 日波动 + ret20<5 + 缩量 + 主力净流入；"
       "低换手可能被 P1 股性呆滞闸误伤，需 relief。"),
    _i("P4-22", DOMAIN_MIXED, (R_NEAR_MA20, R_TURNOVER),
       "尾盘MA10缩量回踩：贴 MA10 ±3% + 缩量 + 主力净流入，回踩动作会被 P1 近 MA20 闸压分。"),
    _i("P4-23", DOMAIN_COUNTER_TREND,
       (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_DRAWDOWN, R_TURNOVER),
       "尾盘分红低波吸筹：ret20<0 + 股息 + 低 ATR + 资金，属于反转/红利域，需 relief。"),
    _i("P5-32", DOMAIN_MIXED, (R_HIGH_BIAS,),
       "52周高点低波突破：距 250 日高点 -1% 内 + 低 ATR + 主力净流入；仅高位乖离有张力。"),
    _i("P5-33", DOMAIN_COUNTER_TREND,
       (R_DEEP_SEA, R_NEAR_MA20, R_NEGATIVE_PCT, R_DRAWDOWN, R_TURNOVER),
       "超跌低波红利承接：ret20<0 + 低 ATR + 股息 + 主力净流入，反转/红利域，需 relief。"),
    _i("P5-34", DOMAIN_MIXED, (R_NEAR_MA20, R_TURNOVER),
       "低波缩量MA10资金承接：贴 MA10 + 缩量 + 主力净流入，回踩低吸动作会被 P1 压分。"),
)}


# =============================================================================
# 查询接口
# =============================================================================

def _norm_sid(strategy_name: str) -> str:
    """把 "P4-04·★倍量过左峰" / "p4-13" / "P4-04" 统一折算成 "P4-04"。"""
    s = str(strategy_name or "").strip().upper()
    if not s:
        return ""
    head = s.split("·")[0].split(" ")[0].split("|")[0]
    return head.strip()


def intent_for(strategy_name: str) -> StrategyIntent:
    """查意图；未登记的战法返回保守默认（trend + 无减免）。"""
    sid = _norm_sid(strategy_name)
    got = REGISTRY.get(sid)
    if got is not None:
        return got
    return StrategyIntent(sid=sid, domain=DOMAIN_TREND, relief=(), note="未登记（默认保守口径）")


def domain_of(strategy_name: str) -> str:
    return intent_for(strategy_name).domain


def is_counter_trend(strategy_name: str) -> bool:
    return domain_of(strategy_name) == DOMAIN_COUNTER_TREND


def counter_trend_ids() -> FrozenSet[str]:
    return frozenset(sid for sid, it in REGISTRY.items()
                     if it.domain == DOMAIN_COUNTER_TREND)


def relief_for_hits(strategy_names: Iterable[str]) -> FrozenSet[str]:
    """把一组命中的战法折算成「本轮可用的减免标记并集」。

    只有真正命中的战法才提供减免 —— 没命中就不该享受它带来的宽容。
    """
    out: set = set()
    for name in strategy_names or ():
        out.update(intent_for(name).relief)
    return frozenset(out)


def has_relief(relief: FrozenSet[str], token: str) -> bool:
    return token in (relief or ())


def describe(strategy_name: str) -> str:
    it = intent_for(strategy_name)
    rel = ",".join(it.relief) if it.relief else "-"
    return f"{it.sid}|domain={it.domain}|relief={rel}"


__all__ = [
    "DOMAIN_TREND", "DOMAIN_COUNTER_TREND", "DOMAIN_MIXED",
    "R_HIGH_BIAS", "R_CROWDING", "R_UPPER_SHADOW", "R_DEEP_SEA", "R_DRAWDOWN",
    "R_MACD_FLIP", "R_NEGATIVE_PCT", "R_NEAR_MA20", "R_TURNOVER",
    "ALL_RELIEFS", "StrategyIntent", "REGISTRY",
    "intent_for", "domain_of", "is_counter_trend", "counter_trend_ids",
    "relief_for_hits", "has_relief", "describe",
]
