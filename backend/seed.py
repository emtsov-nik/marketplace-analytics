from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import FinancialOperation, Marketplace, Product, Receipt, Sale


def seed_demo_data(session: Session) -> bool:
    """Idempotent small dataset based on the supplied EXPIM task."""
    ozon = session.scalar(select(Marketplace).where(Marketplace.code == "ozon"))
    if not ozon:
        ozon = Marketplace(code="ozon", name="Ozon")
        session.add(ozon)
    wb = session.scalar(select(Marketplace).where(Marketplace.code == "wb"))
    if not wb:
        wb = Marketplace(code="wb", name="Wildberries")
        session.add(wb)
    products = {}
    for sku, name in (("A", "Товар А"), ("B", "Товар Б")):
        product = session.scalar(select(Product).where(Product.sku == sku))
        if not product:
            product = Product(sku=sku, name=name)
            session.add(product)
        products[sku] = product
    session.flush()
    if session.scalar(select(Receipt.id).limit(1)) is not None:
        return False

    receipts = [
        Receipt(product_id=products["A"].id, occurred_on=date(2026, 12, 1), quantity=1, unit_cost_cents=80_000),
        Receipt(product_id=products["A"].id, occurred_on=date(2026, 12, 3), quantity=3, unit_cost_cents=100_000),
        Receipt(product_id=products["B"].id, occurred_on=date(2026, 12, 4), quantity=5, unit_cost_cents=60_000),
    ]
    session.add_all(receipts)
    session.flush()
    sales = [
        Sale(product_id=products["A"].id, marketplace_id=ozon.id, occurred_on=date(2026, 12, 5), quantity=2, unit_price_cents=150_000),
        Sale(product_id=products["A"].id, marketplace_id=wb.id, occurred_on=date(2026, 12, 6), quantity=1, unit_price_cents=150_000),
        Sale(product_id=products["B"].id, marketplace_id=ozon.id, occurred_on=date(2026, 12, 7), quantity=2, unit_price_cents=120_000),
    ]
    session.add_all(sales)
    session.flush()
    expenses = [
        (sales[0], "commission", 30_000), (sales[0], "logistics", 10_000), (sales[0], "advertising", 15_000),
        (sales[1], "commission", 15_000), (sales[1], "logistics", 5_000), (sales[1], "advertising", 10_000),
        (sales[2], "commission", 24_000), (sales[2], "logistics", 12_000), (sales[2], "advertising", 8_000),
    ]
    session.add_all([
        FinancialOperation(
            product_id=sale.product_id, marketplace_id=sale.marketplace_id, sale_id=sale.id,
            occurred_on=sale.occurred_on, kind=kind, amount_cents=amount,
        ) for sale, kind, amount in expenses
    ])
    return True
