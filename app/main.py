"""应用装配：启动加载快照/规则/存储，挂日志脱敏，注册路由与健康检查。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import contest
from app.api.guard import RedactFilter
from app.clock import Clock
from app.config import get_settings
from app.policy.snapshot import Snapshot
from app.rules.rule_model import load_rules
from app.store.db import Store

log = logging.getLogger("main")


def _setup_logging(level: str) -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not root.handlers:
        h = logging.StreamHandler()
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        h.setFormatter(fmt)
        root.addHandler(h)
    # 日志脱敏过滤器挂到根 logger 及所有 handler
    f = RedactFilter()
    root.addFilter(f)
    for h in root.handlers:
        h.addFilter(f)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    _setup_logging(settings.LOG_LEVEL)

    releases_dir = Path(settings.RELEASES_DIR)
    snap = Snapshot.load(releases_dir, settings.POLICY_RELEASE,
                         exclude_sample=not settings.ALLOW_SAMPLE_SOURCES)
    rules: dict = {}
    if snap.loaded_ok:
        rules = load_rules(snap.release_dir, snap.all_clause_ids(), snap.cities)
    store = Store(settings.DB_PATH)
    recovered = store.recover_interrupted()
    if recovered:
        log.info("recovered %d interrupted turns", recovered)

    st = contest.STATE
    st.settings = settings
    st.snapshot = snap
    st.rules = rules
    st.store = store
    st.clock = Clock()
    st.model_sem = asyncio.Semaphore(settings.MODEL_CONCURRENCY)
    app.state.gen = st

    log.info("startup release=%s loaded=%s cities=%d rules=%d model_enabled=%s",
             snap.version, snap.loaded_ok, len(snap.cities), len(rules), settings.MODEL_ENABLED)
    try:
        yield
    finally:
        store.close()


app = FastAPI(title="公积金退休提取政策咨询", version="1.0", lifespan=lifespan)
app.include_router(contest.router)

JSON_CT = "application/json; charset=utf-8"


@app.exception_handler(Exception)
async def _on_unhandled(request, exc: Exception) -> JSONResponse:
    """兜底异常：HTTP 500 + 统一业务错误结构，不泄露内部细节。"""
    log.exception("unhandled_error path=%s err=%s", request.url.path, type(exc).__name__)
    return JSONResponse({"code": 500, "message": "服务处理异常，请稍后再试", "data": {}},
                        status_code=500, media_type=JSON_CT)


@app.exception_handler(StarletteHTTPException)
async def _on_http_error(request, exc: StarletteHTTPException) -> JSONResponse:
    """路由不存在/方法不允许等：HTTP 状态 + 统一业务错误结构。"""
    code = 404 if exc.status_code == 404 else exc.status_code
    msg = "接口不存在" if exc.status_code == 404 else str(exc.detail)
    return JSONResponse({"code": code, "message": msg, "data": {}},
                        status_code=exc.status_code, media_type=JSON_CT)


@app.get("/healthz")
async def healthz() -> JSONResponse:
    st = getattr(app.state, "gen", None)
    if st is None or st.snapshot is None:
        return JSONResponse({"status": "starting", "release": None,
                             "snapshot_loaded": False, "model_available": False},
                            status_code=503)
    model_available = bool(st.settings.MODEL_ENABLED and st.settings.MODEL_BASE_URL
                           and st.settings.MODEL_NAME)
    return JSONResponse({
        "status": "ok" if st.snapshot.loaded_ok else "degraded",
        "release": st.snapshot.version,
        "snapshot_loaded": st.snapshot.loaded_ok,
        "clause_count": len(st.snapshot.chunks),
        "rule_count": len(st.rules),
        "model_available": model_available,
        "sample_source_count": len(st.snapshot.sample_clause_ids),
        "sample_excluded": bool(st.snapshot.exclude_sample),
    })


def run() -> None:  # pragma: no cover
    import uvicorn
    settings = get_settings()
    host, port = settings.host_port
    uvicorn.run("app.main:app", host=host, port=port, log_config=None)


if __name__ == "__main__":  # pragma: no cover
    run()
