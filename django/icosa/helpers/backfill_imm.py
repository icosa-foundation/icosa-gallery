"""Batched, idempotent backfill of IMM format and asset triangle counts."""

import logging
from pathlib import Path

from django.db import transaction
from django.db.models import Q
import requests

from icosa.helpers.imm import read_imm_triangle_count_from_file, read_imm_triangle_count_from_url
from icosa.models import Asset, Format


logger = logging.getLogger(__name__)
MISSING_TRIANGLE_COUNT = Q(triangle_count__isnull=True) | Q(triangle_count=0)


def missing_imm_formats():
    return Format.objects.filter(format_type="IMM").filter(MISSING_TRIANGLE_COUNT)


def _read_resource(resource, session):
    if resource.file:
        try:
            local_path = resource.file.path
        except NotImplementedError:
            local_path = None
        if local_path and Path(local_path).is_file():
            with open(local_path, "rb") as stream:
                return read_imm_triangle_count_from_file(stream)
    if not resource.url:
        raise ValueError("IMM root resource has no file or URL")
    return read_imm_triangle_count_from_url(resource.url, session)


def backfill_imm_triangle_counts(format_ids, dry_run=False, verbose=False):
    stats = {"updated": 0, "would_update": 0, "missing": 0, "errors": 0}
    formats = missing_imm_formats().filter(pk__in=format_ids).select_related("root_resource").order_by("pk")
    with requests.Session() as session:
        for fmt in formats:
            try:
                if fmt.root_resource is None:
                    raise ValueError("IMM format has no root resource")
                triangles = _read_resource(fmt.root_resource, session)
            except (OSError, ValueError, requests.RequestException) as exc:
                stats["errors"] += 1
                logger.warning("[IMM_TRIANGLE_BACKFILL] Format %s: %s", fmt.pk, exc)
                if verbose:
                    print(f"Format {fmt.pk}: {exc}")
                continue
            if triangles is None:
                stats["missing"] += 1
                if verbose:
                    print(f"Format {fmt.pk}: no positive Performa triangle count")
                continue
            if dry_run:
                stats["would_update"] += 1
            else:
                with transaction.atomic():
                    # Serialize updates to different formats of the same asset.
                    # Network requests happen before acquiring this row lock.
                    asset = Asset.objects.select_for_update().get(pk=fmt.asset_id)
                    updated = missing_imm_formats().filter(pk=fmt.pk).update(triangle_count=triangles)
                    if not updated:
                        continue  # Another worker already filled this format.
                    asset.denorm_triangle_count()
                    asset.save(
                        update_fields=["triangle_count"],
                        bypass_custom_logic=True,
                        bypass_moderation_logging=True,
                    )
                stats["updated"] += 1
            if verbose:
                action = "Would update" if dry_run else "Updated"
                print(f"{action} format {fmt.pk}, asset {fmt.asset_id}: {triangles} triangles")
    logger.info("[IMM_TRIANGLE_BACKFILL] Batch ending at format %s: %s", max(format_ids, default=0), stats)
    return stats
