# apps/users/services/email/templates/welcome.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


WELCOME_FEATURES = [
    "Create your first AI chatbot in minutes",
    "Upload documents to build your knowledge base",
    "Customize your chatbot's appearance and behavior",
    "Embed the chatbot widget on your website",
    "Monitor conversations and analytics",
]


class WelcomeEmail(BaseEmailService):

    def send(self, email: str, full_name: str, dashboard_url: str) -> bool:
        name = full_name or "there"

        # Feature list rows with green checkmarks (matching Home.jsx benefit list)
        feature_rows = "".join([
            f"""
            <tr>
                <td style="padding: 7px 0; vertical-align: top; width: 26px;">
                    <span style="
                        display: inline-block;
                        width: 20px;
                        height: 20px;
                        border-radius: 50%;
                        background-color: #22C55E;
                        color: #ffffff;
                        font-size: 11px;
                        font-weight: 700;
                        text-align: center;
                        line-height: 20px;
                    ">✓</span>
                </td>
                <td style="
                    padding: 7px 0 7px 10px;
                    font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                    color: {KyloEmailStyles.TEXT_PRIMARY};
                    line-height: 1.5;
                ">{feature}</td>
            </tr>
            """
            for feature in WELCOME_FEATURES
        ])

        body = f"""
            <!-- Success intro -->
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                color: {KyloEmailStyles.TEXT_PRIMARY};
                line-height: 1.7;
                margin: 0 0 12px 0;
                font-weight: 600;
            ">
                Your email has been verified! 🎉
            </p>
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                line-height: 1.7;
                margin: 0 0 28px 0;
            ">
                You're all set to start building intelligent AI chatbots with Kylo.
                Here's everything waiting for you inside your dashboard:
            </p>

            <!-- Feature card — white card with shadow matching site's feature cards -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                background: #ffffff;
                border: 1px solid #F1F5F9;
                border-radius: 16px;
                box-shadow: 0 4px 16px rgba(0,0,0,0.06);
                margin: 0 0 28px 0;
            ">
                <tr>
                    <td style="padding: 24px 28px;">
                        <!-- Card header with gradient icon matching feature cards -->
                        <table cellpadding="0" cellspacing="0" border="0" style="margin-bottom: 16px;">
                            <tr>
                                <td style="
                                    width: 48px;
                                    height: 48px;
                                    border-radius: 12px;
                                    background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                                    text-align: center;
                                    vertical-align: middle;
                                    font-size: 22px;
                                    line-height: 48px;
                                ">🚀</td>
                                <td style="padding-left: 14px; vertical-align: middle;">
                                    <p style="
                                        font-size: {KyloEmailStyles.FONT_SIZE_LARGE};
                                        font-weight: 700;
                                        color: {KyloEmailStyles.TEXT_PRIMARY};
                                        margin: 0 0 2px 0;
                                    ">Get Started with Kylo</p>
                                    <p style="
                                        font-size: {KyloEmailStyles.FONT_SIZE_SMALL};
                                        color: {KyloEmailStyles.TEXT_SECONDARY};
                                        margin: 0;
                                    ">Here's what you can do right now</p>
                                </td>
                            </tr>
                        </table>

                        <!-- Feature list with green checkmarks -->
                        <table width="100%" cellpadding="0" cellspacing="0" border="0">
                            {feature_rows}
                        </table>
                    </td>
                </tr>
            </table>

            <!-- Primary CTA — same gradient as verification email and site buttons -->
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 0 0 20px 0;">
                <tr>
                    <td align="center">
                        <a href="{dashboard_url}" style="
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
                            Go to Dashboard →
                        </a>
                    </td>
                </tr>
            </table>

            {KyloEmailComponents.divider()}

            <!-- Help box — dark card matching CTA section on site (gray-900 to gray-800) -->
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
                            margin: 0 0 8px 0;
                            line-height: 1.4;
                        ">
                            Need help getting started?
                        </p>
                        <p style="
                            color: #D1D5DB;
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            margin: 0 0 16px 0;
                            line-height: 1.6;
                        ">
                            Our support team is here to help. Reach out anytime and we'll get you up and running.
                        </p>
                        <a href="mailto:support@kylo.in" style="
                            display: inline-block;
                            background: linear-gradient(135deg, #3B82F6 0%, #2563EB 100%);
                            color: #ffffff;
                            font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                            font-weight: 600;
                            text-decoration: none;
                            padding: 10px 24px;
                            border-radius: 8px;
                        ">
                            Contact Support
                        </a>
                    </td>
                </tr>
            </table>
        """

        html = self.template.build_html(
            title="Welcome to Kylo!",
            greeting=f"Hi {name}! 👋",
            body_content=body,
            preheader="Start building intelligent chatbots today",
        )
        text = self.template.build_plain_text(
            title="Welcome to Kylo!",
            greeting=f"Hi {name}!",
            body_content=f"""
Your email has been verified! You're all set to start building intelligent chatbots.

What you can do with Kylo:
✓ Create your first AI chatbot in minutes
✓ Upload documents to build your knowledge base
✓ Customize your chatbot's appearance and behavior
✓ Embed the chatbot widget on your website
✓ Monitor conversations and analytics

Visit your dashboard: {dashboard_url}

Need help? Contact us at support@kylo.in
            """,
        )
        return self._send("Welcome to Kylo! 🚀", email, html, text)