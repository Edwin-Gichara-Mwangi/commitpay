"""FastAPI application entry point:  uvicorn app.main:app --reload"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .config import settings
from .db import SessionLocal, init_db
from .web import LoginRequired, templates

log = logging.getLogger("commitpay")


def _scheduler_loop(stop: threading.Event):
    from .services.automation import tick
    while not stop.wait(settings.scheduler_interval):
        db = SessionLocal()
        try:
            tick(db)
        except Exception:
            log.exception("scheduler tick failed")
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    stop = threading.Event()
    if settings.scheduler_interval > 0:
        threading.Thread(target=_scheduler_loop, args=(stop,), daemon=True, name="scheduler").start()
    yield
    stop.set()


def create_app() -> FastAPI:
    app = FastAPI(title="CommitPay - Customer Commitment & Payment Follow-up", lifespan=lifespan,
                  docs_url=None, redoc_url=None)
    app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="cp_session",
                       max_age=60 * 60 * 12, same_site="lax",
                       https_only=settings.public_base_url.startswith("https"))
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.exception_handler(LoginRequired)
    async def _login(request: Request, exc):
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    from .routes import auth, core, sales, inbox, admin, webhooks, cases, later
    for r in (auth.router, core.router, sales.router, inbox.router, admin.router, webhooks.router, cases.router,
              cases.public, later.router, later.public):
        app.include_router(r)
    return app


app = create_app()
