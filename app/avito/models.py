from datetime import datetime
from sqlalchemy import String, Text, JSON, Boolean, Integer, Float, ForeignKey, DateTime, Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship
import enum
from app.core.database import Base
from typing import Optional, Union

class AvitoProduct(Base):
    __tablename__ = "avito_product"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    avito_id: Mapped[int] = mapped_column(Integer, index=True, unique=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    description: Mapped[str] = mapped_column(Text, default="")
    price: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[bool] = mapped_column(Boolean, default=True)
    create_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    update_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    categories: Mapped[list["AvitoCategory"]] = relationship("AvitoCategory", secondary="avito_product_to_category", back_populates="products")


class AvitoCategory(Base):
    __tablename__ = "avito_category"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    status: Mapped[bool] = mapped_column(Boolean, default=True)

    products: Mapped[list["AvitoProduct"]] = relationship("AvitoProduct", secondary="avito_product_to_category", back_populates="categories", lazy="selectin")


class AvitoProductToCategory(Base):
    __tablename__ = "avito_product_to_category"
    product_id: Mapped[int] = mapped_column(ForeignKey("avito_product.id", ondelete="CASCADE"), primary_key=True, index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("avito_category.id", ondelete="CASCADE"), primary_key=True, index=True)
