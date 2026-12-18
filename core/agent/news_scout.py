# -*- coding: utf-8 -*-
"""core.agent.news_scout — A1 情报侦察（新闻/公告管道）

职责（ADR-20/22）：
- 抓取：东方财富快讯 + 新浪财经滚动（均为公开 JSON，短超时；任何失败都只记错误，不抛出）
- 去重：标题归一化哈希（跨来源、跨轮次），news.duckdb 内唯一约束 + INSERT OR IGNORE
- 实体对齐：dim_security 名称（≥3 字）与 6 位代码正则 → news_links（method/confidence 可审计）
- 影响分级：关键词规则（重大/一般/噪音）+ 分数 + 理由
- 公告日历：法定披露窗口推导（财报）+ 指数调仓静态日；解禁/除权明确披露为"数据源缺失"
- 覆盖度量：每次运行写 news_run_summary.jsonl（抓取数/去重率/链接数/候选覆盖率）

红线：只写独立 news.duckdb（data/runtime/agent/news.duckdb），绝不碰主库与快照库写入路径。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import duckdb

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
NEWS_DB = os.path.join(AGENT_DIR, "news.duckdb")
RUN_SUMMARY = os.path.join(AGENT_DIR, "news_run_summary.jsonl")
SNAPSHOT_DB = os.path.join(_ROOT, "live_panel", "cache", "live.duckdb")

FETCH_TIMEOUT_S = 6.0

_STOP_NAMES = {"中国", "银行", "证券", "保险", "集团", "股份", "科技", "控股", "发展", "实业"}
_CODE_RE = re.compile(r"[0368]\d{5}")

_IMPACT_MAJOR = ("立案", "退市", "ST", "退", "重组", "收购", "并购", "中标", "业绩预告",
                 "预增", "预亏", "扭亏", "增亏", "减持", "增持", "回购", "分红", "解禁",
                 "违规", "处罚", "爆雷", "违约", "停产", "停牌", "复牌", "终止上市")
_IMPACT_MINOR = ("涨", "跌", "涨停", "跌停", "板块", "轮动", "资金", "北向", "融资", "融券",
                 "调研", "会议", "政策", "补贴", "涨价", "降价", "签约", "合作", "订单",
                 "中标", "投产", "扩产")


def _now() -> datetime:
    return datetime.now(BJ_TZ)


# ---------------------------------------------------------------------------
# 抓取（公开源，短超时，失败降级）
# ---------------------------------------------------------------------------
def _http_json(url: str) -> list[dict]:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) xiaojie-agent/1.0",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_S) as resp:
        return [{"raw": resp.read().decode("utf-8", "ignore")}]


def _fetch_eastmoney() -> list[dict]:
    """东方财富 7x24 快讯。"""
    url = ("https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
           "?client=web&biz=web_724&fastColumn=102&sortEnd=&pageSize=50")
    raw = _http_json(url)[0]["raw"]
    data = json.loads(raw)
    items = (((data or {}).get("data") or {}).get("fastNewsList")) or []
    out = []
    for it in items:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        out.append({
            "source": "eastmoney_724",
            "title": title,
            "content": str(it.get("summary") or "")[:400],
            "url": str(it.get("url") or ""),
            "published_at": str(it.get("showTime") or _now().strftime("%Y-%m-%d %H:%M:%S")),
        })
    return out


def _fetch_sina() -> list[dict]:
    """新浪财经滚动新闻。"""
    url = ("https://feed.mix.sina.com.cn/api/roll/get"
           "?pageid=153&lid=2516&k=&num=50&page=1")
    raw = _http_json(url)[0]["raw"]
    data = json.loads(raw)
    items = (((data or {}).get("result") or {}).get("data")) or []
    out = []
    for it in items:
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        ctime = it.get("ctime")
        try:
            pub = (datetime.fromtimestamp(int(ctime), BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
                   if ctime else _now().strftime("%Y-%m-%d %H:%M:%S"))
        except (ValueError, OSError, OverflowError):
            pub = _now().strftime("%Y-%m-%d %H:%M:%S")
        out.append({
            "source": "sina_roll",
            "title": title,
            "content": str(it.get("intro") or "")[:400],
            "url": str(it.get("url") or ""),
            "published_at": pub,
        })
    return out


def _fetch_authoritative() -> list[dict]:
    """权威公告源适配器：若配置环境变量 XJ_ANNOUNCE_URL（返回 JSON 列表或 {items|data|announcements:[...]}）则抓取；
    未配置时返回空（不影响其它源）。来源标记为 announcement（源评分 A，权威公告）。"""
    url = str(os.environ.get("XJ_ANNOUNCE_URL", "")).strip()
    if not url:
        return []
    raw = _http_json(url)[0]["raw"]
    data = json.loads(raw)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get("items") or data.get("data") or data.get("announcements") or []
    else:
        items = []
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        out.append({
            "source": str(it.get("source") or "announcement"),
            "title": title,
            "content": str(it.get("content") or it.get("summary") or "")[:400],
            "url": str(it.get("url") or ""),
            "published_at": str(it.get("published_at") or it.get("date") or it.get("time")
                                or _now().strftime("%Y-%m-%d %H:%M:%S")),
        })
    return out


def fetch_all() -> tuple[list[dict], dict]:
    """返回 (items, source_status)。单源失败不影响其它源。"""
    items: list[dict] = []
    status: dict[str, str] = {}
    for name, fn in (("eastmoney_724", _fetch_eastmoney), ("sina_roll", _fetch_sina),
                     ("announcement", _fetch_authoritative)):
        t0 = time.time()
        try:
            got = fn()
            status[name] = f"ok:{len(got)}:{round(time.time()-t0,1)}s"
            items.extend(got)
        except Exception as exc:
            status[name] = f"fail:{type(exc).__name__}:{str(exc)[:60]}"
    return items, status


# ---------------------------------------------------------------------------
# 工具：标题归一化 / 实体映射
# ---------------------------------------------------------------------------
def _norm_title(t: str) -> str:
    s = re.sub(r"[【】\[\]（）()：:，,。.！!？?　\s]", "", str(t or ""))
    return s[:120]


def _title_hash(t: str) -> str:
    return hashlib.sha1(_norm_title(t).encode("utf-8")).hexdigest()[:16]


_name_map_cache: dict | None = None


def _name_map() -> dict[str, str]:
    """symbol → 名称（来自快照库 dim_security；失败返回空映射，读缓存）。"""
    global _name_map_cache
    if _name_map_cache is not None:
        return _name_map_cache
    out: dict[str, str] = {}
    if os.path.exists(SNAPSHOT_DB):
        try:
            con = duckdb.connect(SNAPSHOT_DB, read_only=True)
            try:
                rows = con.execute(
                    "select symbol, name from dim_security where name is not null").fetchall()
                for sym, nm in rows:
                    nm = str(nm or "").strip()
                    if len(nm) >= 3 and nm not in _STOP_NAMES:
                        out[nm] = str(sym)
            finally:
                con.close()
        except Exception:
            time.sleep(1.0)
            try:
                con = duckdb.connect(SNAPSHOT_DB, read_only=True)
                try:
                    rows = con.execute(
                        "select symbol, name from dim_security where name is not null").fetchall()
                    for sym, nm in rows:
                        nm = str(nm or "").strip()
                        if len(nm) >= 3 and nm not in _STOP_NAMES:
                            out[nm] = str(sym)
                finally:
                    con.close()
            except Exception:
                out = {}
    _name_map_cache = out
    return out


def _entity_links(title: str, nmap: dict[str, str]) -> list[dict]:
    """标题 → [(code, method, confidence)]。代码显式命中优先，名称子串次之。"""
    links: list[dict] = []
    codes = set(_CODE_RE.findall(str(title or "")))
    for c in codes:
        links.append({"code": c, "method": "code_explicit", "confidence": 0.95})
    for nm, code in nmap.items():
        if nm in title and code not in {l["code"] for l in links}:
            links.append({"code": code, "method": "name_match", "confidence": 0.8})
    return links[:5]


def _impact(title: str, content: str) -> dict:
    """影响分级 + 事件类型/方向/强度：委托事件本体（规则先行、可解释可测）。"""
    from core.agent import event_ontology

    return event_ontology.classify(title, content)


# ---------------------------------------------------------------------------
# news.duckdb 写入
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS news_raw(
  news_id VARCHAR, source VARCHAR, title VARCHAR, content VARCHAR, url VARCHAR,
  published_at VARCHAR, title_hash VARCHAR, fetched_at VARCHAR,
  first_seen_at VARCHAR, source_grade VARCHAR
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_news_raw_hash ON news_raw(title_hash);
CREATE TABLE IF NOT EXISTS news_links(
  news_id VARCHAR, ts_code VARCHAR, code VARCHAR, method VARCHAR, confidence DOUBLE
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_news_links ON news_links(news_id, ts_code);
CREATE TABLE IF NOT EXISTS news_events(
  news_id VARCHAR, ts_code VARCHAR, code VARCHAR, title VARCHAR, published_at VARCHAR,
  impact VARCHAR, impact_score INTEGER, reasons VARCHAR, url VARCHAR,
  first_seen_at VARCHAR, fetched_at VARCHAR, source_grade VARCHAR,
  event_type VARCHAR, direction VARCHAR, strength INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_news_events ON news_events(news_id, ts_code);
CREATE TABLE IF NOT EXISTS ann_calendar(
  ts_code VARCHAR, code VARCHAR, event_type VARCHAR, event_date VARCHAR,
  source VARCHAR, note VARCHAR, updated_at VARCHAR
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ann_cal ON ann_calendar(ts_code, event_type, event_date);
"""


def _ensure_news_columns(con) -> None:
    """幂等补列：已有 news.duckdb 缺新列时 ALTER ADD（失败即跳过，不阻断）。"""
    want = {
        "news_raw": [("first_seen_at", "VARCHAR"), ("source_grade", "VARCHAR")],
        "news_events": [("first_seen_at", "VARCHAR"), ("fetched_at", "VARCHAR"),
                        ("source_grade", "VARCHAR"), ("event_type", "VARCHAR"),
                        ("direction", "VARCHAR"), ("strength", "INTEGER")],
    }
    for tbl, cols in want.items():
        try:
            have = {str(r[1]) for r in con.execute(f"PRAGMA table_info('{tbl}')").fetchall()}
        except Exception:
            continue
        for name, typ in cols:
            if name in have:
                continue
            try:
                con.execute(f'ALTER TABLE "{tbl}" ADD COLUMN "{name}" {typ}')
            except Exception:
                pass


def _connect_rw():
    os.makedirs(AGENT_DIR, exist_ok=True)
    con = duckdb.connect(NEWS_DB)
    for stmt in _SCHEMA.strip().split(";"):
        stmt = stmt.strip()
        if stmt:
            con.execute(stmt)
    _ensure_news_columns(con)
    return con


def ingest(items: list[dict], source_status: dict) -> dict:
    """抓取结果入库。返回运行摘要（去重率、链接数等）。"""
    from core.agent import event_ontology

    now = _now()
    fetched_at = now.strftime("%Y-%m-%d %H:%M:%S")
    fetched = len(items)
    inserted = 0
    links_n = 0
    events_n = 0
    nmap = _name_map()
    con = _connect_rw()
    try:
        for it in items:
            th = _title_hash(it["title"])
            news_id = th
            existed = con.execute(
                "select count(*) from news_raw where title_hash = ?", [th]).fetchone()[0]
            grade = event_ontology.source_grade(it.get("source", ""))
            con.execute(
                "insert or ignore into news_raw "
                "(news_id, source, title, content, url, published_at, title_hash, fetched_at, "
                " first_seen_at, source_grade) values (?,?,?,?,?,?,?,?,?,?)",
                [news_id, it["source"], it["title"], it.get("content", ""),
                 it.get("url", ""), it.get("published_at", ""), th,
                 fetched_at, fetched_at, grade])
            if existed:
                continue
            inserted += 1
            imp = _impact(it["title"], it.get("content", ""))
            for link in _entity_links(it["title"], nmap):
                ts = link["code"] + (".SH" if link["code"].startswith(("6", "9"))
                                     else ".SZ" if link["code"].startswith(("0", "3"))
                                     else ".BJ")
                con.execute("insert or ignore into news_links values (?,?,?,?,?)",
                            [news_id, ts, link["code"], link["method"], link["confidence"]])
                con.execute(
                    "insert or ignore into news_events "
                    "(news_id, ts_code, code, title, published_at, impact, impact_score, reasons, url, "
                    " first_seen_at, fetched_at, source_grade, event_type, direction, strength) "
                    "values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [news_id, ts, link["code"], it["title"], it.get("published_at", ""),
                     imp["impact"], imp["impact_score"], imp["reasons"], it.get("url", ""),
                     fetched_at, fetched_at, grade, imp.get("event_type", ""),
                     imp.get("direction", "neutral"), int(imp.get("strength", 0) or 0)])
                links_n += 1
                events_n += 1
        con.close()
    except Exception as exc:
        try:
            con.close()
        except Exception:
            pass
        raise RuntimeError(f"news ingest failed: {exc}")

    dedup_rate = round(1.0 - (inserted / fetched), 4) if fetched else None
    summary = {
        "ts": now.strftime("%Y-%m-%d %H:%M:%S"),
        "source_status": source_status,
        "fetched": fetched, "inserted": inserted,
        "dedup_rate": dedup_rate, "links": links_n, "events": events_n,
    }
    try:
        with open(RUN_SUMMARY, "a", encoding="utf-8") as f:
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return summary


# ---------------------------------------------------------------------------
# 公告日历（法定披露窗口 + 指数调仓；解禁/除权披露缺失）
# ---------------------------------------------------------------------------
_STAT_DEADLINES = {
    "Q3": ("09-30", "10-31"), "H1": ("06-30", "08-31"),
    "Q1": ("03-31", "04-30"), "annual": ("12-31", "04-30"),
}


def refresh_calendar(codes: list[str]) -> int:
    """为给定代码推导下一次财报披露窗口；写 ann_calendar。返回写入行数。"""
    now = _now()
    written = 0
    if not codes or not os.path.exists(SNAPSHOT_DB):
        return 0
    con_snap = None
    try:
        con_snap = duckdb.connect(SNAPSHOT_DB, read_only=True)
    except Exception:
        return 0
    rows: list[tuple] = []
    try:
        for code in codes[:200]:
            ts = code + (".SH" if code.startswith(("6", "9"))
                         else ".SZ" if code.startswith(("0", "3")) else ".BJ")
            try:
                last = con_snap.execute("""
                    select report_period, ann_date from fact_financial_reports
                    where ts_code = ? order by ann_date desc limit 1
                """, [ts]).fetchall()
            except Exception:
                continue
            if not last:
                continue
            period = str(last[0][0])
            m = re.search(r"(\d{4})", period)
            year = int(m.group(1)) if m else now.year
            kind = ("Q1" if "03" in period else "H1" if "06" in period
                    else "Q3" if "09" in period else "annual")
            for nxt in (year, year + 1):
                rep_end, deadline = _STAT_DEADLINES[kind]
                ev_date = f"{nxt}-{deadline}"
                if ev_date > now.strftime("%Y-%m-%d"):
                    rows.append((ts, code, f"财报披露({kind})", ev_date,
                                 "derived-statutory",
                                 f"报告期截止 {nxt}-{rep_end}，法定披露截至 {ev_date}"))
                    break
    finally:
        try:
            con_snap.close()
        except Exception:
            pass
    if not rows:
        return 0
    con = _connect_rw()
    try:
        for r in rows:
            con.execute(
                "insert or replace into ann_calendar values (?,?,?,?,?,?,?)",
                (*r, now.strftime("%Y-%m-%d %H:%M:%S")))
            written += 1
        con.close()
    except Exception:
        try:
            con.close()
        except Exception:
            pass
    return written


def candidate_codes() -> list[str]:
    """候选票 = 当前持仓 ∪ 最新 P5 名单（用于覆盖率与日历）。"""
    codes: set[str] = set()
    if os.path.exists(SNAPSHOT_DB):
        try:
            con = duckdb.connect(SNAPSHOT_DB, read_only=True)
            try:
                for (c,) in con.execute("select code from paper_position").fetchall():
                    if c:
                        codes.add(str(c))
            finally:
                con.close()
        except Exception:
            pass
    try:
        p5 = json.loads(open(os.path.join(_ROOT, "data", "runtime", "state",
                                          "p5_last_session.json"), encoding="utf-8").read())
        for it in (p5.get("items") or []):
            c = str(it.get("代码") or "").strip()
            if c:
                codes.add(c)
    except Exception:
        pass
    return sorted(codes)


def coverage_report(days: int = 5) -> dict:
    """候选票新闻覆盖率（过去 days 天内有任一 news_events 的候选占比）。"""
    codes = candidate_codes()
    if not codes or not os.path.exists(NEWS_DB):
        return {"candidates": len(codes), "covered": 0, "coverage": None}
    since = (_now() - timedelta(days=days)).strftime("%Y-%m-%d")
    con = None
    try:
        con = duckdb.connect(NEWS_DB, read_only=True)
        covered = 0
        for c in codes:
            n = con.execute(
                "select count(*) from news_events where code = ? and published_at >= ?",
                [c, since]).fetchone()[0]
            if n:
                covered += 1
        return {"candidates": len(codes), "covered": covered,
                "coverage": round(covered / len(codes), 3)}
    except Exception:
        return {"candidates": len(codes), "covered": 0, "coverage": None}
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def digest_md(codes: list[str] | None = None, limit: int = 12) -> str:
    """生成新闻简报 markdown（持仓/候选人相关优先）。"""
    codes = codes or candidate_codes()
    since = (_now() - timedelta(days=2)).strftime("%Y-%m-%d")
    lines = [f"# A1 情报简报（{_now().strftime('%Y-%m-%d %H:%M')}）", "",
             "> 仅研究参考，非交易指令。重大=关键词规则分级。", ""]
    if not os.path.exists(NEWS_DB):
        lines.append("（news.duckdb 尚未建立：先运行 news_poll）")
        return "\n".join(lines)
    con = None
    try:
        con = duckdb.connect(NEWS_DB, read_only=True)
        hits = []
        if codes:
            for c in codes[:60]:
                rows = con.execute("""
                    select ts_code, code, title, published_at, impact, url from news_events
                    where code = ? and published_at >= ?
                    order by impact_score desc, published_at desc limit 3
                """, [c, since]).fetchall()
                hits.extend(rows)
        general = con.execute("""
            select ts_code, code, title, published_at, impact, url from news_events
            where impact = '重大' and published_at >= ?
            order by impact_score desc, published_at desc limit ?
        """, [since, limit]).fetchall()
        seen = set()
        lines.append("## 候选/持仓相关")
        for r in sorted(hits, key=lambda x: x[3], reverse=True)[:limit]:
            if r[2] in seen:
                continue
            seen.add(r[2])
            lines.append(f"- [{r[4]}] {r[3][:16]} {r[2]}（{r[1]}）")
        if not hits:
            lines.append("- 近 2 日无候选相关新闻命中")
        lines.append("")
        lines.append("## 全市场重大（规则分级）")
        for r in general:
            if r[2] in seen:
                continue
            seen.add(r[2])
            lines.append(f"- {r[3][:16]} {r[2]}")
        if not general:
            lines.append("- 无")
        cal = con.execute("""
            select code, event_type, event_date from ann_calendar
            where event_date >= ? order by event_date limit 15
        """, [_now().strftime("%Y-%m-%d")]).fetchall()
        lines.append("")
        lines.append("## 公告日历（法定披露窗口；解禁/除权数据源缺失，未含）")
        for c in cal:
            lines.append(f"- {c[2]} {c[0]} {c[1]}")
        if not cal:
            lines.append("- 暂无")
    except Exception as exc:
        lines.append(f"（查询失败：{exc}）")
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return "\n".join(lines)


def poll_once() -> dict:
    """一轮抓取-入库-日历刷新-覆盖度量。"""
    items, status = fetch_all()
    summary = ingest(items, status) if items else {"fetched": 0, "source_status": status}
    written = refresh_calendar(candidate_codes())
    cov = coverage_report()
    summary["calendar_rows"] = written
    summary["coverage"] = cov
    # 覆盖与去重率入 run summary 尾部（再写一行只含度量，便于验收解析）
    try:
        with open(RUN_SUMMARY, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": summary.get("ts"), "metrics_only": True,
                                "dedup_rate": summary.get("dedup_rate"),
                                "coverage": cov, "calendar_rows": written},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass
    return summary
