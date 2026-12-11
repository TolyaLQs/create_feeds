import asyncio
import logging
import mimetypes
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiofiles
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import get_current_user
from app.core.database import async_session_factory, get_db
from app.product import jobs, services
from app.product.models import ParameterProductValue, ProductSite, Site, Status
from app.product.schemas import ProductUpdate, SiteCreate, SiteUpdate
from app.user.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/products", tags=["products"])

UPLOAD_ROOT = Path("uploads")


@asynccontextmanager
async def _session_scope():
    """Отдельная сессия для фоновых задач (вне request-контекста)."""
    async with async_session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


# --------------------------------------------------------------------------- #
# Вспомогательное
# --------------------------------------------------------------------------- #
async def _get_site(db: AsyncSession, site_id: int, user: User) -> Site:
    site = await db.scalar(
        select(Site).where(Site.id == site_id, Site.author_id == user.id)
    )
    if site is None:
        raise HTTPException(status_code=404, detail="Каталог не найден")
    return site


async def _get_product(db: AsyncSession, product_id: int, user: User) -> ProductSite:
    product = await db.scalar(
        select(ProductSite)
        .join(Site, ProductSite.site_id == Site.id)
        .where(ProductSite.id == product_id, Site.author_id == user.id)
        .options(
            selectinload(ProductSite.parameters).selectinload(ParameterProductValue.parameter),
            selectinload(ProductSite.categories),
        )
    )
    if product is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    return product


def _site_dir(user: User, site_id: int) -> Path:
    return (UPLOAD_ROOT / str(user.id) / str(site_id)).resolve()


def _safe_path(user: User, site_id: int, filename: str) -> Path:
    """Путь к файлу выгрузки внутри каталога пользователя (защита от path traversal)."""
    if not filename:
        raise HTTPException(status_code=400, detail="Не указано имя файла")
    root = _site_dir(user, site_id)
    name = Path(str(filename).replace("\\", "/")).name
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Некорректный путь к файлу")
    return path


def _current_file(user: User, site_id: int) -> Path | None:
    """Единственный файл выгрузки каталога (каталог хранит только один файл)."""
    root = _site_dir(user, site_id)
    if not root.is_dir():
        return None
    files = [p for p in root.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        return None
    # на случай старых каталогов с несколькими файлами — берём самый свежий
    return max(files, key=lambda p: p.stat().st_mtime)


def _file_info(user: User, site_id: int) -> dict | None:
    path = _current_file(user, site_id)
    if path is None:
        return None
    stat = path.stat()
    return {
        "filename": path.name,
        "size": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        .isoformat(timespec="seconds"),
    }


def _resolve_file(user: User, site: Site, filename: str | None) -> Path:
    """Путь к файлу: явно указанный либо текущий файл каталога."""
    path = _safe_path(user, site.id, filename) if filename else _current_file(user, site.id)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден, сначала загрузите его")
    return path


def _category_dict(category) -> dict:
    return {
        "category_id": category.id,
        "name": category.name,
        "slug": category.slug,
        "active": category.active,
        "status": _status(category.status),
    }


def _status(value) -> str:
    return value.value if isinstance(value, Status) else str(value or "")


def _product_dict(product: ProductSite, with_site: bool = False) -> dict:
    values = services.product_values(product)
    roles = services.detect_roles(values.keys())
    name = values.get(roles["name"]) if "name" in roles else None
    price = services.as_number(values.get(roles["price"])) if "price" in roles else None
    data = {
        "product_id": product.id,
        "site_id": product.site_id,
        "external_id": product.external_id,
        "name": name,
        "price": price,
        "roles": roles,                       # какие теги файла заняли служебные роли
        "fields": dict(values),              # все динамические параметры файла
        "active": product.active,
        "status": _status(product.status),
        "create_at": product.create_at,
        "update_at": product.update_at,
        "categories": [_category_dict(c) for c in product.categories],
        "parameters": [
            {
                "name": pv.parameter.name,
                "tag": pv.parameter.tag,
                "active": pv.parameter.active,
                "value": pv.value,
                "to_sort": pv.to_sort,
                "status": _status(pv.status),
            }
            for pv in product.parameters
            if pv.parameter is not None
        ],
    }
    if with_site and product.site is not None:
        data["site_name"] = product.site.name
    return data


# --------------------------------------------------------------------------- #
# Каталоги (Site) — CRUD
# --------------------------------------------------------------------------- #
@router.get("/sites")
async def sites(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
):
    total = await db.scalar(
        select(func.count()).select_from(Site).where(Site.author_id == user.id)
    ) or 0
    rows = await db.execute(
        select(Site)
        .where(Site.author_id == user.id)
        .order_by(Site.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    sites_list = rows.scalars().all()
    return {
        "sites": [
            {
                "site_id": site.id,
                "site_name": site.name,
                "last_update_at": site.last_update_at,
                "create_at": site.create_at,
            }
            for site in sites_list
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page if total else 0,
    }


@router.post("/site/add")
async def create_site(
    site_data: SiteCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    name = (site_data.name or "").strip()
    if name:
        existing = await db.scalar(
            select(Site).where(Site.author_id == user.id, Site.name == name)
        )
        if existing is not None:
            raise HTTPException(status_code=409, detail="Каталог с таким именем уже существует")
    else:
        count = await db.scalar(
            select(func.count()).select_from(Site).where(Site.author_id == user.id)
        ) or 0
        name = f"Каталог {count + 1}"

    new_site = Site(name=name, author_id=user.id)
    db.add(new_site)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Каталог с таким именем уже существует")
    return {
        "site_id": new_site.id,
        "status": "create",
        "message": f"Каталог {new_site.name} создан",
    }


@router.get("/site/{site_id}")
async def detail_site(
        site_id: int,
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)

    total = await db.scalar(
        select(func.count()).select_from(ProductSite).where(ProductSite.site_id == site.id)
    ) or 0
    rows = await db.execute(
        select(ProductSite)
        .where(ProductSite.site_id == site.id)
        .options(
            selectinload(ProductSite.parameters).selectinload(ParameterProductValue.parameter),
            selectinload(ProductSite.categories),
        )
        .order_by(ProductSite.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    products = rows.scalars().all()
    return {
        "site_id": site.id,
        "site_name": site.name,
        "last_update_at": site.last_update_at,
        "file": await asyncio.to_thread(_file_info, user, site.id),
        "products": [_product_dict(p) for p in products],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page if total else 0,
    }


@router.patch("/site/{site_id}")
async def update_site(
    site_id: int,
    data: SiteUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)
    name = data.name.strip()
    duplicate = await db.scalar(
        select(Site).where(Site.author_id == user.id, Site.name == name, Site.id != site.id)
    )
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="Каталог с таким именем уже существует")
    site.name = name
    await db.commit()
    return {"site_id": site.id, "site_name": site.name, "status": "update"}


@router.delete("/site/{site_id}")
async def delete_site(
    site_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)
    await db.delete(site)
    await db.commit()

    # файл выгрузки удаляем вместе с каталогом: в SQLite id может переиспользоваться,
    # и осиротевший файл иначе «приклеится» к новому каталогу
    await asyncio.to_thread(shutil.rmtree, _site_dir(user, site_id), True)
    return {"site_id": site_id, "status": "delete", "message": "Каталог удалён"}


# --------------------------------------------------------------------------- #
# Файлы выгрузки
# --------------------------------------------------------------------------- #
@router.post("/site/{site_id}/uploadfile")
async def load_file(
        site_id: int,
        file: UploadFile = File(...),
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)

    raw_name = Path((file.filename or "").replace("\\", "/")).name
    suffix = Path(raw_name).suffix.lower()
    if suffix not in services.ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"Неподдерживаемый формат. Разрешены: {', '.join(sorted(services.ALLOWED_EXTENSIONS))}",
        )

    upload_dir = _site_dir(user, site.id)
    upload_dir.mkdir(parents=True, exist_ok=True)
    path = upload_dir / raw_name
    tmp = upload_dir / f"{raw_name}.part"
    had_previous = any(
        p.is_file() and not p.name.endswith(".part") for p in upload_dir.iterdir()
    )

    size = 0
    try:
        async with aiofiles.open(tmp, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > services.MAX_FILE_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Файл больше {services.MAX_FILE_SIZE // (1024 * 1024)} МБ",
                    )
                await f.write(chunk)
    except HTTPException:
        tmp.unlink(missing_ok=True)
        raise
    except OSError:
        logger.exception("Не удалось сохранить файл %s для сайта %s", raw_name, site.id)
        tmp.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="Не удалось сохранить файл")

    # каталог хранит только один файл: подменяем старый и убираем остальное
    try:
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)
        logger.exception("Не удалось заменить файл %s каталога %s", raw_name, site.id)
        raise HTTPException(status_code=500, detail="Не удалось сохранить файл")

    for other in upload_dir.iterdir():
        if other.is_file() and other != path:
            try:
                other.unlink()
            except OSError:
                logger.warning("Не удалось удалить старый файл %s каталога %s", other, site.id)

    return {
        "filepath": f"{user.id}/{site.id}",
        "filename": raw_name,
        "size": size,
        "site_name": site.name,
        "replaced": had_previous,
    }


async def _parse_file(path: Path) -> services.ParsedFeed:
    """Читает и разбирает файл выгрузки (в потоке, чтобы не блокировать event loop)."""
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден, сначала загрузите его")
    raw = await asyncio.to_thread(path.read_bytes)
    try:
        parsed = await asyncio.to_thread(services.parse_feed, raw, path.suffix)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return parsed


# --------------------------------------------------------------------------- #
# Просмотр файла (в каталоге хранится ровно один файл)
# --------------------------------------------------------------------------- #
_MEDIA_TYPES = {
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".yml": "application/yaml; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@router.get("/site/{site_id}/file")
async def get_file(
        site_id: int,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    """Сырой файл выгрузки: просмотр в браузере или скачивание."""
    site = await _get_site(db, site_id, user)
    path = await asyncio.to_thread(_resolve_file, user, site, None)
    data = await asyncio.to_thread(path.read_bytes)
    media = _MEDIA_TYPES.get(path.suffix.lower()) or (
        mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    )
    # ASCII-фолбэк обязателен: не-ASCII в HTTP-заголовке ломает кодирование
    fallback = "".join(
        c if ("a" <= c <= "z" or "A" <= c <= "Z" or c in "._-") else "_" for c in path.name
    ) or "feed"
    return Response(
        content=data,
        media_type=media,
        headers={
            "Content-Disposition":
                f"inline; filename=\"{fallback}\"; filename*=UTF-8''{quote(path.name)}",
            "Cache-Control": "no-store",
        },
    )


@router.get("/site/{site_id}/file/preview")
async def file_preview(
        site_id: int,
        limit: int = Query(default=50, ge=1, le=500),
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    """Просмотр содержимого файла: поля (первая строка) и первые строки товаров."""
    site = await _get_site(db, site_id, user)
    path = await asyncio.to_thread(_resolve_file, user, site, None)
    info = await asyncio.to_thread(_file_info, user, site.id)
    parsed = await _parse_file(path)
    return {
        **(info or {}),
        "fields": parsed.fields,
        "rows": parsed.items[:limit],
        "total": len(parsed.items),
        "truncated": len(parsed.items) > limit,
        "warnings": parsed.warnings,
    }


async def _import_file(site: Site, filename: str | None, user: User, db: AsyncSession) -> dict:
    path = await asyncio.to_thread(_resolve_file, user, site, filename)
    parsed = await _parse_file(path)

    if not parsed.items:
        raise HTTPException(status_code=400, detail="В файле не найдено ни одного товара")

    try:
        report = await services.import_feed(db, site, parsed.items)
    except IntegrityError:
        await db.rollback()
        logger.exception("Ошибка импорта выгрузки %s", path.name)
        raise HTTPException(status_code=409, detail="Конфликт данных при импорте, попробуйте ещё раз")

    return {
        "filename": path.name,
        "parsed": len(parsed.items),
        "fields": parsed.fields,
        "warnings": parsed.warnings,
        **report,
    }


@router.post("/site/{site_id}/readfile")
@router.post("/site/{site_id}/import")
async def readfile(
        site_id: int,
        filename: str = None,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)
    # защита от параллельного импорта: один каталог — одна задача разбора
    if not jobs.begin(site.id):
        raise HTTPException(status_code=409, detail="Разбор файла уже выполняется")
    try:
        return await _import_file(site, filename, user, db)
    finally:
        jobs.finish(site.id)


# --------------------------------------------------------------------------- #
# Фоновый разбор (индикация работы с файлом в UI)
# --------------------------------------------------------------------------- #
@router.post("/site/{site_id}/analyze")
async def analyze(
        site_id: int,
        filename: str = None,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    """Запускает фоновую задачу: разбор файла + импорт. UI поллит jobs/{id}."""
    site = await _get_site(db, site_id, user)
    # filename необязателен — по умолчанию разбирается текущий файл каталога
    path = await asyncio.to_thread(_resolve_file, user, site, filename)

    # защита от параллельного запуска: проверка и создание — без await между ними
    if jobs.busy(site.id):
        raise HTTPException(status_code=409, detail="Разбор файла уже выполняется")
    job = jobs.create_job(site.id, path.name)

    async def parse_fn() -> services.ParsedFeed:
        return await _parse_file(path)

    async def import_fn(parsed: services.ParsedFeed) -> dict:
        async with _session_scope() as scoped:
            target = await scoped.get(Site, site.id)
            return await services.import_feed(scoped, target, parsed.items)

    jobs.start_job(job, parse_fn, import_fn)
    return {"job_id": job["job_id"], "stage": job["stage"], "filename": job["filename"]}


@router.get("/site/{site_id}/jobs/{job_id}")
async def job_status(
        site_id: int,
        job_id: str,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    await _get_site(db, site_id, user)  # проверка владельца
    job = jobs.get_job(site_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Задача не найдена")
    return {k: job[k] for k in
            ("job_id", "filename", "stage", "progress", "message", "report", "error", "created_at")}


@router.get("/site/{site_id}/jobs")
async def job_list(
        site_id: int,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    await _get_site(db, site_id, user)
    return {"jobs": [
        {k: j[k] for k in ("job_id", "filename", "stage", "progress", "message", "created_at")}
        for j in jobs.list_jobs(site_id)
    ]}


# --------------------------------------------------------------------------- #
# Товары
# --------------------------------------------------------------------------- #
@router.get("/all")
async def product_all_list(
        user: User = Depends(get_current_user),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
        status: str = Query(default=None, pattern="^(not_file|update|new|error|unchanged)$"),
        db: AsyncSession = Depends(get_db),
):
    base = (
        select(ProductSite)
        .join(Site, ProductSite.site_id == Site.id)
        .where(Site.author_id == user.id)
    )
    if status:
        base = base.where(ProductSite.status == status)

    total = await db.scalar(
        select(func.count()).select_from(base.subquery())
    ) or 0
    rows = await db.execute(
        base.options(
            selectinload(ProductSite.parameters).selectinload(ParameterProductValue.parameter),
            selectinload(ProductSite.categories),
            selectinload(ProductSite.site),
        )
        .order_by(ProductSite.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    products = rows.scalars().all()
    return {
        "products": [_product_dict(p, with_site=True) for p in products],
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page if total else 0,
    }


@router.patch("/product/{product_id}")
async def update_product(
    product_id: int,
    data: ProductUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    product = await _get_product(db, product_id, user)
    if data.active is not None:
        product.active = data.active
    if data.status is not None:
        product.status = Status(data.status)
    await db.commit()
    return _product_dict(product)


@router.delete("/product/{product_id}")
async def delete_product(
    product_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    product = await _get_product(db, product_id, user)
    await db.delete(product)
    await db.commit()
    return {"product_id": product_id, "status": "delete", "message": "Товар удалён"}


# --------------------------------------------------------------------------- #
# Фид
# --------------------------------------------------------------------------- #
@router.get("/site/{site_id}/feed.yml")
async def feed(
        site_id: int,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    site = await _get_site(db, site_id, user)
    try:
        content = await services.build_yml(db, site)
    except Exception:
        logger.exception("Не удалось сгенерировать фид каталога %s", site.id)
        raise HTTPException(status_code=500, detail="Не удалось сгенерировать фид")
    return Response(
        content=content,
        media_type="application/xml; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="feed_{site.id}.yml"'},
    )
