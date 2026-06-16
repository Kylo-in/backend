# apps/users/services/otp_service.py
import random
from django.utils import timezone
from apps.users.models import TwoFAOTPToken


def generate_otp() -> str:
    """Generate a 6-digit OTP."""
    return str(random.randint(100000, 999999))


def create_otp_for_user(user) -> str:
    """
    Expire any existing unused OTPs for this user,
    then create a fresh one. Returns the OTP string.
    """
    # Invalidate all previous unexpired OTPs
    TwoFAOTPToken.objects.filter(
        user=user,
        is_used=False,
        expires_at__gt=timezone.now()
    ).update(is_used=True)

    otp = generate_otp()
    TwoFAOTPToken.objects.create(user=user, token=otp, otp=otp)
    return otp


def verify_otp_for_user(user, otp: str) -> bool:
    """
    Check the OTP is valid, unused, and not expired.
    Marks it as used on success.
    """
    token_obj = TwoFAOTPToken.objects.filter(
        user=user,
        otp=otp,
        is_used=False,
    ).first()

    if not token_obj or not token_obj.is_valid():
        return False

    token_obj.is_used = True
    token_obj.save(update_fields=["is_used"])
    return True