# apps/users/admin.py
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import User, PasswordResetToken, EmailVerificationToken, TwoFAOTPToken


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["-created_at"]

    list_display = (
        "email", "full_name", "auth_provider", "is_active",
        "is_email_verified", "two_fa_enabled", "is_deleted", "created_at"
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