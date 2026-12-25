from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db import Base


class IdempotentOperation(Base):
    __tablename__ = "idempotent_operations"

    scope: Mapped[str] = mapped_column(String(20), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    operation_id: Mapped[int] = mapped_column(Integer, nullable=False)


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (CheckConstraint("is_active IN (0, 1)"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


class Marketplace(Base):
    __tablename__ = "marketplaces"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)


class MarketplaceProduct(Base):
    __tablename__ = "marketplace_products"
    __table_args__ = (
        UniqueConstraint("marketplace_id", "external_product_id", name="uq_marketplace_external_product"),
        Index("ix_marketplace_products_product", "product_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    marketplace_id: Mapped[int] = mapped_column(ForeignKey("marketplaces.id", ondelete="RESTRICT"), nullable=False)
    external_product_id: Mapped[str] = mapped_column(String(150), nullable=False)
    external_sku: Mapped[str | None] = mapped_column(String(150))


class Receipt(Base):
    __tablename__ = "receipts"
    __table_args__ = (
        CheckConstraint("quantity > 0"),
        CheckConstraint("unit_cost_cents >= 0"),
        UniqueConstraint("source", "external_id", name="uq_receipt_source_external"),
        Index("ix_receipts_product_date_id", "product_id", "occurred_on", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_cost_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), default="manual", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (
        CheckConstraint("quantity > 0"),
        CheckConstraint("unit_price_cents >= 0"),
        UniqueConstraint("source", "external_id", name="uq_sale_source_external"),
        Index("ix_sales_product_date_id", "product_id", "occurred_on", "id"),
        Index("ix_sales_marketplace_date", "marketplace_id", "occurred_on"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    marketplace_id: Mapped[int] = mapped_column(ForeignKey("marketplaces.id", ondelete="RESTRICT"), nullable=False)
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), default="manual", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    fifo_allocations: Mapped[list["FifoAllocation"]] = relationship(back_populates="sale", cascade="all, delete-orphan")


class Return(Base):
    __tablename__ = "returns"
    __table_args__ = (
        CheckConstraint("quantity > 0"),
        UniqueConstraint("source", "external_id", name="uq_return_source_external"),
        Index("ix_returns_product_date_id", "product_id", "occurred_on", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id", ondelete="RESTRICT"))
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), default="manual", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(200))


class FinancialOperation(Base):
    __tablename__ = "financial_operations"
    __table_args__ = (
        CheckConstraint("amount_cents >= 0"),
        UniqueConstraint("source", "external_id", name="uq_financial_source_external"),
        Index("ix_financial_date_marketplace", "occurred_on", "marketplace_id"),
        Index("ix_financial_product_date", "product_id", "occurred_on"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    marketplace_id: Mapped[int | None] = mapped_column(ForeignKey("marketplaces.id", ondelete="RESTRICT"))
    sale_id: Mapped[int | None] = mapped_column(ForeignKey("sales.id", ondelete="RESTRICT"))
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(40), default="manual", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(200))


class FifoAllocation(Base):
    __tablename__ = "fifo_allocations"
    __table_args__ = (
        CheckConstraint("quantity > 0"),
        CheckConstraint("unit_cost_cents >= 0"),
        UniqueConstraint("sale_id", "receipt_id", name="uq_fifo_sale_receipt"),
        Index("ix_fifo_receipt", "receipt_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sale_id: Mapped[int] = mapped_column(ForeignKey("sales.id", ondelete="CASCADE"), nullable=False)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("receipts.id", ondelete="RESTRICT"), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_cost_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    sale: Mapped[Sale] = relationship(back_populates="fifo_allocations")
