# apps/users/services/email/templates/billing.py
#
# Billing lifecycle emails — receipt, dunning, cancellation/expiry, upgrade, and
# renewal / card-expiry reminders. All share the Kylo branded wrapper.
#
# GST-AWARE: every money email mirrors the invoice template's rule — GST lines
# and the "Tax invoice"/GSTIN wording only appear when a supplier GSTIN is
# configured (settings.KYLO_GSTIN). While Kylo is unregistered these render the
# clean no-GST version automatically; set KYLO_GSTIN and they show full GST.

from decimal import Decimal

from ..base_email_service import BaseEmailService
from ..base_email_template import KyloEmailComponents, KyloEmailStyles

S = KyloEmailStyles


def _inr(amount) -> str:
    """Format a number as ₹ with two decimals and thousands grouping."""
    try:
        return f"₹{Decimal(str(amount)):,.2f}"
    except Exception:
        return f"₹{amount}"


def _row(label: str, value: str, *, bold: bool = False, big: bool = False,
         top_border: bool = False) -> str:
    weight = "700" if bold else "500"
    label_color = S.TEXT_PRIMARY if bold else S.TEXT_SECONDARY
    size = "16px" if big else S.FONT_SIZE_NORMAL
    border = f"border-top: 1px solid {S.BORDER_COLOR};" if top_border else ""
    pad = "14px 0 2px 0" if top_border else "7px 0"
    return f"""
        <tr>
            <td style="padding: {pad}; {border} font-size: {size}; color: {label_color};">{label}</td>
            <td style="padding: {pad}; {border} font-size: {size}; color: {S.TEXT_PRIMARY}; font-weight: {weight}; text-align: right;">{value}</td>
        </tr>
    """


def _amount_card(inner_rows: str) -> str:
    return f"""
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="
            background: {S.BG_WHITE};
            border: 1px solid {S.BORDER_COLOR};
            border-radius: 12px;
            margin: 8px 0 24px 0;
        ">
            <tr><td style="padding: 18px 22px;">
                <table width="100%" cellpadding="0" cellspacing="0" border="0">
                    {inner_rows}
                </table>
            </td></tr>
        </table>
    """


def _footnote(text: str) -> str:
    return f"""
        <p style="font-size: {S.FONT_SIZE_SMALL}; color: {S.TEXT_MUTED};
                  line-height: 1.6; margin: 8px 0 0 0;">{text}</p>
    """


# ─────────────────────────────────────────────────────────────────────────────
# 1. Payment receipt (+ invoice PDF attached)
# ─────────────────────────────────────────────────────────────────────────────

class BillingReceiptEmail(BaseEmailService):
    def send(self, email, *, full_name, plan_name, billing_period,
             invoice_number, issued_date, customer_name,
             subtotal_inr, gst_rows, total_inr, supplier_gstin="",
             renews_on=None, payment_method=None, billing_url="#",
             pdf=None) -> bool:
        name = full_name or "there"
        registered = bool(supplier_gstin)
        doc_label = "GST tax invoice" if registered else "invoice"

        rows = _row("Invoice no.", invoice_number)
        rows += _row("Billed to", customer_name or email)
        rows += _row("Date", issued_date)
        rows += _row(f"{plan_name} plan — {billing_period}", _inr(subtotal_inr))
        if registered:
            for label, amount in (gst_rows or []):
                rows += _row(label, _inr(amount))
        rows += _row("Total paid", _inr(total_inr), bold=True, big=True, top_border=True)

        pay_line = ""
        if payment_method or renews_on:
            bits = []
            if payment_method:
                bits.append(f"Paid via {payment_method}")
            if renews_on:
                bits.append(f"Your plan renews on {renews_on}")
            pay_line = f"""<p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; margin: 0 0 8px 0;">{'. '.join(bits)}.</p>"""

        attach_note = " A PDF copy is attached." if pdf else ""
        gstin_line = _footnote(f"GSTIN: {supplier_gstin} · This is a system-generated invoice.") if registered \
            else _footnote("This is a system-generated invoice.")

        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 18px 0;">
                Thanks for your payment. Here's your {doc_label} for the Kylo
                <strong>{plan_name}</strong> plan.{attach_note}
            </p>
            {_amount_card(rows)}
            {pay_line}
            {KyloEmailComponents.button("Download invoice (PDF)", billing_url, style="secondary")}
            {gstin_line}
        """
        html = self.template.build_html(
            title="Payment received",
            greeting=f"Hi {name},",
            body_content=body,
            preheader=f"Your receipt for the Kylo {plan_name} plan",
        )
        text = self.template.build_plain_text(
            title="Payment received",
            greeting=f"Hi {name},",
            body_content=(
                f"Thanks for your payment. {doc_label.capitalize()} {invoice_number}.\n"
                f"{plan_name} plan ({billing_period}): {_inr(subtotal_inr)}\n"
                f"Total paid: {_inr(total_inr)}\n"
                + (f"Renews on {renews_on}.\n" if renews_on else "")
                + f"View invoices: {billing_url}"
            ),
        )
        attachments = None
        if pdf:
            filename, content = pdf
            attachments = [(filename, content, "application/pdf")]
        return self._send(f"Payment received — {plan_name} plan", email, html, text,
                          attachments=attachments)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Payment failed / dunning
# ─────────────────────────────────────────────────────────────────────────────

class BillingPaymentFailedEmail(BaseEmailService):
    def send(self, email, *, full_name, plan_name, amount_inr,
             payment_method=None, reason=None, retry_dates=None,
             pause_on=None, update_url="#", support_email="support@kylo.in",
             final=False) -> bool:
        name = full_name or "there"

        rows = _row("Amount due", _inr(amount_inr), bold=True)
        if payment_method:
            rows += _row("Payment method", payment_method)
        if reason:
            rows += _row("Reason", reason)

        if final:
            intro = (f"We tried again but still couldn't charge your card for the "
                     f"Kylo <strong>{plan_name}</strong> plan, so access is now paused.")
            schedule = ("Update your payment method to restore your chatbots right away.")
        else:
            intro = (f"We couldn't charge your card for the Kylo "
                     f"<strong>{plan_name}</strong> plan renewal.")
            retry_txt = ""
            if retry_dates:
                retry_txt = "We'll automatically retry on " + " and ".join(retry_dates) + ". "
            schedule = retry_txt + "To avoid any interruption, update your payment method now."

        warn = ""
        if pause_on and not final:
            warn = KyloEmailComponents.info_box(
                f"If the payment still fails by <strong>{pause_on}</strong>, your "
                f"chatbots will be paused until billing is resolved.",
                style="warning",
            )

        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 6px 0;">
                {intro}
            </p>
            {_amount_card(rows)}
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 4px 0;">
                {schedule}
            </p>
            {KyloEmailComponents.button("Update payment method", update_url)}
            {warn}
            {_footnote(f'Questions about billing? Write to <a href="mailto:{support_email}" style="color: {S.KYLO_BLUE};">{support_email}</a>.')}
        """
        title = "We've paused your plan" if final else "Your payment didn't go through"
        html = self.template.build_html(
            title=title, greeting=f"Hi {name},", body_content=body,
            preheader=f"Action needed: update your payment method ({_inr(amount_inr)} due)",
        )
        text = self.template.build_plain_text(
            title=title, greeting=f"Hi {name},",
            body_content=(
                f"We couldn't charge your card for the Kylo {plan_name} plan.\n"
                f"Amount due: {_inr(amount_inr)}\n"
                + (f"Reason: {reason}\n" if reason else "")
                + f"Update your payment method: {update_url}"
            ),
        )
        return self._send(f"Payment failed — {plan_name} plan", email, html, text)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Cancellation / expiry / downgrade to Free
# ─────────────────────────────────────────────────────────────────────────────

class BillingSubscriptionEndedEmail(BaseEmailService):
    def send(self, email, *, full_name, plan_name, reason="cancelled",
             access_until=None, reactivate_url="#") -> bool:
        name = full_name or "there"

        if reason == "scheduled":
            title = "Your plan is set to cancel"
            intro = (f"Your Kylo <strong>{plan_name}</strong> plan is scheduled to "
                     f"cancel" + (f" on <strong>{access_until}</strong>" if access_until else "")
                     + ". You'll keep full access until then.")
            cta = "Keep my plan"
        elif reason == "downgraded":
            title = "You're now on the Free plan"
            intro = (f"Your Kylo <strong>{plan_name}</strong> subscription has ended and "
                     f"your account has moved to the Free plan. Your chatbots and data are "
                     f"safe — some limits now apply.")
            cta = "Reactivate my plan"
        elif reason == "expired":
            title = "Your subscription has ended"
            intro = (f"Your Kylo <strong>{plan_name}</strong> subscription has ended and "
                     f"your account is now on the Free plan.")
            cta = "Reactivate my plan"
        else:  # cancelled
            title = "Your subscription is cancelled"
            intro = (f"Your Kylo <strong>{plan_name}</strong> plan has been cancelled"
                     + (f". You have access until <strong>{access_until}</strong>" if access_until else "")
                     + ".")
            cta = "Reactivate my plan"

        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 8px 0;">
                {intro}
            </p>
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 4px 0;">
                Changed your mind? You can come back anytime.
            </p>
            {KyloEmailComponents.button(cta, reactivate_url)}
            {_footnote("If this wasn't you, contact support right away.")}
        """
        html = self.template.build_html(
            title=title, greeting=f"Hi {name},", body_content=body,
            preheader=title,
        )
        text = self.template.build_plain_text(
            title=title, greeting=f"Hi {name},",
            body_content=f"{intro}\n\nReactivate: {reactivate_url}",
        )
        return self._send(title, email, html, text)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Upgrade confirmation ("You're on X")
# ─────────────────────────────────────────────────────────────────────────────

class BillingUpgradeEmail(BaseEmailService):
    def send(self, email, *, full_name, plan_name, gains, price_line,
             dashboard_url="#") -> bool:
        name = full_name or "there"

        gain_rows = ""
        for label, frm, to in (gains or []):
            arrow = f"{frm} → {to}" if frm else to
            gain_rows += f"""
                <tr>
                    <td style="padding: 9px 0; font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; border-top: 1px solid {S.BORDER_LIGHT};">{label}</td>
                    <td style="padding: 9px 0; font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_PRIMARY}; font-weight: 700; text-align: right; border-top: 1px solid {S.BORDER_LIGHT};">{arrow}</td>
                </tr>
            """

        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 16px 0;">
                Your upgrade is live and every {plan_name} feature is unlocked.
                Here's what you just gained:
            </p>
            {_amount_card(gain_rows)}
            {KyloEmailComponents.button("Go to dashboard", dashboard_url)}
            <p style="font-size: {S.FONT_SIZE_SMALL}; color: {S.TEXT_MUTED}; line-height: 1.6; margin: 8px 0 0 0;">
                {price_line} Manage your plan anytime in Settings → Subscription.
            </p>
        """
        title = f"You're on {plan_name} 🎉"
        html = self.template.build_html(
            title=title, greeting=f"Hi {name},", body_content=body,
            preheader=f"Every {plan_name} feature is now unlocked",
        )
        text = self.template.build_plain_text(
            title=f"You're on {plan_name}", greeting=f"Hi {name},",
            body_content=(
                f"Your upgrade to {plan_name} is live.\n"
                + "\n".join(f"- {l}: {(f'{f} -> {t}' if f else t)}" for l, f, t in (gains or []))
                + f"\n\n{price_line}\nDashboard: {dashboard_url}"
            ),
        )
        return self._send(f"You're on {plan_name} 🎉", email, html, text)


# ─────────────────────────────────────────────────────────────────────────────
# 5. Renewal reminder
# ─────────────────────────────────────────────────────────────────────────────

class BillingRenewalReminderEmail(BaseEmailService):
    def send(self, email, *, full_name, plan_name, renews_on, amount_inr,
             manage_url="#") -> bool:
        name = full_name or "there"
        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 8px 0;">
                Your Kylo <strong>{plan_name}</strong> plan will renew on
                <strong>{renews_on}</strong> for {_inr(amount_inr)}. No action is
                needed — we'll charge your saved payment method automatically.
            </p>
            {KyloEmailComponents.button("Manage subscription", manage_url, style="secondary")}
            {_footnote("Want to make changes? You can upgrade, downgrade, or cancel before the renewal date.")}
        """
        html = self.template.build_html(
            title="Your plan renews soon", greeting=f"Hi {name},", body_content=body,
            preheader=f"{plan_name} renews on {renews_on}",
        )
        text = self.template.build_plain_text(
            title="Your plan renews soon", greeting=f"Hi {name},",
            body_content=(f"Your {plan_name} plan renews on {renews_on} for "
                          f"{_inr(amount_inr)}.\nManage: {manage_url}"),
        )
        return self._send(f"Your {plan_name} plan renews on {renews_on}", email, html, text)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Card / mandate expiring
# ─────────────────────────────────────────────────────────────────────────────

class BillingCardExpiryEmail(BaseEmailService):
    def send(self, email, *, full_name, card_label=None, update_url="#") -> bool:
        name = full_name or "there"
        card_txt = f"Your saved card ({card_label}) " if card_label else "Your saved payment method "
        body = f"""
            <p style="font-size: {S.FONT_SIZE_NORMAL}; color: {S.TEXT_SECONDARY}; line-height: 1.7; margin: 0 0 8px 0;">
                {card_txt}is expiring soon. Update it now so your next renewal goes
                through and your chatbots keep running without interruption.
            </p>
            {KyloEmailComponents.button("Update payment method", update_url)}
            {_footnote("If you've already updated your card, you can ignore this email.")}
        """
        html = self.template.build_html(
            title="Your card is expiring", greeting=f"Hi {name},", body_content=body,
            preheader="Update your payment method to avoid interruption",
        )
        text = self.template.build_plain_text(
            title="Your card is expiring", greeting=f"Hi {name},",
            body_content=f"{card_txt}is expiring soon. Update it: {update_url}",
        )
        return self._send("Your payment method is expiring", email, html, text)
