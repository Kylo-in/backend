# apps/users/services/email/templates/email_verification.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class EmailVerificationEmail(BaseEmailService):

    def send(self, email: str, verification_url: str) -> bool:
        body = f"""
            <!-- Intro text -->
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                color: {KyloEmailStyles.TEXT_PRIMARY};
                line-height: 1.7;
                margin: 0 0 12px 0;
                font-weight: 600;
            ">
                Thanks for signing up for Kylo! 🎉
            </p>
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                line-height: 1.7;
                margin: 0 0 28px 0;
            ">
                You're one step away from building your first AI-powered chatbot.
                Please verify your email address to activate your account.
            </p>

            <!-- Primary CTA — blue-to-indigo gradient matching site -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 20px 0;">
                <tr>
                    <td align="center">
                        <a href="{verification_url}" style="
                            display: inline-block;
                            background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                            color: #ffffff;
                            font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                            font-weight: 600;
                            text-decoration: none;
                            padding: 14px 36px;
                            border-radius: 12px;
                            box-shadow: 0 4px 14px rgba(37, 99, 235, 0.35);
                            letter-spacing: 0.01em;
                        ">
                            Verify Email Address →
                        </a>
                    </td>
                </tr>
            </table>

            <!-- Link fallback -->
            {KyloEmailComponents.link_fallback(verification_url)}

            {KyloEmailComponents.divider()}

            <!-- Expiry notice — blue-50 to indigo-50 matching hero badge style -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 20px 0;">
                <tr>
                    <td style="
                        background: linear-gradient(135deg, #EFF6FF 0%, #EEF2FF 100%);
                        border-left: 4px solid #2563EB;
                        border-radius: 10px;
                        padding: 16px 20px;
                    ">
                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            color: {KyloEmailStyles.TEXT_PRIMARY};
                            margin: 0;
                            line-height: 1.6;
                        ">
                            ⏱️ <strong>This link expires in 24 hours.</strong>
                            If you didn't create a Kylo account, you can safely ignore this email.
                        </p>
                    </td>
                </tr>
            </table>
        """

        html = self.template.build_html(
            title="Verify Your Email",
            greeting="Hi there! 👋",
            body_content=body,
            preheader="Verify your email to get started with Kylo",
        )
        text = self.template.build_plain_text(
            title="Verify Your Email",
            greeting="Hi there!",
            body_content=f"""
Thanks for signing up! We're excited to have you on board.

Please verify your email address:
{verification_url}

This link will expire in 24 hours.
If you didn't create a Kylo account, you can safely ignore this email.
            """,
        )
        return self._send("Verify your Kylo email address", email, html, text)