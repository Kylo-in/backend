# apps/users/services/email/templates/weekly_digest.py
#
# Weekly performance digest email.
# Sent every Monday morning by apps.analytics.tasks.send_weekly_digests
# to users who have notif_weekly_digest=True.
#
# Numbers are sourced from the same DailyStats/Message tables the dashboard
# reads from, so the digest tells the user the same truth they'd see if they
# logged in.

from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles


class WeeklyDigestEmail(BaseEmailService):
    """Send a weekly KPI digest. Skipped automatically by the caller if the
    user has zero conversations in the period — no point sending a flat-zero
    email."""

    def send(
        self,
        email: str,
        full_name: str,
        stats: dict,
        dashboard_url: str,
    ) -> bool:
        """
        stats expected keys:
            total_conversations, total_messages, resolved, escalated,
            top_bot_name, top_bot_count, flagged_count, period_label
        Missing keys fall back to safe defaults.
        """
        name = full_name or "there"
        s = {
            "total_conversations": 0,
            "total_messages":      0,
            "resolved":            0,
            "escalated":           0,
            "flagged_count":       0,
            "top_bot_name":        None,
            "top_bot_count":       0,
            "period_label":        "last 7 days",
            **(stats or {}),
        }

        # KPI tiles row
        def kpi_tile(label: str, value, accent: str = "#2563EB") -> str:
            return f"""
            <td width="50%" style="padding: 6px;">
                <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
                    background: #ffffff;
                    border: 1px solid #F1F5F9;
                    border-radius: 12px;
                ">
                    <tr><td style="padding: 18px 20px;">
                        <p style="
                            margin: 0 0 4px 0;
                            font-size: 11px;
                            font-weight: 600;
                            letter-spacing: 0.06em;
                            text-transform: uppercase;
                            color: {KyloEmailStyles.TEXT_SECONDARY};
                        ">{label}</p>
                        <p style="
                            margin: 0;
                            font-size: 26px;
                            font-weight: 800;
                            color: {accent};
                            line-height: 1.1;
                        ">{value}</p>
                    </td></tr>
                </table>
            </td>
            """

        kpi_grid = f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 4px 0 18px 0;">
            <tr>
                {kpi_tile("Conversations", s["total_conversations"])}
                {kpi_tile("Messages", s["total_messages"])}
            </tr>
            <tr>
                {kpi_tile("Resolved", s["resolved"], "#16A34A")}
                {kpi_tile("Needs human", s["flagged_count"], "#DC2626" if s["flagged_count"] else KyloEmailStyles.TEXT_SECONDARY)}
            </tr>
        </table>
        """

        top_bot_row = ""
        if s["top_bot_name"]:
            top_bot_row = f"""
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                margin: 0 0 18px 0;
                line-height: 1.6;
            ">
                Your busiest bot was
                <strong style="color: {KyloEmailStyles.TEXT_PRIMARY};">{s["top_bot_name"]}</strong>
                with {s["top_bot_count"]} conversation{"s" if s["top_bot_count"] != 1 else ""}.
            </p>
            """

        flagged_callout = ""
        if s["flagged_count"]:
            flagged_callout = f"""
            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 4px 0 18px 0;">
                <tr><td style="
                    background: #FEF2F2;
                    border: 1px solid #FECACA;
                    border-radius: 12px;
                    padding: 16px 20px;
                ">
                    <p style="
                        margin: 0;
                        font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                        color: #991B1B;
                        line-height: 1.6;
                    ">
                        <strong>{s["flagged_count"]} conversation{"s" if s["flagged_count"] != 1 else ""} flagged for human follow-up.</strong>
                        Open the inbox to review.
                    </p>
                </td></tr>
            </table>
            """

        body = f"""
            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_NORMAL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                line-height: 1.7;
                margin: 0 0 18px 0;
            ">
                Here's how your chatbots performed over the {s["period_label"]}.
            </p>

            {kpi_grid}
            {top_bot_row}
            {flagged_callout}

            <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin: 8px 0 4px 0;">
                <tr><td align="center">
                    <a href="{dashboard_url}" style="
                        display: inline-block;
                        background: linear-gradient(135deg, #2563EB 0%, #4F46E5 100%);
                        color: #ffffff;
                        font-size: {KyloEmailStyles.FONT_SIZE_MEDIUM};
                        font-weight: 600;
                        text-decoration: none;
                        padding: 13px 32px;
                        border-radius: 12px;
                        box-shadow: 0 4px 14px rgba(37, 99, 235, 0.35);
                    ">Open dashboard →</a>
                </td></tr>
            </table>

            {KyloEmailComponents.divider()}

            <p style="
                font-size: {KyloEmailStyles.FONT_SIZE_SMALL};
                color: {KyloEmailStyles.TEXT_SECONDARY};
                margin: 0;
                line-height: 1.6;
            ">
                You're receiving this because the Weekly Digest is on in your
                <a href="{dashboard_url.rstrip('/')}/profile" style="color: #2563EB; text-decoration: none;">notification settings</a>.
            </p>
        """

        html = self.template.build_html(
            title="Your weekly Kylo digest",
            greeting=f"Hi {name},",
            body_content=body,
            preheader=f"{s['total_conversations']} conversations · {s['total_messages']} messages this week",
        )

        text_lines = [
            f"Your weekly Kylo digest ({s['period_label']})",
            "",
            f"Conversations: {s['total_conversations']}",
            f"Messages:      {s['total_messages']}",
            f"Resolved:      {s['resolved']}",
            f"Needs human:   {s['flagged_count']}",
        ]
        if s["top_bot_name"]:
            text_lines.append(
                f"Busiest bot:   {s['top_bot_name']} ({s['top_bot_count']} convs)"
            )
        text_lines += ["", f"Dashboard: {dashboard_url}"]
        text = self.template.build_plain_text(
            title="Your weekly Kylo digest",
            greeting=f"Hi {name},",
            body_content="\n".join(text_lines),
        )

        return self._send("Your weekly Kylo digest", email, html, text)
