from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional

from app.core.database import get_db
from app.core.auth import get_current_user, token_expired, hash_token
from app.core.utils import slugify, unique_slug
from app.user.models import User, AuthToken
from app.product.models import ProductSite


router = APIRouter(prefix="/products", tags=["products"])

@router.get("/", response_model=dict)
async def product_list(
        user: User = Depends(get_current_user),
        sort_by: str = Query(default="name", pattern="^(new|update|status)$"),
        status: str = Query(default=None, pattern="^(not_file|update|new_product|error|unchanged')$"),
        page: int = Query(defaut=1, ge=1),
        per_page: int = Query(default=25, ge=1, le=100),
        db: AsyncSession = Depends(get_db),
):
    if status:
        query = select(ProductSite).where(ProductSite.status == status, ProductSite.author_id.id == user.id)
    else:
        query = select(ProductSite).where(ProductSite.author_id.id == user.id)

    count_query = select(func.count()).select_from(query.subquery())
    total = await db.scalar(count_query)
    if sort_by == 'new':
        query = query.order_by(ProductSite.create_at.desc())
    elif sort_by == 'update':
        query = query.order_by(ProductSite.update_at.desc())
    elif sort_by == 'status_asc':
        query = query.order_by(ProductSite.status.asc())
    elif sort_by == 'status_desc':
        query = query.order_by(ProductSite.status.desc())

    query = query.offset((page - 1) * per_page).limit(per_page)
    result = await db.execute(query)
    products = result.scalars().all()
    cards = []
    for product in products:
        cards.append({
            "product_id": product.id,
            # "site_id": product.site_id,
            # "name": product.name,
            "slug": product.slug,
            # "description": product.description,
            # "price": product.price,
            "active": product.active,
            "status": product.status,
            "create_at": product.create_at,
            "update_at": product.update_at,
            "categories": [{"name": c.name, "slug": c.slug, "status": c.status} for c in product.categories],
            "parameters": [{"name": p.name, "tag": p.tag, "tag": p.tag, "value" p.value} for p in product.parameters],
        })
    resp = {
        "products": cards,
        "total": total,
        "page": page,
        "per_page": per_page,
        "pages": (total + per_page - 1) // per_page if total else 0,
    }
    return resp

