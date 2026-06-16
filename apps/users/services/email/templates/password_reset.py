# apps/users/services/email/templates/password_reset.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class PasswordResetEmail(BaseEmailService):

    def send(self, email: str, reset_url: str) -> bool:
        body = f"""
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_PRIMARY}; line-height: 1.6;">
                We received a request to reset your password for your Kylo account.
            </p>
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_SECONDARY}; line-height: 1.6;">
                Click the button below to create a new password:
            </p>
            {KyloEmailComponents.button("Reset Password", reset_url, style="primary")}
            {KyloEmailComponents.link_fallback(reset_url)}
            {KyloEmailComponents.divider()}
            {KyloEmailComponents.info_box("🔒 This password reset link will expire in 1 hour for security reasons.", style="info")}
            {KyloEmailComponents.info_box("⚠️ If you didn't request this reset, please ignore this email. Your password will remain unchanged.", style="warning")}
        """

        html = self.template.build_html(
            title="Reset Your Password",
            greeting="Hi there! 👋",
            body_content=body,
            preheader="Reset your Kylo account password",
        )
        text = self.template.build_plain_text(
            title="Reset Your Password",
            greeting="Hi there!",
            body_content=f"""
We received a request to reset your password.

Reset your password here:
{reset_url}

This link will expire in 1 hour.
If you didn't request this, please ignore this email.
            """,
        )
        return self._send("Reset your Kylo password", email, html, text)