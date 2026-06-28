# apps/users/services/email/templates/new_lead.py
from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class NewLeadEmail(BaseEmailService):
    """Notify the account owner that one of their agents captured a new lead."""

    def send(self, email: str, full_name: str, lead_name: str, lead_email: str,
             lead_phone: str, source_label: str, agent_name: str, notes: str,
             leads_url: str) -> bool:
        name = full_name or "there"
        S = KyloEmailStyles

        def _row(label, value):
            if not value:
                return ""
            return (
                f'<tr>'
                f'<td style="padding:6px 0;color:{S.TEXT_SECONDARY};font-size:{S.FONT_SIZE_NORMAL};width:84px;vertical-align:top;">{label}</td>'
                f'<td style="padding:6px 0;color:{S.TEXT_PRIMARY};font-size:{S.FONT_SIZE_NORMAL};font-weight:600;">{value}</td>'
                f'</tr>'
            )

        details = (
            f'<div style="background-color:{S.BG_WHITE};border:2px solid {S.BORDER_COLOR};'
            f'border-radius:{S.RADIUS_LARGE};padding:18px 22px;margin:20px 0;">'
            f'<table style="width:100%;border-collapse:collapse;">'
            f'{_row("Name", lead_name)}'
            f'{_row("Email", lead_email)}'
            f'{_row("Phone", lead_phone)}'
            f'{_row("Source", source_label)}'
            f'{_row("Agent", agent_name)}'
            f'</table></div>'
        )

        notes_block = KyloEmailComponents.info_box(f"📝 {notes}", style="info") if notes else ""

        body = f"""
            <p style="font-size: {S.FONT_SIZE_MEDIUM}; margin-bottom: 18px; color: {S.TEXT_PRIMARY}; line-height: 1.6;">
                Good news — your agent just captured a new lead. Here's who reached out:
            </p>
            {details}
            {notes_block}
            {KyloEmailComponents.button("View in Leads", leads_url, style="primary")}
        """

        html = self.template.build_html(
            title="You captured a new lead 🎉",
            greeting=f"Hi {name}! 👋",
            body_content=body,
            preheader=f"New lead: {lead_name or lead_email or 'someone'} via {source_label}",
        )

        text_lines = [
            "Your agent just captured a new lead.",
            "",
            f"Name:   {lead_name or '-'}",
            f"Email:  {lead_email or '-'}",
            f"Phone:  {lead_phone or '-'}",
            f"Source: {source_label}",
            f"Agent:  {agent_name}",
        ]
        if notes:
            text_lines += ["", f"Notes: {notes}"]
        text_lines += ["", f"View in Leads: {leads_url}"]

        text = self.template.build_plain_text(
            title="You captured a new lead",
            greeting=f"Hi {name}!",
            body_content="\n".join(text_lines),
        )
        return self._send("🎯 New lead captured on Kylo", email, html, text)
