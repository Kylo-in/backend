# apps/users/services/email/base_email_service.py
"""
Base email service — shared sender logic and template instance.
All individual email senders inherit from this.
"""

from django.core.mail import EmailMultiAlternatives
from django.conf import settings
import logging

from .base_email_template import create_kylo_email_template, KyloEmailTemplate

logger = logging.getLogger(__name__)

KYLO_LOGO_URL = "https://kylo-prod.s3.ap-south-1.amazonaws.com/brandfolder/kylo-logo.png"


class BaseEmailService:
    """Shared template instance and send logic for all Kylo emails."""

    def __init__(self):
        self.template: KyloEmailTemplate = create_kylo_email_template(
            brand_name="Kylo",
            logo_url=getattr(settings, "EMAIL_LOGO_URL", KYLO_LOGO_URL),
            support_email=getattr(settings, "SUPPORT_EMAIL", "support@kylo.com"),
            social_links=getattr(settings, "SOCIAL_LINKS", None),
            company_address=getattr(settings, "COMPANY_ADDRESS", None),
        )

    def _send(self, subject: str, recipient: str, html: str, text: str) -> bool:
        try:
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[recipient],
            )
            msg.attach_alternative(html, "text/html")
            msg.send()
            logger.info(f"Email sent to {recipient}: {subject}")
            return True
        except Exception as e:
            logger.error(f"Failed to send email to {recipient}: {e}")
            raise