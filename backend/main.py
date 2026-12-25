from contextlib import asynccontextmanager
from datetime import date
from hashlib import sha256
import re
import sqlite3
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Path as ApiPath, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from pydantic import BaseModel, BeforeValidator, Field
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backend.db import Base, SessionLocal, engine
from backend.models import FifoAllocation, FinancialOperation, IdempotentOperation, Marketplace, Product, Receipt, Sale
from backend.seed import seed_demo_data
from backend.services.analytics import EXPENSES, metrics, report
from backend.services.fifo import allocate_latest_sale, recalculate_fifo


@asynccontextmanager
async def lifespan(_app: FastAPI):
    with engine.begin() as connection:
        connection.execute(text("BEGIN IMMEDIATE"))
        new_schema = not inspect(connection).has_table("receipts")
        Base.metadata.create_all(bind=connection)
        connection.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_financial_sale ON financial_operations (sale_id)")
        with SessionLocal(bind=connection) as session:
            if new_schema and seed_demo_data(session):
                recalculate_fifo(session)
            session.commit()
    yield


app = FastAPI(title="EXPIM Management Analytics", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"], allow_headers=["*"],
)

frontend_dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, error: RequestValidationError):
    # Invalid inputs such as float infinity cannot themselves be encoded in JSON.
    detail = [{key: item[key] for key in ("loc", "msg", "type")} for item in error.errors()]
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(OperationalError)
async def database_error(_request: Request, error: OperationalError):
    code = getattr(error.orig, "sqlite_errorcode", 0) & 0xff
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return JSONResponse(status_code=503, headers={"Retry-After": "1"},
                            content={"detail": "База данных занята. Повторите операцию."})
    raise error


def replay(db: Session, scope: str, key: str | None, payload: BaseModel):
    if key is None:
        return None, None
    digest = sha256(payload.model_dump_json().encode()).hexdigest()
    existing = db.get(IdempotentOperation, (scope, key))
    if existing is not None and existing.payload_hash != digest:
        raise HTTPException(409, "Этот ключ уже использован для другой операции.")
    return existing, digest


def remember(db: Session, scope: str, key: str | None, digest: str | None, operation_id: int):
    if key is not None and digest is not None:
        db.add(IdempotentOperation(scope=scope, request_key=key, payload_hash=digest, operation_id=operation_id))


def get_db():
    with SessionLocal() as session:
        yield session


MAX_ID = 2**53 - 1
PathId = Annotated[int, ApiPath(gt=0, le=MAX_ID)]


def iso_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Ожидается дата в формате ГГГГ-ММ-ДД.")
    return value


IsoDate = Annotated[date, BeforeValidator(iso_date)]


class ReceiptInput(BaseModel):
    product_id: int = Field(strict=True, gt=0, le=MAX_ID)
    occurred_on: IsoDate
    quantity: int = Field(strict=True, gt=0, le=1_000_000)
    unit_cost_cents: int = Field(strict=True, ge=0, le=2_000_000_000)


class SaleInput(BaseModel):
    product_id: int = Field(strict=True, gt=0, le=MAX_ID)
    marketplace_id: int = Field(strict=True, gt=0, le=MAX_ID)
    occurred_on: IsoDate
    quantity: int = Field(strict=True, gt=0, le=1_000_000)
    unit_price_cents: int = Field(strict=True, ge=0, le=2_000_000_000)
    commission: int = Field(default=0, strict=True, ge=0, le=2_000_000_000)
    logistics: int = Field(default=0, strict=True, ge=0, le=2_000_000_000)
    advertising: int = Field(default=0, strict=True, ge=0, le=2_000_000_000)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/products")
def products(db: Session = Depends(get_db)):
    return [{"id": p.id, "sku": p.sku, "name": p.name} for p in db.scalars(select(Product).order_by(Product.id))]


@app.get("/api/marketplaces")
def marketplaces(db: Session = Depends(get_db)):
    return [{"id": m.id, "code": m.code, "name": m.name} for m in db.scalars(select(Marketplace).order_by(Marketplace.id))]


@app.get("/api/receipts")
def list_receipts(db: Session = Depends(get_db)):
    return [{"id": r.id, "product_id": r.product_id, "occurred_on": r.occurred_on,
             "quantity": r.quantity, "unit_cost_cents": r.unit_cost_cents}
            for r in db.scalars(select(Receipt).order_by(Receipt.occurred_on, Receipt.id))]


@app.get("/api/sales")
def list_sales(db: Session = Depends(get_db)):
    costs = select(
        FifoAllocation.sale_id,
        func.sum(FifoAllocation.quantity * FifoAllocation.unit_cost_cents).label("cogs_cents"),
    ).group_by(FifoAllocation.sale_id).subquery()
    query = select(
        Sale.id, Sale.product_id, Sale.marketplace_id, Sale.occurred_on, Sale.quantity, Sale.unit_price_cents,
        func.coalesce(costs.c.cogs_cents, 0).label("cogs_cents"),
    ).outerjoin(costs, costs.c.sale_id == Sale.id).order_by(Sale.occurred_on, Sale.id)
    return [dict(row) for row in db.execute(query).mappings()]


@app.get("/api/analytics/summary")
def summary(
    start: IsoDate | None = None, end: IsoDate | None = None,
    product_id: int | None = Query(default=None, gt=0, le=MAX_ID),
    marketplace_id: int | None = Query(default=None, gt=0, le=MAX_ID),
    limit: int | None = Query(default=None, ge=1, le=200),
    sales_offset: int = Query(default=0, ge=0, le=MAX_ID),
    receipts_offset: int = Query(default=0, ge=0, le=MAX_ID),
    db: Session = Depends(get_db),
):
    if start and end and start > end:
        raise HTTPException(422, "Дата начала позже даты окончания.")
    db.execute(text("BEGIN"))
    return report(db, start, end, product_id, marketplace_id, limit, sales_offset, receipts_offset)


@app.get("/api/sales/{sale_id}")
def sale_detail(sale_id: PathId, db: Session = Depends(get_db)):
    db.execute(text("BEGIN"))
    sale = db.get(Sale, sale_id)
    if sale is None:
        raise HTTPException(404, "Продажа не найдена.")
    allocations = db.execute(
        select(FifoAllocation, Receipt.occurred_on)
        .join(Receipt).where(FifoAllocation.sale_id == sale_id)
        .order_by(Receipt.occurred_on, Receipt.id)
    )
    expenses = db.scalars(
        select(FinancialOperation).where(
            FinancialOperation.sale_id == sale_id, FinancialOperation.kind.in_(EXPENSES)
        ).order_by(FinancialOperation.id)
    )
    layers = [
        {"receipt_id": a.receipt_id, "occurred_on": day, "quantity": a.quantity,
         "unit_cost_cents": a.unit_cost_cents, "total_cents": a.quantity * a.unit_cost_cents}
        for a, day in allocations
    ]
    expense_rows = [{"kind": e.kind, "amount_cents": e.amount_cents} for e in expenses]
    return {
        "occurred_on": sale.occurred_on,
        "product_id": sale.product_id,
        "marketplace_id": sale.marketplace_id,
        "quantity": sale.quantity,
        "unit_price_cents": sale.unit_price_cents,
        "metrics": metrics({
            "revenue_cents": sale.quantity * sale.unit_price_cents,
            "cogs_cents": sum(layer["total_cents"] for layer in layers),
            "expenses_cents": sum(row["amount_cents"] for row in expense_rows),
        }),
        "allocations": layers,
        "expenses": expense_rows,
    }


@app.post("/api/receipts", status_code=201)
def create_receipt(payload: ReceiptInput, db: Session = Depends(get_db),
                   key: str | None = Header(default=None, alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")):
    return save_receipt(payload, db, key=key)


@app.put("/api/receipts/{receipt_id}")
def update_receipt(receipt_id: PathId, payload: ReceiptInput, db: Session = Depends(get_db)):
    return save_receipt(payload, db, receipt_id)


def save_receipt(payload: ReceiptInput, db: Session, receipt_id: int | None = None, key: str | None = None):
    with db.begin():
        db.execute(text("BEGIN IMMEDIATE"))
        existing, digest = replay(db, "receipt", key, payload)
        if existing is not None:
            return {"id": existing.operation_id}
        if not db.get(Product, payload.product_id):
            raise HTTPException(404, "Товар не найден.")
        receipt = Receipt() if receipt_id is None else db.get(Receipt, receipt_id)
        if receipt is None:
            raise HTTPException(404, "Поступление не найдено.")
        products = {payload.product_id} if receipt_id is None else {payload.product_id, receipt.product_id}
        for field, value in payload.model_dump().items():
            setattr(receipt, field, value)
        db.add(receipt)
        db.flush()
        latest = last_sale_date(db, receipt.product_id)
        if receipt_id is not None or (latest is not None and latest > receipt.occurred_on):
            rebuild_inventory(db, products)
        remember(db, "receipt", key, digest, receipt.id)
    return {"id": receipt.id}


@app.post("/api/sales", status_code=201)
def create_sale(payload: SaleInput, db: Session = Depends(get_db),
                key: str | None = Header(default=None, alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")):
    return save_sale(payload, db, key=key)


@app.put("/api/sales/{sale_id}")
def update_sale(sale_id: PathId, payload: SaleInput, db: Session = Depends(get_db)):
    return save_sale(payload, db, sale_id)


def save_sale(payload: SaleInput, db: Session, sale_id: int | None = None, key: str | None = None):
    with db.begin():
        db.execute(text("BEGIN IMMEDIATE"))
        existing, digest = replay(db, "sale", key, payload)
        if existing is not None:
            return {"id": existing.operation_id}
        product = db.get(Product, payload.product_id)
        if not product or not db.get(Marketplace, payload.marketplace_id):
            raise HTTPException(404, "Товар или площадка не найдены.")
        sale = Sale() if sale_id is None else db.get(Sale, sale_id)
        if sale is None:
            raise HTTPException(404, "Продажа не найдена.")
        products = {payload.product_id} if sale_id is None else {payload.product_id, sale.product_id}
        latest = last_sale_date(db, payload.product_id)
        if sale_id is not None:
            db.execute(delete(FinancialOperation).where(
                FinancialOperation.sale_id == sale_id, FinancialOperation.kind.in_(EXPENSES),
            ))
        for field, value in payload.model_dump(exclude=set(EXPENSES)).items():
            setattr(sale, field, value)
        db.add(sale)
        db.flush()
        for kind in EXPENSES:
            amount = getattr(payload, kind)
            if amount:
                db.add(FinancialOperation(
                    sale_id=sale.id, product_id=sale.product_id, marketplace_id=sale.marketplace_id,
                    occurred_on=sale.occurred_on, kind=kind, amount_cents=amount,
                ))
        if sale_id is None and (latest is None or latest <= sale.occurred_on):
            try:
                allocate_latest_sale(db, sale, product)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        else:
            rebuild_inventory(db, products)
        remember(db, "sale", key, digest, sale.id)
    return {"id": sale.id}


def last_sale_date(db: Session, product_id: int):
    return db.scalar(select(Sale.occurred_on).where(Sale.product_id == product_id)
                     .order_by(Sale.occurred_on.desc(), Sale.id.desc()).limit(1))


def rebuild_inventory(db: Session, product_ids: set[int]):
    db.flush()
    try:
        recalculate_fifo(db, product_ids)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


if frontend_dist.exists():
    app.mount("/", StaticFiles(directory=frontend_dist, html=True), name="frontend")
