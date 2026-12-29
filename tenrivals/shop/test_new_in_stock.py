from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from shop.catalog_utils import annotate_stock_listing_quantity
from shop.models import (
    Customer,
    Product,
    ProductCollection,
    ProductCollectionGroup,
    ProductListing,
    ProductListingChannel,
    ProductType,
    SalesOrder,
    SalesOrderLine,
    StockReceipt,
    StockUnit,
)
from shop.new_in_stock import flag_new_in_stock
from shop.sales_order_stock import take_lines_from_stock
from shop.stock_receipts import receive_stock_batch, undo_stock_receipt
from shop.stock_units import assign_received_on, at_noon, sync_on_hand_gaps

CHIP = 'class="product-tile__chip"'
SALE_CHIP = 'class="product-tile__chip product-tile__chip--sale"'
TODAY = date(2026, 12, 29)


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=dt_timezone.utc)


@override_settings(DEBUG=False, SECURE_SSL_REDIRECT=False)
class NewInStockTests(TestCase):
    def _product(self, name='Fresh Grip', *, listing=0, **extra) -> Product:
        fields = {
            'type': ProductType.ACCESSORIES,
            'brand': 'Tourna',
            'initial_price': Decimal('40.00'),
            'is_active': True,
            **extra,
        }
        product = Product.objects.create(name=name, **fields)
        ProductListing.objects.create(
            product=product, channel=ProductListingChannel.STOCK, quantity=listing
        )
        return product

    def _receive(self, product, on, qty=2, **kwargs) -> StockReceipt:
        """Receive a batch as if the receipt had been saved at ``on``."""
        when = on if isinstance(on, datetime) else at_noon(on)
        with patch('django.utils.timezone.now', return_value=when):
            return receive_stock_batch(
                product=product,
                quantity=qty,
                unit_landed_cost_gel=Decimal('10.00'),
                **kwargs,
            )

    def _sell(self, product, qty, on, channel=SalesOrderLine.SaleChannel.STOCK, *, take=True):
        customer, _ = Customer.objects.get_or_create(first_name='Shelf', last_name='Buyer')
        order = SalesOrder.objects.create(
            invoice_number=f'NEW-{SalesOrder.objects.count() + 1}',
            customer=customer,
            order_date=on,
            status=SalesOrder.Status.CONFIRMED,
        )
        line = SalesOrderLine.objects.create(
            order=order,
            product=product,
            product_type=product.type,
            quantity=qty,
            unit_price_gross=Decimal('40.00'),
            sale_channel=channel,
        )
        if take:
            take_lines_from_stock([line])
        return line

    def _is_new(self, product, today=TODAY) -> bool:
        row = annotate_stock_listing_quantity(Product.objects.filter(pk=product.pk)).get()
        flag_new_in_stock([row], today=today)
        return row.is_new_in_stock

    # --- window ---

    def test_recent_arrival_is_new_even_on_an_old_card(self):
        product = self._product()
        Product.objects.filter(pk=product.pk).update(created_at=_utc(2025, 1, 1))
        self._receive(product, date(2026, 12, 1))
        self.assertTrue(self._is_new(product))

    def test_old_arrival_is_not_new_on_a_fresh_card(self):
        product = self._product()
        self._receive(product, date(2026, 9, 30))
        self.assertFalse(self._is_new(product))

    def test_two_month_boundary(self):
        product = self._product()
        self._receive(product, date(2026, 10, 29))
        self.assertFalse(self._is_new(product, date(2026, 10, 28)))
        self.assertTrue(self._is_new(product, date(2026, 10, 29)))
        self.assertTrue(self._is_new(product, date(2026, 12, 29)))
        self.assertFalse(self._is_new(product, date(2026, 12, 30)))

    def test_boundary_when_the_target_month_is_shorter(self):
        product = self._product()
        self._receive(product, date(2026, 12, 31))
        self.assertTrue(self._is_new(product, date(2027, 2, 28)))
        self.assertFalse(self._is_new(product, date(2027, 3, 1)))

    def test_days_are_counted_in_tbilisi(self):
        product = self._product()
        # 21:00 UTC on 28 Oct is already 01:00 on 29 Oct in Tbilisi.
        self._receive(product, _utc(2026, 10, 28, 21, 0))
        row = annotate_stock_listing_quantity(Product.objects.filter(pk=product.pk)).get()
        for now, expected in (
            (_utc(2026, 12, 29, 19, 59), True),
            (_utc(2026, 12, 29, 20, 0), False),
        ):
            with patch('django.utils.timezone.now', return_value=now):
                flag_new_in_stock([row])
            self.assertIs(row.is_new_in_stock, expected)

    # --- unknown dates and availability ---

    def test_stock_typed_in_without_a_receipt_is_not_new(self):
        product = self._product(listing=3)
        self.assertFalse(self._is_new(product))
        sync_on_hand_gaps()
        self.assertFalse(self._is_new(product))

    def test_arrival_date_entered_by_staff_counts(self):
        product = self._product(listing=2)
        sync_on_hand_gaps()
        assign_received_on(
            product=product, variant_label='', quantity=2, received_on=date(2026, 12, 1)
        )
        self.assertTrue(self._is_new(product))
        self._receive(product, date(2026, 12, 20))
        self.assertTrue(self._is_new(product))

    def test_zero_stock_is_not_new(self):
        product = self._product()
        self._receive(product, date(2026, 12, 1), qty=1)
        self._sell(product, 1, date(2026, 12, 5))
        self.assertFalse(self._is_new(product))

    def test_cost_only_receipt_is_not_an_arrival(self):
        product = self._product(listing=2)
        self._receive(product, date(2026, 12, 1), add_to_stock=False)
        self.assertFalse(self._is_new(product))

    def test_undoing_the_receipt_removes_the_flag(self):
        product = self._product()
        receipt = self._receive(product, date(2026, 12, 1))
        undo_stock_receipt(receipt)
        self.assertFalse(self._is_new(product))

    # --- top-ups of an old SKU ---

    def test_top_up_does_not_renew_an_old_sku(self):
        product = self._product()
        self._receive(product, date(2026, 9, 30), qty=1)
        self._sell(product, 1, date(2026, 10, 5))
        self._receive(product, date(2026, 12, 20))
        self.assertFalse(self._is_new(product))

    def test_top_up_does_not_extend_the_window(self):
        product = self._product()
        self._receive(product, date(2026, 10, 29))
        self._receive(product, date(2026, 12, 20))
        self.assertTrue(self._is_new(product, date(2026, 12, 29)))
        self.assertFalse(self._is_new(product, date(2026, 12, 30)))

    def test_top_up_over_undated_stock_is_not_new(self):
        product = self._product(listing=3)
        self._receive(product, date(2026, 12, 20))
        self.assertFalse(self._is_new(product))
        sync_on_hand_gaps()
        self.assertFalse(self._is_new(product))

    def test_top_up_after_undated_stock_sold_out_is_not_new(self):
        product = self._product(listing=1)
        self._sell(product, 1, date(2026, 12, 10))
        self._receive(product, date(2026, 12, 20))
        self.assertFalse(self._is_new(product))

    def test_top_up_after_sales_older_than_the_ledger_is_not_new(self):
        product = self._product()
        self._sell(product, 1, date(2026, 6, 1), take=False)
        self._receive(product, date(2026, 12, 20))
        self.assertFalse(self._is_new(product))

    def test_receipt_older_than_the_ledger_keeps_its_date(self):
        product = self._product()
        self._receive(product, date(2026, 9, 1), qty=1)
        StockUnit.objects.filter(product=product).delete()
        ProductListing.objects.filter(product=product).update(quantity=0)
        self._receive(product, date(2026, 12, 20))
        self.assertFalse(self._is_new(product))

    def test_preorder_sale_before_the_first_arrival_does_not_block(self):
        product = self._product(listing=1)
        self._sell(product, 1, date(2026, 11, 1), SalesOrderLine.SaleChannel.PREORDER)
        self._receive(product, date(2026, 12, 20))
        self.assertTrue(self._is_new(product))

    # --- pages (real clock) ---

    def _get(self, url) -> str:
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_chip_appears_after_the_staff_receipt(self):
        product = self._product()
        self.assertNotIn(CHIP, self._get('/ge_en/shop/stock/'))
        staff = get_user_model().objects.create_superuser(
            email='new-chip@test.com', password='x-secret-1'
        )
        self.client.force_login(staff)
        response = self.client.post(
            reverse('administration:staff_stock_receive'),
            {
                'receive_token': 'n' * 32,
                'note': '',
                'lines-TOTAL_FORMS': '1',
                'lines-0-product': str(product.pk),
                'lines-0-quantity': '2',
                'lines-0-unit_cost': '10',
                'lines-0-add_to_stock': '1',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.client.logout()
        self.assertEqual(self._get('/ge_en/shop/stock/').count(CHIP), 1)

    def test_every_tile_surface_shows_the_chip_once(self):
        product = self._product(featured_product=True)
        self._receive(product, timezone.now())
        collection = ProductCollection.objects.create(title='Drop', slug='drop')
        for title in ('One', 'Two'):
            group = ProductCollectionGroup.objects.create(collection=collection, title=title)
            group.products.add(product)
        for url, count in (
            ('/ge_en/shop/', 1),
            ('/ge_en/shop/stock/', 1),
            ('/ge_en/shop/stock/accessories/', 1),
            ('/ge_en/shop/brands/tourna/', 1),
            ('/ge_en/shop/search/?q=Fresh', 1),
            ('/ge_en/shop/collections/drop/', 3),
        ):
            with self.subTest(url=url):
                self.assertEqual(self._get(url).count(CHIP), count)

    def test_preorder_and_coming_soon_tiles_have_no_chip(self):
        both = self._product('Fresh Both')
        self._receive(both, timezone.now())
        ProductListing.objects.create(
            product=both, channel=ProductListingChannel.PREORDER, quantity=3
        )
        self._product('Fresh Vitrine', in_stock=True)
        coming = Product.objects.create(
            name='Fresh Coming',
            type=ProductType.ACCESSORIES,
            initial_price=Decimal('40.00'),
        )
        ProductListing.objects.create(product=coming, channel=ProductListingChannel.PREORDER)
        preorder = self._get('/ge_en/shop/search/?q=Fresh&channel=preorder')
        self.assertIn('Fresh Both', preorder)
        self.assertIn('Fresh Coming', preorder)
        self.assertNotIn(CHIP, preorder)
        everything = self._get('/ge_en/shop/search/?q=Fresh')
        self.assertIn('Fresh Coming', everything)
        self.assertIn('Fresh Vitrine', everything)
        self.assertEqual(everything.count(CHIP), 1)

    def test_new_and_sale_chips_follow_each_other(self):
        product = self._product(actual_price=Decimal('30.00'))
        self._receive(product, timezone.now())
        html = self._get('/ge_en/shop/stock/')
        self.assertEqual(html.count(CHIP), 1)
        self.assertEqual(html.count(SALE_CHIP), 1)
        self.assertLess(html.index(CHIP), html.index(SALE_CHIP))
        self.assertIn('product-tile__price--sale">30.00', html)
        self.assertIn('product-tile__price-old">40.00', html)

    def test_sale_chip_needs_a_lower_price_and_stock(self):
        self._product('Fresh Discount', listing=2, actual_price=Decimal('30.00'))
        html = self._get('/ge_en/shop/stock/')
        self.assertEqual(html.count(SALE_CHIP), 1)
        self.assertNotIn(CHIP, html)
        Product.objects.update(actual_price=Decimal('40.00'))
        self.assertNotIn(SALE_CHIP, self._get('/ge_en/shop/stock/'))
        Product.objects.update(actual_price=None)
        self.assertNotIn(SALE_CHIP, self._get('/ge_en/shop/stock/'))
        Product.objects.update(actual_price=Decimal('30.00'))
        ProductListing.objects.update(quantity=0)
        self.assertNotIn(SALE_CHIP, self._get('/ge_en/shop/stock/'))

    def test_sale_chip_on_preorder_tiles_with_a_price(self):
        product = Product.objects.create(
            name='Fresh Preorder',
            type=ProductType.ACCESSORIES,
            initial_price=Decimal('40.00'),
            actual_price=Decimal('30.00'),
        )
        listing = ProductListing.objects.create(
            product=product, channel=ProductListingChannel.PREORDER, quantity=2
        )
        url = '/ge_en/shop/search/?q=Fresh&channel=preorder'
        self.assertEqual(self._get(url).count(SALE_CHIP), 1)
        listing.quantity = 0
        listing.save()
        self.assertNotIn(SALE_CHIP, self._get(url))

    def test_chips_are_localized(self):
        self._receive(self._product(actual_price=Decimal('30.00')), timezone.now())
        for locale, new, sale in (
            ('ge_en', 'New', 'Sale'),
            ('ge_ru', 'Новое', 'Скидка'),
            ('ge_ka', 'ახალი', 'აქცია'),
        ):
            with self.subTest(locale=locale):
                html = self._get(f'/{locale}/shop/stock/')
                self.assertIn(f'{CHIP}>{new}</span>', html)
                self.assertIn(f'{SALE_CHIP}>{sale}</span>', html)

    def test_query_count_does_not_grow_with_products(self):
        def count() -> int:
            with CaptureQueriesContext(connection) as queries:
                self._get('/ge_en/shop/stock/')
            return len(queries)

        self._receive(self._product('Fresh 0'), timezone.now())
        count()
        one = count()
        for i in range(1, 7):
            self._receive(self._product(f'Fresh {i}'), timezone.now() - timedelta(days=i))
        self.assertEqual(count(), one)
