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
from datetime import date, datetime, timezone as dt_timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, transaction

from apps.billing.models import Invoice, InvoiceCounter

logger = logging.getLogger(__name__)

# India runs on a single timezone. Invoice calendar dates (and therefore the
# fiscal-year a number is allocated in) must be computed in IST, not UTC —
# otherwise a charge captured just after midnight IST lands on the previous UTC
# day, and at the Mar-31/Apr-01 seam in the WRONG fiscal year.
_IST = ZoneInfo("Asia/Kolkata")


def to_ist_date(value):
    """
    Calendar date in India for a value that may be a tz-aware datetime, a naive
    (assumed-UTC) datetime, or already a date. Returns None for None.

    Use this at every call site that turns a Razorpay/stored timestamp into an
    invoice `period_start` / `period_end`.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt_timezone.utc)
        return value.astimezone(_IST).date()
    return value  # already a date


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

def _find_existing(subscription, razorpay_payment_id: str,
                   period_start: date, period_end: date):
    """
    Locate an already-issued invoice for this billing event.

    Dedupe key precedence:
      1. razorpay_payment_id when present — the durable, charge-scoped key. One
         capture maps to exactly one tax invoice regardless of how period dates
         were rounded by whichever path issued it (closes the verify-vs-webhook
         date-drift duplicate).
      2. (subscription, period_start, period_end) otherwise — used by unpaid
         DRAFT proration holds that have no payment id yet.
    """
    if razorpay_payment_id:
        inv = Invoice.objects.filter(
            razorpay_payment_id=razorpay_payment_id
        ).first()
        if inv:
            return inv
        # Fall through: a DRAFT for this period may already exist with no
        # payment id yet (proration issues the draft before the charge lands).
        # We want to attach to it, not mint a second invoice.
    return Invoice.objects.filter(
        subscription=subscription,
        period_start=period_start,
        period_end=period_end,
    ).first()


def _maybe_enrich(existing: Invoice, *, payment, razorpay_payment_id: str,
                  source: str) -> Invoice:
    """Backfill payment / id / source onto a pre-existing invoice (idempotent)."""
    fields = []
    if payment and not existing.payment_id:
        existing.payment = payment
        existing.status  = Invoice.STATUS_PAID
        fields += ["payment", "status"]
    if razorpay_payment_id and not existing.razorpay_payment_id:
        existing.razorpay_payment_id = razorpay_payment_id
        fields.append("razorpay_payment_id")
    if source and not existing.source:
        existing.source = source
        fields.append("source")
    if fields:
        existing.save(update_fields=fields + ["updated_at"])
    return existing


def issue_invoice(
    subscription,
    *,
    period_start: date,
    period_end: date,
    payment=None,
    subtotal_inr: Decimal | None = None,
    status: str = Invoice.STATUS_ISSUED,
    razorpay_payment_id: str = "",
    source: str = "",
) -> Invoice:
    """
    Create (or return existing) Invoice for one billing event on a subscription.

    Idempotency: a paid charge is keyed by `razorpay_payment_id` (one capture →
    one invoice); unpaid proration drafts fall back to the
    (subscription, period_start, period_end) natural key. The existence check,
    number allocation and row create all run UNDER the per-fiscal-year counter
    lock, so two racing callers (webhook + reconciler, or overlapping sweeps)
    can never both create a row — the second waits, sees the first, and returns
    it. The partial-unique constraint on `razorpay_payment_id` is the final
    backstop.

    Args:
        subscription        — Subscription instance (paid; not trial)
        period_start/end    — billing period (IST dates — see to_ist_date)
        payment             — optional Payment row to attach
        subtotal_inr        — ex-GST amount; defaults to the plan price
        status              — ISSUED for charges, DRAFT for proration previews
        razorpay_payment_id — charge-scoped dedupe key. Derived from `payment`
                              when not passed explicitly.
        source              — audit tag (Invoice.SOURCE_*)

    PDF generation is deferred to a Celery task; this leaves pdf_url blank.
    """
    if subscription.plan is None:
        raise ValueError("Cannot issue invoice for a subscription without a plan.")

    # Prefer an explicit id, else derive from the attached payment so existing
    # callers that only pass `payment=` still get charge-scoped dedupe.
    rp_pay_id = razorpay_payment_id or (
        getattr(payment, "razorpay_payment_id", "") if payment else ""
    )

    # ── Compute subtotal + GST (no DB work; safe before the lock) ─────────
    plan = subscription.plan
    if subtotal_inr is None:
        subtotal_inr = plan.price_inr

    our_state      = getattr(settings, "KYLO_STATE_CODE", "MH")
    customer_state = subscription.billing_state_code or our_state
    intra          = is_intra_state(customer_state, our_state)
    gst            = _compute_gst(subtotal_inr, plan.gst_rate, intra)

    fy = fiscal_year_for(period_start)

    with transaction.atomic():
        # 1. Acquire the per-FY counter lock FIRST so the dedupe-then-create
        #    below is atomic against any concurrent issuer (closes R1).
        counter, _ = InvoiceCounter.objects.select_for_update().get_or_create(
            fiscal_year=fy,
        )

        # 2. Dedupe under the lock.
        existing = _find_existing(subscription, rp_pay_id, period_start, period_end)
        if existing:
            return _maybe_enrich(
                existing, payment=payment,
                razorpay_payment_id=rp_pay_id, source=source,
            )

        # 3. Allocate the gapless number from the locked counter.
        counter.last_number += 1
        counter.save(update_fields=["last_number", "updated_at"])
        prefix = getattr(settings, "INVOICE_NUMBER_PREFIX", "KYL")
        number = f"{prefix}/{fy}/{counter.last_number:06d}"

        # 4. Create. A savepoint isolates the (near-impossible, since we hold
        #    the FY lock) cross-race on the partial-unique payment id: on
        #    collision we release the just-allocated number to stay gapless and
        #    return whoever won.
        try:
            with transaction.atomic():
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
                    razorpay_payment_id=rp_pay_id,
                    source=source,
                )
        except IntegrityError:
            counter.last_number -= 1
            counter.save(update_fields=["last_number", "updated_at"])
            existing = _find_existing(subscription, rp_pay_id, period_start, period_end)
            if existing:
                logger.warning(
                    "issue_invoice raced on payment %s — returning existing %s",
                    rp_pay_id, existing.invoice_number,
                )
                return _maybe_enrich(
                    existing, payment=payment,
                    razorpay_payment_id=rp_pay_id, source=source,
                )
            raise

        # Render the PDF asynchronously, on commit, so a later rollback never
        # leaves an orphan PDF pointing at a row that never committed.
        from apps.billing.tasks import render_invoice_pdf
        invoice_id = invoice.id
        transaction.on_commit(lambda: render_invoice_pdf.delay(invoice_id))

    logger.info(
        "Issued invoice %s for sub %s (%s, ₹%s incl. GST, source=%s)",
        invoice.invoice_number, subscription.id, fy, invoice.total_inr,
        source or "—",
    )
    return invoice
