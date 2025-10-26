from django.contrib.auth import get_user_model
from django.utils import timezone
from django.db import transaction
from django.conf import settings 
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
# Create separate views for login and signup

class GoogleLoginView(generics.GenericAPIView):
    """Google OAuth for existing users only"""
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
        
        # Check if user exists
        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"detail": "No account found. Please sign up first."},
                status=status.HTTP_404_NOT_FOUND
            )

        # Login existing user
        tokens = issue_jwt_for_user(user)
        return Response({
            "user": {"email": user.email, "full_name": user.full_name},
            "tokens": tokens
        })


class GoogleSignupView(generics.GenericAPIView):
    """Google OAuth for new user registration"""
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
        
        # Check if user already exists
        if User.objects.filter(email=email).exists():
            return Response(
                {"detail": "Account already exists. Please sign in instead."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Create new user
        user = User.objects.create(
            email=email,
            auth_provider=User.AUTH_PROVIDER_GOOGLE,
            google_id=info.get("sub"),
            full_name=info.get("name"),
            is_email_verified=True,
        )

        tokens = issue_jwt_for_user(user)
        return Response({
            "user": {"email": user.email, "full_name": user.full_name},
            "tokens": tokens
        }, status=status.HTTP_201_CREATED)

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

# -------------------------------------------------------------------
# First Login Complete
# -------------------------------------------------------------------
class FirstLoginCompleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        user.is_first_login = False
        user.save(update_fields=['is_first_login'])
        return Response({"detail": "First login marked complete."})