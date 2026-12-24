from dal import autocomplete

from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from icosa.models import Asset, AssetOwner, Tag


@method_decorator(never_cache, name="dispatch")
class TagAutocomplete(autocomplete.Select2QuerySetView):
    # TODO(james) The better way to solve this would be to give all new signups
    # the correct permissions in the first place.
    def has_add_permission(self, request):
        # If the user has permission anyway, return True
        default_permission = super().has_add_permission(request)
        if default_permission:
            return default_permission

        # Otherwise, use our custom rules to see if they still have permission
        user = self.request.user
        if user.is_anonymous:
            return False
        # If the user has asset owners, they are allowed to create tags
        return bool(AssetOwner.objects.filter(django_user=user).count())

    def create_object(self, text):
        name = text.strip()

        tag, created = Tag.objects.get_or_create(name=name)

        return tag

    def get_queryset(self):
        user = self.request.user
        owners = AssetOwner.objects.none()
        no_tags = Tag.objects.none()

        if user.is_anonymous:
            return no_tags

        if user.is_superuser:
            qs = Tag.objects.all()
        else:
            try:
                owners = AssetOwner.objects.filter(django_user=user)
            except AssetOwner.DoesNotExist:
                return no_tags

            asset_tags = list(
                set(
                    Asset.objects.filter(owner__in=owners).values_list(
                        "tags",
                        flat=True,
                    )
                )
            )

            if not asset_tags:
                return no_tags

            qs = Tag.objects.filter(pk__in=asset_tags)
        if self.q:
            qs = qs.filter(name__istartswith=self.q)
        return qs
