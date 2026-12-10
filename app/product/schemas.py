from pydantic import BaseModel, Field
from typing import Optional
from app.product.models import Site

class SiteCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
