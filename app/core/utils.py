import re
import unicodedata

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def slugify(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).lower()
    value = re.sub(r"[^\w]+", "-", value, flags=re.UNICODE)
    value = value.replace("_", "-").strip("-")
    return value[:280]


async def unique_slug(db: AsyncSession, model, base: str, exclude_id: int = None) -> str:
    slug = base or "item"
    i = 1
    while True:
        query = select(model.id).where(model.slug == slug)
        if exclude_id:
            query = query.where(model.id != exclude_id)
        if not await db.scalar(query):
            return slug
        i += 1
        slug = f"{base}-{i}"

