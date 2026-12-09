"""XML sitemap entries for the storefront (used at /sitemap.xml)."""

from datetime import date

from django.contrib.sitemaps import Sitemap
from django.db import DatabaseError

from .catalog_utils import distinct_brand_names, stock_catalog_storefront_queryset
from .models import BlogPost, CourtSurface, Product, ProductCollection, ProductType
from .seo_catalog import (
    SHOE_TYPES,
    TYPE_SLUG_TO_CODE,
    brand_to_slug,
    build_stock_catalog_path,
    type_code_to_slug,
)
from .site_locale import DEFAULT_SHOP_SITE_LOCALE, shop_reverse

# Content dates from the page source, not from the request or the build clock.
_STATIC_LASTMOD = {
    'shop:guide_racket_weight': date(2026, 12, 2),
    'shop:guide_clay_shoes': date(2026, 5, 8),
    'shop:info_size_guide': date(2026, 12, 2),
}

_SURFACE_CODE_TO_SLUG = {
    CourtSurface.CLAY: 'clay',
    CourtSurface.HARD: 'hard',
    CourtSurface.ALL_COURT: 'all-court',
    CourtSurface.GRASS: 'grass',
    CourtSurface.PADEL: 'padel',
}


class ShopStaticSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.85

    def items(self):
        # Cart, search, checkout, and the login-only quote form are not public documents.
        # The Order for Me explanation page is public.
        return [
            'shop:index',
            'shop:stock',
            'shop:brands',
            'shop:partners',
            'shop:order_for_me',
            'shop:blog_index',
            'shop:guide_racket_weight',
            'shop:guide_clay_shoes',
            'shop:info_delivery',
            'shop:info_payment',
            'shop:info_returns',
            'shop:info_size_guide',
            'shop:info_contacts',
            'shop:legal_terms',
            'shop:legal_privacy',
            'shop:legal_cookies',
            'shop:legal_dmca',
            'shop:legal_company',
            'shop:legal_accessibility',
            'shop:legal_sitemap',
        ]

    def location(self, item):
        return shop_reverse(item, site_locale=DEFAULT_SHOP_SITE_LOCALE)

    def lastmod(self, item):
        return _STATIC_LASTMOD.get(item)


class ProductSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.6

    def items(self):
        # Same products the public catalog links. Inactive or unlisted cards stay out.
        qs = (
            stock_catalog_storefront_queryset()
            .only('pk', 'updated_at')
            .order_by('pk')[:50000]
        )
        try:
            return list(qs)
        except DatabaseError:
            return []

    def location(self, obj):
        return shop_reverse(
            'shop:product_detail',
            obj.pk,
            site_locale=DEFAULT_SHOP_SITE_LOCALE,
        )

    def lastmod(self, obj):
        return obj.updated_at


class BlogPostSitemap(Sitemap):
    changefreq = 'monthly'
    priority = 0.65

    def items(self):
        qs = BlogPost.objects.filter(is_published=True).only(
            'slug', 'updated_at', 'published_at'
        ).order_by('-published_at', '-id')
        try:
            return list(qs)
        except DatabaseError:
            return []

    def location(self, obj):
        return shop_reverse(
            'shop:blog_post',
            site_locale=DEFAULT_SHOP_SITE_LOCALE,
            slug=obj.slug,
        )

    def lastmod(self, obj):
        return obj.updated_at


class BrandCatalogSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.75

    def items(self):
        try:
            return distinct_brand_names(stock_catalog_storefront_queryset())
        except DatabaseError:
            return []

    def location(self, brand_name):
        return shop_reverse(
            'shop:brand_catalog',
            brand_slug=brand_to_slug(brand_name),
            site_locale=DEFAULT_SHOP_SITE_LOCALE,
        )


class ProductCollectionSitemap(Sitemap):
    changefreq = 'weekly'
    priority = 0.7

    def items(self):
        qs = ProductCollection.objects.filter(is_archived=False).only(
            'slug', 'updated_at'
        ).order_by('title', 'id')
        try:
            return list(qs)
        except DatabaseError:
            return []

    def lastmod(self, obj):
        return obj.updated_at

    def location(self, obj):
        return shop_reverse(
            'shop:collection_detail',
            site_locale=DEFAULT_SHOP_SITE_LOCALE,
            slug=obj.slug,
        )


class StockCatalogSitemap(Sitemap):
    """Indexable category, brand+type, and shoe surface landings. No filter combinations."""

    changefreq = 'weekly'
    priority = 0.7

    def items(self):
        try:
            return _indexable_catalog_paths()
        except DatabaseError:
            return []

    def location(self, path):
        return path


def _indexable_catalog_paths() -> list[str]:
    qs = stock_catalog_storefront_queryset()
    paths: list[str] = []
    seen: set[str] = set()

    def add(path: str) -> None:
        if path and path not in seen:
            seen.add(path)
            paths.append(path)

    present_types = set(qs.values_list('type', flat=True).distinct())
    for slug, code in TYPE_SLUG_TO_CODE.items():
        if code == 'ACC_GEAR' or code not in present_types:
            continue
        add(build_stock_catalog_path(slug, site_locale=DEFAULT_SHOP_SITE_LOCALE))

    brand_rows = (
        qs.exclude(brand__isnull=True)
        .exclude(brand__exact='')
        .values_list('type', 'brand')
        .distinct()
    )
    for type_code, brand in brand_rows:
        type_slug = type_code_to_slug(type_code)
        brand_slug = brand_to_slug(brand)
        if not type_slug or not brand_slug:
            continue
        if type_code in SHOE_TYPES or type_code == ProductType.RACKET:
            add(
                build_stock_catalog_path(
                    type_slug,
                    brand_slug,
                    site_locale=DEFAULT_SHOP_SITE_LOCALE,
                )
            )
        else:
            brand_path = shop_reverse(
                'shop:brand_catalog',
                brand_slug=brand_slug,
                site_locale=DEFAULT_SHOP_SITE_LOCALE,
            )
            add(f'{brand_path}?type={type_code}')

    shoe_rows = (
        qs.filter(type__in=SHOE_TYPES)
        .exclude(brand__isnull=True)
        .exclude(brand__exact='')
        .values_list('type', 'brand', 'shoe__surface')
        .distinct()
    )
    for type_code, brand, surface in shoe_rows:
        surface_slug = _SURFACE_CODE_TO_SLUG.get(surface or '')
        type_slug = type_code_to_slug(type_code)
        if not surface_slug or not type_slug:
            continue
        add(
            build_stock_catalog_path(
                type_slug,
                brand_to_slug(brand),
                surface_slug,
                site_locale=DEFAULT_SHOP_SITE_LOCALE,
            )
        )
    return paths
