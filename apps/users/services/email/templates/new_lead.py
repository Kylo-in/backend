# apps/users/services/email/templates/new_lead.py
from django.utils.html import escape

from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class NewLeadEmail(BaseEmailService):
    """Notify the account owner that one of their agents captured a new lead.

    Layout (see design mock "New lead from your chatbot"):
      title → intro naming the bot → details card (Name / Email / Phone /
      Source / Captured, values right-aligned) → "What they asked" quote
      block (visitor's triggering message) → Open conversation +
      View all leads buttons → alerts-preference note.
    """

    def send(self, email: str, full_name: str, lead_name: str, lead_email: str,
             lead_phone: str, source_label: str, agent_name: str, notes: str,
             leads_url: str, conversation_url: str = "",
             captured_label: str = "", asked_text: str = "",
             asked_meta: str = "", interests: list = None) -> bool:
        S = KyloEmailStyles
        # Visitor-typed values render inside the owner's email — escape them.
        lead_name = escape(lead_name or "")
        lead_email = escape(lead_email or "")
        lead_phone = escape(lead_phone or "")
        agent_name = escape(agent_name or "")
        source_label = escape(source_label or "")
        asked_text = escape(asked_text or "")
        asked_meta = escape(asked_meta or "")
        notes = escape(notes or "")

        def _row(label, value, value_html=None):
            if not value:
                return ""
            return (
                f'<tr>'
                f'<td style="padding:7px 0;color:{S.TEXT_SECONDARY};'
                f'font-size:{S.FONT_SIZE_NORMAL};vertical-align:top;'
                f'white-space:nowrap;">{label}</td>'
                f'<td style="padding:7px 0;color:{S.TEXT_PRIMARY};'
                f'font-size:{S.FONT_SIZE_NORMAL};font-weight:600;'
                f'text-align:right;">{value_html or value}</td>'
                f'</tr>'
            )

        email_link = (
            f'<a href="mailto:{lead_email}" style="color:{S.KYLO_BLUE};'
            f'text-decoration:none;font-weight:600;">{lead_email}</a>'
        ) if lead_email else None

        details = (
            f'<div style="background-color:{S.BG_LIGHT};border:1px solid {S.BORDER_COLOR};'
            f'border-radius:{S.RADIUS_LARGE};padding:16px 22px;margin:20px 0;">'
            f'<table style="width:100%;border-collapse:collapse;">'
            f'{_row("Name", lead_name)}'
            f'{_row("Email", lead_email, email_link)}'
            f'{_row("Phone", lead_phone)}'
            f'{_row("Source", source_label)}'
            f'{_row("Captured", captured_label)}'
            f'</table></div>'
        )

        # "Showed interest in" — catalog items the visitor viewed or asked
        # about, from lead.data["catalog_interests"] (the engine's single
        # source of interest truth, maintained by every capture path).
        interests = [str(t).strip() for t in (interests or []) if str(t).strip()]
        interests_block = ""
        if interests:
            shown, extra = interests[:6], max(0, len(interests) - 6)
            chips = "".join(
                f'<span style="display:inline-block;background-color:{S.KYLO_BLUE_LIGHT};'
                f'color:{S.KYLO_BLUE_DARK};border-radius:999px;padding:5px 12px;'
                f'margin:0 6px 6px 0;font-size:{S.FONT_SIZE_SMALL};font-weight:600;">'
                f'{escape(t)[:80]}</span>'
                for t in shown
            )
            if extra:
                chips += (
                    f'<span style="display:inline-block;color:{S.TEXT_MUTED};'
                    f'padding:5px 4px;font-size:{S.FONT_SIZE_SMALL};">+{extra} more</span>'
                )
            interests_block = (
                f'<p style="margin:24px 0 10px 0;font-size:{S.FONT_SIZE_NORMAL};'
                f'font-weight:700;color:{S.TEXT_PRIMARY};">Showed interest in</p>'
                f'<div>{chips}</div>'
            )

        # "What they asked" — the visitor message that led to the capture.
        asked_block = ""
        if asked_text:
            meta = (
                f'<p style="margin:0 0 6px 0;font-size:{S.FONT_SIZE_SMALL};'
                f'font-weight:600;color:{S.TEXT_SECONDARY};">{asked_meta}</p>'
            ) if asked_meta else ""
            asked_block = (
                f'<p style="margin:26px 0 10px 0;font-size:{S.FONT_SIZE_NORMAL};'
                f'font-weight:700;color:{S.TEXT_PRIMARY};">What they asked</p>'
                f'<div style="background-color:{S.BG_LIGHT};'
                f'border-left:3px solid {S.KYLO_BLUE};'
                f'border-radius:0 {S.RADIUS_MEDIUM} {S.RADIUS_MEDIUM} 0;'
                f'padding:14px 18px;margin:0 0 6px 0;">'
                f'{meta}'
                f'<p style="margin:0;font-size:{S.FONT_SIZE_NORMAL};'
                f'color:{S.TEXT_PRIMARY};line-height:1.6;">&ldquo;{asked_text}&rdquo;</p>'
                f'</div>'
            )
        elif notes:   # legacy fallback: captures without a conversation message
            asked_block = KyloEmailComponents.info_box(f"📝 {notes}", style="info")

        buttons = (
            '<table role="presentation" style="border-collapse:collapse;margin:24px 0 6px 0;"><tr>'
            f'<td>{KyloEmailComponents.button("Open conversation", conversation_url or leads_url, style="primary")}</td>'
            f'<td style="padding-left:10px;">{KyloEmailComponents.button("View all leads", leads_url, style="secondary")}</td>'
            '</tr></table>'
        )

        prefs_note = (
            f'<p style="margin:22px 0 0 0;font-size:{S.FONT_SIZE_SMALL};'
            f'color:{S.TEXT_MUTED};line-height:1.6;">'
            f'You\'re receiving this because lead capture alerts are on for '
            f'<strong style="color:{S.TEXT_SECONDARY};">{agent_name}</strong>. '
            f'Manage them in Settings &rarr; Notifications.</p>'
        )

        body = f"""
            {details}
            {interests_block}
            {asked_block}
            {buttons}
            {prefs_note}
        """

        html = self.template.build_html(
            title="New lead from your chatbot 🎯",
            greeting=(
                f'Your <strong>{agent_name}</strong> bot just captured a '
                f"lead. Here's what we know so far:"
            ),
            body_content=body,
            preheader=f"New lead: {lead_name or lead_email or 'someone'} via {source_label}",
        )

        text_lines = [
            f"Your {agent_name} bot just captured a lead.",
            "",
            f"Name:     {lead_name or '-'}",
            f"Email:    {lead_email or '-'}",
            f"Phone:    {lead_phone or '-'}",
            f"Source:   {source_label}",
        ]
        if captured_label:
            text_lines.append(f"Captured: {captured_label}")
        if interests:
            summary = ", ".join(interests[:6])
            if len(interests) > 6:
                summary += f" (+{len(interests) - 6} more)"
            text_lines += ["", f"Showed interest in: {summary}"]
        if asked_text:
            text_lines += ["", "What they asked:",
                           (f"{asked_meta}: " if asked_meta else "") + f'"{asked_text}"']
        elif notes:
            text_lines += ["", f"Notes: {notes}"]
        text_lines += ["", f"Open conversation: {conversation_url or leads_url}",
                       f"View all leads: {leads_url}"]

        text = self.template.build_plain_text(
            title="New lead from your chatbot",
            greeting=f"Hi {full_name or 'there'}!",
            body_content="\n".join(text_lines),
        )
        return self._send("🎯 New lead from your chatbot", email, html, text)
