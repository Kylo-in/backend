# apps/users/services/otp_service.py
import secrets
from django.utils import timezone
from apps.users.models import TwoFAOTPToken


def generate_otp() -> str:
    """Generate a cryptographically-secure 6-digit OTP.

    Uses secrets (CSPRNG) rather than random (Mersenne Twister): the latter's
    output is predictable once enough values are observed, which would let an
    attacker forecast future 2FA codes. Zero-padded so values < 100000 keep
    six digits.
    """
    return f"{secrets.randbelow(1_000_000):06d}"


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