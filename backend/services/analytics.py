from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import bindparam, func, select, text

from backend.models import FifoAllocation, Receipt, Sale

EXPENSES = ("commission", "logistics", "advertising")
MONEY_FIELDS = ("revenue_cents", "cogs_cents", "expenses_cents")

# Aggregate each one-to-many relation before joining to avoid multiplying sales.
SALES_REPORT = text("""
WITH selected AS (
    SELECT * FROM sales
    WHERE (:start IS NULL OR occurred_on >= :start)
      AND (:end IS NULL OR occurred_on <= :end)
      AND (:product IS NULL OR product_id = :product)
      AND (:market IS NULL OR marketplace_id = :market)
), costs AS (
    SELECT f.sale_id, SUM(f.quantity * f.unit_cost_cents) AS cogs_cents
    FROM fifo_allocations f JOIN selected s ON s.id = f.sale_id GROUP BY f.sale_id
), expenses AS (
    SELECT f.sale_id, SUM(f.amount_cents) AS expenses_cents
    FROM financial_operations f JOIN selected s ON s.id = f.sale_id
    WHERE f.kind IN :kinds GROUP BY f.sale_id
)
SELECT s.id, s.occurred_on, s.product_id, s.marketplace_id, s.quantity, s.unit_price_cents,
       CAST(s.quantity AS BIGINT) * s.unit_price_cents AS revenue_cents,
       COALESCE(c.cogs_cents, 0) AS cogs_cents, COALESCE(e.expenses_cents, 0) AS expenses_cents
FROM selected s LEFT JOIN costs c ON c.sale_id = s.id
LEFT JOIN expenses e ON e.sale_id = s.id
ORDER BY s.occurred_on, s.id
""").bindparams(bindparam("kinds", expanding=True))


def metrics(values):
    profit = values["revenue_cents"] - values["cogs_cents"] - values["expenses_cents"]
    revenue = values["revenue_cents"]
    margin = (Decimal(profit) * 100 / revenue).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if revenue else 0
    return {key: wire_cents(amount) if key.endswith("_cents") else amount
            for key, amount in (*values.items(), ("profit_cents", profit))} | {
        "margin_percent": float(margin),
    }


def wire_cents(amount: int) -> int | str:
    return str(amount) if abs(amount) > 2**53 - 1 else amount


def empty_totals():
    return dict.fromkeys(MONEY_FIELDS, 0)


def report(db, start, end, product, market, limit=None, sales_offset=0, receipts_offset=0):
    sales = []
    sales_count = 0
    overall = empty_totals()
    keys = ("product_id", "marketplace_id", "occurred_on")
    buckets = {field: defaultdict(empty_totals) for field in keys}
    rows = db.execute(SALES_REPORT, {
            "start": start.isoformat() if start else None, "end": end.isoformat() if end else None,
            "product": product, "market": market, "kinds": EXPENSES,
    }).mappings()
    for row in rows:
        if limit is None or sales_offset <= sales_count < sales_offset + limit:
            sales.append(metrics(dict(row)))
        sales_count += 1
        subtotals = [overall, *(buckets[field][row[field]] for field in keys)]
        for field in MONEY_FIELDS:
            for subtotal in subtotals:
                subtotal[field] += row[field]

    chart_interval = "day"
    if limit is not None and len(buckets["occurred_on"]) > 60:
        daily = buckets["occurred_on"]
        chart_interval = "month" if len({key[:7] for key in daily}) <= 60 else "year"
        size = 7 if chart_interval == "month" else 4
        buckets["occurred_on"] = aggregate_dates(daily, size)
        if len(buckets["occurred_on"]) > 60:
            chart_interval = "period"
            buckets["occurred_on"] = {"": overall}
    groups = {}
    for field, values in buckets.items():
        groups[field] = [{field: key, **metrics(values[key])} for key in sorted(values)]

    receipt_query = select(Receipt.id, Receipt.product_id, Receipt.occurred_on, Receipt.quantity,
                           Receipt.unit_cost_cents).order_by(Receipt.occurred_on, Receipt.id)
    if product is not None:
        receipt_query = receipt_query.where(Receipt.product_id == product)
    if end:
        receipt_query = receipt_query.where(Receipt.occurred_on <= end)
    used = select(FifoAllocation.receipt_id, func.sum(FifoAllocation.quantity)).join(
        Sale, Sale.id == FifoAllocation.sale_id
    ).group_by(FifoAllocation.receipt_id)
    if end:
        used = used.where(Sale.occurred_on <= end)
    used_by_receipt = dict(db.execute(used).all())
    stock = {}
    receipts = []
    receipts_count = 0
    for receipt in db.execute(receipt_query).mappings():
        quantity = receipt.quantity - used_by_receipt.get(receipt.id, 0)
        item = stock.setdefault(receipt.product_id, {
            "product_id": receipt.product_id, "quantity": 0, "value_cents": 0,
        })
        item["quantity"] += quantity
        item["value_cents"] += quantity * receipt.unit_cost_cents
        if start is None or receipt.occurred_on >= start:
            if limit is None or receipts_offset <= receipts_count < receipts_offset + limit:
                receipts.append(dict(receipt))
            receipts_count += 1
    return {
        **metrics(overall),
        "stock_quantity": sum(row["quantity"] for row in stock.values()),
        "stock_value_cents": wire_cents(sum(row["value_cents"] for row in stock.values())),
        "stock": [{**row, "value_cents": wire_cents(row["value_cents"])} for row in stock.values()], "sales": sales,
        "receipts": receipts, "receipts_count": receipts_count, "sales_count": sales_count,
        "by_product": groups["product_id"], "by_marketplace": groups["marketplace_id"],
        "daily": groups["occurred_on"], "chart_interval": chart_interval,
    }


def aggregate_dates(daily, size):
    grouped = defaultdict(empty_totals)
    for day, metrics_for_day in daily.items():
        for field in MONEY_FIELDS:
            grouped[day[:size]][field] += metrics_for_day[field]
    return grouped
