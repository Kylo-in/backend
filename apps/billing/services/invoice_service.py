# apps/billing/services/invoice_service.py
#
# Issues GST tax invoices for Indian SaaS billing.
#
# Why this module exists separately from webhook_service:
#   - Webhooks deliver "money moved." Invoices are the customer-facing tax
#     document — they have to satisfy CGST/SGST/IGST rules, follow a gapless
#     per-fiscal-year numbering series, and stay reproducible (re-emitting the
#     same period for the same subscription must not create a second
#     invoice).
#   - Other code paths will issue invoices too: proration on upgrade,
#     manual support adjustments, annual renewal one-shots. Centralizing
#     here keeps the GST math and numbering policy in one place.
#
# Numbering rules (India GST § 31 / Rule 46):
#   - Continuous, gapless per fiscal year (Apr–Mar)
#   - Each invoice number unique across the entity, never reused, never edited
#   - Suppressed numbers are treated as evasion in audits, so we use
#     select_for_update inside a transaction to guarantee atomic increment.

from __future__ import annotations

import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction

from apps.billing.models import Invoice, InvoiceCounter

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Fiscal year + place-of-supply helpers
# ─────────────────────────────────────────────────────────────────────────────

def fiscal_year_for(d: date) -> str:
    """
    Convert a date to the Indian fiscal year string.

    April 1 2026 → "2026-27"
    March 31 2027 → "2026-27"
    April 1 2027 → "2027-28"
    """
    if d.month >= 4:
        start = d.year
    else:
        start = d.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def is_intra_state(customer_state_code: str, our_state_code: str) -> bool:
    """
    GST is intra-state (CGST+SGST) when supplier and recipient are in the
    same state code; otherwise it's inter-state (IGST). Falls back to
    intra-state when the customer hasn't provided a state — defensive default
    because miscategorizing as IGST is harder to correct later than CGST+SGST.
    """
    if not customer_state_code:
        return True
    return customer_state_code.strip().upper() == our_state_code.strip().upper()


# ─────────────────────────────────────────────────────────────────────────────
# Invoice number allocation
# ─────────────────────────────────────────────────────────────────────────────

def _next_invoice_number(fiscal_year: str) -> str:
    """
    Atomically allocate the next invoice number for the fiscal year.
    Caller is expected to be inside transaction.atomic() — the select_for_update
    will fail without it.

    Format: "{PREFIX}/{FY}/{6-digit number}", e.g. "KYL/2026-27/000123".
    """
    counter, _ = InvoiceCounter.objects.select_for_update().get_or_create(
        fiscal_year=fiscal_year,
    )
    counter.last_number += 1
    counter.save(update_fields=["last_number", "updated_at"])

    prefix = getattr(settings, "INVOICE_NUMBER_PREFIX", "KYL")
    return f"{prefix}/{fiscal_year}/{counter.last_number:06d}"


# ─────────────────────────────────────────────────────────────────────────────
# GST math
# ─────────────────────────────────────────────────────────────────────────────

def _q(x) -> Decimal:
    """Quantize to 2 decimal places, banker's rounding off — GST uses HALF_UP."""
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _compute_gst(subtotal: Decimal, rate_pct: Decimal, intra_state: bool) -> dict:
    """
    Compute the four-way GST split for an invoice line.

    Returns:
        {"cgst": Decimal, "sgst": Decimal, "igst": Decimal, "total": Decimal}

    Intra-state (CGST+SGST): rate is split evenly across both. So 18% becomes
    9% CGST + 9% SGST. Each is rounded independently to two decimals; the
    halves may diverge by ₹0.01 on odd subtotals — that's standard.

    Inter-state (IGST): the full rate applied as IGST.
    """
    subtotal = _q(subtotal)
    rate = Decimal(rate_pct) / Decimal(100)

    if intra_state:
        half_rate = rate / Decimal(2)
        cgst = _q(subtotal * half_rate)
        sgst = _q(subtotal * half_rate)
        igst = Decimal("0.00")
    else:
        cgst = Decimal("0.00")
        sgst = Decimal("0.00")
        igst = _q(subtotal * rate)

    total = _q(subtotal + cgst + sgst + igst)
    return {"cgst": cgst, "sgst": sgst, "igst": igst, "total": total}


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def issue_invoice(
    subscription,
    *,
    period_start: date,
    period_end: date,
    payment=None,
    subtotal_inr: Decimal | None = None,
    status: str = Invoice.STATUS_ISSUED,
) -> Invoice:
    """
    Create (or return existing) Invoice for one billing event on a subscription.

    Idempotency: (subscription, period_start, period_end) is treated as a
    natural key. Calling twice for the same period returns the existing
    Invoice rather than allocating a second number. This matters because:
      - `handle_charged` can re-run if the transaction rolls back and Razorpay
        retries the same webhook event.
      - Manual support replays should NOT consume a fresh number; that would
        leave gaps in the audit series.

    Args:
        subscription   — Subscription model instance (paid; not trial)
        period_start   — billing period start (date)
        period_end     — billing period end (date)
        payment        — optional Payment row to attach (set after the
                         money actually arrived; left None for proration
                         drafts that haven't been charged yet)
        subtotal_inr   — ex-GST amount in INR. Defaults to the plan price,
                         which is the right answer for vanilla renewals.
                         Pass a custom value for proration / refunds.
        status         — Invoice.STATUS_ISSUED for "money landed" events,
                         Invoice.STATUS_DRAFT for proration previews.

    PDF generation is intentionally deferred: this function leaves pdf_url
    blank. A follow-up Celery task will render and upload the PDF, then
    update the row. Keeping rendering out of the request path means a
    template bug never blocks a charge.
    """
    if subscription.plan is None:
        raise ValueError("Cannot issue invoice for a subscription without a plan.")

    # ── Idempotent re-issue ──────────────────────────────────────────────
    existing = Invoice.objects.filter(
        subscription=subscription,
        period_start=period_start,
        period_end=period_end,
    ).first()
    if existing:
        # Attach the payment if it just landed and we didn't have one before.
        if payment and not existing.payment_id:
            existing.payment    = payment
            existing.status     = Invoice.STATUS_PAID
            existing.save(update_fields=["payment", "status", "updated_at"])
        return existing

    # ── Compute subtotal + GST ───────────────────────────────────────────
    plan = subscription.plan
    if subtotal_inr is None:
        subtotal_inr = plan.price_inr

    our_state    = getattr(settings, "KYLO_STATE_CODE", "MH")
    customer_state = subscription.billing_state_code or our_state
    intra        = is_intra_state(customer_state, our_state)
    gst          = _compute_gst(subtotal_inr, plan.gst_rate, intra)

    # ── Allocate gapless invoice number + persist ────────────────────────
    fy = fiscal_year_for(period_start)
    with transaction.atomic():
        number = _next_invoice_number(fy)

        invoice = Invoice.objects.create(
            subscription=subscription,
            payment=payment,
            invoice_number=number,
            period_start=period_start,
            period_end=period_end,
            subtotal_inr=_q(subtotal_inr),
            cgst_inr=gst["cgst"],
            sgst_inr=gst["sgst"],
            igst_inr=gst["igst"],
            total_inr=gst["total"],
            gstin=subscription.gst_number,
            place_of_supply=customer_state,
            hsn_code=plan.hsn_code,
            status=(Invoice.STATUS_PAID if payment else status),
        )

        # Render the PDF asynchronously — on commit, so a transaction rollback
        # (e.g. webhook handler failing afterward) doesn't leave an orphan PDF
        # on storage pointing at a row that never existed. Import inside the
        # function body so this module is safely importable when Celery isn't
        # configured (CI, ad-hoc shell sessions).
        from apps.billing.tasks import render_invoice_pdf
        invoice_id = invoice.id
        transaction.on_commit(
            lambda: render_invoice_pdf.delay(invoice_id)
        )

    logger.info(
        "Issued invoice %s for sub %s (%s, ₹%s incl. GST)",
        invoice.invoice_number, subscription.id, fy, invoice.total_inr,
    )
    return invoice
