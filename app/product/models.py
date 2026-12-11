from datetime import datetime, timezone
from typing import Optional, Any
import enum

from sqlalchemy import String, Text, JSON, Boolean, Integer, ForeignKey, DateTime, \
    Enum as SAEnum, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Site(Base):
    __tablename__ = "site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    last_update_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    create_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    update_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    products: Mapped[list["ProductSite"]] = relationship(
        "ProductSite", back_populates="site", lazy="noload", passive_deletes=True
    )


class Status(str, enum.Enum):
    not_file = "not_file"
    update = "update"
    new = "new"
    error = "error"
    unchanged = "unchanged"


class ProductSite(Base):
    __tablename__ = "products_site"
    __table_args__ = (
        UniqueConstraint("site_id", "external_id", name="uq_product_site_external"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    external_id: Mapped[Optional[str]] = mapped_column(String(300), nullable=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.not_file)
    create_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    update_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    categories: Mapped[list["CategorySite"]] = relationship(
        "CategorySite", secondary="product_to_category", back_populates="products",
        lazy="noload", passive_deletes=True,
    )
    parameters: Mapped[list["ParameterProductValue"]] = relationship(
        "ParameterProductValue", back_populates="product", lazy="noload",
        cascade="all, delete-orphan", passive_deletes=True,
    )
    site: Mapped["Site"] = relationship("Site", back_populates="products", lazy="selectin")


class ProductToCategory(Base):
    __tablename__ = "product_to_category"
    product_id: Mapped[int] = mapped_column(ForeignKey("products_site.id", ondelete="CASCADE"), primary_key=True, index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories_site.id", ondelete="CASCADE"), primary_key=True, index=True)


class CategorySite(Base):
    __tablename__ = "categories_site"
    __table_args__ = (
        UniqueConstraint("site_id", "slug", name="uq_category_site_slug"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(300), index=True)
    slug: Mapped[str] = mapped_column(String(300), index=True)
    parent_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("categories_site.id", ondelete="CASCADE"), nullable=True, index=True
    )
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.not_file)

    products: Mapped[list["ProductSite"]] = relationship(
        "ProductSite", secondary="product_to_category", back_populates="categories", lazy="noload"
    )
    children: Mapped[list["CategorySite"]] = relationship("CategorySite", back_populates="parent", lazy="noload")
    parent: Mapped[Optional["CategorySite"]] = relationship("CategorySite", back_populates="children", remote_side=[id], lazy="noload")


class TypeParameters(str, enum.Enum):
    STR = "str"
    INT = "int"
    FLOAT = "float"
    LIST = "list"
    BOOL = "bool"


class ParametersSite(Base):
    __tablename__ = "parameters_site"
    __table_args__ = (
        UniqueConstraint("site_id", "tag", "name", name="uq_parameter_site"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    name: Mapped[Optional[str]] = mapped_column(String(300), nullable=True, index=True)
    tag: Mapped[str] = mapped_column(String(300), index=True)
    type: Mapped[TypeParameters] = mapped_column(SAEnum(TypeParameters))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ParameterProductValue(Base):
    __tablename__ = "parameter_product_value"
    __table_args__ = (
        UniqueConstraint("product_id", "parameter_id", "sort_order", name="uq_product_param_order"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    parameter_id: Mapped[int] = mapped_column(ForeignKey("parameters_site.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products_site.id", ondelete="CASCADE"), index=True)
    to_sort: Mapped[bool] = mapped_column(Boolean, default=False)
    value: Mapped[Optional[Any]] = mapped_column(JSON)
    sort_order: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.not_file)

    product: Mapped["ProductSite"] = relationship(
        "ProductSite", back_populates="parameters", lazy="selectin", passive_deletes=True
    )
    parameter: Mapped["ParametersSite"] = relationship("ParametersSite", lazy="selectin")
