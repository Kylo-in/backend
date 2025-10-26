# apps/users/utils.py
from datetime import timedelta
from django.conf import settings
from rest_framework_simplejwt.tokens import RefreshToken
from django.utils import timezone

def issue_jwt_for_user(user, response=None):
    refresh = RefreshToken.for_user(user)
    access_token = str(refresh.access_token)
    refresh_token = str(refresh)

    # If no response passed, just return tokens
    if response is None:
        return {"access": access_token, "refresh": refresh_token}

    # Otherwise set cookies securely
    access_expiry = timezone.now() + timedelta(minutes=5)
    refresh_expiry = timezone.now() + timedelta(days=7)

    response.set_cookie(
        key="access",
        value=access_token,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        expires=access_expiry,
    )

    response.set_cookie(
        key="refresh",
        value=refresh_token,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        expires=refresh_expiry,
    )

    return {"access": access_token, "refresh": refresh_token}