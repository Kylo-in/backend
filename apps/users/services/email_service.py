from django.core.mail import send_mail
from django.conf import settings


def send_password_reset_email(email: str, reset_url: str):
    subject = "Reset your Kylo account password"
    body = f"""
    Hi,
    
    You requested a password reset for your Kylo account.
    Click the link below to set a new password:
    {reset_url}
    
    If you didn’t request this, just ignore this email.
    
    – Kylo Team
    """
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)


def send_email_verification(email: str, verification_url: str):
    subject = "Verify your Kylo email address"
    body = f"""
    Hi,
    
    Please verify your email address by clicking the link below:
    {verification_url}
    
    This link will expire in 24 hours.
    
    – Kylo Team
    """
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
