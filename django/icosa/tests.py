from django.conf import settings
from django.http import HttpResponse
from django.test import Client, SimpleTestCase, override_settings
from django.urls import path


def session_page(request):
    return HttpResponse(request.session.get("label", "anonymous"))


urlpatterns = [path("session/", session_page)]


@override_settings(
    ROOT_URLCONF=__name__,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
    MIDDLEWARE=[
        middleware
        for middleware in settings.MIDDLEWARE
        if middleware.startswith(("django.middleware.cache.", "django.contrib.sessions.middleware."))
    ],
)
class PageCacheTests(SimpleTestCase):
    def test_session_page_is_not_shared_between_visitors(self):
        for label in ("first", None, "second"):
            client = Client()
            if label:
                session = client.session
                session["label"] = label
                session.save()
                client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
            self.assertContains(client.get("/session/"), label or "anonymous")
