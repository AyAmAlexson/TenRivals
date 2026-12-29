import json
from decimal import Decimal
from itertools import chain
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.core.mail import send_mail, EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q
from django.db.utils import DatabaseError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST
from django.utils.translation import gettext as _

from .seo_catalog import absolute_public_shop_url
from .site_locale import django_lang_for_site_locale, shop_reverse

from .cart_session import (
    CART_TTL_DAYS,
    build_cart_page_rows,
    get_cart,
    product_eligible_for_storefront_cart,
    remove_line,
    remove_line_at_index_verified,
    remove_line_by_product_variant,
    save_cart,
    set_cart_promo,
    set_line_qty,
    try_add_to_cart,
)
from .barcodes import attach_barcode_inputs, pairs_from_post, validate_barcode_pairs, write_barcode_pairs
from .home_categories import HOME_CATEGORY_SPECS
from .catalog_utils import (
    FEATURED_STOCK_BRANDS,
    annotate_preorder_listing_quantity,
    annotate_stock_listing_quantity,
    annotate_stock_shelf_priority,
    distinct_brand_names,
    distinct_brands_for_type,
    filter_products_by_listing_channel,
    filter_products_by_shoe_size,
    order_products_by_effective_price,
    positive_shoe_size_labels,
    shoe_size_sort_key,
    stock_catalog_storefront_queryset,
)
from .forms import (
    AccessoryForm,
    ApparelForm,
    BagForm,
    BallsForm,
    ProductForm,
    RacketForm,
    ShoeForm,
    StringForm,
)
from .models import (
    Accessory,
    Apparel,
    Bag,
    Balls,
    Category,
    CourtSurface,
    Gender,
    BlogPost,
    HomeCategoryCard,
    HomeHeroContent,
    HomeHeroSlide,
    Customer,
    OrderForMe,
    OrderForMeItem,
    Product,
    ProductCollection,
    ProductListing,
    ProductListingChannel,
    ProductType,
    PromoCode,
    PromoRedemption,
    Racket,
    SalesOrder,
    SalesOrderLine,
    Shoe,
    String,
)
from .new_in_stock import flag_new_in_stock
from .sales_order_stock import (
    get_variant_qty_map,
    product_requires_variant,
    take_lines_from_stock,
    validate_order_line_demands,
)
from .sales_order_utils import (
    allocate_invoice_number,
    allocate_order_for_me_number,
    gross_split_vat_net,
    line_amounts,
    product_unit_gross_price,
)
from .delivery_fees import checkout_delivery
from .promo_codes import evaluate_promo_for_cart_rows, normalize_promo_code
from .email_links import absolute_url_for_email

_PRODUCT_SUBCLASS_SELECT = (
    'shoe',
    'racket',
    'apparel',
    'string',
    'bag',
    'balls',
    'accessory',
)

_SHOE_TYPES = frozenset(
    {
        ProductType.MENS_SHOES,
        ProductType.WOMENS_SHOES,
        ProductType.JUNIOR_SHOES,
    }
)
_APPAREL_TYPES = frozenset(
    {
        ProductType.MENS_APPAREL,
        ProductType.WOMENS_APPAREL,
        ProductType.JUNIOR_APPAREL,
    }
)
_ACCESSORY_TYPES = frozenset(
    {ProductType.GRIPS, ProductType.DAMPENERS, ProductType.ACCESSORIES}
)

# Virtual catalog filter: accessories + grips + strings (separate ProductTypes in DB).
CATALOG_ACCESSORIES_EQUIPMENT_TYPE = 'ACC_GEAR'
_CATALOG_ACCESSORIES_EQUIPMENT_TYPES = frozenset(
    {
        ProductType.ACCESSORIES,
        ProductType.GRIPS,
        ProductType.DAMPENERS,
        ProductType.STRINGS,
    }
)


def _shop_redirect(request, viewname: str, *args, **kwargs):
    return redirect(
        shop_reverse(
            viewname,
            *args,
            site_locale=getattr(request, 'site_locale', None),
            **kwargs,
        )
    )


def _form_class_for_product_type(type_code: str | None):
    if not type_code:
        return ProductForm
    if type_code in _SHOE_TYPES:
        return ShoeForm
    if type_code == ProductType.RACKET:
        return RacketForm
    if type_code in _APPAREL_TYPES:
        return ApparelForm
    if type_code == ProductType.STRINGS:
        return StringForm
    if type_code == ProductType.BAGS:
        return BagForm
    if type_code == ProductType.BALLS:
        return BallsForm
    if type_code in _ACCESSORY_TYPES:
        return AccessoryForm
    return ProductForm


def _edit_instance_and_form(base: Product):
    """Resolve MTI child instance and matching ModelForm for staff edit."""
    t = base.type
    try:
        if t in _SHOE_TYPES:
            return base.shoe, ShoeForm
        if t == ProductType.RACKET:
            return base.racket, RacketForm
        if t in _APPAREL_TYPES:
            return base.apparel, ApparelForm
        if t == ProductType.STRINGS:
            return base.string, StringForm
        if t == ProductType.BAGS:
            return base.bag, BagForm
        if t == ProductType.BALLS:
            return base.balls, BallsForm
        if t in _ACCESSORY_TYPES:
            return base.accessory, AccessoryForm
    except (
        Shoe.DoesNotExist,
        Racket.DoesNotExist,
        Apparel.DoesNotExist,
        String.DoesNotExist,
        Bag.DoesNotExist,
        Balls.DoesNotExist,
        Accessory.DoesNotExist,
    ):
        pass
    return base, ProductForm


def _parse_listing_channel_param(raw):
    if raw in (ProductListingChannel.STOCK, 'stock', 'STOCK'):
        return ProductListingChannel.STOCK
    if raw in (ProductListingChannel.PREORDER, 'preorder', 'PREORDER'):
        return ProductListingChannel.PREORDER
    return None


def _product_on_listing_channel(product: Product, channel: str) -> bool:
    """Match catalog rules: if no rows exist for a channel, any product is eligible."""
    if not ProductListing.objects.filter(channel=channel).exists():
        return True
    return product.listings.filter(channel=channel).exists()


def _stock_listing_quantity(product: Product) -> int:
    row = product.listings.filter(channel=ProductListingChannel.STOCK).first()
    return int(row.quantity) if row else 0


def _preorder_listing_quantity(product: Product) -> int:
    row = product.listings.filter(channel=ProductListingChannel.PREORDER).first()
    return int(row.quantity) if row else 0


def _resolve_pdp_display_mode(request, product: Product) -> str:
    """'stock' | 'preorder' — drives breadcrumbs and price copy."""
    requested = _parse_listing_channel_param(
        request.GET.get('channel') or request.GET.get('from')
    )
    on_stock = _product_on_listing_channel(product, ProductListingChannel.STOCK)
    on_preorder = _product_on_listing_channel(product, ProductListingChannel.PREORDER)
    qty = _stock_listing_quantity(product)

    if requested == ProductListingChannel.STOCK:
        return 'stock'
    if requested == ProductListingChannel.PREORDER:
        return 'preorder'

    if qty > 0 and on_stock:
        return 'stock'
    if on_stock and bool(getattr(product, 'in_stock', False)) and qty == 0:
        return 'stock'
    if on_preorder:
        return 'preorder'
    if on_stock:
        return 'stock'
    return 'preorder'


_PDP_BREADCRUMB_TYPE_LABELS = {
    ProductType.RACKET: 'Rackets',
    ProductType.MENS_APPAREL: "Men's apparel",
    ProductType.WOMENS_APPAREL: "Women's apparel",
    ProductType.JUNIOR_APPAREL: 'Junior apparel',
    ProductType.MENS_SHOES: "Men's Shoes",
    ProductType.WOMENS_SHOES: "Women's Shoes",
    ProductType.JUNIOR_SHOES: 'Junior Shoes',
    ProductType.BAGS: 'Bags & covers',
    ProductType.STRINGS: 'Strings',
    ProductType.GRIPS: 'Grips',
    ProductType.DAMPENERS: 'Dampeners',
    ProductType.BALLS: 'Balls',
    ProductType.ACCESSORIES: 'Accessories',
    ProductType.OTHER: 'Other',
}


def _pdp_breadcrumb_type_label(product: Product) -> str:
    return _PDP_BREADCRUMB_TYPE_LABELS.get(
        product.type,
        product.get_type_display(),
    )


def _save_listing_from_form(product, form):
    ch = form.cleaned_data.get('listing_channel')
    if not ch:
        return
    qty = form.cleaned_data.get('listing_quantity')
    ProductListing.objects.update_or_create(
        product=product,
        channel=ch,
        defaults={'quantity': max(0, int(qty if qty is not None else 0))},
    )


def _redirect_after_product_form_save(request, product, form):
    """Honor `next` if internal; otherwise show the public product page in the right catalog context."""
    next_url = _safe_internal_redirect(request, request.POST.get('next'))
    if next_url:
        return redirect(next_url)
    ch = (
        form.cleaned_data.get('listing_channel') or ProductListingChannel.PREORDER
    )
    channel_q = (
        'stock' if ch == ProductListingChannel.STOCK else 'preorder'
    )
    return redirect(
        f'{shop_reverse("shop:product_detail", product.pk, site_locale=request.site_locale)}?channel={channel_q}'
    )


def _edit_listing_channel_and_qty(product: Product, query_channel: str | None):
    """Default catalog row for staff edit: ?channel= wins; else stock listing if any; else preorder."""
    if query_channel:
        row = product.listings.filter(channel=query_channel).first()
        return query_channel, int(row.quantity) if row else 0
    stock_row = product.listings.filter(channel=ProductListingChannel.STOCK).first()
    if stock_row:
        return ProductListingChannel.STOCK, int(stock_row.quantity)
    preorder_row = product.listings.filter(channel=ProductListingChannel.PREORDER).first()
    if preorder_row:
        return ProductListingChannel.PREORDER, int(preorder_row.quantity)
    return ProductListingChannel.PREORDER, 0


def _safe_internal_redirect(request, url: str | None):
    if not url:
        return None
    u = url.strip()
    if u.startswith('/') and not u.startswith('//'):
        return u
    allowed = {h for h in settings.ALLOWED_HOSTS if h and h != '*'}
    if not allowed:
        allowed = {request.get_host()}
    if url_has_allowed_host_and_scheme(
        url,
        allowed_hosts=allowed,
        require_https=request.is_secure(),
    ):
        return url
    return None

_MAX_HOME_FEATURED_BLOG = 12
_HOME_FEATURED_PRODUCTS = 10
_HOME_NEW_RACKETS = 4
_HOME_NEW_MENS_SHOES = 4
_HOME_NEW_WOMENS_SHOES = 2


def _home_category_cards(site_locale):
    uploaded = {
        row.code: row
        for row in HomeCategoryCard.objects.exclude(image='')
    }
    cards = []
    for spec in HOME_CATEGORY_SPECS:
        if spec['catalog']:
            url = shop_reverse(
                'shop:stock_catalog_type',
                spec['catalog'],
                site_locale=site_locale,
            )
        else:
            url = (
                shop_reverse('shop:stock', site_locale=site_locale)
                + f"?type={spec['stock_type']}"
            )
        row = uploaded.get(spec['code'])
        cards.append({
            'code': spec['code'],
            'label': _(spec['label']),
            'lead': _(spec['lead']),
            'fallback': spec['fallback'],
            'url': url,
            'image': row.image if row and row.image else None,
        })
    return cards


def index(request):
    hero_row = HomeHeroContent.load()
    hero_text = hero_row.localized_strings(
        django_lang_for_site_locale(getattr(request, 'site_locale', None))
    )
    hero_slides = list(HomeHeroSlide.objects.all()[:5])
    featured_blog_posts = list(
        BlogPost.objects.filter(
            is_published=True,
            is_featured_on_home=True,
        ).order_by('featured_sort_order', '-published_at', '-id')[:_MAX_HOME_FEATURED_BLOG]
    )
    active_products = Product.objects.filter(is_active=True).select_related(
        *_PRODUCT_SUBCLASS_SELECT,
        'category',
    )
    featured_products = list(
        annotate_stock_listing_quantity(
            active_products.filter(featured_product=True).order_by('-created_at')
        )[:_HOME_FEATURED_PRODUCTS]
    )
    stock_products = (
        stock_catalog_storefront_queryset()
        .select_related(*_PRODUCT_SUBCLASS_SELECT, 'category')
        .distinct()
    )
    stock_products = order_products_by_effective_price(stock_products)
    stock_products = annotate_stock_shelf_priority(stock_products)
    stock_products = stock_products.order_by(
        '-_shelf_first', '-in_stock', '-sort_price', 'id'
    )
    new_arrivals = list(
        chain(
            stock_products.filter(type=ProductType.RACKET).order_by('-created_at')[
                :_HOME_NEW_RACKETS
            ],
            stock_products.filter(type=ProductType.MENS_SHOES).order_by('-created_at')[
                :_HOME_NEW_MENS_SHOES
            ],
            stock_products.filter(type=ProductType.WOMENS_SHOES).order_by(
                '-created_at'
            )[:_HOME_NEW_WOMENS_SHOES],
        )
    )
    flag_new_in_stock([*featured_products, *new_arrivals])
    home_collections = list(
        ProductCollection.objects.filter(is_archived=False).order_by('-updated_at', 'title')
    )
    from .seo_catalog import site_organization_json_ld

    site_loc = getattr(request, 'site_locale', None)
    home_path = shop_reverse('shop:index', site_locale=site_loc)
    return render(
        request,
        'shop/index.html',
        {
            'hero_text': hero_text,
            'hero_slides': hero_slides,
            'home_collections': home_collections,
            'featured_blog_posts': featured_blog_posts,
            'featured_products': featured_products,
            'new_arrivals': new_arrivals,
            'home_category_cards': _home_category_cards(site_loc),
            'featured_stock_brands': FEATURED_STOCK_BRANDS,
            'seo_page_title': _(
                'Tennis Shop in Tbilisi | Tennis Rivals'
            ),
            'seo_meta_description': _(
                'In-stock tennis rackets, shoes, and strings in Tbilisi. '
                'Free delivery from 30 GEL at Tenrivals.'
            ),
            'seo_canonical_url': absolute_public_shop_url(request, home_path),
            'schema_org_json': json.dumps(site_organization_json_ld(request)),
        },
    )


@login_required
def home_react_preview(request):
    """Closed React clone of the shop home. Login only, unlisted, not for crawlers."""
    from .home_preview import build_home_preview_payload

    response = render(
        request,
        'shop/home_react_preview.html',
        {'preview': build_home_preview_payload(request)},
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store'
    return response


def company_story(request):
    """Unlisted company landing. Public to read, closed to crawlers."""
    response = render(
        request,
        'shop/company_story.html',
        {'featured_stock_brands': FEATURED_STOCK_BRANDS},
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'private, no-store'
    return response


def brands(request):
    from .seo_catalog import absolute_public_shop_url

    path = shop_reverse('shop:brands', site_locale=getattr(request, 'site_locale', None))
    return render(
        request,
        'shop/brands.html',
        {
            'featured_stock_brands': FEATURED_STOCK_BRANDS,
            'seo_page_title': 'Tennis Brands | Tenrivals',
            'seo_meta_description': (
                'Wilson, HEAD, Babolat, Yonex, and other tennis brands in stock at Tenrivals in Tbilisi.'
            ),
            'seo_canonical_url': absolute_public_shop_url(request, path),
        },
    )


def _pdp_variant_option_dicts(product: Product):
    m = get_variant_qty_map(product)
    return [{'label': k, 'qty': int(v)} for k, v in sorted(m.items()) if int(v or 0) > 0]


@ensure_csrf_cookie
def product_detail(request, pk):
    product = get_object_or_404(
        Product.objects.select_related(
            *_PRODUCT_SUBCLASS_SELECT,
            'category',
        ).prefetch_related('listings'),
        pk=pk,
        is_active=True,
    )
    from .responsive_images import image_rendition

    gallery = []
    pdp_images = []
    for name in ("image_1", "image_2", "image_3", "image_4", "image_5"):
        f = getattr(product, name)
        if f:
            rendition = image_rendition(f, default_width=1600)
            if rendition:
                pdp_images.append(f)
                gallery.append(rendition.full)
    pdp_og_image_url = (
        request.build_absolute_uri(gallery[0]) if gallery else ""
    )
    pdp_mode = _resolve_pdp_display_mode(request, product)
    stock_listing_qty = _stock_listing_quantity(product)
    preorder_listing_qty = _preorder_listing_quantity(product)
    variant_opts = _pdp_variant_option_dicts(product)
    pdp_cart_enabled = (
        pdp_mode == 'stock'
        and stock_listing_qty > 0
        and product_eligible_for_storefront_cart(product)
        and (not product_requires_variant(product) or bool(variant_opts))
    )
    pdp_requires_size_pick = bool(
        pdp_cart_enabled and product_requires_variant(product) and variant_opts
    )
    from .seo_catalog import (
        pdp_meta_description,
        pdp_product_json_ld,
        pdp_seo_title,
        site_organization_json_ld,
        type_code_to_slug,
    )

    price_ld = None
    if pdp_mode == 'stock' and stock_listing_qty > 0:
        price_ld = product.primary_price
    elif pdp_mode == 'preorder':
        price_ld = product.margin_price
    org_ld = site_organization_json_ld(request)
    prod_ld = pdp_product_json_ld(
        request,
        product,
        pdp_mode=pdp_mode,
        stock_qty=stock_listing_qty,
        price_value=price_ld,
    )
    schema_org_json = json.dumps([org_ld, prod_ld], default=str)
    site_loc = getattr(request, 'site_locale', None)
    pdp_path = shop_reverse('shop:product_detail', product.pk, site_locale=site_loc)
    seo_canonical_url = absolute_public_shop_url(request, pdp_path)
    return render(
        request,
        "shop/product_detail.html",
        {
            "product": product,
            "pdp_images": pdp_images,
            "pdp_gallery": gallery,
            "pdp_og_image_url": pdp_og_image_url,
            "seo_canonical_url": seo_canonical_url,
            "pdp_mode": pdp_mode,
            "stock_listing_qty": stock_listing_qty,
            "preorder_listing_qty": preorder_listing_qty,
            "pdp_type_breadcrumb_label": _pdp_breadcrumb_type_label(product),
            "pdp_type_slug": type_code_to_slug(product.type),
            "pdp_cart_enabled": pdp_cart_enabled,
            "pdp_requires_size_pick": pdp_requires_size_pick,
            "pdp_variant_options_json": json.dumps(variant_opts),
            "pdp_variant_options": variant_opts,
            "seo_page_title": pdp_seo_title(
                product, pdp_mode=pdp_mode, stock_qty=stock_listing_qty
            ),
            "seo_meta_description": pdp_meta_description(
                product, pdp_mode=pdp_mode, stock_qty=stock_listing_qty
            ),
            "schema_org_json": schema_org_json,
        },
    )


def _catalog_browse_context(
    request,
    browse_mode: str,
    *,
    path_type_slug: str | None = None,
    path_brand_slug: str | None = None,
    path_surface_slug: str | None = None,
    locked_catalog_brand: str | None = None,
    brand_catalog_slug: str | None = None,
):
    if browse_mode not in ('preorder', 'stock'):
        raise ValueError(browse_mode)
    site_loc = getattr(request, 'site_locale', None)
    channel = (
        ProductListingChannel.PREORDER
        if browse_mode == 'preorder'
        else ProductListingChannel.STOCK
    )

    category_slug = request.GET.get('category')
    type_code = request.GET.get('type')
    if type_code == 'RACKETS':
        type_code = ProductType.RACKET
    gender_filter = request.GET.get('g', 'all')
    surface_filter = request.GET.get('surf', 'all')
    shoe_brand = request.GET.get('sbrand', 'all')
    racket_brand = request.GET.get('brand', 'all')

    from .seo_catalog import (
        SHOE_TYPES as SEO_SHOE_TYPES,
        brand_to_slug,
        catalog_canonical_path,
        catalog_seo_texts,
        early_brand_lists_for_catalog,
        match_brand_from_slug,
        catalog_item_list_json_ld,
        catalog_robots_directive,
        racket_catalog_href,
        shoe_brand_tab_href,
        shoe_surface_tab_href,
        site_organization_json_ld,
        surf_query_to_surface_slug,
        SURFACE_SLUG_TO_SURF,
        TYPE_SLUG_TO_CODE,
        type_code_to_slug,
        type_slug_to_code,
    )

    if path_type_slug:
        ptc = type_slug_to_code(path_type_slug)
        if ptc:
            type_code = ptc
    if path_surface_slug and type_code in SEO_SHOE_TYPES:
        sf = SURFACE_SLUG_TO_SURF.get((path_surface_slug or '').lower())
        if sf:
            surface_filter = sf
    shoe_early, racket_early = early_brand_lists_for_catalog(browse_mode, type_code)
    if path_brand_slug and type_code in SEO_SHOE_TYPES:
        m = match_brand_from_slug(path_brand_slug, shoe_early)
        if m:
            shoe_brand = m
    elif path_brand_slug and type_code == ProductType.RACKET:
        m = match_brand_from_slug(path_brand_slug, racket_early)
        if m:
            racket_brand = m
    racket_weight = request.GET.get('w', 'all')
    racket_head = request.GET.get('head', 'all')
    racket_pattern = request.GET.get('pat', 'all')
    catalog_brand = (locked_catalog_brand or request.GET.get('cbrand') or '').strip()
    shoe_size = (request.GET.get('ssize') or '').strip()

    categories = Category.objects.all().order_by('name')
    products = Product.objects.filter(is_active=True)
    active_tab = 'all'

    if category_slug:
        products = products.filter(category__slug=category_slug)
        active_tab = f'cat:{category_slug}'
    elif type_code == CATALOG_ACCESSORIES_EQUIPMENT_TYPE:
        products = products.filter(type__in=_CATALOG_ACCESSORIES_EQUIPMENT_TYPES)
        active_tab = f'type:{CATALOG_ACCESSORIES_EQUIPMENT_TYPE}'
    elif type_code:
        products = products.filter(type=type_code)
        active_tab = f'type:{type_code}'

    shoe_types = {
        ProductType.MENS_SHOES,
        ProductType.WOMENS_SHOES,
        ProductType.JUNIOR_SHOES,
    }
    show_shoe_filters = type_code in shoe_types
    show_racket_filters = type_code == ProductType.RACKET

    shoe_brands = []
    racket_brands = []
    racket_patterns = []

    if show_shoe_filters:
        if gender_filter == 'm':
            products = products.filter(shoe__gender__in=[Gender.MEN, Gender.UNISEX])
        elif gender_filter == 'w':
            products = products.filter(shoe__gender__in=[Gender.WOMEN, Gender.UNISEX])

        surf_map = {
            'clay': CourtSurface.CLAY,
            'hard': CourtSurface.HARD,
            'allcourt': CourtSurface.ALL_COURT,
            'grass': CourtSurface.GRASS,
            'padel': CourtSurface.PADEL,
        }
        if surface_filter in surf_map:
            products = products.filter(shoe__surface=surf_map[surface_filter])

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
    if show_racket_filters:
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
        racket_patterns = list(
            Racket.objects.filter(is_active=True)
            .exclude(string_pattern__isnull=True)
            .exclude(string_pattern__exact='')
            .values_list('string_pattern', flat=True)
            .distinct()
            .order_by('string_pattern')
        )

        if racket_weight == 'lt280':
            products = products.filter(racket__weight_grams__lt=280)
        elif racket_weight == '280_299':
            products = products.filter(
                racket__weight_grams__gte=280, racket__weight_grams__lte=299
            )
        elif racket_weight == '300':
            products = products.filter(racket__weight_grams=300)
        elif racket_weight == 'ge301':
            products = products.filter(racket__weight_grams__gte=301)

        if racket_head == 'lt100':
            products = products.filter(racket__head_size_sq_in__lt=100)
        elif racket_head == '100':
            products = products.filter(racket__head_size_sq_in=100)
        elif racket_head == 'ge101':
            products = products.filter(racket__head_size_sq_in__gte=101)

        if racket_pattern != 'all':
            products = products.filter(racket__string_pattern=racket_pattern)

    products = filter_products_by_listing_channel(products, channel)
    products = products.select_related(*_PRODUCT_SUBCLASS_SELECT, 'category')
    if browse_mode == 'stock':
        products = annotate_stock_listing_quantity(products)
        products = products.filter(
            Q(stock_listing_qty__gt=0) | Q(in_stock=True)
        )
    else:
        products = annotate_preorder_listing_quantity(products)
        products = annotate_stock_listing_quantity(products)

    def _catalog_href(**changes: str | None) -> str:
        query = request.GET.copy()
        for key, val in changes.items():
            if val is None or val == '' or val == 'all':
                query.pop(key, None)
            else:
                query[key] = val
        encoded = query.urlencode()
        return f'{request.path}?{encoded}' if encoded else request.path

    stock_brand_chips: list[dict[str, object]] = []
    stock_brand_all_href = ''
    shoe_size_chips: list[dict[str, object]] = []
    shoe_size_all_href = ''
    if browse_mode == 'stock':
        active_name = catalog_brand
        if not active_name and racket_brand not in ('', 'all'):
            active_name = racket_brand
        if not active_name and shoe_brand not in ('', 'all'):
            active_name = shoe_brand
        active_fold = active_name.casefold()
        for name in distinct_brand_names(stock_catalog_storefront_queryset()):
            stock_brand_chips.append(
                {
                    'label': name,
                    'href': shop_reverse(
                        'shop:brand_catalog',
                        brand_slug=brand_to_slug(name),
                        site_locale=site_loc,
                    ),
                    'is_active': bool(active_fold) and active_fold == name.casefold(),
                }
            )
        stock_brand_all_href = shop_reverse('shop:stock', site_locale=site_loc)

    if show_shoe_filters and shoe_brand != 'all':
        products = products.filter(brand=shoe_brand)
    if show_racket_filters and racket_brand != 'all':
        products = products.filter(brand=racket_brand)
    if catalog_brand:
        products = products.filter(brand__iexact=catalog_brand)
        if not category_slug and not type_code:
            active_tab = f'cbrand:{catalog_brand}'

    if browse_mode == 'stock' and show_shoe_filters:
        size_labels = positive_shoe_size_labels(
            products.values_list('shoe__sizes', flat=True)
        )
        if shoe_size and shoe_size not in size_labels:
            size_labels = sorted([*size_labels, shoe_size], key=shoe_size_sort_key)
        shoe_size_all_href = _catalog_href(ssize=None)
        for label in size_labels:
            shoe_size_chips.append(
                {
                    'label': label,
                    'href': _catalog_href(ssize=label),
                    'is_active': shoe_size == label,
                }
            )
        if shoe_size:
            products = filter_products_by_shoe_size(products, shoe_size)

    products = order_products_by_effective_price(products)
    if browse_mode == 'stock':
        products = annotate_stock_shelf_priority(products)
        products = products.order_by(
            '-_shelf_first', '-in_stock', '-sort_price', 'id'
        )
    else:
        products = products.order_by('-in_stock', '-sort_price', 'id')
    products = list(products)
    flag_new_in_stock(products)
    type_tabs = [(choice.value, choice.label) for choice in ProductType]

    product_count = len(products)
    storefront_collections = []
    if browse_mode == 'stock':
        try:
            storefront_collections = list(
                ProductCollection.objects.filter(is_archived=False)
                .prefetch_related('products')
                .order_by('title', 'id')
            )
        except DatabaseError:
            # Local/staging DB can lag behind migrations; keep stock page available.
            storefront_collections = []

    active_type_slug = None
    if type_code == CATALOG_ACCESSORIES_EQUIPMENT_TYPE:
        active_type_slug = 'accessories-equipment'
    elif type_code:
        active_type_slug = type_code_to_slug(type_code)

    brand_slug_canon = None
    surface_slug_canon = None
    if type_code in SEO_SHOE_TYPES and shoe_brand != 'all' and surface_filter != 'all':
        brand_slug_canon = brand_to_slug(shoe_brand)
        surface_slug_canon = surf_query_to_surface_slug(surface_filter)
    elif type_code in SEO_SHOE_TYPES and shoe_brand != 'all':
        brand_slug_canon = brand_to_slug(shoe_brand)
    elif type_code == ProductType.RACKET and racket_brand != 'all':
        brand_slug_canon = brand_to_slug(racket_brand)

    seo_texts = catalog_seo_texts(
        browse_mode,
        type_code=type_code,
        racket_brand=racket_brand or 'all',
        shoe_brand=shoe_brand or 'all',
        surface_active=surface_filter,
        gender_filter=gender_filter,
        product_count=product_count,
        catalog_brand=catalog_brand,
    )
    if brand_catalog_slug:
        brand_path = shop_reverse(
            'shop:brand_catalog',
            brand_slug=brand_catalog_slug,
            site_locale=site_loc,
        )
        if not type_code and not category_slug:
            canonical_rel = brand_path
        elif type_code == ProductType.RACKET or type_code in SEO_SHOE_TYPES:
            canonical_rel = catalog_canonical_path(
                browse_mode,
                type_slug=active_type_slug,
                brand_slug=brand_catalog_slug,
                surface_slug=surface_slug_canon,
                site_locale=site_loc,
            )
        elif type_code:
            canonical_rel = f'{brand_path}?type={quote(type_code)}'
        else:
            canonical_rel = brand_path
    else:
        canonical_rel = catalog_canonical_path(
            browse_mode,
            type_slug=active_type_slug,
            brand_slug=brand_slug_canon,
            surface_slug=surface_slug_canon,
            site_locale=site_loc,
        )
    seo_canonical_url = absolute_public_shop_url(request, canonical_rel)
    seo_robots = catalog_robots_directive(request.GET)
    schema_org_json = json.dumps(site_organization_json_ld(request))
    item_list_json = ''
    if products and not seo_robots:
        item_list_json = json.dumps(
            catalog_item_list_json_ld(request, products, seo_canonical_url)
        )
    brand_schema_json = ''
    seo_brand_lead = ''
    if brand_catalog_slug:
        brand_schema_json = json.dumps(
            {
                '@context': 'https://schema.org',
                '@type': 'CollectionPage',
                'name': seo_texts['seo_page_h1'],
                'description': seo_texts['seo_meta_description'],
                'url': seo_canonical_url,
            }
        )
        if not type_code and not category_slug:
            seo_brand_lead = (
                f'{catalog_brand} tennis gear in stock in Tbilisi. '
                'Free delivery from 30 GEL, 10 GEL on smaller orders.'
            )
    brand_nav_slug = brand_catalog_slug or (
        brand_to_slug(catalog_brand) if catalog_brand else ''
    )
    slug_for_type = {str(v): sk for sk, v in TYPE_SLUG_TO_CODE.items()}

    shoe_surface_tabs: list[dict[str, object]] = []
    shoe_brand_tabs: list[dict[str, object]] = []
    if show_shoe_filters:
        surf_pairs = [
            ('all', 'All'),
            ('clay', 'Clay'),
            ('hard', 'Hard'),
            ('allcourt', 'AllCourt'),
            ('grass', 'Grass'),
            ('padel', 'Padel'),
        ]
        for surf_val, label in surf_pairs:
            shoe_surface_tabs.append(
                {
                    'surf': surf_val,
                    'label': label,
                    'href': shoe_surface_tab_href(
                        browse_mode,
                        type_slug=active_type_slug,
                        type_code=type_code,
                        shoe_brand=shoe_brand,
                        surface=surf_val,
                        catalog_brand=catalog_brand,
                        site_locale=site_loc,
                    ),
                    'is_active': (
                        (surface_filter == surf_val)
                        if surf_val != 'all'
                        else surface_filter in ('all', '', None)
                    ),
                }
            )
        shoe_brand_tabs.append(
            {
                'label': 'All brands',
                'href': shoe_brand_tab_href(
                    browse_mode,
                    type_slug=active_type_slug,
                    type_code=type_code,
                    shoe_brand='all',
                    surface=surface_filter,
                    catalog_brand='',
                    site_locale=site_loc,
                ),
                'is_active': shoe_brand == 'all' and not catalog_brand,
            }
        )
        for b in shoe_brands:
            shoe_brand_tabs.append(
                {
                    'label': b,
                    'href': shoe_brand_tab_href(
                        browse_mode,
                        type_slug=active_type_slug,
                        type_code=type_code,
                        shoe_brand=b,
                        surface=surface_filter,
                        catalog_brand=catalog_brand,
                        site_locale=site_loc,
                    ),
                    'is_active': shoe_brand == b,
                }
            )

    racket_brand_tabs: list[dict[str, object]] = []
    racket_weight_tabs: list[dict[str, object]] = []
    racket_head_tabs: list[dict[str, object]] = []
    racket_pattern_tabs: list[dict[str, object]] = []
    if show_racket_filters and browse_mode == 'stock':
        active_racket_brand = (
            racket_brand if racket_brand not in ('', 'all') else (catalog_brand or 'all')
        )

        def _racket_tab(label, *, brand, weight, head, pattern, keep_lock, active):
            return {
                'label': label,
                'href': racket_catalog_href(
                    site_locale=site_loc,
                    brand_name=brand,
                    weight=weight,
                    head=head,
                    pattern=pattern,
                    catalog_brand=catalog_brand,
                    keep_catalog_brand=keep_lock,
                ),
                'is_active': active,
            }

        racket_brand_tabs.append(
            _racket_tab(
                'All brands',
                brand='all',
                weight=racket_weight,
                head=racket_head,
                pattern=racket_pattern,
                keep_lock=False,
                active=active_racket_brand == 'all',
            )
        )
        for b in racket_brands:
            racket_brand_tabs.append(
                _racket_tab(
                    b,
                    brand=b,
                    weight=racket_weight,
                    head=racket_head,
                    pattern=racket_pattern,
                    keep_lock=False,
                    active=active_racket_brand == b,
                )
            )
        for value, label in (
            ('all', 'All weight'),
            ('lt280', '<280'),
            ('280_299', '280-299'),
            ('300', '300'),
            ('ge301', '301+'),
        ):
            racket_weight_tabs.append(
                _racket_tab(
                    label,
                    brand=racket_brand,
                    weight=value,
                    head=racket_head,
                    pattern=racket_pattern,
                    keep_lock=True,
                    active=racket_weight == value,
                )
            )
        for value, label in (
            ('all', 'All head'),
            ('lt100', '<100'),
            ('100', '100'),
            ('ge101', '101+'),
        ):
            racket_head_tabs.append(
                _racket_tab(
                    label,
                    brand=racket_brand,
                    weight=racket_weight,
                    head=value,
                    pattern=racket_pattern,
                    keep_lock=True,
                    active=racket_head == value,
                )
            )
        racket_pattern_tabs.append(
            _racket_tab(
                'All patterns',
                brand=racket_brand,
                weight=racket_weight,
                head=racket_head,
                pattern='all',
                keep_lock=True,
                active=racket_pattern == 'all',
            )
        )
        for sp in racket_patterns:
            racket_pattern_tabs.append(
                _racket_tab(
                    sp,
                    brand=racket_brand,
                    weight=racket_weight,
                    head=racket_head,
                    pattern=sp,
                    keep_lock=True,
                    active=racket_pattern == sp,
                )
            )

    return {
        'browse_mode': browse_mode,
        'product_count': product_count,
        'categories': categories,
        'type_tabs': type_tabs,
        'products': products,
        'active_tab': active_tab,
        'active_type_code': type_code,
        'active_type_slug': active_type_slug,
        'show_shoe_filters': show_shoe_filters,
        'gender_active': gender_filter,
        'surface_active': surface_filter,
        'shoe_brands': shoe_brands if show_shoe_filters else [],
        'shoe_brand_active': shoe_brand,
        'show_racket_filters': show_racket_filters,
        'racket_brands': racket_brands,
        'racket_brand_active': racket_brand,
        'racket_weight_active': racket_weight,
        'racket_head_active': racket_head,
        'racket_patterns': racket_patterns,
        'racket_pattern_active': racket_pattern,
        'catalog_brand': catalog_brand,
        'cbrand_qs': f'&cbrand={quote(catalog_brand)}' if catalog_brand else '',
        'stock_brand_chips': stock_brand_chips,
        'stock_brand_all_href': stock_brand_all_href,
        'shoe_size': shoe_size,
        'shoe_size_chips': shoe_size_chips,
        'shoe_size_all_href': shoe_size_all_href,
        'storefront_collections': storefront_collections,
        'seo_canonical_url': seo_canonical_url,
        'seo_robots': seo_robots,
        'item_list_json': item_list_json,
        'schema_org_json': schema_org_json,
        'racket_brand_tabs': racket_brand_tabs,
        'racket_weight_tabs': racket_weight_tabs,
        'racket_head_tabs': racket_head_tabs,
        'racket_pattern_tabs': racket_pattern_tabs,
        'brand_schema_json': brand_schema_json,
        'seo_brand_lead': seo_brand_lead,
        'brand_nav_slug': brand_nav_slug,
        'slug_for_type': slug_for_type,
        'shoe_surface_tabs': shoe_surface_tabs,
        'shoe_brand_tabs': shoe_brand_tabs,
        **seo_texts,
    }


def product_search(request):
    q = (request.GET.get('q') or '').strip()
    channel = _parse_listing_channel_param((request.GET.get('channel') or '').strip())

    products = Product.objects.filter(is_active=True).select_related(
        *_PRODUCT_SUBCLASS_SELECT,
        'category',
    )
    if q:
        products = products.filter(
            Q(name__icontains=q)
            | Q(brand__icontains=q)
            | Q(short_description__icontains=q)
            | Q(description__icontains=q)
            | Q(sku__icontains=q)
            | Q(shoe__color__icontains=q)
        ).distinct()
    else:
        products = products.none()

    if channel == ProductListingChannel.STOCK:
        products = filter_products_by_listing_channel(
            products, ProductListingChannel.STOCK
        )
    elif channel == ProductListingChannel.PREORDER:
        products = filter_products_by_listing_channel(
            products, ProductListingChannel.PREORDER
        )

    # Stock + preorder annotations for tiles (shelf vs preorder vitrine).
    products = annotate_preorder_listing_quantity(products)
    products = annotate_stock_listing_quantity(products)
    if channel == ProductListingChannel.STOCK:
        products = products.filter(
            Q(stock_listing_qty__gt=0) | Q(in_stock=True)
        )

    products = order_products_by_effective_price(products)
    if channel == ProductListingChannel.STOCK:
        products = annotate_stock_shelf_priority(products)
        products = products.order_by(
            '-_shelf_first', '-in_stock', '-sort_price', 'id'
        )
        tile_mode = 'stock'
        search_channel = 'stock'
    elif channel == ProductListingChannel.PREORDER:
        tile_mode = 'preorder'
        search_channel = 'preorder'
    else:
        tile_mode = 'stock'
        search_channel = ''
    products = list(products)
    flag_new_in_stock(products)

    response = render(
        request,
        'shop/search_results.html',
        {
            'q': q,
            'products': products,
            'search_channel': search_channel,
            'tile_browse_mode': tile_mode,
        },
    )
    response['X-Robots-Tag'] = 'noindex, follow'
    return response


def collection_detail(request, slug):
    collection = get_object_or_404(
        ProductCollection.objects.prefetch_related('products', 'groups', 'groups__products'),
        slug=slug,
        is_archived=False,
    )
    active_groups = list(
        collection.groups.all().order_by('sort_order', 'id')[:5]
    )
    group_sections = []
    union_ids = set()
    for grp in active_groups:
        grp_products = (
            Product.objects.filter(
                pk__in=grp.products.values('pk'),
                is_active=True,
            ).select_related(*_PRODUCT_SUBCLASS_SELECT, 'category')
        )
        grp_products = order_products_by_effective_price(
            annotate_stock_listing_quantity(grp_products).filter(
                Q(stock_listing_qty__gt=0) | Q(in_stock=True)
            )
        )
        grp_products = annotate_stock_shelf_priority(grp_products)
        grp_products = grp_products.order_by(
            '-_shelf_first', '-in_stock', '-sort_price', 'id'
        )
        grp_ids = list(grp_products.values_list('pk', flat=True))
        union_ids.update(grp_ids)
        group_sections.append(
            {
                'group': grp,
                'products': list(grp_products),
                'product_count': len(grp_ids),
            }
        )

    all_products = (
        Product.objects.filter(pk__in=union_ids, is_active=True)
        .select_related(*_PRODUCT_SUBCLASS_SELECT, 'category')
    )
    all_products = order_products_by_effective_price(
        annotate_stock_listing_quantity(all_products).filter(
            Q(stock_listing_qty__gt=0) | Q(in_stock=True)
        )
    )
    all_products = annotate_stock_shelf_priority(all_products)
    all_products = list(
        all_products.order_by('-_shelf_first', '-in_stock', '-sort_price', 'id')
    )
    if not group_sections and collection.products.exists():
        fallback = (
            Product.objects.filter(pk__in=collection.products.values('pk'), is_active=True)
            .select_related(*_PRODUCT_SUBCLASS_SELECT, 'category')
        )
        fallback = order_products_by_effective_price(
            annotate_stock_listing_quantity(fallback).filter(
                Q(stock_listing_qty__gt=0) | Q(in_stock=True)
            )
        )
        fallback = annotate_stock_shelf_priority(fallback)
        fallback = list(
            fallback.order_by('-_shelf_first', '-in_stock', '-sort_price', 'id')
        )
        group_sections.append(
            {
                'group': None,
                'products': fallback,
                'product_count': len(fallback),
            }
        )
        all_products = fallback
    flag_new_in_stock(
        chain(all_products, *(section['products'] for section in group_sections))
    )

    product_count = len(all_products)
    from .seo_catalog import absolute_public_shop_url, catalog_item_list_json_ld

    loc = getattr(request, 'site_locale', None)
    collection_path = shop_reverse('shop:collection_detail', site_locale=loc, slug=collection.slug)
    seo_canonical_url = absolute_public_shop_url(request, collection_path)
    description = _clip_public_text(
        (collection.description or '').strip()
        or f'{collection.title} at the Tenrivals tennis shop in Tbilisi.'
    )
    title = f'{collection.title} | Tennis Rivals'
    if len(title) > 60:
        title = _clip_public_text(collection.title, 60)
    return render(
        request,
        'shop/collection_detail.html',
        {
            'collection': collection,
            'group_sections': group_sections,
            'all_products': all_products,
            'product_count': product_count,
            'browse_mode': 'stock',
            'seo_page_title': title,
            'seo_meta_description': description,
            'seo_canonical_url': seo_canonical_url,
            'item_list_json': json.dumps(
                catalog_item_list_json_ld(request, all_products, seo_canonical_url)
            ) if all_products else '',
        },
    )


def _matched_stock_brand(raw: str) -> str | None:
    """Exact Product.brand for a slug or name, including featured brands with no stock yet."""
    from .seo_catalog import match_brand_from_slug

    cleaned = (raw or '').strip()
    if not cleaned:
        return None
    names = distinct_brand_names(stock_catalog_storefront_queryset())
    featured = [row['stock_brand'] for row in FEATURED_STOCK_BRANDS]
    matched = match_brand_from_slug(cleaned, names) or match_brand_from_slug(cleaned, featured)
    if matched:
        return matched
    want = cleaned.casefold()
    for name in [*names, *featured]:
        if name.casefold() == want:
            return name
    return None


def brand_catalog(request, brand_slug):
    """SEO catalog of one brand: unique URL, title, and in-stock product grid."""
    from .seo_catalog import brand_to_slug

    matched = _matched_stock_brand(brand_slug)
    if not matched:
        raise Http404
    canon = brand_to_slug(matched)
    site_loc = getattr(request, 'site_locale', None)
    if brand_slug != canon or request.GET.get('cbrand'):
        query = request.GET.copy()
        query.pop('cbrand', None)
        url = shop_reverse('shop:brand_catalog', brand_slug=canon, site_locale=site_loc)
        encoded = query.urlencode()
        if encoded:
            url = f'{url}?{encoded}'
        return redirect(url, permanent=True)
    cleaned = _catalog_clean_redirect(
        request,
        locked_brand_name=matched,
    )
    if cleaned:
        return cleaned
    return render(
        request,
        'shop/catalog_browse.html',
        _catalog_browse_context(
            request,
            'stock',
            locked_catalog_brand=matched,
            brand_catalog_slug=canon,
        ),
    )


def _catalog_clean_redirect(
    request,
    *,
    path_type_slug=None,
    path_brand_slug=None,
    path_surface_slug=None,
    locked_brand_name=None,
):
    """Permanent redirect to the same catalog without default or path-duplicate params."""
    if request.method != 'GET':
        return None
    from .seo_catalog import brand_to_slug, clean_catalog_target

    resolved = None
    if not path_brand_slug:
        candidates = []
        brand_q = (request.GET.get('brand') or '').strip()
        shoe_q = (request.GET.get('sbrand') or '').strip()
        cbrand_q = (request.GET.get('cbrand') or '').strip()
        if brand_q and brand_q != 'all':
            candidates.append(brand_q)
        if shoe_q and shoe_q != 'all':
            candidates.append(shoe_q)
        if locked_brand_name:
            candidates.append(locked_brand_name)
        if cbrand_q:
            candidates.append(cbrand_q)
        for raw in candidates:
            matched = _matched_stock_brand(raw)
            if matched:
                resolved = brand_to_slug(matched)
                break
    target = clean_catalog_target(
        request_path=request.path,
        query=request.GET,
        site_locale=getattr(request, 'site_locale', None),
        path_type_slug=path_type_slug,
        path_brand_slug=path_brand_slug,
        path_surface_slug=path_surface_slug,
        locked_brand_name=locked_brand_name,
        resolved_brand_slug=resolved,
    )
    if not target or target == request.get_full_path():
        return None
    return redirect(target, permanent=True)


def stock(request, type_slug=None, brand_slug=None, surface_slug=None):
    cleaned = _catalog_clean_redirect(
        request,
        path_type_slug=type_slug,
        path_brand_slug=brand_slug,
        path_surface_slug=surface_slug,
    )
    if cleaned:
        return cleaned
    if not type_slug and not brand_slug and not surface_slug:
        cbrand = (request.GET.get('cbrand') or '').strip()
        if cbrand and set(request.GET.keys()) <= {'cbrand'}:
            from .seo_catalog import brand_to_slug

            matched = _matched_stock_brand(cbrand)
            if matched:
                return redirect(
                    shop_reverse(
                        'shop:brand_catalog',
                        brand_slug=brand_to_slug(matched),
                        site_locale=getattr(request, 'site_locale', None),
                    ),
                    permanent=True,
                )
    return render(
        request,
        'shop/catalog_browse.html',
        _catalog_browse_context(
            request,
            'stock',
            path_type_slug=type_slug,
            path_brand_slug=brand_slug,
            path_surface_slug=surface_slug,
        ),
    )


def redirect_preorder_path_to_stock(request):
    """Preorder catalog URLs are retired (301 to in-stock catalog, same filters)."""
    path = request.path
    if '/preorder' in path:
        new_path = path.replace('/preorder', '/stock', 1)
    else:
        new_path = shop_reverse('shop:stock', site_locale=getattr(request, 'site_locale', None))
    if request.GET:
        q = request.GET.urlencode()
        sep = '?' if '?' not in new_path else '&'
        new_path = f'{new_path}{sep}{q}'
    return redirect(new_path, permanent=True)


def preorder(request, type_slug=None, brand_slug=None, surface_slug=None):
    return redirect_preorder_path_to_stock(request)


def _order_for_me_initial_contact(request):
    if request.user.is_authenticated:
        return {
            'first_name': (request.user.first_name or '').strip(),
            'last_name': (request.user.last_name or '').strip(),
            'email': (request.user.email or '').strip(),
            'phone': (getattr(request.user, 'mobile', '') or '').strip(),
            'telegram': (getattr(request.user, 'telegram', '') or '').strip(),
            'contact_method': 'EMAIL',
            'general_comment': '',
            'agree_terms': False,
        }
    return {
        'first_name': '',
        'last_name': '',
        'email': '',
        'phone': '',
        'telegram': '',
        'contact_method': 'EMAIL',
        'general_comment': '',
        'agree_terms': False,
    }


def _order_for_me_items_from_post(request):
    items = []
    for idx in range(1, 7):
        url = (request.POST.get(f'item_url_{idx}') or '').strip()
        comment = (request.POST.get(f'item_comment_{idx}') or '').strip()
        if not url:
            continue
        items.append({'item_url': url, 'item_comment': comment, 'sort_order': idx})
    return items


def _send_order_for_me_staff_email(request, order: OrderForMe):
    website = (getattr(settings, 'WEBSITE_URL', '') or '').rstrip('/')
    staff_path = reverse('administration:staff_order_for_me_list')
    if website:
        staff_url = f'{website}{staff_path}'
    else:
        staff_url = request.build_absolute_uri(staff_path)
    lines = [
        f'Order: {order.order_number}',
        f'Status: {order.get_status_display()}',
        f'Customer: {order.first_name} {order.last_name}',
        f'Email: {order.email}',
        f'Phone: {order.phone}',
        f'Telegram: {order.telegram or "—"}',
        f'Contact method: {order.get_contact_method_display()}',
        f'General comment: {order.general_comment or "—"}',
        '',
        'Items:',
    ]
    for item in order.items.all():
        lines.append(f'- {item.item_url}')
        lines.append(f'  Comment: {item.item_comment or "—"}')
    lines.extend(['', f'Staff list: {staff_url}'])
    send_mail(
        subject='NEW Order For Me form submitted',
        message='\n'.join(lines),
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None) or 'no-reply@tenrivals.com',
        recipient_list=_ORDER_FOR_ME_EMAILS,
        fail_silently=True,
    )


def order_for_me_landing(request):
    """Public explanation of Order for Me. Guests get 200 here; the form is a separate URL."""
    loc = getattr(request, 'site_locale', None)
    page_path = shop_reverse('shop:order_for_me', site_locale=loc)
    form_path = shop_reverse('shop:order_for_me_request', site_locale=loc)
    if request.user.is_authenticated:
        quote_url = form_path
        quote_label = 'Get a quote'
    else:
        quote_url = f"{reverse('account_login')}?{urlencode({'next': form_path})}"
        quote_label = 'Sign in to get a quote'
    from .seo_catalog import site_organization_json_ld

    title = 'Order for Me | Tenrivals'
    description = (
        'Send product links from Europe, the USA, or China. '
        'Tenrivals quotes the order in Tbilisi, and you pay on delivery.'
    )
    return render(
        request,
        'shop/order_for_me_landing.html',
        {
            'seo_page_title': title,
            'seo_meta_description': description,
            'seo_canonical_url': absolute_public_shop_url(request, page_path),
            'quote_url': quote_url,
            'quote_label': quote_label,
            'schema_org_json': json.dumps(site_organization_json_ld(request)),
        },
    )


def order_for_me_create(request):
    """Login-only quote form. Guests are sent to sign in and return here."""
    if not request.user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        response = redirect_to_login(request.get_full_path())
        response['X-Robots-Tag'] = 'noindex, nofollow'
        return response
    contact = _order_for_me_initial_contact(request)
    items = [{'item_url': '', 'item_comment': ''}]
    max_items = 6
    success_modal = request.GET.get('submitted') == '1'

    if request.method == 'POST':
        contact = {
            'first_name': (request.POST.get('first_name') or '').strip(),
            'last_name': (request.POST.get('last_name') or '').strip(),
            'email': (request.POST.get('email') or '').strip(),
            'phone': (request.POST.get('phone') or '').strip(),
            'telegram': (request.POST.get('telegram') or '').strip(),
            'contact_method': (request.POST.get('contact_method') or 'EMAIL').strip().upper(),
            'general_comment': (request.POST.get('general_comment') or '').strip(),
            'agree_terms': request.POST.get('agree_terms') == '1',
        }
        items = _order_for_me_items_from_post(request)
        if not items:
            items = [{'item_url': '', 'item_comment': ''}]

        errors = []
        if not contact['first_name'] or not contact['last_name']:
            errors.append('First and last name are required.')
        if not contact['email'] or '@' not in contact['email']:
            errors.append('Valid email is required.')
        if not contact['phone']:
            errors.append('Phone is required.')
        if contact['contact_method'] not in {'EMAIL', 'WHATSAPP', 'TELEGRAM'}:
            errors.append('Select a valid contact method.')
        if not contact['agree_terms']:
            errors.append('You need to agree to Terms and Privacy Policy.')
        if len(items) > max_items:
            errors.append('You can submit up to 6 item links.')
        for item in items:
            if not (item['item_url'].startswith('http://') or item['item_url'].startswith('https://')):
                errors.append(f'Please provide a valid URL: {item["item_url"]}')
                break

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            with transaction.atomic():
                customer, _ = Customer.objects.get_or_create(
                    user=request.user,
                    defaults={
                        'first_name': contact['first_name'],
                        'last_name': contact['last_name'],
                        'phone': contact['phone'],
                        'email': contact['email'],
                        'tg_account': contact['telegram'],
                    },
                )
                customer.first_name = contact['first_name']
                customer.last_name = contact['last_name']
                customer.phone = contact['phone']
                customer.email = contact['email']
                customer.tg_account = contact['telegram']
                customer.save(
                    update_fields=[
                        'first_name',
                        'last_name',
                        'phone',
                        'email',
                        'tg_account',
                        'updated_at',
                    ]
                )
                from .attribution import apply_acquisition_source_to_customer

                apply_acquisition_source_to_customer(
                    customer, request, only_if_empty=True
                )

                order = OrderForMe.objects.create(
                    order_number=allocate_order_for_me_number(timezone.localdate().year),
                    customer=customer,
                    first_name=contact['first_name'],
                    last_name=contact['last_name'],
                    email=contact['email'],
                    phone=contact['phone'],
                    telegram=contact['telegram'],
                    contact_method=contact['contact_method'],
                    general_comment=contact['general_comment'],
                    status=OrderForMe.Status.SUBMITTED,
                )
                OrderForMeItem.objects.bulk_create(
                    [
                        OrderForMeItem(
                            order=order,
                            sort_order=item['sort_order'],
                            item_url=item['item_url'],
                            item_comment=item['item_comment'],
                        )
                        for item in items
                    ]
                )
            order = OrderForMe.objects.prefetch_related('items').get(pk=order.pk)
            _send_order_for_me_staff_email(request, order)
            return redirect(f'{shop_reverse("shop:order_for_me_request", site_locale=request.site_locale)}?' + urlencode({'submitted': '1'}))

    response = render(
        request,
        'shop/order_for_me.html',
        {
            'contact': contact,
            'items': items,
            'max_items': max_items,
            'success_modal': success_modal,
        },
    )
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def blog_index(request):
    posts = BlogPost.objects.filter(is_published=True).order_by('-published_at', '-id')
    loc = getattr(request, 'site_locale', None)
    blog_path = shop_reverse('shop:blog_index', site_locale=loc)
    return render(
        request,
        'shop/blog_index.html',
        {
            'blog_posts': posts,
            'seo_page_title': 'Tennis Blog | Tenrivals',
            'seo_meta_description': (
                'Guides and gear notes from the Tenrivals tennis shop in Tbilisi.'
            ),
            'seo_canonical_url': absolute_public_shop_url(request, blog_path),
        },
    )


def blog_post(request, slug):
    post = get_object_or_404(
        BlogPost,
        slug=slug,
        is_published=True,
    )
    product_slots = [
        post.featured_product_1_id,
        post.featured_product_2_id,
        post.featured_product_3_id,
        post.featured_product_4_id,
        post.featured_product_5_id,
    ]
    slot_ids = [pid for pid in product_slots if pid]
    products_by_id = {
        p.id: p
        for p in Product.objects.filter(id__in=slot_ids, is_active=True).select_related(
            *_PRODUCT_SUBCLASS_SELECT,
            'category',
        )
    }
    featured_products = [products_by_id[pid] for pid in slot_ids if pid in products_by_id]

    def _p(text: str) -> str:
        return (text or '').strip()

    def _add_paragraph(sections, text: str):
        t = _p(text)
        if t:
            sections.append({'type': 'paragraph', 'text': t})

    article_sections = []
    # Order: text 1 → optional inline img 1 → quote → text 2 → img 2 → CTA middle → text 3 → img 3 → products → text 4 → CTA end
    _add_paragraph(article_sections, post.body_block_1)
    if post.article_image_1:
        article_sections.append({"type": "figure", "image": post.article_image_1})

    if _p(post.quote_text):
        article_sections.append(
            {
                'type': 'quote',
                'text': post.quote_text.strip(),
                'author': _p(post.quote_author),
            }
        )

    _add_paragraph(article_sections, post.body_block_2)
    if post.article_image_2:
        article_sections.append({"type": "figure", "image": post.article_image_2})

    if _p(post.cta_mid_button_label) and _p(post.cta_mid_button_url):
        article_sections.append(
            {
                'type': 'cta',
                'text': _p(post.cta_mid_text),
                'label': post.cta_mid_button_label.strip(),
                'url': post.cta_mid_button_url.strip(),
            }
        )

    _add_paragraph(article_sections, post.body_block_3)
    if post.article_image_3:
        article_sections.append({"type": "figure", "image": post.article_image_3})

    if featured_products:
        article_sections.append({'type': 'products', 'products': featured_products})

    _add_paragraph(article_sections, post.body_block_4)

    if _p(post.cta_end_button_label) and _p(post.cta_end_button_url):
        article_sections.append(
            {
                'type': 'cta',
                'text': _p(post.cta_end_text),
                'label': post.cta_end_button_label.strip(),
                'url': post.cta_end_button_url.strip(),
            }
        )

    if not article_sections and _p(post.body):
        article_sections.append({'type': 'paragraph', 'text': post.body.strip()})

    loc = getattr(request, 'site_locale', None)
    post_path = shop_reverse('shop:blog_post', site_locale=loc, slug=post.slug)
    seo_canonical_url = absolute_public_shop_url(request, post_path)
    blog_og_image_url = (
        request.build_absolute_uri(post.hero_image.url) if post.hero_image else ''
    )
    seo_og_description = _clip_public_text(
        (post.lead or '').strip()
        or 'Tennis gear guides from Tenrivals in Tbilisi, Georgia.'
    )
    published = post.published_at
    published_iso = published.date().isoformat() if published else ''
    modified_iso = ''
    if published and post.updated_at and post.updated_at.date() > published.date():
        modified_iso = post.updated_at.date().isoformat()
    from .seo_catalog import article_json_ld, site_organization_json_ld

    schema_bits = [site_organization_json_ld(request)]
    if published_iso:
        schema_bits.append(
            article_json_ld(
                request,
                headline=post.title,
                description=seo_og_description,
                url=seo_canonical_url,
                date_published=published_iso,
                date_modified=modified_iso or None,
                schema_type='BlogPosting',
            )
        )

    return render(
        request,
        'shop/blog_post.html',
        {
            'post': post,
            'article_sections': article_sections,
            'seo_canonical_url': seo_canonical_url,
            'seo_og_title': _clip_public_text(f'{post.title} | Tenrivals', limit=60),
            'seo_og_description': seo_og_description,
            'seo_meta_description': seo_og_description,
            'seo_date_published': published_iso,
            'seo_date_modified': modified_iso,
            'blog_og_image_url': blog_og_image_url,
            'schema_org_json': json.dumps(schema_bits),
        },
    )


def _clip_public_text(text: str, limit: int = 155) -> str:
    from .seo_catalog import _clip_meta

    return _clip_meta(text, limit)


_SHOP_STATIC_PAGE_TEMPLATES = {
    'delivery': 'shop/info/delivery.html',
    'payment': 'shop/info/payment.html',
    'returns': 'shop/info/returns.html',
    'size_guide': 'shop/info/size_guide.html',
    'contacts': 'shop/info/contacts.html',
    'terms': 'shop/legal/terms.html',
    'privacy': 'shop/legal/privacy.html',
    'dmca': 'shop/legal/dmca.html',
    'company': 'shop/legal/company.html',
    'accessibility': 'shop/legal/accessibility.html',
    'cookies': 'shop/legal/cookies.html',
    'sitemap': 'shop/legal/sitemap.html',
}


_INFO_PAGE_SEO = {
    'delivery': (
        'Delivery in Tbilisi | Tenrivals',
        'Tbilisi delivery is free from 30 GEL and 10 GEL below that. Tenrivals ships tennis gear across Georgia.',
    ),
    'payment': (
        'Payment and Delivery | Tenrivals',
        'Pay on delivery by card or cash in GEL. Tbilisi delivery is free from 30 GEL at Tenrivals.',
    ),
    'returns': (
        'Returns | Tenrivals',
        'How returns work for tennis gear bought from Tenrivals in Tbilisi, Georgia.',
    ),
    'size_guide': (
        'Tennis Size Guide | Tenrivals',
        'Racket grip sizes and shoe conversions for players buying tennis gear in Tbilisi.',
    ),
    'contacts': (
        'Contact Tenrivals | Tbilisi',
        'Email, phone, and messaging contacts for the Tenrivals tennis shop in Tbilisi.',
    ),
    'terms': (
        'Terms of Sale | Tenrivals',
        'Terms of sale for the Tenrivals tennis shop in Tbilisi, Georgia.',
    ),
    'privacy': (
        'Privacy Policy | Tenrivals',
        'How Tenrivals handles personal data for orders, accounts, and shop messages.',
    ),
    'dmca': (
        'Copyright Notice | Tenrivals',
        'How to send Tenrivals a copyright notice about the tennis shop website.',
    ),
    'company': (
        'Company Details | Tenrivals',
        'Legal entity, identification code, and contacts for the Tenrivals tennis shop.',
    ),
    'accessibility': (
        'Accessibility | Tenrivals',
        'How to reach Tenrivals if a page of the tennis shop is hard to use.',
    ),
    'cookies': (
        'Cookie Policy | Tenrivals',
        'Cookies used by the Tenrivals tennis shop and how to control them.',
    ),
    'sitemap': (
        'Sitemap | Tenrivals',
        'Public pages of the Tenrivals tennis shop in Tbilisi: catalog, guides, and policies.',
    ),
}


def shop_info_page(request, page_key: str):
    template = _SHOP_STATIC_PAGE_TEMPLATES.get(page_key)
    if template is None:
        raise Http404('Page not found')
    context: dict = {}
    seo = _INFO_PAGE_SEO.get(page_key)
    if seo:
        context['seo_page_title'] = seo[0]
        context['seo_meta_description'] = seo[1]
    from .seo_catalog import absolute_public_shop_url, site_organization_json_ld
    from .site_locale import shop_reverse

    page_name = {
        'delivery': 'shop:info_delivery',
        'payment': 'shop:info_payment',
        'returns': 'shop:info_returns',
        'size_guide': 'shop:info_size_guide',
        'contacts': 'shop:info_contacts',
        'terms': 'shop:legal_terms',
        'privacy': 'shop:legal_privacy',
        'dmca': 'shop:legal_dmca',
        'company': 'shop:legal_company',
        'accessibility': 'shop:legal_accessibility',
        'cookies': 'shop:legal_cookies',
        'sitemap': 'shop:legal_sitemap',
    }.get(page_key)
    if page_name:
        context['seo_canonical_url'] = absolute_public_shop_url(
            request,
            shop_reverse(page_name, site_locale=getattr(request, 'site_locale', None)),
        )
    if page_key == 'payment':
        context['schema_org_json'] = json.dumps(site_organization_json_ld(request))
    if page_key == 'size_guide':
        from .seo_catalog import article_json_ld

        context['seo_date_published'] = '2026-04-08'
        context['seo_date_modified'] = '2026-12-02'
        context['schema_org_json'] = json.dumps(
            [
                site_organization_json_ld(request),
                article_json_ld(
                    request,
                    headline='Tennis size guide',
                    description=context['seo_meta_description'],
                    url=context['seo_canonical_url'],
                    date_published=context['seo_date_published'],
                    date_modified=context['seo_date_modified'],
                ),
            ]
        )
    if page_key == 'sitemap':
        try:
            from .models import ProductCollection

            context['sitemap_collections'] = list(
                ProductCollection.objects.filter(is_archived=False).order_by(
                    'title', 'id'
                )
            )
        except DatabaseError:
            context['sitemap_collections'] = []
    return render(request, template, context)


def robots_txt(request):
    """Crawl hints for bots; Sitemap URL uses WEBSITE_URL when set (canonical host)."""
    from django.urls import reverse

    lines = [
        'User-agent: *',
        '',
        '# Admin & internal apps',
        'Disallow: /admin/',
        'Disallow: /administration/',
        'Disallow: /api/staff/',
        'Disallow: /league/',
        'Disallow: /__debug__/',
        '',
        '# Language switcher (session side-effect; no SEO value)',
        'Disallow: /shop/set-lang/',
        '',
        '# Staff / editor flows',
        'Disallow: /shop/add',
        'Disallow: /shop/edit',
        '',
        '# Closed previews: React home (login only) and company story (noindex)',
        'Disallow: /ge_en/shop/pilot/',
        'Disallow: /ge_ru/shop/pilot/',
        'Disallow: /ge_ka/shop/pilot/',
        'Disallow: /*/shop/pilot/',
        '',
        '# Account & auth (no SEO value)',
        'Disallow: /persons/my_account/',
        'Disallow: /persons/delete/',
        'Disallow: /persons/email/',
        'Disallow: /persons/telegram/',
        'Disallow: /persons/verify-telegram/',
        'Disallow: /persons/resend-verification-code/',
        'Disallow: /persons/staff/',
        'Disallow: /persons/superuser/',
        'Disallow: /persons/accounts/',
        'Disallow: /accounts/',
        '',
        f'Sitemap: {absolute_public_shop_url(request, reverse("sitemap_xml"))}',
        '',
        '# Meta crawlers: do not fan-out filter combinations / locale switches',
        'User-agent: meta-webindexer',
        'Disallow: /shop/set-lang/',
        'Crawl-delay: 10',
        '',
        'User-agent: meta-externalagent',
        'Disallow: /shop/set-lang/',
        'Crawl-delay: 10',
        '',
        'User-agent: FacebookBot',
        'Disallow: /shop/set-lang/',
        'Crawl-delay: 10',
        '',
    ]
    return HttpResponse('\n'.join(lines), content_type='text/plain; charset=utf-8')


def _save_product_barcodes(product, form, post) -> str | None:
    pairs = pairs_from_post(post, form.size_inventory_rows)
    error = validate_barcode_pairs(pairs, product.pk if getattr(product, 'pk', None) else None)
    if error:
        return error
    return None


def _write_product_barcodes(product, form, post) -> None:
    write_barcode_pairs(product, pairs_from_post(post, list(form.size_inventory_rows)))


def _product_create_pick_type_qs(return_next: str, channel_raw: str) -> str:
    parts = []
    if return_next:
        parts.append(f'next={quote(return_next)}')
    if channel_raw:
        parts.append(f'channel={quote(channel_raw)}')
    return '&'.join(parts)


@staff_member_required
def product_create(request):
    """Create flow: GET /add → pick product type; GET /add?type=X → type-specific ModelForm."""
    return_next = request.GET.get('next', '')
    channel_raw = request.GET.get('channel', '')
    edit_channel = _parse_listing_channel_param(channel_raw)
    type_code = request.GET.get('type')
    pick_type_qs = _product_create_pick_type_qs(return_next, channel_raw)
    form_back_url = _safe_internal_redirect(request, return_next) or shop_reverse(
        'shop:stock', site_locale=getattr(request, 'site_locale', None)
    )

    if request.method == 'GET' and not type_code:
        return render(
            request,
            'shop/product_create_pick_type.html',
            {
                'return_next': return_next,
                'channel_raw': channel_raw,
                'pick_type_qs': pick_type_qs,
                'product_types': ProductType.choices,
                'form_back_url': form_back_url,
            },
        )

    type_labels = dict(ProductType.choices)
    if request.method == 'GET' and type_code not in type_labels:
        base = shop_reverse('shop:product_create', site_locale=getattr(request, 'site_locale', None))
        if pick_type_qs:
            return redirect(f'{base}?{pick_type_qs}')
        return redirect(base)

    if request.method == 'POST':
        FormClass = _form_class_for_product_type(request.POST.get('type'))
        form = FormClass(request.POST, request.FILES)
        if form.is_valid():
            barcode_error = _save_product_barcodes(form.instance, form, request.POST)
            if barcode_error:
                messages.error(request, barcode_error)
            else:
                from .responsive_images import (
                    prepare_product_image_uploads,
                    schedule_saved_images,
                    PRODUCT_IMAGE_FIELDS,
                )

                prepare_product_image_uploads(form.instance)
                obj = form.save()
                schedule_saved_images(obj, PRODUCT_IMAGE_FIELDS)
                _write_product_barcodes(obj, form, request.POST)
                _save_listing_from_form(obj, form)
                return _redirect_after_product_form_save(request, obj, form)
    else:
        FormClass = _form_class_for_product_type(type_code)
        form = FormClass(
            initial={'type': type_code},
            default_listing_channel=(
                edit_channel or ProductListingChannel.PREORDER
            ),
            listing_quantity=0,
        )

    display_type = (
        request.POST.get('type') if request.method == 'POST' else type_code
    )

    return render(
        request,
        'shop/product_form.html',
        {
            'form': form,
            'is_edit': False,
            'return_next': return_next,
            'pick_type_qs': pick_type_qs,
            'product_type_label': type_labels.get(display_type, display_type or ''),
            'form_back_url': form_back_url,
            'ai_fill_url': shop_reverse(
                'shop:product_ai_fill',
                site_locale=getattr(request, 'site_locale', None),
            ),
            'simple_barcode': attach_barcode_inputs(
                form,
                None,
                request.POST if request.method == 'POST' else None,
            ),
        },
    )


@staff_member_required
def product_edit(request, pk):
    base = get_object_or_404(Product, pk=pk)
    instance, FormClass = _edit_instance_and_form(base)

    edit_channel = _parse_listing_channel_param(request.GET.get('channel'))
    return_next = request.GET.get('next', '')
    list_ch, list_qty = _edit_listing_channel_and_qty(base, edit_channel)

    if request.method == 'POST':
        if request.POST.get('_delete') == '1':
            for field in ('image_1', 'image_2', 'image_3', 'image_4', 'image_5'):
                f = getattr(base, field, None)
                if f and getattr(f, 'name', None):
                    try:
                        f.delete(save=False)
                    except Exception:
                        pass
            base.delete()
            return redirect(shop_reverse('shop:stock', site_locale=request.site_locale))
        form = FormClass(request.POST, request.FILES, instance=instance)
        if form.is_valid():
            barcode_error = _save_product_barcodes(form.instance, form, request.POST)
            if barcode_error:
                messages.error(request, barcode_error)
            else:
                from .responsive_images import (
                    prepare_product_image_uploads,
                    schedule_saved_images,
                    PRODUCT_IMAGE_FIELDS,
                )

                prepare_product_image_uploads(form.instance)
                obj = form.save()
                schedule_saved_images(obj, PRODUCT_IMAGE_FIELDS)
                _write_product_barcodes(obj, form, request.POST)
                _save_listing_from_form(obj, form)
                return _redirect_after_product_form_save(request, obj, form)
    else:
        form = FormClass(
            instance=instance,
            default_listing_channel=list_ch,
            listing_quantity=list_qty,
        )

    return render(
        request,
        'shop/product_form.html',
        {
            'form': form,
            'is_edit': True,
            'object': instance,
            'return_next': return_next,
            'edit_channel': request.GET.get('channel', ''),
            'form_back_url': _safe_internal_redirect(request, return_next)
            or shop_reverse(
                'shop:stock',
                site_locale=getattr(request, 'site_locale', None),
            ),
            'ai_fill_url': shop_reverse(
                'shop:product_ai_fill',
                site_locale=getattr(request, 'site_locale', None),
            ),
            'simple_barcode': attach_barcode_inputs(
                form,
                instance,
                request.POST if request.method == 'POST' else None,
            ),
        },
    )


@staff_member_required
def product_ai_fill(request):
    """Staff AJAX: draft listing fields from a retailer URL (no save)."""
    from .ai_listing import ListingFillError, get_listing_fill_job, start_listing_fill_job

    if request.method == 'GET':
        job = get_listing_fill_job(request.GET.get('job_id') or '')
        if job is None:
            return JsonResponse(
                {'ok': False, 'status': 'error', 'error': 'Job not found or expired.'},
                status=404,
            )
        return JsonResponse(job)

    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Method not allowed.'}, status=405)

    url = (request.POST.get('url') or '').strip()
    product_type = (request.POST.get('product_type') or '').strip()
    if not url and request.content_type and 'application/json' in request.content_type:
        try:
            body = json.loads(request.body or b'{}')
        except json.JSONDecodeError:
            body = {}
        if isinstance(body, dict):
            url = (body.get('url') or '').strip()
            product_type = product_type or (body.get('product_type') or '').strip()
    try:
        job_id = start_listing_fill_job(url=url, product_type=product_type)
    except ListingFillError as exc:
        return JsonResponse({'ok': False, 'status': 'error', 'error': str(exc)}, status=400)
    return JsonResponse({'ok': True, 'status': 'pending', 'job_id': job_id})


def _promo_eval_for_request(request, rows):
    cart = get_cart(request)
    code = cart.get('promo_code') or ''
    user = request.user if getattr(request.user, 'is_authenticated', False) else None
    return evaluate_promo_for_cart_rows(code=code, rows=rows, user=user)


def cart(request):
    rows, subtotal = build_cart_page_rows(request)
    cart_data = get_cart(request)
    initial_subtotal = sum(
        (Decimal(str(r['product'].initial_price)) * Decimal(int(r['qty'])) for r in rows),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))
    saving = (initial_subtotal - subtotal).quantize(Decimal('0.01'))
    if saving < Decimal('0.00'):
        saving = Decimal('0.00')
    ev = _promo_eval_for_request(request, rows)
    promo_discount = ev.discount_gross if ev.ok else Decimal('0.00')
    cart_total = (subtotal - promo_discount).quantize(Decimal('0.01'))
    response = render(
        request,
        'shop/cart.html',
        {
            'cart_rows': rows,
            'cart_subtotal': subtotal,
            'cart_initial_subtotal': initial_subtotal,
            'cart_saving': saving,
            'cart_promo_code': cart_data.get('promo_code') or '',
            'cart_discount': promo_discount,
            'cart_total': cart_total,
            'saved_cart_ttl_days': CART_TTL_DAYS,
        },
    )
    response['X-Robots-Tag'] = 'noindex, follow'
    return response


@require_POST
def cart_add(request):
    try:
        data = json.loads(request.body.decode() or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'message': 'Invalid request.'}, status=400)
    try:
        product_id = int(data.get('product_id'))
        qty = int(data.get('quantity', 1))
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'message': 'Invalid product or quantity.'}, status=400)
    variant = data.get('variant') or ''
    if not isinstance(variant, str):
        variant = str(variant)
    ok, msg, payload = try_add_to_cart(request, product_id=product_id, variant=variant, qty=qty)
    if not ok:
        return JsonResponse({'ok': False, 'message': msg})
    return JsonResponse({'ok': True, 'message': msg, **(payload or {})})


@require_POST
def cart_update_line(request):
    try:
        idx = int(request.POST.get('line_index', ''))
        qty = int(request.POST.get('qty', ''))
    except (TypeError, ValueError):
        messages.error(request, 'Invalid quantity.')
        return _shop_redirect(request, 'shop:cart')
    ok, msg = set_line_qty(request, idx, qty)
    if ok:
        messages.success(request, msg)
    else:
        messages.error(request, msg)
    return _shop_redirect(request, 'shop:cart')


@require_POST
def cart_remove_line(request, line_index=None):
    post = request.POST
    variant = post.get('variant') or ''
    if not isinstance(variant, str):
        variant = str(variant)
    variant = variant.strip()

    try:
        idx = int(line_index if line_index is not None else post.get('line_index', ''))
    except (TypeError, ValueError):
        idx = None
    try:
        product_id = int(post.get('product_id') or '')
    except (TypeError, ValueError):
        product_id = None

    removed = False
    if idx is not None and product_id is not None:
        removed = remove_line_at_index_verified(request, idx, product_id, variant)
    if not removed and product_id is not None:
        removed = remove_line_by_product_variant(request, product_id, variant)
    if not removed and idx is not None:
        removed = remove_line(request, idx)

    if removed:
        messages.info(request, 'Item removed.')
    else:
        messages.warning(request, 'Could not remove that item. Try refreshing the page.')
    return _shop_redirect(request, 'shop:cart')


@require_POST
def cart_apply_promo(request):
    code = request.POST.get('promo', '')
    if not isinstance(code, str):
        code = str(code)
    rows, _subtotal = build_cart_page_rows(request)
    user = request.user if getattr(request.user, 'is_authenticated', False) else None
    ev = evaluate_promo_for_cart_rows(code=code, rows=rows, user=user)
    if (code or '').strip() == '':
        set_cart_promo(request, '')
        messages.info(request, 'Promo code removed.')
    elif ev.ok:
        set_cart_promo(request, normalize_promo_code(code))
        messages.success(
            request,
            f'Promo applied: −{ev.discount_gross} ₾ off eligible items.',
        )
    else:
        set_cart_promo(request, '')
        messages.error(request, ev.message or 'Promo could not be applied.')
    return _shop_redirect(request, 'shop:cart')


_CHECKOUT_EMAILS = [
    'a.molodenko@gmail.com',
    'mr.alexson.assistant@gmail.com',
    'andy.rivals@tenrivals.com',
]
_ORDER_FOR_ME_EMAILS = list(_CHECKOUT_EMAILS)


def _checkout_initial_contact(request):
    if request.user.is_authenticated:
        return {
            'first_name': (request.user.first_name or '').strip(),
            'last_name': (request.user.last_name or '').strip(),
            'phone': (getattr(request.user, 'mobile', '') or '').strip(),
            'email': (request.user.email or '').strip(),
            'tg_account': (getattr(request.user, 'telegram', '') or '').strip(),
        }
    return {
        'first_name': '',
        'last_name': '',
        'phone': '',
        'email': '',
        'tg_account': '',
    }


def _build_checkout_contact(request):
    base = _checkout_initial_contact(request)
    if request.method != 'POST':
        return {
            **base,
            'delivery_city': 'TBILISI',
            'delivery_city_other': '',
            'delivery_address': '',
            'comment': '',
            'payment_method': 'COD',
        }
    return {
        'first_name': (request.POST.get('first_name') or base['first_name']).strip(),
        'last_name': (request.POST.get('last_name') or base['last_name']).strip(),
        'phone': (request.POST.get('phone') or base['phone']).strip(),
        'email': (request.POST.get('email') or base['email']).strip(),
        'tg_account': (request.POST.get('tg_account') or '').strip(),
        'delivery_city': (request.POST.get('delivery_city') or 'TBILISI').strip().upper(),
        'delivery_city_other': (request.POST.get('delivery_city_other') or '').strip(),
        'delivery_address': (request.POST.get('delivery_address') or '').strip(),
        'comment': (request.POST.get('comment') or '').strip(),
        'payment_method': (request.POST.get('payment_method') or 'COD').strip().upper(),
    }


def _validate_checkout_contact(data, *, is_authenticated: bool):
    errors = []
    if not (data['first_name'] and data['last_name']):
        errors.append('First and last name are required.')
    if not data['phone']:
        errors.append('Phone is required.')
    if not data['email'] or '@' not in data['email']:
        errors.append('Valid email is required.')
    if not data['delivery_address']:
        errors.append('Delivery address is required.')
    if data['delivery_city'] not in {'TBILISI', 'OTHER'}:
        errors.append('Select delivery city.')
    if data['delivery_city'] == 'OTHER' and not data['delivery_city_other']:
        errors.append('Specify city for non-Tbilisi delivery.')
    if data['payment_method'] not in {'COD', 'TRANSFER'}:
        errors.append('Select payment method.')
    if is_authenticated:
        # Immutable by requirement for logged-in users.
        pass
    return errors


def _compose_delivery_address(data):
    city = 'Tbilisi' if data['delivery_city'] == 'TBILISI' else data['delivery_city_other']
    return f'{city}. {data["delivery_address"]}'.strip()


def _checkout_payment_label(code: str) -> str:
    return {
        'COD': 'Payment on delivery',
        'TRANSFER': 'Bank transfer to TBC account',
    }.get(code, code)


def _send_checkout_email(subject: str, body: str):
    send_mail(
        subject=subject,
        message=body,
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None) or 'no-reply@tenrivals.com',
        recipient_list=_CHECKOUT_EMAILS,
        fail_silently=True,
    )


def _send_checkout_customer_submitted_email(
    request,
    *,
    order: SalesOrder,
    rows: list[dict],
    contact: dict,
    payment_label: str,
    subtotal: Decimal,
    discount: Decimal,
    total: Decimal,
) -> None:
    recipient = (contact.get('email') or order.customer.email or '').strip()
    if not recipient:
        return
    logo_rel = '/static/assets/img/tr_footer_line_frame148.svg'
    logo_url = absolute_url_for_email(logo_rel, request)
    history_path = reverse('persons:shop_order_history')
    history_url = absolute_url_for_email(history_path, request)
    initial_subtotal = sum(
        (Decimal(str(r['product'].initial_price)) * Decimal(int(r['qty'])) for r in rows),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'))
    saving = (initial_subtotal - subtotal).quantize(Decimal('0.01'))
    if saving < Decimal('0.00'):
        saving = Decimal('0.00')
    email_rows = []
    for r in rows:
        thumb_url = ''
        p = r.get('product')
        if p and getattr(p, 'main_image', None):
            try:
                rel = p.main_image.url
                thumb_url = absolute_url_for_email(rel, request)
            except Exception:
                thumb_url = ''
        email_rows.append(
            {
                'name': r.get('name', ''),
                'variant_label': r.get('variant_label', '—'),
                'qty': int(r.get('qty') or 0),
                'unit_price': r.get('unit_price'),
                'line_total': r.get('line_total'),
                'thumb_url': thumb_url,
            }
        )
    ctx = {
        'order': order,
        'rows': email_rows,
        'contact': contact,
        'payment_label': payment_label,
        'subtotal': subtotal,
        'discount': discount,
        'total': total,
        'initial_subtotal': initial_subtotal,
        'saving': saving,
        'history_url': history_url,
        'logo_url': logo_url,
        'company_name': 'Tennis Rivals Shop',
        'contact_tg': 'https://t.me/andyrivals',
        'contact_email': 'andy.rivals@tenrivals.com',
        'contact_phone': '+995 591 288 967',
        'is_bank_transfer': (payment_label or '').strip().lower().startswith('bank transfer'),
        'bank': {
            'iban': 'GE52TB7920236010100046',
            'beneficiary': 'P/E ANDREY MOLODENKO',
            'bank_name': 'JSC TBC Bank',
            'bank_code': 'TBCBGE22',
        },
    }
    html = render_to_string('shop/emails/order_submitted.html', ctx)
    msg = EmailMultiAlternatives(
        subject=f'Tennis Rivals: Thank You for Your Order - {order.invoice_number}',
        body=strip_tags(html),
        from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None) or 'no-reply@tenrivals.com',
        to=[recipient],
    )
    msg.attach_alternative(html, 'text/html')
    msg.send(fail_silently=True)


def checkout(request):
    rows, subtotal = build_cart_page_rows(request)
    if not rows:
        # Double-submit / refresh after success: cart already cleared but order exists.
        if (
            request.method == 'POST'
            and request.POST.get('action') == 'submit_order'
        ):
            completed_id = request.session.get('checkout_completed_order_id')
            if completed_id and SalesOrder.objects.filter(pk=completed_id).exists():
                return _shop_redirect(
                    request, 'shop:checkout_success', order_id=completed_id
                )
        messages.error(request, 'Your cart is empty.')
        response = _shop_redirect(request, 'shop:cart')
        response['X-Robots-Tag'] = 'noindex, follow'
        return response

    if request.method == 'POST' and request.POST.get('action') == 'guest_continue':
        # PRG: persist guest path across refresh (otherwise show_auth_gate reopens on GET).
        return redirect(f'{shop_reverse("shop:checkout", site_locale=request.site_locale)}?guest=1')

    if request.method == 'POST' and request.POST.get('action') == 'apply_checkout_promo':
        code = request.POST.get('promo', '')
        if not isinstance(code, str):
            code = str(code)
        user = request.user if getattr(request.user, 'is_authenticated', False) else None
        ev = evaluate_promo_for_cart_rows(code=code, rows=rows, user=user)
        if (code or '').strip() == '':
            set_cart_promo(request, '')
            messages.info(request, 'Promo code removed.')
        elif ev.ok:
            set_cart_promo(request, normalize_promo_code(code))
            messages.success(
                request,
                f'Promo applied: −{ev.discount_gross} ₾ off eligible items.',
            )
        else:
            set_cart_promo(request, '')
            messages.error(request, ev.message or 'Promo could not be applied.')
        return _shop_redirect(request, 'shop:checkout')

    show_auth_gate = bool(
        not request.user.is_authenticated
        and request.GET.get('guest') != '1'
        and request.POST.get('action')
        not in {'guest_continue', 'login', 'submit_order', 'apply_checkout_promo'}
    )

    if request.method == 'POST' and request.POST.get('action') == 'login':
        email = (request.POST.get('login_email') or '').strip()
        password = request.POST.get('login_password') or ''
        user = authenticate(request, username=email, password=password)
        if user is None:
            messages.error(request, 'Login failed. Check email and password.')
            show_auth_gate = True
        else:
            login(request, user)
            return _shop_redirect(request, 'shop:checkout')

    contact = _build_checkout_contact(request)
    initial_contact = _checkout_initial_contact(request)
    if request.user.is_authenticated:
        contact['first_name'] = initial_contact['first_name']
        contact['last_name'] = initial_contact['last_name']
        contact['phone'] = initial_contact['phone']
        contact['email'] = initial_contact['email']

    promo_ev = _promo_eval_for_request(request, rows)
    discount = promo_ev.discount_gross if promo_ev.ok else Decimal('0.00')
    total = (subtotal - discount).quantize(Decimal('0.01'))
    delivery_fee, delivery_note, total_with_delivery = checkout_delivery(
        total, contact['delivery_city']
    )

    if request.method == 'POST' and request.POST.get('action') == 'submit_order':
        errors = _validate_checkout_contact(contact, is_authenticated=request.user.is_authenticated)
        if errors:
            for e in errors:
                messages.error(request, e)
        else:
            cart_code = (get_cart(request).get('promo_code') or '').strip()
            ev_submit = evaluate_promo_for_cart_rows(
                code=cart_code,
                rows=rows,
                user=request.user if request.user.is_authenticated else None,
            )
            if cart_code and not ev_submit.ok:
                messages.error(request, ev_submit.message)
                return _shop_redirect(request, 'shop:checkout')
            discount = ev_submit.discount_gross if ev_submit.ok else Decimal('0.00')
            total = (subtotal - discount).quantize(Decimal('0.01'))
            delivery_fee, delivery_note, total_with_delivery = checkout_delivery(
                total, contact['delivery_city']
            )
            delivery_address = _compose_delivery_address(contact)
            payment_label = _checkout_payment_label(contact['payment_method'])
            is_guest = not request.user.is_authenticated
            user_flag = 'guest' if is_guest else 'logged-in'
            cart_lines = []
            demands = []
            for r in rows:
                vk = (r['variant_label'] if r['variant_label'] != '—' else '').strip()
                demands.append((r['product'], vk, int(r['qty'])))
                cart_lines.append(
                    f'- {r["name"]} | variant: {r["variant_label"]} | qty: {r["qty"]} | '
                    f'unit: {r["unit_price"]} | line: {r["line_total"]}'
                )
            raw_body = (
                f'Checkout type: {user_flag}\n'
                f'First name: {contact["first_name"]}\n'
                f'Last name: {contact["last_name"]}\n'
                f'Phone: {contact["phone"]}\n'
                f'Email: {contact["email"]}\n'
                f'Telegram: {contact["tg_account"]}\n'
                f'Delivery city: {contact["delivery_city"]}\n'
                f'Delivery city other: {contact["delivery_city_other"]}\n'
                f'Delivery address: {contact["delivery_address"]}\n'
                f'Delivery rule: {delivery_note}\n'
                f'Payment method: {payment_label}\n'
                f'Comment: {contact["comment"]}\n'
                f'Promo code: {(get_cart(request).get("promo_code") or "").strip()}\n'
                f'Cart items:\n' + '\n'.join(cart_lines) + '\n'
                f'Total GEL (cart preview): {total}\n'
            )
            stock_errors = validate_order_line_demands(
                demands,
                order_pk=None,
                old_status=None,
                old_lines=[],
            )
            if stock_errors:
                for err in stock_errors:
                    messages.error(request, err)
            else:
                order = None
                order_id = None
                try:
                    with transaction.atomic():
                        if request.user.is_authenticated:
                            customer, _ = Customer.objects.get_or_create(
                                user=request.user,
                                defaults={
                                    'first_name': contact['first_name'],
                                    'last_name': contact['last_name'],
                                    'phone': contact['phone'],
                                    'email': contact['email'],
                                    'tg_account': contact['tg_account'],
                                    'address': delivery_address,
                                },
                            )
                            customer.first_name = contact['first_name']
                            customer.last_name = contact['last_name']
                            customer.phone = contact['phone']
                            customer.email = contact['email']
                            customer.tg_account = contact['tg_account']
                            customer.address = delivery_address
                            customer.save(
                                update_fields=[
                                    'first_name',
                                    'last_name',
                                    'phone',
                                    'email',
                                    'tg_account',
                                    'address',
                                    'updated_at',
                                ]
                            )
                            from .attribution import apply_acquisition_source_to_customer

                            apply_acquisition_source_to_customer(
                                customer, request, only_if_empty=True
                            )
                        else:
                            customer = Customer.objects.filter(email__iexact=contact['email']).first()
                            if customer is None:
                                from .attribution import resolve_acquisition_source

                                customer = Customer.objects.create(
                                    first_name=contact['first_name'],
                                    last_name=contact['last_name'],
                                    phone=contact['phone'],
                                    email=contact['email'],
                                    tg_account=contact['tg_account'],
                                    address=delivery_address,
                                    source=resolve_acquisition_source(request),
                                )
                            else:
                                customer.first_name = contact['first_name']
                                customer.last_name = contact['last_name']
                                customer.phone = contact['phone']
                                customer.email = contact['email']
                                customer.tg_account = contact['tg_account']
                                customer.address = delivery_address
                                customer.save(
                                    update_fields=[
                                        'first_name',
                                        'last_name',
                                        'phone',
                                        'email',
                                        'tg_account',
                                        'address',
                                        'updated_at',
                                    ]
                                )
                                from .attribution import apply_acquisition_source_to_customer

                                apply_acquisition_source_to_customer(
                                    customer, request, only_if_empty=True
                                )

                        order = SalesOrder.objects.create(
                            invoice_number=allocate_invoice_number(timezone.localdate().year),
                            customer=customer,
                            order_date=timezone.localdate(),
                            gross_total=Decimal('0.00'),
                            vat_total=Decimal('0.00'),
                            net_total=Decimal('0.00'),
                            delivery_gross=delivery_fee,
                            payment_method=payment_label,
                            status=SalesOrder.Status.SUBMITTED,
                            notes=(
                                f'Checkout source: storefront ({user_flag}).\n'
                                f'Delivery: {delivery_note}\n'
                                f'Address: {delivery_address}\n'
                                f'Telegram: {contact["tg_account"] or "—"}\n'
                                f'Comment: {contact["comment"] or "—"}'
                            ),
                        )
                        created_lines = []
                        gross_sum = Decimal('0.00')
                        for r in rows:
                            unit = product_unit_gross_price(r['product'])
                            qty = int(r['qty'])
                            vk = (r['variant_label'] if r['variant_label'] != '—' else '').strip()
                            lg, lv, ln = line_amounts(qty, unit, Decimal('0.00'))
                            # Freeze product landed cost at checkout (same snapshot staff form uses).
                            line = SalesOrderLine.objects.create(
                                order=order,
                                product=r['product'],
                                product_type=r['product'].type or '',
                                quantity=qty,
                                unit_price_gross=unit,
                                discount_percent=Decimal('0.00'),
                                variant_label=vk,
                                landed_cost_gel=r['product'].landed_cost_gel,
                                sale_channel=SalesOrderLine.SaleChannel.STOCK,
                                line_gross=lg,
                                line_vat=lv,
                                line_net=ln,
                            )
                            created_lines.append(line)
                            gross_sum += lg

                        promo_d = Decimal('0.00')
                        if cart_code and ev_submit.ok:
                            promo_d = min(ev_submit.discount_gross, gross_sum).quantize(Decimal('0.01'))
                            if ev_submit.promo_id:
                                locked = PromoCode.objects.select_for_update().get(pk=ev_submit.promo_id)
                                cnt = PromoRedemption.objects.filter(promo=locked).count()
                                if locked.single_use_globally and cnt >= 1:
                                    raise ValueError('This promo code is no longer available.')
                                if (
                                    locked.max_redemptions is not None
                                    and cnt >= locked.max_redemptions
                                ):
                                    raise ValueError('This promo code is no longer available.')

                        final_gross = (gross_sum - promo_d).quantize(Decimal('0.01'))
                        if final_gross < Decimal('0'):
                            final_gross = Decimal('0.00')
                        delivery_fee, delivery_note, final_gross = checkout_delivery(
                            final_gross, contact['delivery_city']
                        )
                        net_o, vat_o = gross_split_vat_net(final_gross)
                        order.promo_discount_gross = promo_d
                        order.promo_code_label = (
                            normalize_promo_code(cart_code) if cart_code and ev_submit.ok else ''
                        )
                        order.delivery_gross = delivery_fee
                        order.gross_total = final_gross
                        order.vat_total = vat_o
                        order.net_total = net_o
                        order.save(
                            update_fields=[
                                'delivery_gross',
                                'gross_total',
                                'vat_total',
                                'net_total',
                                'promo_discount_gross',
                                'promo_code_label',
                                'updated_at',
                            ]
                        )
                        take_lines_from_stock(created_lines)

                        if promo_d > Decimal('0.00') and ev_submit.ok and ev_submit.promo_id:
                            PromoRedemption.objects.create(
                                promo_id=ev_submit.promo_id,
                                sales_order=order,
                                redeemed_by=request.user
                                if request.user.is_authenticated
                                else None,
                                discount_gross=promo_d,
                            )
                        order_id = order.pk
                except Exception as exc:
                    # Parallel double-submit: the other request may already have succeeded.
                    completed_id = request.session.get('checkout_completed_order_id')
                    if completed_id and SalesOrder.objects.filter(pk=completed_id).exists():
                        return _shop_redirect(
                            request, 'shop:checkout_success', order_id=completed_id
                        )
                    messages.error(request, f'Could not submit order: {exc}')
                else:
                    # Order is committed. Never fail the shopper into an error page from here —
                    # cart clear / emails are best-effort side effects.
                    request.session['checkout_completed_order_id'] = order_id
                    try:
                        cart_data = get_cart(request)
                        cart_data['lines'] = []
                        cart_data['promo_code'] = ''
                        save_cart(request, cart_data)
                    except Exception:
                        pass
                    try:
                        staff_path = reverse(
                            'administration:staff_sales_order_edit', args=[order_id]
                        )
                        staff_url = request.build_absolute_uri(staff_path)
                        _send_checkout_email(
                            f'TR - NEW Order Received - {order.invoice_number} - {order.gross_total} GEL',
                            (
                                f'Order: {order.invoice_number}\n'
                                f'Customer: {customer.display_name()}\n'
                                f'Total GEL: {order.gross_total}\n'
                                f'Promo discount GEL: {order.promo_discount_gross}\n'
                                f'Staff link: {staff_url}\n'
                                f'\n--- Checkout form snapshot ---\n'
                                f'{raw_body}'
                            ),
                        )
                        _send_checkout_customer_submitted_email(
                            request,
                            order=order,
                            rows=rows,
                            contact=contact,
                            payment_label=payment_label,
                            subtotal=subtotal,
                            discount=order.promo_discount_gross,
                            total=order.gross_total,
                        )
                    except Exception:
                        pass
                    return _shop_redirect(
                        request, 'shop:checkout_success', order_id=order_id
                    )

    response = render(
        request,
        'shop/checkout.html',
        {
            'checkout_rows': rows,
            'checkout_subtotal': subtotal,
            'checkout_goods_total': total,
            'checkout_delivery_fee': delivery_fee,
            'checkout_delivery_is_free': delivery_fee == 0 and contact['delivery_city'] == 'TBILISI',
            'checkout_total': total_with_delivery,
            'checkout_contact': contact,
            'show_auth_gate': show_auth_gate,
            'delivery_note': delivery_note,
            'checkout_is_authenticated': request.user.is_authenticated,
            'saved_cart_ttl_days': CART_TTL_DAYS,
            'checkout_cart_promo_code': get_cart(request).get('promo_code') or '',
            'checkout_promo_discount': promo_ev.discount_gross
            if promo_ev.ok
            else Decimal('0.00'),
        },
    )
    response['X-Robots-Tag'] = 'noindex, follow'
    return response


def checkout_success(request, order_id: int):
    order = get_object_or_404(
        SalesOrder.objects.select_related('customer').prefetch_related('lines', 'lines__product'),
        pk=order_id,
    )
    response = render(
        request,
        'shop/checkout_success.html',
        {
            'order': order,
            'payment_method': (order.payment_method or '').strip(),
            'show_transfer': 'transfer' in (order.payment_method or '').lower(),
            'show_cod': 'delivery' in (order.payment_method or '').lower(),
        },
    )
    response['X-Robots-Tag'] = 'noindex, follow'
    return response


_GUIDE_PAGES = {
    'racket-weight': {
        'template': 'shop/guides/how_to_choose_racket_weight.html',
        'title': 'Racket Weight Guide | Tenrivals',
        'meta': (
            'How racket weight affects power, control, and arm comfort. '
            'A short guide from the Tenrivals shop in Tbilisi.'
        ),
        'headline': 'How to choose tennis racket weight',
        'published': '2026-04-28',
        'modified': '2026-12-02',
        'url_name': 'shop:guide_racket_weight',
    },
    'clay-shoes-tbilisi': {
        'template': 'shop/guides/clay_court_shoes_tbilisi.html',
        'title': 'Clay Court Shoes in Tbilisi | Tenrivals',
        'meta': (
            'What to look for in clay-court tennis shoes for Tbilisi clubs, '
            'and where to buy them at Tenrivals.'
        ),
        'headline': 'Clay-court tennis shoes for Tbilisi',
        'published': '2026-04-28',
        'modified': '2026-05-08',
        'url_name': 'shop:guide_clay_shoes',
    },
}


def shop_guide(request, slug: str):
    meta = _GUIDE_PAGES.get(slug)
    if not meta:
        raise Http404
    from .seo_catalog import absolute_public_shop_url, article_json_ld, site_organization_json_ld

    page_path = shop_reverse(
        meta['url_name'],
        site_locale=getattr(request, 'site_locale', None),
    )
    page_url = absolute_public_shop_url(request, page_path)
    return render(
        request,
        meta['template'],
        {
            'seo_page_title': meta['title'],
            'seo_meta_description': meta['meta'],
            'seo_canonical_url': page_url,
            'seo_date_published': meta['published'],
            'seo_date_modified': meta['modified'],
            'schema_org_json': json.dumps(
                [
                    site_organization_json_ld(request),
                    article_json_ld(
                        request,
                        headline=meta['headline'],
                        description=meta['meta'],
                        url=page_url,
                        date_published=meta['published'],
                        date_modified=meta['modified'],
                    ),
                ]
            ),
        },
    )