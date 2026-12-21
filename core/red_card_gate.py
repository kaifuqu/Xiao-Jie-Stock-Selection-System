# -*- coding: utf-8 -*-
"""
core/red_card_gate.py — 战法红牌硬闸（P0-1 2026-11-30）

【背景】
go_live_gate.py / honest_report 早已按「样本足够且期望为负」判出红牌战法，
但红牌此前只存在于报告层（data/runtime/state/go_live_gate.json），
扫描落库与模拟盘入队环节没有任何消费者 —— 红牌是一张备忘，不是一道闸。
本模块把红牌升级为交易层硬闸：命中红牌战法的信号不入 P5 队列、不开模拟盘仓位
（存量持仓照常按规则出场）。

【落库纪律 2026-11-30 修订】
红牌**不再**阻止 signal_log 落库（pipeline 只打标记）。原因：
  · 旧实现「红牌即不落库」形成闭环死结 —— 被红牌的战法从此不产生任何样本，
    红牌表永远不可能因为新样本转正而解封；
  · 而红牌表的统计窗是滚动的，封死样本等于让这张表永久冻结在首次判定上。
现在：signal_log 全量落库（带 red_card_blocked 标记，归因可剔除），
只在「进池/入队/建仓」三个交易层动作上拦截。

【数据源】
data/runtime/state/go_live_gate.json → red_cards[].strategy_id

【兼容性（三代编号：ERA1/ERA2/ERA3；2026-12-21 起 ERA3 为现行）】
历史红牌表的 strategy_id 有两种脏形态：
  1) 字符串化列表的碎片：'"P5-13C"'、'["P5-12A"'、'"P5-05A"]'
     —— 由 signal_log.strategy_ids 按逗号 split 产生（已根治于 stop_rule_backtest.aggregate，
        但存量文件仍是脏的，这里用正则抽原子 ID 兜住）；
  2) 旧代际编号（05A/13B/裸 08 等）。
     —— 红牌表是在旧代际数据上算出来的，一律按 core.strategy_generations 的
        旧→新对照折算到现行编号。这一步 2026-11-30 审计前是漏的：
        旧 13B/13C/裸 08 三条最差战法没被拦，而裸 "P5-08" 反倒误拦了
        **新**趋势质量（同一编号两个含义，方向正好相反）。

【候选侧折算规则（与红牌侧不对称，这是关键）】
现行扫描发射的编号一律不带字母后缀、且已是现行编号 —— 候选侧**不做**裸号映射
（否则现行的 P5-08 趋势质量会被折算成 P5-10 再次误伤）。
只有带字母后缀的编号（现行体系不再产出，只可能是旧队列残留）才走旧→新映射。

【红线】
纯读取模块：不写库、不参与打分、不改任何阈值；
文件缺失/损坏/解析失败 → 返回空集合（fail-open），绝不影响扫描与模拟盘主链路。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Iterable, Optional, Set, Union

from core.strategy_generations import legacy_red_id_to_current, red_id_to_current_v3

_log = logging.getLogger(__name__)

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_GATE_JSON = os.path.join(_ROOT, "data", "runtime", "state", "go_live_gate.json")

# 与 core.strategy_id_registry 的原子 ID 口径一致：P1-01 ~ P5-99 + 可选字母后缀（历史 05A/05B/05C）
_ATOM_RE = re.compile(r"([Pp][1-5]-\d{2}[A-Za-z]?)")
_LEGACY_SUFFIX_RE = re.compile(r"^P[1-5]-\d{2}[A-Z]$")

# mtime + TTL 双级缓存：红牌表一天只变一两次，但扫描/入队是高频调用
_TTL_SEC = 60.0
_MEMO: dict = {"mtime": None, "ids": frozenset(), "loaded_at": 0.0}


def parse_ids(raw: Union[str, Iterable, None]) -> Set[str]:
    """从任意字符串/列表里抽取规范原子战法 ID（大写）。解析失败返回空集合。"""
    out: Set[str] = set()
    if raw is None:
        return out
    try:
        if isinstance(raw, (list, tuple, set)):
            items = list(raw)
        else:
            items = [raw]
        for it in items:
            for m in _ATOM_RE.finditer(str(it or "")):
                g = m.group(1)
                out.add("P" + g[1:].upper())
    except Exception:
        return out
    return out


def _normalize_candidates(tokens: Union[str, Iterable, None]) -> Set[str]:
    """候选信号侧折算：带字母后缀的旧号（现行不再产出）→ 现行编号；其余原样。"""
    out: Set[str] = set()
    for cid in parse_ids(tokens):
        if _LEGACY_SUFFIX_RE.match(cid):
            mapped = legacy_red_id_to_current(cid)
            if mapped:
                out.add(mapped)
        else:
            out.add(cid)
    return out


def load_red_card_ids(force: bool = False) -> frozenset:
    """读取当前红牌战法 ID 集合（已折算到现行编号；mtime+TTL 缓存，fail-open）。"""
    try:
        mtime = os.path.getmtime(_GATE_JSON)
    except OSError:
        _MEMO.update(mtime=None, ids=frozenset(), loaded_at=time.monotonic())
        return frozenset()

    now = time.monotonic()
    if (
        not force
        and _MEMO.get("mtime") == mtime
        and isinstance(_MEMO.get("ids"), frozenset)
        and (now - float(_MEMO.get("loaded_at") or 0.0)) < _TTL_SEC
    ):
        return _MEMO["ids"]

    ids: Set[str] = set()
    try:
        with open(_GATE_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
        # 新表（strategy_id_era=current）的编号已是现行口径，直接使用；
        # 旧表没有这个字段 ⇒ 一律按旧→新折算。
        era = str((data or {}).get("strategy_id_era") or "").strip().lower()
        is_current = era == "current"
        for item in (data.get("red_cards") or []):
            raw = item.get("strategy_id") if isinstance(item, dict) else item
            for sid in parse_ids(raw):
                mapped = sid if is_current else legacy_red_id_to_current(sid)
                if mapped:
                    ids.add(mapped)
    except Exception as e:  # noqa: BLE001
        _log.warning("[red_card] 红牌表读取失败（按空集处理，不拦任何信号）: %s", e)
        ids = set()
    _MEMO.update(mtime=mtime, ids=frozenset(ids), loaded_at=now)
    return _MEMO["ids"]


def match_red_card(tokens: Union[str, Iterable, None]) -> Optional[str]:
    """命中红牌时返回第一个规范 ID（字符串），否则返回 None。

    tokens：信号行的 strategy_ids / strategy_names 列表，或任意战法文本串。
    """
    try:
        ids = load_red_card_ids()
        if not ids:
            return None
        hit = _normalize_candidates(tokens) & ids
        if not hit:
            return None
        return sorted(hit)[0]
    except Exception:  # noqa: BLE001
        return None


def describe() -> str:
    ids = load_red_card_ids()
    return "red_card_gate: 红牌战法 %d 个 %s" % (len(ids), sorted(ids))


__all__ = ["parse_ids", "load_red_card_ids", "match_red_card", "describe"]
