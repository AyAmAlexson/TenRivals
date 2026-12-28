"""Staff content API for catalog cards, photos, blog posts, and collections.

Auth: ``Authorization: Bearer <STAFF_CONTENT_API_TOKEN>`` or
``X-Staff-Content-Token``. Session cookies are not used.

This API never receives stock, never writes landed cost, and never changes
on-hand quantities. New products are created as inactive Stock drafts with
quantity 0.
"""

from __future__ import annotations

import hmac
import json
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .barcodes import normalize_barcode, validate_barcode_pairs, write_barcode_pairs
from .models import (
    Accessory,
    Apparel,
    Bag,
    Balls,
    BlogPost,
    CourtSurface,
    Gender,
    HomeHeroContent,
    Product,
    ProductCollection,
    ProductCollectionGroup,
    ProductListing,
    ProductListingChannel,
    ProductType,
    Racket,
    Shoe,
    String,
)
from .responsive_images import PRODUCT_IMAGE_FIELDS, prepare_product_image_uploads, schedule_saved_images
from .size_inventory import normalize_sizes_to_qty_map

_SHOE_TYPES = {
    ProductType.MENS_SHOES,
    ProductType.WOMENS_SHOES,
    ProductType.JUNIOR_SHOES,
}
_APPAREL_TYPES = {
    ProductType.MENS_APPAREL,
    ProductType.WOMENS_APPAREL,
    ProductType.JUNIOR_APPAREL,
}
_ACCESSORY_TYPES = {
    ProductType.GRIPS,
    ProductType.DAMPENERS,
    ProductType.ACCESSORIES,
    ProductType.OTHER,
}
_STOCK_FORBIDDEN_KEYS = {
    'quantity',
    'listing_quantity',
    'stock_quantity',
    'landed_cost_gel',
    'receive',
    'receipt',
}
_MAX_FEATURED_STORIES = 12
_PRODUCT_IMAGE_FIELDS = PRODUCT_IMAGE_FIELDS
_BLOG_IMAGE_FIELDS = (
    'hero_image',
    'card_image',
    'article_image_1',
    'article_image_2',
    'article_image_3',
)
_COLLECTION_IMAGE_FIELDS = ('banner_image',)
_HOME_HERO_FIELDS = (
    'headline',
    'subtext',
    'cta_label',
    'cta_url',
    'secondary_link_label',
    'secondary_link_url',
    'headline_ru',
    'subtext_ru',
    'cta_label_ru',
    'cta_url_ru',
    'secondary_link_label_ru',
    'secondary_link_url_ru',
    'headline_ka',
    'subtext_ka',
    'cta_label_ka',
    'cta_url_ka',
    'secondary_link_label_ka',
    'secondary_link_url_ka',
)


def _json_error(message: str, status: int = 400, **extra):
    payload = {'ok': False, 'error': message}
    payload.update(extra)
    return JsonResponse(payload, status=status)


def _configured_token() -> str:
    return (getattr(settings, 'STAFF_CONTENT_API_TOKEN', '') or '').strip()


def _request_token(request) -> str:
    header = (request.headers.get('Authorization') or '').strip()
    if header.lower().startswith('bearer '):
        return header[7:].strip()
    return (request.headers.get('X-Staff-Content-Token') or '').strip()


def staff_content_api_required(view):
    @csrf_exempt
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        expected = _configured_token()
        if not expected:
            return _json_error('Staff content API token is not configured.', status=503)
        given = _request_token(request)
        if (
            not given
            or len(given) != len(expected)
            or not hmac.compare_digest(given, expected)
        ):
            return _json_error('Unauthorized.', status=401)
        return view(request, *args, **kwargs)

    return wrapped


def _parse_body(request) -> tuple[dict, dict]:
    content_type = (request.content_type or '').lower()
    files = {k: request.FILES[k] for k in request.FILES}
    if 'application/json' in content_type:
        try:
            data = json.loads(request.body or b'{}')
        except json.JSONDecodeError as exc:
            raise ValueError('Invalid JSON.') from exc
        if not isinstance(data, dict):
            raise ValueError('JSON body must be an object.')
        return data, files
    data = {}
    for key in request.POST:
        raw = request.POST.get(key)
        if key in {'attributes', 'grip_sizes', 'sizes', 'gauges', 'barcodes', 'groups', 'product_ids', 'featured_product_ids'}:
            try:
                data[key] = json.loads(raw) if raw else None
            except json.JSONDecodeError as exc:
                raise ValueError(f'Invalid JSON in field {key}.') from exc
        else:
            data[key] = raw
    return data, files


def _as_bool(value, default=None):
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {'1', 'true', 'yes', 'on'}:
        return True
    if text in {'0', 'false', 'no', 'off'}:
        return False
    raise ValueError(f'Invalid boolean: {value}')


def _as_decimal(value, field: str):
    if value in (None, ''):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'Invalid {field}.') from exc
    if amount < 0:
        raise ValueError(f'{field} cannot be negative.')
    return amount.quantize(Decimal('0.01'))


def _as_int(value, field: str):
    if value in (None, ''):
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid {field}.') from exc


def _reject_stock_fields(data: dict) -> str | None:
    present = sorted(k for k in _STOCK_FORBIDDEN_KEYS if k in data)
    if present:
        return 'Stock quantity, receipts, and landed cost cannot be changed through this API: ' + ', '.join(present)
    return None


def _zero_qty_map(raw, *, field: str) -> dict[str, int]:
    if raw in (None, '', [], {}):
        return {}
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(',') if part.strip()]
    if isinstance(raw, list):
        labels = [str(x).strip() for x in raw if str(x).strip()]
        return {label: 0 for label in labels}
    if isinstance(raw, dict):
        out = {}
        for key, qty in raw.items():
            label = str(key).strip()
            if not label:
                continue
            try:
                n = int(qty or 0)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'Invalid {field} quantity.') from exc
            if n != 0:
                raise ValueError(f'{field} quantities must stay 0 in this API.')
            out[label] = 0
        return out
    raise ValueError(f'Invalid {field}.')


def _file_url(field) -> str | None:
    if not field:
        return None
    try:
        return field.url
    except Exception:
        return None


def _product_child(product: Product):
    t = product.type
    try:
        if t in _SHOE_TYPES:
            return product.shoe
        if t == ProductType.RACKET:
            return product.racket
        if t in _APPAREL_TYPES:
            return product.apparel
        if t == ProductType.STRINGS:
            return product.string
        if t == ProductType.BAGS:
            return product.bag
        if t == ProductType.BALLS:
            return product.balls
        if t in _ACCESSORY_TYPES:
            return product.accessory
    except (
        Shoe.DoesNotExist,
        Racket.DoesNotExist,
        Apparel.DoesNotExist,
        String.DoesNotExist,
        Bag.DoesNotExist,
        Balls.DoesNotExist,
        Accessory.DoesNotExist,
    ):
        return product
    return product


def _serialize_product(product: Product) -> dict:
    child = _product_child(product)
    stock = product.listings.filter(channel=ProductListingChannel.STOCK).first()
    barcodes = [
        {'variant_label': row.variant_label, 'barcode': row.barcode}
        for row in product.barcodes.all()
    ]
    payload = {
        'id': product.pk,
        'type': product.type,
        'brand': product.brand,
        'name': product.name,
        'sku': product.sku,
        'color': product.color,
        'initial_price': str(product.initial_price),
        'actual_price': str(product.actual_price) if product.actual_price is not None else None,
        'in_stock': product.in_stock,
        'is_active': product.is_active,
        'featured_product': product.featured_product,
        'short_description': product.short_description,
        'description': product.description,
        'attributes': product.attributes or {},
        'stock_quantity': int(stock.quantity) if stock else 0,
        'listing_channel': ProductListingChannel.STOCK if stock else None,
        'barcodes': barcodes,
        'images': {field: _file_url(getattr(product, field)) for field in _PRODUCT_IMAGE_FIELDS},
        'edit_path': f'/ge_en/shop/edit/{product.pk}?channel=stock',
        'storefront_path': f'/ge_en/shop/product/{product.pk}/?channel=stock',
    }
    if isinstance(child, Racket):
        payload.update(
            {
                'weight_grams': child.weight_grams,
                'head_size_sq_in': child.head_size_sq_in,
                'length_in': str(child.length_in) if child.length_in is not None else None,
                'balance_mm': child.balance_mm,
                'swingweight': child.swingweight,
                'string_pattern': child.string_pattern,
                'is_strung': child.is_strung,
                'grip_sizes': normalize_sizes_to_qty_map(child.grip_sizes, fallback_total=0),
            }
        )
    elif isinstance(child, Shoe):
        payload.update(
            {
                'gender': child.gender,
                'surface': child.surface,
                'width': child.width,
                'sizes': normalize_sizes_to_qty_map(child.sizes, fallback_total=0),
            }
        )
    elif isinstance(child, Apparel):
        payload.update(
            {
                'gender': child.gender,
                'material': child.material,
                'sizes': normalize_sizes_to_qty_map(child.sizes, fallback_total=0),
            }
        )
    elif isinstance(child, String):
        payload.update(
            {
                'material': child.material,
                'length_m': child.length_m,
                'gauge_mm': str(child.gauge_mm) if child.gauge_mm is not None else None,
                'gauges': normalize_sizes_to_qty_map(child.gauges, fallback_total=0),
            }
        )
    elif isinstance(child, Bag):
        payload['capacity_rackets'] = child.capacity_rackets
    elif isinstance(child, Balls):
        payload.update({'balls_per_can': child.balls_per_can, 'surface': child.surface})
    return payload


def _serialize_blog(post: BlogPost) -> dict:
    return {
        'id': post.pk,
        'slug': post.slug,
        'title': post.title,
        'lead': post.lead,
        'body_block_1': post.body_block_1,
        'body_block_2': post.body_block_2,
        'body_block_3': post.body_block_3,
        'body_block_4': post.body_block_4,
        'quote_text': post.quote_text,
        'quote_author': post.quote_author,
        'cta_mid_text': post.cta_mid_text,
        'cta_mid_button_label': post.cta_mid_button_label,
        'cta_mid_button_url': post.cta_mid_button_url,
        'cta_end_text': post.cta_end_text,
        'cta_end_button_label': post.cta_end_button_label,
        'cta_end_button_url': post.cta_end_button_url,
        'featured_product_ids': [
            getattr(post, f'featured_product_{i}_id')
            for i in range(1, 6)
            if getattr(post, f'featured_product_{i}_id')
        ],
        'is_published': post.is_published,
        'published_at': post.published_at.isoformat() if post.published_at else None,
        'is_featured_on_home': post.is_featured_on_home,
        'featured_sort_order': post.featured_sort_order,
        'featured_cta_label': post.featured_cta_label,
        'images': {field: _file_url(getattr(post, field)) for field in _BLOG_IMAGE_FIELDS},
        'storefront_path': f'/ge_en/shop/blog/{post.slug}/',
    }


def _serialize_collection(collection: ProductCollection) -> dict:
    groups = []
    for group in collection.groups.all():
        groups.append(
            {
                'id': group.pk,
                'sort_order': group.sort_order,
                'title': group.title,
                'description': group.description,
                'product_ids': list(group.products.values_list('id', flat=True)),
                'image': _file_url(group.image),
            }
        )
    return {
        'id': collection.pk,
        'title': collection.title,
        'slug': collection.slug,
        'description': collection.description,
        'hero_heading': collection.hero_heading,
        'hero_subheading': collection.hero_subheading,
        'is_archived': collection.is_archived,
        'product_ids': list(collection.products.values_list('id', flat=True)),
        'groups': groups,
        'banner_image': _file_url(collection.banner_image),
        'storefront_path': f'/ge_en/shop/collections/{collection.slug}/',
    }


def _unique_slug(model, raw_slug: str, title: str, max_len: int, exclude_pk: int | None = None) -> str:
    base = slugify((raw_slug or '').strip())[:max_len] if raw_slug else slugify((title or '').strip())[:max_len]
    if not base:
        return ''
    candidate = base
    n = 2
    qs = model.objects.all()
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    while qs.filter(slug=candidate).exists():
        suffix = f'-{n}'
        candidate = f'{base[: max(1, max_len - len(suffix))]}{suffix}'
        n += 1
    return candidate


def _new_typed_product(product_type: str) -> Product:
    if product_type in _SHOE_TYPES:
        return Shoe(type=product_type)
    if product_type == ProductType.RACKET:
        return Racket(type=product_type, is_strung=False)
    if product_type in _APPAREL_TYPES:
        return Apparel(type=product_type)
    if product_type == ProductType.STRINGS:
        return String(type=product_type)
    if product_type == ProductType.BAGS:
        return Bag(type=product_type)
    if product_type == ProductType.BALLS:
        return Balls(type=product_type)
    if product_type in _ACCESSORY_TYPES:
        return Accessory(type=product_type)
    return Product(type=product_type)


def _apply_common_product_fields(obj: Product, data: dict, *, creating: bool) -> None:
    if creating or 'brand' in data:
        obj.brand = (str(data.get('brand') or '').strip() or None)
    if creating or 'name' in data:
        name = str(data.get('name') or '').strip()
        if not name:
            raise ValueError('name is required.')
        obj.name = name[:200]
    if creating or 'sku' in data:
        sku = str(data.get('sku') or '').strip() or None
        obj.sku = sku[:64] if sku else None
    if creating or 'color' in data:
        color = str(data.get('color') or '').strip() or None
        obj.color = color[:80] if color else None
    if creating or 'short_description' in data:
        short = str(data.get('short_description') or '').strip() or None
        obj.short_description = short[:255] if short else None
    if creating or 'description' in data:
        obj.description = str(data.get('description') or '').strip() or None
    if creating or 'attributes' in data:
        attrs = data.get('attributes') or {}
        if isinstance(attrs, str):
            attrs = json.loads(attrs) if attrs.strip() else {}
        if not isinstance(attrs, dict):
            raise ValueError('attributes must be an object.')
        obj.attributes = {str(k).strip(): str(v).strip() if v is not None else '' for k, v in attrs.items() if str(k).strip()}
    if creating or 'initial_price' in data:
        price = _as_decimal(data.get('initial_price'), 'initial_price')
        if price is None:
            raise ValueError('initial_price is required.')
        obj.initial_price = price
    if 'actual_price' in data:
        obj.actual_price = _as_decimal(data.get('actual_price'), 'actual_price')
    if creating:
        obj.is_active = bool(_as_bool(data.get('is_active'), False))
        obj.in_stock = False
        obj.featured_product = bool(_as_bool(data.get('featured_product'), False))
    else:
        if 'is_active' in data:
            obj.is_active = bool(_as_bool(data.get('is_active'), obj.is_active))
        if 'featured_product' in data:
            obj.featured_product = bool(_as_bool(data.get('featured_product'), obj.featured_product))
        if 'in_stock' in data:
            raise ValueError('in_stock cannot be changed through this API.')


def _apply_type_fields(obj: Product, data: dict) -> None:
    if isinstance(obj, Racket):
        if 'weight_grams' in data:
            obj.weight_grams = _as_int(data.get('weight_grams'), 'weight_grams')
        if 'head_size_sq_in' in data:
            obj.head_size_sq_in = _as_int(data.get('head_size_sq_in'), 'head_size_sq_in')
        if 'length_in' in data:
            raw = data.get('length_in')
            obj.length_in = None if raw in (None, '') else Decimal(str(raw))
        if 'balance_mm' in data:
            obj.balance_mm = _as_int(data.get('balance_mm'), 'balance_mm')
        if 'swingweight' in data:
            obj.swingweight = _as_int(data.get('swingweight'), 'swingweight')
        if 'string_pattern' in data:
            obj.string_pattern = (str(data.get('string_pattern') or '').strip() or None)
        if 'is_strung' in data:
            obj.is_strung = bool(_as_bool(data.get('is_strung'), False))
        if 'grip_sizes' in data:
            incoming = _zero_qty_map(data.get('grip_sizes'), field='grip_sizes')
            current = normalize_sizes_to_qty_map(obj.grip_sizes, fallback_total=0)
            merged = {label: int(current.get(label, 0) or 0) for label in current}
            for label in incoming:
                merged.setdefault(label, 0)
            obj.grip_sizes = merged
    elif isinstance(obj, Shoe):
        if 'gender' in data:
            obj.gender = str(data.get('gender') or Gender.UNISEX)
        if 'surface' in data:
            obj.surface = str(data.get('surface') or CourtSurface.ALL_COURT)
        if 'width' in data:
            obj.width = (str(data.get('width') or '').strip() or None)
        if 'sizes' in data:
            incoming = _zero_qty_map(data.get('sizes'), field='sizes')
            current = normalize_sizes_to_qty_map(obj.sizes, fallback_total=0)
            merged = {label: int(current.get(label, 0) or 0) for label in current}
            for label in incoming:
                merged.setdefault(label, 0)
            obj.sizes = merged
    elif isinstance(obj, Apparel):
        if 'gender' in data:
            obj.gender = str(data.get('gender') or Gender.UNISEX)
        if 'material' in data:
            obj.material = (str(data.get('material') or '').strip() or None)
        if 'sizes' in data:
            incoming = _zero_qty_map(data.get('sizes'), field='sizes')
            current = normalize_sizes_to_qty_map(obj.sizes, fallback_total=0)
            merged = {label: int(current.get(label, 0) or 0) for label in current}
            for label in incoming:
                merged.setdefault(label, 0)
            obj.sizes = merged
    elif isinstance(obj, String):
        if 'material' in data:
            obj.material = (str(data.get('material') or '').strip() or None)
        if 'length_m' in data:
            obj.length_m = _as_int(data.get('length_m'), 'length_m')
        if 'gauge_mm' in data:
            raw = data.get('gauge_mm')
            obj.gauge_mm = None if raw in (None, '') else Decimal(str(raw))
        if 'gauges' in data:
            incoming = _zero_qty_map(data.get('gauges'), field='gauges')
            current = normalize_sizes_to_qty_map(obj.gauges, fallback_total=0)
            merged = {label: int(current.get(label, 0) or 0) for label in current}
            for label in incoming:
                merged.setdefault(label, 0)
            obj.gauges = merged
    elif isinstance(obj, Bag) and 'capacity_rackets' in data:
        obj.capacity_rackets = _as_int(data.get('capacity_rackets'), 'capacity_rackets')
    elif isinstance(obj, Balls):
        if 'balls_per_can' in data:
            obj.balls_per_can = _as_int(data.get('balls_per_can'), 'balls_per_can')
        if 'surface' in data:
            obj.surface = str(data.get('surface') or CourtSurface.ALL_COURT)


def _barcode_pairs_from_payload(data: dict, obj: Product) -> list[tuple[str, str]] | None:
    if 'barcodes' not in data and 'barcode' not in data:
        return None
    pairs: list[tuple[str, str]] = []
    if 'barcode' in data:
        pairs.append(('', normalize_barcode(str(data.get('barcode') or ''))))
    raw = data.get('barcodes')
    if raw:
        if isinstance(raw, dict):
            for variant, code in raw.items():
                pairs.append((str(variant)[:48], normalize_barcode(str(code or ''))))
        elif isinstance(raw, list):
            for row in raw:
                if not isinstance(row, dict):
                    raise ValueError('barcodes list items must be objects.')
                pairs.append(
                    (
                        str(row.get('variant_label') or '')[:48],
                        normalize_barcode(str(row.get('barcode') or '')),
                    )
                )
        else:
            raise ValueError('barcodes must be an object or list.')
    return pairs


def _attach_product_images(obj: Product, files: dict) -> None:
    changed = False
    for field in _PRODUCT_IMAGE_FIELDS:
        upload = files.get(field)
        if upload:
            setattr(obj, field, upload)
            changed = True
    if changed:
        prepare_product_image_uploads(obj)


def _ensure_stock_listing_zero(product: Product) -> None:
    listing, created = ProductListing.objects.get_or_create(
        product=product,
        channel=ProductListingChannel.STOCK,
        defaults={'quantity': 0},
    )
    if created:
        return
    # Existing quantity is left untouched.


def _sku_conflict(sku: str | None, exclude_pk: int | None = None) -> Product | None:
    if not sku:
        return None
    qs = Product.objects.filter(sku__iexact=sku)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.first()


@staff_content_api_required
@require_http_methods(['GET'])
def health(request):
    return JsonResponse(
        {
            'ok': True,
            'service': 'staff-content-api',
            'stock_mutations': False,
            'endpoints': [
                'GET/POST /api/staff/v1/products/',
                'GET/PATCH /api/staff/v1/products/<id>/',
                'POST /api/staff/v1/products/<id>/images/',
                'GET/POST /api/staff/v1/blog/',
                'GET/PATCH /api/staff/v1/blog/<id>/',
                'POST /api/staff/v1/blog/<id>/images/',
                'GET/POST /api/staff/v1/collections/',
                'GET/PATCH /api/staff/v1/collections/<id>/',
                'POST /api/staff/v1/collections/<id>/images/',
                'GET/PATCH /api/staff/v1/home-hero/',
            ],
        }
    )


@staff_content_api_required
@require_http_methods(['GET', 'POST'])
def products(request):
    if request.method == 'GET':
        qs = Product.objects.all().prefetch_related('listings', 'barcodes').order_by('-id')
        include_inactive = request.GET.get('include_inactive', '1') != '0'
        if not include_inactive:
            qs = qs.filter(is_active=True)
        q = (request.GET.get('q') or '').strip()
        sku = (request.GET.get('sku') or '').strip()
        barcode = normalize_barcode(request.GET.get('barcode') or '')
        product_type = (request.GET.get('type') or '').strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(brand__icontains=q)
                | Q(sku__icontains=q)
                | Q(color__icontains=q)
                | Q(short_description__icontains=q)
            )
        if sku:
            qs = qs.filter(sku__iexact=sku)
        if barcode:
            qs = qs.filter(barcodes__barcode=barcode)
        if product_type:
            qs = qs.filter(type=product_type)
        rows = [_serialize_product(p) for p in qs.distinct()[:100]]
        return JsonResponse({'ok': True, 'count': len(rows), 'products': rows})

    try:
        data, files = _parse_body(request)
        stock_error = _reject_stock_fields(data)
        if stock_error:
            return _json_error(stock_error)
        product_type = str(data.get('type') or '').strip()
        if product_type not in dict(ProductType.choices):
            return _json_error('Valid type is required.')
        sku = str(data.get('sku') or '').strip() or None
        conflict = _sku_conflict(sku)
        if conflict:
            return _json_error(
                'SKU already exists.',
                status=409,
                existing_id=conflict.pk,
                existing=_serialize_product(conflict),
            )
        with transaction.atomic():
            obj = _new_typed_product(product_type)
            _apply_common_product_fields(obj, data, creating=True)
            _apply_type_fields(obj, data)
            pairs = _barcode_pairs_from_payload(data, obj) or []
            barcode_error = validate_barcode_pairs(pairs, None)
            if barcode_error:
                return _json_error(barcode_error, status=409)
            _attach_product_images(obj, files)
            obj.full_clean()
            obj.save()
            schedule_saved_images(obj, _PRODUCT_IMAGE_FIELDS)
            if pairs:
                write_barcode_pairs(obj, pairs)
            _ensure_stock_listing_zero(obj)
        obj = Product.objects.prefetch_related('listings', 'barcodes').get(pk=obj.pk)
        return JsonResponse({'ok': True, 'product': _serialize_product(obj)}, status=201)
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['GET', 'PATCH'])
def product_detail(request, pk: int):
    product = Product.objects.prefetch_related('listings', 'barcodes').filter(pk=pk).first()
    if product is None:
        return _json_error('Product not found.', status=404)
    if request.method == 'GET':
        return JsonResponse({'ok': True, 'product': _serialize_product(product)})
    try:
        data, files = _parse_body(request)
        stock_error = _reject_stock_fields(data)
        if stock_error:
            return _json_error(stock_error)
        if 'type' in data and str(data.get('type') or '') != product.type:
            return _json_error('Product type cannot be changed.')
        sku = str(data.get('sku')).strip() if 'sku' in data else product.sku
        conflict = _sku_conflict(sku, exclude_pk=product.pk)
        if conflict:
            return _json_error('SKU already exists.', status=409, existing_id=conflict.pk)
        child = _product_child(product)
        with transaction.atomic():
            _apply_common_product_fields(child, data, creating=False)
            _apply_type_fields(child, data)
            pairs = _barcode_pairs_from_payload(data, child)
            if pairs is not None:
                barcode_error = validate_barcode_pairs(pairs, child.pk)
                if barcode_error:
                    return _json_error(barcode_error, status=409)
            _attach_product_images(child, files)
            child.full_clean()
            child.save()
            schedule_saved_images(child, _PRODUCT_IMAGE_FIELDS)
            if pairs is not None:
                write_barcode_pairs(child, pairs)
            _ensure_stock_listing_zero(child)
        child = Product.objects.prefetch_related('listings', 'barcodes').get(pk=pk)
        return JsonResponse({'ok': True, 'product': _serialize_product(child)})
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['POST'])
def product_images(request, pk: int):
    product = Product.objects.filter(pk=pk).first()
    if product is None:
        return _json_error('Product not found.', status=404)
    child = _product_child(product)
    files = {k: request.FILES[k] for k in request.FILES}
    if not any(field in files for field in _PRODUCT_IMAGE_FIELDS):
        return _json_error('Upload image_1 … image_5.')
    _attach_product_images(child, files)
    child.save()
    schedule_saved_images(child, _PRODUCT_IMAGE_FIELDS)
    child = Product.objects.prefetch_related('listings', 'barcodes').get(pk=pk)
    return JsonResponse({'ok': True, 'product': _serialize_product(child)})


def _apply_blog_fields(post: BlogPost, data: dict, *, creating: bool) -> None:
    if creating or 'title' in data:
        title = str(data.get('title') or '').strip()
        if not title:
            raise ValueError('title is required.')
        post.title = title[:220]
    if creating or 'slug' in data or 'title' in data:
        slug = _unique_slug(BlogPost, str(data.get('slug') or ''), post.title, 160, None if creating else post.pk)
        if not slug:
            raise ValueError('Could not build slug.')
        post.slug = slug
    for field in (
        'lead',
        'body_block_1',
        'body_block_2',
        'body_block_3',
        'body_block_4',
        'quote_text',
        'quote_author',
        'cta_mid_text',
        'cta_mid_button_label',
        'cta_mid_button_url',
        'cta_end_text',
        'cta_end_button_label',
        'cta_end_button_url',
        'featured_cta_label',
    ):
        if creating or field in data:
            setattr(post, field, str(data.get(field) or '').strip())
    post.body = '\n\n'.join(
        block
        for block in (post.body_block_1, post.body_block_2, post.body_block_3, post.body_block_4)
        if block
    )
    if creating:
        post.is_published = bool(_as_bool(data.get('is_published'), False))
    elif 'is_published' in data:
        post.is_published = bool(_as_bool(data.get('is_published'), post.is_published))
    if post.is_published and not post.published_at:
        post.published_at = timezone.now()
    if not post.is_published:
        post.published_at = None
    want_featured = post.is_featured_on_home
    if creating:
        want_featured = bool(_as_bool(data.get('is_featured_on_home'), False))
    elif 'is_featured_on_home' in data:
        want_featured = bool(_as_bool(data.get('is_featured_on_home'), post.is_featured_on_home))
    if want_featured:
        qs = BlogPost.objects.filter(is_featured_on_home=True)
        if post.pk:
            qs = qs.exclude(pk=post.pk)
        if qs.count() >= _MAX_FEATURED_STORIES:
            raise ValueError(f'At most {_MAX_FEATURED_STORIES} featured posts are allowed.')
    post.is_featured_on_home = want_featured
    if creating or 'featured_sort_order' in data:
        post.featured_sort_order = max(0, _as_int(data.get('featured_sort_order'), 'featured_sort_order') or 0)
    ids = data.get('featured_product_ids')
    if ids is not None:
        if not isinstance(ids, list):
            raise ValueError('featured_product_ids must be a list.')
        cleaned = []
        for raw in ids[:5]:
            cleaned.append(int(raw) if str(raw).isdigit() else None)
        while len(cleaned) < 5:
            cleaned.append(None)
        for i, pid in enumerate(cleaned, start=1):
            setattr(post, f'featured_product_{i}_id', pid)


def _attach_model_files(obj, files: dict, fields: tuple[str, ...]) -> None:
    for field in fields:
        upload = files.get(field)
        if upload:
            setattr(obj, field, upload)


@staff_content_api_required
@require_http_methods(['GET', 'POST'])
def blog_posts(request):
    if request.method == 'GET':
        qs = BlogPost.objects.order_by('-id')
        q = (request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(slug__icontains=q) | Q(lead__icontains=q))
        rows = [_serialize_blog(p) for p in qs[:100]]
        return JsonResponse({'ok': True, 'count': len(rows), 'posts': rows})
    try:
        data, files = _parse_body(request)
        with transaction.atomic():
            post = BlogPost()
            _apply_blog_fields(post, data, creating=True)
            _attach_model_files(post, files, _BLOG_IMAGE_FIELDS)
            post.full_clean()
            post.save()
        return JsonResponse({'ok': True, 'post': _serialize_blog(post)}, status=201)
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['GET', 'PATCH'])
def blog_detail(request, pk: int):
    post = BlogPost.objects.filter(pk=pk).first()
    if post is None:
        return _json_error('Blog post not found.', status=404)
    if request.method == 'GET':
        return JsonResponse({'ok': True, 'post': _serialize_blog(post)})
    try:
        data, files = _parse_body(request)
        _apply_blog_fields(post, data, creating=False)
        _attach_model_files(post, files, _BLOG_IMAGE_FIELDS)
        post.full_clean()
        post.save()
        return JsonResponse({'ok': True, 'post': _serialize_blog(post)})
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['POST'])
def blog_images(request, pk: int):
    post = BlogPost.objects.filter(pk=pk).first()
    if post is None:
        return _json_error('Blog post not found.', status=404)
    files = {k: request.FILES[k] for k in request.FILES}
    if not any(field in files for field in _BLOG_IMAGE_FIELDS):
        return _json_error('Upload hero_image, card_image, or article_image_1..3.')
    _attach_model_files(post, files, _BLOG_IMAGE_FIELDS)
    post.save()
    return JsonResponse({'ok': True, 'post': _serialize_blog(post)})


def _set_collection_products(collection: ProductCollection, product_ids) -> None:
    if product_ids is None:
        return
    if not isinstance(product_ids, list):
        raise ValueError('product_ids must be a list.')
    ids = []
    for raw in product_ids:
        try:
            pid = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError('product_ids must be integers.') from exc
        if pid > 0:
            ids.append(pid)
    found = set(Product.objects.filter(pk__in=ids).values_list('id', flat=True))
    missing = [pid for pid in ids if pid not in found]
    if missing:
        raise ValueError(f'Unknown product ids: {missing}')
    collection.products.set(ids)


def _replace_collection_groups(collection: ProductCollection, groups) -> None:
    if groups is None:
        return
    if not isinstance(groups, list):
        raise ValueError('groups must be a list.')
    if len(groups) > 5:
        raise ValueError('At most 5 collection groups are allowed.')
    collection.groups.all().delete()
    union_ids: set[int] = set()
    for idx, raw in enumerate(groups, start=1):
        if not isinstance(raw, dict):
            raise ValueError('Each group must be an object.')
        group = ProductCollectionGroup.objects.create(
            collection=collection,
            sort_order=int(raw.get('sort_order') or idx),
            title=str(raw.get('title') or '').strip()[:180],
            description=str(raw.get('description') or '').strip(),
        )
        ids = raw.get('product_ids') or []
        if not isinstance(ids, list):
            raise ValueError('group product_ids must be a list.')
        cleaned = [int(pid) for pid in ids]
        group.products.set(cleaned)
        union_ids.update(cleaned)
    if union_ids:
        collection.products.add(*union_ids)


def _apply_collection_fields(collection: ProductCollection, data: dict, *, creating: bool) -> None:
    if creating or 'title' in data:
        title = str(data.get('title') or '').strip()
        if not title:
            raise ValueError('title is required.')
        collection.title = title[:160]
    if creating or 'slug' in data or 'title' in data:
        slug = _unique_slug(
            ProductCollection,
            str(data.get('slug') or ''),
            collection.title,
            180,
            None if creating else collection.pk,
        )
        if not slug:
            raise ValueError('Could not build slug.')
        collection.slug = slug
    if creating or 'description' in data:
        collection.description = str(data.get('description') or '').strip()
    if creating or 'hero_heading' in data:
        collection.hero_heading = str(data.get('hero_heading') or '').strip()
    if creating or 'hero_subheading' in data:
        collection.hero_subheading = str(data.get('hero_subheading') or '').strip()
    if creating:
        collection.is_archived = bool(_as_bool(data.get('is_archived'), True))
    elif 'is_archived' in data:
        collection.is_archived = bool(_as_bool(data.get('is_archived'), collection.is_archived))


@staff_content_api_required
@require_http_methods(['GET', 'POST'])
def collections(request):
    if request.method == 'GET':
        qs = ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products').order_by('title', 'id')
        q = (request.GET.get('q') or '').strip()
        if q:
            qs = qs.filter(Q(title__icontains=q) | Q(slug__icontains=q))
        rows = [_serialize_collection(c) for c in qs[:100]]
        return JsonResponse({'ok': True, 'count': len(rows), 'collections': rows})
    try:
        data, files = _parse_body(request)
        with transaction.atomic():
            collection = ProductCollection()
            _apply_collection_fields(collection, data, creating=True)
            if files.get('banner_image'):
                collection.banner_image = files['banner_image']
            collection.full_clean()
            collection.save()
            _set_collection_products(collection, data.get('product_ids'))
            _replace_collection_groups(collection, data.get('groups'))
        collection = ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products').get(pk=collection.pk)
        return JsonResponse({'ok': True, 'collection': _serialize_collection(collection)}, status=201)
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['GET', 'PATCH'])
def collection_detail(request, pk: int):
    collection = (
        ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products')
        .filter(pk=pk)
        .first()
    )
    if collection is None:
        return _json_error('Collection not found.', status=404)
    if request.method == 'GET':
        return JsonResponse({'ok': True, 'collection': _serialize_collection(collection)})
    try:
        data, files = _parse_body(request)
        with transaction.atomic():
            _apply_collection_fields(collection, data, creating=False)
            if files.get('banner_image'):
                collection.banner_image = files['banner_image']
            collection.full_clean()
            collection.save()
            if 'product_ids' in data:
                _set_collection_products(collection, data.get('product_ids'))
            if 'groups' in data:
                _replace_collection_groups(collection, data.get('groups'))
        collection = ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products').get(pk=pk)
        return JsonResponse({'ok': True, 'collection': _serialize_collection(collection)})
    except ValueError as exc:
        return _json_error(str(exc))
    except ValidationError as exc:
        return _json_error('; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc))


@staff_content_api_required
@require_http_methods(['POST'])
def collection_images(request, pk: int):
    collection = ProductCollection.objects.filter(pk=pk).first()
    if collection is None:
        return _json_error('Collection not found.', status=404)
    upload = request.FILES.get('banner_image')
    group_id = request.POST.get('group_id')
    group_image = request.FILES.get('group_image')
    if not upload and not (group_id and group_image):
        return _json_error('Upload banner_image, or group_id + group_image.')
    if upload:
        collection.banner_image = upload
        collection.save()
    if group_id and group_image:
        group = collection.groups.filter(pk=group_id).first()
        if group is None:
            return _json_error('Collection group not found.', status=404)
        group.image = group_image
        group.save()
    collection = ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products').get(pk=pk)
    return JsonResponse({'ok': True, 'collection': _serialize_collection(collection)})


@staff_content_api_required
@require_http_methods(['GET', 'PATCH'])
def home_hero(request):
    hero = HomeHeroContent.load()
    if request.method == 'GET':
        payload = {field: getattr(hero, field) for field in _HOME_HERO_FIELDS}
        return JsonResponse({'ok': True, 'home_hero': payload})
    try:
        data, _files = _parse_body(request)
        for field in _HOME_HERO_FIELDS:
            if field in data:
                setattr(hero, field, str(data.get(field) or ''))
        hero.save()
        payload = {field: getattr(hero, field) for field in _HOME_HERO_FIELDS}
        return JsonResponse({'ok': True, 'home_hero': payload})
    except ValueError as exc:
        return _json_error(str(exc))
