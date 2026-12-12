from django_ratelimit.core import is_ratelimited
from ninja.throttling import AnonRateThrottle, AuthRateThrottle, BaseThrottle


throttle_rules = [
    AnonRateThrottle("600/h"),
    AuthRateThrottle("1000/h"),
]


class AssetDetailBurstThrottle(BaseThrottle):
    # One shared quota for the no-referrer client seen fetching hundreds of distinct assets.
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36"
    )

    def allow_request(self, request):
        if request.headers.get("User-Agent") != self.user_agent or request.headers.get("Referer"):
            return True

        return not is_ratelimited(
            request, group="asset_detail_burst", key="header:user-agent",
            rate="5/5s", method="GET", increment=True,
        )

    def wait(self):
        return 5
