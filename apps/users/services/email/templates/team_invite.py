# apps/users/services/email/templates/team_invite.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class TeamInviteEmail(BaseEmailService):
    """Invite an email (with or without a Kylo account) to join a workspace."""

    def send(
        self,
        email: str,
        accept_url: str,
        workspace_name: str,
        inviter_name: str,
        role_label: str,
        has_account: bool,
    ) -> bool:
        who = inviter_name or "Someone"
        workspace = workspace_name or "their Kylo workspace"
        cta = "Accept invitation" if has_account else "Accept & create account"
        next_step = (
            "Click below to add this workspace to your Kylo account."
            if has_account
            else "Click below to set up your free Kylo account and join the team."
        )

        body = f"""
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_PRIMARY}; line-height: 1.6;">
                <strong>{who}</strong> has invited you to join
                <strong>{workspace}</strong> on Kylo as a <strong>{role_label}</strong>.
            </p>
            <p style="font-size: {KyloEmailStyles.FONT_SIZE_NORMAL}; margin-bottom: 20px; color: {KyloEmailStyles.TEXT_SECONDARY}; line-height: 1.6;">
                {next_step}
            </p>
            {KyloEmailComponents.button(cta, accept_url, style="primary")}
            {KyloEmailComponents.link_fallback(accept_url)}
            {KyloEmailComponents.divider()}
            {KyloEmailComponents.info_box("⏳ This invitation expires in 14 days.", style="info")}
            {KyloEmailComponents.info_box("If you weren't expecting this invite, you can safely ignore this email.", style="warning")}
        """

        html = self.template.build_html(
            title=f"You're invited to {workspace}",
            greeting="Hi there! 👋",
            body_content=body,
            preheader=f"{who} invited you to join {workspace} on Kylo",
        )
        text = self.template.build_plain_text(
            title=f"You're invited to {workspace}",
            greeting="Hi there!",
            body_content=f"""
{who} has invited you to join {workspace} on Kylo as a {role_label}.

{next_step}

Accept your invitation:
{accept_url}

This invitation expires in 14 days.
If you weren't expecting this invite, you can safely ignore this email.
            """,
        )
        return self._send(f"You're invited to join {workspace} on Kylo", email, html, text)
