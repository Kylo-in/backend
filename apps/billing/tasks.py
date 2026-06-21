# apps/billing/tasks.py
#
# Celery tasks for the billing app. Today: invoice PDF rendering. Future:
# dunning emails, monthly statement emails, S3 garbage collection.
#
# Why these are tasks (not inline calls):
#   - PDF rendering can take 500ms–3s. Keeping it off the request path
#     stops a template bug from blocking a webhook ACK (which would
#     trigger Razorpay to retry the charge).
#   - Storage uploads are flaky — we want retries on transient S3 errors
#     without re-running the whole invoice issuance logic.

from __future__ import annotations

import logging
from decimal import Decimal

from celery import shared_task
from django.conf import settings
from django.template.loader import render_to_string

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Number → words (Indian numbering convention)
# ─────────────────────────────────────────────────────────────────────────────
# GST invoices conventionally include the amount in words. Indian convention
# uses lakh/crore not million/billion. Kept as a small dependency-free helper
# rather than pulling in num2words just for one render path.

_UNITS = [
    "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen",
]
_TENS = [
    "", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy",
    "Eighty", "Ninety",
]


def _two_digits_to_words(n: int) -> str:
    if n < 20:
        return _UNITS[n]
    return (_TENS[n // 10] + ("" if n % 10 == 0 else " " + _UNITS[n % 10])).strip()


def _hundreds_to_words(n: int) -> str:
    if n == 0:
        return ""
    parts = []
    if n >= 100:
        parts.append(_UNITS[n // 100] + " Hundred")
        n %= 100
    if n > 0:
        parts.append(_two_digits_to_words(n))
    return " ".join(parts)


def amount_to_indian_words(amount) -> str:
    """
    Convert a Decimal/float/int rupee amount to Indian-numbering words.
    Returns "Rupees X and Y Paise Only".
    """
    amt = Decimal(amount).quantize(Decimal("0.01"))
    rupees = int(amt)
    paise  = int((amt - rupees) * 100)

    if rupees == 0:
        rupees_words = "Zero"
    else:
        # Split into crore, lakh, thousand, hundred chunks (Indian system).
        crore     = rupees // 10_000_000
        lakh      = (rupees // 100_000) % 100
        thousand  = (rupees // 1_000) % 100
        hundred   = rupees % 1_000

        chunks = []
        if crore:    chunks.append(f"{_two_digits_to_words(crore)} Crore")
        if lakh:     chunks.append(f"{_two_digits_to_words(lakh)} Lakh")
        if thousand: chunks.append(f"{_two_digits_to_words(thousand)} Thousand")
        if hundred:  chunks.append(_hundreds_to_words(hundred))
        rupees_words = " ".join(c for c in chunks if c)

    if paise:
        return f"Rupees {rupees_words} and {_two_digits_to_words(paise)} Paise Only"
    return f"Rupees {rupees_words} Only"


# ─────────────────────────────────────────────────────────────────────────────
# Main task — render + upload + update row
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(
    name="billing.render_invoice_pdf",
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,    # cap at 5 min
    max_retries=5,
    acks_late=True,
)
def render_invoice_pdf(invoice_id: int) -> str:
    """
    Render the PDF for a single Invoice and update its `pdf_url`.

    Idempotent: re-running for the same invoice_id overwrites the existing
    file (storage backends handle that), and the URL we save replaces any
    previous value. Safe to fire from a webhook retry path.

    Returns the public URL on success. Raises on any error so Celery
    auto-retries with exponential backoff.
    """
    # Late imports keep `tasks.py` cheap to load at Celery startup — Django
    # may not be fully ready when the worker imports its task registry.
    from apps.billing.models import Invoice
    from apps.billing.services.pdf_storage import save_invoice_pdf
    from weasyprint import HTML

    invoice = (
        Invoice.objects
        .select_related("subscription__user", "subscription__plan", "payment")
        .get(id=invoice_id)
    )

    # ── Build template context ─────────────────────────────────────────
    sub = invoice.subscription
    customer = sub.user
    plan = sub.plan

    # The half-rate label (CGST 9% / SGST 9% for 18% intra-state) — computed
    # here rather than in the template because Django templates can't do
    # decimal math on the rate.
    from decimal import Decimal as D
    half_rate = (D(plan.gst_rate) / D(2)).quantize(D("0.01"))

    context = {
        "invoice":   invoice,
        "plan":      plan,
        "half_rate": half_rate,
        "amount_words": amount_to_indian_words(invoice.total_inr),
        "supplier": {
            "legal_name": settings.KYLO_LEGAL_NAME,
            "address":    settings.KYLO_ADDRESS,
            "gstin":      settings.KYLO_GSTIN,
            "email":      settings.KYLO_SUPPORT_EMAIL,
            "state_code": settings.KYLO_STATE_CODE,
        },
        "customer": {
            "name":  (getattr(customer, "full_name", "") or customer.email),
            "email": customer.email,
            "gstin": invoice.gstin,
        },
    }

    html_string = render_to_string("billing/invoice.html", context)

    # `base_url` lets WeasyPrint resolve any relative image/CSS links to
    # static files on disk. We don't ship any today but this keeps the door
    # open for a logo image without rewriting the call site.
    pdf_bytes = HTML(string=html_string, base_url=settings.MEDIA_ROOT).write_pdf()
    logger.info(
        "Rendered invoice PDF: %s (%d bytes)",
        invoice.invoice_number, len(pdf_bytes),
    )

    _path, public_url = save_invoice_pdf(invoice.invoice_number, pdf_bytes)

    # Save without firing post_save signals to avoid loops if someone later
    # adds an Invoice signal handler.
    Invoice.objects.filter(id=invoice.id).update(pdf_url=public_url)
    return public_url


# ─────────────────────────────────────────────────────────────────────────────
# Invoice reconciliation sweep (backstop for missed subscription.charged hooks)
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="billing.reconcile_invoices")
def reconcile_invoices(limit: int | None = None, dry_run: bool = False) -> dict:
    """
    Periodic backstop: issue GST invoices for paid subscription charges whose
    webhook never landed. Replays the real Razorpay charge through the same
    handler the webhook uses (see reconcile_service).

    Self-locking via the cache: if a previous sweep is still running we skip,
    so a slow run can't stack with the next beat tick. The lock auto-expires so
    a crashed worker can't wedge the schedule. No autoretry — the next 15-min
    tick is the retry.
    """
    from django.core.cache import cache

    from apps.billing.services.reconcile_service import DEFAULT_LIMIT, reconcile_all

    lock_id = "billing:reconcile_invoices:lock"
    # cache.add is atomic on Redis — returns False if the key already exists.
    if not cache.add(lock_id, "1", timeout=10 * 60):
        logger.info("reconcile_invoices: a sweep is already running — skipping this tick")
        return {"skipped_locked": True}

    try:
        return reconcile_all(limit=limit or DEFAULT_LIMIT, dry_run=dry_run)
    finally:
        cache.delete(lock_id)
