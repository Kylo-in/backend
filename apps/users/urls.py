from django.urls import path
from .views import (
    RegisterView,
    LoginView,
    GoogleLoginView,      # New separate view
    GoogleSignupView,     # New separate view
    PasswordResetRequestView,
    PasswordResetConfirmView,
    EmailVerificationView,
    MeView,
    FirstLoginCompleteView  
)
from rest_framework_simplejwt.views import TokenRefreshView, TokenVerifyView


urlpatterns = [
    path("signup/", RegisterView.as_view(), name="signup"),
    path("login/", LoginView.as_view(), name="login"),
    
    # Separate Google endpoints
    path("google/login/", GoogleLoginView.as_view(), name="google-login"),
    path("google/signup/", GoogleSignupView.as_view(), name="google-signup"),
    
    path("password-reset/", PasswordResetRequestView.as_view(), name="password-reset"),
    path("password-reset/confirm/", PasswordResetConfirmView.as_view(), name="password-reset-confirm"),
    path("verify-email/", EmailVerificationView.as_view(), name="verify-email"),
    path("me/", MeView.as_view(), name="me"),
    path("first-login-complete/", FirstLoginCompleteView.as_view(), name="first-login-complete"),

    # JWT endpoints
    path("token/refresh/", TokenRefreshView.as_view(), name="token_refresh"),
    path("token/verify/", TokenVerifyView.as_view(), name="token_verify"),
]