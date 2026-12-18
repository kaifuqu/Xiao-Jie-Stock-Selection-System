# -*- coding: utf-8 -*-
"""core/paper_trading/p6_longterm_bridge.py — P6 中长期 4 子池 → 模拟盘买入桥接

把 core/p6_longterm/build.py 产出的只读 JSON（data/runtime/p6_longterm/*.json）映射成模拟盘
on_signals 需要的「中式信号行」，喂给 on_signals("p6_longterm", rows)，与 p6_bridge 同构：
纯文件/纯函数、不 import daemon 主链路、不写主库。

- 4 个子池(P6L-01/02/03/04)合并后按 code 去重（保留最高分），避免同一票重复下单
- 战法 id = strategy_id（P6L-0x）；战法标签 = "P6L-0x·★<子池名>"，attribution 可按 P6L-0x 聚合
- 现价 = 产物 price（=最新收盘价）；综合分 = 产物 score
- 卖出沿用模拟盘既有出场引擎（MA60 破位为设计目标，当前用既有引擎，后续可加 P6L 专属出场）
- 是否真成交由 on_signals 的 paper enabled/门禁决定
"""
from __future__ import annotations

import glob
import json
import os
from typing import Any, Dict, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DIR = os.path.join(ROOT, "data", "runtime", "p6_longterm")

POOL_KEY = "p6_longterm"


def latest_artifact(out_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    d = out_dir or DEFAULT_DIR
    try:
        files = sorted(glob.glob(os.path.join(d, "*.json")))
    except Exception:
        return None
    for path in reversed(files):
        try:
            with open(path, "r", encoding="utf-8") as f:
                doc = json.load(f)
            if isinstance(doc, dict) and isinstance(doc.get("sub_pools"), dict):
                doc.setdefault("_artifact_path", path)
                return doc
        except Exception:
            continue
    return None


def to_signal_rows(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """4 子池产物 → 中式信号行（按 code 去重，保留最高分）。"""
    if not isinstance(report, dict):
        return []
    best: Dict[str, Dict[str, Any]] = {}
    for sid, sec in (report.get("sub_pools") or {}).items():
        if not isinstance(sec, dict):
            continue
        label = str(sec.get("label") or "")
        for it in (sec.get("items") or []):
            if not isinstance(it, dict):
                continue
            code = str(it.get("code") or "").strip()
            if not code or code.isalpha():
                continue
            try:
                price = float(it.get("price") or it.get("close") or 0.0)
                score = float(it.get("score") or 0.0)
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            cand = {
                "code": code,
                "sid": str(it.get("strategy_id") or sid),
                "label": label or str(it.get("sub_pool") or ""),
                "price": price,
                "score": score,
                "_reason": str(it.get("reason") or ""),
                "_industry": str(it.get("industry") or ""),
            }
            cur = best.get(code)
            if cur is None or score > cur["score"]:
                best[code] = cand

    rows: List[Dict[str, Any]] = []
    for code, c in best.items():
        rows.append({
            "代码": code,
            "名称": "",
            "现价": round(c["price"], 3),
            "综合分": round(c["score"], 3),
            "战法": f"{c['sid']}·★{c['label']}",
            "建议仓位": "试仓",
            "pool_tier": "main",
            "执行层级": "",
            "_p6l": {"strategy_id": c["sid"], "sub_pool": c["label"],
                     "reason": c["_reason"], "industry": c["_industry"]},
        })
    return rows


def feed(report: Optional[Dict[str, Any]] = None, *, out_dir: Optional[str] = None,
         dry_run: bool = False, cfg: Any = None) -> Dict[str, Any]:
    """把 P6 中长期 4 子池喂进模拟盘（买入）。dry_run 只预览不落库。"""
    rep = report if report is not None else latest_artifact(out_dir)
    if not rep:
        return {"pool": POOL_KEY, "bought": 0, "skipped": 0, "rows": 0, "reason": "NO_ARTIFACT"}
    rows = to_signal_rows(rep)
    if dry_run:
        return {"pool": POOL_KEY, "rows": len(rows), "dry_run": True, "as_of": rep.get("as_of"),
                "preview": [{"code": r["代码"], "price": r["现价"], "战法": r["战法"]} for r in rows]}
    if not rows:
        return {"pool": POOL_KEY, "bought": 0, "skipped": 0, "rows": 0, "reason": "NO_CANDIDATE"}
    from core.paper_trading.engine import on_signals
    return on_signals(POOL_KEY, rows, cfg=cfg)


__all__ = ["POOL_KEY", "DEFAULT_DIR", "latest_artifact", "to_signal_rows", "feed"]
