# apps/users/serializers/profile.py
# FILE: apps/users/serializers/profile.py

import phonenumbers
from phonenumbers import NumberParseException
from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError

from apps.users.models import TeamMembership
from apps.users.services.team import permissions_dict

User = get_user_model()


class TeamMemberSerializer(serializers.ModelSerializer):
    """One row in the account's team roster."""
    email       = serializers.EmailField(source="member.email", read_only=True)
    full_name   = serializers.CharField(source="member.full_name", read_only=True, allow_null=True)
    is_custom   = serializers.SerializerMethodField()
    last_active = serializers.SerializerMethodField()

    class Meta:
        model = TeamMembership
        fields = ["id", "email", "full_name", "role",
                  "can_create", "can_edit", "can_delete",
                  "is_custom", "last_active", "created_at"]
        read_only_fields = ["id", "email", "full_name", "is_custom", "last_active", "created_at"]

    def get_is_custom(self, obj):
        from apps.users.services.team import is_custom
        return is_custom(obj)

    def get_last_active(self, obj):
        u = obj.member
        return u.last_login.isoformat() if getattr(u, "last_login", None) else None


class UserSerializer(serializers.ModelSerializer):
    """
    Full read-only profile serializer — used by MeView.

    FIX #12: Added two_fa_enabled so the frontend gets full profile state
    in a single request instead of requiring a separate GET /me/2fa/ call
    on every page load.
    """

    # Account role + chatbot permissions so the frontend can gate nav/actions
    # (owners get everything; members are gated by their TeamMembership).
    team = serializers.SerializerMethodField()

    def get_team(self, obj):
        return permissions_dict(obj)

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "full_name",
            "phone_number",
            "phone_country_code",
            "is_email_verified",
            "auth_provider",
            "is_first_login",
            "two_fa_enabled",
            # Onboarding — frontend uses is_onboarded to decide whether
            # to gate the user into /onboarding or send them to /chatbots.
            # The captured fields are returned so a returning user can see
            # / edit their previous answers.
            "is_onboarded",
            "onboarding_completed_at",
            "role",
            "company_name",
            "team_size",
            "business_type",
            "use_case",
            "goals",
            "referral_source",
            "product_website",
            "primary_language",
            "monthly_volume_estimate",
            "deployment_channels",
            # Google profile picture URL. Empty string for email-signup users —
            # frontend falls back to initials when blank.
            "profile_picture_url",
            # Notification preferences — frontend NotificationsSection reads
            # the saved values directly off /me so toggles render in the right
            # state on first paint instead of flashing the defaults.
            "notif_security_alerts",
            "notif_product_updates",
            "notif_weekly_digest",
            "notif_marketing",
            "notif_billing_alerts",
            "notif_new_leads",
            # Team role + chatbot permissions (owner | member).
            "team",
        ]
        read_only_fields = fields  # MeView is read-only


class NotificationPreferencesSerializer(serializers.ModelSerializer):
    """
    PATCH /users/me/notifications/

    Whitelisted to the four notif_* booleans so users cannot accidentally
    flip is_staff or auth_provider through this endpoint. Partial updates are
    the norm — frontend toggles one field at a time.
    """

    class Meta:
        model = User
        fields = [
            "notif_security_alerts",
            "notif_product_updates",
            "notif_weekly_digest",
            "notif_marketing",
            "notif_billing_alerts",
            "notif_new_leads",
        ]


class UserSessionSerializer(serializers.Serializer):
    """
    One active login for the Active Sessions list. `is_current` marks the
    session that issued the request (matched by the `sid` JWT claim passed in
    via serializer context).
    """

    id = serializers.IntegerField(read_only=True)
    device = serializers.CharField(read_only=True)
    ip = serializers.IPAddressField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    last_seen = serializers.DateTimeField(read_only=True)
    is_current = serializers.SerializerMethodField()

    def get_is_current(self, obj):
        return obj.sid == self.context.get("current_sid")


class ProfileUpdateSerializer(serializers.ModelSerializer):
    phone_number = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    phone_country_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = User
        fields = ["full_name", "phone_number", "phone_country_code"]

    def validate_full_name(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError("Name cannot be empty.")
        stripped = value.strip()
        if len(stripped) > 255:
            raise serializers.ValidationError("Name cannot exceed 255 characters.")
        return stripped

    def validate(self, attrs):
        phone = attrs.get("phone_number")

        if not phone:
            attrs["phone_number"] = None
            attrs["phone_country_code"] = None
            return attrs

        full_number = phone if phone.startswith("+") else f"+{phone}"

        try:
            parsed = phonenumbers.parse(full_number, None)
        except NumberParseException:
            raise serializers.ValidationError({"phone_number": "Invalid phone number."})

        if not phonenumbers.is_valid_number(parsed):
            raise serializers.ValidationError(
                {"phone_number": "Invalid phone number for the selected country."}
            )

        attrs["phone_country_code"] = f"+{parsed.country_code}"
        attrs["phone_number"] = phonenumbers.format_number(
            parsed, phonenumbers.PhoneNumberFormat.NATIONAL
        )

        return attrs
    


class OnboardingSerializer(serializers.ModelSerializer):
    """
    POST /api/v1/users/me/onboarding/

    Writes the answers captured by the multi-step OnboardingPage on first
    login. The view sets is_onboarded=True and onboarding_completed_at on
    success — those are NOT user-writable here, since trusting the client
    to flip its own gating flag defeats the point of the flow.

    Required vs optional is enforced here, not in the model, so existing
    users created before the migration aren't blocked on backfill.
    """

    # Only full_name is strictly required — the redesigned flow surfaces a
    # "Skip for now" affordance on every step, so the rest are optional at
    # the API boundary. We still capture whatever the user provides.
    full_name = serializers.CharField(required=True, max_length=255)
    role = serializers.CharField(required=False, allow_blank=True, max_length=120)
    company_name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    team_size = serializers.CharField(required=False, allow_blank=True, max_length=32)
    business_type = serializers.CharField(required=False, allow_blank=True, max_length=120)
    use_case = serializers.CharField(required=False, allow_blank=True)
    goals = serializers.ListField(
        child=serializers.CharField(max_length=64),
        required=False,
        allow_empty=True,
    )
    referral_source = serializers.CharField(required=False, allow_blank=True, max_length=64)
    product_website = serializers.URLField(required=False, allow_blank=True, max_length=512)
    primary_language = serializers.CharField(required=False, allow_blank=True, max_length=32)
    monthly_volume_estimate = serializers.CharField(required=False, allow_blank=True, max_length=32)
    deployment_channels = serializers.ListField(
        child=serializers.CharField(max_length=32),
        required=False,
        allow_empty=True,
    )

    class Meta:
        model = User
        fields = [
            "full_name",
            "role",
            "company_name",
            "team_size",
            "business_type",
            "use_case",
            "goals",
            "referral_source",
            "product_website",
            "primary_language",
            "monthly_volume_estimate",
            "deployment_channels",
        ]

    def validate_full_name(self, value):
        stripped = (value or "").strip()
        if not stripped:
            raise serializers.ValidationError("Name cannot be empty.")
        return stripped


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password     = serializers.CharField(write_only=True, min_length=8)

    def validate(self, attrs):
        """
        All password logic lives here in validate() so we control the exact
        order of checks:
          1. Verify current_password first — no point running complexity checks
             if the user cannot prove ownership of the account.
          2. Reject if new == current (before hashing, fast string compare).
          3. Run Django AUTH_PASSWORD_VALIDATORS on new_password.  Passing
             user=user lets UserAttributeSimilarityValidator compare against
             email / full_name, which requires the user object.

        Doing complexity validation in validate_new_password() instead would
        run it before current_password is checked, giving attackers information
        about password quality without first proving identity.
        """
        user = self.context["request"].user

        # Step 1 — verify ownership
        if not user.check_password(attrs["current_password"]):
            raise serializers.ValidationError(
                {"current_password": "Current password is incorrect."}
            )

        # Step 2 — must actually change
        if attrs["current_password"] == attrs["new_password"]:
            raise serializers.ValidationError(
                {"new_password": "New password must differ from current password."}
            )

        # Step 3 — full complexity check via AUTH_PASSWORD_VALIDATORS
        try:
            validate_password(attrs["new_password"], user=user)
        except DjangoValidationError as e:
            raise serializers.ValidationError({"new_password": list(e.messages)})

        return attrs








