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
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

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

    # Brand logo: prefer a configured remote URL (INVOICE_LOGO_URL, e.g. S3) so
    # the logo is managed in one place; WeasyPrint fetches it at render time.
    # If unset, fall back to the bundled icon embedded as a data URI — fully
    # self-contained, no network dependency (the more reliable default).
    logo_url = getattr(settings, "INVOICE_LOGO_URL", "") or ""
    if not logo_url:
        import base64
        _logo_path = settings.BASE_DIR / "apps" / "billing" / "branding" / "kylo-logo.png"
        try:
            with open(_logo_path, "rb") as _lf:
                logo_url = "data:image/png;base64," + base64.b64encode(_lf.read()).decode("ascii")
        except Exception as exc:
            logger.warning("Invoice logo not embedded (%s): %s", _logo_path, exc)

    context = {
        "invoice":   invoice,
        "plan":      plan,
        "half_rate": half_rate,
        "logo_url":  logo_url,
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


# ─────────────────────────────────────────────────────────────────────────────
# Billing notification emails (async — webhook handlers / views enqueue these)
# ─────────────────────────────────────────────────────────────────────────────
# Kept off the webhook request path: SES latency / failures must never 500 a
# webhook (which makes Razorpay retry the charge). Each task re-reads its own
# data so it's safe to fire-and-forget via transaction.on_commit(...).

def _billing_url() -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:1111").rstrip("/")
    return f"{base}/profile?tab=subscription"


def _dashboard_url() -> str:
    base = getattr(settings, "FRONTEND_URL", "http://localhost:1111").rstrip("/")
    return f"{base}/chatbots"


def _card_label(sub) -> str | None:
    """'Visa ending 4242' from captured card metadata, or None if unknown."""
    last4 = getattr(sub, "card_last4", "") or ""
    if not last4:
        return None
    network = getattr(sub, "card_network", "") or "Card"
    return f"{network} ending {last4}"


def _fmt_limit(v) -> str:
    if v is None:
        return "—"
    if v == -1:
        return "Unlimited"
    return f"{v:,}"


def _fmt_chars(v) -> str:
    if v is None:
        return "—"
    if v == -1:
        return "Unlimited"
    if v >= 1_000_000:
        return f"{v // 1_000_000}M"
    if v >= 1_000:
        return f"{v // 1_000}K"
    return str(v)


@shared_task(name="billing.send_payment_receipt_email", bind=True,
             max_retries=3, default_retry_delay=120)
def send_payment_receipt_email(self, invoice_id: int):
    """Receipt + invoice PDF (attached). GST rows only when KYLO_GSTIN is set."""
    from decimal import Decimal as D

    from django.core.files.storage import default_storage

    from apps.billing.models import Invoice
    from apps.users.services.email import send_billing_receipt_email

    try:
        invoice = (
            Invoice.objects
            .select_related("subscription__user", "subscription__plan")
            .get(id=invoice_id)
        )
    except Invoice.DoesNotExist:
        return

    sub, plan, user = invoice.subscription, invoice.subscription.plan, invoice.subscription.user
    supplier_gstin = getattr(settings, "KYLO_GSTIN", "") or ""

    gst_rows = []
    if supplier_gstin:
        if invoice.igst_inr and invoice.igst_inr > 0:
            gst_rows = [(f"IGST ({D(plan.gst_rate):.0f}%)", invoice.igst_inr)]
        elif (invoice.cgst_inr or 0) > 0:
            half = (D(plan.gst_rate) / D(2)).quantize(D("0.01"))
            gst_rows = [(f"CGST ({half}%)", invoice.cgst_inr),
                        (f"SGST ({half}%)", invoice.sgst_inr)]

    # Attach the PDF (render on demand if the render task hasn't run yet).
    pdf = None
    try:
        if not invoice.pdf_url:
            render_invoice_pdf(invoice.id)
            invoice.refresh_from_db(fields=["pdf_url"])
        object_key = f"invoices/{invoice.invoice_number.replace('/', '_')}.pdf"
        if default_storage.exists(object_key):
            with default_storage.open(object_key, "rb") as fh:
                pdf = (f"{invoice.invoice_number.replace('/', '_')}.pdf", fh.read())
    except Exception as exc:
        logger.warning("receipt email: PDF attach skipped for invoice %s: %s", invoice_id, exc)

    customer_name = (
        getattr(user, "business_name", "") or getattr(user, "full_name", "") or user.email
    )
    renews_on = sub.current_period_end.strftime("%d %b %Y") if sub.current_period_end else None

    try:
        send_billing_receipt_email(
            user.email,
            full_name=getattr(user, "full_name", "") or "",
            plan_name=plan.display_name,
            billing_period=(plan.billing_period or "monthly"),
            invoice_number=invoice.invoice_number,
            issued_date=invoice.issued_at.strftime("%d %b %Y"),
            customer_name=customer_name,
            subtotal_inr=invoice.subtotal_inr,
            gst_rows=gst_rows,
            total_inr=invoice.total_inr,
            supplier_gstin=supplier_gstin,
            renews_on=renews_on,
            payment_method=_card_label(sub),
            billing_url=_billing_url(),
            pdf=pdf,
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(name="billing.send_payment_failed_email", bind=True,
             max_retries=3, default_retry_delay=120)
def send_payment_failed_email(self, subscription_id: int, final: bool = False):
    from datetime import timedelta

    from apps.billing.models import Subscription
    from apps.users.services.email import send_billing_payment_failed_email

    try:
        sub = Subscription.objects.select_related("user", "plan").get(id=subscription_id)
    except Subscription.DoesNotExist:
        return

    retry_dates = None
    pause_on = None
    if not final and sub.next_payment_attempt_at:
        retry_dates = [
            sub.next_payment_attempt_at.strftime("%d %b"),
            (sub.next_payment_attempt_at + timedelta(days=3)).strftime("%d %b"),
        ]
    if sub.current_period_end:
        pause_on = sub.current_period_end.strftime("%d %b")

    try:
        send_billing_payment_failed_email(
            sub.user.email,
            full_name=getattr(sub.user, "full_name", "") or "",
            plan_name=sub.plan.display_name,
            amount_inr=sub.plan.price_inr,
            payment_method=_card_label(sub),
            reason=None,
            retry_dates=retry_dates,
            pause_on=pause_on,
            update_url=_billing_url(),
            support_email=getattr(settings, "KYLO_SUPPORT_EMAIL", "support@kylo.in"),
            final=final,
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(name="billing.send_subscription_ended_email", bind=True,
             max_retries=3, default_retry_delay=120)
def send_subscription_ended_email(self, subscription_id: int, reason: str = "cancelled",
                                  plan_name: str | None = None):
    from apps.billing.models import Subscription
    from apps.users.services.email import send_billing_subscription_ended_email

    try:
        sub = Subscription.objects.select_related("user", "plan").get(id=subscription_id)
    except Subscription.DoesNotExist:
        return

    access_until = sub.current_period_end.strftime("%d %b %Y") if sub.current_period_end else None
    try:
        send_billing_subscription_ended_email(
            sub.user.email,
            full_name=getattr(sub.user, "full_name", "") or "",
            plan_name=plan_name or sub.plan.display_name,
            reason=reason,
            access_until=access_until,
            reactivate_url=_billing_url(),
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(name="billing.send_upgrade_email", bind=True,
             max_retries=3, default_retry_delay=120)
def send_upgrade_email(self, subscription_id: int, old_plan_id: int | None = None):
    from apps.billing.models import Plan, Subscription
    from apps.users.services.email import send_billing_upgrade_email

    try:
        sub = Subscription.objects.select_related("user", "plan").get(id=subscription_id)
    except Subscription.DoesNotExist:
        return

    new_plan = sub.plan
    old_plan = Plan.objects.filter(id=old_plan_id).first() if old_plan_id else None

    def pair(attr, fmt):
        new_v = fmt(getattr(new_plan, attr, None))
        old_v = fmt(getattr(old_plan, attr, None)) if old_plan else None
        return old_v, new_v

    co, cn = pair("max_chatbots", _fmt_limit)
    vo, vn = pair("max_conversations_per_month", _fmt_limit)
    ko, kn = pair("max_kb_characters", _fmt_chars)
    gains = [
        ("Chatbots", co, cn),
        ("Conversations / month", vo, vn),
        ("Knowledge base", ko, kn),
    ]

    registered = bool(getattr(settings, "KYLO_GSTIN", "") or "")
    period = "yr" if new_plan.billing_period == Plan.BILLING_YEARLY else "mo"
    from decimal import Decimal as D
    price = f"₹{D(str(new_plan.price_inr)):,.0f}"
    price_line = f"You'll be billed {price}/{period}{' + GST' if registered else ''}, starting today."

    try:
        send_billing_upgrade_email(
            sub.user.email,
            full_name=getattr(sub.user, "full_name", "") or "",
            plan_name=new_plan.display_name,
            gains=gains,
            price_line=price_line,
            dashboard_url=_dashboard_url(),
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(name="billing.send_card_expiry_reminder", bind=True,
             max_retries=3, default_retry_delay=120)
def send_card_expiry_reminder(self, subscription_id: int, card_label: str | None = None):
    """
    Card / mandate expiring reminder. Call this when a card-expiry signal is
    available (e.g. from a Razorpay token expiry feed). There is no beat job
    yet because we don't persist the card expiry date — wire that source, then
    schedule this.
    """
    from apps.billing.models import Subscription
    from apps.users.services.email import send_billing_card_expiry_email

    try:
        sub = Subscription.objects.select_related("user").get(id=subscription_id)
    except Subscription.DoesNotExist:
        return
    try:
        send_billing_card_expiry_email(
            sub.user.email,
            full_name=getattr(sub.user, "full_name", "") or "",
            card_label=card_label,
            update_url=_billing_url(),
        )
    except Exception as exc:
        raise self.retry(exc=exc)


# ─────────────────────────────────────────────────────────────────────────────
# Proactive beat jobs — expiry backstop + renewal reminders
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="billing.expire_lapsed_subscriptions")
def expire_lapsed_subscriptions() -> dict:
    """
    Safety net for missed cancel/halt webhooks. Policy: access lasts until the
    LAST PAID period end, then the account drops to Free. A small grace window
    (BILLING_EXPIRY_GRACE_HOURS, default 24h) avoids racing a renewal charge
    whose `subscription.charged` webhook is still in flight — a successful charge
    advances current_period_end into the future, so renewed subs never match.

    Idempotent: once moved to Free a sub no longer matches the filter.
    """
    from datetime import timedelta

    from apps.billing.models import Plan, Subscription

    grace_hours = getattr(settings, "BILLING_EXPIRY_GRACE_HOURS", 24)
    cutoff = timezone.now() - timedelta(hours=grace_hours)

    free_plan = Plan.objects.filter(is_free=True, is_active=True).first()
    if not free_plan:
        logger.error("expire_lapsed_subscriptions: no active free plan — aborting")
        return {"error": "no_free_plan"}

    actionable = (
        Subscription.STATUS_ACTIVE, Subscription.STATUS_PAST_DUE,
        Subscription.STATUS_HALTED, Subscription.STATUS_CANCELLED,
    )
    candidate_ids = list(
        Subscription.objects
        .filter(current_period_end__lt=cutoff, status__in=actionable)
        .exclude(plan__is_free=True)
        .values_list("id", flat=True)
    )

    downgraded = 0
    for sub_id in candidate_ids:
        with transaction.atomic():
            sub = (
                Subscription.objects.select_for_update()
                .select_related("plan").get(id=sub_id)
            )
            # Re-check under the lock — a charge may have advanced/renewed the
            # row between the query and acquiring the lock.
            if sub.plan.is_free or sub.status not in actionable:
                continue
            if sub.current_period_end and sub.current_period_end >= cutoff:
                continue

            old_plan_name = sub.plan.display_name
            sub.plan = free_plan
            sub.status = Subscription.STATUS_ACTIVE   # Free is an active plan
            sub.cancel_at_period_end = False
            sub.pending_plan = None
            sub.next_payment_attempt_at = None
            sub.save(update_fields=[
                "plan", "status", "cancel_at_period_end",
                "pending_plan", "next_payment_attempt_at", "updated_at",
            ])
            downgraded += 1
            transaction.on_commit(
                lambda sid=sub_id, name=old_plan_name:
                send_subscription_ended_email.delay(sid, "downgraded", name)
            )

    if downgraded:
        logger.info("expire_lapsed_subscriptions: downgraded %s sub(s) to Free", downgraded)
    return {"downgraded": downgraded, "scanned": len(candidate_ids)}


@shared_task(name="billing.send_renewal_reminders")
def send_renewal_reminders(days_before: int = 3) -> dict:
    """
    Email active paid subscribers whose plan renews in ~`days_before` days.
    Runs daily; the 1-day window means each sub is reminded exactly once.
    """
    from datetime import timedelta

    from apps.billing.models import Subscription
    from apps.users.services.email import send_billing_renewal_reminder_email

    now = timezone.now()
    window_start = now + timedelta(days=days_before)
    window_end = window_start + timedelta(days=1)

    subs = (
        Subscription.objects
        .filter(
            status=Subscription.STATUS_ACTIVE,
            cancel_at_period_end=False,
            current_period_end__gte=window_start,
            current_period_end__lt=window_end,
        )
        .exclude(plan__is_free=True)
        .select_related("user", "plan")
    )

    sent = 0
    for sub in subs:
        try:
            send_billing_renewal_reminder_email(
                sub.user.email,
                full_name=getattr(sub.user, "full_name", "") or "",
                plan_name=sub.plan.display_name,
                renews_on=sub.current_period_end.strftime("%d %b %Y"),
                amount_inr=sub.plan.price_inr,
                manage_url=_billing_url(),
            )
            sent += 1
        except Exception as exc:
            logger.warning("renewal reminder failed for sub %s: %s", sub.id, exc)
    return {"sent": sent}


# ─────────────────────────────────────────────────────────────────────────────
# Saved card metadata + card-expiry reminders
# ─────────────────────────────────────────────────────────────────────────────

@shared_task(name="billing.capture_payment_method", bind=True,
             max_retries=3, default_retry_delay=300)
def capture_payment_method(self, subscription_id: int, payment_id: str):
    """
    After a successful charge, fetch the card behind it from Razorpay and store
    last4 / network / expiry on the subscription. Powers the "Visa ending 4242"
    line on emails and the card-expiry reminder. UPI / netbanking mandates have
    no card → no-op. Runs async so no Razorpay call sits on the webhook path.
    """
    from apps.billing.models import Subscription
    from apps.billing.services.razorpay_service import get_client

    try:
        sub = Subscription.objects.get(id=subscription_id)
    except Subscription.DoesNotExist:
        return

    client = get_client()
    try:
        payment = client.payment.fetch(payment_id)
    except Exception as exc:
        logger.warning("capture_payment_method: payment fetch failed (%s): %s", payment_id, exc)
        raise self.retry(exc=exc)

    if not isinstance(payment, dict) or payment.get("method") != "card":
        return  # not a card mandate — nothing to store

    card = payment.get("card") if isinstance(payment.get("card"), dict) else None
    card_id = payment.get("card_id")
    # The payment's nested card usually omits expiry — fetch the card for it.
    if card_id and (not card or not card.get("expiry_month")):
        try:
            fetched = client.card.fetch(card_id)
            if isinstance(fetched, dict):
                card = fetched
        except Exception as exc:
            logger.warning("capture_payment_method: card fetch failed (%s): %s", card_id, exc)
    if not card:
        return

    last4 = (card.get("last4") or "")[:4]
    network = (card.get("network") or "")[:20]
    try:
        em = int(card.get("expiry_month")) if card.get("expiry_month") else None
        ey = int(card.get("expiry_year")) if card.get("expiry_year") else None
    except (TypeError, ValueError):
        em = ey = None

    changed = (
        sub.card_last4 != last4
        or sub.card_expiry_month != em
        or sub.card_expiry_year != ey
    )
    sub.card_last4 = last4
    sub.card_network = network
    sub.card_expiry_month = em
    sub.card_expiry_year = ey
    if changed:
        sub.card_expiry_reminded_at = None  # new card → allow a fresh reminder
    sub.save(update_fields=[
        "card_last4", "card_network", "card_expiry_month",
        "card_expiry_year", "card_expiry_reminded_at", "updated_at",
    ])


@shared_task(name="billing.send_card_expiry_reminders")
def send_card_expiry_reminders() -> dict:
    """
    Daily: email active paid subscribers whose saved card expires this month or
    next (or is already expired but never reminded). card_expiry_reminded_at
    gates it to once per card; capture_payment_method resets it on a new card.
    """
    from apps.billing.models import Subscription
    from apps.users.services.email import send_billing_card_expiry_email

    now = timezone.now()
    nxt_y, nxt_m = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)

    subs = (
        Subscription.objects
        .filter(
            status=Subscription.STATUS_ACTIVE,
            card_expiry_year__isnull=False,
            card_expiry_month__isnull=False,
            card_expiry_reminded_at__isnull=True,
        )
        .exclude(plan__is_free=True)
        .select_related("user")
    )

    sent = 0
    for sub in subs:
        # Expires this month / next month / already lapsed (and unreminded).
        if (sub.card_expiry_year, sub.card_expiry_month) > (nxt_y, nxt_m):
            continue
        try:
            send_billing_card_expiry_email(
                sub.user.email,
                full_name=getattr(sub.user, "full_name", "") or "",
                card_label=_card_label(sub),
                update_url=_billing_url(),
            )
            sub.card_expiry_reminded_at = timezone.now()
            sub.save(update_fields=["card_expiry_reminded_at", "updated_at"])
            sent += 1
        except Exception as exc:
            logger.warning("card expiry reminder failed for sub %s: %s", sub.id, exc)
    return {"sent": sent}
