"""预注册账本（preregistration ledger）：先写死假设/判据/样本区间，再跑评估。

借鉴 xiaozhu-quant-core 的 validation/preregistration.py 思路，按小杰轻量落地：
- 追加式 JSONL（append-only）账本，默认 data/runtime/validation/preregistrations.jsonl；
- 每条记录写死：假设、判据(criteria)、策略/参数、config_hash、rule_version、样本区间、创建时间；
- 评估前用 ``check_preregistered`` 查是否有「覆盖同一策略/参数/config/样本区间且创建早于评估」的记录；
- 找不到/不一致/区间不覆盖 → preregistered=False（门禁的 preregistered 项必然 FAIL，永不自动放行）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from core.validation.evidence import stable_config_hash

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_LEDGER = os.path.join(_ROOT, "data", "runtime", "validation", "preregistrations.jsonl")


def _norm8(v: Any) -> str:
    s = str(v or "").replace("-", "").split(" ")[0].strip()
    return s[:8] if len(s) >= 8 and s[:8].isdigit() else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ledger_path(path: Optional[str] = None) -> str:
    return path or DEFAULT_LEDGER


def _record_id(rec: Dict[str, Any], ts: str) -> str:
    payload = {k: rec.get(k) for k in ("hypothesis", "strategy", "params", "config_hash",
                                       "rule_version", "sample_start", "sample_end", "criteria")}
    payload["ts"] = ts
    return stable_config_hash(payload)


def register(hypothesis: str, criteria: Dict[str, Any], *, strategy: str = "", params: Optional[Dict[str, Any]] = None,
             config_hash: str = "", rule_version: str = "", sample_start: str = "", sample_end: str = "",
             notes: str = "", created_by: str = "cli", path: Optional[str] = None) -> Dict[str, Any]:
    """登记一条预注册记录，返回 record（同时追加写入 JSONL 账本）。"""
    ts = _now_iso()
    rec: Dict[str, Any] = {
        "id": "",
        "created_at": ts,
        "created_by": str(created_by or "cli"),
        "hypothesis": str(hypothesis or ""),
        "strategy": str(strategy or ""),
        "params": params or {},
        "params_hash": stable_config_hash(params or {}),
        "config_hash": str(config_hash or ""),
        "rule_version": str(rule_version or ""),
        "sample_start": _norm8(sample_start),
        "sample_end": _norm8(sample_end),
        "criteria": criteria or {},
        "notes": str(notes or ""),
    }
    rec["id"] = _record_id(rec, ts)
    lp = ledger_path(path)
    os.makedirs(os.path.dirname(lp) or ".", exist_ok=True)
    with open(lp, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def load_ledger(path: Optional[str] = None) -> List[Dict[str, Any]]:
    lp = ledger_path(path)
    if not os.path.exists(lp):
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(lp, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        out.append(obj)
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def validate_record(rec: Dict[str, Any], *, strategy: Optional[str] = None,
                    params: Optional[Dict[str, Any]] = None, config_hash: Optional[str] = None,
                    rule_version: Optional[str] = None, sample_start: Optional[str] = None,
                    sample_end: Optional[str] = None, evaluated_at: Optional[str] = None) -> Tuple[bool, List[str]]:
    """校验一条记录是否与本次评估「同一写照」且创建早于评估。返回 (ok, issues)。"""
    issues: List[str] = []
    if strategy and str(rec.get("strategy") or "") != str(strategy):
        issues.append(f"strategy 不一致: ledger={rec.get('strategy')} vs eval={strategy}")
    if params is not None and rec.get("params_hash") != stable_config_hash(params):
        issues.append("params 不一致")
    if config_hash and str(rec.get("config_hash") or "") != str(config_hash):
        issues.append(f"config_hash 不一致: ledger={rec.get('config_hash')} vs eval={config_hash}")
    if rule_version and str(rec.get("rule_version") or "") != str(rule_version):
        issues.append(f"rule_version 不一致: ledger={rec.get('rule_version')} vs eval={rule_version}")

    s8, e8 = _norm8(sample_start), _norm8(sample_end)
    ls, le = _norm8(rec.get("sample_start")), _norm8(rec.get("sample_end"))
    if s8 and ls and ls > s8:
        issues.append(f"样本区间未覆盖起点: ledger.start={ls} > eval.start={s8}")
    if e8 and le and le < e8:
        issues.append(f"样本区间未覆盖终点: ledger.end={le} < eval.end={e8}")
    if s8 and not ls:
        issues.append("预注册未写明 sample_start")
    if e8 and not le:
        issues.append("预注册未写明 sample_end")

    if evaluated_at:
        try:
            if str(rec.get("created_at") or "") > str(evaluated_at):
                issues.append("预注册创建时间晚于评估时间（先看后注册，无效）")
        except Exception:
            pass
    return (not issues), issues


def find_matching(records: List[Dict[str, Any]], **kwargs: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """在账本里找与本次评估匹配的预注册记录（取通过校验的第一条）。"""
    best_issues: List[str] = []
    for rec in reversed(records or []):
        ok, issues = validate_record(rec, **kwargs)
        if ok:
            return rec, []
        if not best_issues:
            best_issues = issues
    return None, best_issues


def check_preregistered(*, strategy: Optional[str] = None, params: Optional[Dict[str, Any]] = None,
                        config_hash: Optional[str] = None, rule_version: Optional[str] = None,
                        sample_start: Optional[str] = None, sample_end: Optional[str] = None,
                        evaluated_at: Optional[str] = None, path: Optional[str] = None) -> Dict[str, Any]:
    """评估入口调用：返回 {preregistered: bool, detail: str, id: str}。"""
    rec, issues = find_matching(load_ledger(path), strategy=strategy, params=params, config_hash=config_hash,
                                rule_version=rule_version, sample_start=sample_start, sample_end=sample_end,
                                evaluated_at=evaluated_at)
    if rec is not None:
        return {"preregistered": True, "id": str(rec.get("id") or ""),
                "detail": f"已预注册 id={rec.get('id')} created_at={rec.get('created_at')}"}
    return {"preregistered": False, "id": "",
            "detail": "未找到匹配的预注册记录" + (": " + "; ".join(issues[:3]) if issues else "")}


def count_family(strategy: str = "", rule_version: str = "", config_hash: str = "",
                 sample_start: str = "", sample_end: str = "", path: Optional[str] = None) -> int:
    """同一实验族的尝试次数（用于多重检验折扣）。

    匹配规则（尽量不因登记缺项而漏计）：
    - strategy / rule_version / config_hash：双方都非空时才要求相等；
    - 样本区间：只要求账本区间覆盖评估区间（任一方缺失则忽略）。
    """
    s8, e8 = _norm8(sample_start), _norm8(sample_end)
    n = 0
    for r in load_ledger(path):
        r_strategy = str(r.get("strategy") or "")
        r_rule = str(r.get("rule_version") or "")
        r_cfg = str(r.get("config_hash") or "")
        r_s8, r_e8 = _norm8(r.get("sample_start")), _norm8(r.get("sample_end"))
        if strategy and r_strategy and r_strategy != strategy:
            continue
        if rule_version and r_rule and r_rule != rule_version:
            continue
        if config_hash and r_cfg and r_cfg != config_hash:
            continue
        if s8 and r_s8 and r_s8 > s8:
            continue
        if e8 and r_e8 and r_e8 < e8:
            continue
        n += 1
    return n
