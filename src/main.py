import asyncio
import uvicorn
from pathlib import Path
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, Depends, Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from src.core.config import settings
from src.core.logger import get_logger
from src.core.auth import get_current_user, require_admin, bootstrap_auth, LoginRedirect
from src.core.access_log_middleware import AccessLogMiddleware
from src.core.database import SessionLocal
from src.services.customer_onboarding_service import run_customer_lifecycle_maintenance
from src.services.transaction_window_service import cancel_all_window_timers

from src.routers.auth_router import router as auth_router
from src.routers.users_router import router as users_router
from src.routers.data_ingestion_router import router as data_ingestion_router
from src.routers.heuristic_router import router as heuristic_router
from src.routers.catalog_router import router as catalog_router
from src.routers.excel_synchronization_router import (
    edge_router as excel_synchronization_edge_router,
    router as excel_synchronization_router,
)
from src.routers.sales_router import router as sales_router
from src.routers.customers_router import router as customers_router
from src.routers.transactions_router import router as transactions_router
from src.routers.webhooks_router import router as webhooks_router
from src.routers.legal_router import router as legal_router
from src.routers.settings_router import router as settings_router
from src.routers.frontend_router import router as frontend_router

# Initialize the logger at startup
logger = get_logger()


async def _customer_lifecycle_loop(interval_seconds: int = 3600) -> None:
    """Periodic hourly task for 72h pending cleanup and 60-month retention expiration."""
    while True:
        await asyncio.sleep(interval_seconds)
        db = SessionLocal()
        try:
            run_customer_lifecycle_maintenance(db)
        except Exception as exc:
            logger.log_execution("main", "customer_lifecycle_job_error", "err", exc=exc)
        finally:
            db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.log_execution("main", "startup", "ok", message="Starting up application services...")
    db = SessionLocal()
    try:
        bootstrap_auth(db)
    except Exception as exc:
        logger.log_execution("main", "bootstrap_auth_error", "err", exc=exc)
    try:
        run_customer_lifecycle_maintenance(db)
    except Exception as exc:
        logger.log_execution("main", "customer_lifecycle_startup_error", "err", exc=exc)
    finally:
        db.close()

    lifecycle_task = asyncio.create_task(_customer_lifecycle_loop())
    try:
        yield
    finally:
        lifecycle_task.cancel()
        with suppress(asyncio.CancelledError):
            await lifecycle_task
        cancel_all_window_timers()
        # Shutdown
        logger.log_execution("main", "shutdown", "ok", message="Shutting down application services...")


app = FastAPI(title=settings.PROJECT_NAME, lifespan=lifespan)

# Access log middleware
app.add_middleware(AccessLogMiddleware)

# Enable CORS for mobile devices, LAN IPs, and web clients
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


from fastapi.responses import RedirectResponse, JSONResponse
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
from src.utils.error_sanitizer import sanitize_error_detail


@app.exception_handler(LoginRedirect)
async def login_redirect_handler(request: Request, exc: LoginRedirect):
    """
    Catches LoginRedirect exceptions from unauthenticated HTML page requests
    and redirects the user to /login with a 303 status code.
    """
    next_path = request.url.path
    response = RedirectResponse(url=f"/login?next={next_path}", status_code=303)
    response.delete_cookie(key=settings.AUTH_COOKIE_NAME, path="/")
    return response


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_exception_handler(request: Request, exc: SQLAlchemyError):
    """
    Global handler for database exceptions to prevent leaking raw SQL queries or DB internals.
    """
    logger.log_execution("main", "db_error", "err", path=request.url.path, exc=exc)
    clean_msg = sanitize_error_detail(str(exc))
    status_code = 409 if isinstance(exc, IntegrityError) else 500
    return JSONResponse(status_code=status_code, content={"detail": clean_msg})


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """
    Sanitizes server-side 5xx errors while preserving friendly 4xx client validation messages.
    """
    detail = exc.detail
    if exc.status_code >= 500:
        detail = sanitize_error_detail(detail)
    return JSONResponse(status_code=exc.status_code, content={"detail": detail})


# Static files (JS, CSS) with cache validation headers
_STATIC_DIR = Path(__file__).resolve().parent / "static"


class NoCacheStaticFiles(StaticFiles):
    """
    Subclasses Starlette's StaticFiles to ensure that JavaScript and CSS files
    always include 'Cache-Control: no-cache, must-revalidate'.
    This forces browsers to revalidate files with the server (returning 304 if unchanged)
    rather than executing outdated scripts from browser disk/memory cache.
    """
    async def get_response(self, path: str, scope) -> Response:
        response = await super().get_response(path, scope)
        if path.endswith((".js", ".css", ".html")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response


app.mount("/static", NoCacheStaticFiles(directory=str(_STATIC_DIR)), name="static")

# Public Auth router (login, logout, me, change-password)
app.include_router(auth_router)

# Public Edge synchronization router for cash register script (agent-config, push-batch)
app.include_router(excel_synchronization_edge_router)

# Public Webhooks router (Meta WhatsApp WABA challenge & HMAC-signed flow events)
app.include_router(webhooks_router)

# Public Legal & GDPR pages router (Privacy Policy, User Data Deletion, Terms of Service)
app.include_router(legal_router)

# Protected API routers — require valid authenticated user
auth_dependencies = [Depends(get_current_user)]
app.include_router(data_ingestion_router, dependencies=auth_dependencies)
app.include_router(heuristic_router, dependencies=auth_dependencies)
app.include_router(catalog_router, dependencies=auth_dependencies)
app.include_router(excel_synchronization_router, dependencies=auth_dependencies)
app.include_router(sales_router, dependencies=auth_dependencies)
app.include_router(customers_router, dependencies=auth_dependencies)
app.include_router(transactions_router, dependencies=auth_dependencies)

# Role-restricted API routers (per-endpoint admin / cassa guards enforced inside routers)
app.include_router(settings_router)
app.include_router(users_router)

# Frontend SPA and HTML templates (contains per-route auth dependencies)
app.include_router(frontend_router)

if __name__ == "__main__":
    uvicorn.run("src.main:app", host=settings.API_HOST, port=settings.API_PORT, reload=True)
