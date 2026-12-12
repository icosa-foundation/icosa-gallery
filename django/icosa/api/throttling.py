from ninja.throttling import AnonRateThrottle, AuthRateThrottle


throttle_rules = [
    AnonRateThrottle("600/h"),
    AuthRateThrottle("1000/h"),
]
