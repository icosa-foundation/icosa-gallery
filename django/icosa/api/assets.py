import hashlib
import re
from typing import List

from constance import config
from django.core.cache import cache
from django.db.models import F, Prefetch, Q, QuerySet, Subquery
from django.views.decorators.cache import never_cache
from ninja import Query, Router
from ninja.decorators import decorate_view
from ninja.pagination import paginate

from icosa.api import (
    COMMON_ROUTER_SETTINGS,
    DEFAULT_CACHE_SECONDS,
    NOT_FOUND,
    AssetPagination,
    get_asset_by_url,
)
from icosa.model_mixins import MOD_HIDDEN
from icosa.models import (
    ALL_RIGHTS_RESERVED,
    ARCHIVED,
    PRIVATE,
    PUBLIC,
    Asset,
    Format,
)
from icosa.models.helpers import get_cached_cors_allow_list
from icosa.views.decorators import cache_per_user

from .filters import (
    FilterOrder,
    FiltersAsset,
    FiltersOrder,
    filter_and_sort_assets,
)
from .schema import (
    AssetSchema,
    AssetStateSchema,
)

router = Router()


IMAGE_REGEX = re.compile("(jpe?g|tiff?|png|webp|bmp)")


def _prefetch_cors_permissions(request, assets):
    # Only batch CORS flags for formats in this request's visible results.
    formats = [fmt for asset in assets for fmt in AssetSchema.resolve_formats(asset, None)]
    if not formats:
        return
    allow_list = get_cached_cors_allow_list()
    request._asset_cors_permissions = (allow_list, Format.cached_cors_permissions(formats, allow_list))


@router.get(
    "/{str:asset_url}",
    response=AssetSchema,
    **COMMON_ROUTER_SETTINGS,
)
def get_asset(
    request,
    asset_url: str,
):
    try:
        asset = (
            Asset.objects.select_related("owner")
            .prefetch_related(
                Prefetch(
                    "format_set",
                    queryset=Format.objects.select_related("root_resource").prefetch_related("resource_set"),
                ),
                "tags",
            )
            .get(url=asset_url)
        )
    except Asset.DoesNotExist:
        raise NOT_FOUND
    if config.HIDE_REPORTED_ASSETS and asset.moderation_state in MOD_HIDDEN:
        raise NOT_FOUND
    if asset.visibility in [ARCHIVED, PRIVATE]:
        raise NOT_FOUND
    _prefetch_cors_permissions(request, [asset])
    return asset


@router.get(
    "/{str:asset_url}/upload_state",
    response={200: AssetStateSchema},
    **COMMON_ROUTER_SETTINGS,
    include_in_schema=False,  # TODO, should this be advertised?
)
@decorate_view(never_cache)
def asset_upload_state(
    request,
    asset_url: str,
):
    asset = get_asset_by_url(request, asset_url)
    return asset


class PublicAssetPagination(AssetPagination):
    def _get_page(self, queryset, offset, page_size, **params):
        if not isinstance(queryset, QuerySet):
            return super()._get_page(queryset, offset, page_size, **params)

        order = params.get("order")
        sort = (order.orderBy or order.order_by) if order else None
        if sort is None:
            queryset = queryset.order_by("pk")
        elif sort == FilterOrder.NEWEST:
            queryset = queryset.order_by(F("create_time").desc(nulls_last=True), "pk")

        # One extra row decides whether to continue, even when the total is stale.
        page = queryset[offset : offset + page_size + 1]
        if sort in (None, FilterOrder.NEWEST):
            # Apply LIMIT/OFFSET to narrow rows before loading assets and their owners.
            page = queryset.filter(pk__in=Subquery(page.values("pk")))
        assets = list(page)
        has_next = len(assets) > page_size
        request = params.get("request")
        if has_next:
            assets.pop()
            count = self._public_count(queryset, request, offset + page_size + 1)
        elif assets or not offset:
            count = offset + len(assets)
        else:
            # An empty page beyond the end doesn't tell us the actual total.
            count = self._count_source(queryset).count()

        if request is not None:
            _prefetch_cors_permissions(request, assets)
        return assets, count, has_next

    def _public_count(self, queryset, request, minimum):
        source = self._count_source(queryset).order_by()
        if (
            request is None
            or request.user.is_authenticated
            or getattr(request, "auth", None)
            or request.headers.get("Authorization")
        ):
            return source.count()

        # Include the effective filters and visibility rules, independent of sort and page.
        query = source.query.sql_with_params()
        digest = hashlib.sha256(repr(query).encode()).hexdigest()
        key = f"public-asset-count:{digest}"
        count = cache.get(key)
        if count is None or count < minimum:
            count = source.count()
            cache.set(key, count, 60)
        return count


@router.get(
    "",
    response=List[AssetSchema],
    **COMMON_ROUTER_SETTINGS,
    url_name="asset_list",
)
@router.get(
    "/",
    response=List[AssetSchema],
    include_in_schema=False,
    **COMMON_ROUTER_SETTINGS,
    url_name="asset_list",
)
@paginate(PublicAssetPagination)
@decorate_view(cache_per_user(DEFAULT_CACHE_SECONDS))
def get_assets(
    request,
    order: FiltersOrder = Query(...),
    filters: FiltersAsset = Query(...),
):
    exc_q = Q(license__isnull=True) | Q(license=ALL_RIGHTS_RESERVED)
    if config.HIDE_REPORTED_ASSETS:
        exc_q = Q(license__isnull=True) | Q(license=ALL_RIGHTS_RESERVED) | Q(moderation_state__in=MOD_HIDDEN)

    assets = filter_and_sort_assets(
        filters,
        order,
        assets=Asset.objects.filter(visibility=PUBLIC),
        exc_q=exc_q,
    )

    return assets
