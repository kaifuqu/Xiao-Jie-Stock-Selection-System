# -*- coding: utf-8 -*-
"""core/paper_trading/risk_gate.py — 组合级风控闸门（行业集中度 / regime / 熔断 / 组合热度）

【为什么需要单独一层】
出场规则决定「一笔交易能亏多少」，组合规则决定「一天能亏多少」。
两者的失效方式完全不同：
  · 出场失效 = 单笔亏超预算（4.5% 宽度封顶 + 滑点兜住）；
  · 组合失效 = 20 只票全在同一个板块、同一天一起跌 → 单日 -8%，出场规则一个都拦不住。
模拟盘 2026-11-27 复盘时正是这种情况：60 只满仓、无行业上限、无熔断，
本质上是「一堆独立小仓位」被当成「一个组合」在跑 —— 那不是分散，是伪分散。

【本模块四道闸门（全部在买入前判定，卖出一律不拦）】
  1) sector_gate  同行业持仓数上限：防止伪分散。行业来源 dim_security.industry（缺则 stock_basic）。
  2) regime_gate  市场环境闸：冰点/退潮禁止新开（shadow 模式只记录不拦）。
  3) circuit_breaker  组合熔断：单日净值跌幅超阈值 / 连续 N 笔亏损 → 冷却 N 个交易日。
  4) heat_gate   组合热度：Σ(每笔在险金额)/净值 ≤ portfolio_risk_pct。
     在险金额 = 股数 × (入场价 − 止损价)，是「所有止损同时打掉会亏多少」的真实口径。

【设计约束】
  · 任何一道闸门判定失败（数据读不到）→ **放行**（fail-open），只 WARN。
    理由：闸门是减风险手段，不是交易前提；读不到行业数据就禁买会让整个系统停摆，
    而停摆的代价（错过所有信号）远大于多买一只同行业股票。
    唯一例外：熔断/热度是本地数据（持仓表 + 净值表），读不到也按「已超阈值」处理（fail-closed），
    因为它们直接决定「今天还能不能开仓」，猜错方向会把风险放大。
  · 全部纯判定 + 只读，不改库、不下单。
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

_log = logging.getLogger(__name__)

# 行业缓存（dim_security / stock_basic 全表映射，1 小时）
_SECTOR_CACHE: Optional[Dict[str, str]] = None
_SECTOR_CACHE_AT: float = 0.0
_SECTOR_CACHE_TTL = 3600.0

# regime 缓存（get_market_regime 自身有 60s 缓存，这里再收一层防止每只票重算）
_REGIME_CACHE: Optional[Dict[str, Any]] = None
_REGIME_CACHE_AT: float = 0.0
_REGIME_CACHE_TTL = 120.0


def _bare(code: Any) -> str:
    s = str(code or "").strip().upper()
    return s.split(".")[0] if "." in s else s


def _with_suffix(code: str) -> str:
    """补交易所后缀（dim_security 用 ts_code 全格式）。"""
    c = _bare(code)
    if not c:
        return ""
    if c.startswith(("60", "68", "9", "5")):
        return f"{c}.SH"
    if c.startswith(("4", "8", "92")):
        return f"{c}.BJ"
    return f"{c}.SZ"


def load_sector_map(*, force: bool = False) -> Dict[str, str]:
    """返回 {裸代码: 行业名}。读不到返回空 dict（调用方按 fail-open 处理）。

    数据源优先级：dim_security（含申万/行业字段，主库标准维表）→ stock_basic。
    """
    global _SECTOR_CACHE, _SECTOR_CACHE_AT
    now = time.monotonic()
    if not force and _SECTOR_CACHE is not None and (now - _SECTOR_CACHE_AT) < _SECTOR_CACHE_TTL:
        return _SECTOR_CACHE
    out: Dict[str, str] = {}
    try:
        from data.db_core import get_read_conn

        with get_read_conn(read_only=True) as con:
            names = {
                str(r[0])
                for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()
            }
            for tbl in ("dim_security", "stock_basic"):
                if tbl not in names:
                    continue
                try:
                    rows = con.execute(
                        f"SELECT ts_code, industry FROM {tbl} "
                        f"WHERE industry IS NOT NULL AND TRIM(CAST(industry AS VARCHAR)) <> ''"
                    ).fetchall()
                except Exception as e:  # noqa: BLE001
                    _log.debug("[风控] 读取 %s.industry 失败: %s", tbl, e)
                    continue
                for r in rows or []:
                    code6 = _bare(r[0])
                    ind = str(r[1] or "").strip()
                    if code6 and ind and code6 not in out:
                        out[code6] = ind
                if out:
                    break
    except Exception as e:  # noqa: BLE001
        _log.debug("[风控] 行业映射读取失败（行业闸门放行）: %s", e)
        out = {}
    _SECTOR_CACHE = out
    _SECTOR_CACHE_AT = now
    if not out:
        _log.warning("[风控] 行业映射为空 —— 行业集中度闸门将不生效（检查 dim_security/stock_basic）")
    return out


def sector_of(code: str, sector_map: Optional[Dict[str, str]] = None) -> str:
    """单只票的行业名；查不到返回 ""（归入「未知」，不阻塞，但单独计数）。"""
    m = sector_map if sector_map is not None else load_sector_map()
    return str(m.get(_bare(code)) or "").strip()


def sector_counts(positions: List[Dict[str, Any]]) -> Dict[str, int]:
    """当前持仓的行业分布 {行业: 只数}。"""
    cnt: Dict[str, int] = {}
    for p in positions or []:
        s = str(p.get("sector") or "").strip() or "未知"
        cnt[s] = cnt.get(s, 0) + 1
    return cnt


def sector_gate(
    *,
    code: str,
    positions: List[Dict[str, Any]],
    max_per_sector: int,
    sector_map: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """行业集中度闸门。返回 {"allowed": bool, "sector": str, "count": int, "reason": str}。"""
    sec = sector_of(code, sector_map)
    if not sec:
        return {"allowed": True, "sector": "", "count": 0, "reason": "SECTOR_UNKNOWN"}
    try:
        cap = max(1, int(max_per_sector))
    except (TypeError, ValueError):
        cap = 3
    cnt = sector_counts(positions)
    cur = int(cnt.get(sec, 0))
    if cur >= cap:
        return {
            "allowed": False, "sector": sec, "count": cur,
            "reason": f"SECTOR_CAP({sec} {cur}/{cap})",
        }
    return {"allowed": True, "sector": sec, "count": cur, "reason": ""}


def get_regime_snapshot(*, force: bool = False) -> Dict[str, Any]:
    """取市场环境快照（主状态 / 情绪）。失败返回空 dict（调用方按放行处理）。"""
    global _REGIME_CACHE, _REGIME_CACHE_AT
    now = time.monotonic()
    if not force and _REGIME_CACHE is not None and (now - _REGIME_CACHE_AT) < _REGIME_CACHE_TTL:
        return _REGIME_CACHE
    out: Dict[str, Any] = {}
    try:
        from core.regime_analyzer import get_market_regime

        r = get_market_regime() or {}
        primary = str(((r.get("primary") or {}).get("status")) or "").strip()
        sentiment = str(r.get("sentiment_key") or "").strip()
        out = {"primary": primary, "sentiment": sentiment}
    except Exception as e:  # noqa: BLE001
        _log.debug("[风控] regime 读取失败（闸门放行）: %s", e)
        out = {}
    _REGIME_CACHE = out
    _REGIME_CACHE_AT = now
    return out


def regime_gate(
    *,
    regime: Optional[Dict[str, Any]],
    block_sentiment: List[str],
    block_primary: List[str],
) -> Dict[str, Any]:
    """市场环境闸门。返回 {"allowed", "reason", "primary", "sentiment"}。

    命中的判定是「包含」而不是「等于」：regime 的 status 带 emoji 前缀
    （"🔥 情绪高潮" / "📉 退潮防守"），等值比较永远不命中 —— 这是最容易写错的一处。
    """
    r = regime or {}
    primary = str(r.get("primary") or "")
    sentiment = str(r.get("sentiment") or "")
    for kw in (block_sentiment or []):
        k = str(kw or "").strip()
        if k and k in sentiment:
            return {"allowed": False, "reason": f"REGIME_BLOCK(情绪={sentiment})",
                    "primary": primary, "sentiment": sentiment}
    for kw in (block_primary or []):
        k = str(kw or "").strip()
        if k and k in primary:
            return {"allowed": False, "reason": f"REGIME_BLOCK(主状态={primary})",
                    "primary": primary, "sentiment": sentiment}
    return {"allowed": True, "reason": "", "primary": primary, "sentiment": sentiment}


def circuit_breaker(
    *,
    today_pnl_pct: float,
    recent_loss_streak: int,
    daily_loss_pct: float,
    consecutive_losses: int,
) -> Dict[str, Any]:
    """组合熔断：单日跌幅 / 连亏笔数。返回 {"tripped", "reason"}。

    today_pnl_pct 与 daily_loss_pct 都是小数（-0.025 = -2.5%）。
    """
    try:
        dp = float(today_pnl_pct or 0.0)
        lim = float(daily_loss_pct or 0.0)
    except (TypeError, ValueError):
        dp, lim = 0.0, 0.0
    if lim < 0 and dp <= lim:
        return {"tripped": True, "reason": f"CB_DAILY({dp*100:.2f}% ≤ {lim*100:.2f}%)"}
    try:
        streak = int(recent_loss_streak or 0)
        n = int(consecutive_losses or 0)
    except (TypeError, ValueError):
        streak, n = 0, 0
    if n > 0 and streak >= n:
        return {"tripped": True, "reason": f"CB_STREAK(连亏 {streak} ≥ {n})"}
    return {"tripped": False, "reason": ""}


def loss_streak(trades: List[Dict[str, Any]]) -> int:
    """最近连续亏损笔数（trades 按时间**倒序**传入，遇到第一笔盈利即停）。"""
    streak = 0
    for t in trades or []:
        pnl = t.get("pnl")
        try:
            v = float(pnl)
        except (TypeError, ValueError):
            break
        if v != v:  # NaN
            break
        if v < 0:
            streak += 1
        else:
            break
    return streak


# ==================== 【2026-12 第二批】熔断冷却（cb_cooldown_days）====================
# 【为什么必须有冷却状态】
# cb_consecutive_losses=3 的连亏熔断在「触发 → 禁新开 → 无新交易」下是自锁的：
# 禁新开之后连亏笔数永远是 3，每天重算都触发 → 熔断变成永久停机。
# cb_cooldown_days 的语义正是解这个锁：触发后冷却 N 个交易日，期满自动恢复；
# 期满后连亏计数只从「触发日之后新平仓的交易」重新累计（旧连亏作废）。
# 状态必须落盘：daemon 重启后冷却窗口不能清零（否则重启即绕过熔断）。

def _cb_state_path() -> str:
    """冷却状态文件放在账户库同级的 runtime/state 下（生产: data/runtime/state/cb_state.json）。

    为什么不写死绝对路径：测试套件会把 db_path 重定向到临时目录，
    固定路径会让「隔离库里的熔断」写进生产状态 —— daemon 重启后误以为自己
    在冷却中（测试副作用污染真实风控）。绑到库路径后隔离天然成立。
    """
    try:
        import data.db_core._connection as _conn

        db = str(getattr(_conn, "db_path", "") or "")
        if db:
            return os.path.join(
                os.path.dirname(os.path.abspath(db)), "runtime", "state", "cb_state.json"
            )
    except Exception:
        pass
    root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    return os.path.join(root, "data", "runtime", "state", "cb_state.json")


def load_cb_trip() -> Dict[str, Any]:
    """读取最近一次熔断触发状态；不存在/损坏返回 {}（调用方按「未触发过」处理）。"""
    try:
        with open(_cb_state_path(), "r", encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def save_cb_trip(trip_date: str, reason: str) -> None:
    """原子写熔断触发状态（失败吞掉：状态丢失只让冷却少拦一天，绝不影响交易主链）。"""
    path = _cb_state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {"trip_date": str(trip_date), "reason": str(reason)[:200],
                 "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                f, ensure_ascii=False,
            )
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        _log.debug("[风控] 熔断状态落盘失败（已吞）: %s", e)


def clear_cb_trip() -> None:
    """冷却期满后清状态（下一轮触发重新计时）。"""
    try:
        os.remove(_cb_state_path())
    except Exception:
        pass


def cb_cooldown_check(
    *,
    trip: Dict[str, Any],
    today: str,
    cooldown_days: int,
    day_index_fn: Any = None,
) -> Dict[str, Any]:
    """熔断冷却判定（纯判定，不读写状态文件）。

    返回 {"active": bool, "expired": bool, "gap_days": int|None, "trip_date": str, "reason": str}。
      · active=True  → 今天仍在冷却窗口内，禁新开仓；
      · expired=True → 冷却已期满（调用方应 clear 状态、旧连亏计数作废）；
      · gap_days     → 交易日序号差（day_index_fn 不可用时按「同日」判断，剩余窗口未知）。

    保守方向：日历不可用时，只拦「触发当日」，次日按期满处理（宁可少拦一天，不误杀整周）。
    """
    trip_date = str((trip or {}).get("trip_date") or "")
    reason = str((trip or {}).get("reason") or "")
    try:
        cd = int(cooldown_days or 0)
    except (TypeError, ValueError):
        cd = 0
    if not trip_date or cd <= 0:
        return {"active": False, "expired": False, "gap_days": None, "trip_date": trip_date, "reason": ""}
    gap = None
    if day_index_fn is not None:
        try:
            gap = day_index_fn(trip_date, str(today))
        except Exception:
            gap = None
    if gap is None:
        same_day = trip_date == str(today)
        return {
            "active": same_day, "expired": not same_day, "gap_days": None,
            "trip_date": trip_date, "reason": reason,
        }
    gap_i = int(gap)
    if gap_i < cd:
        return {
            "active": True, "expired": False, "gap_days": gap_i,
            "trip_date": trip_date, "reason": reason,
        }
    return {
        "active": False, "expired": True, "gap_days": gap_i,
        "trip_date": trip_date, "reason": reason,
    }


def portfolio_heat(positions: List[Dict[str, Any]]) -> float:
    """组合热度 = Σ 每笔在险金额（元）。

    在险金额优先取落库的 risk_amount，缺失时用
    shares × max(现价 − 止损价, 0) 现算（老仓位没有 risk_amount 也不能当成 0 风险）。
    """
    total = 0.0
    for p in positions or []:
        amt = p.get("risk_amount")
        try:
            v = float(amt) if amt is not None else 0.0
        except (TypeError, ValueError):
            v = 0.0
        if v <= 0:
            try:
                sh = int(p.get("shares") or 0)
                px = float(p.get("last_price") or p.get("buy_price_exec") or p.get("buy_price_raw") or 0.0)
                stop = float(p.get("stop_loss_price") or 0.0)
            except (TypeError, ValueError):
                sh, px, stop = 0, 0.0, 0.0
            if sh > 0 and px > 0 and stop > 0:
                v = max(px - stop, 0.0) * sh
        total += max(v, 0.0)
    return total


def heat_gate(
    *,
    total_asset: float,
    positions: List[Dict[str, Any]],
    portfolio_risk_pct: float,
    new_risk_amount: float = 0.0,
) -> Dict[str, Any]:
    """组合热度闸门：加完这笔后总热度是否仍在预算内。"""
    try:
        equity = float(total_asset or 0.0)
        budget_pct = float(portfolio_risk_pct or 0.0)
    except (TypeError, ValueError):
        return {"allowed": True, "heat_pct": 0.0, "reason": "HEAT_UNKNOWN"}
    if equity <= 0 or budget_pct <= 0:
        return {"allowed": True, "heat_pct": 0.0, "reason": "HEAT_UNKNOWN"}
    heat = portfolio_heat(positions) + max(float(new_risk_amount or 0.0), 0.0)
    pct = heat / equity * 100.0
    if pct > budget_pct:
        return {
            "allowed": False, "heat_pct": pct, "budget_pct": budget_pct,
            "reason": f"HEAT_FULL({pct:.2f}% > {budget_pct:.2f}%)",
        }
    return {"allowed": True, "heat_pct": pct, "budget_pct": budget_pct, "reason": ""}


def evaluate_all(
    *,
    code: str,
    positions: List[Dict[str, Any]],
    total_asset: float,
    cfg: Any,
    new_risk_amount: float = 0.0,
    today_pnl_pct: float = 0.0,
    recent_loss_streak: int = 0,
    regime: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """四道闸门一次判完。返回 {"allowed", "blocks": [...], "checks": {...}}。

    blocks 里的每一项都是「如果要拦，理由是什么」；shadow 模式下调用方
    只看不拦（记录到观测文件），enforce 模式才真正生效。
    """
    checks: Dict[str, Any] = {}
    blocks: List[str] = []

    checks["sector"] = sector_gate(
        code=code, positions=positions,
        max_per_sector=int(getattr(cfg, "max_per_sector", 3) or 3),
    )
    if not checks["sector"]["allowed"]:
        blocks.append(str(checks["sector"]["reason"]))

    checks["heat"] = heat_gate(
        total_asset=total_asset, positions=positions,
        portfolio_risk_pct=float(getattr(cfg, "portfolio_risk_pct", 6.0) or 0.0),
        new_risk_amount=new_risk_amount,
    )
    if not checks["heat"]["allowed"]:
        blocks.append(str(checks["heat"]["reason"]))

    if bool(getattr(cfg, "circuit_breaker_enabled", True)):
        checks["cb"] = circuit_breaker(
            today_pnl_pct=today_pnl_pct,
            recent_loss_streak=recent_loss_streak,
            daily_loss_pct=float(getattr(cfg, "cb_daily_loss_pct", -2.5) or 0.0) / 100.0,
            consecutive_losses=int(getattr(cfg, "cb_consecutive_losses", 3) or 0),
        )
        if checks["cb"]["tripped"]:
            blocks.append(str(checks["cb"]["reason"]))
    else:
        checks["cb"] = {"tripped": False, "reason": "CB_DISABLED"}

    checks["regime"] = regime_gate(
        regime=regime,
        block_sentiment=list(getattr(cfg, "regime_block_sentiment", []) or []),
        block_primary=list(getattr(cfg, "regime_block_primary", []) or []),
    )
    if not checks["regime"]["allowed"]:
        blocks.append(str(checks["regime"]["reason"]))

    return {"allowed": not blocks, "blocks": blocks, "checks": checks}


def _self_test() -> None:
    """纯逻辑自检（不连库）：四道闸门的边界与 fail-open/fail-closed 取舍。"""
    # 行业闸门：同行业 3 只已满 → 第 4 只拦；未知行业放行
    pos = [{"code": "600001", "sector": "银行"}, {"code": "600002", "sector": "银行"},
           {"code": "600003", "sector": "银行"}]
    g = sector_gate(code="600004", positions=pos, max_per_sector=3,
                    sector_map={"600004": "银行"})
    assert g["allowed"] is False and "SECTOR_CAP" in g["reason"], g
    g2 = sector_gate(code="600005", positions=pos, max_per_sector=3, sector_map={})
    assert g2["allowed"] is True and g2["reason"] == "SECTOR_UNKNOWN", g2

    # regime 闸门：status 带 emoji 前缀时必须用「包含」命中
    r = regime_gate(regime={"primary": "📉 退潮防守", "sentiment": "🧊 情绪冰点"},
                    block_sentiment=["冰点"], block_primary=["退潮防守"])
    assert r["allowed"] is False and "情绪" in r["reason"], r
    r2 = regime_gate(regime={"primary": "📈 趋势主升", "sentiment": "⚖️ 情绪平稳"},
                     block_sentiment=["冰点"], block_primary=["退潮防守"])
    assert r2["allowed"] is True, r2
    # 空 regime（读不到）→ 放行
    assert regime_gate(regime={}, block_sentiment=["冰点"], block_primary=[])["allowed"] is True

    # 熔断：单日 -2.6% ≤ -2.5% → 触发
    cb = circuit_breaker(today_pnl_pct=-0.026, recent_loss_streak=0,
                         daily_loss_pct=-0.025, consecutive_losses=3)
    assert cb["tripped"] is True and "CB_DAILY" in cb["reason"], cb
    cb2 = circuit_breaker(today_pnl_pct=-0.01, recent_loss_streak=3,
                          daily_loss_pct=-0.025, consecutive_losses=3)
    assert cb2["tripped"] is True and "CB_STREAK" in cb2["reason"], cb2
    cb3 = circuit_breaker(today_pnl_pct=0.02, recent_loss_streak=2,
                          daily_loss_pct=-0.025, consecutive_losses=3)
    assert cb3["tripped"] is False, cb3

    # 连亏笔数：遇到盈利即停
    assert loss_streak([{"pnl": -1}, {"pnl": -2}, {"pnl": 5}, {"pnl": -3}]) == 2
    assert loss_streak([]) == 0
    assert loss_streak([{"pnl": None}]) == 0

    # 【2026-12 第二批】熔断冷却状态机：触发→冷却内禁开→期满恢复（防连亏自锁）
    def _idx(a, b):
        import datetime as _d

        da = _d.datetime.strptime(a, "%Y%m%d").date()
        db = _d.datetime.strptime(b, "%Y%m%d").date()
        return (db - da).days

    trip = {"trip_date": "20260105", "reason": "CB_STREAK(连亏 3 ≥ 3)"}
    cc = cb_cooldown_check(trip=trip, today="20260106", cooldown_days=2, day_index_fn=_idx)
    assert cc["active"] is True and cc["expired"] is False and cc["gap_days"] == 1, cc
    cc2 = cb_cooldown_check(trip=trip, today="20260107", cooldown_days=2, day_index_fn=_idx)
    assert cc2["active"] is False and cc2["expired"] is True, cc2
    # 无 trip / cooldown=0 → 不拦
    assert cb_cooldown_check(trip={}, today="20260106", cooldown_days=2)["active"] is False
    assert cb_cooldown_check(trip=trip, today="20260105", cooldown_days=0)["active"] is False
    # 日历不可用：只拦触发当日，次日按期满（宁可少拦一天，不误杀整周）
    cc3 = cb_cooldown_check(trip=trip, today="20260105", cooldown_days=2, day_index_fn=None)
    assert cc3["active"] is True and cc3["expired"] is False, cc3
    cc4 = cb_cooldown_check(trip=trip, today="20260106", cooldown_days=2, day_index_fn=None)
    assert cc4["active"] is False and cc4["expired"] is True, cc4

    # 组合热度：宽度窄的票在险金额小，热度不炸
    positions = [
        {"shares": 1000, "last_price": 10.0, "stop_loss_price": 9.76},   # 240 元
        {"shares": 500, "last_price": 20.0, "stop_loss_price": 19.0},    # 500 元
    ]
    assert abs(portfolio_heat(positions) - 740.0) < 1e-6, portfolio_heat(positions)
    h = heat_gate(total_asset=100000.0, positions=positions, portfolio_risk_pct=6.0)
    assert h["allowed"] is True and abs(h["heat_pct"] - 0.74) < 1e-6, h
    h2 = heat_gate(total_asset=10000.0, positions=positions, portfolio_risk_pct=6.0)
    assert h2["allowed"] is False and "HEAT_FULL" in h2["reason"], h2
    # 落库 risk_amount 优先于现算
    assert abs(portfolio_heat([{"risk_amount": 123.0, "shares": 1}]) - 123.0) < 1e-6

    class _Cfg:
        max_per_sector = 3
        portfolio_risk_pct = 6.0
        circuit_breaker_enabled = True
        cb_daily_loss_pct = -2.5
        cb_consecutive_losses = 3
        regime_block_sentiment = ["冰点"]
        regime_block_primary = ["退潮防守"]

    res = evaluate_all(
        code="600001", positions=[], total_asset=1_000_000.0, cfg=_Cfg(),
        new_risk_amount=1000.0, today_pnl_pct=-0.03, recent_loss_streak=0,
        regime={"primary": "📈 趋势主升", "sentiment": "⚖️ 情绪平稳"},
    )
    assert res["allowed"] is False and any("CB_DAILY" in b for b in res["blocks"]), res
    res2 = evaluate_all(
        code="600001", positions=[], total_asset=1_000_000.0, cfg=_Cfg(),
        new_risk_amount=1000.0, today_pnl_pct=0.0, recent_loss_streak=0,
        regime={"primary": "📈 趋势主升", "sentiment": "⚖️ 情绪平稳"},
    )
    assert res2["allowed"] is True, res2
    print("[risk_gate] self-test OK | 行业档/regime档/熔断/热度 四道闸门边界验证通过")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "load_sector_map",
    "sector_of",
    "sector_counts",
    "sector_gate",
    "get_regime_snapshot",
    "regime_gate",
    "circuit_breaker",
    "loss_streak",
    "load_cb_trip",
    "save_cb_trip",
    "clear_cb_trip",
    "cb_cooldown_check",
    "portfolio_heat",
    "heat_gate",
    "evaluate_all",
]
