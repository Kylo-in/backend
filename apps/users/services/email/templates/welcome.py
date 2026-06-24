# apps/users/services/email/templates/welcome.py
from django.conf import settings

from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles

S = KyloEmailStyles

WELCOME_STEPS = [
    ("1. Add your knowledge", "Point Kylo at your website or upload a few PDFs."),
    ("2. Customise &amp; test", "Set the tone, colours and welcome message, then try it in the sandbox."),
    ("3. Deploy", "Paste one snippet on your site, or connect WhatsApp."),
]


class WelcomeEmail(BaseEmailService):

    def send(self, email: str, full_name: str, dashboard_url: str) -> bool:
        full = (full_name or "").strip()
        first = full.split(" ")[0] if full else "there"

        root = getattr(settings, "FRONTEND_URL", "").rstrip("/")
        prefs_url = f"{root}/profile?tab=notifications" if root else "#"
        help_url = getattr(settings, "KYLO_HELP_URL", "https://kylo.in")
        privacy_url = getattr(settings, "KYLO_PRIVACY_URL", "https://kylo.in/privacy")
        guide_url = getattr(settings, "KYLO_GUIDE_URL", help_url)

        step_rows = "".join(f"""
            <tr><td style="padding: 14px 0; border-bottom: 1px solid {S.BORDER_COLOR};">
                <div style="font-size: 14px; font-weight: 700; color: {S.TEXT_PRIMARY}; margin: 0 0 4px 0;">{title}</div>
                <div style="font-size: 14px; color: {S.TEXT_SECONDARY}; line-height: 1.6;">{desc}</div>
            </td></tr>
        """ for title, desc in WELCOME_STEPS)

        body = f"""
            <p style="font-size: 15px; font-weight: 700; color: {S.TEXT_PRIMARY}; margin: 22px 0 2px 0;">
                Get your first bot live in 3 steps
            </p>
            <table width="100%" cellpadding="0" cellspacing="0" border="0">{step_rows}</table>

            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 22px 0 6px 0;">
                <tr><td align="left">
                    <a href="{dashboard_url}" style="
                        display: inline-block; background: {S.KYLO_BLUE}; color: #ffffff;
                        font-size: 15px; font-weight: 600; text-decoration: none;
                        padding: 13px 26px; border-radius: 10px;">Build your first chatbot</a>
                </td></tr>
            </table>

            <p style="font-size: 14px; color: {S.TEXT_SECONDARY}; line-height: 1.6; margin: 14px 0 0 0;">
                You're on the <strong style="color: {S.TEXT_PRIMARY};">Free</strong> plan — 1 chatbot and
                50 conversations a month, no card needed. Upgrade anytime as you grow.
            </p>

            <hr style="border: none; border-top: 1px solid {S.BORDER_COLOR}; margin: 24px 0;">

            <p style="font-size: 14px; color: {S.TEXT_SECONDARY}; line-height: 1.6; margin: 0;">
                Questions? Just reply to this email — a real person reads every message. You can also
                browse our <a href="{guide_url}" style="color: {S.KYLO_BLUE}; text-decoration: none; font-weight: 600;">quick-start guide</a>.
            </p>

            {KyloEmailComponents.kylo_footer(prefs_url, help_url, privacy_url)}
        """

        html = self.template.build_html(
            title=f"Welcome to Kylo, {first} 👋",
            greeting=(
                "Your account is all set up. Kylo lets you launch an AI support agent "
                "trained on your own content — live on your website and WhatsApp in an afternoon."
            ),
            body_content=body,
            show_footer=False,
            preheader="Get your first bot live in 3 steps",
        )
        text = self.template.build_plain_text(
            title=f"Welcome to Kylo, {first}",
            greeting=f"Hi {first},",
            body_content=(
                "Your account is all set up. Kylo lets you launch an AI support agent "
                "trained on your own content — live on your website and WhatsApp.\n\n"
                "Get your first bot live in 3 steps:\n"
                "1. Add your knowledge — point Kylo at your website or upload a few PDFs.\n"
                "2. Customise & test — set the tone, colours and welcome message, then try it in the sandbox.\n"
                "3. Deploy — paste one snippet on your site, or connect WhatsApp.\n\n"
                f"Build your first chatbot: {dashboard_url}\n\n"
                "You're on the Free plan — 1 chatbot and 50 conversations a month, no card needed.\n\n"
                "Questions? Just reply to this email — a real person reads every message."
            ),
        )
        return self._send(f"Welcome to Kylo, {first} 👋", email, html, text)
