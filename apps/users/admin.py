# apps/users/admin.py
import secrets

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.core import signing
from django.http import HttpResponseForbidden, HttpResponseRedirect
from django.urls import path, reverse
from django.utils.html import format_html
from .models import User, PasswordResetToken, EmailVerificationToken, TwoFAOTPToken


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["-created_at"]

    list_display = (
        "email", "full_name", "auth_provider", "is_active",
        "is_email_verified", "two_fa_enabled", "is_deleted", "created_at",
        "open_in_app",
    )
    list_filter = (
        "is_active", "is_staff", "is_superuser",
        "auth_provider", "is_email_verified", "two_fa_enabled",
        "is_deleted", "is_first_login"
    )
    search_fields = ("email", "full_name", "google_id", "phone_number")

    fieldsets = (
        ("Account Info", {
            "fields": ("email", "full_name", "password")
        }),
        ("Contact", {
            "fields": ("phone_number", "phone_country_code")
        }),
        ("Authentication", {
            "fields": ("auth_provider", "google_id")
        }),
        ("Permissions", {
            "fields": (
                "is_active", "is_staff", "is_superuser",
                "is_email_verified", "two_fa_enabled",
                "groups", "user_permissions"
            )
        }),
        ("Status Flags", {
            "fields": ("is_first_login", "is_deleted", "deleted_at")
        }),
        ("Tracking", {
            "fields": ("last_login", "last_login_ip", "last_login_device")
        }),
        ("Timestamps", {
            "fields": ("created_at", "updated_at")
        }),
    )

    add_fieldsets = (
        ("Create User", {
            "classes": ("wide",),
            "fields": (
                "email", "full_name", "password1", "password2",
                "auth_provider", "is_active", "is_email_verified"
            ),
        }),
    )

    readonly_fields = (
        "created_at", "updated_at", "last_login", "deleted_at"
    )

    # ── "Open in app" — impersonate the user on the frontend ─────────────────
    # Superuser-only. Mints a short-lived (60s), single-use signed token and
    # redirects to FRONTEND_URL/impersonate?token=…  The frontend exchanges it
    # for a JWT session via POST /api/v1/auth/impersonate/.

    @admin.display(description="App")
    def open_in_app(self, obj):
        if obj.is_deleted or not obj.is_active:
            return "—"
        url = reverse("admin:users_user_impersonate", args=[obj.pk])
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">Open in app ↗</a>', url
        )

    def get_urls(self):
        custom = [
            path(
                "<path:user_id>/impersonate/",
                self.admin_site.admin_view(self.impersonate_view),
                name="users_user_impersonate",
            ),
        ]
        return custom + super().get_urls()

    def impersonate_view(self, request, user_id):
        if not request.user.is_superuser:
            return HttpResponseForbidden("Superuser access required.")

        user = User.objects.filter(pk=user_id, is_active=True, is_deleted=False).first()
        if not user:
            return HttpResponseForbidden("User not found or inactive.")

        from apps.users.views.auth import IMPERSONATION_SALT

        token = signing.dumps(
            {"uid": str(user.pk), "by": str(request.user.pk), "nonce": secrets.token_urlsafe(16)},
            salt=IMPERSONATION_SALT,
        )
        frontend = getattr(settings, "FRONTEND_URL", "http://localhost:1111").rstrip("/")
        return HttpResponseRedirect(f"{frontend}/impersonate?token={token}")


@admin.register(PasswordResetToken)
class PasswordResetTokenAdmin(admin.ModelAdmin):
    list_display  = ("user", "token", "is_used", "expires_at", "created_at")
    list_filter   = ("is_used",)
    search_fields = ("user__email", "token")
    readonly_fields = ("created_at",)


@admin.register(EmailVerificationToken)
class EmailVerificationTokenAdmin(admin.ModelAdmin):
    list_display  = ("user", "token", "is_used", "expires_at", "created_at")
    list_filter   = ("is_used",)
    search_fields = ("user__email", "token")
    readonly_fields = ("created_at",)


@admin.register(TwoFAOTPToken)
class TwoFAOTPTokenAdmin(admin.ModelAdmin):
    list_display  = ("user", "otp", "token", "is_used", "expires_at", "created_at")
    list_filter   = ("is_used",)
    search_fields = ("user__email", "otp")
    readonly_fields = ("created_at",)