# apps/users/services/email/templates/email_verification.py
from django.conf import settings

from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles

S = KyloEmailStyles


class EmailVerificationEmail(BaseEmailService):

    def send(self, email: str, verification_url: str, full_name: str = "") -> bool:
        full = (full_name or "").strip()
        if full:
            first = full.split(" ")[0]
        else:
            # No name available — fall back to a tidy version of the email local part.
            local = (email.split("@")[0] if email else "").split("+")[0].split(".")[0]
            first = (local[:1].upper() + local[1:]) if local else "there"

        root = getattr(settings, "FRONTEND_URL", "").rstrip("/")
        prefs_url = f"{root}/profile?tab=notifications" if root else "#"
        help_url = getattr(settings, "KYLO_HELP_URL", "https://kylo.in")
        privacy_url = getattr(settings, "KYLO_PRIVACY_URL", "https://kylo.in/privacy")

        body = f"""
            <p style="font-size: 14px; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 22px 0;">
                Thanks for signing up for Kylo. Click the button below to confirm
                <strong style="color: {S.TEXT_PRIMARY};">{email}</strong> and activate your account.
                This link expires in 24 hours.
            </p>

            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 20px 0;">
                <tr><td align="left">
                    <a href="{verification_url}" style="
                        display: inline-block; background: {S.KYLO_BLUE}; color: #ffffff;
                        font-size: 15px; font-weight: 600; text-decoration: none;
                        padding: 13px 26px; border-radius: 10px;">Verify email address</a>
                </td></tr>
            </table>

            <p style="font-size: 13px; color: {S.TEXT_SECONDARY}; line-height: 1.6; margin: 0 0 4px 0;">
                Or paste this link into your browser:
            </p>
            <p style="font-size: 13px; line-height: 1.6; margin: 0; word-break: break-all;">
                <a href="{verification_url}" style="color: {S.KYLO_BLUE}; text-decoration: none;">{verification_url}</a>
            </p>

            <hr style="border: none; border-top: 1px solid {S.BORDER_COLOR}; margin: 24px 0;">

            <p style="font-size: 14px; color: {S.TEXT_SECONDARY}; line-height: 1.6; margin: 0;">
                If you didn't create a Kylo account, you can safely ignore this email — the account
                won't be activated until it's verified.
            </p>

            {KyloEmailComponents.kylo_footer(prefs_url, help_url, privacy_url)}
        """

        html = self.template.build_html(
            title="Confirm your email address",
            greeting=f"Hi {first},",
            body_content=body,
            show_footer=False,
            preheader="Confirm your email to activate your Kylo account",
        )
        text = self.template.build_plain_text(
            title="Confirm your email address",
            greeting=f"Hi {first},",
            body_content=(
                f"Thanks for signing up for Kylo. Confirm {email} and activate your account by "
                "opening this link (expires in 24 hours):\n"
                f"{verification_url}\n\n"
                "If you didn't create a Kylo account, you can safely ignore this email."
            ),
        )
        return self._send("Confirm your email address", email, html, text)
