from datetime import datetime
from sqlalchemy import String, Text, JSON, Boolean, Integer, Float, ForeignKey, DateTime, Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column, relationship
import enum
from app.core.database import Base
from typing import Optional, Union


class Site(Base):
    __tablename__ = "site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64), default=lambda: f"site {id}")
    last_update_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=None)
    create_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    update_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    products: Mapped[list["ProductSite"]] = relationship("ProductSite", back_populates="site", lazy="selectin")


class Status(str, enum.Enum):
    not_file = 'not_file'
    update = 'update'
    new = 'new'
    error = 'error'
    unchanged = 'unchanged'


class ProductSite(Base):
    __tablename__ = "products_site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    # site_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    # name: Mapped[str] = mapped_column(String(300), index=True)
    # slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    # description: Mapped[Optional[str]] = mapped_column(Text, default="")
    # price: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.new)
    create_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    update_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    categories: Mapped[list["CategorySite"]] = relationship("CategorySite", secondary="product_to_category",
                                                            back_populates="products", lazy="selectin")
    parameters: Mapped[list["ParameterProductValue"]] = relationship("ParameterProductValue",
                                                                  back_populates="product", lazy="selectin")
    site: Mapped["Site"] = relationship("Site", back_populates="products", lazy="selectin")


class ProductToCategory(Base):
    __tablename__ = "product_to_category"
    product_id: Mapped[int] = mapped_column(ForeignKey("products_site.id", ondelete="CASCADE"),
                                            primary_key=True, index=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories_site.id", ondelete="CASCADE"),
                                             primary_key=True, index=True)


class CategorySite(Base):
    __tablename__ = "categories_site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    name: Mapped[int] = mapped_column(String(300), index=True)
    slug: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    parent_id: Mapped[Optional[int]] = mapped_column(Integer, default=0, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.new)

    products: Mapped[list["ProductSite"]] = relationship("ProductSite", secondary="product_to_category",
                                                         back_populates="categories", lazy="selectin")

class TypeParameters(str, enum.Enum):
    "Статусы параметров"
    STR = "str"
    INT = "int"
    LIST = "list"


class ParametersSite(Base):
    __tablename__ = "parameters_site"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("site.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(300), nullable=True, index=True)
    tag: Mapped[str] = mapped_column(String(300), index=True)
    type: Mapped[TypeParameters] = mapped_column(SAEnum(TypeParameters))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class ParameterProductValue(Base):
    __tablename__ = "parameter_product_value"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    parameter_id: Mapped[int] = mapped_column(ForeignKey("parameters_site.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products_site.id", ondelete="CASCADE"), index=True)
    to_sort: Mapped[bool] = mapped_column(Boolean, default=False,)
    value: Mapped[Optional[Union[str, int, list]]] = mapped_column(JSON)
    order: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[Status] = mapped_column(SAEnum(Status), default=Status.new)

    product: Mapped["ProductSite"] = relationship("ProductSite", back_populates="parameters", lazy="selectin")
    parameter: Mapped["ParametersSite"] = relationship("ParametersSite", lazy="selectin")

