# apps/users/services/email/templates/two_fa_otp.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class TwoFAOTPEmail(BaseEmailService):

    def send(self, email: str, otp: str, full_name: str = "") -> bool:
        name = full_name or "there"

        body = f"""
            <!-- Intro -->
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                line-height: 1.7;
                margin: 0 0 24px 0;
            ">
                We received a login request for your Kylo account.
                Use the verification code below to complete sign-in.
            </p>

            <!-- OTP Card -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                background: #ffffff;
                border: 1px solid {KyloEmailStyles.BORDER_COLOR};
                border-radius: 16px;
                box-shadow: 0 4px 16px rgba(0,0,0,0.06);
                margin: 0 0 24px 0;
            ">
                <tr>
                    <td style="padding: 32px 28px; text-align: center;">
                        <!-- Lock icon -->
                        <div style="
                            display: inline-block;
                            width: 52px;
                            height: 52px;
                            border-radius: 14px;
                            background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                            text-align: center;
                            line-height: 52px;
                            font-size: 24px;
                            margin-bottom: 20px;
                        ">🔐</div>

                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            color: {KyloEmailStyles.TEXT_SECONDARY};
                            margin: 0 0 16px 0;
                        ">
                            Your one-time verification code is:
                        </p>

                        <!-- OTP Display -->
                        <div style="
                            display: inline-block;
                            background: linear-gradient(135deg, #EFF6FF 0%, #EEF2FF 100%);
                            border: 2px dashed #93C5FD;
                            border-radius: 14px;
                            padding: 18px 40px;
                            margin: 0 0 16px 0;
                        ">
                            <span style="
                                font-size: 36px;
                                font-weight: 800;
                                letter-spacing: 10px;
                                color: #1D4ED8;
                                font-family: 'Courier New', Courier, monospace;
                            ">{otp}</span>
                        </div>

                        <!-- Expiry note -->
                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_SMALL};
                            color: {KyloEmailStyles.TEXT_MUTED};
                            margin: 0;
                        ">
                            ⏱ This code expires in <strong style="color: {KyloEmailStyles.TEXT_SECONDARY};">15 minutes</strong>
                        </p>
                    </td>
                </tr>
            </table>

            {KyloEmailComponents.divider()}

            <!-- Security warning box -->
            {KyloEmailComponents.info_box(
                "⚠️ <strong>Didn't request this?</strong> If you didn't try to log in, "
                "your password may be compromised. Please change it immediately and contact support.",
                style="warning"
            )}
        """

        html = self.template.build_html(
            title="Your verification code",
            greeting=f"Hi {name} 👋",
            body_content=body,
            preheader=f"Your Kylo verification code is {otp} — expires in 15 minutes",
        )

        text = self.template.build_plain_text(
            title="Your Kylo Verification Code",
            greeting=f"Hi {name}!",
            body_content=f"""
We received a login request for your Kylo account.

Your verification code is: {otp}

This code expires in 15 minutes.

If you didn't request this, please change your password immediately
and contact us at support@kylo.in
            """,
        )

        return self._send("Your Kylo verification code", email, html, text)