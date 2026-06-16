# apps/users/services/email/templates/password_changed.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class PasswordChangedEmail(BaseEmailService):

    def send(self, email: str, full_name: str) -> bool:
        name = full_name or "there"
        support = self.template.support_email or "support@kylo.com"

        body = f"""
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_PRIMARY}; line-height: 1.6;">
                This is a confirmation that your Kylo account password has been successfully changed.
            </p>
            {KyloEmailComponents.info_box("✅ Your password was changed just now. If this was you, no further action is needed.", style="success")}
            {KyloEmailComponents.divider()}
            {KyloEmailComponents.info_box(f"⚠️ If you didn't make this change, please contact our support team immediately at {support}.", style="warning")}
            <div style="margin-top: 30px; padding: 20px; background-color: {KyloEmailStyles.BG_LIGHT}; border-radius: {KyloEmailStyles.RADIUS_MEDIUM};">
                <p style="font-size: {KyloEmailStyles.FONT_SIZE_SMALL}; color: {KyloEmailStyles.TEXT_MUTED}; margin: 0; text-align: center; line-height: 1.6;">
                    🔒 This is a security notification. No action is required if you made this change.
                </p>
            </div>
        """

        html = self.template.build_html(
            title="Password Changed",
            greeting=f"Hi {name}! 👋",
            body_content=body,
            preheader="Your Kylo password has been changed",
        )
        text = self.template.build_plain_text(
            title="Password Changed",
            greeting=f"Hi {name}!",
            body_content=f"""
Your Kylo account password has been successfully changed.

If this was you, no further action is needed.
If you didn't make this change, please contact {support} immediately.
            """,
        )
        return self._send("Your Kylo password has been changed", email, html, text)