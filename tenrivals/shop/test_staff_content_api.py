import io
import json
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from shop.models import (
    BlogPost,
    Product,
    ProductCollection,
    ProductListing,
    ProductListingChannel,
    ProductType,
    Racket,
)


TOKEN = 'test-staff-content-token'


def _jpeg_file(name: str = 'front.jpg') -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new('RGB', (40, 60), (255, 255, 255)).save(buf, format='JPEG')
    return SimpleUploadedFile(name, buf.getvalue(), content_type='image/jpeg')


@override_settings(SECURE_SSL_REDIRECT=False, STAFF_CONTENT_API_TOKEN=TOKEN)
class StaffContentApiTests(TestCase):
    def setUp(self):
        self.auth = {'HTTP_AUTHORIZATION': f'Bearer {TOKEN}'}

    def test_rejects_missing_token(self):
        response = self.client.get('/api/staff/v1/health/')
        self.assertEqual(response.status_code, 401)

    def test_health_ok_with_token(self):
        response = self.client.get('/api/staff/v1/health/', **self.auth)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['ok'])
        self.assertFalse(payload['stock_mutations'])

    def test_create_racket_draft_without_stock_qty(self):
        body = {
            'type': 'RACKET',
            'brand': 'Yonex',
            'name': 'Percept 97L 2025',
            'sku': 'YP97L25NV',
            'color': 'Midnight Navy',
            'initial_price': '1290.00',
            'actual_price': '1190.00',
            'short_description': 'Lightweight 97 sq in control racquet.',
            'description': 'Control frame for precise placement.',
            'weight_grams': 290,
            'head_size_sq_in': 97,
            'string_pattern': '16x19',
            'length_in': '27.00',
            'balance_mm': 325,
            'swingweight': 310,
            'is_strung': False,
            'grip_sizes': ['L3'],
            'barcodes': {'L3': '4550675268725'},
            'attributes': {'Beam width': '21 / 21 / 21 mm'},
        }
        response = self.client.post(
            '/api/staff/v1/products/',
            data=json.dumps(body),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 201, response.content)
        product = response.json()['product']
        self.assertEqual(product['sku'], 'YP97L25NV')
        self.assertFalse(product['is_active'])
        self.assertFalse(product['in_stock'])
        self.assertEqual(product['stock_quantity'], 0)
        self.assertEqual(product['grip_sizes'], {'L3': 0})
        self.assertEqual(product['barcodes'][0]['barcode'], '4550675268725')
        listing = ProductListing.objects.get(product_id=product['id'], channel=ProductListingChannel.STOCK)
        self.assertEqual(listing.quantity, 0)

    def test_search_finds_inactive_sku(self):
        Racket.objects.create(
            type=ProductType.RACKET,
            name='Hidden Gravity',
            brand='HEAD',
            sku='HGMP25BB',
            initial_price=Decimal('990.00'),
            is_active=False,
            in_stock=False,
        )
        response = self.client.get('/api/staff/v1/products/?sku=HGMP25BB', **self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['count'], 1)
        self.assertEqual(response.json()['products'][0]['sku'], 'HGMP25BB')

    def test_duplicate_sku_returns_existing(self):
        existing = Product.objects.create(
            type=ProductType.RACKET,
            name='Existing',
            sku='YP97L25NV',
            initial_price=Decimal('100.00'),
        )
        response = self.client.post(
            '/api/staff/v1/products/',
            data=json.dumps(
                {
                    'type': 'RACKET',
                    'name': 'Copy',
                    'sku': 'YP97L25NV',
                    'initial_price': '100.00',
                }
            ),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['existing_id'], existing.pk)

    def test_rejects_stock_quantity_and_landed_cost(self):
        response = self.client.post(
            '/api/staff/v1/products/',
            data=json.dumps(
                {
                    'type': 'RACKET',
                    'name': 'No Stock Write',
                    'sku': 'NOSTOCK1',
                    'initial_price': '100.00',
                    'quantity': 2,
                    'landed_cost_gel': '50.00',
                }
            ),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Product.objects.filter(sku='NOSTOCK1').exists())

    def test_patch_does_not_change_existing_stock(self):
        racket = Racket.objects.create(
            type=ProductType.RACKET,
            name='Speed MP 2024',
            brand='HEAD',
            sku='HSMP24',
            initial_price=Decimal('620.00'),
            grip_sizes={'L2': 3},
            is_active=True,
        )
        ProductListing.objects.create(
            product=racket,
            channel=ProductListingChannel.STOCK,
            quantity=3,
        )
        response = self.client.patch(
            f'/api/staff/v1/products/{racket.pk}/',
            data=json.dumps({'short_description': 'Updated copy only.', 'grip_sizes': ['L2', 'L3']}),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        racket.refresh_from_db()
        listing = ProductListing.objects.get(product=racket, channel=ProductListingChannel.STOCK)
        self.assertEqual(listing.quantity, 3)
        self.assertEqual(racket.grip_sizes.get('L2'), 3)
        self.assertEqual(racket.grip_sizes.get('L3'), 0)
        self.assertEqual(racket.short_description, 'Updated copy only.')

    def test_upload_product_images_in_order(self):
        racket = Racket.objects.create(
            type=ProductType.RACKET,
            name='Gallery Racket',
            sku='GALLERY1',
            initial_price=Decimal('100.00'),
        )
        response = self.client.post(
            f'/api/staff/v1/products/{racket.pk}/images/',
            data={'image_1': _jpeg_file('01.jpg'), 'image_2': _jpeg_file('02.jpg')},
            **self.auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        racket.refresh_from_db()
        self.assertTrue(racket.image_1)
        self.assertTrue(racket.image_2)
        self.assertFalse(racket.image_3)

    def test_create_unpublished_blog_and_archived_collection(self):
        blog = self.client.post(
            '/api/staff/v1/blog/',
            data=json.dumps(
                {
                    'title': 'How to choose a control racquet',
                    'lead': 'A short guide.',
                    'body_block_1': 'Start with head size and weight.',
                }
            ),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(blog.status_code, 201, blog.content)
        self.assertFalse(blog.json()['post']['is_published'])
        self.assertTrue(BlogPost.objects.filter(slug='how-to-choose-a-control-racquet').exists())

        collection = self.client.post(
            '/api/staff/v1/collections/',
            data=json.dumps(
                {
                    'title': 'Control rackets',
                    'description': 'Draft collection.',
                    'hero_heading': 'CONTROL',
                }
            ),
            content_type='application/json',
            **self.auth,
        )
        self.assertEqual(collection.status_code, 201, collection.content)
        self.assertTrue(collection.json()['collection']['is_archived'])
        self.assertTrue(ProductCollection.objects.filter(slug='control-rackets', is_archived=True).exists())


@override_settings(SECURE_SSL_REDIRECT=False, STAFF_CONTENT_API_TOKEN='')
class StaffContentApiDisabledTests(TestCase):
    def test_disabled_without_token_setting(self):
        response = self.client.get(
            '/api/staff/v1/health/',
            HTTP_AUTHORIZATION='Bearer anything',
        )
        self.assertEqual(response.status_code, 503)
