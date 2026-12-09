"""Width-limited WebP copies for storefront images.

HTML render must not open the original file and must not enqueue work. Variants
are built when a photo is saved, or by ``build_image_renditions``, and recorded
in StoredImageRendition. Product photos keep the original URL until that row
exists. Decorative banners pass ``require_variant`` and omit the image until a
WebP variant exists, so a multi-megabyte original is not in the HTML.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from PIL import Image, ImageOps

logger = logging.getLogger(__name__)

RENDITION_VERSION = 1
WIDTHS = (160, 320, 480, 640, 960, 1280, 1600, 2000)
_LONGEST_SIDE = 2000
_WEBP_QUALITY = 76
_CACHE_TTL = 60 * 60 * 24
_MISS_TTL = 90
_SKIP_EXTENSIONS = ('.svg', '.gif')
_RASTER_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff')

PRODUCT_IMAGE_FIELDS = ('image_1', 'image_2', 'image_3', 'image_4', 'image_5')

_POS = 'img-rendition:v1:'
_NEG = 'img-rendition-miss:v1:'
_read_pause_until = 0.0
_write_pause_until = 0.0
_CACHE_PAUSE = 30.0


@dataclass(frozen=True)
class ImageRendition:
    src: str
    srcset: str
    full: str
    width: int
    height: int

    def __bool__(self) -> bool:
        return bool(self.src)


def image_rendition(
    image,
    default_width: int = 960,
    require_variant: bool = False,
) -> ImageRendition | None:
    """Public URL set for a FieldFile. Never opens the file."""
    name = _source_name(image)
    if not name:
        return None
    original = _public_url(name)
    if not original:
        return None
    ext = _extension(name)
    meta = _lookup(name) if ext in _SKIP_EXTENSIONS or require_variant else None
    if ext in _SKIP_EXTENSIONS:
        variants = (meta or {}).get('variants') or {}
        if not variants:
            # A stored empty rendition means the file is a real vector, safe to use.
            # A missing row on a decorative banner is hidden so multi-MB SVG originals
            # are not part of the storefront response.
            if require_variant and meta is None:
                return ImageRendition(src='', srcset='', full='', width=0, height=0)
            return ImageRendition(src=original, srcset='', full=original, width=0, height=0)
        meta = meta
    elif require_variant and not (meta or {}).get('variants'):
        meta = _lookup(name)

    if not meta or ext not in _SKIP_EXTENSIONS:
        meta = meta or _lookup(name)
    variants = (meta or {}).get('variants') or {}
    if not variants:
        if require_variant:
            return ImageRendition(src='', srcset='', full='', width=0, height=0)
        return ImageRendition(src=original, srcset='', full=original, width=0, height=0)

    pairs: list[tuple[int, str]] = []
    for key, stored in variants.items():
        try:
            width = int(key)
        except (TypeError, ValueError):
            continue
        url = _public_url(stored)
        if url:
            pairs.append((width, url))
    pairs.sort()
    if not pairs:
        return ImageRendition(src=original, srcset='', full=original, width=0, height=0)

    chosen = pairs[-1][1]
    for width, url in pairs:
        if width >= int(default_width):
            chosen = url
            break
    srcset = ', '.join(f'{url} {width}w' for width, url in pairs)
    return ImageRendition(
        src=chosen,
        srcset=srcset,
        full=pairs[-1][1],
        width=int(meta.get('width') or 0),
        height=int(meta.get('height') or 0),
    )


def schedule_build(source_name: str) -> None:
    """Build one photo that was just saved. Never call this from a page render.

    A page view used to enqueue ``build_image_rendition`` for every missing
    picture. Those messages have no expiry and filled the Redis broker.
    """
    name = (source_name or '').strip()
    if not name or not getattr(settings, 'SHOP_BUILD_IMAGE_RENDITIONS', False):
        return
    ext = _extension(name)
    if ext not in _RASTER_EXTENSIONS and ext != '.svg':
        return
    try:
        build_rendition(name)
    except Exception:
        logger.exception('Could not build image rendition for %s', name)


def schedule_saved_images(instance, field_names) -> None:
    for fname in field_names:
        field = getattr(instance, fname, None)
        name = _source_name(field)
        if name:
            schedule_build(name)


def prepare_product_image_uploads(instance) -> None:
    """Downscale a newly uploaded product photo before it is stored. Safe on the staff request."""
    from shop.image_uploads import assign_optimized_imagefield, imagefield_changed
    from shop.models import Product

    prev = None
    if getattr(instance, 'pk', None):
        prev = Product.objects.filter(pk=instance.pk).only(*PRODUCT_IMAGE_FIELDS).first()
    for fname in PRODUCT_IMAGE_FIELDS:
        field = getattr(instance, fname, None)
        if field and imagefield_changed(prev, instance, fname):
            assign_optimized_imagefield(field, max_width=1600, max_height=2000)


def build_rendition(source_name: str, *, force: bool = False) -> str:
    """
    Write WebP variants for ``source_name`` and store the row.

    Returns ``built``, ``skipped``, ``unsupported``, or ``missing``.
    """
    name = (source_name or '').strip()
    if not name:
        return 'missing'
    ext = _extension(name)
    if not force:
        current = _row_meta(name)
        if current and int(current.get('version') or 0) == RENDITION_VERSION:
            return 'skipped'
    if ext == '.svg':
        embedded = _open_svg_embedded(name)
        if embedded is None:
            _store(name, 0, 0, {})
            return 'unsupported'
        return _store_width_variants(name, embedded)
    if ext in _SKIP_EXTENSIONS or ext not in _RASTER_EXTENSIONS:
        _store(name, 0, 0, {})
        return 'unsupported'

    try:
        with default_storage.open(name, 'rb') as handle:
            raw = handle.read()
    except Exception:
        logger.warning('Image rendition source missing: %s', name, exc_info=True)
        return 'missing'

    try:
        im = Image.open(io.BytesIO(raw))
        if getattr(im, 'is_animated', False):
            _store(name, 0, 0, {})
            return 'unsupported'
        im = ImageOps.exif_transpose(im)
    except Exception:
        logger.exception('Could not read image %s', name)
        _store(name, 0, 0, {})
        return 'unsupported'

    return _store_width_variants(name, im)


def _open_svg_embedded(source_name: str) -> Image.Image | None:
    """Largest bitmap embedded in an SVG. Pure vectors return None."""
    import base64
    import re

    try:
        with default_storage.open(source_name, 'rb') as handle:
            raw = handle.read()
    except Exception:
        logger.warning('SVG rendition source missing: %s', source_name, exc_info=True)
        return None
    text = raw.decode('utf-8', errors='ignore')
    blobs = re.findall(
        r'data:image/(?:png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)',
        text,
        flags=re.I,
    )
    best = b''
    for blob in blobs:
        payload = re.sub(r'\s+', '', blob)
        if len(payload) <= len(best):
            continue
        try:
            decoded = base64.b64decode(payload, validate=False)
        except Exception:
            continue
        if len(decoded) > len(best):
            best = decoded
    if not best:
        return None
    try:
        im = Image.open(io.BytesIO(best))
        im.load()
        return ImageOps.exif_transpose(im)
    except Exception:
        logger.exception('Could not read embedded SVG image %s', source_name)
        return None


def _store_width_variants(name: str, im: Image.Image) -> str:
    im = _cap_longest_side(im)
    width, height = im.size
    if width < 1 or height < 1:
        _store(name, 0, 0, {})
        im.close()
        return 'unsupported'

    targets = [w for w in WIDTHS if w <= width]
    if not targets:
        targets = [width]
    variants: dict[str, str] = {}
    try:
        for target in targets:
            encoded = _encode_width(im, target)
            if encoded is None:
                continue
            path = _variant_path(name, target)
            _save_bytes(path, encoded)
            variants[str(target)] = path
    except Exception:
        logger.exception('Could not encode variants for %s', name)
        return 'missing'
    finally:
        im.close()

    if not variants:
        _store(name, width, height, {})
        return 'unsupported'
    _store(name, width, height, variants)
    return 'built'


def _lookup(name: str) -> dict | None:
    meta = _cached_meta(name)
    if meta is not None:
        return meta
    if _cache_get(_NEG + name):
        return None
    meta = _row_meta(name)
    if meta is None:
        _cache_set(_NEG + name, 1, _MISS_TTL)
        return None
    if int(meta.get('version') or 0) != RENDITION_VERSION:
        return None
    _cache_set(_POS + name, meta, _CACHE_TTL)
    return meta


def _cached_meta(name: str) -> dict | None:
    hit = _cache_get(_POS + name)
    if isinstance(hit, dict) and int(hit.get('version') or 0) == RENDITION_VERSION:
        return hit
    return None


def _pause_cache(kind: str) -> None:
    """Back off for a short window so one full Redis does not fail every tile."""
    global _read_pause_until, _write_pause_until
    now = time.monotonic()
    until = now + _CACHE_PAUSE
    if kind == 'read':
        if now >= _read_pause_until:
            logger.warning('Image rendition cache read failed; serving without it', exc_info=True)
        _read_pause_until = until
        return
    if now >= _write_pause_until:
        logger.warning(
            'Image rendition cache is full or unreachable; serving without it',
            exc_info=True,
        )
    _write_pause_until = until


def _cache_get(key: str):
    """Read-through helper. A full or down Redis must not 500 the storefront."""
    if time.monotonic() < _read_pause_until:
        return None
    try:
        return cache.get(key)
    except Exception:
        _pause_cache('read')
        return None


def _cache_set(key: str, value, timeout: int) -> None:
    if time.monotonic() < _write_pause_until:
        return
    try:
        cache.set(key, value, timeout)
    except Exception:
        _pause_cache('write')


def _cache_delete(key: str) -> None:
    try:
        cache.delete(key)
    except Exception:
        logger.warning('Image rendition cache delete failed', exc_info=True)


def _row_meta(name: str) -> dict | None:
    from shop.models import StoredImageRendition

    row = (
        StoredImageRendition.objects.filter(source_name=name)
        .values('width', 'height', 'variants', 'version')
        .first()
    )
    if not row:
        return None
    return {
        'width': row['width'],
        'height': row['height'],
        'variants': row['variants'] or {},
        'version': row['version'],
    }


def _store(name: str, width: int, height: int, variants: dict) -> None:
    from shop.models import StoredImageRendition

    StoredImageRendition.objects.update_or_create(
        source_name=name,
        defaults={
            'width': width,
            'height': height,
            'variants': variants,
            'version': RENDITION_VERSION,
        },
    )
    _cache_delete(_NEG + name)
    _cache_set(
        _POS + name,
        {
            'width': width,
            'height': height,
            'variants': variants,
            'version': RENDITION_VERSION,
        },
        _CACHE_TTL,
    )


def _encode_width(im: Image.Image, target: int) -> bytes | None:
    if im.width == target:
        frame = im
    else:
        height = max(1, round(im.height * (target / im.width)))
        frame = im.resize((target, height), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    save_kwargs = {'format': 'WEBP', 'quality': _WEBP_QUALITY, 'method': 4}
    if frame.mode in ('RGBA', 'LA'):
        frame.save(buf, **save_kwargs)
    else:
        if frame.mode != 'RGB':
            frame = frame.convert('RGB')
        frame.save(buf, **save_kwargs)
    return buf.getvalue()


def _cap_longest_side(im: Image.Image) -> Image.Image:
    longest = max(im.size)
    if longest <= _LONGEST_SIDE:
        return im
    scale = _LONGEST_SIDE / longest
    size = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
    return im.resize(size, Image.Resampling.LANCZOS)


def _save_bytes(path: str, payload: bytes) -> None:
    if default_storage.exists(path):
        default_storage.delete(path)
    default_storage.save(path, ContentFile(payload))


def _variant_path(source_name: str, width: int) -> str:
    digest = hashlib.sha1(source_name.encode()).hexdigest()[:20]
    return f'shop/variants/{digest}/{width}.webp'


def _public_url(stored_name: str) -> str:
    try:
        return default_storage.url(stored_name)
    except Exception:
        logger.exception('Could not build URL for %s', stored_name)
        return ''


def _source_name(image) -> str:
    if not image:
        return ''
    return (getattr(image, 'name', None) or '').strip()


def _extension(name: str) -> str:
    dot = name.rfind('.')
    if dot < 0:
        return ''
    return name[dot:].lower()
