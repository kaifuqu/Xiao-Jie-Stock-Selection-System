"""数据契约（Data Contract）：数据源不达标就自动降级 + 披露，绝不「用它自证」。

借鉴 xiaozhu-quant-core 的 data_contract 思路，按小杰数据源落地：
- news: news.duckdb（news_raw / news_events 行数、最新 fetched_at 的新鲜度）+ news_run_summary.jsonl（去重率/覆盖率/源状态）；
- financials: fact_financial_reports（有记录、ann_date 有值）；
- industry: dim_security（industry 非空覆盖率）；
- heat: 任意含 heat_score / snapshot_time 列的表（当前 HiThink 热榜脏 → 不达标则「未采用」）。

约定：任一 required 源失败或「无法验证」→ passed=False（fail-closed）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

BJ_TZ = timezone(timedelta(hours=8))
DEFAULT_NEWS_DB = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "runtime", "agent", "news.duckdb",
)
DEFAULT_NEWS_SUMMARY = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "runtime", "agent", "news_run_summary.jsonl",
)


def _open_ro(path: Optional[str]):
    if not path or not os.path.exists(path):
        return None
    try:
        import duckdb

        return duckdb.connect(path, read_only=True)
    except Exception:
        return None


def _tables_and_cols(con) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    try:
        for t, c in con.execute(
            "select table_name, column_name from information_schema.columns"
        ).fetchall():
            out.setdefault(str(t), []).append(str(c))
    except Exception:
        pass
    return out


def _parse_ts(s: Any) -> Optional[datetime]:
    txt = str(s or "").strip()
    if not txt:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            if fmt == "%Y-%m-%d":
                return datetime.strptime(txt[:10], fmt).replace(tzinfo=BJ_TZ)
            return datetime.strptime(txt[:19], fmt).replace(tzinfo=BJ_TZ)
        except ValueError:
            continue
    return None


def _latest_summary(path: Optional[str]) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    last: Dict[str, Any] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        if obj.get("metrics_only"):
                            last.setdefault("metrics_only", obj)
                            for k in ("dedup_rate", "coverage", "calendar_rows"):
                                if obj.get(k) is not None:
                                    last[k] = obj.get(k)
                        else:
                            last.update(obj)
                except ValueError:
                    continue
    except OSError:
        return {}
    return last


def check_news(news_db: Optional[str] = None, run_summary: Optional[str] = None, *,
               max_stale_hours: float = 24.0, min_dedupe_rate: float = 0.9,
               min_events: int = 1, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(BJ_TZ)
    news_db = news_db or DEFAULT_NEWS_DB
    run_summary = run_summary or DEFAULT_NEWS_SUMMARY
    issues: List[str] = []
    warnings: List[str] = []
    metrics: Dict[str, Any] = {"news_db": news_db}
    con = _open_ro(news_db)
    if con is None:
        return {"passed": False, "issues": [f"news.duckdb 未建立/不可读: {news_db}"], "warnings": warnings, "metrics": metrics}
    try:
        tables = _tables_and_cols(con)
        for need in ("news_raw", "news_events"):
            if need not in tables:
                issues.append(f"news.duckdb 缺表: {need}")
        if not ("first_seen_at" in tables.get("news_raw", []) or "first_seen_at" in tables.get("news_events", [])):
            warnings.append("news 无 first_seen_at，无法保证 point-in-time（历史切片可能含回填泄漏）")
        if "news_raw" in tables:
            n_raw = int(con.execute("select count(*) from news_raw").fetchone()[0])
            metrics["news_raw"] = n_raw
        if "news_events" in tables:
            n_ev = int(con.execute("select count(*) from news_events").fetchone()[0])
            metrics["news_events"] = n_ev
            metrics["news_events_distinct_codes"] = int(
                con.execute("select count(distinct code) from news_events").fetchone()[0]
            )
            if n_ev < int(min_events):
                issues.append(f"news_events 行数 {n_ev} < {min_events}")
            ts_col = None
            for c in ("fetched_at", "first_seen_at", "published_at"):
                if c in tables.get("news_events", []) or c in tables.get("news_raw", []):
                    ts_col = c
                    break
            if ts_col and "news_raw" in tables:
                row = con.execute(f"select max({ts_col}) from news_raw").fetchone()
            elif ts_col:
                row = con.execute(f"select max({ts_col}) from news_events").fetchone()
            else:
                row = [None]
            last_ts = _parse_ts(row[0]) if row and row[0] else None
            metrics["latest_ts"] = str(row[0]) if row and row[0] else None
            if last_ts is None:
                issues.append("news 无可用时间戳（fetched_at/first_seen_at/published_at）")
            else:
                age_h = (now - last_ts).total_seconds() / 3600.0
                metrics["age_hours"] = round(age_h, 2)
                if age_h > float(max_stale_hours):
                    issues.append(f"news 陈旧：最新时间 {row[0]} 距今 {age_h:.1f}h > {max_stale_hours}h")
    except Exception as e:  # noqa: BLE001
        issues.append(f"news 契约检查异常: {e}")
    finally:
        try:
            con.close()
        except Exception:
            pass

    summ = _latest_summary(run_summary)
    if summ:
        dr = summ.get("dedup_rate")
        if dr is not None:
            metrics["dedupe_rate"] = dr
            try:
                if float(dr) < float(min_dedupe_rate):
                    issues.append(f"去重率 {dr} < {min_dedupe_rate}")
            except (TypeError, ValueError):
                pass
        if summ.get("coverage") is not None:
            metrics["coverage"] = summ.get("coverage")
        if summ.get("source_status") is not None:
            metrics["source_status"] = summ.get("source_status")
    else:
        issues.append("缺少 news_run_summary.jsonl（无法核验去重率/覆盖率）")

    return {"passed": not issues, "issues": issues, "warnings": warnings, "metrics": metrics}


def check_financials(snapshot_db: Optional[str] = None) -> Dict[str, Any]:
    issues: List[str] = []
    warnings: List[str] = []
    metrics: Dict[str, Any] = {}
    con = _open_ro(snapshot_db)
    if con is None:
        return {"passed": False, "issues": [f"快照库不可读: {snapshot_db}"], "warnings": warnings, "metrics": metrics}
    try:
        tables = _tables_and_cols(con)
        if "fact_financial_reports" not in tables:
            issues.append("快照库缺表 fact_financial_reports")
        else:
            n = int(con.execute("select count(*) from fact_financial_reports").fetchone()[0])
            metrics["financial_rows"] = n
            if n <= 0:
                issues.append("fact_financial_reports 为空")
            if "ann_date" in tables["fact_financial_reports"]:
                row = con.execute("select max(ann_date) from fact_financial_reports").fetchone()
                metrics["latest_ann_date"] = str(row[0]) if row and row[0] else None
    except Exception as e:  # noqa: BLE001
        issues.append(f"financials 契约检查异常: {e}")
    finally:
        try:
            con.close()
        except Exception:
            pass
    return {"passed": not issues, "issues": issues, "warnings": warnings, "metrics": metrics}


def check_industry(snapshot_db: Optional[str] = None) -> Dict[str, Any]:
    issues: List[str] = []
    warnings: List[str] = []
    metrics: Dict[str, Any] = {}
    con = _open_ro(snapshot_db)
    if con is None:
        return {"passed": False, "issues": [f"快照库不可读: {snapshot_db}"], "warnings": warnings, "metrics": metrics, "checked": False}
    try:
        tables = _tables_and_cols(con)
        if "dim_security" not in tables or "industry" not in tables.get("dim_security", []):
            warnings.append("dim_security 无 industry 列（行业闸不可用，跳过）")
            return {"passed": True, "issues": [], "warnings": warnings, "metrics": metrics, "checked": False}
        row = con.execute(
            "select count(*), sum(case when industry is not null and trim(cast(industry as varchar)) <> '' then 1 else 0 end) "
            "from dim_security"
        ).fetchone()
        n = int(row[0] or 0)
        filled = int(row[1] or 0)
        ratio = (filled / n) if n else 0.0
        metrics.update({"industry_rows": n, "industry_filled": filled, "industry_coverage": round(ratio, 3)})
        if ratio < 0.5:
            issues.append(f"行业覆盖率 {ratio:.0%} < 50%")
        warnings.append(f"行业分类来自 dim_security（非历史时点 PIT，覆盖率 {ratio:.0%}），行业集中度存在前视风险")
    except Exception as e:  # noqa: BLE001
        issues.append(f"industry 契约检查异常: {e}")
    finally:
        try:
            con.close()
        except Exception:
            pass
    return {"passed": not issues, "issues": issues, "warnings": warnings, "metrics": metrics, "checked": True}


def check_heat(snapshot_db: Optional[str] = None) -> Dict[str, Any]:
    """热榜（HiThink）数据质量：若库里有含 heat_score/snapshot_time 的表，检查非空覆盖率。"""
    warnings: List[str] = []
    con = _open_ro(snapshot_db)
    if con is None:
        warnings.append("快照库不可读（热榜未核验，跳过）")
        return {"passed": True, "issues": [], "warnings": warnings, "metrics": {}, "checked": False}
    try:
        tables = _tables_and_cols(con)
        heat_tables = [t for t, cols in tables.items()
                       if ("heat_score" in cols or "snapshot_time" in cols)]
        if not heat_tables:
            warnings.append("未发现热榜表（跳过）")
            return {"passed": True, "issues": [], "warnings": warnings, "metrics": {}, "checked": False}
        out: Dict[str, Any] = {}
        issues: List[str] = []
        for t in heat_tables:
            cols = tables[t]
            n = int(con.execute(f'select count(*) from "{t}"').fetchone()[0] or 0)
            filled = 0
            if "heat_score" in cols:
                filled = int(con.execute(
                    f'select sum(case when heat_score is not null then 1 else 0 end) from "{t}"').fetchone()[0] or 0)
            ratio = (filled / n) if n else 0.0
            out[t] = {"rows": n, "heat_filled": filled, "ratio": round(ratio, 3)}
            if n and ratio < 0.5:
                issues.append(f"{t}: heat_score 非空率 {ratio:.0%} < 50%（热榜脏，不采用）")
        return {"passed": not issues, "issues": issues, "warnings": warnings, "metrics": out, "checked": True}
    except Exception as e:  # noqa: BLE001
        warnings.append(f"heat 契约检查异常: {e}")
        return {"passed": True, "issues": [], "warnings": warnings, "metrics": {}, "checked": False}
    finally:
        try:
            con.close()
        except Exception:
            pass


def compute_data_contract(snapshot_db: Optional[str] = None, news_db: Optional[str] = None,
                          run_summary: Optional[str] = None, *,
                          required: Tuple[str, ...] = ("news", "financials"),
                          max_stale_hours: float = 24.0, min_dedupe_rate: float = 0.9,
                          now: Optional[datetime] = None) -> Dict[str, Any]:
    """综合数据契约：返回 {passed, issues, checks}。required 里的源必须 passed；其它源仅报告。"""
    checks = {
        "news": check_news(news_db, run_summary, max_stale_hours=max_stale_hours,
                           min_dedupe_rate=min_dedupe_rate, now=now),
        "financials": check_financials(snapshot_db),
        "industry": check_industry(snapshot_db),
        "heat": check_heat(snapshot_db),
    }
    blocking: List[str] = []
    for name in required:
        c = checks.get(name) or {}
        if not c.get("passed", False):
            blocking.extend(c.get("issues") or [f"{name} 契约未通过"])
    notes: List[str] = []
    for name, c in checks.items():
        if name in required:
            continue
        for it in (c.get("issues") or []):
            notes.append(f"[{name}·非阻断] {it}")
    warnings: List[str] = []
    for name, c in checks.items():
        for w in (c.get("warnings") or []):
            warnings.append(f"[{name}] {w}")
    return {"passed": not blocking, "issues": blocking + notes, "warnings": warnings, "checks": checks}
