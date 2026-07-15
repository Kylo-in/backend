# apps/users/urls/auth.py
# FILE: apps/users/urls/auth.py

from django.urls import path
from rest_framework_simplejwt.views import TokenVerifyView
from apps.users.views.auth import (
    RegisterView,
    LoginView,
    LogoutView,
    CookieTokenRefreshView,
    GoogleLoginView,
    GoogleSignupView,
    PasswordResetRequestView,
    PasswordResetConfirmView,
    EmailVerificationView,
    FirstLoginCompleteView,
    TwoFAVerifyView,
    ImpersonateConsumeView,
)
# Public invite lookup / decline (Epic 3) live with the other pre-login,
# token-based flows even though the views are defined in views/profile.py.
from apps.users.views.profile import InviteInfoView, InviteDeclineView

urlpatterns = [
    # Registration & Login
    path("signup/",                 RegisterView.as_view(),              name="auth-signup"),
    path("login/",                  LoginView.as_view(),                 name="auth-login"),
    path("logout/",                 LogoutView.as_view(),                name="auth-logout"),

    # Google OAuth
    path("google/login/",           GoogleLoginView.as_view(),           name="auth-google-login"),
    path("google/signup/",          GoogleSignupView.as_view(),          name="auth-google-signup"),

    # Email Verification
    path("verify-email/",           EmailVerificationView.as_view(),     name="auth-verify-email"),

    # Password Reset
    path("password-reset/",         PasswordResetRequestView.as_view(),  name="auth-password-reset"),
    path("password-reset/confirm/", PasswordResetConfirmView.as_view(),  name="auth-password-reset-confirm"),

    # First Login
    path("first-login-complete/",   FirstLoginCompleteView.as_view(),    name="auth-first-login-complete"),

    # JWT
    path("token/refresh/",          CookieTokenRefreshView.as_view(),    name="auth-token-refresh"),
    path("token/verify/",           TokenVerifyView.as_view(),           name="auth-token-verify"),

    # Two-Factor Authentication
    path("2fa/verify/",             TwoFAVerifyView.as_view(),           name="auth-2fa-verify"),

    # Admin impersonation (token minted by the Django admin "Open in app" link)
    path("impersonate/",            ImpersonateConsumeView.as_view(),    name="auth-impersonate"),

    # Team invites (Epic 3) — public lookup + decline by token
    path("invite/",                 InviteInfoView.as_view(),            name="auth-invite-info"),
    path("invite/decline/",         InviteDeclineView.as_view(),         name="auth-invite-decline"),

]