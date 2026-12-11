import asyncio
from pathlib import Path
import os
import sys
import time
from datetime import datetime
from logging import handlers
from urllib.parse import quote

from dotenv import load_dotenv
from starlette.staticfiles import PathLike
from starlette.types import Scope

load_dotenv()

REQUIRED_ENV_VARS = [
    "SECRET_KEY",
    "DATABASE_URL",
    "SMTP_SERVER",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "BCRYPT_ROUNDS",
]

_missing = [var for var in REQUIRED_ENV_VARS if not os.getenv(var)]
if _missing:
    print(f"[FATAL] Отсутствуют обязательные переменные окружения: {', '.join(_missing)}")
    print("[FATAL] Проверьте файл .env")
    sys.exit(1)

from fastapi import FastAPI, Request, Response, Depends, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import FileSystemLoader, ChoiceLoader, Environment, select_autoescape
from fastapi.templating import Jinja2Templates
from contextlib import asynccontextmanager

from sqlalchemy import select, text, func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_session

from app.core.database import init_db, get_db, async_session_factory
from app.core.config import config
from app.user.routes import router as user_router
from app.product.routes import router as product_router

def _setup_logging() -> None:
    import logging
    from logging.handlers import RotatingFileHandler

    class _NoSqlEcho(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return not record.name.startswith("sqlalchemy")

    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()

    if not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root.handlers
    ):
        stream = logging.StreamHandler()
        stream.setLevel(logging.INFO)
        stream.setFormatter(formatter)
        stream.addFilter(_NoSqlEcho())
        root.addHandler(stream)

    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        os.makedirs("logs", exist_ok=True)
        handler = RotatingFileHandler(
            "logs/app.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8"
        )
        handler.setLevel(logging.INFO)
        handler.setFormatter(formatter)
        handler.addFilter(_NoSqlEcho())
        root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


_setup_logging()

if config.SECRET_KEY in (
    "",
    "change-me",
    ""
) or (config.SECRET_KEY and len(config.SECRET_KEY) < 16):
    import logging as _logging
    _logging.getLogger(__name__).warning(
        "SECRET_KEY — значение-заглушка или слишком короткое. "
        "Замените на случайное в .env перед публикацией сайта."
    )

def _abs_url(request: Request, path: str) -> str:
    if not path:
        return ""
    if path.startswith(("http://", "https://")):
        return path
    return str(request.base_url).rstrip("/") + path


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    yield

app = FastAPI(
    title="Create feed",
    description="Create feed for avito, youla, vk, yandex",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if config.DEBUG else None,
    redoc_url="/redoc" if config.DEBUG else None,
    openapi_url="/openapi.json" if config.DEBUG else None,
)


class AppStaticFiles(StaticFiles):
    def file_response(
        self,
        full_path,
        stat_result,
        scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if scope.get("path", "").endswith((".js", ".css")):
            response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", AppStaticFiles(directory="static"), name="static")


_allowed_hosts = [h.strip() for h in config.ALLOWED_HOSTS.split(",") if h.strip()]
if _allowed_hosts:
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts)

template_dirs = [
    "app/templates",
]

jinja_loader = ChoiceLoader([FileSystemLoader(d) for d in template_dirs])
env = Environment(
    loader=jinja_loader,
    autoescape=select_autoescape(default_for_string=True, default=True)
)
env.globals["canonical_url"] = lambda request: str(request.url).split("?")[0]
templates = Jinja2Templates(env=env)
UPLOAD_DIR = Path(config.UPLOAD_DIR)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.include_router(user_router)
app.include_router(product_router)

_API_PREFIXES = ("/api", "/auth", "/health", "/products")


def _wants_json(request: Request) -> bool:
    path = request.url.path
    if path.startswith(_API_PREFIXES):
        return True
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _render(request: Request, name: str, status_code: int = 200):
    """Рендерит шаблон; при его отсутствии отдаёт простой ответ, чтобы не падать повторно."""
    try:
        return templates.TemplateResponse(
            request, name, {"request": request, "debug": config.DEBUG}, status_code=status_code
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception("шаблон %s недоступен", name)
        return JSONResponse(
            status_code=status_code,
            content={"detail": "Шаблон недоступен" if status_code == 500 else "Not Found"},
        )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: HTTPException):
    if _wants_json(request):
        return JSONResponse(status_code=404, content={"detail": exc.detail or "Not Found"})
    return _render(request, "errors/404.html", status_code=404)


@app.exception_handler(500)
async def server_error_handler(request: Request, exc: Exception):
    import logging
    logging.getLogger(__name__).exception("unhandled error on %s", request.url.path)
    if _wants_json(request):
        return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
    return _render(request, "errors/500.html", status_code=500)


@app.get("/")
async def index(request: Request):
    return _render(request, "index.html")


@app.get("/health")
async def health(db: AsyncSession = Depends(get_db)):
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "db": "ok" if db_ok else "error"}


@app.get("/login")
async def login_page(request: Request):
    return _render(request, "login.html")


@app.get("/catalog")
async def catalog_page(request: Request):
    return _render(request, "catalog.html")


if __name__ == "__main__":
    import os as _os
    import uvicorn

    uvicorn.run(
        "main:app",
        host=_os.getenv("UVICORN_HOST", "127.0.0.1"),
        port=int(_os.getenv("UVICORN_PORT", "8000")),
        reload=config.DEBUG,
    )

