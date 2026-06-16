# apps/users/services/email/templates/contact_form_user.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class ContactFormUserEmail(BaseEmailService):
    """Sent to the user confirming their contact form submission was received."""

    def send(
        self,
        user_email: str,
        full_name: str,
        message: str,
    ) -> bool:
        name = full_name.split()[0] if full_name else "there"

        body = f"""
            <!-- Confirmation intro -->
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                color: {KyloEmailStyles.TEXT_PRIMARY};
                line-height: 1.7;
                margin: 0 0 12px 0;
                font-weight: 600;
            ">
                We've received your message! ✅
            </p>
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                line-height: 1.7;
                margin: 0 0 28px 0;
            ">
                Thanks for reaching out to Kylo. Our team has been notified and
                will get back to you within <strong style="color: {KyloEmailStyles.TEXT_PRIMARY};">2 business days</strong>.
            </p>

            <!-- Message recap card -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                background: #F8FAFF;
                border: 1px solid #DBEAFE;
                border-left: 4px solid #2563EB;
                border-radius: 12px;
                margin: 0 0 28px 0;
            ">
                <tr>
                    <td style="padding: 20px 24px;">
                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_SMALL};
                            font-weight: 700;
                            color: #2563EB;
                            text-transform: uppercase;
                            letter-spacing: 0.06em;
                            margin: 0 0 10px 0;
                        ">Your Message</p>
                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            color: {KyloEmailStyles.TEXT_PRIMARY};
                            line-height: 1.75;
                            margin: 0;
                            white-space: pre-wrap;
                        ">{message}</p>
                    </td>
                </tr>
            </table>

            {KyloEmailComponents.divider()}

            <!-- What happens next — dark card matching site CTA section -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 4px 0 0 0;">
                <tr>
                    <td style="
                        background: linear-gradient(135deg, #1F2937 0%, #111827 100%);
                        border-radius: 16px;
                        padding: 24px 28px;
                    ">
                        <p style="
                            color: #ffffff;
                            font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                            font-weight: 700;
                            margin: 0 0 16px 0;
                            line-height: 1.4;
                        ">
                            What happens next?
                        </p>

                        <!-- Step 1 -->
                        <table cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 12px; width: 100%;">
                            <tr>
                                <td style="vertical-align: top; width: 28px;">
                                    <span style="
                                        display: inline-block;
                                        width: 22px;
                                        height: 22px;
                                        border-radius: 50%;
                                        background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                                        color: #ffffff;
                                        font-size: 11px;
                                        font-weight: 700;
                                        text-align: center;
                                        line-height: 22px;
                                    ">1</span>
                                </td>
                                <td style="padding-left: 10px; vertical-align: top;">
                                    <p style="
                                        color: #F3F4F6;
                                        font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                        margin: 0;
                                        line-height: 1.6;
                                    ">Our team reviews your message and assigns it to the right person.</p>
                                </td>
                            </tr>
                        </table>

                        <!-- Step 2 -->
                        <table cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 12px; width: 100%;">
                            <tr>
                                <td style="vertical-align: top; width: 28px;">
                                    <span style="
                                        display: inline-block;
                                        width: 22px;
                                        height: 22px;
                                        border-radius: 50%;
                                        background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                                        color: #ffffff;
                                        font-size: 11px;
                                        font-weight: 700;
                                        text-align: center;
                                        line-height: 22px;
                                    ">2</span>
                                </td>
                                <td style="padding-left: 10px; vertical-align: top;">
                                    <p style="
                                        color: #F3F4F6;
                                        font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                        margin: 0;
                                        line-height: 1.6;
                                    ">You'll receive a reply at <strong style="color: #ffffff;">{user_email}</strong> within 2 business days.</p>
                                </td>
                            </tr>
                        </table>

                        <!-- Step 3 -->
                        <table cellpadding="0" cellspacing="0" border="0" style="width: 100%;">
                            <tr>
                                <td style="vertical-align: top; width: 28px;">
                                    <span style="
                                        display: inline-block;
                                        width: 22px;
                                        height: 22px;
                                        border-radius: 50%;
                                        background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                                        color: #ffffff;
                                        font-size: 11px;
                                        font-weight: 700;
                                        text-align: center;
                                        line-height: 22px;
                                    ">3</span>
                                </td>
                                <td style="padding-left: 10px; vertical-align: top;">
                                    <p style="
                                        color: #F3F4F6;
                                        font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                        margin: 0;
                                        line-height: 1.6;
                                    ">For urgent matters, email us directly at
                                        <a href="mailto:support@kylo.in" style="color: #93C5FD; text-decoration: none; font-weight: 600;">support@kylo.in</a>.
                                    </p>
                                </td>
                            </tr>
                        </table>
                    </td>
                </tr>
            </table>
        """

        html = self.template.build_html(
            title="We got your message!",
            greeting=f"Hi {name}! 👋",
            body_content=body,
            preheader="Thanks for contacting Kylo — we'll be in touch shortly.",
        )
        text = self.template.build_plain_text(
            title="We got your message!",
            greeting=f"Hi {name}!",
            body_content=f"""
Thanks for reaching out to Kylo. Our team has been notified and will get back to you within 2 business days.

Your message:
{message}

What happens next?
1. Our team reviews your message and assigns it to the right person.
2. You'll receive a reply at {user_email} within 2 business days.
3. For urgent matters, email us directly at support@kylo.in.
            """,
        )
        return self._send(
            "We received your message — Kylo Support",
            user_email,
            html,
            text,
        )