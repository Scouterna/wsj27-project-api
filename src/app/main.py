"""FastAPI application for wsj27-project-api."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator, metrics

from .active_users import db_init_last_seen_table, start_last_seen_flush
from .active_users import shutdown as active_users_shutdown
from .case import db_init_tables
from .case import router as case_router

# from . import oidc, roles
from .config import get_settings
from .db import WSJ27ProjectError, close_db_connection, connect_to_db, db_configured
from .participants import router as participants_router
from .poll import poll_init, poll_shutdown
from .poll import router as poll_router
from .roles import router as roles_router
from .scoutnet import router as scoutnet_router
from .scoutnet import scoutnet_init, scoutnet_shutdown

# --- Create instrumentor, settings and logger objects ---
instrumentator = Instrumentator(
    excluded_handlers=["/metrics"],
    should_instrument_requests_inprogress=True,
    inprogress_name="http_requests_inprogress",
    inprogress_labels=True,
)
instrumentator.add(
    metrics.default(
        latency_lowr_buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 1.0, float("inf")),
    )
)
logger = logging.getLogger(__name__)

settings = get_settings()


async def set_up_database() -> None:
    """Create the tables and start the last-seen flush and poll messages, waiting for Postgres if it is down.

    Runs beside the app rather than before it: a node switch can move Postgres and
    this app at once, and failing startup then took down everything, not just
    what needs the database. Meanwhile /cases and /polls answer 503, as during any restart.

    Only the database being out of reach (WSJ27ProjectError) is waited out. Any
    other error is a bug: logged with its traceback, and the setup stops.
    """
    waiting = False
    while True:
        try:
            await db_init_tables()
            await db_init_last_seen_table()
            await poll_init()  # Started after Scoutnet: its messages go to the troops found there
            break
        except WSJ27ProjectError as exc:
            if not waiting:
                logger.warning(
                    "Database unavailable at startup, /cases and /polls answer 503 until it is back: %s", exc
                )
                waiting = True
            await asyncio.sleep(10)
        except Exception:
            logger.exception("Database setup failed - /cases, /polls and last-seen times will not work until a restart")
            return
    if waiting:
        logger.info("Database is back, tables ready")
    await start_last_seen_flush()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_to_db()
    await scoutnet_init()  # Fetch Scoutnet project data
    database_setup = asyncio.create_task(set_up_database()) if db_configured() else None

    try:
        logger.info("wsj27-project-api started and is accepting connections")
        yield  # FastAPI runs here!
    finally:
        if database_setup is not None:
            database_setup.cancel()
            with suppress(asyncio.CancelledError):
                await database_setup
        await poll_shutdown()
        await scoutnet_shutdown()
        await active_users_shutdown()
        await close_db_connection()


DESCRIPTION = """
TBI.
"""

app = FastAPI(
    title="wsj27-project-api",
    version="0.1.0",
    description=DESCRIPTION,
    lifespan=lifespan,
    root_path=settings.ROOT_PATH,
    # No schema also means no /docs or /redoc, which are built from it.
    openapi_url="/openapi.json" if settings.API_DOCS else None,
)


@app.middleware("http")
async def no_cache_headers(request: Request, call_next):
    """Auth responses carry session state; never let a proxy or browser reuse them."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


# While Postgres restarts, requests that need it can't reach it. That is
# temporary, not a bug: db.py raises WSJ27ProjectError for it, answered here with
# 503 and a Retry-After, and one log line instead of a 500 with a traceback.
@app.exception_handler(WSJ27ProjectError)
async def database_unavailable(request: Request, exc: WSJ27ProjectError) -> JSONResponse:
    logger.warning("%s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        {"detail": "The database is unavailable, try again shortly"},
        status_code=503,
        headers={"Retry-After": "10"},
    )


# Participant listings run to megabytes of JSON with the same keys on every row.
app.add_middleware(GZipMiddleware, minimum_size=1000)

# --- Add metrics API ---
instrumentator.instrument(app)
instrumentator.expose(app)

# --- Include the API routers ---
# app.include_router(router)
# /cases and /polls are the routers that touch the database, so they are left out
# entirely when none is configured rather than mounted to fail per-request.
if db_configured():
    app.include_router(case_router, prefix="/cases", tags=["Cases"])
    app.include_router(poll_router, prefix="/polls", tags=["Polls"])
else:
    logger.warning("No database configured - the /cases and /polls endpoints are not registered")
app.include_router(participants_router, prefix="/participants", tags=["Participants"])
# Same prefix as participants_router on purpose: roles.py owns the role model and
# is kept free of other dependencies, but the URL stays /participants/roles,
# which is what auth-api and the other mirrors call.
app.include_router(roles_router, prefix="/participants", tags=["Roles"])
app.include_router(scoutnet_router, prefix="/scoutnet", tags=["Scoutnet"])


@app.get("/", include_in_schema=False)
async def health() -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "wsj27-project-api"})
