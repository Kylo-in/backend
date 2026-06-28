# apps/users/models.py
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

    phone_number = models.CharField(max_length=20, blank=True, null=True)
    phone_country_code = models.CharField(max_length=10, blank=True, null=True)

    auth_provider = models.CharField(
        max_length=20, choices=AUTH_PROVIDERS, default=AUTH_PROVIDER_EMAIL
    )
    google_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    # Google profile picture URL — populated from the ID token's `picture` claim
    # on signup and refreshed on each login. We deliberately don't accept user
    # uploads: keeping it pinned to Google means the avatar is always current
    # and we never have to manage object storage / cropping / moderation for
    # a feature that's nice-to-have, not core. Blank for email-signup users
    # who can fall back to initials in the UI.
    profile_picture_url = models.URLField(blank=True, max_length=512)

    # Account & Verification
    is_active = models.BooleanField(default=False)
    is_staff = models.BooleanField(default=False)
    is_email_verified = models.BooleanField(default=False)

    # Soft delete
    is_deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)

    # First login tracking
    is_first_login = models.BooleanField(default=True)

    # Active workspace (Phase 1). Which Organization the user is currently
    # operating in. NULL → their Personal workspace (own org). Set by the
    # workspace switcher. Global per user for now (not per-device); can move to
    # UserSession later if per-device switching is wanted. SET_NULL so deleting
    # an org never deletes the user.
    active_organization = models.ForeignKey(
        "Organization", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="active_for_users",
    )

    # -----------------------------------------------------------------
    # Onboarding (first-time setup flow)
    # -----------------------------------------------------------------
    # Captured via the multi-step OnboardingPage on first login. We gate
    # the /chatbots redirect on is_onboarded so users always finish the
    # flow at least once. Fields are optional at the model level so users
    # can revisit / partially fill — the serializer enforces what's required.
    is_onboarded = models.BooleanField(default=False)
    onboarding_completed_at = models.DateTimeField(null=True, blank=True)

    role = models.CharField(max_length=120, blank=True)
    company_name = models.CharField(max_length=255, blank=True)
    team_size = models.CharField(max_length=32, blank=True)
    business_type = models.CharField(max_length=120, blank=True)
    # Legacy single-goal field. The redesigned step 3 captures multiple goals
    # in `goals` (below); use_case is retained for backward compatibility and
    # any pre-redesign rows.
    use_case = models.TextField(blank=True)
    # Step 3 "What it should do" — one or more primary goals the bot should
    # handle (answer_faqs, capture_leads, order_support, …). JSON list since
    # the redesigned card grid is multi-select.
    goals = models.JSONField(default=list, blank=True)
    referral_source = models.CharField(max_length=64, blank=True)
    product_website = models.URLField(blank=True, max_length=512)

    # Step 4 of the redesigned onboarding ("Languages & scale"). Stored as
    # plain CharFields so we can present them as chips without a separate
    # lookup table — the set of valid values is owned by the frontend.
    primary_language = models.CharField(max_length=32, blank=True)
    monthly_volume_estimate = models.CharField(max_length=32, blank=True)
    # Step 3 "What it should do" captures one or more channels (website,
    # WhatsApp, Instagram, …). JSON list since the choice is multi-select.
    deployment_channels = models.JSONField(default=list, blank=True)

    # Two-Factor Authentication
    # FIX #4: Field was missing from the model entirely — all 2FA views were
    # using getattr(..., False) as a silent fallback, meaning writes would raise
    # ValueError on save(update_fields=["two_fa_enabled"]) and reads always
    # returned False regardless of intent.
    two_fa_enabled = models.BooleanField(default=False)

    # Notification preferences
    # Backed by PATCH /users/me/notifications/. Frontend toggles in
    # features/profile/sections/NotificationsSection.jsx map 1:1 to these.
    # Security alerts default True and are never disabled by the digest task;
    # the field still exists so the user can opt out of non-critical security
    # mail (future). Weekly digest is consumed by the Celery task in
    # apps/analytics/tasks.py.
    notif_security_alerts = models.BooleanField(default=True)
    notif_product_updates = models.BooleanField(default=True)
    notif_weekly_digest = models.BooleanField(default=True)
    notif_marketing = models.BooleanField(default=False)
    # Invoices, renewals and failed-payment alerts (Billing card in the UI).
    notif_billing_alerts = models.BooleanField(default=True)
    # Email me when one of my agents captures a new lead (Leads page).
    notif_new_leads = models.BooleanField(default=True)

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
        """Soft delete instead of actual delete."""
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
    

# -------------------------------------------------------------------
# Two-Factor Authentication OTP Token
# -------------------------------------------------------------------
class TwoFAOTPToken(BaseTokenModel):
    """OTP token for 2FA email verification at login."""

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="otp_tokens"
    )
    otp = models.CharField(max_length=6)

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + timedelta(minutes=15)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"2FA OTP for {self.user.email}"


# -------------------------------------------------------------------
# User Session — one row per active login (device).
# Powers the Profile ▸ Security "Active sessions" list. A stable `sid`
# claim is embedded in the JWT and carried through refresh rotation, so
# a request can be matched to its session and individual devices can be
# revoked. `jti` tracks the CURRENT refresh token (updated on rotation)
# so a revoke can also blacklist that exact token server-side.
# -------------------------------------------------------------------
class UserSession(models.Model):
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="sessions"
    )
    sid = models.CharField(max_length=64, unique=True, db_index=True)
    jti = models.CharField(max_length=255, blank=True, default="")
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default="")
    device = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen = models.DateTimeField(default=timezone.now)
    revoked = models.BooleanField(default=False)

    class Meta:
        ordering = ["-last_seen"]
        indexes = [
            models.Index(fields=["user", "revoked"]),
        ]

    def __str__(self):
        return f"{self.device or 'session'} ({self.user.email})"


# -------------------------------------------------------------------
# Organization (workspace / tenant) — Phase 1 of the platform plan.
#
# A workspace is the boundary every product scopes data to. In Phase 1 it is
# deliberately *anchored* 1:1 to its owner User: product data + billing stay
# keyed to that User (via account_owner), so introducing this entity is purely
# additive and changes no existing behaviour. Every user gets exactly one
# Organization (their "Personal" workspace); members of other workspaces are
# TeamMembership rows pointing at those orgs.
#
# The OneToOne on `owner` is intentional for now (one org per owner). It relaxes
# to a ForeignKey only if/when a user may own multiple orgs — an additive change.
# -------------------------------------------------------------------
class Organization(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="owned_organization",
        help_text="The billing/data anchor for this workspace (Phase 1: one org per owner).",
    )
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=140, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organizations"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["owner"])]

    def __str__(self):
        return self.name or str(self.id)


# -------------------------------------------------------------------
# Team membership — multi-user accounts.
# An account is owned by a single User (the `owner`). Other users can be
# added as `member`s with per-action permissions over the owner's chatbots.
#
# Phase 1 note: `member` is still a OneToOneField (a user is a member of at
# most one other workspace) — the relax to ForeignKey for multi-workspace is a
# later, separate migration step. `organization` is added now (nullable +
# backfilled) so the link exists before that swap.
# -------------------------------------------------------------------
class TeamMembership(models.Model):
    # Roles a member can hold. The Owner is the account User itself (not a
    # membership row), so "owner" isn't a value here. A role carries a default
    # set of chatbot permissions; the can_* booleans below may diverge from it
    # ("Custom"). See apps.users.services.team.ROLE_DEFAULT_PERMS.
    ROLE_ADMIN  = "admin"
    ROLE_EDITOR = "editor"
    ROLE_VIEWER = "viewer"
    ROLE_CHOICES = [
        (ROLE_ADMIN,  "Admin"),
        (ROLE_EDITOR, "Editor"),
        (ROLE_VIEWER, "Viewer"),
    ]

    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="team_members",
        help_text="The account owner this member belongs to."
    )
    # The workspace this membership belongs to (organization.owner == owner).
    # Backfilled by migration 0016; required now that every row is linked.
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="memberships",
        help_text="Workspace this membership grants access to.",
    )
    # Multi-workspace: a user can be a member of several workspaces, so this is
    # a ForeignKey (was OneToOne). Uniqueness is now per (organization, member)
    # — see Meta.constraints — so a user joins a given workspace at most once.
    member = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="team_memberships",
        help_text="The user who has been granted access to this workspace."
    )
    role = models.CharField(
        max_length=10, choices=ROLE_CHOICES, default=ROLE_EDITOR,
        help_text="Member's role. Sets the default chatbot permissions; the "
                  "can_* flags may override them (surfaced as 'Custom').",
    )
    can_create = models.BooleanField(default=False)
    can_edit = models.BooleanField(default=True)
    can_delete = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["owner"]),
            models.Index(fields=["member"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "member"],
                name="unique_member_per_workspace",
            ),
        ]

    def __str__(self):
        return f"{self.member.email} → {self.owner.email}"


# -------------------------------------------------------------------
# Pending team invite (Epic 2 / Epic 3).
#
# Models the invite lifecycle for emails that DON'T yet have a Kylo
# account, plus existing users who are invited via a tokenised link
# rather than added instantly. A PendingInvite holds the role + chatbot
# permissions chosen at invite time and a tokenised accept link.
#
# Lifecycle:  pending → accepted | declined | revoked, and pending → (expired)
# once expires_at passes. Acceptance turns the invite into a TeamMembership.
#
# Seat accounting: a `pending` invite that hasn't expired consumes a seat
# (see services.team.seat_usage), so members + live invites can't exceed the
# plan's seat count.
# -------------------------------------------------------------------
class PendingInvite(BaseTokenModel):
    STATUS_PENDING  = "pending"
    STATUS_ACCEPTED = "accepted"
    STATUS_DECLINED = "declined"
    STATUS_REVOKED  = "revoked"
    STATUS_CHOICES = [
        (STATUS_PENDING,  "Pending"),
        (STATUS_ACCEPTED, "Accepted"),
        (STATUS_DECLINED, "Declined"),
        (STATUS_REVOKED,  "Revoked"),
    ]

    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="sent_invites",
        help_text="The account owner whose workspace the invitee is joining.",
    )
    invited_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invites_created",
        help_text="The owner or admin who sent the invite (for the audit trail).",
    )
    email = models.EmailField(db_index=True)

    # Role + chatbot permissions captured at invite time. Mirror the
    # TeamMembership fields so acceptance is a straight copy. The can_* flags
    # may diverge from the role's defaults ("Custom").
    role = models.CharField(
        max_length=10, choices=TeamMembership.ROLE_CHOICES,
        default=TeamMembership.ROLE_EDITOR,
    )
    can_create = models.BooleanField(default=False)
    can_edit = models.BooleanField(default=True)
    can_delete = models.BooleanField(default=False)

    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True,
    )
    responded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["owner", "status"]),
            models.Index(fields=["email", "status"]),
        ]

    def save(self, *args, **kwargs):
        if not self.expires_at:
            self.expires_at = timezone.now() + getattr(
                settings, "TEAM_INVITE_TOKEN_LIFETIME", timedelta(days=14)
            )
        super().save(*args, **kwargs)

    # is_used (from BaseTokenModel) is set True once an invite is accepted,
    # declined or revoked so the link can never be replayed. is_valid() then
    # combines that with the expiry check.
    @property
    def is_expired(self):
        return timezone.now() >= self.expires_at

    @property
    def is_open(self):
        """A live, acceptable invite: still pending and not expired."""
        return self.status == self.STATUS_PENDING and not self.is_expired

    def __str__(self):
        return f"Invite {self.email} → {self.owner.email} ({self.status})"