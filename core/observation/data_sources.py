# -*- coding: utf-8 -*-
"""数据源健康状态：只读展示配置/降级/覆盖/失败，不暴露密钥明文。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[2]
HEALTH_PATH = ROOT / "data" / "runtime" / "state" / "data_source_health.json"
CONFIG_PATH = ROOT / "config.yaml"

SOURCES: Dict[str, Dict[str, Any]] = {
    "tushare": {
        "label": "TuShare Pro", "kind": "付费/积分", "permissions": ["日线", "复权因子", "每日指标", "交易日历", "财务"],
        "env": ["XJ_TUSHARE_TOKEN", "TUSHARE_TOKEN"], "config_paths": [("tushare", "token")],
    },
    "hithink": {
        "label": "HiThink", "kind": "外部行情接口", "permissions": ["实时/历史行情", "个股与板块"],
        "env": ["XJ_HITHINK_API_KEY", "HITHINK_API_KEY"], "config_paths": [("hithink", "api_key")],
    },
    "akshare": {
        "label": "AKShare", "kind": "公共来源", "permissions": ["行情/资讯/交易日历（仅公开接口）"],
        "env": [], "config_paths": [], "requires_credential": False,
    },
    "eastmoney": {
        "label": "东方财富", "kind": "公共来源", "permissions": ["行情快照/人气榜/资讯"],
        "env": [], "config_paths": [], "requires_credential": False,
    },
    "tencent": {
        "label": "腾讯财经", "kind": "公共来源", "permissions": ["行情快照/指数"],
        "env": [], "config_paths": [], "requires_credential": False,
    },
    "ths": {
        "label": "同花顺金融数据", "kind": "外部数据接口", "permissions": ["全 A 快照/财务/资金/题材/龙虎榜"],
        "env": ["XJ_THS_API_KEY", "THS_API_KEY"], "config_paths": [("ths", "api_key")],
    },
    "opend": {
        "label": "服务托管 OpenD", "kind": "服务端共享只读", "permissions": ["基本面/板块/资金分布（无交易权限）"],
        "env": ["XJ_OPEND_TOKEN"], "config_paths": [],
    },
    "tickflow": {
        "label": "TickFlow", "kind": "外部接口", "permissions": ["行情快照/历史K/分钟"],
        "env": ["XJ_TICKFLOW_API_KEY", "TICKFLOW_API_KEY"], "config_paths": [("tickflow", "api_key")],
    },
    "zzshare": {
        "label": "自在量化 zzshare", "kind": "外部接口", "permissions": ["历史日线/分钟/涨跌分布"],
        "env": ["XJ_ZZSHARE_TOKEN", "ZZSHARE_TOKEN"], "config_paths": [("zzshare", "token")],
    },
}


def _now() -> str:
    try:
        from core.paper_trading.store import now_bj
        return now_bj().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _get_paths(obj: Any, path: tuple) -> Any:
    cur = obj
    for k in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _configured(source: str, cfg: Dict[str, Any]) -> bool:
    import os
    spec = SOURCES.get(source, {})
    if spec.get("requires_credential", True) is False:
        return True
    if any(str(os.environ.get(k) or "").strip() for k in spec.get("env", [])):
        return True
    return any(str(_get_paths(cfg, p) or "").strip() for p in spec.get("config_paths", []))


def load_health(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else HEALTH_PATH
    try:
        if target.exists():
            data = json.loads(target.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def save_health(data: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else HEALTH_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(target)
    return data


def record_source_result(source: str, *, ok: bool, status: str = "", error: str = "",
                         latency_ms: Optional[float] = None,
                         coverage_ratio: Optional[float] = None,
                         missing_reason: str = "", path: Optional[Path] = None) -> Dict[str, Any]:
    """记录一次探测/同步结果。status 可由调用方给 degraded/unavailable 等。"""
    data = load_health(path)
    records = data.setdefault("sources", {})
    now = _now()
    rec = records.setdefault(source, {})
    rec["last_checked_at"] = now
    rec["ok"] = bool(ok)
    rec["status"] = status or ("ok" if ok else "unavailable")
    if ok:
        rec["last_success_at"] = now
        rec["last_error"] = ""
    else:
        rec["last_error"] = str(error or "")[:240]
    if latency_ms is not None:
        rec["latency_ms"] = round(float(latency_ms), 2)
    if coverage_ratio is not None:
        rec["coverage_ratio"] = max(0.0, min(1.0, float(coverage_ratio)))
    if missing_reason:
        rec["missing_reason"] = str(missing_reason)[:240]
    data["schema"] = "data_source_health.v1"
    data["updated_at"] = now
    save_health(data, path)
    return data


def get_source_health(*, config_path: Optional[Path] = None,
                      health_path: Optional[Path] = None) -> Dict[str, Any]:
    cfg_path = Path(config_path) if config_path else CONFIG_PATH
    try:
        # 只用于 JMES 式读配置；绝不输出密钥内容
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    except Exception:
        cfg = {}
    cfg = cfg if isinstance(cfg, dict) else {}
    persisted = load_health(health_path).get("sources", {}) or {}
    out = {}
    for sid, spec in SOURCES.items():
        rec = dict(persisted.get(sid) or {})
        configured = _configured(sid, cfg)
        status = rec.get("status") or ("configured_unchecked" if configured else "not_configured")
        if not configured and status in ("ok", "configured_unchecked"):
            status = "not_configured"
        out[sid] = {
            "source": sid, "label": spec["label"], "kind": spec["kind"],
            "permissions": spec["permissions"], "read_only": True,
            "requires_credential": spec.get("requires_credential", True),
            "configured": configured, "status": status,
            "ok": rec.get("ok") if "ok" in rec else None,
            "is_degraded": status in ("degraded", "stale", "fallback"),
            "last_checked_at": rec.get("last_checked_at", ""),
            "last_success_at": rec.get("last_success_at", ""),
            "last_error": rec.get("last_error", ""),
            "latency_ms": rec.get("latency_ms"),
            "coverage_ratio": rec.get("coverage_ratio"),
            "missing_reason": rec.get("missing_reason", ""),
        }
    return {"schema": "data_source_health.v1", "generated_at": _now(), "sources": out}


def test_connection(source: str, probe: Optional[Callable[[], Any]] = None,
                    *, health_path: Optional[Path] = None) -> Dict[str, Any]:
    """执行受控连接测试：没有 probe 时不假装联网成功，仅返回配置状态。"""
    if source not in SOURCES:
        return {"source": source, "ok": False, "status": "unknown_source"}
    if probe is None:
        snap = get_source_health(health_path=health_path)["sources"][source]
        return {"source": source, "ok": False, "status": "no_probe",
                "configured": snap["configured"], "permissions": snap["permissions"],
                "message": "未配置受控探测器，未发起网络请求（避免隐式扣费/泄露密钥）"}
    import time
    t0 = time.monotonic()
    try:
        v = probe()
        ms = (time.monotonic() - t0) * 1000.0
        record_source_result(source, ok=True, status="ok", latency_ms=ms, path=health_path)
        return {"source": source, "ok": True, "status": "ok", "latency_ms": round(ms, 2),
                "value": v if isinstance(v, (bool, int, float, str, list, dict)) else "ok"}
    except Exception as e:
        ms = (time.monotonic() - t0) * 1000.0
        record_source_result(source, ok=False, status="unavailable", error=f"{type(e).__name__}: {e}",
                             latency_ms=ms, path=health_path)
        return {"source": source, "ok": False, "status": "unavailable",
                "error": f"{type(e).__name__}: {e}", "latency_ms": round(ms, 2)}


def format_health_report(payload: Optional[Dict[str, Any]] = None) -> str:
    payload = payload or get_source_health()
    lines = ["## 数据源健康状态", "", "| 数据源 | 凭据 | 状态 | 最后成功 | 覆盖率 | 权限 |",
             "|---|---|---|---|---:|---|"]
    for sid, r in payload.get("sources", {}).items():
        cov = "—" if r.get("coverage_ratio") is None else f"{float(r['coverage_ratio']) * 100:.1f}%"
        lines.append(f"| {r['label']} | {'已配置' if r['configured'] else '未配置'} | {r['status']} | "
                     f"{r.get('last_success_at') or '—'} | {cov} | {'; '.join(r['permissions'])} |")
    lines.append("\n> 只显示配置状态和脱敏元信息，不输出 Token/API Key 明文。")
    return "\n".join(lines)
