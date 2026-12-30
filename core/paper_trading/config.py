# -*- coding: utf-8 -*-
"""
core/paper_trading/config.py — 模拟盘配置读取

【职责】
从项目根 config.yaml 的 paper_trading 段读取模拟盘参数，并提供安全默认值。

【设计原则】
  · 配置缺失 / 解析失败 → 全部回落 DEFAULT，绝不让模拟盘因配置问题崩掉守护进程。
  · 费率口径（A 股市场通行值，落地前建议再核一次官方公告）：
      - 印花税 0.05%：仅卖出单边征收。
      - 券商佣金 0.03%：买卖双边，按券商实际费率配置，此处为默认值。
      - 过户费 0.001%：买卖双边按成交额收取。
      - 证管费 / 经手费：已包含在券商佣金内，不重复计。
  · 时区固定 Asia/Shanghai；交易日历由主库 dim_trade_calendar 提供。
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

_log = logging.getLogger(__name__)


DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "initial_capital": 1000000.0,
    # 【V30.11 策略优选实验 2026-11-04】仓位模式改造
    #   旧：position_pct（占总资产比例），单票 = 总资产 × position_pct
    #   新：fixed_amount_per_position（固定金额），单票 = 固定金额，与总资产脱钩
    #      → 20 只 × 5 万 = 100 万，每只风险敞口一致，便于按战法横向比较收益
    "position_mode": "fixed_amount",   # fixed_amount | pct
    "fixed_amount_per_position": 50000.0,
    "position_pct": 0.20,
    "max_positions": 20,
    # 分池买入时间窗（2026-12-21B）：P3 10:30–14:29；P4 14:30–14:56；P5 次日验证后
    "entry_window_enabled": True,
    "entry_priority_after_1430": True,
    "entry_max_chase_pct": 3.0,
    # 【2026-11-17 用户调整】止盈止损统一为 +6% / -3%（不再按板差异化）：
    #   实验目的是「同口径比较各战法胜率与盈亏比」，按板差异化止损会引入
    #   额外变量（创业板/科创板止损更宽 → 天然盈亏更好），污染战法归因。
    "stop_loss_pct": -3.0,
    "take_profit_pct": 6.0,
    # 【2026-11-05 新增】当日跌幅离场：相对**昨收**的当日跌幅达到该阈值即无条件卖出，
    #   与你持仓成本盈亏无关（浮盈状态也跑）。
    #   与 stop_loss_pct 的区别：止损看的是「买入价」，这条看的是「今天的跌幅」。
    #   负数 = 启用（-3.0 = 当日跌 3% 就跑）；0 = 关闭。
    "day_drop_exit_pct": -3.0,
    # 【2026-11-17 新增】当日涨幅离场：相对**昨收**的当日涨幅达到该阈值即无条件卖出，
    #   与持仓成本盈亏无关（浮亏状态也跑，止盈性质）。
    #   与 take_profit_pct 的区别：止盈看的是「买入价」，这条看的是「今天的涨幅」。
    #   正数 = 启用（6.0 = 当日涨 6% 就跑）；0 = 关闭。
    "day_rise_exit_pct": 6.0,
    # 【2026-11-19 审计修复·双锚点冲突】当日跌幅/涨幅两条线的执行开关。
    # 背景：止损/止盈锚定买入价，当日两条线锚定昨收 —— 买入价与昨收的距离 =
    # 信号日已涨/跌的幅度，导致每笔仓位真实止损宽度随机漂移（约 -1% ~ -6.7%），
    # 且在「买入价高出昨收 6%」时当日涨幅线会变成必亏出场器（低于成本的"止盈"）。
    # shadow = 只记录「若执行会触发的时点/价格」到
    #   data/runtime/observability/day_line_shadow.jsonl，不卖出（当前默认）；
    # enforce = 恢复旧行为（触及即按当日线卖出）。
    # 观察 2 周、用影子账本数据判定后，再切 enforce 或正式删除这两条线。
    "day_exit_mode": "shadow",
    # 【2026-11-18 用户抛出要求】破均线离场（两条，均与持仓盈亏无关，涨跌都卖）：
    #   ① 现价 < MA20（截至昨日收盘的 20 日均线）→ 立即 100% 清仓；
    #   ② 现价 < MA10 且时间 ≥ 14:55 仍未拉回均线上方 → 强制清仓
    #      （14:55 前破 10 日线不卖，给日内拉回机会）。
    "ma_exit_enabled": True,
    "ma_break_exit_period": 20,
    "ma10_late_exit_period": 10,
    "ma_late_check_time": "14:55",
    "ma20_late_check_minute": 890,     # 【2026-12-24】MA20 破位尾盘检查时点(14:50=890)，此前破线不卖
    "ma_bear_filter_enabled": True,    # 【2026-12-24】均线空头排列(MA5<MA10<MA20)一律不买入
    # 【2026-12-24 入场时机优化】不追高 + 回踩确认（作用于待执行器 _execute_pending_generic）
    "entry_pullback_confirm": True,    # 回踩确认总开关：现价须回到 MA5×(1+tol) 之内才买
    "entry_pullback_mode": "shadow",   # shadow=只记录不拦（先观察）| enforce=真拦
    "entry_pullback_ma5_tol_pct": 2.0, # 回踩确认容差（%）：现价 ≤ MA5×(1+该%)
    "entry_chase_all_pools": False,    # 是否把"不追高"也套到 P5 次日池（默认放行隔夜跳空）
    "entry_vwap_confirm": True,        # 回踩确认用 VWAP（现价 ≤ 当日成交均价 = amount/volume）
    "entry_vwap_tol_pct": 0.0,         # VWAP 容差（%）：现价 ≤ VWAP×(1+该%)
    "entry_pullback_use_ma5": False,   # 是否叠加 MA5 做回踩参照（默认只用 VWAP，严格"≤VWAP"口径）
    "entry_pullback_intent_gate_mode": "shadow",  # E3/P1-1 战法意图分闸：off/shadow/enforce
    "stop_loss_by_board": {
        "main": -3.0,
        "chi_next": -3.0,
        "star": -3.0,
    },
    "enforce_t_plus_1": True,
    "lot_size": 100,
    # 【V30.12 2026-11-04 执行成本 realism】
    # 旧值 0.0 = 假设「信号价就是成交价」，比现实乐观，会系统性高估策略收益。
    # A 股小盘股实盘买卖价差约 0.1%（买一/卖一 + 冲击成本），取 0.1% 作为保守值。
    # 后果：模拟盘收益会比之前低一点 —— 这是真实，不是变差。
    # 详见 core/stop_rule_backtest.py（同一滑点口径用于回测与模拟盘）。
    "slippage_pct": 0.1,
    # 【2026-11-19 用户关闭到期强平】最长持有交易日数：0 = 不启用。
    # 到期强平已移除，卖出只走原有规则（止损/止盈/当日跌幅/当日涨幅/破均线）。
    # 回测与模拟盘共用此参数（否则测的和跑的不是同一套规则）。
    "max_hold_days": 0,
    "cohort_days": 100,
    "monitor_interval_sec": 30,
    "quote_stale_deviation_pct": 20.0,
    # 【买入企微推送】模拟盘每成交一笔买入，异步推送到企业微信（名称/买入价/股数/金额/止损止盈）。
    # 受全局通知总闸(notification.enabled)与企微总控(is_wechat_push_master_enabled)双重约束；
    # 置 False 可单独关闭"买入推送"而保留其它推送。
    "notify_buys": True,
    "notify_sells": True,
    # 【2026-11-19 审计补丁A·规则版本戳】每次改变交易行为的规则上线就 +1（shadow 观察类改动不改版本）。
    # 规则：仓位/订单/净值行都盖 rule_version；归因报表按版本出表、不跨版本合并；
    # 版本切换日即新 cohort 起点（报表用 MIN(trade_date) WHERE rule_version=X 作为 cohort_start）。
    # 历史 NULL 行 = 版本化之前的混账期（11-04~11-19），报表需单独标注、不得与版本行合并。
    # 【P0 2026-11-30】v2026-11-19A → v2026-12-01A：exit_mode 切 atr（ATR 阶梯/风险预算）、
    # 红牌+H1 情绪硬闸、卖出冷却上线。存量 17 只 legacy 仓仍含旧戳（进场版本），
    # 卖出流水按「仓位进场版本」继承（engine SELL 落库已改），新旧口径永不混表。
    "rule_version": "v2026-12-28A",
    # 【P1 2026-11-30】卖出冷却：同一只票卖出后 N 个交易日内禁止重开仓（含卖出当日）。
    # 背景：30 秒监控 + 2.5 分钟扫描下，止损卖出的票当日又被扫描信号买回，
    # 形成「卖出→回买→再止损」的手续费绞肉机。1 = 当日禁回买、次一交易日恢复；
    # 2 = 次日也禁；0 = 关闭。只拦买入，信号照常落库。
    "rebuy_cooldown_days": 1,
    # 【2026-12 第二批】模拟盘入场分数下限：综合分低于该值的信号不建仓。
    # 为什么必须有这一层：parse_signal_row 只过滤观察池/C 级/0% 仓位；
    # 扫描侧 push_min_score 管的是「推不推送」，不是「买不买」—— 此前买入链
    # 对分数没有任何绝对下限，边缘分信号会直接变成仓位。
    # 0 = 关闭（保持历史行为）。mode=shadow 只记录「本会拦下」的信号到
    # observability/risk_gate_shadow.jsonl（五步法：先留痕对比，再 enforce）。
    "min_signal_score": 0.0,
    "min_signal_score_mode": "shadow",  # shadow（只记录）| enforce（真拦）
    # ==================== 【2026-11-27 出场阶梯 v3 · 可执行】====================
    # 背景：旧规则是「-3% 固定止损 / +6% 固定止盈 / 固定 5 万每只」。
    # 三个致命问题（都是 2026-11-27 复盘时逐条确认的）：
    #   ① 固定 -3% 止损把「止损宽度」和「仓位规模」两个独立变量绑死了：
    #      低波动票（ATR 1%）被 -3% 止损切成"3 倍 ATR"，噪声必然打掉；
    #      高波动票（ATR 4%）的 -3% 止损不到 1 个 ATR，等于开盘就被洗。
    #      → 换成「宽度 = max(1.2×ATR14, 结构位距离)，上限 4.5%」+「股数按风险预算反推」。
    #   ② 固定 +6% 止盈把每笔的 payoff 锁死，一笔 3R 的大波段和 1R 的小波段同价卖出。
    #      → 换成 +0.8R 卖 1/3（落袋+保本）→ +1.5R 卖 1/3 → 余仓 ATR 移动止盈。
    #   ③ 没有时间维度：不涨不跌的票无限期占用资金（机会成本是负收益）。
    #      → 换成 T+3 未达 0.5R 且未创新高即换仓。
    # exit_mode 是总开关：legacy = 旧规则（保留为 control 组，可随时回退）；
    # atr = 新阶梯。切换即 bump rule_version，归因报表不跨版本合并。
    "exit_mode": "legacy",              # legacy | atr
    "atr_period": 14,                   # Wilder ATR 周期（只用买入日之前的 bar）
    "atr_k_stop": 1.2,                  # 止损宽度 = k × ATR%（海龟 2N 的紧档，A股 T+1 适配）
    "atr_k_stop_shadow": 1.8,           # q5a 影子 A/B 宽度（默认不改 live）
    "atr_k_stop_shadow_mode": "shadow", # shadow | off
    "stop_cap_pct": 7.0,                # 止损宽度上限（%）：封顶时落 capped=1 标记【2026-12-24】4.5→7.0 放宽高波动票
    "stop_cap_atr_mult": 0.9,           # ATR 自适应封顶：上限 = max(stop_cap_pct, k×ATR%)，高波动票止损不被压过紧
    "min_stop_width_pct": 1.0,          # 止损宽度下限（%）：< 此值视为数据异常拒绝开仓
    "atr_min_bars": 15,                 # ATR 可用最少历史 bar 数；不足则拒绝开仓
    "leg1_r": 1.0,                      # 第一腿触发（R 倍数）【2026-12-24】0.8→1.0 止盈略微抬高
    "leg2_r": 2.0,                      # 第二腿触发（R 倍数）【2026-12-24】1.5→2.0 强势余仓跑得更远
    "leg1_frac": 0.3333,                # 第一腿卖出比例
    "leg2_frac": 0.3333,                # 第二腿卖出比例
    "breakeven_fee_pct": 0.5,           # 保本线加的来回费用（%）
    "trail_k_atr": 1.5,                 # 余仓移动止盈 = 最高价 − k×ATR
    "time_stop_days": 3,                # 时间止损：持有 N 个交易日
    "time_stop_min_r": 0.5,             # 且涨幅未达该 R 倍数
    "ma_after_breakeven_only": True,    # 破均线只在已保本后生效（防开盘噪声双杀）
    # 风险预算（替代 fixed_amount 的「固定金额」口径）
    # sizing_mode：
    #   fixed_amount = 旧口径：每只固定金额（与波动无关，比较公平但风险不等）
    #   risk_budget  = 新口径：股数 = min(单票标准槽位, 单笔风险上限, 剩余组合热度, 单票市值上限)
    #                  即「风险决定上限、槽位决定常态」—— 既保证战法横向可比（槽位一致），
    #                  又保证低波动/高波动票的单笔风险都不越预算（这是专业台子的做法）。
    "sizing_mode": "risk_budget",       # fixed_amount | risk_budget【2026-12-24】切风险预算：止损放宽时每笔风险不变
    "risk_pct_per_trade": 0.6,          # 单笔最大风险占净值 %
    "portfolio_risk_pct": 6.0,          # 组合总热度上限（全部持仓同时在险的风险合计）%
    "max_position_pct": 10.0,           # 单票市值上限占净值 %（宽度太窄时兜底）
    # 【2026-12-22 P1-5/6/7/8/9】组合与执行侧新增闸门（默认即启用；可被 config.yaml 覆盖）
    "max_gross_exposure_pct": 60.0,     # 组合总市值/总资产上限 %（60 = 六成仓）
    "fixed_amount_risk_cap": True,      # fixed_amount 与风险预算对齐（取 min）
    "liquidity_enabled": True,          # 流动性/冲击成本闸
    "liquidity_max_participation_pct": 1.0,   # 单笔占近 20 日成交额上限 %
    "liquidity_impact_coef": 0.5,       # 参与率→额外滑点系数（百分点/1%参与率）
    "limit_up_near_pct": 0.2,           # 涨停近价保护：距涨停 < 该% 且量能异常→视为买不到
    "flow_proxy_enabled": True,         # 资金流替代口径（量价强度）标注开关
    # 【2026-11-27 兜底口径】ATR 不可得（历史 K 线不足 / ATR=0）时怎么办。
    #   legacy_fixed = 退回旧固定止损（-3% + 固定金额）：能继续交易，但这一笔的宽度
    #                  与波动无关，且必须用 exit_mode=atr_fallback 单独标记，归因不混账；
    #   skip         = 直接不买（fail-closed：没有可靠宽度就不下注）。
    # 为什么默认 skip 而不是「静默用 4.5% 封顶兜底」：
    #   4.5% 是对高波动票的上限，套到一只安静的低波动票上等于给了它 3 倍宽的止损 ——
    #   单笔亏损翻三倍而收益机会没变，是典型的「用错误的宽度下正确的注」。
    #   但如果生产环境里数据缺口很大（verify_system P0-16 会报覆盖率），
    #   把这里改成 legacy_fixed 可以让系统继续跑，代价是这批样本要单独看。
    "atr_unavailable_action": "skip",   # skip | legacy_fixed
    # 组合级风控
    "max_per_sector": 3,                # 同行业最多持仓数（防板块集中度爆掉）
    "sector_column": "industry",        # 行业字段来源（dim_security / stock_basic）
    "regime_gate_mode": "shadow",       # shadow=只记录 | enforce=按 regime 拦买
    "regime_block_sentiment": ["冰点"],  # sentiment_key 命中即禁新开（enforce 时生效）
    "regime_block_primary": ["退潮防守"],  # primary.status 含该串即禁新开
    # 组合熔断（连续亏损/单日回撤 → 停开新仓）
    "circuit_breaker_enabled": True,
    "cb_daily_loss_pct": -2.5,          # 单日净值跌幅达到该值 → 停开新仓
    "cb_consecutive_losses": 3,         # 连续 N 笔亏损 → 停开新仓
    "cb_cooldown_days": 2,              # 熔断后冷却交易日数
    "fee": {
        "commission_rate": 0.0003,
        "commission_min": 5.0,
        "stamp_tax_rate": 0.0005,
        "transfer_fee_rate": 0.00001,
    },
}


def _f_num(v: Any, default: float) -> float:
    """宽松数值转换（只用于取绝对值等预处理，不做范围校验）。"""
    try:
        fv = float(v)
        return default if fv != fv else fv
    except (TypeError, ValueError):
        return float(default)


def _safe_pos(v: Any, default: float, lo: float, hi: float) -> float:
    """把配置值收进 [lo, hi]；非法/缺失回落 default（越界即视为写错，不静默生效）。"""
    try:
        fv = float(v)
    except (TypeError, ValueError):
        _log.warning("配置值 %r 解析失败，回落默认 %s", v, default)
        return float(default)
    if fv != fv or fv < lo or fv > hi:  # NaN 或越界
        _log.warning("配置值 %s 越界（应在 %s~%s），回落默认 %s", v, lo, hi, default)
        return float(default)
    return fv


def _parse_hhmm(text: Any, default: int) -> int:
    """把 "HH:MM" 解析为当日分钟数；非法输入回落 default。"""
    try:
        parts = str(text or "").strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (IndexError, TypeError, ValueError):
        pass
    return default


def _load_yaml_section() -> Dict[str, Any]:
    """读取 config.yaml 顶层 dict 中的 paper_trading 段。"""
    try:
        import yaml  # type: ignore
    except ImportError:
        _log.debug("PyYAML 缺失，模拟盘配置回落默认值")
        return {}
    here = os.path.abspath(os.path.dirname(__file__))
    project_root = os.path.abspath(os.path.join(here, "..", ".."))
    path = os.path.join(project_root, "config.yaml")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            return {}
        section = data.get("paper_trading") or {}
        return section if isinstance(section, dict) else {}
    except Exception as e:  # noqa: BLE001
        _log.warning("config.yaml paper_trading 段解析失败，回落默认值: %s", e)
        return {}


_RAW_SECTION: Optional[Dict[str, Any]] = None


def _raw_section() -> Dict[str, Any]:
    global _RAW_SECTION
    if _RAW_SECTION is None:
        _RAW_SECTION = _load_yaml_section()
    return _RAW_SECTION


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


@dataclass
class PaperTradingConfig:
    """模拟盘运行参数（全部字段带安全默认值）。"""

    enabled: bool = False
    initial_capital: float = 1000000.0
    # 【V30.11】仓位模式：fixed_amount（固定金额/只）| pct（占总资产比例）
    position_mode: str = "fixed_amount"
    fixed_amount_per_position: float = 50000.0
    position_pct: float = 0.20
    max_positions: int = 20
    # 2026-12-21 买入时间窗：11:00 前不新开仓；14:30 后优先执行；卖出不受限
    entry_window_enabled: bool = True
    entry_priority_after_1430: bool = True
    entry_max_chase_pct: float = 3.0
    stop_loss_pct: float = -3.0
    take_profit_pct: float = 6.0
    # 【2026-11-05】当日跌幅离场阈值（负数；0=关闭）。相对昨收，与持仓盈亏无关。
    day_drop_exit_pct: float = -3.0
    # 【2026-11-17】当日涨幅离场阈值（正数；0=关闭）。相对昨收，与持仓盈亏无关（止盈性质）。
    day_rise_exit_pct: float = 6.0
    # 【2026-11-19 审计修复·双锚点冲突】当日两条线的执行开关：shadow=只记录不卖 / enforce=触及即卖
    day_exit_mode: str = "shadow"
    # 【2026-11-18】破均线离场：MA20 立即清仓；MA10 需 ≥14:55 仍未拉回才清仓（涨跌都卖）
    ma_exit_enabled: bool = True
    ma_break_exit_period: int = 20
    ma10_late_exit_period: int = 10
    ma_late_check_time: str = "14:55"
    ma20_late_check_minute: int = 890
    ma_bear_filter_enabled: bool = True
    entry_pullback_confirm: bool = True
    entry_pullback_mode: str = "shadow"
    entry_pullback_ma5_tol_pct: float = 2.0
    entry_chase_all_pools: bool = False
    entry_vwap_confirm: bool = True
    entry_vwap_tol_pct: float = 0.0
    entry_pullback_use_ma5: bool = False
    entry_pullback_intent_gate_mode: str = "shadow"
    ma_late_check_minute: int = field(default=895, init=False)
    # 【P0 修复 2026-10-19】按板止损 dict（key=main/chi_next/star，value=负百分比）
    stop_loss_by_board: Dict[str, float] = field(default_factory=lambda: {"main": -3.0, "chi_next": -5.0, "star": -5.0})
    enforce_t_plus_1: bool = True
    lot_size: int = 100
    # 【V30.12】滑点：买入上浮、卖出下调；0 = 理想化（不真实）
    slippage_pct: float = 0.1
    # 【2026-11-19 用户关闭到期强平】最长持有交易日数；0 = 不启用（卖出只按原有规则）
    max_hold_days: int = 0
    cohort_days: int = 100
    monitor_interval_sec: int = 30
    quote_stale_deviation_pct: float = 20.0
    notify_buys: bool = True
    notify_sells: bool = True
    notify_attribution: bool = True
    # 【2026-11-19 审计补丁A】规则版本戳（每次改变交易行为的规则 +1；报表按版本切分）
    # 【P0 2026-11-30】v2026-11-19A → v2026-11-30A（exit_mode=atr + 红牌硬闸 + 卖出冷却上线）
    rule_version: str = "v2026-12-28A"
    # 【P1 2026-11-30】卖出冷却：卖出后 N 个交易日内禁重开仓（0=关闭）
    rebuy_cooldown_days: int = 1
    # 【2026-12 第二批】入场分数下限（0=关闭）+ 执行模式（shadow 只记录 / enforce 真拦）
    min_signal_score: float = 0.0
    min_signal_score_mode: str = "shadow"
    # ==================== 【2026-11-27 出场阶梯 v3】====================
    # 出场模式总开关：legacy = 旧 -3%/+6% 规则（control 组）；atr = ATR 阶梯（新规则）
    exit_mode: str = "legacy"
    atr_period: int = 14
    atr_k_stop: float = 1.2
    atr_k_stop_shadow: float = 1.8
    atr_k_stop_shadow_mode: str = "shadow"
    stop_cap_pct: float = 7.0
    stop_cap_atr_mult: float = 0.9
    min_stop_width_pct: float = 1.0
    atr_min_bars: int = 15
    leg1_r: float = 1.0
    leg2_r: float = 2.0
    leg1_frac: float = 0.3333
    leg2_frac: float = 0.3333
    breakeven_fee_pct: float = 0.5
    trail_k_atr: float = 1.5
    time_stop_days: int = 3
    time_stop_min_r: float = 0.5
    ma_after_breakeven_only: bool = True
    risk_pct_per_trade: float = 0.6
    portfolio_risk_pct: float = 6.0
    max_position_pct: float = 10.0
    # 【2026-12-22 P1-5】总仓位上限：组合总市值 / 总资产 ≤ 该比例（60 = 六成仓）
    max_gross_exposure_pct: float = 60.0
    # 【2026-12-22 P1-6】fixed_amount 与风险预算对齐：单票目标 = min(固定额, 风险预算额)
    fixed_amount_risk_cap: bool = True
    # 【2026-12-22 P1-7】流动性/冲击成本：参与率上限（占近20日成交额%）与冲击系数
    liquidity_enabled: bool = True
    liquidity_max_participation_pct: float = 1.0
    liquidity_impact_coef: float = 0.5
    # 【2026-12-22 P1-8】涨停封板近价保护：现价距涨停价 < near_pct% 且量能异常 → 视为买不到
    limit_up_near_pct: float = 0.2
    # 【2026-12-22 P1-9】资金流替代口径（量价强度）是否入打分标注
    flow_proxy_enabled: bool = True
    # 仓位口径：fixed_amount（固定金额/只）| risk_budget（风险预算，见 DEFAULT_CONFIG 注释）
    sizing_mode: str = "risk_budget"
    # ATR 不可得时的兜底：skip（不买）| legacy_fixed（退回旧固定止损，单独标记口径）
    atr_unavailable_action: str = "skip"
    max_per_sector: int = 3
    # 【2026-12-01 P0-1/U11】票源统一模式：off=不过滤 | shadow=只留痕（默认）| enforce=真过滤
    paper_source_unify_mode: str = "shadow"
    # 【2026-12-01 U2 · Cohort C】fixed_amount 净值 clamp：单票 = clamp(pct×当日在册净值, min, max)
    # 逐笔按下单时点净值重算（任何 -5% 净值事件在下一笔即生效）；顺周期降杠杆是主动选择。
    fixed_amount_nav_clamp: bool = True
    fixed_amount_pct_nav: float = 0.0167
    fixed_amount_min: float = 40000.0
    fixed_amount_max: float = 60000.0
    # 【2026-12-01 U5 · Cohort C】临时分数带（分池 × 批内分位 20–90 通过；expires_on = P0-2 新刻度落地）
    temp_score_band_mode: str = "enforce"
    temp_score_band_lo_pct: float = 20.0
    temp_score_band_hi_pct: float = 90.0
    # 【2026-12-01 U14】P3 delay-not-drop：09:30–09:45 仅登记缓单，09:46 刷新锚价重放（09:25 竞价不受影响）
    p3_delay_mode: str = "enforce"
    sector_column: str = "industry"
    regime_gate_mode: str = "shadow"
    regime_block_sentiment: List[str] = field(default_factory=lambda: ["冰点"])
    regime_block_primary: List[str] = field(default_factory=lambda: ["退潮防守"])
    circuit_breaker_enabled: bool = True
    cb_daily_loss_pct: float = -2.5
    # 【2026-12-01 U3b】盘中 NAV 代理三级：黄灯（只告警展示）与全清（BREAKER_EXIT）
    cb_warn_pct: float = -2.0
    cb_intraday_full_exit_pct: float = -3.5
    cb_consecutive_losses: int = 3
    cb_cooldown_days: int = 2
    commission_rate: float = 0.0003
    commission_min: float = 5.0
    stamp_tax_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001

    stop_loss_ratio: float = field(default=0.97, init=False)
    take_profit_ratio: float = field(default=1.06, init=False)
    # 当日跌幅离场价比（= 1 + day_drop_exit_pct/100）；0 表示该规则未启用
    day_drop_exit_ratio: float = field(default=0.97, init=False)
    # 当日涨幅离场价比（= 1 + day_rise_exit_pct/100）；0 表示该规则未启用
    day_rise_exit_ratio: float = field(default=1.06, init=False)
    # 板级止损比（运行时按 ts_code 查表）
    stop_loss_ratio_by_board: Dict[str, float] = field(default_factory=dict, init=False)
    # 【2026-11-27】出场阶梯 v3 派生值（% → 小数比例，避免各处重复 /100）
    stop_cap_ratio: float = field(default=0.045, init=False)
    min_stop_width_ratio: float = field(default=0.01, init=False)
    breakeven_fee_ratio: float = field(default=0.005, init=False)

    @property
    def use_atr_exit(self) -> bool:
        """是否启用 ATR 阶梯出场（唯一判定入口，避免各处重复比较字符串）。"""
        return str(self.exit_mode or "").strip().lower() == "atr"

    @property
    def regime_gate_enforced(self) -> bool:
        """regime 闸门是否真的拦买（shadow 只记录）。"""
        return str(self.regime_gate_mode or "").strip().lower() == "enforce"

    def __post_init__(self) -> None:
        self.stop_loss_ratio = 1.0 + float(self.stop_loss_pct) / 100.0
        self.take_profit_ratio = 1.0 + float(self.take_profit_pct) / 100.0
        _drop_pct = float(self.day_drop_exit_pct or 0.0)
        # 只有负数才是「跌幅阈值」；0 / 正数一律视为关闭（正数按涨 3% 卖出显然不是本意）
        self.day_drop_exit_ratio = (1.0 + _drop_pct / 100.0) if _drop_pct < 0 else 0.0
        _rise_pct = float(self.day_rise_exit_pct or 0.0)
        # 只有正数才是「涨幅阈值」；0 / 负数一律视为关闭（【2026-11-17】用户要求当日涨 6% 止盈离场）
        self.day_rise_exit_ratio = (1.0 + _rise_pct / 100.0) if _rise_pct > 0 else 0.0
        # 计算板级比值
        self.stop_loss_ratio_by_board = {
            board: 1.0 + float(pct) / 100.0
            for board, pct in (self.stop_loss_by_board or {}).items()
        }
        # 【2026-11-18】破均线尾段检查时点解析（"HH:MM" → 当日分钟数，默认 14:55=895）
        self.ma_late_check_minute = _parse_hhmm(self.ma_late_check_time, 895)
        # 【2026-11-27】出场阶梯 v3 派生比例（负数/越界一律回落安全默认，
        # 因为这里任何一个值写错都会直接改交易行为，不能静默生效）
        self.stop_cap_ratio = _safe_pos(self.stop_cap_pct, 7.0, 0.1, 30.0) / 100.0
        self.stop_cap_atr_mult = _safe_pos(getattr(self, "stop_cap_atr_mult", 0.9), 0.9, 0.0, 3.0)
        self.min_stop_width_ratio = _safe_pos(self.min_stop_width_pct, 1.0, 0.0, 20.0) / 100.0
        self.breakeven_fee_ratio = _safe_pos(self.breakeven_fee_pct, 0.5, 0.0, 5.0) / 100.0
        # 手搓 PaperTradingConfig(...) 时（测试/脚本路径）同样不能绕过范围校验：
        # 一个 -1 的 atr_k_stop 会让止损宽度变成负数，等于关掉止损却看不出来。
        self.atr_k_stop = _safe_pos(self.atr_k_stop, 1.2, 0.3, 5.0)
        self.leg1_r = _safe_pos(self.leg1_r, 1.0, 0.1, 10.0)
        self.leg2_r = _safe_pos(self.leg2_r, 2.0, 0.2, 20.0)
        self.leg1_frac = _safe_pos(self.leg1_frac, 0.3333, 0.05, 0.9)
        self.leg2_frac = _safe_pos(self.leg2_frac, 0.3333, 0.05, 0.9)
        self.trail_k_atr = _safe_pos(self.trail_k_atr, 1.5, 0.3, 10.0)
        self.risk_pct_per_trade = _safe_pos(self.risk_pct_per_trade, 0.6, 0.05, 5.0)
        self.portfolio_risk_pct = _safe_pos(self.portfolio_risk_pct, 6.0, 0.5, 100.0)
        self.max_position_pct = _safe_pos(self.max_position_pct, 10.0, 1.0, 100.0)
        self.atr_period = int(_safe_pos(self.atr_period, 14, 5, 60))
        self.atr_min_bars = int(_safe_pos(self.atr_min_bars, 15, 5, 120))
        self.time_stop_days = int(_safe_pos(self.time_stop_days, 3, 0, 60))
        self.max_per_sector = int(_safe_pos(self.max_per_sector, 3, 1, 60))
        self.cb_consecutive_losses = int(_safe_pos(self.cb_consecutive_losses, 3, 1, 30))
        self.cb_cooldown_days = int(_safe_pos(self.cb_cooldown_days, 2, 0, 30))
        # 【P1 2026-11-30】卖出冷却天数（0~10；超范围回落默认 1，写错不能静默变成"永不禁买"）
        self.rebuy_cooldown_days = int(_safe_pos(self.rebuy_cooldown_days, 1, 0, 10))
        # 【2026-12 第二批】入场分数下限（0~1000；0=关闭。综合分超过 200 的极少，
        # 上限留宽是防把 min_score 误填成别的量纲时静默生效）
        self.min_signal_score = _safe_pos(self.min_signal_score, 0.0, 0.0, 1000.0)
        _msm = str(self.min_signal_score_mode or "shadow").strip().lower()
        self.min_signal_score_mode = _msm if _msm in ("shadow", "enforce") else "shadow"
        self.cb_daily_loss_pct = -abs(_safe_pos(abs(float(self.cb_daily_loss_pct or 2.5)), 2.5, 0.1, 30.0))
        if str(self.exit_mode or "").strip().lower() not in ("legacy", "atr"):
            self.exit_mode = "legacy"
        if str(self.regime_gate_mode or "").strip().lower() not in ("shadow", "enforce"):
            self.regime_gate_mode = "shadow"
        if str(self.sizing_mode or "").strip().lower() not in ("fixed_amount", "risk_budget"):
            self.sizing_mode = "fixed_amount"
        if str(self.atr_unavailable_action or "").strip().lower() not in ("skip", "legacy_fixed"):
            self.atr_unavailable_action = "skip"

    def resolve_stop_loss_pct(self, ts_code: str) -> float:
        """返回止损百分比（负数）。

        【V30.11 2026-11-04】实验口径统一为 -3%（所有板一致）：
        原按板差异化（创业板/科创板 -5%）会让这两板的止损更宽、
        天然盈亏更好，污染「哪个战法更优」的横向比较，故此处一律取全局值。
        保留 stop_loss_by_board 字段仅为向后兼容，不再参与计算。
        """
        return float(self.stop_loss_pct)

    def resolve_stop_loss_ratio(self, ts_code: str) -> float:
        """按 ts_code 返回止损价比（= 1 + pct/100）"""
        pct = self.resolve_stop_loss_pct(ts_code)
        return 1.0 + float(pct) / 100.0

    def position_amount(self, total_asset: float) -> float:
        """单票目标投入金额。

        fixed_amount 模式：固定金额（默认 5 万/只），与总资产脱钩，
            保证 20 只票的风险敞口一致 → 战法收益可横向比较。
        pct 模式：总资产 × position_pct（向后兼容）。
        """
        mode = str(self.position_mode or "fixed_amount").strip().lower()
        if mode == "pct":
            return max(0.0, float(total_asset) * float(self.position_pct))
        return max(0.0, float(self.fixed_amount_per_position))

    @property
    def fee_section(self) -> Dict[str, float]:
        return {
            "commission_rate": self.commission_rate,
            "commission_min": self.commission_min,
            "stamp_tax_rate": self.stamp_tax_rate,
            "transfer_fee_rate": self.transfer_fee_rate,
        }


def load_config(*, reload: bool = False) -> PaperTradingConfig:
    """读取模拟盘配置；任何异常都回落默认值，绝不抛出。"""
    if reload:
        global _RAW_SECTION
        _RAW_SECTION = None
    merged = _merge(DEFAULT_CONFIG, _raw_section())
    fee = merged.get("fee") or {}

    # 【P0 修复 2026-10-19】按板止损 dict 解析
    raw_board = merged.get("stop_loss_by_board") or {}
    if not isinstance(raw_board, dict):
        raw_board = {}
    # 合并默认值（用户少写某个 key 就用默认；用户写错 key 直接丢弃，不传）
    safe_board: Dict[str, float] = {}
    for k in ("main", "chi_next", "star"):
        v = raw_board.get(k)
        if v is None:
            safe_board[k] = float(DEFAULT_CONFIG["stop_loss_by_board"][k])
            continue
        try:
            fv = float(v)
            # 防御：止损百分比必须是负数且在 -20% ~ 0 之间（>0 是 bug）
            if fv >= 0 or fv < -20.0:
                _log.warning("stop_loss_by_board[%s]=%s 越界，回落默认", k, v)
                fv = float(DEFAULT_CONFIG["stop_loss_by_board"][k])
            safe_board[k] = fv
        except (TypeError, ValueError):
            _log.warning("stop_loss_by_board[%s]=%s 解析失败，回落默认", k, v)
            safe_board[k] = float(DEFAULT_CONFIG["stop_loss_by_board"][k])

    # 【2026-11-05】当日跌幅离场阈值：0 = 关闭；负数启用；正数/越界一律回落默认。
    _raw_drop = merged.get("day_drop_exit_pct", DEFAULT_CONFIG["day_drop_exit_pct"])
    try:
        safe_day_drop_pct = float(_raw_drop)
    except (TypeError, ValueError):
        _log.warning("day_drop_exit_pct=%s 解析失败，回落默认", _raw_drop)
        safe_day_drop_pct = float(DEFAULT_CONFIG["day_drop_exit_pct"])
    if safe_day_drop_pct > 0 or safe_day_drop_pct < -20.0:
        _log.warning(
            "day_drop_exit_pct=%s 越界（应在 -20 ~ 0，正数等于「当日涨3%%就跑」不是本意），回落默认",
            _raw_drop,
        )
        safe_day_drop_pct = float(DEFAULT_CONFIG["day_drop_exit_pct"])

    # 【2026-11-17】当日涨幅离场阈值：0 = 关闭；正数启用；负数/越界一律回落默认。
    _raw_rise = merged.get("day_rise_exit_pct", DEFAULT_CONFIG["day_rise_exit_pct"])
    try:
        safe_day_rise_pct = float(_raw_rise)
    except (TypeError, ValueError):
        _log.warning("day_rise_exit_pct=%s 解析失败，回落默认", _raw_rise)
        safe_day_rise_pct = float(DEFAULT_CONFIG["day_rise_exit_pct"])

    # 【2026-11-19 审计修复】当日两条线执行开关：只接受 shadow / enforce，
    # 非法值回落 shadow（保守失败：宁可不执行，也不让错拼的开关变成"必卖"）
    _raw_day_mode = str(
        merged.get("day_exit_mode", DEFAULT_CONFIG.get("day_exit_mode", "shadow")) or ""
    ).strip().lower()
    safe_day_exit_mode = _raw_day_mode if _raw_day_mode in ("shadow", "enforce") else "shadow"

    # 【2026-11-19 审计补丁A】规则版本戳：任何非空字符串均可，空/非法回落默认版本
    safe_rule_version = str(merged.get("rule_version", DEFAULT_CONFIG["rule_version"]) or "").strip() or str(
        DEFAULT_CONFIG["rule_version"]
    )
    if safe_day_rise_pct < 0 or safe_day_rise_pct > 20.0:
        _log.warning(
            "day_rise_exit_pct=%s 越界（应在 0 ~ 20，负数属于「当日跌幅」口径），回落默认",
            _raw_rise,
        )
        safe_day_rise_pct = float(DEFAULT_CONFIG["day_rise_exit_pct"])

    # 【2026-11-18】破均线周期校验（2~120，越界/非法回落默认；均线周期写错不能静默生效）
    def _safe_ma_period(v: Any, default: int) -> int:
        try:
            iv = int(v)
        except (TypeError, ValueError):
            return default
        return iv if 2 <= iv <= 120 else default

    safe_ma20_period = _safe_ma_period(merged.get("ma_break_exit_period", 20), 20)
    safe_ma10_period = _safe_ma_period(merged.get("ma10_late_exit_period", 10), 10)

    # 【2026-11-27】出场阶梯 v3：枚举类配置只接受白名单值，非法值回落安全默认。
    # 这里不做「猜用户意图」的容错 —— exit_mode 拼错就静默回到 legacy 并 WARN，
    # 绝不会因为拼错就激活一套用户没验证过的出场规则。
    _raw_exit_mode = str(merged.get("exit_mode", "legacy") or "").strip().lower()
    safe_exit_mode = _raw_exit_mode if _raw_exit_mode in ("legacy", "atr") else "legacy"
    if _raw_exit_mode not in ("legacy", "atr"):
        _log.warning("exit_mode=%r 非法（应为 legacy|atr），回落 legacy", merged.get("exit_mode"))
    _raw_gate = str(merged.get("regime_gate_mode", "shadow") or "").strip().lower()
    safe_gate_mode = _raw_gate if _raw_gate in ("shadow", "enforce") else "shadow"
    if _raw_gate not in ("shadow", "enforce"):
        _log.warning("regime_gate_mode=%r 非法（应为 shadow|enforce），回落 shadow", merged.get("regime_gate_mode"))

    def _str_list(v: Any, default: List[str]) -> List[str]:
        if isinstance(v, str):
            items = [x.strip() for x in v.replace("，", ",").split(",") if x.strip()]
            return items or list(default)
        if isinstance(v, (list, tuple)):
            items = [str(x).strip() for x in v if str(x).strip()]
            return items or list(default)
        return list(default)

    # 熔断阈值配置成负数（-2.5 = 单日跌 2.5%）→ 取值时先取绝对值再过校验，再补回负号。
    safe_cb_daily = -abs(_safe_pos(abs(_f_num(merged.get("cb_daily_loss_pct", -2.5), 2.5)), 2.5, 0.1, 30.0))

    try:
        return PaperTradingConfig(
            enabled=bool(merged.get("enabled")),
            initial_capital=float(merged.get("initial_capital", 1000000.0)),
            position_mode=str(merged.get("position_mode", "fixed_amount") or "fixed_amount"),
            fixed_amount_per_position=float(merged.get("fixed_amount_per_position", 50000.0)),
            position_pct=float(merged.get("position_pct", 0.20)),
            max_positions=int(merged.get("max_positions", 20)),
            entry_window_enabled=bool(merged.get("entry_window_enabled", True)),
            entry_priority_after_1430=bool(merged.get("entry_priority_after_1430", True)),
            entry_max_chase_pct=_safe_pos(merged.get("entry_max_chase_pct", 3.0), 3.0, 0.0, 20.0),
            stop_loss_pct=float(merged.get("stop_loss_pct", -3.0)),
            take_profit_pct=float(merged.get("take_profit_pct", 6.0)),
            day_drop_exit_pct=safe_day_drop_pct,
            day_rise_exit_pct=safe_day_rise_pct,
            day_exit_mode=safe_day_exit_mode,
            rule_version=safe_rule_version,
            ma_exit_enabled=bool(merged.get("ma_exit_enabled", True)),
            ma_break_exit_period=safe_ma20_period,
            ma10_late_exit_period=safe_ma10_period,
            ma_late_check_time=str(merged.get("ma_late_check_time", "14:55") or "14:55").strip(),
            ma20_late_check_minute=int(_safe_pos(merged.get("ma20_late_check_minute", 890), 890, 0, 1159)),
            ma_bear_filter_enabled=bool(merged.get("ma_bear_filter_enabled", True)),
            entry_pullback_confirm=bool(merged.get("entry_pullback_confirm", True)),
            entry_pullback_mode=(
                str(merged.get("entry_pullback_mode", "shadow") or "shadow").strip().lower()
                if str(merged.get("entry_pullback_mode", "shadow") or "shadow").strip().lower()
                in ("shadow", "enforce")
                else "shadow"
            ),
            entry_pullback_ma5_tol_pct=_safe_pos(merged.get("entry_pullback_ma5_tol_pct", 2.0), 2.0, 0.0, 30.0),
            entry_chase_all_pools=bool(merged.get("entry_chase_all_pools", False)),
            entry_vwap_confirm=bool(merged.get("entry_vwap_confirm", True)),
            entry_vwap_tol_pct=_safe_pos(merged.get("entry_vwap_tol_pct", 0.0), 0.0, 0.0, 30.0),
            entry_pullback_use_ma5=bool(merged.get("entry_pullback_use_ma5", False)),
            entry_pullback_intent_gate_mode=(
                str(merged.get("entry_pullback_intent_gate_mode", "shadow") or "shadow").strip().lower()
                if str(merged.get("entry_pullback_intent_gate_mode", "shadow") or "shadow").strip().lower()
                in ("off", "shadow", "enforce")
                else "shadow"
            ),
            stop_loss_by_board=safe_board,
            enforce_t_plus_1=bool(merged.get("enforce_t_plus_1")),
            lot_size=int(merged.get("lot_size", 100)),
            slippage_pct=float(merged.get("slippage_pct", 0.1)),
            max_hold_days=int(merged.get("max_hold_days", 0)),
            cohort_days=int(merged.get("cohort_days", 100)),
            monitor_interval_sec=int(merged.get("monitor_interval_sec", 30)),
            quote_stale_deviation_pct=float(merged.get("quote_stale_deviation_pct", 20.0)),
            notify_buys=bool(merged.get("notify_buys", True)),
            notify_sells=bool(merged.get("notify_sells", True)),
            notify_attribution=bool(merged.get("notify_attribution", True)),
            # ---- 【2026-11-27】出场阶梯 v3 ----
            exit_mode=safe_exit_mode,
            atr_period=int(_safe_pos(merged.get("atr_period", 14), 14, 5, 60)),
            atr_k_stop=_safe_pos(merged.get("atr_k_stop", 1.2), 1.2, 0.3, 5.0),
            atr_k_stop_shadow=_safe_pos(merged.get("atr_k_stop_shadow", 1.8), 1.8, 0.3, 5.0),
            atr_k_stop_shadow_mode=(
                str(merged.get("atr_k_stop_shadow_mode", "shadow") or "shadow").strip().lower()
                if str(merged.get("atr_k_stop_shadow_mode", "shadow") or "shadow").strip().lower()
                in ("off", "shadow", "enforce")
                else "shadow"
            ),
            stop_cap_pct=_safe_pos(merged.get("stop_cap_pct", 7.0), 7.0, 0.5, 30.0),
            stop_cap_atr_mult=_safe_pos(merged.get("stop_cap_atr_mult", 0.9), 0.9, 0.0, 3.0),
            min_stop_width_pct=_safe_pos(merged.get("min_stop_width_pct", 1.0), 1.0, 0.0, 20.0),
            atr_min_bars=int(_safe_pos(merged.get("atr_min_bars", 15), 15, 5, 120)),
            leg1_r=_safe_pos(merged.get("leg1_r", 1.0), 1.0, 0.1, 10.0),
            leg2_r=_safe_pos(merged.get("leg2_r", 2.0), 2.0, 0.2, 20.0),
            leg1_frac=_safe_pos(merged.get("leg1_frac", 0.3333), 0.3333, 0.05, 0.9),
            leg2_frac=_safe_pos(merged.get("leg2_frac", 0.3333), 0.3333, 0.05, 0.9),
            breakeven_fee_pct=_safe_pos(merged.get("breakeven_fee_pct", 0.5), 0.5, 0.0, 5.0),
            trail_k_atr=_safe_pos(merged.get("trail_k_atr", 1.5), 1.5, 0.3, 10.0),
            time_stop_days=int(_safe_pos(merged.get("time_stop_days", 3), 3, 0, 60)),
            time_stop_min_r=_safe_pos(merged.get("time_stop_min_r", 0.5), 0.5, -5.0, 10.0),
            ma_after_breakeven_only=bool(merged.get("ma_after_breakeven_only", True)),
            risk_pct_per_trade=_safe_pos(merged.get("risk_pct_per_trade", 0.6), 0.6, 0.05, 5.0),
            portfolio_risk_pct=_safe_pos(merged.get("portfolio_risk_pct", 6.0), 6.0, 0.5, 100.0),
            max_position_pct=_safe_pos(merged.get("max_position_pct", 10.0), 10.0, 1.0, 100.0),
            sizing_mode=(
                str(merged.get("sizing_mode", "risk_budget") or "").strip().lower()
                if str(merged.get("sizing_mode", "risk_budget") or "").strip().lower()
                in ("fixed_amount", "risk_budget")
                else "risk_budget"
            ),
            atr_unavailable_action=(
                str(merged.get("atr_unavailable_action", "skip") or "").strip().lower()
                if str(merged.get("atr_unavailable_action", "skip") or "").strip().lower()
                in ("skip", "legacy_fixed")
                else "skip"
            ),
            max_per_sector=int(_safe_pos(merged.get("max_per_sector", 3), 3, 1, 60)),
            paper_source_unify_mode=str(merged.get("paper_source_unify_mode", "shadow") or "shadow").strip().lower(),
            fixed_amount_nav_clamp=bool(merged.get("fixed_amount_nav_clamp", True)),
            fixed_amount_pct_nav=float(merged.get("fixed_amount_pct_nav", 0.0167) or 0.0167),
            fixed_amount_min=float(merged.get("fixed_amount_min", 40000.0) or 40000.0),
            fixed_amount_max=float(merged.get("fixed_amount_max", 60000.0) or 60000.0),
            # 【2026-12-22 P1】组合/执行侧新增闸门（可被 config.yaml 覆盖）
            max_gross_exposure_pct=_safe_pos(merged.get("max_gross_exposure_pct", 60.0), 60.0, 0.0, 100.0),
            fixed_amount_risk_cap=bool(merged.get("fixed_amount_risk_cap", True)),
            liquidity_enabled=bool(merged.get("liquidity_enabled", True)),
            liquidity_max_participation_pct=_safe_pos(merged.get("liquidity_max_participation_pct", 1.0), 1.0, 0.01, 100.0),
            liquidity_impact_coef=_safe_pos(merged.get("liquidity_impact_coef", 0.5), 0.5, 0.0, 20.0),
            limit_up_near_pct=_safe_pos(merged.get("limit_up_near_pct", 0.2), 0.2, 0.0, 10.0),
            flow_proxy_enabled=bool(merged.get("flow_proxy_enabled", True)),
            temp_score_band_mode=str(merged.get("temp_score_band_mode", "enforce") or "enforce").strip().lower(),
            temp_score_band_lo_pct=float(merged.get("temp_score_band_lo_pct", 20.0) or 20.0),
            temp_score_band_hi_pct=float(merged.get("temp_score_band_hi_pct", 90.0) or 90.0),
            p3_delay_mode=str(merged.get("p3_delay_mode", "enforce") or "enforce").strip().lower(),
            sector_column=str(merged.get("sector_column", "industry") or "industry").strip() or "industry",
            regime_gate_mode=safe_gate_mode,
            regime_block_sentiment=_str_list(
                merged.get("regime_block_sentiment"), ["冰点"]
            ),
            regime_block_primary=_str_list(
                merged.get("regime_block_primary"), ["退潮防守"]
            ),
            circuit_breaker_enabled=bool(merged.get("circuit_breaker_enabled", True)),
            cb_daily_loss_pct=float(safe_cb_daily),
            cb_warn_pct=-_safe_pos(abs(_f_num(merged.get("cb_warn_pct", -2.0), 2.0)), 2.0, 0.1, 30.0),
            cb_intraday_full_exit_pct=-_safe_pos(
                abs(_f_num(merged.get("cb_intraday_full_exit_pct", -3.5), 3.5)), 3.5, 0.1, 30.0
            ),
            cb_consecutive_losses=int(_safe_pos(merged.get("cb_consecutive_losses", 3), 3, 1, 30)),
            cb_cooldown_days=int(_safe_pos(merged.get("cb_cooldown_days", 2), 2, 0, 30)),
            # 【P1 2026-11-30】卖出冷却（0=关闭；1=卖出当日禁回买）
            rebuy_cooldown_days=int(_safe_pos(merged.get("rebuy_cooldown_days", 1), 1, 0, 10)),
            # 【2026-12 第二批】入场分数下限（0=关闭）+ shadow/enforce
            min_signal_score=_safe_pos(merged.get("min_signal_score", 0.0), 0.0, 0.0, 1000.0),
            min_signal_score_mode=(
                str(merged.get("min_signal_score_mode", "shadow") or "").strip().lower()
                if str(merged.get("min_signal_score_mode", "shadow") or "").strip().lower()
                in ("shadow", "enforce")
                else "shadow"
            ),
            commission_rate=float(fee.get("commission_rate", 0.0003)),
            commission_min=float(fee.get("commission_min", 5.0)),
            stamp_tax_rate=float(fee.get("stamp_tax_rate", 0.0005)),
            transfer_fee_rate=float(fee.get("transfer_fee_rate", 0.00001)),
        )
    except Exception as e:  # noqa: BLE001
        _log.warning("模拟盘配置转换失败，回落默认值: %s", e)
        return PaperTradingConfig()


def is_enabled(cfg: Optional[PaperTradingConfig] = None) -> bool:
    """模拟盘是否启用（配置缺省关闭）。"""
    c = cfg or load_config()
    return bool(c.enabled)


__all__ = [
    "DEFAULT_CONFIG",
    "PaperTradingConfig",
    "is_enabled",
    "load_config",
]
