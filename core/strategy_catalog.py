# -*- coding: utf-8 -*-
"""core/strategy_catalog.py — 70 条注册战法的权威清单 + 停用清单（只读目录）

【为什么需要】
「3 个月优胜劣汰」的前提是：先有一张**权威的注册战法清单**，才能回答
「哪些战法从未触发、哪些一直亏、哪些胜率高」。此前清单散落在四个 screener
模块的局部变量里（P2 的 strat_defs / P3 的 strats / P4 的注册表 / P5 的
_P5_ACTION_PRIORITY），没有任何一处能一次列出全部 70 条 —— 所以「未触发」
的统计永远是靠人肉 grep 拼的。

【2026-12-19 策略重构】删除 5 条长期为负 P5 战法（旧 P5-07/08/09/17/18：趋势结构 /
趋势质量 / 趋势确认 / 均线粘合 / 均线发散起点），其余策略连续重编号；P4 新增
3 条（P4-18/19/20）、P5 新增 3 条（P5-29/30/31）。现行总数 70 = 4+15+20+31。

本模块只做三件事（全部只读）：
  1. `load_registry()`  —— 从源码解析出 70 条权威清单（id / 标签 / 池 / 档位），
     并在自测里断言「4 + 15 + 20 + 31 = 70」，防止哪天加了战法而清单悄悄漏项；
  2. `disabled_ids()`  —— 读 config.yaml 的 `strategies.disabled_ids`（人工停用清单），
     **缺失/写坏一律按空集**（fail-open，不拦任何票）；
  3. `match_disabled()` —— 供交易层（模拟盘引擎）拦截命中停用战法的信号。

【停用纪律（与删除的区别）】
  · 停用 ≠ 删除。停用只拦「新开仓」，signal_log 照常落库 → 样本继续累积，
    归因/判卷照常可算；下个 cohort 确认无副作用后才归档删除代码。
  · 停用清单是**人工维护**的（写在 config.yaml），不做任何自动停用。
  · 本模块不参与打分、不改阈值、不写库。
"""
from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

logger = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[1]

# 每个池的注册表来源与解析正则（正则都要求前面有 `("`，避开 docstring 里的裸编号）
_SPECS: Dict[str, Dict[str, Any]] = {
    "p2": {
        "path": "core/strategies/p2_auction_screener.py",
        "regex": r'\(\s*"(P2-\d{2}·[^"]+)"',
        "expect": 4,
    },
    "p3": {
        "path": "core/strategies/p3_intraday_screener.py",
        "regex": r'\(\s*"(P3-\d{2}·[^"]+)"',
        "expect": 15,
    },
    "p4": {
        "path": "core/strategies/p4_tail_screener.py",
        "regex": r'\(\s*"(P4-\d{2}·[^"]+)"',
        "expect": 20,
    },
    "p5": {
        "path": "core/strategies/p5_postmarket_screener.py",
        # P5 的注册表有 31 条（删 5 条负策略 + 新增 3 条后）
        "regex": r'"(P5-\d{2}·[^"]+)"',
        "expect": 31,
        "exclude": {"P5-00"},  # VWAP 分时防伪是 mask，不是战法
    },
}

# P3 档位（与 p3_intraday_screener._p3_hit_tier_cn 同源，这里按标签关键词复刻；
# 不直接 import 是为了避免目录模块拖入 pandas 等重依赖）
_P3_CORE_KW = ("右侧起爆", "均线回踩低吸", "巨头连贯发力", "倍量启动延续", "质量趋势底仓")
_P3_AUX_KW = ("单峰跃迁", "平台/二次确认", "资金逆势托底", "均线粘合突破")
_P3_OBS_KW = ("缩量分歧低吸", "RSI超跌反转", "单阳不破", "碎步突破")

# P4 观察档（与 pipeline 的 p4_obs_only 口径一致：仅观察档命中时放行观察信号）
_P4_OBS_IDS = frozenset({"P4-09", "P4-10"})

# P5 观察档（2026-12-19 重编号后：P5-16 高位旗形 / P5-21 首板低开 / P5-22 龙头首阴 / P5-28 温和放量新高）
_P5_OBS_IDS = frozenset({"P5-16", "P5-21", "P5-22", "P5-28"})

_CACHE: Dict[str, Any] = {"mtime": None, "registry": None}


def _tier_for(pool: str, sid: str, label: str) -> str:
    """档位：core 主战法 / aux 辅助 / obs 观察（只用于展示与判卷分档，不参与打分）。"""
    if pool == "p2":
        return "core"
    if pool == "p3":
        if any(k in label for k in _P3_CORE_KW):
            return "core"
        if any(k in label for k in _P3_OBS_KW):
            return "obs"
        if any(k in label for k in _P3_AUX_KW):
            return "aux"
        return "aux"
    if pool == "p4":
        return "obs" if sid in _P4_OBS_IDS else "core"
    if pool == "p5":
        return "obs" if sid in _P5_OBS_IDS else "core"
    return ""


def _src_mtime() -> float:
    try:
        m = 0.0
        for spec in _SPECS.values():
            m = max(m, os.path.getmtime(str(_ROOT / spec["path"])))
        return m
    except Exception:  # noqa: BLE001
        return 0.0


def load_registry(force: bool = False) -> List[Dict[str, Any]]:
    """解析 70 条注册战法（按源码 mtime 缓存）。任何解析失败返回空列表（fail-open）。"""
    try:
        mtime = _src_mtime()
        if (
            not force
            and _CACHE.get("registry") is not None
            and _CACHE.get("mtime") == mtime
        ):
            return list(_CACHE["registry"])  # type: ignore[arg-type]
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for pool, spec in _SPECS.items():
            try:
                text = (_ROOT / spec["path"]).read_text(encoding="utf-8")
            except OSError as e:
                logger.warning("[strategy_catalog] 读取 %s 失败: %s", spec["path"], e)
                continue
            for m in re.finditer(spec["regex"], text):
                raw = m.group(1)
                sid = raw.split("·", 1)[0].strip()
                if sid in spec.get("exclude", ()) or sid in seen:
                    continue
                seen.add(sid)
                label = raw.split("·", 1)[1].strip() if "·" in raw else ""
                out.append({
                    "strategy_id": sid,
                    "pool": pool,
                    "label": label,
                    "tier": _tier_for(pool, sid, label),
                })
        out.sort(key=lambda r: (r["pool"], r["strategy_id"]))
        if out:
            _CACHE["registry"] = out
            _CACHE["mtime"] = mtime
        for pool, spec in _SPECS.items():
            n = sum(1 for r in out if r["pool"] == pool)
            if n and n != int(spec["expect"]):
                logger.warning(
                    "[strategy_catalog] %s 解析 %d 条，与预期 %d 不符（新增/删除战法后请同步本模块）",
                    pool, n, spec["expect"],
                )
        return list(out)
    except Exception as e:  # noqa: BLE001
        logger.warning("[strategy_catalog] 注册表解析异常（按空清单处理）: %s", e)
        return []


def all_ids() -> List[str]:
    return [r["strategy_id"] for r in load_registry()]


def label_of(sid: str) -> str:
    for r in load_registry():
        if r["strategy_id"] == sid:
            return str(r["label"])
    return ""


def pool_of(sid: str) -> str:
    for r in load_registry():
        if r["strategy_id"] == sid:
            return str(r["pool"])
    return ""


# ---------------- 停用清单（人工维护，只拦交易层） ----------------

_CFG_PATH = _ROOT / "config.yaml"
_DIS_CACHE: Dict[str, Any] = {"mtime": None, "ids": frozenset(), "loaded_at": 0.0}
_DIS_TTL_SEC = 60.0


def disabled_ids(force: bool = False) -> frozenset:
    """读 config.yaml → strategies.disabled_ids。缺文件/坏 YAML → 空集（fail-open）。"""
    try:
        mtime = os.path.getmtime(_CFG_PATH)
    except OSError:
        return frozenset()
    now = time.monotonic()
    if (
        not force
        and _DIS_CACHE.get("mtime") == mtime
        and (now - float(_DIS_CACHE.get("loaded_at") or 0.0)) < _DIS_TTL_SEC
    ):
        return _DIS_CACHE["ids"]
    ids: Set[str] = set()
    try:
        import yaml

        cfg = yaml.safe_load(_CFG_PATH.read_text(encoding="utf-8")) or {}
        raw = ((cfg.get("strategies") or {}).get("disabled_ids")) or []
        if isinstance(raw, str):
            raw = [x for x in re.split(r"[,\s]+", raw) if x]
        for item in raw:
            for m in re.finditer(r"(P[2-5]-\d{2})", str(item or "")):
                ids.add(m.group(1))
    except Exception as e:  # noqa: BLE001
        logger.warning("[strategy_catalog] 停用清单读取失败（按空集）: %s", e)
        ids = set()
    _DIS_CACHE.update(mtime=mtime, ids=frozenset(ids), loaded_at=now)
    return _DIS_CACHE["ids"]


def is_disabled(sid: str) -> bool:
    return str(sid or "").upper() in disabled_ids()


def filter_enabled(ids: Iterable[str]) -> List[str]:
    """过滤掉停用战法（保留其余）。"""
    dis = disabled_ids()
    return [x for x in (ids or []) if str(x).upper() not in dis]


def match_disabled(tokens: Any) -> Optional[str]:
    """命中停用战法时返回第一个 ID，否则 None。tokens 可为列表或任意文本。"""
    try:
        dis = disabled_ids()
        if not dis:
            return None
        if isinstance(tokens, (list, tuple, set)):
            items = list(tokens)
        else:
            items = [tokens]
        hit: Set[str] = set()
        for it in items:
            for m in re.finditer(r"(P[2-5]-\d{2})", str(it or "").upper()):
                if m.group(1) in dis:
                    hit.add(m.group(1))
        return sorted(hit)[0] if hit else None
    except Exception:  # noqa: BLE001
        return None


def describe() -> str:
    return ("strategy_catalog: 注册 %d 条（P2×%d/P3×%d/P4×%d/P5×%d）｜停用 %d 条 %s"
            % (
                len(load_registry()),
                sum(1 for r in load_registry() if r["pool"] == "p2"),
                sum(1 for r in load_registry() if r["pool"] == "p3"),
                sum(1 for r in load_registry() if r["pool"] == "p4"),
                sum(1 for r in load_registry() if r["pool"] == "p5"),
                len(disabled_ids()), sorted(disabled_ids()),
            ))


def _self_test() -> None:
    reg = load_registry(force=True)
    pools = {p: sum(1 for r in reg if r["pool"] == p) for p in ("p2", "p3", "p4", "p5")}
    assert len(reg) == 70, ("注册战法总数应为 70", len(reg), pools)
    assert pools == {"p2": 4, "p3": 15, "p4": 20, "p5": 31}, pools
    assert all(r["tier"] in ("core", "aux", "obs") for r in reg), reg[:3]
    assert "P5-00" not in all_ids(), "P5-00 是防伪 mask，不是战法"
    # 停用清单默认应为空（未配置），且 match_disabled 对未知 ID 必须安全返回 None
    _DIS_CACHE.update(mtime=None, ids=frozenset(), loaded_at=0.0)
    assert match_disabled("P5-07,P3-01") is None, "默认空清单不应拦任何战法"
    assert filter_enabled(["P5-07", "P3-01"]) == ["P5-07", "P3-01"]
    print("[strategy_catalog] self-test OK | 70 条注册（4/15/20/31）| 停用清单默认空")


if __name__ == "__main__":
    _self_test()


__all__ = [
    "load_registry", "all_ids", "label_of", "pool_of",
    "disabled_ids", "is_disabled", "filter_enabled", "match_disabled", "describe",
]
