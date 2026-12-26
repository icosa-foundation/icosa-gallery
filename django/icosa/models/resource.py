from typing import Optional
from urllib.parse import urlparse

from django.core.cache import cache
from django.db import models
from django.db.models import Q

from .asset import Asset
from .common import (
    FILENAME_MAX_LENGTH,
    STORAGE_PREFIX,
)
from .helpers import (
    format_upload_path,
    get_cached_cors_allow_list,
)



def external_only_q(prefix: str = "") -> Q:
    """Resources with an external_url and no local file. `prefix` is the
    lookup path to the resource, e.g. "root_resource__"."""
    return Q(**{f"{prefix}external_url__gt": ""}) & (
        Q(**{f"{prefix}file": ""}) | Q(**{f"{prefix}file__isnull": True})
    )


def resource_cors_cache_key(resource_pk, cors_allow_list) -> str:
    """Cache key for Resource.is_cors_allowed. Shared with the code that
    clears it, since the value is cached with no expiry."""
    return f"resource_is_cors_allowed-{resource_pk}-{cors_allow_list}"

class Resource(models.Model):
    asset = models.ForeignKey(Asset, null=True, blank=False, on_delete=models.CASCADE)
    format = models.ForeignKey("Format", null=True, blank=True, on_delete=models.CASCADE)
    contenttype = models.CharField(max_length=255, null=True, blank=False)
    uploaded_file_path = models.CharField(max_length=FILENAME_MAX_LENGTH, null=True, blank=True)
    file = models.FileField(
        null=True,
        blank=True,
        max_length=FILENAME_MAX_LENGTH,
        upload_to=format_upload_path,
    )
    external_url = models.CharField(max_length=FILENAME_MAX_LENGTH, null=True, blank=True)
    hide_from_downloads = models.BooleanField(default=False)

    @property
    def url(self) -> Optional[str]:
        if self.file:
            url_str = f"{STORAGE_PREFIX}{self.file.name}"
            return url_str
        elif self.external_url:
            return self.external_url
        return None

    @property
    def internal_or_cors_url(self):
        if self.file:
            return self.file.url
        if self.is_cors_allowed:
            return self.external_url
        return None

    def get_base_path(self):
        if self.format is not None:
            return self.format.root_resource.get_base_path()
        else:
            # We are a root resource and so do not have a sub path
            if self.file:
                # XXX(james): This logic needs to be baked into a denormed field
                if "model_(GLTFupdated)" in self.file.name and self.external_url:
                    path_split = self.external_url.split("/")
                else:
                    path_split = self.file.name.split("/")
            elif self.external_url:
                path_split = self.external_url.split("/")
            else:
                return None
            return f'{"/".join(path_split[0:-1])}/'

    @property
    def relative_path(self):
        base_path = self.get_base_path()
        if base_path is None:
            return None
        if self.format is None:
            # We are a root resource and so do not have a sub path
            if self.file:
                return self.file.name.split("/")[-1]
            elif self.external_url:
                return self.external_url.split("/")[-1]
            else:
                return None

        if self.file:
            full_path = self.file.name
        elif self.external_url:
            full_path = self.external_url
        else:
            return None
        if full_path.startswith(base_path) and len(full_path) != len(base_path):
            return full_path[len(base_path):]
        else:
            return None

    @property
    def content_type(self):
        return self.file.content_type if self.file else self.contenttype

    @property
    def remote_host(self):
        if self.external_url:
            return urlparse(self.external_url).netloc
        else:
            return None

    @property
    def external_file_name(self):
        if self.external_url:
            return self.external_url.split("/")[-1]
        else:
            return None

    @property
    def extension(self):
        if self.external_url:
            return self.external_url.split(".")[-1]
        else:
            return self.file.name.split(".")[-1]

    @property
    def is_cors_allowed(self):
        return self.is_cors_allowed_for(get_cached_cors_allow_list())

    def is_cors_allowed_for(self, cors_allow_list):
        cache_key = resource_cors_cache_key(self.pk, cors_allow_list)

        is_allowed = cache.get(cache_key, None)

        if is_allowed is not None:
            return is_allowed

        # We got nothing back from the cache; let's compute the value.
        is_allowed = False
        remote_host = self.remote_host
        if remote_host is None:
            is_allowed = True
        elif remote_host is not None and self.file:
            is_allowed = True
        elif cors_allow_list:
            allowed_sources = tuple([x.strip() for x in cors_allow_list.split(",")])
            is_allowed = remote_host in allowed_sources
        cache.set(cache_key, is_allowed, None)  # No expiry
        return is_allowed
