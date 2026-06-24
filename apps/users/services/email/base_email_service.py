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

# Set EMAIL_LOGO_URL (a PUBLIC https image, ~180px wide) to show a logo image in
# the email header. If unset, the header renders a clean "Kylo" text wordmark
# instead — that's why no image shows by default (the old hardcoded S3 URL below
# was a placeholder that isn't publicly served, so clients showed broken alt text).
KYLO_LOGO_URL = "https://kylo-prod.s3.ap-south-1.amazonaws.com/brandfolder/kylo-logo.png"


class BaseEmailService:
    """Shared template instance and send logic for all Kylo emails."""

    def __init__(self):
        self.template: KyloEmailTemplate = create_kylo_email_template(
            brand_name="Kylo",
            logo_url=getattr(settings, "EMAIL_LOGO_URL", "") or None,
            logo_url_dark=getattr(settings, "EMAIL_LOGO_URL_DARK", "") or None,
            support_email=getattr(settings, "SUPPORT_EMAIL", "support@kylo.com"),
            social_links=getattr(settings, "SOCIAL_LINKS", None),
            company_address=getattr(settings, "COMPANY_ADDRESS", None),
        )

    def _send(self, subject: str, recipient: str, html: str, text: str,
              attachments: list | None = None) -> bool:
        """
        Send a multipart email. `attachments` is an optional list of
        (filename, content_bytes, mimetype) tuples — used by the billing
        receipt to attach the invoice PDF.
        """
        try:
            msg = EmailMultiAlternatives(
                subject=subject,
                body=text,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[recipient],
            )
            msg.attach_alternative(html, "text/html")
            for att in (attachments or []):
                filename, content, mimetype = att
                msg.attach(filename, content, mimetype)
            msg.send()
            logger.info(f"Email sent to {recipient}: {subject}")
            return True
        except Exception as e:
            logger.error(f"Failed to send email to {recipient}: {e}")
            raise