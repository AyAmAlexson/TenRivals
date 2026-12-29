"""“New” chip on product tiles: first arrival in STOCK at most two calendar months ago.

The arrival date is ``StockUnit.received_at``: stamped by a stock receipt, or
entered by staff on the Arrival dates page. ``Product.created_at`` is never used.
Units already sold or written off still count, so a top-up does not make an old
SKU new again.

The shelf ledger started later than the shop, so part of the stock has no known
arrival. When anything shows the SKU was on the shelf before its first dated
arrival, the date is unknown and the tile gets no chip.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from django.db.models import Count, Exists, Min, OuterRef, Q
from django.utils import timezone

from .models import SalesOrderLine, StockReceipt, StockUnit

SHOP_TZ = ZoneInfo('Asia/Tbilisi')
NEW_FOR = relativedelta(months=2)


def _shop_day(value: datetime) -> date:
    return timezone.localtime(value, SHOP_TZ).date()


def _is_recent(arrived_on: date, today: date) -> bool:
    """The day exactly two months after arrival is still new; the next day is not."""
    return arrived_on <= today <= arrived_on + NEW_FOR


def flag_new_in_stock(products, *, today: date | None = None) -> None:
    """Set ``is_new_in_stock`` on loaded products annotated with ``stock_listing_qty``.

    Read-only. Runs at most three queries whatever the number of products.
    """
    today = today or _shop_day(timezone.now())
    products = list(products)
    on_shelf: dict[int, int] = {}
    for product in products:
        product.is_new_in_stock = False
        qty = int(getattr(product, 'stock_listing_qty', 0) or 0)
        if qty > 0:
            on_shelf[product.pk] = qty
    if not on_shelf:
        return

    arrivals = _known_arrivals(on_shelf)
    recent = {pk: day for pk, day in arrivals.items() if _is_recent(day, today)}
    if not recent:
        return

    # Shelf sales older than the first dated arrival: the SKU was sold here before.
    first_sales = dict(
        SalesOrderLine.objects.filter(
            product_id__in=recent,
            sale_channel=SalesOrderLine.SaleChannel.STOCK,
        )
        .values_list('product_id')
        .annotate(first=Min('order__order_date'))
    )
    new_ids = {
        pk for pk, day in recent.items() if pk not in first_sales or first_sales[pk] >= day
    }
    for product in products:
        product.is_new_in_stock = product.pk in new_ids


def _known_arrivals(on_shelf: dict[int, int]) -> dict[int, date]:
    """First arrival day per product, leaving out products with stock of unknown age."""
    units = {
        row['product_id']: row
        for row in StockUnit.objects.filter(product_id__in=on_shelf)
        .values('product_id')
        .annotate(
            first=Min('received_at'),
            on_hand=Count('pk', filter=Q(status=StockUnit.Status.ON_HAND)),
            # A piece handed over on a preorder was never regular shelf stock.
            undated=Count(
                'pk',
                filter=Q(received_at__isnull=True)
                & (
                    Q(sales_order_line__isnull=True)
                    | ~Q(sales_order_line__sale_channel=SalesOrderLine.SaleChannel.PREORDER)
                ),
            ),
        )
    }
    first_receipts: dict[int, StockReceipt] = {}
    for receipt in (
        StockReceipt.objects.filter(product_id__in=units, stock_added=True)
        .annotate(has_units=Exists(StockUnit.objects.filter(receipt=OuterRef('pk'))))
        .order_by('created_at', 'pk')
    ):
        first_receipts.setdefault(receipt.product_id, receipt)

    arrivals: dict[int, date] = {}
    for pk, row in units.items():
        # Fewer units than the listing: the gap predates the ledger or was typed in by hand.
        if row['first'] is None or row['undated'] or row['on_hand'] < on_shelf[pk]:
            continue
        day = _shop_day(row['first'])
        receipt = first_receipts.get(pk)
        if receipt is not None:
            received_on = _shop_day(receipt.created_at)
            if receipt.on_hand_before and day >= received_on:
                continue
            if not receipt.has_units:
                day = min(day, received_on)
        arrivals[pk] = day
    return arrivals
