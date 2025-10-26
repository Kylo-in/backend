from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin, BaseUserManager
from django.db import models
from django.utils import timezone
from django.conf import settings
from datetime import timedelta
import uuid


# -------------------------------------------------------------------
# Custom User Manager
# -------------------------------------------------------------------
class UserManager(BaseUserManager):
    """Manager for custom user model with email login."""

    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError("Email is required")

        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)

        if password:
            user.set_password(password)
        else:
            # Allow passwordless accounts for Google OAuth users
            user.set_unusable_password()

        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if not password:
            raise ValueError("Superusers must have a password")

        return self.create_user(email, password, **extra_fields)


# -------------------------------------------------------------------
# User Model
# -------------------------------------------------------------------
class User(AbstractBaseUser, PermissionsMixin):
    """Custom user model supporting email login & social auth."""

    AUTH_PROVIDER_EMAIL = "email"
    AUTH_PROVIDER_GOOGLE = "google"
    AUTH_PROVIDERS = [
        (AUTH_PROVIDER_EMAIL, "Email"),
        (AUTH_PROVIDER_GOOGLE, "Google"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True, db_index=True)
    full_name = models.CharField(max_length=255, blank=True)

    auth_provider = models.CharField(
        max_length=20, choices=AUTH_PROVIDERS, default=AUTH_PROVIDER_EMAIL
    )
    google_id = models.CharField(max_length=255, blank=True, null=True, unique=True)

    # Account & Verification
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    is_email_verified = models.BooleanField(default=False)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    # First login tracking 
    is_first_login = models.BooleanField(default=True)  # 👈 Add this field

    # Tracking
    last_login_ip = models.GenericIPAddressField(null=True, blank=True)
    last_login_device = models.CharField(max_length=255, blank=True, null=True)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "users"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["email", "auth_provider"], name="unique_user_provider"
            )
        ]
        indexes = [
            models.Index(fields=["email"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return self.email

    def get_full_name(self):
        return self.full_name or self.email

    def get_short_name(self):
        return self.email.split("@")[0]

    def delete(self, using=None, keep_parents=False):
        """Soft delete instead of actual delete"""
        self.is_deleted = True
        self.deleted_at = timezone.now()
        self.is_active = False
        self.save(update_fields=["is_deleted", "deleted_at", "is_active"])


# -------------------------------------------------------------------
# Base Token Model (Reusable Abstract)
# -------------------------------------------------------------------
class BaseTokenModel(models.Model):
    """Abstract base for token models (password reset, email verification, etc.)"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    token = models.CharField(max_length=100, unique=True, db_index=True)
    is_used = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True
        ordering = ["-created_at"]

    def is_valid(self):
        """Check token validity."""
        return not self.is_used and timezone.now() < self.expires_at


# -------------------------------------------------------------------
# Password Reset Token
# -------------------------------------------------------------------
class PasswordResetToken(BaseTokenModel):
    """Stores tokens for user password reset."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reset_tokens")

    def save(self, *args, **kwargs):
        """Automatically set expiry time if not provided."""
        if not self.expires_at:
            self.expires_at = timezone.now() + getattr(
                settings, "PASSWORD_RESET_TOKEN_LIFETIME", timedelta(hours=2)
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Password reset token for {self.user.email}"


# -------------------------------------------------------------------
# Email Verification Token
# -------------------------------------------------------------------
class EmailVerificationToken(BaseTokenModel):
    """Stores tokens for verifying user emails."""

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="verification_tokens"
    )

    def save(self, *args, **kwargs):
        """Automatically set expiry time if not provided."""
        if not self.expires_at:
            self.expires_at = timezone.now() + getattr(
                settings, "EMAIL_VERIFICATION_TOKEN_LIFETIME", timedelta(days=1)
            )
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Email verification token for {self.user.email}"
