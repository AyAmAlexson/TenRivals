"""Ahrefs 2026-12-07 storefront SEO: sitemap, canonicals, JSON-LD, noindex."""

import json
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from shop.models import (
    CourtSurface,
    Product,
    ProductListing,
    ProductListingChannel,
    ProductType,
    Shoe,
)
from shop.seo_catalog import clean_catalog_target


class AhrefsSitemapTests(TestCase):
    def setUp(self):
        self.racket = Product.objects.create(
            type=ProductType.RACKET,
            name='Wilson Blade SEO',
            brand='Wilson',
            initial_price=Decimal('159.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=self.racket,
            channel=ProductListingChannel.STOCK,
            quantity=2,
        )
        self.shoe = Shoe.objects.create(
            type=ProductType.MENS_SHOES,
            name='New Balance Grass SEO',
            brand='New Balance',
            initial_price=Decimal('220.00'),
            in_stock=True,
            is_active=True,
            surface=CourtSurface.GRASS,
        )
        ProductListing.objects.create(
            product=self.shoe,
            channel=ProductListingChannel.STOCK,
            quantity=1,
        )
        hidden = Product.objects.create(
            type=ProductType.RACKET,
            name='Withdrawn Racket',
            brand='Wilson',
            initial_price=Decimal('90.00'),
            in_stock=True,
            is_active=False,
        )
        ProductListing.objects.create(
            product=hidden,
            channel=ProductListingChannel.STOCK,
            quantity=4,
        )
        self.hidden_pk = hidden.pk

    def test_sitemap_lists_public_catalog_and_skips_utility_urls(self):
        response = self.client.get('/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('/ge_en/shop/stock/rackets/', body)
        self.assertIn('/ge_en/shop/stock/rackets/wilson/', body)
        self.assertIn('/ge_en/shop/stock/mens-shoes/', body)
        self.assertIn('/ge_en/shop/stock/mens-shoes/new-balance/', body)
        self.assertIn('/ge_en/shop/stock/mens-shoes/new-balance/grass/', body)
        self.assertIn(f'/ge_en/shop/product/{self.racket.pk}/', body)
        self.assertIn(f'/ge_en/shop/product/{self.shoe.pk}/', body)
        self.assertNotIn(f'/ge_en/shop/product/{self.hidden_pk}/', body)
        self.assertIn('/ge_en/shop/order-for-me/</loc>', body)
        self.assertNotIn('/ge_en/shop/order-for-me/request/', body)
        for path in (
            '/ge_en/shop/cart/',
            '/ge_en/shop/checkout/',
            '/ge_en/shop/search/',
        ):
            self.assertNotIn(path, body)
        self.assertIn('2026-12-02', body)
        self.assertIn('2026-05-08', body)


class AhrefsJsonLdTests(TestCase):
    def test_catalog_is_online_store_without_a_street_address(self):
        response = self.client.get('/ge_en/shop/stock/rackets/')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('"@type": "OnlineStore"', body)
        self.assertIn('#onlinestore', body)
        self.assertNotIn('"@type": "Store"', body)
        self.assertNotIn('streetAddress', body)
        self.assertNotIn('"@type": "Product"', body)

    def test_shoe_listing_is_item_list_not_a_product(self):
        shoe = Shoe.objects.create(
            type=ProductType.MENS_SHOES,
            name='New Balance Grass Card',
            brand='New Balance',
            initial_price=Decimal('210.00'),
            in_stock=True,
            is_active=True,
            surface=CourtSurface.GRASS,
        )
        ProductListing.objects.create(
            product=shoe,
            channel=ProductListingChannel.STOCK,
            quantity=1,
        )
        response = self.client.get('/ge_en/shop/stock/mens-shoes/new-balance/grass/')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('"@type": "ItemList"', body)
        self.assertIn('New Balance Grass Card', body)
        self.assertNotIn('"@type": "Product"', body)
        self.assertIn('rel="canonical" href="https://tenrivals.com/ge_en/shop/stock/mens-shoes/new-balance/grass/"', body)

    def test_in_stock_pdp_offer_uses_gel_and_shown_price(self):
        product = Product.objects.create(
            type=ProductType.RACKET,
            name='In Stock Blade',
            brand='Wilson',
            initial_price=Decimal('159.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=product,
            channel=ProductListingChannel.STOCK,
            quantity=3,
        )
        response = self.client.get(f'/ge_en/shop/product/{product.pk}/')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('"@type": "Product"', body)
        self.assertIn('"priceCurrency": "GEL"', body)
        self.assertIn('"price": "159.00"', body)
        self.assertIn('https://schema.org/InStock', body)
        self.assertIn(f'rel="canonical" href="https://tenrivals.com/ge_en/shop/product/{product.pk}/"', body)
        self.assertNotIn('name="robots" content="noindex', body)

    def test_stock_card_without_a_price_omits_the_offer(self):
        product = Product.objects.create(
            type=ProductType.RACKET,
            name='Ask About This Racket',
            brand='Wilson',
            initial_price=Decimal('159.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=product,
            channel=ProductListingChannel.STOCK,
            quantity=0,
        )
        response = self.client.get(f'/ge_en/shop/product/{product.pk}/')
        self.assertEqual(response.status_code, 200)
        payload = _json_ld_nodes(response.content.decode())
        product_node = next(node for node in payload if node.get('@type') == 'Product')
        self.assertNotIn('offers', product_node)

    def test_preorder_offer_is_preorder(self):
        product = Product.objects.create(
            type=ProductType.RACKET,
            name='Preorder Blade',
            brand='Wilson',
            initial_price=Decimal('100.00'),
            is_active=True,
            in_stock=False,
        )
        ProductListing.objects.create(
            product=product,
            channel=ProductListingChannel.PREORDER,
            quantity=1,
        )
        response = self.client.get(f'/ge_en/shop/product/{product.pk}/')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('https://schema.org/PreOrder', body)
        self.assertIn('"priceCurrency": "GEL"', body)

    def test_articles_publish_real_dates(self):
        size_guide = self.client.get('/ge_en/shop/info/size-guide/')
        self.assertEqual(size_guide.status_code, 200)
        guide_body = size_guide.content.decode()
        self.assertIn('datetime="2026-04-08"', guide_body)
        self.assertIn('datetime="2026-12-02"', guide_body)
        self.assertIn('"datePublished": "2026-04-08"', guide_body)
        self.assertIn('"dateModified": "2026-12-02"', guide_body)
        self.assertIn('"@type": "Article"', guide_body)

        clay = self.client.get('/ge_en/shop/guides/clay-court-shoes-tbilisi/')
        self.assertContains(clay, 'datetime="2026-04-28"')
        self.assertContains(clay, 'datetime="2026-05-08"')
        self.assertContains(clay, '"dateModified": "2026-05-08"')

        weight = self.client.get('/ge_en/shop/guides/how-to-choose-racket-weight/')
        self.assertContains(weight, 'datetime="2026-04-28"')
        self.assertContains(weight, 'datetime="2026-12-02"')


class AhrefsCatalogUrlTests(TestCase):
    def test_dirty_racket_url_drops_path_duplicates_and_defaults(self):
        response = self.client.get(
            '/ge_en/shop/stock/rackets/wilson/',
            {'type': 'RACKET', 'brand': 'Wilson', 'w': 'all', 'head': 'ge101', 'pat': '18x20'},
        )
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response['Location'],
            '/ge_en/shop/stock/rackets/wilson/?head=ge101&pat=18x20',
        )

    def test_utm_survives_a_default_param_cleanup(self):
        response = self.client.get(
            '/ge_en/shop/stock/rackets/',
            {'utm_source': 'ig', 'type': 'RACKET'},
        )
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response['Location'], '/ge_en/shop/stock/rackets/?utm_source=ig')

    def test_facet_page_stays_200_with_noindex_and_clean_canonical(self):
        product = Product.objects.create(
            type=ProductType.RACKET,
            name='Facet Blade',
            brand='Wilson',
            initial_price=Decimal('10.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=product,
            channel=ProductListingChannel.STOCK,
            quantity=1,
        )
        response = self.client.get('/ge_en/shop/stock/rackets/wilson/?head=ge101&pat=18x20')
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('name="robots" content="noindex, follow"', body)
        self.assertIn(
            'rel="canonical" href="https://tenrivals.com/ge_en/shop/stock/rackets/wilson/"',
            body,
        )

    def test_clean_catalog_target_helper_keeps_unknown_params(self):
        request = self.client.get('/ge_en/shop/stock/bags/?color=red').wsgi_request
        # The bags URL has no duplicate of the path, so the helper leaves it.
        self.assertIsNone(
            clean_catalog_target(
                request_path=request.path,
                query=request.GET,
                site_locale='ge_en',
                path_type_slug='bags',
                path_brand_slug=None,
                path_surface_slug=None,
                locked_brand_name=None,
                resolved_brand_slug=None,
            )
        )

    def test_catalog_links_do_not_repeat_type_and_brand(self):
        product = Product.objects.create(
            type=ProductType.RACKET,
            name='Nav Racket',
            brand='Wilson',
            initial_price=Decimal('10.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=product,
            channel=ProductListingChannel.STOCK,
            quantity=1,
        )
        response = self.client.get('/ge_en/shop/stock/rackets/')
        body = response.content.decode()
        self.assertIn('href="/ge_en/shop/stock/rackets/wilson/"', body)
        self.assertNotIn('type=RACKET', body)
        self.assertNotIn('w=all', body)
        self.assertNotIn('sbrand=', body)
        self.assertIn(f'href="/ge_en/shop/product/{product.pk}/"', body)
        self.assertNotIn(f'/product/{product.pk}/?channel=stock', body)


class AhrefsUtilityPageTests(TestCase):
    def setUp(self):
        self.product = Product.objects.create(
            type=ProductType.ACCESSORIES,
            name='Checkout Grip SEO',
            initial_price=Decimal('40.00'),
            in_stock=True,
            is_active=True,
        )
        ProductListing.objects.create(
            product=self.product,
            channel=ProductListingChannel.STOCK,
            quantity=5,
        )

    def test_guest_sees_a_public_order_page(self):
        response = self.client.get('/ge_en/shop/order-for-me/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Sign in to get a quote')
        self.assertContains(
            response,
            'rel="canonical" href="https://tenrivals.com/ge_en/shop/order-for-me/"',
        )
        self.assertContains(
            response,
            '/accounts/login/?next=%2Fge_en%2Fshop%2Forder-for-me%2Frequest%2F',
        )
        self.assertNotContains(response, 'name="robots" content="noindex')
        self.assertNotIn('noindex', response.headers.get('X-Robots-Tag', ''))

    def test_guest_order_form_stays_behind_login(self):
        response = self.client.get('/ge_en/shop/order-for-me/request/')
        self.assertEqual(response.status_code, 302)
        location = response['Location']
        self.assertIn('/accounts/login/', location)
        self.assertIn('next=/ge_en/shop/order-for-me/request/', location)
        self.assertIn('noindex, nofollow', response['X-Robots-Tag'])

    def test_signed_in_customer_sees_the_order_form(self):
        user = get_user_model().objects.create_user(
            email='seo-order@example.com',
            password='secret-secret',
            first_name='Seo',
            last_name='Buyer',
        )
        self.client.force_login(user)
        landing = self.client.get('/ge_en/shop/order-for-me/')
        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, 'href="/ge_en/shop/order-for-me/request/"')
        response = self.client.get('/ge_en/shop/order-for-me/request/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="robots" content="noindex, nofollow"')
        self.assertContains(response, 'Contact details')
        self.assertIn('noindex, nofollow', response['X-Robots-Tag'])

    def test_empty_cart_checkout_returns_to_cart(self):
        response = self.client.get('/ge_en/shop/checkout/')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], '/ge_en/shop/cart/')
        self.assertIn('noindex, follow', response['X-Robots-Tag'])

    def test_cart_search_and_filled_checkout_are_noindex(self):
        cart = self.client.get('/ge_en/shop/cart/')
        self.assertEqual(cart.status_code, 200)
        self.assertContains(cart, 'name="robots" content="noindex, follow"')

        search = self.client.get('/ge_en/shop/search/', {'q': 'blade'})
        self.assertEqual(search.status_code, 200)
        self.assertContains(search, 'name="robots" content="noindex, follow"')

        added = self.client.post(
            '/ge_en/shop/cart/add/',
            data=json.dumps({'product_id': self.product.pk, 'quantity': 1}),
            content_type='application/json',
        )
        self.assertEqual(added.status_code, 200)
        checkout = self.client.get('/ge_en/shop/checkout/')
        self.assertEqual(checkout.status_code, 200)
        self.assertContains(checkout, 'name="robots" content="noindex, follow"')
        continued = self.client.post('/ge_en/shop/checkout/', {'action': 'guest_continue'})
        self.assertEqual(continued.status_code, 302)
        guest = self.client.get(continued['Location'])
        self.assertEqual(guest.status_code, 200)

    def test_partners_page_has_open_graph(self):
        response = self.client.get('/ge_en/shop/partners/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'property="og:title"')
        self.assertContains(response, 'name="twitter:card"')
        self.assertContains(response, 'rel="canonical"')


def _json_ld_nodes(html: str) -> list:
    nodes = []
    marker = '<script type="application/ld+json">'
    start = 0
    while True:
        found = html.find(marker, start)
        if found < 0:
            break
        chunk_start = found + len(marker)
        chunk_end = html.find('</script>', chunk_start)
        payload = json.loads(html[chunk_start:chunk_end])
        if isinstance(payload, list):
            nodes.extend(payload)
        else:
            nodes.append(payload)
        start = chunk_end
    return nodes
