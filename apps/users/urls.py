from django.urls import path
from .views import (
    RegisterView,
    LoginView,
    GoogleAuthView,
    PasswordResetRequestView,
    PasswordResetConfirmView,
    EmailVerificationView,
    MeView
)
from rest_framework_simplejwt.views import TokenRefreshView, TokenVerifyView


urlpatterns = [
    path("signup/", RegisterView.as_view(), name="signup"),
    path("login/", LoginView.as_view(), name="login"),
    path("google/", GoogleAuthView.as_view(), name="google-auth"),
    path("password-reset/", PasswordResetRequestView.as_view(), name="password-reset"),
    path("password-reset/confirm/", PasswordResetConfirmView.as_view(), name="password-reset-confirm"),
    path("verify-email/", EmailVerificationView.as_view(), name="verify-email"),
    path("me/", MeView.as_view(), name="me"),

     # Add JWT endpoints here
    path("token/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("token/verify/", TokenVerifyView.as_view(), name="token_verify"),

]
