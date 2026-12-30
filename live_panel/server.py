# -*- coding: utf-8 -*-
"""live_panel.server — 只读看板 HTTP 服务（FastAPI + 静态单页）。

启动：python live_panel/server.py [--port 8787] [--host 127.0.0.1]
后台刷新线程每 refresh_interval 秒重建一次缓存库（VSS 拷贝，daemon 无感）。
本服务只读：无任何写接口，不 import 任何扫描/交易模块。
"""
from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import export_live
import heat_rt
import queries

# 让"人工确认"端点能 import agent 侧模块（panel 独立进程，非 daemon 主链路）：
# 仅在需要时把项目根目录挂到 sys.path，保证 core.agent 可导入。
import sys as _sys
_sys_root = getattr(queries, "_ROOT", None)
if _sys_root and _sys_root not in _sys.path:
    _sys.path.insert(0, _sys_root)

logger = logging.getLogger("live_panel.server")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

REFRESH_INTERVAL = int(os.environ.get("LIVE_PANEL_REFRESH_SEC", "60"))
HEAT_REFRESH_SEC = int(os.environ.get("LIVE_PANEL_HEAT_SEC", "600"))


def _refresh_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            meta = export_live.refresh()
            if meta.get("ok"):
                logger.info("cache refreshed source=%s elapsed=%ss", meta.get("source"), meta.get("elapsed_s"))
                sleep_s = REFRESH_INTERVAL
            else:
                logger.warning("cache refresh failed: %s", meta.get("refresh_error") or meta.get("error"))
                sleep_s = 15
        except Exception as exc:
            logger.exception("refresh loop error: %s", exc)
            sleep_s = 15
        stop.wait(sleep_s)


def _heat_loop(stop: threading.Event) -> None:
    """盘中热度：交易时段每 30 分钟对行业前列个股做一次实时采样。

    首轮强制采样一次：收盘后启动也能立刻落一份「今日收盘」快照，
    避免一直显示上一交易日。
    """
    first = True
    while not stop.is_set():
        try:
            meta = heat_rt.refresh(force=first)
            first = False
            if meta.get("ok"):
                logger.info("heat refreshed as_of=%s universe=%s sectors=%s",
                            meta.get("as_of"), meta.get("universe_n"), len(meta.get("sectors") or []))
            elif meta.get("skipped"):
                logger.info("heat refresh skipped: %s", meta.get("skipped"))
            else:
                logger.warning("heat refresh failed: %s", meta.get("error"))
        except Exception as exc:
            logger.exception("heat loop error: %s", exc)
        stop.wait(HEAT_REFRESH_SEC)


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop = threading.Event()
    export_live._cleanup_stale_shadow()
    threading.Thread(target=_refresh_loop, args=(stop,), daemon=True, name="cache-refresher").start()
    threading.Thread(target=_heat_loop, args=(stop,), daemon=True, name="heat-refresher").start()
    yield
    stop.set()


app = FastAPI(title="小杰模拟仓看板", lifespan=lifespan)


@app.middleware("http")
async def _no_store(request, call_next):
    """所有响应禁用浏览器缓存：页面/接口都是实时快照视图，缓存旧值等于看昨天的盘。"""
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.get("/api/status")
def api_status():
    return JSONResponse(queries.status())


@app.get("/api/overview")
def api_overview():
    return JSONResponse(queries.overview())


@app.get("/api/activity")
def api_activity():
    return JSONResponse(queries.activity())


@app.get("/api/judge")
def api_judge():
    return JSONResponse(queries.judge())


@app.get("/api/market")
def api_market():
    return JSONResponse(queries.market())


@app.get("/api/heat")
def api_heat():
    return JSONResponse(queries.heat())


@app.get("/api/news")
def api_news():
    return JSONResponse(queries.news_feed())


@app.get("/api/agent")
def api_agent():
    return JSONResponse(queries.agent_view())


@app.get("/api/evolve")
def api_evolve():
    try:
        return JSONResponse(queries.evolve_view())
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]})


@app.post("/api/evolve/apply")
def api_evolve_apply(payload: dict = None):
    """人工确认落 override（唯一写接口，严格受限）。

    只在 shadow_gate 达"影子盘≥N日且净超额为正"且提交令牌正确时，
    把 '策略权重乘数' 写入 data/runtime/agent/config_override.json；
    **绝不写主库、绝不改 config.yaml、绝不进交易/Learn 执行判定**。
    """
    try:
        from core.agent import proposal, shadow_gate
        token = str((payload or {}).get("confirm") or "")
        plist = (proposal.load_proposals() or {}).get("proposals") or []
        patch = {"strategy_weight_mult": proposal.proposals_to_policy(plist).get("weight_mult", {})}
        return JSONResponse(shadow_gate.apply(patch, confirm=token))
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "reason": "%s: %s" % (type(e).__name__, str(e)[:180])})


@app.get("/api/db")
def api_db():
    try:
        return JSONResponse(queries.db_health())
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]})


@app.get("/api/risk")
def api_risk():
    """A1 仓位风险 + A3 退出计划 + A5 数据护照 + A9 市场宽度（高频）。"""
    try:
        r = queries.risk_snapshot()
        if r.get("ok"):
            r["breadth"] = queries.breadth_snapshot()
        return JSONResponse(r)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]})

@app.get("/api/cost")
def api_cost():
    """A2 成本滑点 + A4 交易质量（中频）。"""
    try:
        return JSONResponse(queries.cost_snapshot())
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]})

@app.get("/api/attribution")
def api_attribution():
    """A7 四桶归因 + A10 板块资金流与相对强度（中频）。"""
    try:
        return JSONResponse(queries.attribution_snapshot())
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(e)[:200]})

@app.get("/api/health")
def api_health():
    meta = export_live.read_meta()
    return {"meta": meta, "live_db_exists": os.path.exists(export_live.LIVE_DB),
            "refresh_interval_s": REFRESH_INTERVAL}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
