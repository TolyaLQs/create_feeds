from typing import Optional

from pydantic import BaseModel, Field


class SiteCreate(BaseModel):
    # name необязателен: если не передан — каталог получит имя «Каталог N»
    name: Optional[str] = Field(None, min_length=2, max_length=64)


class SiteUpdate(BaseModel):
    name: str = Field(..., min_length=2, max_length=64)


class ProductUpdate(BaseModel):
    active: Optional[bool] = None
    status: Optional[str] = Field(None, pattern="^(not_file|update|new|error|unchanged)$")
