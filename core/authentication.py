from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, AuthenticationFailed


class OptionalJWTAuthentication(JWTAuthentication):
    """JWT auth that treats a bad or expired token as "not logged in".

    Plain JWTAuthentication rejects the whole request with 401 when the token is
    expired, even on public endpoints like the product list. With this class an
    invalid token simply means an anonymous user: public views keep working, and
    protected views still return 401 through their permission classes (so the
    frontend can refresh the token and retry).
    """

    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except (InvalidToken, AuthenticationFailed):
            return None


# Keep the OpenAPI docs showing the "jwtAuth" Bearer scheme for this class.
from drf_spectacular.contrib.rest_framework_simplejwt import SimpleJWTScheme  # noqa: E402


class OptionalJWTScheme(SimpleJWTScheme):
    target_class = "core.authentication.OptionalJWTAuthentication"
