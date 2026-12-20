from rest_framework.throttling import AnonRateThrottle


class MobileLoginThrottle(AnonRateThrottle):
    scope = "mobile_login"


class MobileMfaThrottle(AnonRateThrottle):
    scope = "mobile_mfa"


class MobileRefreshThrottle(AnonRateThrottle):
    scope = "mobile_refresh"
