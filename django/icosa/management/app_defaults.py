"""Live public lists used by Open Brush and Open Blocks, in screen order."""

from itertools import islice
from urllib.parse import urlsplit

from django.db.models import F
from icosa.api.filters import FiltersAsset, FiltersOrder, filter_and_sort_assets
from icosa.api.schema import AssetSchema
from icosa.models import PUBLIC, Asset


def _assets(order, **filters):
    # REMIXABLE already excludes null licenses and all rights reserved. Use
    # the same denormalized flags, moderation exclusions and sort as /assets.
    assets = filter_and_sort_assets(
        FiltersAsset(license="REMIXABLE", **filters),
        FiltersOrder(orderBy=order),
        assets=Asset.objects.filter(visibility=PUBLIC),
    )
    if order == "NEWEST":
        # PublicAssetPagination uses a stable tie-breaker for NEWEST.
        assets = assets.order_by(F("create_time").desc(nulls_last=True), "pk")
    return assets


def _feeds(app):
    # Open Brush IcosaAssetCatalog.InitCatalogQueries and VrAssetService.ListAssets.
    # AssetLister requests nine per API page and stops before page token 12.
    if app in ("open-brush", "both"):
        models = dict(format=["-TILT", "GLTF2", "OBJ", "VOX"], triangleCountMin=1, triangleCountMax=80000)
        yield "models", _assets("BEST", curated=True, **models)
        yield "models", _assets("DISPLAY_NAME", **models)
        for maximum in (600000, 2147483647):  # Mobile and desktop quality settings
            yield "sketches", _assets("BEST", curated=True, format=["TILT"], triangleCountMax=maximum)

    # Open Blocks AssetsServiceClient requests ten screens in one call.
    if app in ("open-blocks", "both"):
        for maximum in (5000, 9000):
            blocks = dict(format=["BLOCKS"], triangleCountMin=1, triangleCountMax=maximum)
            yield "blocks", _assets("BEST", curated=True, **blocks)
            yield "blocks", _assets("NEWEST", **blocks)


def _depth(kind, screens):
    if kind == "blocks":
        return min(90, 9 * screens)
    if kind == "models":
        return min(99, 6 * screens)
    # SketchbookPanel has six buttons on its first page and nine thereafter.
    return min(99, max(0, 6 + 9 * (screens - 1)))


def _download_format(asset, kind):
    formats = AssetSchema.resolve_formats(asset, None)
    if kind == "blocks":
        # The native editable file is the target for the BLOCKS lists.
        return next((f for f in reversed(formats) if f.format_type == "BLOCKS" and f.root_resource), None)
    if kind == "sketches":
        # IcosaSketchSet's default AvoidArchive strategy takes precedence over
        # the download flag, even when the archive copy is marked preferred.
        def priority(f):
            host = urlsplit(f.root_resource.url).hostname or ""
            return (host == "archive.org" or host.endswith(".archive.org"), not f.is_preferred_for_download)

        candidates = (f for f in formats if f.format_type == "TILT" and f.root_resource and f.root_resource.url)
        return min(candidates, key=priority, default=None)

    # IcosaAssetCatalog.TryGetDownloadFormat tries preferred formats first.
    types = ("VOX", "GLTF2", "GLTF", "OBJ_NGON", "OBJ", "PLY")
    return min(
        (f for f in formats if f.format_type in types),
        key=lambda f: (not f.is_preferred_for_download, types.index(f.format_type)),
        default=None,
    )


def app_default_formats(app, screens):
    """Apply screen boundaries before skipping local files or duplicate formats."""
    # Keep the SQL limit on assets. Filtering for external resources in SQL
    # before slicing would pull later screens into an already-local first page.
    feeds = [(kind, assets[:_depth(kind, screens)].iterator(chunk_size=100)) for kind, assets in _feeds(app)]
    seen = set()
    for screen in range(1, screens + 1):
        found = False
        for kind, assets in feeds:
            size = _depth(kind, screen) - _depth(kind, screen - 1)
            for asset in islice(assets, size):
                found = True
                fmt = _download_format(asset, kind)
                if not fmt or fmt.pk in seen or not fmt.root_resource:
                    continue
                seen.add(fmt.pk)
                # Apps fetch the root and its dependencies, not the export ZIP.
                resources = [fmt.root_resource, *fmt.resource_set.all()]
                if any(r.external_url and not r.file for r in resources):
                    yield fmt.pk, asset.url, fmt.format_type
        if not found:
            break
