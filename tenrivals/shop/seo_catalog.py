"""SEO helpers: readable catalog URLs, page titles, meta descriptions."""

from __future__ import annotations

from decimal import Decimal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from django.conf import settings
from django.utils.text import slugify

from .models import CourtSurface, Gender, ProductType
from .site_locale import shop_reverse


def absolute_public_shop_url(request, path: str) -> str:
    """Absolute URL using WEBSITE_URL when set (stable canonical host), else request-derived."""
    rel = (path or '/').strip() or '/'
    if not rel.startswith('/'):
        rel = '/' + rel
    base = (getattr(settings, 'WEBSITE_URL', '') or '').rstrip('/')
    if base:
        return f'{base}{rel}'
    return request.build_absolute_uri(rel)


# URL segment → internal type filter (matches ?type= for stock/preorder)
TYPE_SLUG_TO_CODE: dict[str, str] = {
    'rackets': ProductType.RACKET,
    'mens-shoes': ProductType.MENS_SHOES,
    'womens-shoes': ProductType.WOMENS_SHOES,
    'junior-shoes': ProductType.JUNIOR_SHOES,
    'mens-apparel': ProductType.MENS_APPAREL,
    'womens-apparel': ProductType.WOMENS_APPAREL,
    'junior-apparel': ProductType.JUNIOR_APPAREL,
    'balls': ProductType.BALLS,
    'strings': ProductType.STRINGS,
    'bags': ProductType.BAGS,
    'grips': ProductType.GRIPS,
    'dampeners': ProductType.DAMPENERS,
    'accessories': ProductType.ACCESSORIES,
    'accessories-equipment': 'ACC_GEAR',
}

CODE_TO_TYPE_SLUG: dict[str, str] = {v: k for k, v in TYPE_SLUG_TO_CODE.items()}

SHOE_TYPES = frozenset(
    {
        ProductType.MENS_SHOES,
        ProductType.WOMENS_SHOES,
        ProductType.JUNIOR_SHOES,
    }
)

# Third URL segment → ?surf= value
SURFACE_SLUG_TO_SURF: dict[str, str] = {
    'clay': 'clay',
    'hard': 'hard',
    'all-court': 'allcourt',
    'grass': 'grass',
    'padel': 'padel',
}


def surf_query_to_surface_slug(surf: str) -> str | None:
    for slug, val in SURFACE_SLUG_TO_SURF.items():
        if val == surf:
            return slug
    return None

SITE_NAME = 'Tenrivals'
SEO_BRAND_NAME = 'Tennis Rivals'
CITY_COUNTRY = 'Tbilisi, Georgia'
# Link previews (WhatsApp, Telegram, etc.) truncate titles; keep SITE_NAME at the start.
PDP_SEO_TITLE_MAX_LEN = 60
META_DESCRIPTION_MAX_LEN = 155
META_TITLE_MAX_LEN = 60

_CATALOG_CATEGORY_LABELS: dict[str, str] = {
    ProductType.RACKET: 'Tennis Rackets',
    ProductType.MENS_APPAREL: "Men's Apparel",
    ProductType.WOMENS_APPAREL: "Women's Apparel",
    ProductType.JUNIOR_APPAREL: 'Junior Apparel',
    ProductType.MENS_SHOES: "Men's Tennis Shoes",
    ProductType.WOMENS_SHOES: "Women's Tennis Shoes",
    ProductType.JUNIOR_SHOES: 'Junior Tennis Shoes',
    ProductType.BAGS: 'Tennis Bags',
    ProductType.STRINGS: 'Tennis Strings',
    ProductType.GRIPS: 'Tennis Grips',
    ProductType.DAMPENERS: 'Tennis Dampeners',
    ProductType.BALLS: 'Tennis Balls',
    ProductType.ACCESSORIES: 'Tennis Accessories',
    'ACC_GEAR': 'Tennis Accessories & Equipment',
}

_SURFACE_TITLE_LABELS: dict[str, str] = {
    'clay': 'Clay Court',
    'hard': 'Hard Court',
    'allcourt': 'All-Court',
    'grass': 'Grass',
    'padel': 'Padel',
}


def type_slug_to_code(slug: str | None) -> str | None:
    if not slug:
        return None
    return TYPE_SLUG_TO_CODE.get((slug or '').strip().lower())


def type_code_to_slug(code: str | None) -> str | None:
    if not code:
        return None
    return CODE_TO_TYPE_SLUG.get(code)


def brand_to_slug(brand: str) -> str:
    return slugify(brand) or 'brand'


def early_brand_lists_for_catalog(browse_mode: str, type_code: str | None) -> tuple[list[str], list[str]]:
    """Shoe brands list, racket brands list (one may be empty) for path slug matching."""
    from .catalog_utils import distinct_brands_for_type, stock_catalog_storefront_queryset
    from .models import Product

    if not type_code:
        return [], []
    if type_code in SHOE_TYPES:
        if browse_mode == 'stock':
            shoe_brands = distinct_brands_for_type(
                stock_catalog_storefront_queryset(), type_code
            )
        else:
            shoe_brands = list(
                Product.objects.filter(is_active=True, type=type_code)
                .exclude(brand__isnull=True)
                .exclude(brand__exact='')
                .values_list('brand', flat=True)
                .distinct()
                .order_by('brand')
            )
        return list(shoe_brands), []
    if type_code == ProductType.RACKET:
        if browse_mode == 'stock':
            racket_brands = distinct_brands_for_type(
                stock_catalog_storefront_queryset(), ProductType.RACKET
            )
        else:
            racket_brands = list(
                Product.objects.filter(is_active=True, type=ProductType.RACKET)
                .exclude(brand__isnull=True)
                .exclude(brand__exact='')
                .values_list('brand', flat=True)
                .distinct()
                .order_by('brand')
            )
        return [], list(racket_brands)
    return [], []


def match_brand_from_slug(slug: str | None, candidates: list[str]) -> str | None:
    if not slug or not candidates:
        return None
    want = (slug or '').lower().replace('-', '')
    for name in candidates:
        if not name:
            continue
        n = slugify(name).lower().replace('-', '')
        if n == want or slugify(name).lower() == slug.lower():
            return name
    return None


def _type_label(code: str | None) -> str:
    if not code:
        return 'tennis equipment'
    labels = dict(ProductType.choices)
    if code == 'ACC_GEAR':
        return 'tennis accessories & equipment'
    return (labels.get(code) or code).lower()


def _surface_label(surf: str) -> str:
    m = {
        'clay': 'clay court',
        'hard': 'hard court',
        'allcourt': 'all-court',
        'grass': 'grass',
        'padel': 'padel',
    }
    return m.get(surf, surf)


def _catalog_category_label(type_code: str | None) -> str:
    if not type_code:
        return 'Tennis Equipment'
    return _CATALOG_CATEGORY_LABELS.get(
        type_code,
        (dict(ProductType.choices).get(type_code) or type_code).strip(),
    )


def _catalog_listing_subject(
    type_code: str | None,
    *,
    racket_brand: str,
    shoe_brand: str,
    surface_active: str,
    catalog_brand: str = '',
) -> tuple[str, str, str]:
    """Return (subject, brand_txt, surf_txt) for catalog title/H1 and meta description."""
    category = _catalog_category_label(type_code)

    brand_txt = ''
    if type_code == ProductType.RACKET and racket_brand and racket_brand != 'all':
        brand_txt = racket_brand.strip()
    elif type_code in SHOE_TYPES and shoe_brand and shoe_brand != 'all':
        brand_txt = shoe_brand.strip()
    elif (catalog_brand or '').strip():
        brand_txt = catalog_brand.strip()

    surf_txt = ''
    if type_code in SHOE_TYPES and surface_active and surface_active != 'all':
        surf_txt = _surface_label(surface_active)

    if surf_txt and type_code in SHOE_TYPES and 'Tennis Shoes' in category:
        surface_title = _SURFACE_TITLE_LABELS.get(surface_active, surf_txt.title())
        category = category.replace('Tennis Shoes', f'{surface_title} Tennis Shoes')

    subject = f'{brand_txt} {category}'.strip() if brand_txt else category
    return subject, brand_txt, surf_txt


def _clip_meta(text: str, limit: int = META_DESCRIPTION_MAX_LEN) -> str:
    cleaned = ' '.join((text or '').split())
    if len(cleaned) <= limit:
        return cleaned
    trimmed = cleaned[: limit - 1].rsplit(' ', 1)[0].rstrip('.,;:')
    return trimmed or cleaned[:limit]


def _catalog_listing_title(browse_mode: str, subject: str) -> str:
    if browse_mode == 'preorder':
        title = f'{subject} | Preorder | {SEO_BRAND_NAME}'
    else:
        title = f'{subject} | {SEO_BRAND_NAME}'
    if len(title) <= META_TITLE_MAX_LEN:
        return title
    if len(subject) <= META_TITLE_MAX_LEN:
        return subject
    return subject[: META_TITLE_MAX_LEN - 1].rstrip() + '…'


def _catalog_listing_h1(browse_mode: str, subject: str) -> str:
    if browse_mode == 'preorder':
        return f'{subject} • Preorder • {CITY_COUNTRY}'
    return f'{subject} • In Stock • {CITY_COUNTRY}'


def build_stock_catalog_path(
    type_slug: str | None,
    brand_slug: str | None = None,
    surface_slug: str | None = None,
    *,
    site_locale: str | None = None,
) -> str:
    if not type_slug:
        return shop_reverse('shop:stock', site_locale=site_locale)
    tc = type_slug_to_code(type_slug)
    if not tc:
        return shop_reverse('shop:stock', site_locale=site_locale)
    if tc in SHOE_TYPES and brand_slug and surface_slug:
        return shop_reverse(
            'shop:stock_catalog_shoe',
            site_locale=site_locale,
            type_slug=type_slug,
            brand_slug=brand_slug,
            surface_slug=surface_slug,
        )
    if brand_slug:
        return shop_reverse(
            'shop:stock_catalog_brand',
            site_locale=site_locale,
            type_slug=type_slug,
            brand_slug=brand_slug,
        )
    return shop_reverse(
        'shop:stock_catalog_type',
        site_locale=site_locale,
        type_slug=type_slug,
    )


def build_preorder_catalog_path(
    type_slug: str | None,
    brand_slug: str | None = None,
    surface_slug: str | None = None,
    *,
    site_locale: str | None = None,
) -> str:
    if not type_slug:
        return shop_reverse('shop:preorder', site_locale=site_locale)
    tc = type_slug_to_code(type_slug)
    if not tc:
        return shop_reverse('shop:preorder', site_locale=site_locale)
    if tc in SHOE_TYPES and brand_slug and surface_slug:
        return shop_reverse(
            'shop:preorder_catalog_shoe',
            site_locale=site_locale,
            type_slug=type_slug,
            brand_slug=brand_slug,
            surface_slug=surface_slug,
        )
    if brand_slug:
        return shop_reverse(
            'shop:preorder_catalog_brand',
            site_locale=site_locale,
            type_slug=type_slug,
            brand_slug=brand_slug,
        )
    return shop_reverse(
        'shop:preorder_catalog_type',
        site_locale=site_locale,
        type_slug=type_slug,
    )


def catalog_canonical_path(
    browse_mode: str,
    *,
    type_slug: str | None,
    brand_slug: str | None,
    surface_slug: str | None,
    site_locale: str | None = None,
) -> str:
    if browse_mode == 'preorder':
        return build_preorder_catalog_path(
            type_slug, brand_slug, surface_slug, site_locale=site_locale
        )
    return build_stock_catalog_path(
        type_slug, brand_slug, surface_slug, site_locale=site_locale
    )


def catalog_seo_texts(
    browse_mode: str,
    *,
    type_code: str | None,
    racket_brand: str,
    shoe_brand: str,
    surface_active: str,
    gender_filter: str,
    product_count: int,
    catalog_brand: str = '',
) -> dict[str, str]:
    """Unique title, H1, meta description for catalog listing."""
    subject, brand_txt, surf_txt = _catalog_listing_subject(
        type_code,
        racket_brand=racket_brand,
        shoe_brand=shoe_brand,
        surface_active=surface_active,
        catalog_brand=catalog_brand,
    )
    title = _catalog_listing_title(browse_mode, subject)
    h1 = _catalog_listing_h1(browse_mode, subject)

    count_bit = f' {product_count} models.' if product_count else ''
    if brand_txt:
        desc = (
            f'{subject} in stock in Tbilisi at {SITE_NAME}.{count_bit} '
            f'Free city delivery from 30 GEL.'
        )
        if surf_txt:
            desc = f'{desc} Surface: {surf_txt}.'
    elif browse_mode == 'preorder':
        desc = (
            f'{subject} by preorder to Georgia at {SITE_NAME}. '
            'Indicative prices until the order is confirmed.'
        )
    else:
        desc = (
            f'{subject} in stock in Tbilisi at {SITE_NAME}. '
            'Rackets, shoes, strings, and free city delivery from 30 GEL.'
        )
    desc = _clip_meta(desc)

    return {
        'seo_page_title': title,
        'seo_page_h1': h1,
        'seo_meta_description': desc,
    }


def append_query(url: str, params: dict) -> str:
    if not params:
        return url
    q = urlencode({k: v for k, v in params.items() if v is not None and v != ''})
    return f'{url}?{q}' if q else url


def _shoe_brand_for_path(shoe_brand: str, catalog_brand: str) -> tuple[str, str]:
    """Use the locked catalog brand as the path brand. Do not repeat it as ?cbrand=."""
    shoe_brand = shoe_brand or 'all'
    locked = (catalog_brand or '').strip()
    if shoe_brand == 'all' and locked:
        return locked, ''
    return shoe_brand, ''


def append_cbrand_query(url: str, catalog_brand: str | None) -> str:
    cb = (catalog_brand or '').strip()
    if not cb:
        return url
    b = quote(cb, safe='')
    join = '&' if '?' in url else '?'
    return f'{url}{join}cbrand={b}'


def shoe_surface_tab_href(
    browse_mode: str,
    *,
    type_slug: str | None,
    type_code: str | None,
    shoe_brand: str,
    surface: str,
    catalog_brand: str,
    site_locale: str | None = None,
) -> str:
    """Relative URL for a shoe surface tab (SEO path when type + brand + surface allow)."""
    shoe_brand, catalog_brand = _shoe_brand_for_path(shoe_brand, catalog_brand)
    shoe_brand = shoe_brand or 'all'
    surface = surface or 'all'
    if not type_code or type_code not in SHOE_TYPES:
        base = shop_reverse(
            'shop:preorder' if browse_mode == 'preorder' else 'shop:stock',
            site_locale=site_locale,
        )
        params: dict[str, str] = {}
        if type_code:
            params['type'] = type_code
        if surface != 'all':
            params['surf'] = surface
        if shoe_brand != 'all':
            params['sbrand'] = shoe_brand
        return append_cbrand_query(append_query(base, params), catalog_brand)

    if not type_slug:
        base = shop_reverse(
            'shop:preorder' if browse_mode == 'preorder' else 'shop:stock',
            site_locale=site_locale,
        )
        params = {'type': type_code}
        if surface != 'all':
            params['surf'] = surface
        if shoe_brand != 'all':
            params['sbrand'] = shoe_brand
        return append_cbrand_query(append_query(base, params), catalog_brand)

    stock = browse_mode == 'stock'
    ts = type_slug
    sb = shoe_brand if shoe_brand != 'all' else None
    path_surface = surf_query_to_surface_slug(surface) if surface != 'all' else None

    if stock:
        if sb and path_surface:
            u = shop_reverse(
                'shop:stock_catalog_shoe',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
                surface_slug=path_surface,
            )
        elif sb:
            u = shop_reverse(
                'shop:stock_catalog_brand',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
        else:
            u = shop_reverse(
                'shop:stock_catalog_type', site_locale=site_locale, type_slug=ts
            )
            extra: dict[str, str] = {}
            if surface != 'all':
                extra['surf'] = surface
            if shoe_brand != 'all':
                extra['sbrand'] = shoe_brand
            u = append_query(u, extra)
    else:
        if sb and path_surface:
            u = shop_reverse(
                'shop:preorder_catalog_shoe',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
                surface_slug=path_surface,
            )
        elif sb:
            u = shop_reverse(
                'shop:preorder_catalog_brand',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
        else:
            u = shop_reverse(
                'shop:preorder_catalog_type',
                site_locale=site_locale,
                type_slug=ts,
            )
            extra = {}
            if surface != 'all':
                extra['surf'] = surface
            if shoe_brand != 'all':
                extra['sbrand'] = shoe_brand
            u = append_query(u, extra)
    return append_cbrand_query(u, catalog_brand)


def shoe_brand_tab_href(
    browse_mode: str,
    *,
    type_slug: str | None,
    type_code: str | None,
    shoe_brand: str,
    surface: str,
    catalog_brand: str,
    site_locale: str | None = None,
) -> str:
    """Relative URL for a shoe brand tab."""
    shoe_brand, catalog_brand = _shoe_brand_for_path(shoe_brand, catalog_brand)
    shoe_brand = shoe_brand or 'all'
    surface = surface or 'all'
    if not type_code or type_code not in SHOE_TYPES:
        base = shop_reverse(
            'shop:preorder' if browse_mode == 'preorder' else 'shop:stock',
            site_locale=site_locale,
        )
        params: dict[str, str] = {}
        if type_code:
            params['type'] = type_code
        if surface != 'all':
            params['surf'] = surface
        if shoe_brand != 'all':
            params['sbrand'] = shoe_brand
        return append_cbrand_query(append_query(base, params), catalog_brand)

    if not type_slug:
        base = shop_reverse(
            'shop:preorder' if browse_mode == 'preorder' else 'shop:stock',
            site_locale=site_locale,
        )
        params = {'type': type_code, 'surf': surface}
        if shoe_brand != 'all':
            params['sbrand'] = shoe_brand
        return append_cbrand_query(append_query(base, params), catalog_brand)

    stock = browse_mode == 'stock'
    ts = type_slug
    sb = shoe_brand if shoe_brand != 'all' else None
    path_surface = surf_query_to_surface_slug(surface) if surface != 'all' else None

    if stock:
        if sb and path_surface:
            u = shop_reverse(
                'shop:stock_catalog_shoe',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
                surface_slug=path_surface,
            )
        elif sb:
            u = shop_reverse(
                'shop:stock_catalog_brand',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
        else:
            u = shop_reverse(
                'shop:stock_catalog_type', site_locale=site_locale, type_slug=ts
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
    else:
        if sb and path_surface:
            u = shop_reverse(
                'shop:preorder_catalog_shoe',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
                surface_slug=path_surface,
            )
        elif sb:
            u = shop_reverse(
                'shop:preorder_catalog_brand',
                site_locale=site_locale,
                type_slug=ts,
                brand_slug=brand_to_slug(sb),
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
        else:
            u = shop_reverse(
                'shop:preorder_catalog_type',
                site_locale=site_locale,
                type_slug=ts,
            )
            if surface != 'all':
                u = append_query(u, {'surf': surface})
    return append_cbrand_query(u, catalog_brand)


def pdp_seo_title(product, *, pdp_mode: str, stock_qty: int) -> str:
    """Document + Open Graph title: shop | brand + model + category | status (pipes for previews)."""
    brand = (product.brand or '').strip()
    name = (product.name or '').strip()
    type_disp = (product.get_type_display() or '').strip()
    center = ' '.join(p for p in (brand, name, type_disp) if p).strip()
    if not center:
        center = type_disp or (product.name or '').strip() or 'Product'

    if pdp_mode == 'stock' and stock_qty > 0:
        suffix = 'In stock'
    elif pdp_mode == 'stock':
        suffix = 'Tbilisi'
    else:
        suffix = 'Preorder'

    left = f'{SITE_NAME} | '
    mid = f' | {suffix}'
    max_len = PDP_SEO_TITLE_MAX_LEN
    overhead = len(left) + len(mid)
    room = max_len - overhead
    if room < 12:
        room = 12
    c = center
    if len(c) > room:
        c = c[: room - 1].rstrip(' |,;') + '…'
    return left + c + mid


def pdp_meta_description(product, *, pdp_mode: str, stock_qty: int) -> str:
    brand = (product.brand or '').strip()
    name = (product.name or '').strip()
    kind = (product.get_type_display() or 'Tennis gear').strip()
    lead = ' '.join(part for part in (brand, name) if part).strip() or kind
    if pdp_mode == 'stock' and stock_qty > 0:
        tail = 'In stock in Tbilisi. Free delivery from 30 GEL.'
    elif pdp_mode == 'stock':
        tail = 'Ask Tenrivals in Tbilisi about availability and sizes.'
    else:
        tail = 'Preorder to Georgia with official customs clearance.'
    extra = ''
    if product.short_description:
        extra = ' ' + ' '.join(str(product.short_description).split())
    return _clip_meta(f'{lead}. {kind} at {SITE_NAME}. {tail}{extra}')


def pdp_product_json_ld(
    request,
    product,
    *,
    pdp_mode: str,
    stock_qty: int,
    price_value: Decimal | None,
) -> dict:
    """Schema.org Product (dict for json_script or |safe JSON)."""
    from .responsive_images import image_rendition

    images = []
    for n in ('image_1', 'image_2', 'image_3', 'image_4', 'image_5'):
        f = getattr(product, n, None)
        if f:
            try:
                rendition = image_rendition(f, default_width=1600)
                images.append(request.build_absolute_uri(rendition.full if rendition else f.url))
            except Exception:
                pass
    price = None
    if price_value is not None and (
        (pdp_mode == 'stock' and stock_qty > 0) or pdp_mode == 'preorder'
    ):
        try:
            price = str(price_value.quantize(Decimal('0.01')))
        except Exception:
            price = str(price_value)
    if pdp_mode == 'preorder':
        availability = 'https://schema.org/PreOrder'
    else:
        availability = 'https://schema.org/InStock'
    brand = (product.brand or '').strip()
    page_url = absolute_public_shop_url(
        request,
        shop_reverse(
            'shop:product_detail',
            product.pk,
            site_locale=getattr(request, 'site_locale', None),
        ),
    )
    data: dict = {
        '@context': 'https://schema.org',
        '@type': 'Product',
        'name': product.name,
        'description': (product.short_description or product.description or product.name or '')[:5000],
        'sku': product.sku or str(product.pk),
        'brand': {'@type': 'Brand', 'name': brand} if brand else None,
        'image': images[:8] if images else None,
        'url': page_url,
    }
    # Offer only when the page shows a price. No invented price, rating, or review.
    if price:
        data['offers'] = {
            '@type': 'Offer',
            'url': page_url,
            'priceCurrency': 'GEL',
            'price': price,
            'availability': availability,
            'seller': {'@id': online_store_id(request)},
        }
    return {k: v for k, v in data.items() if v is not None}


def online_store_id(request) -> str:
    return site_organization_json_ld(request)['@id']


def site_organization_json_ld(request) -> dict:
    """Online store, not a local Store. No street address: there is no public shop counter."""
    store_path = shop_reverse('shop:index', site_locale=getattr(request, 'site_locale', None))
    store_url = absolute_public_shop_url(request, store_path)
    store_id = f'{store_url}#onlinestore'

    return {
        '@context': 'https://schema.org',
        '@type': 'OnlineStore',
        '@id': store_id,
        'name': f'{SITE_NAME} Tennis Shop',
        'description': (
            'Online tennis equipment store in Tbilisi, Georgia. '
            'In-stock catalog and preorder from the EU and USA. '
            'Tbilisi delivery is free from 30 GEL and 10 GEL below that.'
        ),
        'url': store_url,
        'telephone': '+995591288967',
        'email': 'andy.rivals@tenrivals.com',
        'areaServed': {
            '@type': 'Country',
            'name': 'Georgia',
        },
        'sameAs': [
            'https://www.instagram.com/tennis_rivals_shop/',
            'https://t.me/tennis_rivals_shop_tbilisi',
            'https://wa.me/995591288967',
        ],
    }


_TRACKING_QUERY_KEYS = frozenset({
    'gclid',
    'fbclid',
    'yclid',
    'msclkid',
    'mc_cid',
    'mc_eid',
    'gbraid',
    'wbraid',
})
_QUERY_DEFAULTS = {
    'w': 'all',
    'head': 'all',
    'pat': 'all',
    'brand': 'all',
    'sbrand': 'all',
    'surf': 'all',
    'g': 'all',
    'type': '',
    'ssize': '',
    'cbrand': '',
    'category': '',
}
FACET_QUERY_KEYS = frozenset({'w', 'head', 'pat', 'ssize', 'g', 'category'})


def _is_tracking_query_key(key: str) -> bool:
    return key.startswith('utm_') or key in _TRACKING_QUERY_KEYS


def _query_pairs(query) -> list[tuple[str, str]]:
    if hasattr(query, 'lists'):
        pairs = []
        for key, values in query.lists():
            for value in values:
                pairs.append((key, value))
        return pairs
    return [(str(key), '' if value is None else str(value)) for key, value in query.items()]


def racket_catalog_href(
    *,
    site_locale: str | None,
    brand_name: str | None,
    weight: str = 'all',
    head: str = 'all',
    pattern: str = 'all',
    catalog_brand: str = '',
    keep_catalog_brand: bool = True,
) -> str:
    """Racket filter URL without default params or type/brand already expressed by the path."""
    chosen = (brand_name or '').strip()
    if not chosen or chosen == 'all':
        chosen = (catalog_brand or '').strip() if keep_catalog_brand else ''
    brand_slug = brand_to_slug(chosen) if chosen and chosen.lower() != 'all' else None
    path = build_stock_catalog_path('rackets', brand_slug, site_locale=site_locale)
    params: dict[str, str] = {}
    if weight and weight != 'all':
        params['w'] = weight
    if head and head != 'all':
        params['head'] = head
    if pattern and pattern != 'all':
        params['pat'] = pattern
    return append_query(path, params)


def clean_catalog_target(
    *,
    request_path: str,
    query,
    site_locale: str | None,
    path_type_slug: str | None,
    path_brand_slug: str | None,
    path_surface_slug: str | None,
    locked_brand_name: str | None,
    resolved_brand_slug: str | None,
) -> str | None:
    """301 target when the catalog URL repeats the path or sends default filters.

    Real weight/head/pattern/size filters and UTM parameters stay. Returns None
    when the request is already canonical.
    """
    pairs = _query_pairs(query)
    by_key: dict[str, str] = {}
    for key, value in pairs:
        by_key[key] = value

    type_code = type_slug_to_code(path_type_slug) or (by_key.get('type') or '').strip()
    if type_code == 'RACKETS':
        type_code = ProductType.RACKET
    type_slug = type_code_to_slug(type_code) if type_code else None

    surface_slug = None
    if type_code in SHOE_TYPES:
        if path_surface_slug and path_surface_slug.lower() in SURFACE_SLUG_TO_SURF:
            surface_slug = path_surface_slug.lower()
        else:
            surface_slug = surf_query_to_surface_slug((by_key.get('surf') or '').strip())

    brand_slug = (path_brand_slug or '').strip() or (resolved_brand_slug or '').strip() or None
    if brand_slug == '':
        brand_slug = None

    used_type = False
    used_brand = False
    used_surface = False
    on_brand_catalog = False

    if type_code in SHOE_TYPES and brand_slug and surface_slug:
        path = build_stock_catalog_path(
            type_slug, brand_slug, surface_slug, site_locale=site_locale
        )
        used_type = used_brand = used_surface = True
    elif type_code in SHOE_TYPES or type_code == ProductType.RACKET:
        if brand_slug:
            path = build_stock_catalog_path(type_slug, brand_slug, site_locale=site_locale)
            used_type = used_brand = True
        elif type_slug:
            path = build_stock_catalog_path(type_slug, site_locale=site_locale)
            used_type = True
        else:
            path = request_path
    elif type_slug and brand_slug:
        path = shop_reverse(
            'shop:brand_catalog',
            brand_slug=brand_slug,
            site_locale=site_locale,
        )
        used_brand = True
        on_brand_catalog = True
    elif type_slug:
        path = build_stock_catalog_path(type_slug, site_locale=site_locale)
        used_type = True
    elif brand_slug and (locked_brand_name or by_key.get('cbrand')):
        path = shop_reverse(
            'shop:brand_catalog',
            brand_slug=brand_slug,
            site_locale=site_locale,
        )
        used_brand = True
        on_brand_catalog = True
    else:
        path = request_path

    drop = set()
    if used_type:
        drop.add('type')
    if used_brand:
        drop.update({'brand', 'sbrand', 'cbrand'})
    if used_surface:
        drop.add('surf')
    if on_brand_catalog:
        drop.add('cbrand')

    kept: list[tuple[str, str]] = []
    for key, value in pairs:
        if key in drop:
            continue
        default = _QUERY_DEFAULTS.get(key)
        if default is not None and (value or '') == default:
            continue
        if key == 'surf' and used_surface:
            continue
        if not _is_tracking_query_key(key) and key not in _QUERY_DEFAULTS and key not in FACET_QUERY_KEYS:
            # Keep unknown params (pagination, experiments) so history and tools still work.
            pass
        if key == 'type' and on_brand_catalog and type_code and not used_type:
            kept.append((key, type_code))
            continue
        if key in drop:
            continue
        kept.append((key, value))

    # Brand-catalog type filter is the canonical query when the type is not a path segment.
    if on_brand_catalog and type_code and not used_type and not any(k == 'type' for k, _ in kept):
        kept.insert(0, ('type', type_code))

    # De-duplicate while preserving order.
    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for item in kept:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)

    target = path if not unique else f'{path}?{urlencode(unique)}'
    current = request_path
    if pairs:
        current = f'{request_path}?{urlencode(pairs)}'
    if _catalog_urls_match(target, current):
        return None
    return target


def _catalog_urls_match(left: str, right: str) -> bool:
    a = urlsplit(left)
    b = urlsplit(right)
    if a.path != b.path:
        return False
    return sorted(parse_qsl(a.query, keep_blank_values=True)) == sorted(
        parse_qsl(b.query, keep_blank_values=True)
    )


def catalog_robots_directive(query) -> str | None:
    """noindex for faceted combinations. Clean category and brand URLs stay indexable."""
    by_key = {key: value for key, value in _query_pairs(query)}
    for key in FACET_QUERY_KEYS:
        value = (by_key.get(key) or '').strip()
        if not value or value == _QUERY_DEFAULTS.get(key, ''):
            continue
        if key == 'surf':
            continue
        return 'noindex, follow'
    surf = (by_key.get('surf') or '').strip()
    if surf and surf != 'all':
        return 'noindex, follow'
    return None


def catalog_item_list_json_ld(request, products, list_url: str) -> dict:
    """ItemList of the product cards this response actually renders."""
    site_locale = getattr(request, 'site_locale', None)
    elements = []
    for position, product in enumerate(products, start=1):
        path = shop_reverse('shop:product_detail', product.pk, site_locale=site_locale)
        elements.append(
            {
                '@type': 'ListItem',
                'position': position,
                'url': absolute_public_shop_url(request, path),
                'name': (product.name or '').strip() or f'Product {product.pk}',
            }
        )
    return {
        '@context': 'https://schema.org',
        '@type': 'ItemList',
        'url': list_url,
        'numberOfItems': len(elements),
        'itemListElement': elements,
    }


def article_json_ld(
    request,
    *,
    headline: str,
    description: str,
    url: str,
    date_published: str,
    date_modified: str | None = None,
    schema_type: str = 'Article',
) -> dict:
    """Editorial Article or BlogPosting. Dates come from the content source, never request time."""
    store_id = online_store_id(request)
    data = {
        '@context': 'https://schema.org',
        '@type': schema_type,
        'headline': headline,
        'description': description,
        'mainEntityOfPage': url,
        'url': url,
        'datePublished': date_published,
        'author': {'@id': store_id},
        'publisher': {'@id': store_id},
    }
    if date_modified:
        data['dateModified'] = date_modified
    return data
