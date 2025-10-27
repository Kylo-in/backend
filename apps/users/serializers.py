from rest_framework import serializers
from django.contrib.auth import authenticate, get_user_model
from django.utils import timezone
from .models import PasswordResetToken, EmailVerificationToken
from .tokens import generate_token_string
from .utils import is_disposable_email
from django.conf import settings


User = get_user_model()


# ---------------------------
# Register Serializer
# ---------------------------
class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)

    class Meta:
        model = User
        fields = ["email", "full_name", "password"]

    def validate_email(self, value):
        value = value.strip().lower()

        # Block disposable domains
        extra = getattr(settings, "DISPOSABLE_EMAIL_DOMAINS", None)
        if is_disposable_email(value, extra_denylist=extra):
            raise serializers.ValidationError("Please enter a valid personal email address.")

        # Existing email check
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("Email already registered.")
        return value

    def create(self, validated_data):
        password = validated_data.pop("password")
        user = User.objects.create_user(password=password, **validated_data)
        return user


# ---------------------------
# Login Serializer
# ---------------------------
class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        email = attrs.get("email").lower()
        password = attrs.get("password")
        user = authenticate(email=email, password=password)

        if not user:
            raise serializers.ValidationError("Invalid credentials.")
        if not user.is_active:
            raise serializers.ValidationError("Account is inactive.")
        if user.is_deleted:
            raise serializers.ValidationError("Account has been deleted.")
        attrs["user"] = user
        return attrs


# ---------------------------
# Google Auth Serializer
# ---------------------------
class GoogleAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField()


# ---------------------------
# Password Reset Serializers
# ---------------------------
class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        value = value.lower()
        if not User.objects.filter(email=value, is_active=True).exists():
            # Don't reveal that user doesn't exist
            return value
        return value


class PasswordResetConfirmSerializer(serializers.Serializer):
    token = serializers.CharField()
    new_password = serializers.CharField(min_length=8)


# ---------------------------
# Email Verification Serializer
# ---------------------------
class EmailVerificationSerializer(serializers.Serializer):
    token = serializers.CharField()


# ---------------------------
# User Serializer
# ---------------------------
class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["id", "email", "full_name", "is_email_verified", "auth_provider", "is_first_login"]