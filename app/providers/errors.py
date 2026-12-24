from __future__ import annotations

from typing import Any

NOT_FOUND = "Account not found."
UNAVAILABLE = "Profile data unavailable."
UNSUPPORTED = "Account type not supported by this source."
UPSTREAM = "Unable to retrieve profile."
NOT_CONFIGURED = "Instagram API not configured."
AUTH_REQUIRED = "Instagram authentication required. Check the server access token."
RATE_LIMITED = "Instagram API rate limit reached. Try again shortly."
NAME_SEARCH = "Search by username only. Profile-name search is not supported by this source."
LOGIN_SCOPE = (
    "Instagram Login access is limited to the connected account. "
    "Use Facebook Login credentials to look up other accounts."
)
OAUTH_FAILED = "Instagram authorization failed. Start the connection again."
NOT_ASSIGNED = (
    "This account has not been connected to InstaStoryGo. "
    "Only accounts shared with the app can be viewed."
)
SETUP_LOCKED = "Instagram connection setup is locked. Provide the setup key."


class ProfileError(Exception):
    code = "upstream"
    message = UPSTREAM
    http_status = 502

    def __init__(self, detail: str | None = None):
        self.detail = detail or ""
        super().__init__(self.message)


class AccountNotFound(ProfileError):
    code = "not_found"
    message = NOT_FOUND
    http_status = 404


class ProfileUnavailable(ProfileError):
    code = "unavailable"
    message = UNAVAILABLE
    http_status = 403


class UnsupportedAccount(ProfileError):
    code = "unsupported"
    message = UNSUPPORTED
    http_status = 422


class UpstreamFailure(ProfileError):
    code = "upstream"
    message = UPSTREAM
    http_status = 502


class AuthFailure(ProfileError):
    code = "auth"
    message = AUTH_REQUIRED
    http_status = 502


class LoginScopeLimited(ProfileError):
    code = "login_scope"
    message = LOGIN_SCOPE
    http_status = 403


class AccountNotAssigned(ProfileError):
    code = "not_assigned"
    message = NOT_ASSIGNED
    http_status = 403


class OAuthFailed(ProfileError):
    code = "oauth"
    message = OAUTH_FAILED
    http_status = 400


class SetupLocked(ProfileError):
    code = "oauth_locked"
    message = SETUP_LOCKED
    http_status = 403


class RateLimited(ProfileError):
    code = "rate_limited"
    message = RATE_LIMITED
    http_status = 429


class ProviderNotConfigured(ProfileError):
    code = "not_configured"
    message = NOT_CONFIGURED
    http_status = 503


class DiscoveryPermissionDenied(ProfileError):
    code = "permission"
    message = (
        "Business Discovery needs instagram_basic and instagram_manage_insights "
        "on a Facebook Login token."
    )
    http_status = 403


class NameSearchUnsupported(ProfileError):
    code = "name_search_unsupported"
    message = NAME_SEARCH
    http_status = 400


def classify_graph_error(status: int, payload: Any) -> ProfileError:
    """Map a Graph API error to the user-facing categories.

    Meta does not expose stable error codes for every Business Discovery case,
    so this combines HTTP status with the message text.
    """
    message = ""
    code: int | None = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "")
            raw_code = error.get("code")
            if isinstance(raw_code, int):
                code = raw_code
    low = message.lower()

    if status == 401 or code in (190, 102, 463, 467) or "access token" in low or "oauth" in low:
        return AuthFailure()
    if status == 429 or code in (4, 17, 32, 613) or "request limit" in low or "rate limit" in low:
        return RateLimited()
    if code == 803 or status == 404 or "nonexisting" in low or "does not exist" in low or "invalid user" in low:
        return AccountNotFound()
    if "unsupported request" in low or "not a business" in low or "business account" in low:
        return UnsupportedAccount()
    if code in (10, 200) or status == 403 or "permission" in low or "private" in low:
        return ProfileUnavailable()
    return UpstreamFailure()
