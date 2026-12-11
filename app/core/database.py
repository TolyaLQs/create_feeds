import asyncio
import logging
import os

from sqlalchemy import inspect, event, text
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
    AsyncEngine
)
from sqlalchemy.orm import DeclarativeBase
from app.core.config import config

logger = logging.getLogger(__name__)


class _EngineProxy:
    _engine: AsyncEngine | None = None

    def set(self, engine: AsyncEngine) -> None:
        type(self)._engine = engine

    def __getattr__(self, name):
        if type(self)._engine is None:
            raise RuntimeError("Движок БД ещё не инициализирован")
        return getattr(type(self)._engine, name)

    def __bool__(self) -> bool:
        return type(self)._engine is not None


class _SessionFactoryProxy:
    _factory: async_sessionmaker | None = None

    def set(self, factory: async_sessionmaker) -> None:
        type(self)._factory = factory

    def __call__(self, *args, **kwargs):
        if type(self)._factory is None:
            raise RuntimeError("Фабрика сессий ещё не инициализирована")
        return type(self)._factory(*args, **kwargs)

    def __getattr__(self, name):
        if type(self)._factory is None:
            raise RuntimeError("Фабрика сессий ещё не инициализирована")
        return getattr(type(self)._factory, name)


def _install_sqlite_pragmas(eng: AsyncEngine) -> None:
    if eng.dialect.name != "sqlite":
        return

    @event.listens_for(eng.sync_engine, "connect")
    def _set_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _make_engine(url: str) -> AsyncEngine:
    eng = create_async_engine(
        url,
        echo=config.SQL_ECHO,
        pool_pre_ping=True,
    )
    _install_sqlite_pragmas(eng)
    return eng


def _make_factory(eng: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(
        eng,
        class_=AsyncSession,
        expire_on_commit=False,
    )


_initial_engine = _make_engine(config.DATABASE_URL)
engine = _EngineProxy()
engine.set(_initial_engine)

async_session_factory = _SessionFactoryProxy()
async_session_factory.set(_make_factory(_initial_engine))


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with async_session_factory() as session:
        try:
            yield session
        finally:
            await session.close()


def _is_postgres(url: str) -> bool:
    return url.startswith(("postgresql", "postgres"))


def _redact_url(url: str) -> str:
    try:
        scheme, rest = url.split("://", 1)
        creds, hostpart = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{hostpart}"
    except (ValueError, IndexError):
        return "<Некорректный URL>"


async def _postgres_reachable(url: str, timeout: float = 10.0) -> bool:
    from sqlalchemy.pool import NullPool

    probe = create_async_engine(
        url,
        poolclass=NullPool,
        connect_args={"timeout": 5},
    )
    try:
        async def _try():
            async with probe.connect() as conn:
                await conn.execute(text("SELECT 1"))

        await asyncio.wait_for(_try(), timeout=timeout)
        return True
    except Exception as exc:
        logger.error(
            "Проба PostgreSQL не удалась (%s): %s",
            _redact_url(url),
            exc.__class__.__name__,
        )
        return False
    finally:
        await probe.dispose()


async def _resolve_database_url(start_url: str) -> str:
    if not _is_postgres(start_url):
        return start_url
    if await _postgres_reachable(start_url):
        logger.info("PostgreSQL доступен: %s", _redact_url(start_url))
        return start_url

    fallback = config.SQLITE_FALLBACK_URL
    logger.error(
        "PostgreSQL недоступен (%s) — перключаемся на SQLite-фолбэк: %s. "
        "Данные, записанные в этом режиме, в PostgreSQL не переносятся!",
        _redact_url(start_url),
        fallback,
    )
    return fallback


async def _activate_database() -> bool:
    resolved = await _resolve_database_url(config.DATABASE_URL)
    if resolved == config.DATABASE_URL:
        return False
    old_engine = type(engine)._engine
    new_engine = _make_engine(resolved)
    engine.set(new_engine)
    async_session_factory.set(_make_factory(new_engine))
    if old_engine is not None:
        try:
            await old_engine.dispose()
        except Exception:
            pass
    return True


async def _upgrade_sqlite_fallback() -> None:
    from alembic import command
    from alembic.config import Config

    root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    cfg = Config(os.path.join(root, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(root, "alembic"))
    fallback_url = config.SQLITE_FALLBACK_URL
    os.environ["AVITO_ALEMBIC_URL_OVERRIDE"] = fallback_url
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
        logger.info("SQLite-фолбэк приведён к текущей схеме (alembic upgrade head)")
    except Exception as exc:
        logger.warning("Не удалось прогнать миграции на SQLite-фолбэке: %s", exc)
    finally:
        os.environ.pop("AVITO_ALEMBIC_URL_OVERRIDE", None)


async def _stamp_alembic_head_if_fresh() -> None:
    from alembic import command
    from alembic.config import Config

    def _missing_version_table(connection) -> bool:
        return not inspect(connection).has_table("alembic_version")

    try:
        async with engine.connect() as conn:
            fresh = await conn.run_sync(_missing_version_table)
        if not fresh:
            return
        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        cfg = Config(os.path.join(root, "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(root, "alembic"))
        await asyncio.to_thread(command.stamp, cfg, "head")
        logger.info("БД создана через create_all: проставлена отметка alembic head")
    except Exception as exc:
        logger.warning("Не удалось проставить alembic stamp head: %s", exc)


async def init_db():
    is_fallback = await _activate_database()
    if is_fallback:
        await _upgrade_sqlite_fallback()
        return

    from app.user import models as user_models
    from app.product import models as product_models  # noqa: F401 — регистрирует таблицы в metadata

    def _already_migrated(connection) -> bool:
        return inspect(connection).has_table("alembic_version")

    async with engine.begin() as conn:
        migrated = await conn.run_sync(_already_migrated)
        if not migrated:
            await conn.run_sync(Base.metadata.create_all)
    await _stamp_alembic_head_if_fresh()

