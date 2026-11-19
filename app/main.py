"""FastAPI application for the PostgreSQL row-lock drill."""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import settings
from .db import connect, ensure_schema
from .drill import DrillError, iso, store
from .recovery import (
    RecoveryBusy,
    RecoveryError,
    archive_file_count,
    load_manifest,
    verifier,
)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("lockdrill.web")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    for attempt in range(1, 31):
        try:
            ensure_schema()
            logger.info("drill schema ready")
            break
        except Exception as exc:  # database may still be starting
            logger.warning("database not ready (attempt %s): %s", attempt, exc)
            if attempt == 30:
                raise
            time.sleep(1)
    # Any session naming this app instance is a leftover from a previous
    # process (a restart loses the in-memory registry): end it and start clean.
    try:
        with connect(application_name="lockdrill:startup", autocommit=True) as conn:
            rows = conn.execute(
                """
                SELECT pid FROM pg_stat_activity
                WHERE application_name LIKE %s
                  AND pid <> pg_backend_pid()
                """,
                (f"{settings.session_prefix}:drill:%",),
            ).fetchall()
            for row in rows:
                conn.execute("SELECT pg_terminate_backend(%s)", (row["pid"],))
            if rows:
                logger.info("terminated %s orphaned drill session(s)", len(rows))
    except Exception:
        logger.exception("could not clean up orphaned drill sessions")
    # A leftover throwaway instance from a verification interrupted by a
    # restart (or crash) must be removed before any new verification starts
    # again from the original backup.
    try:
        if verifier.preclean():
            logger.info("cleaned up leftover recovery-verification instance")
    except Exception:
        logger.exception("could not clean up leftover recovery instance")
    try:
        yield
    finally:
        logger.info("shutting down: releasing drill sessions")
        store.shutdown()
        logger.info("shutting down: cleaning up recovery-verification instance")
        verifier.shutdown()


app = FastAPI(title="PostgreSQL 演练台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


def _json_error(exc: DrillError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": str(exc), "kind": type(exc).__name__},
        status_code=getattr(exc, "status_code", 400),
    )


def _resolve(drill_id: str | None):
    if drill_id is None:
        return store.active()
    return store.get(drill_id)


def _render(
    request: Request,
    *,
    drill_id: str | None = None,
    message: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    drill = _resolve(drill_id)
    snapshot = store.snapshot(drill) if drill is not None else None
    context: dict[str, Any] = {
        "request": request,
        "snapshot": snapshot,
        # The page token is bound to this drill round; old pages carry old
        # tokens and are rejected by the server.
        "token": drill.token if drill is not None else None,
        "recent": [store.snapshot(item) for item in store.recent()],
        "message": message,
        "error": error,
    }
    return templates.TemplateResponse(request, "index.html", context, status_code=status_code)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return _render(request)


@app.get("/drill/{drill_id}", response_class=HTMLResponse)
async def drill_page(request: Request, drill_id: str) -> HTMLResponse:
    if store.get(drill_id) is None:
        return _render(
            request,
            error="该演练记录已不存在（服务可能已重启或记录已清理），页面不再可操作。",
            status_code=410,
        )
    return _render(request, drill_id=drill_id)


@app.post("/drill/start")
async def start_drill(request: Request) -> HTMLResponse:
    try:
        drill = store.start()
    except DrillError as exc:
        return _render(request, error=f"未能开始演练：{exc}", status_code=409)
    return RedirectResponse(url=f"/drill/{drill.id}", status_code=303)


@app.post("/drill/{drill_id}/release", response_class=HTMLResponse)
async def release_form(request: Request, drill_id: str, token: str = Form(...)) -> HTMLResponse:
    try:
        store.release(drill_id, token)
    except DrillError as exc:
        return _render(request, drill_id=drill_id, error=str(exc), status_code=exc.status_code)
    return _render(
        request,
        drill_id=drill_id,
        message="解锁操作已完成，下方为以受阻更新真实提交结果作出的判定。",
    )


@app.post("/drill/{drill_id}/end", response_class=HTMLResponse)
async def end_form(request: Request, drill_id: str, token: str = Form(...)) -> HTMLResponse:
    try:
        store.end(drill_id, token)
    except DrillError as exc:
        return _render(request, drill_id=drill_id, error=str(exc), status_code=exc.status_code)
    return RedirectResponse(url="/", status_code=303)


# ---------------------------------------------------------------------------
# JSON API (used by the live poller and by automated checks)
# ---------------------------------------------------------------------------


@app.get("/api/state", response_class=JSONResponse)
async def api_state(drill_id: str | None = None) -> JSONResponse:
    active = store.active()
    drill = store.get(drill_id) if drill_id is not None else active
    return JSONResponse(
        {
            "ok": True,
            "active_drill_id": active.id if active else None,
            "drill": store.snapshot(drill) if drill is not None else None,
            "recent": [store.snapshot(item) for item in store.recent()],
        }
    )


@app.get("/api/drills/{drill_id}", response_class=JSONResponse)
async def api_drill(drill_id: str) -> JSONResponse:
    drill = store.get(drill_id)
    if drill is None:
        return _json_error(
            DrillError("该演练记录已不存在，未执行任何操作。")
        )
    return JSONResponse({"ok": True, "drill": store.snapshot(drill)})


@app.post("/api/drills/{drill_id}/release", response_class=JSONResponse)
async def api_release(drill_id: str, token: str = Form(...)) -> JSONResponse:
    try:
        result = store.release(drill_id, token)
    except DrillError as exc:
        return _json_error(exc)
    return JSONResponse(
        {
            "ok": True,
            "release": result,
            "drill": store.snapshot(store.require(drill_id)),
        }
    )


@app.post("/api/drills/{drill_id}/end", response_class=JSONResponse)
async def api_end(drill_id: str, token: str = Form(...)) -> JSONResponse:
    try:
        store.end(drill_id, token)
    except DrillError as exc:
        return _json_error(exc)
    return JSONResponse({"ok": True, "drill": store.snapshot(store.require(drill_id))})


@app.get("/healthz", response_class=JSONResponse)
async def healthz() -> JSONResponse:
    try:
        with connect(application_name="lockdrill:health", autocommit=True) as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
    active = store.active()
    return JSONResponse({"ok": True, "active_drill_id": active.id if active else None})


# ---------------------------------------------------------------------------
# Recovery verification (PITR drill)
# ---------------------------------------------------------------------------


def _live_deploy_count() -> dict[str, Any] | None:
    """Current deploy count in the live database (the post-miswrite value)."""
    try:
        with connect(application_name="lockdrill:recovery", autocommit=True) as conn:
            row = conn.execute(
                "SELECT value, updated_at FROM deploy_count WHERE id = 1"
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    return {"value": row["value"], "updated_at": iso(row["updated_at"])}


def _render_recovery(
    request: Request,
    *,
    message: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    manifest = None
    manifest_error = None
    try:
        manifest = load_manifest()
    except RecoveryError as exc:
        manifest_error = str(exc)
    run = verifier.current_or_last()
    context: dict[str, Any] = {
        "request": request,
        "manifest": manifest.summary() if manifest else None,
        "manifest_error": manifest_error,
        "archive_files": archive_file_count(),
        "live_count": _live_deploy_count(),
        "run": run.snapshot() if run else None,
        "message": message,
        "error": error,
    }
    return templates.TemplateResponse(
        request, "recovery.html", context, status_code=status_code
    )


@app.get("/recovery", response_class=HTMLResponse)
async def recovery_page(request: Request) -> HTMLResponse:
    return _render_recovery(request)


@app.post("/recovery/verify", response_class=HTMLResponse)
async def recovery_verify_form(
    request: Request,
    point: str = Form(...),
    simulate_missing: str | None = Form(None),
) -> HTMLResponse:
    """Synchronous (no-JS) path: run the verification and render the result."""
    try:
        run = verifier.start(point, simulate_missing is not None)
    except RecoveryError as exc:
        return _render_recovery(request, error=str(exc), status_code=exc.status_code)
    verifier.wait(run.id, timeout=settings.recovery_verify_timeout_seconds + 60)
    return _render_recovery(request)


@app.post("/api/recovery/verify", response_class=JSONResponse)
async def api_recovery_verify(
    point: str = Form(...), simulate_missing: str | None = Form(None)
) -> JSONResponse:
    try:
        run = verifier.start(point, simulate_missing is not None)
    except RecoveryBusy as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc), "kind": "RecoveryBusy"}, status_code=409
        )
    except RecoveryError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc), "kind": type(exc).__name__},
            status_code=exc.status_code,
        )
    return JSONResponse({"ok": True, "run": run.snapshot()})


@app.get("/api/recovery/status", response_class=JSONResponse)
async def api_recovery_status() -> JSONResponse:
    run = verifier.current_or_last()
    return JSONResponse({"ok": True, "run": run.snapshot() if run else None})
