# -*- coding: utf-8 -*-
"""
core/paper_trading/attribution.py — 按战法的收益归因报告 + 企微推送

【为什么需要】
用户的实验目标：用 1-2 个月模拟盘选出「最好的战法」。
因此不能只看总盈亏，必须能回答：
  · 哪个战法胜率最高？
  · 哪个战法平均单笔赚得多？
  · 哪个战法最容易止损（是废策还是只是回撤深）？
  · 哪个战法资金效率高（持仓天数少但收益高）？

【口径冻结】
  · 收益率一律「净」（含佣金 + 印花税 + 过户费），与 reporting.py 一致。
  · 胜率 = 净收益 > 0 的平仓笔数 / 总平仓笔数。
  · 止盈率 / 止损率：分别统计 TAKE_PROFIT / STOP_LOSS 占比，
    二者之和 < 100% 的部分为「持仓中/其它结束方式」。
  · 一个信号可能命中多个原子战法 → 各战法样本相互重叠，
    各战法累计盈亏「不可相加」；报告顶部必须明示这一点。
  · 样本数 < MIN_SAMPLE 的战法不参与「最佳战法」评选，只列在「样本不足」区。

【数据来源】
paper_order 表的 SELL 记录（已平仓），按 strategy_ids 原子战法聚合。
持仓中的票计入「信号数」但不计盈亏（避免用浮盈冒充已实现收益）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from core.paper_trading import store
from core.paper_trading.config import PaperTradingConfig, load_config

_log = logging.getLogger(__name__)

# 与 reporting.MIN_SAMPLE 保持一致：低于此样本量的战法不做可信度背书
# 【2026-11-28 10→20】样本多一点才敢说「可信」。
MIN_SAMPLE = 20
# 参与「最佳战法」评选的最低样本量（比 MIN_SAMPLE 更严）
# 【2026-11-27 升级 10→20】【2026-11-28 再升 20→40】20 笔的胜率标准误仍约 ±11pct，
# 「胜率 60% vs 40%」在 20 笔下也难分；40 笔才压到 ±8pct。
# 它只是「能进榜」的下限，真正能用来裁战法的是 TIER_STRONG=60（±6pct）+ 一致性检验。
STRONG_SAMPLE = 40
# 【2026-11-27 新增】可用于「裁掉战法」的样本门槛。
# 判据：Wilson 95% 置信区间下界 > 0 才算「胜率显著为正」；
# 样本不足时强行裁战法，会把「运气差但期望为正」的策略杀掉（第一类错误）。
# 【2026-11-28 40→60】裁战法是最贵的决定，门槛要比「进榜」再严一档。
TIER_STRONG = 60

# 出场腿中文名（归因表 + 推送可读性）
LEG_LABELS = {
    "STOP": "硬止损",
    "LEG1": "第一腿+0.8R",
    "LEG2": "第二腿+1.5R",
    "TRAIL": "移动止盈",
    "BREAKEVEN": "保本出场",
    "TIME": "时间止损",
    "MA20": "破20日线",
    "MA10": "破10日线",
    "DAY_DROP": "当日跌幅",
    "DAY_RISE": "当日涨幅",
    "TIMEOUT": "到期强平",
    "LEGACY_TP": "旧规则止盈",
}

# 【P0 2026-11-30】版本化之前的混账期（rule_version 为 NULL 的历史行）单列一个桶，
# 永远不与任何真实版本合并 —— 它是「口径不明样本」，不是某个版本的对照组。
PRE_VERSION = "pre-versioning"


def _f(v: Any, d: float = 0.0) -> float:
    try:
        if v is None:
            return d
        fv = float(v)
        return d if fv != fv else fv
    except (TypeError, ValueError):
        return d


def _split(raw: Any) -> List[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


_KNOWN_ENTRY_PATHS = (
    "before_1100", "regular_1100_1430", "priority_1430_1457", "after_1457",
    "auction_0926_0935", "open_0926_1029", "p5_validation_0935_1029",
    "p3_1030_1429", "p4_1430_1457", "unknown",
)


def _entry_path(trade: Dict[str, Any]) -> str:
    """把成交买入时段映射为报表标签；新分池标签原样保留，旧行按历史时间口径回落。"""
    ep = str(trade.get("entry_phase") or "").strip()
    if ep in _KNOWN_ENTRY_PATHS:
        return ep
    raw = str(trade.get("buy_time") or trade.get("order_ts") or "")
    hhmm = ""
    try:
        if "T" in raw:
            hhmm = raw.split("T", 1)[1][:5]
        elif " " in raw:
            hhmm = raw.split(" ", 1)[1][:5]
        else:
            hhmm = raw[:5]
        m = int(hhmm[:2]) * 60 + int(hhmm[3:5])
    except Exception:
        return "unknown"
    if m < 11 * 60:
        return "before_1100"
    if m < 14 * 60 + 30:
        return "regular_1100_1430"
    if m < 14 * 60 + 57:
        return "priority_1430_1457"
    return "after_1457"


def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _wilson_ci(wins: int, n: int, z: float = 1.96) -> Dict[str, float]:
    """胜率的 Wilson 95% 置信区间。

    【为什么不用 wins/n 直接比较】
    「胜率 65% 的 20 笔」与「胜率 52% 的 200 笔」哪个更好？看着是前者，
    但前者的区间是 [43%, 82%]，后者是 [45%, 59%] —— 前者的下界落在亏损区，
    后者的下界稳稳为正。用点估计裁战法 = 用噪声做决策。

    Wilson 而非 Wald：小样本 + 极端比例（0% 或 100%）时 Wald 区间会越界或宽度为 0，
    Wilson 在这些情况下仍然给出一段诚实的宽度。
    """
    if n <= 0:
        return {"low": 0.0, "high": 0.0, "center": 0.0}
    p = float(wins) / float(n)
    denom = 1.0 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = (z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5)) / denom
    return {
        "low": max(0.0, (center - half) * 100.0),
        "high": min(100.0, (center + half) * 100.0),
        "center": center * 100.0,
    }


def _payoff_ratio(pnl_pcts: List[float]) -> Optional[float]:
    """盈亏比（payoff）= 盈利笔平均收益 / 亏损笔平均亏损的绝对值。

    和胜率一起才构成期望：E = p×W − (1−p)×L。胜率 40% + 盈亏比 3 优于
    胜率 60% + 盈亏比 1 —— 只看胜率会系统性地选出「小赚大亏」的战法。
    亏损笔为 0 时返回 None（无穷大没有意义，也不该参与均值）。
    """
    wins = [x for x in pnl_pcts if x > 0]
    losses = [x for x in pnl_pcts if x < 0]
    if not wins or not losses:
        return None
    avg_w = sum(wins) / len(wins)
    avg_l = abs(sum(losses) / len(losses))
    if avg_l <= 0:
        return None
    return avg_w / avg_l


def build_attribution(
    *,
    con: Any = None,
    cfg: Optional[PaperTradingConfig] = None,
) -> Dict[str, Any]:
    """构建按战法的收益归因数据。任何异常吞掉，返回 available=False。"""
    c = cfg or load_config()
    try:
        if con is None:
            from data.db_core import get_read_conn

            with get_read_conn(read_only=True) as c2:
                return _build(c2, c)
        return _build(con, c)
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘归因] build_attribution 异常（已吞）: %s", e, exc_info=True)
        return {"available": False, "error": str(e)[:300], "rows": [], "best": None}


def _build(con: Any, cfg: PaperTradingConfig) -> Dict[str, Any]:
    closed = store.load_closed_positions(con)
    positions = store.load_positions(con)

    # ==================== 【2026-11-27】先聚合成 Trade 级，再按战法分桶 ====================
    # 分批出场让一个仓位产出多条 SELL。若按 SELL 行统计：
    #   · 笔数被放大（1 笔 = 3 个样本）→ 胜率分母虚高；
    #   · 「+0.8R 卖 1/3」被当成一笔盈利交易 → 胜率虚高、payoff 虚低；
    #   · 同一笔仓位在"已平仓"里出现 3 次 → 期望值被稀释。
    # 必须先按 position_key 聚回一笔交易，再进入战法分桶。
    trades: Dict[str, Dict[str, Any]] = {}
    for t in closed:
        code = str(t.get("code") or "")
        bd = str(t.get("trade_date") or "")[:8]
        key = str(t.get("position_key") or "").strip() or f"{code}|{bd}"
        b = trades.setdefault(key, {
            "position_key": key,
            "code": code,
            "name": str(t.get("name") or ""),
            "pool": str(t.get("pool") or ""),
            "strategy_ids": t.get("strategy_ids"),
            "strategy_names": t.get("strategy_names"),
            "sector": str(t.get("sector") or ""),
            "regime_primary": str(t.get("regime_primary") or ""),
            "regime_sentiment": str(t.get("regime_sentiment") or ""),
            "exit_mode": str(t.get("exit_mode") or "legacy"),
            # 【P0 2026-11-30】版本戳：SELL 流水继承「仓位进场版本」（engine 落库时已写入），
            # 这里按它分桶 —— 跨版本合并 = 配对比较作废，宁可多一张子表。
            "rule_version": str(t.get("rule_version") or PRE_VERSION).strip() or PRE_VERSION,
            "trade_date": bd,
            "pnl": 0.0,
            "pnl_pct": 0.0,          # 加权（按卖出金额）收益率
            "r_multiple": None,      # 仓位级 R：Σpnl / Σ(在险) 由下面推
            "legs": [],
            "exit_legs": [],
            "holding_days": 0,
            "mfe_pct": None,
            "mae_pct": None,
            "gross_sold": 0.0,
        })
        pnl = _f(t.get("pnl"), 0.0)
        gross = max(_f(t.get("gross_amount"), 0.0), 0.0)
        b["pnl"] += pnl
        b["gross_sold"] += gross
        b["holding_days"] = max(int(t.get("holding_days") or 0), b["holding_days"])
        leg = str(t.get("exit_leg") or "").strip()
        if leg and leg not in b["exit_legs"]:
            b["exit_legs"].append(leg)
        b["legs"].append({"leg": leg, "pnl": pnl, "shares": int(t.get("shares") or 0)})
        _mfe = t.get("mfe_pct")
        if _mfe is not None:
            b["mfe_pct"] = max(_f(b.get("mfe_pct"), -1e9), _f(_mfe, 0.0))
        _mae = t.get("mae_pct")
        if _mae is not None:
            b["mae_pct"] = min(_f(b.get("mae_pct"), 1e9), _f(_mae, 0.0))
        # 仓位级 R：各腿 r_multiple 按其卖出金额加权（每腿的 width 相同，
        # 所以等价于 Σpnl_pct_i × 股数_i / Σ股数_i / width）
        _r = t.get("r_multiple")
        if _r is not None:
            b.setdefault("_r_weighted", 0.0)
            b.setdefault("_r_weight", 0.0)
            w = float(int(t.get("shares") or 0))
            b["_r_weighted"] += _f(_r, 0.0) * w
            b["_r_weight"] += w

    for b in trades.values():
        # 仓位收益率：按卖出金额加权的各腿 pnl_pct 汇总（近似但方向正确；
        # 精确值需要买入成本，已在各腿 pnl/cost_released 里体现，故此处用金额比）
        gross = b["gross_sold"]
        b["pnl_pct"] = (b["pnl"] / gross * 100.0) if gross > 0 else 0.0
        if b.get("_r_weight"):
            b["r_multiple"] = b["_r_weighted"] / b["_r_weight"]
        # MFE 捕获率（仓位级）：已实现收益 / 持有期最大浮盈
        _mfe = b.get("mfe_pct")
        if _mfe is not None and _mfe > 0:
            b["mfe_capture_ratio"] = b["pnl_pct"] / _mfe
        else:
            b["mfe_capture_ratio"] = None

    trade_list = list(trades.values())

    # ==================== 【P0 2026-11-30】按 rule_version 分桶出表 ====================
    # 规则：归因表不跨版本合并。11-19 口径建的 legacy 仓在新版本期卖出时，
    # SELL 流水继承的是「仓位进场版本戳」→ 它们留在旧版本桶（对照组），
    # 新版本桶只含新口径样本。两层口径（exit_mode legacy/atr）在同一版本内
    # 也会被 atr_count/legacy_count 分开标注，见 _aggregate。
    by_ver: Dict[str, List[Dict[str, Any]]] = {}
    for t in trade_list:
        by_ver.setdefault(str(t.get("rule_version") or PRE_VERSION), []).append(t)
    cur_ver = str(getattr(cfg, "rule_version", "") or "").strip() or PRE_VERSION
    by_ver.setdefault(cur_ver, [])
    pos_by_ver: Dict[str, List[Dict[str, Any]]] = {}
    for p in positions:
        _v = str(p.get("rule_version") or PRE_VERSION).strip() or PRE_VERSION
        pos_by_ver.setdefault(_v, []).append(p)

    def _ver_key(v: str):
        # 当前版本置顶；其余真实版本按 cohort 首日倒序；版本化前的混账期永远垫底
        days = [str(t.get("trade_date") or "") for t in (by_ver.get(v) or []) if t.get("trade_date")]
        first_day = min(days) if days else "99999999"
        return (v != cur_ver, v == PRE_VERSION, "" if v == cur_ver else first_day, v)

    blocks: List[Dict[str, Any]] = []
    for ver in sorted(by_ver.keys(), key=_ver_key):
        blk = _aggregate(by_ver[ver], pos_by_ver.get(ver, []))
        days = [str(t.get("trade_date") or "") for t in (by_ver[ver] or []) if t.get("trade_date")]
        blk["rule_version"] = ver
        blk["cohort_start"] = min(days) if days else ""
        blk["is_current"] = ver == cur_ver
        blocks.append(blk)

    cur_block = next((b for b in blocks if b.get("is_current")), None) or {}
    # 顶层 = 当前版本的块（向后兼容：旧消费方拿到的永远是「当前口径」的数据）；
    # 全部分版本明细在 versions 里 —— 推送/UI 必须逐版本展示，禁止合并成一表。
    return {
        "available": True,
        "rule_version": cur_ver,
        "versions": blocks,
        "rows": cur_block.get("rows") or [],
        "best": cur_block.get("best"),
        "total_closed": cur_block.get("total_closed") or 0,
        "total_legs": cur_block.get("total_legs") or 0,
        "total_positions": cur_block.get("total_positions") or 0,
        "realized_pnl": float(cur_block.get("realized_pnl") or 0.0),
        "exit_leg_mix": cur_block.get("exit_leg_mix") or {},
        "min_sample": MIN_SAMPLE,
        "strong_sample": STRONG_SAMPLE,
        "tier_strong": TIER_STRONG,
    }


def _aggregate(
    trade_list: List[Dict[str, Any]],
    positions: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """单一规则版本内的战法聚合。

    红线：入参必须已按 rule_version 过滤（由 _build 完成）——
    在这里混入两个版本的样本，等于让整个实验的配对比较作废。
    """
    agg: Dict[str, Dict[str, Any]] = {}

    def _bucket(cid: str) -> Dict[str, Any]:
        if cid not in agg:
            agg[cid] = {
                "strategy_id": cid,
                "names": [],
                "pool": "",
                "closed": 0,
                "win": 0,
                "legs": [],
                "pnl": 0.0,
                "pnl_pcts": [],
                "pnls": [],
                "r_multiples": [],
                "captures": [],
                "days": [],
                "holding": 0,
                "legacy_n": 0,
                "atr_n": 0,
                "fallback_n": 0,
                "by_env": {},
                "by_entry_path": {},
            }
        return agg[cid]

    for t in trade_list:
        ids = _split(t.get("strategy_ids"))
        names = _split(t.get("strategy_names"))
        name_map = dict(zip(ids, names))
        if not ids:
            # 【2026-12-09】旧口径仓的卖出流水可能缺战法快照（引擎旧路径/迁移数据）。
            # 不能让这些交易凭空消失，也不能孤零零显示「未知」：按规则版本归并成
            # 一个显式的「旧口径混合仓」桶，报表里一眼可知是历史样本。
            _ver = str(t.get("rule_version") or PRE_VERSION)
            _cid = f"LEGACY::{_ver}"
            ids = [_cid]
            name_map = {_cid: f"旧口径混合仓（{_ver}·建仓期未记录战法）"}
        pnl = _f(t.get("pnl"), 0.0)
        pct = _f(t.get("pnl_pct"), 0.0)
        days = int(t.get("holding_days") or 0)
        _r = t.get("r_multiple")
        _cap = t.get("mfe_capture_ratio")
        for cid in ids:
            b = _bucket(cid)
            b["closed"] += 1
            b["pnl"] += pnl
            b["pnls"].append(pnl)
            b["pnl_pcts"].append(pct)
            b["days"].append(days)
            if pnl > 0:
                b["win"] += 1
            if t.get("exit_mode") == "atr":
                b["atr_n"] += 1
            elif t.get("exit_mode") == "atr_fallback":
                b["fallback_n"] += 1
            else:
                b["legacy_n"] += 1
            for lg in t.get("exit_legs") or []:
                if lg not in b["legs"]:
                    b["legs"].append(lg)
            if _r is not None:
                b["r_multiples"].append(_f(_r, 0.0))
            if _cap is not None:
                b["captures"].append(_f(_cap, 0.0))
            # 战法 × 环境 二维分桶（回答「这战法是不是只在主升浪里赚钱」）
            # 环境快照在建仓时记录（V33 起）；旧口径仓建设时未记录 → 显式标注
            # 「未记录」而不是两列都是「未知」，读者一眼能分清"没数据"和"数据坏了"。
            env = (
                f"{str(t.get('regime_primary') or '未记录')}"
                f" / {str(t.get('regime_sentiment') or '未记录')}"
            )
            e = b["by_env"].setdefault(env, {"n": 0, "win": 0, "pnl": 0.0, "pcts": []})
            e["n"] += 1
            e["win"] += 1 if pnl > 0 else 0
            e["pnl"] += pnl
            e["pcts"].append(pct)
            ep = _entry_path(t)
            eb = b["by_entry_path"].setdefault(ep, {"n": 0, "win": 0, "pnl": 0.0, "pcts": []})
            eb["n"] += 1
            eb["win"] += 1 if pnl > 0 else 0
            eb["pnl"] += pnl
            eb["pcts"].append(pct)
            b["pool"] = b["pool"] or str(t.get("pool") or "")
            lbl = name_map.get(cid) or cid
            if lbl and lbl not in b["names"]:
                b["names"].append(lbl)

    for p in positions:
        for cid in _split(p.get("strategy_ids")):
            b = _bucket(cid)
            b["holding"] += 1
            b["pool"] = b["pool"] or str(p.get("pool") or "")

    rows: List[Dict[str, Any]] = []
    for cid, b in agg.items():
        n = b["closed"]
        ci = _wilson_ci(b["win"], n)
        payoff = _payoff_ratio(b["pnl_pcts"])
        avg_pct = (sum(b["pnl_pcts"]) / n) if n > 0 else 0.0
        # 「可裁」= 样本 ≥TIER_STRONG 且 Wilson 下界 > 0（胜率显著为正）
        settleable = n >= TIER_STRONG and ci["low"] > 0.0
        rows.append({
            "strategy_id": cid,
            "strategy_names": "/".join(b["names"]) or cid,
            "pool": b["pool"] or "—",
            "closed_count": n,
            "holding_count": b["holding"],
            "signal_count": n + b["holding"],
            "win_rate": (b["win"] / n * 100.0) if n > 0 else 0.0,
            "win_rate_ci_low": ci["low"],
            "win_rate_ci_high": ci["high"],
            "payoff_ratio": payoff,
            "expectancy_pct": avg_pct,
            "avg_r": (sum(b["r_multiples"]) / len(b["r_multiples"])) if b["r_multiples"] else None,
            "avg_mfe_capture": (sum(b["captures"]) / len(b["captures"])) if b["captures"] else None,
            "exit_legs": list(b["legs"]),
            "atr_count": b["atr_n"],
            "legacy_count": b["legacy_n"],
            "fallback_count": b["fallback_n"],
            "by_env": {
                k: {
                    "n": v["n"],
                    "win_rate": (v["win"] / v["n"] * 100.0) if v["n"] > 0 else 0.0,
                    "expectancy_pct": (sum(v["pcts"]) / v["n"]) if v["n"] > 0 else 0.0,
                    "pnl": v["pnl"],
                }
                for k, v in (b["by_env"] or {}).items()
            },
            "by_entry_path": {
                k: {
                    "n": v["n"],
                    "win_rate": (v["win"] / v["n"] * 100.0) if v["n"] > 0 else 0.0,
                    "expectancy_pct": (sum(v["pcts"]) / v["n"]) if v["n"] > 0 else 0.0,
                    "pnl": v["pnl"],
                }
                for k, v in (b["by_entry_path"] or {}).items()
            },
            "total_pnl": b["pnl"],
            "avg_pnl": (b["pnl"] / n) if n > 0 else 0.0,
            "median_pnl": _median(b["pnls"]),
            "avg_pnl_pct": avg_pct,
            "avg_holding_days": (sum(b["days"]) / n) if n > 0 else 0.0,
            "sample_ok": n >= MIN_SAMPLE,
            "settle_ok": settleable,
            "sample_label": (
                "可裁断" if settleable
                else ("样本充足" if n >= STRONG_SAMPLE
                      else ("样本中等" if n >= MIN_SAMPLE else "样本不足"))
            ),
        })

    # 排序：可裁断优先 → 期望值（最该看的数）→ 胜率
    rows.sort(
        key=lambda r: (r["settle_ok"], r["expectancy_pct"], r["win_rate"]),
        reverse=True,
    )
    # 【重要】最佳战法只在「可裁断」时评选：样本够 + 胜率显著为正 + 期望为正。
    # 否则会出现「只赢了 3 笔的战法被标为最优」这种误导性结论 ——
    # 1-2 个月的实验里，这正是最容易让人选错战法的地方。
    eligible = [
        r for r in rows
        if r["closed_count"] >= STRONG_SAMPLE
        and r["expectancy_pct"] > 0
        and (r["win_rate_ci_low"] > 0 or r["settle_ok"])
    ]
    best = eligible[0] if eligible else None

    realized = sum(_f(t.get("pnl"), 0.0) for t in trade_list)
    # 出场腿构成（仓位级 + 腿级都给出：前者回答「怎么结束的」，后者回答「哪一腿在赚钱」）
    leg_counts: Dict[str, int] = {}
    leg_pnl: Dict[str, float] = {}
    for t in trade_list:
        for lg in (t.get("legs") or []):
            name = str(lg.get("leg") or "")
            if not name:
                continue
            leg_counts[name] = leg_counts.get(name, 0) + 1
            leg_pnl[name] = leg_pnl.get(name, 0.0) + _f(lg.get("pnl"), 0.0)
    return {
        "available": True,
        "rows": rows,
        "best": best,
        "total_closed": len(trade_list),
        "total_legs": sum(leg_counts.values()),
        "total_positions": len(positions),
        "realized_pnl": realized,
        "min_sample": MIN_SAMPLE,
        "strong_sample": STRONG_SAMPLE,
        "tier_strong": TIER_STRONG,
        "exit_leg_mix": {
            k: {
                "count": leg_counts.get(k, 0),
                "pnl": leg_pnl.get(k, 0.0),
                "label": LEG_LABELS.get(k, k),
            }
            for k in sorted(leg_counts, key=lambda x: -leg_counts[x])
        },
    }


def format_attribution_markdown(attr: Dict[str, Any]) -> str:
    """把归因数据格式化成企微 markdown。

    【P0 2026-11-30】按 rule_version 分段展示，禁止跨版本合并成一张表：
    不同出场口径的样本混在同一张期望值表里，配对比较直接作废。
    顶层 rows/best 是「当前版本」的块（向后兼容），逐版本明细在 versions。
    """
    try:
        from core.notification.core import _esc
    except Exception:  # noqa: BLE001
        def _esc(x: Any) -> str:
            return str(x)

    try:
        from core.paper_trading.strategy_labels import strategy_label

        def _label(cid: str) -> str:
            try:
                return strategy_label(cid)
            except Exception:  # noqa: BLE001
                return ""
    except Exception:  # noqa: BLE001
        def _label(cid: str) -> str:
            return ""

    lines: List[str] = ["## 📊 模拟盘战法归因报告"]
    lines.append("")
    lines.append("> 各战法样本可能重叠（一个信号命中多个战法），**累计盈亏不可相加**。")
    lines.append("> 判据：期望值 >0 才可能长期赚钱；胜率须看 95% 置信区间，样本 <20 笔不下结论。")
    lines.append("> **按规则版本分表展示、不跨版本合并** —— 不同出场口径的样本混在一起，配对比较即作废。")
    lines.append("")

    versions = list((attr or {}).get("versions") or [])
    if not versions:
        # 兼容旧结构（单版本直出）
        versions = [{
            "rule_version": str((attr or {}).get("rule_version") or PRE_VERSION),
            "is_current": True,
            "cohort_start": "",
            "rows": list((attr or {}).get("rows") or []),
            "best": (attr or {}).get("best"),
            "total_closed": int((attr or {}).get("total_closed") or 0),
            "total_legs": int((attr or {}).get("total_legs") or 0),
            "total_positions": int((attr or {}).get("total_positions") or 0),
            "realized_pnl": float((attr or {}).get("realized_pnl") or 0.0),
            "exit_leg_mix": (attr or {}).get("exit_leg_mix") or {},
        }]

    for blk in versions:
        _format_version_block(lines, blk, _esc=_esc, _label=_label)

    lines.append("> 模拟盘统计，仅供策略验证参考，不构成投资建议")
    return "\n".join(lines)


def _format_version_block(
    lines: List[str],
    blk: Dict[str, Any],
    *,
    _esc: Any,
    _label: Any,
) -> None:
    """渲染单一规则版本的归因块（战法明细 / 出场构成 / 环境二维）。"""
    ver = str(blk.get("rule_version") or PRE_VERSION)
    rows = list(blk.get("rows") or [])
    if ver == PRE_VERSION:
        head = "### ⚠️ 版本化之前（口径不明，仅存档、不参与任何评选）"
    elif blk.get("is_current"):
        head = f"### ✅ 当前规则版本 `{ver}`" + (
            f"（cohort 起 {blk.get('cohort_start')}）" if blk.get("cohort_start") else ""
        )
    else:
        head = f"### 📦 历史版本 `{ver}`（对照组，不再新增样本）" + (
            f"（cohort 起 {blk.get('cohort_start')}）" if blk.get("cohort_start") else ""
        )
    lines.append(head)
    lines.append("")
    lines.append(
        f"> 已平仓 **{int(blk.get('total_closed') or 0)}** 笔（按仓位聚合，分批腿合并） | "
        f"成交腿 **{int(blk.get('total_legs') or 0)}** 条 | "
        f"持仓中 **{int(blk.get('total_positions') or 0)}** 只 | "
        f"累计已实现盈亏 **¥{float(blk.get('realized_pnl') or 0.0):,.2f}**"
    )
    lines.append("")

    if not rows:
        lines.append("该版本暂无已平仓交易（实验进行中）。")
        lines.append("")
        return

    best = blk.get("best")
    if best:
        lab = _label(str(best.get("strategy_id") or "")) or str(best.get("strategy_names") or "")
        lines.append(f"🏆 **本版本最优战法：{best.get('strategy_id')} {lab}**")
        _r = best.get("avg_r")
        _po = best.get("payoff_ratio")
        lines.append(
            f"　胜率 {float(best.get('win_rate') or 0.0):.0f}%"
            f"（95%CI {float(best.get('win_rate_ci_low') or 0.0):.0f}~"
            f"{float(best.get('win_rate_ci_high') or 0.0):.0f}%）"
            f" | 期望 {float(best.get('expectancy_pct') or 0.0):+.2f}%/笔"
            f" | 盈亏比 {('%.2f' % _po) if _po else '—'}"
            f" | 均 {('%.2fR' % _r) if _r is not None else '—'}"
            f" | 样本 {int(best.get('closed_count') or 0)} 笔"
        )
        lines.append("")
    else:
        max_n = max([int(r.get("closed_count") or 0) for r in rows], default=0)
        lines.append(
            f"⏳ **样本积累中**：本版本最多战法 {max_n} 笔平仓。"
            f"评选「最优战法」需同时满足：样本 ≥{STRONG_SAMPLE} 笔、"
            "期望为正、胜率置信下界 > 0"
            "（样本太少时胜率纯属噪声，易选错战法而毁掉整个实验）。"
        )
        lines.append("")

    lines.append("| 战法 | 笔数 | 胜率 | 胜率95%CI | 期望/笔 | 盈亏比 | 均R | MFE捕获 | 均持仓 | 评价 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in rows[:15]:
        cid = str(r.get("strategy_id") or "")
        lab = _label(cid)
        # 标签本身就是编号（strategy_names 回填成了编号）时不重复展示
        if lab.strip() == cid.strip():
            lab = ""
        if not lab:
            lab = str(r.get("strategy_names") or "")
            if lab.strip() == cid.strip():
                lab = ""
        _po = r.get("payoff_ratio")
        _r = r.get("avg_r")
        _cap = r.get("avg_mfe_capture")
        lines.append(
            "| {cid} {lab} | {n} | {wr:.0f}% | {cl:.0f}~{ch:.0f}% | {e:+.2f}% | {po} | {r} | {cap} | {hd:.1f} | {sl} |".format(
                cid=_esc(cid),
                lab=_esc(lab),
                n=int(r.get("closed_count") or 0),
                wr=float(r.get("win_rate") or 0.0),
                cl=float(r.get("win_rate_ci_low") or 0.0),
                ch=float(r.get("win_rate_ci_high") or 0.0),
                e=float(r.get("expectancy_pct") or 0.0),
                po=("%.2f" % _po) if _po else "—",
                r=("%.2fR" % _r) if _r is not None else "—",
                cap=("%.0f%%" % (_cap * 100.0)) if _cap is not None else "—",
                hd=float(r.get("avg_holding_days") or 0.0),
                sl=_esc(str(r.get("sample_label") or "")),
            )
        )
    if len(rows) > 15:
        lines.append(f"> 另有 {len(rows) - 15} 个战法未展示。")

    # ---- 出场腿构成：回答「钱是从哪一腿赚/亏出来的」----
    mix = blk.get("exit_leg_mix") or {}
    if mix:
        lines.append("")
        lines.append("**出场构成（腿级）**")
        _parts = []
        for k, v in list(mix.items())[:8]:
            _parts.append(
                f"{v.get('label', k)} {int(v.get('count') or 0)}次/¥{float(v.get('pnl') or 0.0):,.0f}"
            )
        lines.append("　" + " · ".join(_parts))
        _leg1 = mix.get("LEG1", {})
        _trail = mix.get("TRAIL", {})
        if _leg1 or _trail:
            lines.append(
                "　→ 判读：第一腿与移动止盈的「次数×金额」若都为正，分批就在起作用；"
                "若第一腿频繁成交而移动止盈几乎不出现，说明 +0.8R 太近、吃不到大波段。"
            )

    # ---- 战法 × 环境二维：回答「这个战法只在牛市赚钱吗」----
    env_rows = [r for r in rows[:8] if r.get("by_env")]
    if env_rows:
        lines.append("")
        lines.append("**战法 × 市场环境**")
        for r in env_rows[:5]:
            envs = sorted(
                (r.get("by_env") or {}).items(),
                key=lambda kv: -kv[1].get("n", 0),
            )[:3]
            if not envs:
                continue
            _txt = "｜".join(
                f"{k}: {int(v.get('n') or 0)}笔 {float(v.get('expectancy_pct') or 0.0):+.2f}%"
                for k, v in envs
            )
            _cid = str(r.get("strategy_id") or "")
            _lab = _label(_cid)
            if not _lab or _lab.strip() == _cid.strip():
                _lab = str(r.get("strategy_names") or "")
                if _lab.strip() == _cid.strip():
                    _lab = ""
            _name = f" {_lab}" if _lab else ""
            lines.append(f"　· {_cid}{_name} → {_txt}")
        lines.append(
            "　→ 只在单一环境下有样本/正期望的战法，不能当成通用战法（换环境就失效）。"
        )

    insufficient = [r for r in rows if not r["sample_ok"]]
    if insufficient:
        lines.append("")
        lines.append(
            f"ℹ️ 其中 **{len(insufficient)}** 个战法样本不足 {MIN_SAMPLE} 笔，"
            "胜率波动极大，暂不可作为选策依据（继续积累）。"
        )
    lines.append("")


def notify_attribution_report(
    *,
    cfg: Optional[PaperTradingConfig] = None,
    force: bool = False,
) -> bool:
    """生成并推送战法归因报告。返回是否推送成功（是否真的发了）。"""
    c = cfg or load_config()
    try:
        if not c.enabled:
            return False
        if not force and not bool(getattr(c, "notify_attribution", True)):
            return False
        try:
            from core.config_manager import get_notification_config

            ncfg = get_notification_config()
            if not ncfg.get("enabled"):
                return False
            url = str(ncfg.get("wechat_webhook_url") or "").strip()
            if not url:
                return False
        except Exception as e:  # noqa: BLE001
            _log.debug("[模拟盘归因] 读取通知配置失败: %s", e)
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled

            if not is_wechat_push_master_enabled():
                return False
        except Exception:  # noqa: BLE001
            pass

        attr = build_attribution(cfg=c)
        if not attr.get("available"):
            return False
        body = format_attribution_markdown(attr)
        from core.notification.gateway import get_wechat_gateway
        from core.notification.core import split_markdown_utf8

        # 【2026-12-17 修复 40058】战法归因报告常超 4096 字节（实测 ~6.4KB），
        # 按 UTF-8 字节分片发送，既避免企微 "content exceed max length"，又不丢内容。
        chunks = split_markdown_utf8(body)
        gw = get_wechat_gateway(url)
        for chunk in chunks:
            gw.push_markdown_async(chunk)
        _log.info(
            "[模拟盘归因] 已提交战法归因报告（异步投递 %d 段，已平仓 %d 笔）",
            len(chunks),
            int(attr.get("total_closed") or 0),
        )
        return True
    except Exception as e:  # noqa: BLE001
        _log.warning("[模拟盘归因] 推送异常（已吞）: %s", e)
        return False


def _self_test() -> None:
    """归因聚合纯逻辑自检（不碰 DuckDB）：Wilson 区间 / 盈亏比 / 分批聚合成一笔。"""
    # Wilson：0/10 与 10/10 的区间必须收在 [0,100] 内且宽度合理
    ci0 = _wilson_ci(0, 10)
    assert ci0["low"] == 0.0 and 20.0 < ci0["high"] < 35.0, ci0
    ci1 = _wilson_ci(10, 10)
    assert ci1["high"] == 100.0 and 65.0 < ci1["low"] < 80.0, ci1
    # 20 笔 13 胜：点估计 65%，但下界必须显著低于 65（这正是不能只看点估计的原因）
    ci2 = _wilson_ci(13, 20)
    assert abs(ci2["center"] - 65.0) < 3.0, ci2
    assert ci2["low"] < 52.0, ci2
    # 200 笔 130 胜：同样 65%，下界明显更高（样本越多越可信）
    ci3 = _wilson_ci(130, 200)
    assert ci3["low"] > ci2["low"] + 8.0, (ci2, ci3)
    assert _wilson_ci(0, 0)["high"] == 0.0

    # 盈亏比
    assert abs(_payoff_ratio([2.0, -1.0, 3.0, -1.0]) - 2.5) < 1e-9
    assert _payoff_ratio([2.0, 3.0]) is None      # 无亏损笔 → None（∞ 不该参与均值）
    assert _payoff_ratio([-1.0, -2.0]) is None    # 无盈利笔

    # 分批腿聚合：同一个 position_key 的 3 条 SELL 必须算成 1 笔交易
    def _fake_closed():
        def _row(code, td, key, pnl, pct, gross, leg, days, r, mode, env_p, env_s, ver):
            return {"code": code, "trade_date": td, "position_key": key,
                    "strategy_ids": "P3-01", "strategy_names": "A", "pool": "p3",
                    "pnl": pnl, "pnl_pct": pct, "gross_amount": gross, "exit_leg": leg,
                    "holding_days": days, "mfe_pct": 5.0, "mae_pct": -1.0, "r_multiple": r,
                    "exit_mode": mode, "sector": "银行", "rule_version": ver,
                    "regime_primary": env_p, "regime_sentiment": env_s}

        return [
            _row("600000", "20261110", "600000|20261102", 60.0, 2.0, 3000.0, "LEG1", 3, 0.83,
                 "atr", "📈 趋势主升", "⚖️ 情绪平稳", "vCUR"),
            _row("600000", "20261111", "600000|20261102", 120.0, 4.0, 3000.0, "LEG2", 4, 1.67,
                 "atr", "📈 趋势主升", "⚖️ 情绪平稳", "vCUR"),
            _row("600000", "20261112", "600000|20261102", -20.0, -1.0, 2000.0, "TRAIL", 5, -0.42,
                 "atr", "📈 趋势主升", "⚖️ 情绪平稳", "vCUR"),
            _row("600100", "20261112", "600100|20261105", -100.0, -3.0, 3300.0, "STOP", 2, -1.0,
                 "legacy", "📉 退潮防守", "🧊 情绪冰点", "vCUR"),
            # 【P0 断言用】旧版本仓的 SELL 流水：必须留在旧版本桶，严禁并入当前版本
            _row("600200", "20261113", "600200|20261102", -200.0, -4.0, 5000.0, "STOP", 8, -1.3,
                 "legacy", "📉 退潮防守", "🧊 情绪冰点", "vOLD"),
            # PRE_VERSION 行（版本化前的混账期）：单列存档桶，不参与任何评选
            _row("600300", "20261120", "600300|20261118", 50.0, 1.0, 5000.0, "LEGACY_TP", 2, None,
                 "legacy", "📈 趋势主升", "⚖️ 情绪平稳", ""),
        ]

    _orig = store.load_closed_positions, store.load_positions
    try:
        store.load_closed_positions = lambda con=None: _fake_closed()
        store.load_positions = lambda con=None: []
        # 用 rule_version=vCUR 的配置构建：顶层 = 当前版本块，versions 里含全部三个桶
        out = _build(None, PaperTradingConfig(rule_version="vCUR"))
    finally:
        store.load_closed_positions, store.load_positions = _orig

    vers = {b["rule_version"]: b for b in out["versions"]}
    # 三个桶必须各自独立：vCUR / vOLD / pre-versioning —— 跨版本合并 = 实验作废
    assert set(vers) == {"vCUR", "vOLD", PRE_VERSION}, list(vers)
    # 顶层只含当前版本：4 条 SELL → 2 笔交易（分批聚合成一笔）
    assert out["total_closed"] == 2, out["total_closed"]
    assert out["total_legs"] == 4, out["total_legs"]
    row = out["rows"][0]
    assert row["closed_count"] == 2, row
    # 第一笔 60+120−20 = +160（盈利）；第二笔 −100（亏损）⇒ 胜率 50%
    assert abs(row["win_rate"] - 50.0) < 1e-6, row
    assert abs(row["total_pnl"] - 60.0) < 1e-6, row["total_pnl"]
    assert row["atr_count"] == 1 and row["legacy_count"] == 1, row
    assert set(row["exit_legs"]) == {"LEG1", "LEG2", "TRAIL", "STOP"}, row["exit_legs"]
    assert len(row["by_env"]) == 2, row["by_env"]
    assert out["exit_leg_mix"]["LEG1"]["count"] == 1, out["exit_leg_mix"]
    assert out["exit_leg_mix"]["LEG1"]["label"] == "第一腿+0.8R"
    # 样本不足 STRONG_SAMPLE(40) → 不评选最优（防止「赢了 1 笔就被封神」）
    assert out["best"] is None, out["best"]
    # 版本隔离的硬断言：旧版本桶里只有它自己的那笔 −200，当前版本盈亏里绝不能出现它
    assert vers["vOLD"]["total_closed"] == 1, vers["vOLD"]
    assert abs(vers["vOLD"]["realized_pnl"] - (-200.0)) < 1e-6, vers["vOLD"]
    assert abs(out["realized_pnl"] - 60.0) < 1e-6, out["realized_pnl"]
    assert vers[PRE_VERSION]["total_closed"] == 1, vers[PRE_VERSION]
    assert vers[PRE_VERSION]["best"] is None, vers[PRE_VERSION]
    assert vers["vCUR"]["cohort_start"] == "20261110", vers["vCUR"]

    body = format_attribution_markdown(out)
    assert "按仓位聚合" in body, body[:400]
    assert "CI" in body or "置信" in body
    assert "出场构成" in body
    assert "战法 × 市场环境" in body
    # 分版本渲染：三个桶的标题都要出现，且版本化前桶必须打「不参与评选」标记
    assert "`vCUR`" in body and "`vOLD`" in body, body[:1200]
    assert "版本化之前" in body, body[:1200]
    print("[attribution] self-test OK | 分批聚合/Wilson区间/盈亏比/二维环境/腿构成/版本分表 验证通过")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "MIN_SAMPLE",
    "STRONG_SAMPLE",
    "TIER_STRONG",
    "LEG_LABELS",
    "PRE_VERSION",
    "build_attribution",
    "format_attribution_markdown",
    "notify_attribution_report",
]
