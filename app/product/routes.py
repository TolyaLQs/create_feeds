from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sqlalchemy import select, func, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional

from app.core.database import get_db
from app.core.auth import get_current_user, token_expired, hash_token
from app.core.utils import slugify, unique_slug
from app.user.models import User, AuthToken
from app.product.models import ProductSite, Site
from app.product.schemas import SiteCreate
import aiofiles
import os
from pathlib import Path

router = APIRouter(prefix="/products", tags=["products"])

@router.get("/sites", response_model=dict)
async def sites(
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
):
    cards = []
    total = 0
    try:
        query = await db.execute(select(Site).where(Site.author_id == user.id).offset((page - 1) * per_page).limit(per_page))
        sites = query.scalars().all()
        cards = []
        total = len(sites)
        for site in sites:
            cards.append({
                "site_id": site.id,
                "site_name": site.name,
                "last_update_at": site.last_update_at,
            })
        resp = {
            "sites": cards,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": (total + per_page - 1) // per_page if total else 0,
        }
        return resp
    except:
        return {
            "sites": cards,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": (total + per_page - 1) // per_page if total else 0,
        }

@router.get("/site/{slug_id}", response_model=dict)
async def detail_site(
        slug_id: int,
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    query = await db.execute(
        select(Site).where(and_(Site.id == slug_id, Site.author_id == user.id)
        ))
    site = query.scalar_one_or_none()
    if site:
        cards = []
        total = len(site.products)
        cards.append({
            "site_id": site.id,
            "site_name": site.name,
            "last_update_at": site.last_update_at,
            "products": [{"product_id": product.id, "active": product.active, "status": product.status,
                          "create_at": product.create_at, "update_at": product.update_at,
                          "categories": [{"name": c.name, "slug": c.slug, "active": c.active, "status": c.status,
                                          } for c in product.categories],
                          "parameters": [{"name": p.parameter.name, "tag": p.parameter.tag, "active": p.parameter.tag,
                                          "value": p.value, "to_sort": p.to_sort, "status": p.status,
                                          } for p in product.parameters],
                          } for product in site.products[(page-1)*per_page:((page-1)*per_page)+per_page]], })
        resp = {
            "sites": cards,
            "total": total,
            "page": page,
            "per_page": per_page,
            "pages": (total + per_page - 1) // per_page if total else 0,
        }
        return resp

@router.post("/site/add", response_model=dict)
async def create_site(
    site_data: SiteCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if site_data.name:
        existing = await db.execute(select(Site).where(
            and_(Site.author_id == user.id, Site.name == site_data.name)))
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Каталог с таким именем уже существует!")
        else:
            new_site = Site(
                name=site_data.name,
                author_id=user.id,
            )
            db.add(new_site)
            await db.commit()
            return {
                "site_id": new_site.id,
                "status": "create",
                "message": f"Каталог {new_site.name} создан",
            }
    else:
        raise HTTPException(status_code=400, detail="Не указано имя каталога!")

@router.post("/site/{slug_id}/uploadfile")
async def load_file(
        slug_id: int,
        file: UploadFile = File(...),
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
):
    try:
        # path = "uploads/" + str(user.id) + "/" + str(slug_id) + "/" + file.filename
        upload_dir = Path("uploads") / str(user.id) / str(slug_id)
        upload_dir.mkdir(parents=True, exist_ok=True)
        path = upload_dir / file.filename
        async with aiofiles.open(path, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                await f.write(chunk)
        return {"filepath":f"{str(user.id)}/{str(slug_id)}", "filename": file.filename}
    except:
        raise HTTPException(status_code=400, detail="Незагрузился файл!")

@router.get("/all", response_model=dict)
async def product_all_list(
        user: User = Depends(get_current_user),
        # sort_by: str = Query(default="name", pattern="^(new|update|status)$"),
        # status: str = Query(default=None, pattern="^(not_file|update|new_product|error|unchanged')$"),
        page: int = Query(default=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
        db: AsyncSession = Depends(get_db),
):
    query = await db.execute(select(Site).where(Site.author_id.id == user.id).offset((page - 1) * per_page).limit(per_page))
    site_list = query.scalars().all()

    cards = []
    total = 0
    for site in site_list:
        total += len(site.products)
        cards.append({
            "site_id": site.id,
            "site_name": site.name,
            "last_update_at": site.last_update_at,
            "products": [{"product_id": product.id, "active": product.active, "status": product.status,
                          "create_at": product.create_at, "update_at": product.update_at,
                          "categories": [{"name": c.name, "slug": c.slug, "active": c.active, "status": c.status,
                                          } for c in product.categories],
                          "parameters": [{"name": p.parameter.name, "tag": p.parameter.tag, "active": p.parameter.tag,
                                          "value": p.value, "to_sort": p.to_sort, "status": p.status,
                                          } for p in product.parameters],
                          } for product in site.products],})
    # if status:
    #     query = select(ProductSite).where(ProductSite.status == status, ProductSite.site_id.id == user.id)
    # else:
    #     query = select(ProductSite).where(ProductSite.site_id.id == user.id)
    #
    # count_query = select(func.count()).select_from(query.subquery())
    # total = await db.scalar(count_query)
    # if sort_by == 'new':
    #     query = query.order_by(ProductSite.create_at.desc())
    # elif sort_by == 'update':
    #     query = query.order_by(ProductSite.update_at.desc())
    # elif sort_by == 'status_asc':
    #     query = query.order_by(ProductSite.status.asc())
    # elif sort_by == 'status_desc':
    #     query = query.order_by(ProductSite.status.desc())
    #
    # query = query.offset((page - 1) * per_page).limit(per_page)
    # result = await db.execute(query)
    # products = result.scalars().all()
    # cards = []
    # for product in products:
    #     cards.append({
    #         "product_id": product.id,
    #         # "site_id": product.site_id,
    #         # "name": product.name,
    #         "slug": product.slug,
    #         # "description": product.description,
    #         # "price": product.price,
    #         "active": product.active,
    #         "status": product.status,
    #         "create_at": product.create_at,
    #         "update_at": product.update_at,
    #         "categories": [{"name": c.name, "slug": c.slug, "status": c.status} for c in product.categories],
    #         "parameters": [{"name": p.name, "tag": p.tag, "tag": p.tag, "value" p.value} for p in product.parameters],
    #     })
    resp = {
        "sites": cards,
        "total": total,
        # "page": page,
        # "per_page": per_page,
        # "pages": (total + per_page - 1) // per_page if total else 0,
    }
    return resp

