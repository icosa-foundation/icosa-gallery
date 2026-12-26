"""Private, file-backed recovery records for external format localization."""

import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.files import locks
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from icosa.models import Asset, Format, Resource
from icosa.models.helpers import get_cached_cors_allow_list
from icosa.models.format import ExternalResourceLocalizeException, clear_cors_cache


def timestamp():
    return timezone.now().isoformat()


def write_json(path, data):
    # Flush the replacement and its directory entry before the DB can commit.
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise CommandError(f"Cannot read localization history {path}: {exc}") from exc


def new_batch():
    path = Path(settings.LOCALIZATION_HISTORY_DIR) / uuid4().hex
    path.mkdir(mode=0o700, parents=True)
    write_json(path / "batch.json", {"version": 1, "batch_id": path.name, "created_at": timestamp()})
    return path


def batch_path(batch_id):
    if not re.fullmatch("[0-9a-f]{32}", batch_id):
        raise CommandError(f"Invalid localization batch ID: {batch_id}")
    path = Path(settings.LOCALIZATION_HISTORY_DIR) / batch_id
    metadata = read_json(path / "batch.json")
    if metadata.get("version") != 1 or metadata.get("batch_id") != batch_id:
        raise CommandError(f"Invalid or unsupported localization history: {batch_id}")
    return path


@contextmanager
def writer_lock(batch, *, undo=False):
    # Serialize writers across batches so two processes can't upload into the
    # same apparently empty prefix. Don't hold a DB transaction during I/O.
    with (batch.parent / ".writer.lock").open("a") as lock:
        if not locks.lock(lock, locks.LOCK_EX | (locks.LOCK_NB if undo else 0)):
            raise CommandError("Localization writer busy. Retry after the current format finishes.")
        yield


def snapshot(fmt, resources):
    return {
        "asset_id": fmt.asset_id,
        "root_resource_id": fmt.root_resource_id,
        "format_type": fmt.format_type,
        "zip_archive_url": fmt.zip_archive_url,
        "resources": [
            {
                "id": r.pk, "asset_id": r.asset_id, "format_id": r.format_id,
                "file": r.file.name, "external_url": r.external_url, "uploaded_file_path": r.uploaded_file_path,
            }
            for r in sorted(resources, key=lambda r: r.pk)
        ],
    }


def load_state(format_id, asset_id, *, lock=True):
    def rows(model):
        return model.objects.select_for_update() if lock else model.objects.all()

    asset = rows(Asset).get(pk=asset_id)
    fmt = rows(Format).get(pk=format_id, asset_id=asset_id)
    resources = list(rows(Resource).filter(Q(format_id=format_id) | Q(pk=fmt.root_resource_id)).order_by("pk"))
    return asset, fmt, resources


def format_compatible(fmt, resources):
    # The transaction may contain file changes invisible to cached permissions.
    if not fmt.root_resource_id:
        return False
    allow_list = get_cached_cors_allow_list()
    return all(r.check_cors(allow_list) for r in resources)


class History:
    def __init__(self, batch, format_id):
        self.batch = batch
        self.format_id = format_id
        self.path = batch / f"format-{format_id}.json"
        self.data = read_json(self.path) if self.path.exists() else {
            "batch_id": batch.name, "format_id": format_id,
        }
        if self.data["batch_id"] != batch.name or self.data["format_id"] != format_id:
            raise CommandError(f"History ID mismatch in {self.path}")

    def save(self, status, **fields):
        data = {**self.data, "status": status, "updated_at": timestamp(), **fields}
        write_json(self.path, data)
        self.data = data

    def start(self, fmt, resources):
        # A prepared attempt only restarts when the database still matches
        # its original snapshot. Keep its files traceable across retries.
        retained = self.data.get("retained_uploads", [])
        if self.data.get("status") == "prepared":
            retained = [*retained, *self.data["uploaded_files"]]
        self.save(
            "running", started_at=timestamp(), error=None, asset_id=fmt.asset_id,
            retained_uploads=retained, uploaded_files=[],
            before=snapshot(fmt, resources), compatible_before=fmt.asset.is_viewer_compatible,
        )

    def check_before_write(self):
        self.asset, current, resources = load_state(self.format_id, self.data["asset_id"])
        if snapshot(current, resources) != self.data["before"]:
            raise ExternalResourceLocalizeException("Format or resources changed during localization")
        # Only the preferred format should change this asset-wide flag. Other
        # formats in the same batch may be undone in a different order.
        preferred = self.asset.preferred_viewer_format
        self.calculated_before = format_compatible(current, resources) if preferred == current else None

    def prepare(self, fmt, resources, uploaded):
        after = snapshot(fmt, resources)
        if after == self.data["before"]:
            return
        linked = {
            new["file"] for old, new in zip(self.data["before"]["resources"], after["resources"], strict=True)
            if new["file"] and not old["file"] and new["file"] not in uploaded
        }
        compatible = self.asset.is_viewer_compatible
        if self.calculated_before is not None:
            compatible = format_compatible(fmt, resources)
            Asset.objects.filter(pk=self.asset.pk).update(is_viewer_compatible=compatible)
        self.save(
            "prepared", after=after, uploaded_files=uploaded,
            linked_files=sorted(linked),
            compatible_before=self.asset.is_viewer_compatible,
            calculated_before=self.calculated_before,
            compatible_after=compatible,
        )

    def run(self):
        # A delayed Huey retry must never reapply an undone batch.
        if (self.batch / "closed.json").exists() or self.data.get("status") in ("succeeded", "skipped"):
            return 0
        if self.data.get("status") == "prepared":
            # The process may have exited between DB commit and finalizing the file.
            with transaction.atomic():
                _, fmt, resources = load_state(self.format_id, self.data["asset_id"])
                current = snapshot(fmt, resources)
                if current == self.data["after"]:
                    clear_cors_cache(fmt, resources)
                    self.save("succeeded", error=None)
                    return 0
                if current != self.data["before"]:
                    raise ExternalResourceLocalizeException("Unresolved changes after interrupted localization")
        try:
            fmt = Format.objects.select_related("asset", "root_resource").get(pk=self.format_id)
            localized = fmt.localize_external_resources(history=self)
        except Exception as exc:
            # A cache failure can occur *after* commit. Preserve both snapshots.
            status = "prepared" if self.data.get("status") == "prepared" else "failed"
            self.save(status, error=str(exc))
            raise
        self.save("succeeded" if self.data["status"] == "prepared" else "skipped")
        return len(localized)

    def restore_compatibility(self, asset):
        if asset.is_viewer_compatible != self.data["compatible_after"]:
            return  # A subsequent edit changed the flag.
        if "calculated_before" in self.data and self.data["calculated_before"] is None:
            return  # This format did not own the flag.
        preferred = asset.preferred_viewer_format
        if not preferred or preferred.pk != self.format_id:
            return  # Another format is now preferred.
        calculated = format_compatible(preferred, preferred._cors_resources())
        # The saved gallery flag can legitimately differ from the stricter
        # localization check. Restore it if the original resources still have
        # the same permissions. Older histories only support recalculation.
        if calculated == self.data.get("calculated_before"):
            calculated = self.data["compatible_before"]
        Asset.objects.filter(pk=asset.pk).update(is_viewer_compatible=calculated)

    def undo(self, dry_run):
        status = self.data["status"]
        if status not in ("succeeded", "prepared", "undoing"):
            return False
        with transaction.atomic():
            asset, fmt, resources = load_state(self.format_id, self.data["asset_id"], lock=not dry_run)
            current = snapshot(fmt, resources)
            before = self.data["before"]
            if current == before and status in ("prepared", "undoing"):
                # Original commit rolled back or an interrupted undo already committed.
                if not dry_run:
                    clear_cors_cache(fmt, resources)
                    self.save("undone" if status == "undoing" else "failed")
                return False
            if current != self.data["after"]:
                raise ExternalResourceLocalizeException("Format or resources changed since localization")
            if [r["id"] for r in before["resources"]] != [r["id"] for r in current["resources"]]:
                raise CommandError(f"Inconsistent resource IDs in {self.path}")
            if dry_run:
                return True
            self.save("undoing")
            for old, new in zip(before["resources"], current["resources"], strict=True):
                if old != new:
                    Resource.objects.filter(pk=old["id"]).update(
                        file=old["file"], external_url=old["external_url"], uploaded_file_path=old["uploaded_file_path"],
                    )
            Format.objects.filter(pk=fmt.pk).update(zip_archive_url=before["zip_archive_url"])
            self.restore_compatibility(asset)
        clear_cors_cache(fmt, resources)
        self.save("undone", undone_at=timestamp())
        return True
