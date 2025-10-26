from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from .models import User, PasswordResetToken, EmailVerificationToken


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """Custom admin panel for the User model"""

    ordering = ["-created_at"]
    list_display = ("email", "full_name", "auth_provider", "is_active", "is_email_verified", "created_at")
    list_filter = ("is_active", "is_staff", "is_superuser", "auth_provider")
    search_fields = ("email", "full_name", "google_id")

    fieldsets = (
        ("Account Info", {
            "fields": ("email", "full_name", "password")
        }),
        ("Authentication", {
            "fields": ("auth_provider", "google_id")
        }),
        ("Permissions", {
            "fields": ("is_active", "is_staff", "is_superuser", "is_email_verified", "groups", "user_permissions")
        }),
        ("Timestamps", {
            "fields": ("last_login", "created_at", "updated_at")
        }),
        ("Security Tracking", {
            "fields": ("last_login_ip", "last_login_device")
        }),
    )

    add_fieldsets = (
        ("Create User", {
            "classes": ("wide",),
            "fields": ("email", "full_name", "password1", "password2", "auth_provider"),
        }),
    )

    readonly_fields = ("created_at", "updated_at", "last_login", "deleted_at")


@admin.register(PasswordResetToken)
class PasswordResetTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "token", "is_used", "expires_at", "created_at")
    list_filter = ("is_used",)
    search_fields = ("user__email", "token")
    readonly_fields = ("created_at",)


@admin.register(EmailVerificationToken)
class EmailVerificationTokenAdmin(admin.ModelAdmin):
    list_display = ("user", "token", "is_used", "expires_at", "created_at")
    list_filter = ("is_used",)
    search_fields = ("user__email", "token")
    readonly_fields = ("created_at",)
