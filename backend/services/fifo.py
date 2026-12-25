from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from backend.models import FifoAllocation, Product, Receipt, Sale


def recalculate_fifo(session: Session, product_ids: set[int] | None = None) -> None:
    """Rebuild allocations for all products in date, then stable ID order."""
    products_query = select(Product).order_by(Product.id)
    removal = delete(FifoAllocation)
    if product_ids is not None:
        products_query = products_query.where(Product.id.in_(product_ids))
        removal = removal.where(FifoAllocation.sale_id.in_(select(Sale.id).where(Sale.product_id.in_(product_ids))))
    session.execute(removal)
    products = list(session.scalars(products_query))
    for product in products:
        receipts = session.execute(select(Receipt.id, Receipt.occurred_on, Receipt.quantity, Receipt.unit_cost_cents)
                                   .where(Receipt.product_id == product.id).order_by(Receipt.occurred_on, Receipt.id))
        sales = session.execute(select(Sale.id, Sale.occurred_on, Sale.quantity)
                                .where(Sale.product_id == product.id).order_by(Sale.occurred_on, Sale.id))
        queue = [[r, r.quantity] for r in receipts]
        receipt_index = 0
        batch = []
        for sale in sales:
            remaining = sale.quantity
            while remaining:
                while receipt_index < len(queue) and queue[receipt_index][1] == 0:
                    receipt_index += 1
                if receipt_index >= len(queue) or queue[receipt_index][0].occurred_on > sale.occurred_on:
                    raise ValueError(f"Недостаточно остатка для товара {product.name} на {sale.occurred_on:%d.%m.%Y}.")
                receipt, available = queue[receipt_index]
                allocated = min(remaining, available)
                batch.append(dict(sale_id=sale.id, receipt_id=receipt.id,
                                  quantity=allocated, unit_cost_cents=receipt.unit_cost_cents))
                if len(batch) == 1000:
                    session.execute(insert(FifoAllocation), batch)
                    batch.clear()
                queue[receipt_index][1] -= allocated
                remaining -= allocated
        if batch:
            session.execute(insert(FifoAllocation), batch)


def allocate_latest_sale(session: Session, sale: Sale, product: Product) -> None:
    """Consume the open receipt balances when no later sale has been allocated."""
    consumed = select(func.coalesce(func.sum(FifoAllocation.quantity), 0)).where(
        FifoAllocation.receipt_id == Receipt.id
    ).correlate(Receipt).scalar_subquery()
    balance = Receipt.quantity - consumed
    layers = session.execute(
        select(Receipt.id, Receipt.unit_cost_cents, balance.label("balance"))
        .where(Receipt.product_id == sale.product_id, Receipt.occurred_on <= sale.occurred_on, balance > 0)
        .order_by(Receipt.occurred_on, Receipt.id)
    )
    remaining = sale.quantity
    rows = []
    for layer in layers:
        quantity = min(remaining, layer.balance)
        rows.append(dict(sale_id=sale.id, receipt_id=layer.id, quantity=quantity, unit_cost_cents=layer.unit_cost_cents))
        remaining -= quantity
        if not remaining:
            break
    layers.close()
    if remaining:
        raise ValueError(f"Недостаточно остатка для товара {product.name} на {sale.occurred_on:%d.%m.%Y}.")
    session.execute(insert(FifoAllocation), rows)
