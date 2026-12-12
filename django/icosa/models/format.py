from pathlib import Path
from typing import List, Optional

from django.core.cache import cache
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .asset import Asset
from .common import FILENAME_MAX_LENGTH, STORAGE_PREFIX
from .helpers import get_cached_cors_allow_list
from .resource import Resource

ROLE_MAX_LENGTH = 255


class Format(models.Model):
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE)
    format_type = models.CharField(max_length=255)
    zip_archive_url = models.CharField(max_length=FILENAME_MAX_LENGTH, null=True, blank=True)
    triangle_count = models.PositiveIntegerField(null=True, blank=True)
    lod_hint = models.PositiveIntegerField(null=True, blank=True)
    role = models.CharField(
        max_length=ROLE_MAX_LENGTH,
        null=True,
        blank=True,
    )
    root_resource = models.ForeignKey(
        "Resource",
        null=True,
        blank=True,
        related_name="root_formats",
        on_delete=models.SET_NULL,
    )
    is_preferred_for_gallery_viewer = models.BooleanField(default=False)
    is_preferred_for_download = models.BooleanField(default=True)

    def add_root_resource(self, resource):
        if not resource.format:
            from icosa.api.exceptions import RootResourceException

            raise RootResourceException("Resource must have a format associated with it.")
        self.root_resource = resource
        resource.format = None
        resource.save()
        self.save()

    async def aadd_root_resource(self, resource):
        if not resource.format:
            from icosa.api.exceptions import RootResourceException

            raise RootResourceException("Resource must have a format associated with it.")
        self.root_resource = resource
        resource.format = None
        await resource.asave()
        await self.asave()

    def get_resources(self, query: Q = Q(), exclude_q: Optional[Q] = None):
        resources = self.resource_set.filter(query)
        if exclude_q is not None:
            resources = resources.exclude(exclude_q)
        if self.root_resource:
            # We can only union on another queryset, even though we just want one
            # instance.
            root_resource = Resource.objects.filter(pk=self.root_resource.pk)
            resources = resources.union(root_resource)
        return resources

    def get_all_resources(self, query: Q = Q()):
        return self.get_resources(query)

    def get_non_image_resources(self, query: Q = Q()):
        exclude_q = Q()
        for ext in [".png", ".jpg", ".jpeg"]:
            exclude_q |= Q(file__endswith=ext)
        return self.get_resources(query, exclude_q)

    def get_resource_data(self, resources: List[Resource]):
        local_files = []
        for r in resources:
            if not r.file:
                continue
            if r.uploaded_file_path:
                full_path = str(Path(r.uploaded_file_path).parent)
            else:
                full_path = ""
            local_files.append([f"{STORAGE_PREFIX}{r.file.name}", full_path])

        if all([x.is_cors_allowed and x.remote_host for x in resources]):
            external_files = [[x.external_url, ""] for x in resources if x.external_url]
            resource_data = {
                "files_to_zip": external_files + local_files,
            }
        elif all([x.file for x in resources]):
            resource_data = {"files_to_zip": local_files}
        else:
            resource_data = {}
        return resource_data

    def user_label(self):
        # If self.role is None, then we avoid a db lookup by returning early.
        if self.role is None:
            return self.format_type.lower()
        role_label = FormatRoleLabel.objects.filter(role_text=self.role).first()
        if role_label is None:
            return self.format_type.lower()
        return role_label.label

    @property
    def is_cors_allowed(self):
        return self.is_cors_allowed_for(get_cached_cors_allow_list())

    def _cors_resources(self):
        # A SQL union would discard the resources prefetched for asset lists.
        resources = list(self.resource_set.all())
        if self.root_resource:
            resources.append(self.root_resource)
        return resources

    def _cors_cache_key(self, resources, cors_allow_list):
        resource_pks = "-".join(str(x.pk) for x in resources)
        return f"format_is_cors_allowed-{self.pk}-{resource_pks}-{cors_allow_list}"

    @staticmethod
    def cached_cors_permissions(formats, cors_allow_list):
        keys = [fmt._cors_cache_key(fmt._cors_resources(), cors_allow_list) for fmt in formats]
        return cache.get_many(keys) if keys else {}

    def is_cors_allowed_for(self, cors_allow_list, permissions=None):
        resources = self._cors_resources()
        cache_key = self._cors_cache_key(resources, cors_allow_list)
        is_allowed = cache.get(cache_key) if permissions is None else permissions.get(cache_key)

        if is_allowed is not None:
            return is_allowed

        # We got nothing back from the cache; let's compute the value.
        disallowed_list = [not x.is_cors_allowed_for(cors_allow_list) for x in resources]
        is_disallowed = any(disallowed_list)

        # NOTE(james): Purely so I leave parsing double-negatives in my head until the very end.
        is_allowed = not is_disallowed
        cache.set(cache_key, is_allowed, None)  # No expiry
        return is_allowed

    class Meta:
        indexes = [
            models.Index(
                fields=[
                    "role",
                    "is_preferred_for_gallery_viewer",
                    "is_preferred_for_download",
                ]
            )
        ]


class FormatRoleLabel(models.Model):
    """This model is responsible for creating a user-facing label for a
    format's role. There is no requirement for these records to be filled in.
    User-facing format display implementations should either use a format's
    format_type, or a friendly version of role.

    See Format.user_label for an example of an implementation.
    """

    create_time = models.DateTimeField()
    update_time = models.DateTimeField(null=True, blank=True)
    role_text = models.CharField(max_length=ROLE_MAX_LENGTH)
    label = models.CharField(max_length=1024)

    def save(self, *args, **kwargs):
        update_timestamps = kwargs.pop("update_timestamps", True)
        now = timezone.now()
        if self._state.adding:
            self.create_time = now
        else:
            if update_timestamps:
                self.update_time = now
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.role_text} => {self.label}"
