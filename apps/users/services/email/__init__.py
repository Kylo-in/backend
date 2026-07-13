"""
Kylo Email System
-----------------
Usage:
    from services.emails import send_email_verification, send_welcome_email, ...

Adding a new email:
    1. Create services/emails/templates/your_email.py with a class extending BaseEmailService
    2. Add a send_* convenience function below
    3. Export it from this file
"""

from django.conf import settings

from .templates import (
    EmailVerificationEmail,
    PasswordResetEmail,
    PasswordChangedEmail,
    WelcomeEmail,
    ChatbotCreatedEmail,
    NewLeadEmail,
    ContactFormAdminEmail,
    ContactFormUserEmail,
    TwoFAOTPEmail,
    WeeklyDigestEmail,
    TeamInviteEmail,
    BillingReceiptEmail,
    BillingPaymentFailedEmail,
    BillingSubscriptionEndedEmail,
    BillingUpgradeEmail,
    BillingRenewalReminderEmail,
    BillingCardExpiryEmail,
)


def send_email_verification(email: str, verification_url: str, full_name: str = "") -> bool:
    return EmailVerificationEmail().send(email, verification_url, full_name)


def send_password_reset_email(email: str, reset_url: str) -> bool:
    return PasswordResetEmail().send(email, reset_url)


def send_password_changed_notification(email: str, full_name: str) -> bool:
    return PasswordChangedEmail().send(email, full_name)


def send_welcome_email(email: str, full_name: str, dashboard_url: str = None) -> bool:
    if dashboard_url is None:
        dashboard_url = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/") + "/chatbots"
    return WelcomeEmail().send(email, full_name, dashboard_url)


def send_chatbot_created_notification(email: str, full_name: str, chatbot_name: str, chatbot_url: str) -> bool:
    return ChatbotCreatedEmail().send(email, full_name, chatbot_name, chatbot_url)


def send_new_lead_notification(
    email: str, full_name: str, lead_name: str, lead_email: str, lead_phone: str,
    source_label: str, agent_name: str, notes: str, leads_url: str,
    conversation_url: str = "", captured_label: str = "",
    asked_text: str = "", asked_meta: str = "", interests: list = None,
) -> bool:
    return NewLeadEmail().send(
        email, full_name, lead_name, lead_email, lead_phone,
        source_label, agent_name, notes, leads_url,
        conversation_url=conversation_url, captured_label=captured_label,
        asked_text=asked_text, asked_meta=asked_meta, interests=interests,
    )


def send_contact_form_admin_notification(
    full_name: str,
    user_email: str,
    message: str,
    company: str = "",
    admin_email: str = None,
) -> bool:
    if admin_email is None:
        admin_email = getattr(settings, "CONTACT_FORM_ADMIN_EMAIL", "support@kylo.in")
    return ContactFormAdminEmail().send(
        admin_email=admin_email,
        full_name=full_name,
        user_email=user_email,
        company=company,
        message=message,
    )


def send_contact_form_user_confirmation(
    user_email: str,
    full_name: str,
    message: str,
) -> bool:
    return ContactFormUserEmail().send(
        user_email=user_email,
        full_name=full_name,
        message=message,
    )

def send_two_fa_otp_email(email: str, otp: str, full_name: str = "") -> bool:
    return TwoFAOTPEmail().send(email, otp, full_name)


def send_team_invite_email(
    email: str,
    accept_url: str,
    workspace_name: str,
    inviter_name: str,
    role_label: str,
    has_account: bool,
) -> bool:
    return TeamInviteEmail().send(
        email, accept_url, workspace_name, inviter_name, role_label, has_account
    )


def send_weekly_digest_email(
    email: str,
    full_name: str,
    stats: dict,
    dashboard_url: str = None,
) -> bool:
    if dashboard_url is None:
        dashboard_url = (
            getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
            + "/chatbots"
        )
    return WeeklyDigestEmail().send(email, full_name, stats, dashboard_url)


# ── Billing emails ───────────────────────────────────────────
# Thin convenience wrappers. The billing Celery tasks assemble the context
# (amounts, GST rows, URLs) and call these; the email classes just format it.

def send_billing_receipt_email(email, **kwargs) -> bool:
    return BillingReceiptEmail().send(email, **kwargs)


def send_billing_payment_failed_email(email, **kwargs) -> bool:
    return BillingPaymentFailedEmail().send(email, **kwargs)


def send_billing_subscription_ended_email(email, **kwargs) -> bool:
    return BillingSubscriptionEndedEmail().send(email, **kwargs)


def send_billing_upgrade_email(email, **kwargs) -> bool:
    return BillingUpgradeEmail().send(email, **kwargs)


def send_billing_renewal_reminder_email(email, **kwargs) -> bool:
    return BillingRenewalReminderEmail().send(email, **kwargs)


def send_billing_card_expiry_email(email, **kwargs) -> bool:
    return BillingCardExpiryEmail().send(email, **kwargs)


__all__ = [
    "send_email_verification",
    "send_password_reset_email",
    "send_password_changed_notification",
    "send_welcome_email",
    "send_chatbot_created_notification",
    "send_contact_form_admin_notification",
    "send_contact_form_user_confirmation",
    "send_two_fa_otp_email",
    "send_weekly_digest_email",
    "send_team_invite_email",
    "send_billing_receipt_email",
    "send_billing_payment_failed_email",
    "send_billing_subscription_ended_email",
    "send_billing_upgrade_email",
    "send_billing_renewal_reminder_email",
    "send_billing_card_expiry_email",
]