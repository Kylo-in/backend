# apps/users/serializers/auth.py
# FILE: apps/users/serializers/auth.py

from rest_framework import serializers
from django.contrib.auth import authenticate, get_user_model
from django.conf import settings
from apps.users.utils import is_disposable_email

User = get_user_model()


class RegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)

    class Meta:
        model = User
        fields = ["email", "full_name", "password"]

    def validate_email(self, value):
        value = value.strip().lower()
        extra = getattr(settings, "DISPOSABLE_EMAIL_DOMAINS", None)
        if is_disposable_email(value, extra_denylist=extra):
            raise serializers.ValidationError(
                "Please enter a valid personal email address."
            )
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("Email already registered.")
        return value

    def create(self, validated_data):
        password = validated_data.pop("password")
        user = User.objects.create_user(password=password, **validated_data)
        
        from apps.billing.services.gates_service import get_subscription
        get_subscription(user)
        
        return user


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        email = attrs["email"].lower()
        user = authenticate(email=email, password=attrs["password"])
        if not user:
            raise serializers.ValidationError("Invalid credentials.")
        if not user.is_active:
            raise serializers.ValidationError("Account is inactive.")
        if user.is_deleted:
            raise serializers.ValidationError("Account has been deleted.")
        attrs["user"] = user
        return attrs


class GoogleAuthSerializer(serializers.Serializer):
    id_token = serializers.CharField()


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return value.lower()


class PasswordResetConfirmSerializer(serializers.Serializer):
    token = serializers.CharField()
    new_password = serializers.CharField(min_length=8)


class EmailVerificationSerializer(serializers.Serializer):
    token = serializers.CharField()

