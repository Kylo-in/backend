from django.contrib.auth import get_user_model
from django.utils import timezone
from django.db import transaction
from rest_framework import generics, status, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken
from .utils import issue_jwt_for_user

from .models import PasswordResetToken, EmailVerificationToken
from .serializers import (
    RegisterSerializer,
    LoginSerializer,
    GoogleAuthSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    EmailVerificationSerializer,
    UserSerializer,
)
from .tokens import generate_token_string
from .services.email_service import send_password_reset_email, send_email_verification
from .services.google_service import verify_google_id_token

User = get_user_model()

# -------------------------------------------------------------------
# Register
# -------------------------------------------------------------------
class RegisterView(generics.CreateAPIView):
    serializer_class = RegisterSerializer
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        token = generate_token_string()
        EmailVerificationToken.objects.create(user=user, token=token)

        verification_url = f"{request.build_absolute_uri('/verify-email')}?token={token}"
        send_email_verification(user.email, verification_url)

        response = Response(
            {
                "user": {"email": user.email, "full_name": user.full_name},
                "message": "Account created. Verification email sent.",
            },
            status=status.HTTP_201_CREATED,
        )

        # Attach secure cookies + return tokens
        tokens = issue_jwt_for_user(user, response)
        response.data["tokens"] = tokens

        return response

# -------------------------------------------------------------------
# Login
# -------------------------------------------------------------------
class LoginView(generics.GenericAPIView):
    serializer_class = LoginSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        user.last_login = timezone.now()
        user.last_login_ip = request.META.get("REMOTE_ADDR")
        user.save(update_fields=["last_login", "last_login_ip"])

        response = Response(
            {"user": {"email": user.email, "full_name": user.full_name}},
            status=status.HTTP_200_OK,
        )

        tokens = issue_jwt_for_user(user, response)
        response.data["tokens"] = tokens  # optional, for SPA clients

        return response


# -------------------------------------------------------------------
# Google Auth
# -------------------------------------------------------------------
class GoogleAuthView(generics.GenericAPIView):
    serializer_class = GoogleAuthSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        id_token_str = serializer.validated_data["id_token"]

        try:
            info = verify_google_id_token(id_token_str)
        except Exception:
            return Response({"detail": "Invalid Google token"}, status=400)

        email = info.get("email", "").lower()
        google_id = info.get("sub")
        name = info.get("name")

        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "auth_provider": User.AUTH_PROVIDER_GOOGLE,
                "google_id": google_id,
                "full_name": name,
                "is_email_verified": True,
            },
        )

        if not created and not user.google_id:
            user.google_id = google_id
            user.auth_provider = User.AUTH_PROVIDER_GOOGLE
            user.save()

        return Response(
            {
                "user": {"email": user.email, "full_name": user.full_name},
                "tokens": issue_jwt_for_user(user),
            }
        )


# -------------------------------------------------------------------
# Password Reset Request
# -------------------------------------------------------------------
class PasswordResetRequestView(generics.GenericAPIView):
    serializer_class = PasswordResetRequestSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"].lower()

        user = User.objects.filter(email=email, is_active=True).first()
        if user:
            token = generate_token_string()
            PasswordResetToken.objects.create(user=user, token=token)
            reset_link = f"{request.build_absolute_uri('/reset-password')}?token={token}"
            send_password_reset_email(email, reset_link)

        return Response(
            {"message": "If that email exists, a reset link has been sent."},
            status=status.HTTP_200_OK,
        )


# -------------------------------------------------------------------
# Password Reset Confirm
# -------------------------------------------------------------------
class PasswordResetConfirmView(generics.GenericAPIView):
    serializer_class = PasswordResetConfirmSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token_str = serializer.validated_data["token"]
        new_password = serializer.validated_data["new_password"]

        token_obj = PasswordResetToken.objects.filter(token=token_str, is_used=False).first()
        if not token_obj or not token_obj.is_valid():
            return Response({"detail": "Invalid or expired token."}, status=400)

        user = token_obj.user
        user.set_password(new_password)
        user.save()

        token_obj.is_used = True
        token_obj.save()

        return Response({"detail": "Password reset successful."})


# -------------------------------------------------------------------
# Email Verification
# -------------------------------------------------------------------
class EmailVerificationView(generics.GenericAPIView):
    serializer_class = EmailVerificationSerializer
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        token_str = serializer.validated_data["token"]

        token_obj = EmailVerificationToken.objects.filter(token=token_str, is_used=False).first()
        if not token_obj or not token_obj.is_valid():
            return Response({"detail": "Invalid or expired token."}, status=400)

        user = token_obj.user
        user.is_email_verified = True
        user.save(update_fields=["is_email_verified"])

        token_obj.is_used = True
        token_obj.save()

        return Response({"detail": "Email successfully verified."})



# -------------------------------------------------------------------
# Logout
# -------------------------------------------------------------------
class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        response = Response({"detail": "Logged out successfully."})
        response.delete_cookie("access")
        response.delete_cookie("refresh")
        return response
    


# -------------------------------------------------------------------
# Get Current User Info
# -------------------------------------------------------------------
class MeView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data)
