# apps/users/services/email/templates/contact_form_admin.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class ContactFormAdminEmail(BaseEmailService):
    """Sent to the Kylo admin/support team when a contact form is submitted."""

    def send(
        self,
        admin_email: str,
        full_name: str,
        user_email: str,
        company: str,
        message: str,
    ) -> bool:
        company_row = f"""
            <tr>
                <td style="
                    padding: 10px 0;
                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                    color: {KyloEmailStyles.TEXT_SECONDARY};
                    width: 120px;
                    vertical-align: top;
                    font-weight: 600;
                ">Company</td>
                <td style="
                    padding: 10px 0 10px 16px;
                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                    color: {KyloEmailStyles.TEXT_PRIMARY};
                    vertical-align: top;
                ">{company or "—"}</td>
            </tr>
        """ if True else ""

        body = f"""
            <!-- Alert banner -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 24px 0;">
                <tr>
                    <td style="
                        background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                        border-radius: 12px;
                        padding: 16px 20px;
                    ">
                        <p style="
                            color: #ffffff;
                            font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                            font-weight: 700;
                            margin: 0 0 4px 0;
                        ">📬 New Contact Form Submission</p>
                        <p style="
                            color: rgba(255,255,255,0.8);
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            margin: 0;
                        ">Someone just reached out via the Kylo website contact form.</p>
                    </td>
                </tr>
            </table>

            <!-- Submission details card -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                background: #ffffff;
                border: 1px solid {KyloEmailStyles.BORDER_COLOR};
                border-radius: 16px;
                box-shadow: 0 4px 16px rgba(0,0,0,0.06);
                margin: 0 0 24px 0;
            ">
                <tr>
                    <td style="padding: 24px 28px;">
                        <p style="
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            font-weight: 700;
                            color: {KyloEmailStyles.TEXT_SECONDARY};
                            text-transform: uppercase;
                            letter-spacing: 0.06em;
                            margin: 0 0 16px 0;
                        ">Submission Details</p>
                        <table width="100%" cellpadding="0" cellspacing="0" border="0">
                            <tr>
                                <td style="
                                    padding: 10px 0;
                                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    color: {KyloEmailStyles.TEXT_SECONDARY};
                                    width: 120px;
                                    vertical-align: top;
                                    font-weight: 600;
                                ">Name</td>
                                <td style="
                                    padding: 10px 0 10px 16px;
                                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    color: {KyloEmailStyles.TEXT_PRIMARY};
                                    font-weight: 600;
                                    vertical-align: top;
                                ">{full_name}</td>
                            </tr>
                            <tr>
                                <td style="
                                    padding: 10px 0;
                                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    color: {KyloEmailStyles.TEXT_SECONDARY};
                                    font-weight: 600;
                                    vertical-align: top;
                                ">Email</td>
                                <td style="
                                    padding: 10px 0 10px 16px;
                                    border-bottom: 1px solid {KyloEmailStyles.BORDER_COLOR};
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    vertical-align: top;
                                ">
                                    <a href="mailto:{user_email}" style="
                                        color: #2563EB;
                                        text-decoration: none;
                                        font-weight: 600;
                                    ">{user_email}</a>
                                </td>
                            </tr>
                            {company_row}
                            <tr>
                                <td style="
                                    padding: 10px 0;
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    color: {KyloEmailStyles.TEXT_SECONDARY};
                                    font-weight: 600;
                                    vertical-align: top;
                                ">Company</td>
                                <td style="
                                    padding: 10px 0 10px 16px;
                                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                                    color: {KyloEmailStyles.TEXT_PRIMARY};
                                    vertical-align: top;
                                ">{company or "—"}</td>
                            </tr>
                        </table>
                    </td>
                </tr>
            </table>

            <!-- Message card -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                background: #F8FAFF;
                border: 1px solid #DBEAFE;
                border-left: 4px solid #2563EB;
                border-radius: 12px;
                margin: 0 0 24px 0;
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
                        ">Message</p>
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

            <!-- Reply CTA -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 8px 0;">
                <tr>
                    <td align="center">
                        <a href="mailto:{user_email}?subject=Re: Your Kylo inquiry" style="
                            display: inline-block;
                            background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                            color: #ffffff;
                            font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                            font-weight: 600;
                            text-decoration: none;
                            padding: 13px 32px;
                            border-radius: 12px;
                            box-shadow: 0 4px 14px rgba(37, 99, 235, 0.35);
                        ">
                            Reply to {full_name} →
                        </a>
                    </td>
                </tr>
            </table>
        """

        html = self.template.build_html(
            title="New Contact Form Submission",
            greeting="Hey Team 👋",
            body_content=body,
            preheader=f"New inquiry from {full_name} ({user_email})",
        )
        text = self.template.build_plain_text(
            title="New Contact Form Submission",
            greeting="Hey Team,",
            body_content=f"""
New contact form submission received:

Name:    {full_name}
Email:   {user_email}
Company: {company or "—"}

Message:
{message}

Reply to: {user_email}
            """,
        )
        return self._send(
            f"[Kylo Contact] New inquiry from {full_name}",
            admin_email,
            html,
            text,
        )