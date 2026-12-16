# -*- coding: utf-8 -*-
"""agent_worker.py — Agent 研究层调度器（ADR-20/22）

独立进程，做四类定时任务：
- news_poll      交易时段每 30 分钟一轮（08:30–15:30）+ 晚间 19:00
- morning_brief  08:50：新闻简报 + 当日 P5 名单逐票审查卡
- cards_p5       20:10：P5 名单生成后逐票审查卡
- daily_review   15:06：A3 日报复盘
- weekly_draft   周五 16:00：A3 周判卷材料草稿
- calendar_refresh 19:01：公告日历刷新

纪律：
- 单进程、不 import daemon 主链路、不写主库；
- 幂等键（日期+任务+槽位）存 data/runtime/agent/worker_state.json，重跑不重复；
- 每个任务异常隔离，任何失败只记录不抛出。

用法：
    python agent_worker.py --once              # 立即跑所有到期任务（测试用）
    python agent_worker.py --task news_poll    # 单任务
    python agent_worker.py                     # 常驻循环（每 20s 检查）
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))
_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _ROOT)

AGENT_DIR = os.path.join(_ROOT, "data", "runtime", "agent")
STATE_PATH = os.path.join(AGENT_DIR, "worker_state.json")
REPORTS_DIR = os.path.join(AGENT_DIR, "reports")

logger = logging.getLogger("agent_worker")


def _now() -> datetime:
    return datetime.now(BJ_TZ)


def _load_state() -> dict:
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"done": {}}


def _save_state(state: dict) -> None:
    os.makedirs(AGENT_DIR, exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def _mark_done(state: dict, key: str, result: dict) -> None:
    state.setdefault("done", {})[key] = {
        "ts": _now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(result.get("ok", True)),
    }
    # 只保留最近 800 条键，防无限增长
    done = state["done"]
    if len(done) > 800:
        for k in sorted(done)[:len(done) - 800]:
            done.pop(k, None)
    _save_state(state)


def _p5_codes() -> list[str]:
    try:
        p5 = json.loads(open(os.path.join(_ROOT, "data", "runtime", "state",
                                          "p5_last_session.json"), encoding="utf-8").read())
        codes = [str(it.get("代码") or "").strip() for it in (p5.get("items") or [])]
        return [c for c in codes if c][:15]
    except Exception:
        return []


def _p5_candidates() -> list[dict]:
    """把 p5_last_session.json 的条目映射成自思考 case 结构（code/name/score/pct_chg…）。

    名称形如「🐎 华新建材」（带 emoji 前缀）→ 去掉前缀；涨幅 "0.74%" → 0.74。
    """
    try:
        p5 = json.loads(open(os.path.join(_ROOT, "data", "runtime", "state",
                                          "p5_last_session.json"), encoding="utf-8").read())
    except Exception:
        return []
    out = []
    for it in (p5.get("items") or []):
        if not isinstance(it, dict):
            continue
        code = str(it.get("代码") or it.get("code") or "").strip()
        if not code:
            continue
        raw_name = str(it.get("名称") or it.get("name") or "").strip()
        name = re.sub(r"^[^\w\u4e00-\u9fff]+", "", raw_name).strip() or raw_name
        pct_raw = str(it.get("涨幅") or it.get("pct_chg") or "").replace("%", "").strip()
        try:
            pct = float(pct_raw)
        except ValueError:
            pct = 0.0
        try:
            score = float(it.get("综合分") or it.get("score") or 0)
        except (TypeError, ValueError):
            score = 0.0
        price_raw = str(it.get("现价") or it.get("price") or "").replace(",", "").strip()
        try:
            price = float(price_raw)
        except ValueError:
            price = None
        row = {"code": code, "name": name, "pool": "p5", "strategy": "p5盘后",
               "score": score, "pct_chg": pct}
        if price is not None:
            row["price"] = price
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# 任务实现
# ---------------------------------------------------------------------------
def task_news_poll() -> dict:
    from core.agent import news_scout
    summary = news_scout.poll_once()
    return {"ok": True, "summary": {k: summary.get(k) for k in
            ("fetched", "inserted", "dedup_rate", "links", "coverage")}}


def task_morning_brief() -> dict:
    from core.agent import news_scout, analyst, model_panel
    codes = _p5_codes()
    digest = news_scout.digest_md(codes)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"morning_brief_{_now().strftime('%Y%m%d')}.md")
    cards_n = 0
    card_paths = []
    for c in codes:
        try:
            card = analyst.analyze(c)
            if card.get("ok"):
                cards_n += 1
                card_paths.append(card.get("artifact"))
        except Exception:
            continue
    panel_digest = ""
    try:
        panel_digest = model_panel.panel_digest_md()
    except Exception:
        panel_digest = ""
    with open(path, "w", encoding="utf-8") as f:
        f.write(digest + "\n\n## 今日审查卡\n\n")
        if card_paths:
            for p in card_paths:
                f.write(f"- `{os.path.basename(p or '')}`\n")
        else:
            f.write("- （P5 名单为空或卡片生成失败）\n")
        if panel_digest:
            f.write("\n\n" + panel_digest)
        f.write("\n> 草稿 · 仅研究，非交易指令。\n")
    return {"ok": True, "path": path, "cards": cards_n}


def _attach_panel_to_cards(cards: list, codes: list) -> None:
    """把当日面板 advisory 附到审查卡（含重写卡 JSON），仅研究标注。"""
    try:
        from core.agent import model_panel
        d8 = _now().strftime("%Y%m%d")
        for item in cards:
            code = str(item.get("code") or "")
            adv = model_panel.advisory_line_for(code, d8)
            if not adv:
                continue
            item["panel_advisory"] = adv
            art = item.get("artifact")
            if art and os.path.exists(art):
                try:
                    with open(art, "r", encoding="utf-8") as f:
                        card = json.load(f)
                    card["panel_advisory"] = adv
                    with open(art, "w", encoding="utf-8") as f:
                        json.dump(card, f, ensure_ascii=False, indent=1, default=str)
                except Exception:
                    pass
    except Exception:
        pass


def task_cards_p5() -> dict:
    from core.agent import analyst
    codes = _p5_codes()
    cards = []
    for c in codes:
        try:
            card = analyst.analyze(c)
            if card.get("ok"):
                cards.append({"code": c, "label": (card.get("verdict") or {}).get("label"),
                              "artifact": card.get("artifact")})
        except Exception:
            continue
    _attach_panel_to_cards(cards, codes)
    return {"ok": True, "cards": cards}


def task_daily_review() -> dict:
    from core.agent import postmortem
    return postmortem.daily_review()


def task_weekly_draft() -> dict:
    from core.agent import postmortem
    return postmortem.weekly_draft()


def task_global_quotes() -> dict:
    """刷新外盘行情缓存（data/cache/global_board.json 由模块自带写盘逻辑）。

    timeout_total 放宽到 20s：worker 是后台任务，不需要秒回；8s 预算在多源 TLS
    握手时会误杀东财的日经/KOSPI 项（2026-12-15 实测）。
    """
    from data.global_market_quotes import fetch_global_board
    b = fetch_global_board(timeout_total=20.0)
    return {"ok": bool(b.get("ok")), "stale": bool(b.get("stale")),
            "failed": b.get("failed")}


def task_calendar_refresh() -> dict:
    from core.agent import news_scout
    n = news_scout.refresh_calendar(news_scout.candidate_codes())
    return {"ok": True, "rows": n}


def _self_think_regime():
    """尽力读当前市场环境，失败返回 {}（不让 regime 读库失败打断任务）。"""
    try:
        from core.agent import regime_policy
        return regime_policy.current_regime()
    except Exception:
        return {}


def task_self_think_morning() -> dict:
    """自思考晨会：regime + P5 候选 → 当日论点与计划（advisory，只写 agent 层）。"""
    from core.agent import self_think
    regime = _self_think_regime()
    cands = _p5_candidates()
    plan = self_think.run_morning(regime=regime, watch_candidates=cands)
    return {"ok": True, "regime": plan.get("regime"),
            "watchlist": len(plan.get("watchlist") or []),
            "date": plan.get("date")}


def task_self_think_decide() -> dict:
    """对 P5 候选逐只跑自思考闭环（regime→记忆→审议→风控→结构化决策台账）。

    LLM 默认关闭（确定性模板，零计费）；要启用 LLM 审议设环境变量 SELF_THINK_USE_LLM=1。
    """
    from core.agent import self_think
    use_llm = str(os.environ.get("SELF_THINK_USE_LLM", "")).strip().lower() in ("1", "true", "yes", "on")
    regime = _self_think_regime()
    cands = _p5_candidates()[:8]
    decisions = []
    for c in cands:
        try:
            res = self_think.decide(c, regime=regime, use_llm=use_llm)
            dec = res.get("decision") or {}
            decisions.append({"code": dec.get("code"), "action": dec.get("action"),
                              "confidence": dec.get("confidence"), "valid": bool(dec.get("_valid"))})
        except Exception:
            continue
    return {"ok": True, "n": len(decisions), "decisions": decisions}


def task_self_think_nightly() -> dict:
    """夜间：结果回流(T+1/T+3/T+5) + 回填案例记忆 + 晚间复盘 + 学习闭环（入库/回填/归因/提案/影子对比/漂移）。

    学习闭环默认开启（只出建议、不改生产配置）；设 SELF_THINK_LEARN_ENABLED=0 可关闭。
    """
    from core.agent import self_think
    res = self_think.nightly_cycle()
    refl = res.get("reflection") or {}
    learn = {}
    if str(os.environ.get("SELF_THINK_LEARN_ENABLED", "1")).strip().lower() not in ("0", "false", "off", "no"):
        try:
            from core.agent import learning
            learn = learning.run_nightly()
        except Exception as e:  # noqa: BLE001
            learn = {"error": f"{type(e).__name__}: {e}"}
    return {"ok": True, "new_evaluated": refl.get("new_evaluated"),
            "memory_added": refl.get("memory_added"),
            "report": refl.get("report_path"),
            "learning": {"promote": (learn.get("steps") or {}).get("shadow_compare", {}).get("promote"),
                         "n_proposals": (learn.get("steps") or {}).get("proposals", {}).get("n"),
                         "table": learn.get("table")}}


def _push_panel_digest_safe(d8: str = None) -> bool:
    """把当日面板共识摘要以 advisory 推送企微。受通知总闸/企微总控/演练旁路三重约束。"""
    try:
        from core.agent import model_panel
        md = model_panel.panel_digest_md(d8)
        from core.config_manager import get_notification_config
        ncfg = get_notification_config()
        if not ncfg.get("enabled"):
            return False
        url = str(ncfg.get("wechat_webhook_url") or "").strip()
        if not url:
            return False
        try:
            from core.master_control import is_wechat_push_master_enabled
            if not is_wechat_push_master_enabled():
                return False
        except Exception:
            pass
        try:
            from core.qa_switches import no_push
            if no_push():
                return False
        except Exception:
            pass
        from core.notification.gateway import get_wechat_gateway
        gw = get_wechat_gateway(url)
        gw.push_system_alert_async(md, f"panel_digest_{d8}", dedup_window_sec=43200)
        return True
    except Exception:
        return False


def task_self_think_panel() -> dict:
    """多模型共识面板：P5 候选逐只让 3 家顶尖模型表决，≥2 家判定"小仓位买入"才模拟买入。

    开关：config.yaml model_panel.enabled 或环境变量 MODEL_PANEL_ENABLED=1。
    每只在达 buy 时：①记纸面账本 ②写纸盘交接队列（daemon 侧消费进模拟盘长期跟踪）。
    结束评估命中率写入 observation（只给建议，不改权重）。
    """
    from core.agent import model_panel
    if not model_panel.is_enabled():
        return {"ok": True, "skipped": True, "reason": "面板未开启（config model_panel.enabled / MODEL_PANEL_ENABLED）"}
    cfg = model_panel._panel_config()
    d8 = _now().strftime("%Y%m%d")
    cap = int(cfg.get("max_candidates") or 5)
    cands = _p5_candidates()[:cap]
    res = model_panel.run_for_candidates(cands, date_str=d8, save_cache=True)
    results = (model_panel.load_results(d8) or {}).get("results") or {}
    queued = 0
    for case in cands:
        code = str(case.get("code") or "")
        rec = results.get(code) or {}
        if rec.get("decision") == "buy":
            if model_panel.enqueue_paper_buy(case, rec, d8=d8):
                queued += 1
    ev = model_panel.evaluate_panel_paper()
    obs = model_panel.record_observation(ev, d8)
    pushed = _push_panel_digest_safe(d8)
    return {"ok": True, "n": res.get("n"), "buy_count": res.get("buy_count"),
            "queued_for_paper": queued, "observation": obs, "pushed": pushed,
            "decisions": res.get("decisions")}


# ---------------------------------------------------------------------------
# 调度表
# ---------------------------------------------------------------------------
def _slot_key(task: str, now: datetime) -> str:
    """幂等键：日期 + 任务 + 槽位。"""
    if task == "news_poll":
        slot = f"{now.hour:02d}{'00' if now.minute < 30 else '30'}"
        return f"{now.strftime('%Y-%m-%d')}:{task}:{slot}"
    if task == "global_quotes":
        slot = f"{now.hour:02d}{now.minute // 5:02d}"
        return f"{now.strftime('%Y-%m-%d')}:{task}:{slot}"
    return f"{now.strftime('%Y-%m-%d')}:{task}"


def _due(task: str, now: datetime) -> bool:
    hm = now.hour * 60 + now.minute
    weekday = now.weekday()
    if task == "news_poll":
        in_day = 8 * 60 + 30 <= hm <= 15 * 60 + 30
        evening = 19 * 60 <= hm <= 19 * 60 + 29
        return weekday < 5 and (in_day or evening)
    if task == "morning_brief":
        return weekday < 5 and hm == 8 * 60 + 50
    if task == "cards_p5":
        return weekday < 5 and hm == 20 * 60 + 30
    if task == "daily_review":
        return weekday < 5 and hm == 15 * 60 + 6
    if task == "weekly_draft":
        return weekday == 4 and hm == 16 * 60
    if task == "calendar_refresh":
        return hm == 19 * 60 + 1
    if task == "global_quotes":
        # 盘中外盘方向参考：08:00–15:30 每 10 分钟一桶（幂等键负责去重）
        return weekday < 5 and 8 * 60 <= hm <= 15 * 60 + 30
    if task == "self_think_morning":
        return weekday < 5 and hm == 8 * 60 + 55
    if task == "self_think_decide":
        return weekday < 5 and hm == 8 * 60 + 58
    if task == "self_think_nightly":
        return weekday < 5 and hm == 21 * 60 + 5
    if task == "self_think_panel":
        return weekday < 5 and hm == 20 * 60 + 12
    return False


TASKS = {
    "news_poll": task_news_poll,
    "morning_brief": task_morning_brief,
    "cards_p5": task_cards_p5,
    "daily_review": task_daily_review,
    "weekly_draft": task_weekly_draft,
    "calendar_refresh": task_calendar_refresh,
    "global_quotes": task_global_quotes,
    "self_think_morning": task_self_think_morning,
    "self_think_decide": task_self_think_decide,
    "self_think_nightly": task_self_think_nightly,
    "self_think_panel": task_self_think_panel,
}


def run_task(task: str, force: bool = False) -> dict:
    state = _load_state()
    now = _now()
    key = _slot_key(task, now)
    if not force and key in state.get("done", {}):
        return {"ok": True, "skipped": True, "key": key}
    try:
        res = TASKS[task]()
    except Exception as exc:
        logger.exception("task %s failed", task)
        _mark_done(state, key, {"ok": False})
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "key": key}
    _mark_done(state, key, res)
    return {**res, "key": key}


def run_due() -> list[dict]:
    out = []
    now = _now()
    for task in TASKS:
        if _due(task, now):
            out.append({"task": task, **run_task(task)})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="立即跑所有到期任务")
    ap.add_argument("--task", default=None, choices=list(TASKS), help="单任务立即执行（忽略时刻）")
    ap.add_argument("--interval", type=int, default=20, help="循环检查间隔（秒）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    os.makedirs(AGENT_DIR, exist_ok=True)
    os.makedirs(REPORTS_DIR, exist_ok=True)

    if args.task:
        print(json.dumps(run_task(args.task, force=True), ensure_ascii=False, indent=1, default=str))
        return
    if args.once:
        now = _now()
        # --once：所有任务按其"最晚应跑时刻"直接强制跑一遍（测试用）
        results = []
        for task in TASKS:
            results.append({"task": task, **run_task(task, force=True)})
        print(json.dumps(results, ensure_ascii=False, indent=1, default=str))
        return

    logger.info("agent_worker started (interval=%ss)", args.interval)
    while True:
        try:
            res = run_due()
            if res:
                logger.info("ran: %s", json.dumps(res, ensure_ascii=False, default=str)[:400])
        except Exception as exc:
            logger.exception("loop error: %s", exc)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
