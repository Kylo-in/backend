# apps/billing/services/webhook_service.py
#
# Razorpay webhook event handlers.
#
# Each handler is idempotent on its OWN by design — additionally, the caller
# (views.razorpay_webhook) guarantees one-shot delivery via WebhookEvent.
# Handlers return True if they took action, False if they intentionally
# ignored the event. Returning False marks the WebhookEvent as 'ignored'
# instead of 'processed', which is useful for support when triaging.

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Lifecycle handlers — flip Subscription.status based on Razorpay events
# ─────────────────────────────────────────────────────────────────────────────

def apply_subscription_charge(
    sub_entity: dict,
    pay_entity: dict,
    *,
    event_type: str,
    source: str,
    raw_payload: dict | None = None,
    reset_usage: bool = True,
) -> bool:
    """
    Shared core for "a subscription charge succeeded": advance the period,
    activate, record the Payment, (optionally) reset usage, and issue the GST
    invoice.

    Called by BOTH the webhook (`handle_charged`) and the reconciliation sweep
    (`reconcile_service`), so a missed webhook replayed from Razorpay produces
    the same financial records as the webhook path. Idempotent throughout:
      - Payment is get_or_create on the unique razorpay_payment_id.
      - issue_invoice dedupes on that same payment id.

    `reset_usage`: the webhook treats a charge as the start of a fresh billing
    period and zeroes the usage meter. The reconciler runs LATE (minutes/hours
    after the charge the webhook missed), by which point the customer has
    legitimately used this period's quota — so it passes reset_usage=False to
    avoid wiping a live counter. It only backfills the Payment + Invoice and
    corrects the period/status, which are idempotent.

    `sub_entity` must carry: id, current_start, current_end.
    `pay_entity` must carry: id, amount (paise). status is optional.
    Returns True when it took action. Raises (so the webhook 500s and Razorpay
    retries) on any hard failure.
    """
    from decimal import Decimal as D

    from apps.billing.models import Payment, Subscription, UsageTracker
    from apps.billing.services.invoice_service import issue_invoice, to_ist_date

    with transaction.atomic():
        subscription = Subscription.objects.select_for_update().get(
            razorpay_subscription_id=sub_entity["id"]
        )

        # Deferred downgrade: if the user requested a plan change, apply it
        # now (the new period starts with the new plan).
        if subscription.pending_plan_id:
            logger.info(
                "Applying pending plan change for %s: %s → %s",
                subscription.user_id,
                subscription.plan_id,
                subscription.pending_plan_id,
            )
            subscription.plan_id = subscription.pending_plan_id
            subscription.pending_plan_id = None

        subscription.status = Subscription.STATUS_ACTIVE
        # Razorpay sends Unix timestamps. Django 5 removed timezone.utc — use
        # stdlib datetime.timezone.utc (aliased as dt_timezone) directly.
        subscription.current_period_start = datetime.fromtimestamp(
            sub_entity["current_start"], tz=dt_timezone.utc
        )
        subscription.current_period_end = datetime.fromtimestamp(
            sub_entity["current_end"], tz=dt_timezone.utc
        )
        subscription.halted_at = None
        # Successful charge clears dunning state regardless of how we got here.
        subscription.retry_count = 0
        subscription.last_payment_attempt_at = timezone.now()
        subscription.next_payment_attempt_at = None
        # A charge for a new period means the subscription is continuing — clear
        # any pending cancellation so a cancel-then-keep-paying user isn't stuck
        # in cancelled-within-period logic forever (get_effective_plan checks
        # this flag). Without this the flag is never reset on a renewal.
        subscription.cancel_at_period_end = False
        subscription.save(update_fields=[
            "plan", "pending_plan",
            "status", "current_period_start", "current_period_end",
            "halted_at", "retry_count",
            "last_payment_attempt_at", "next_payment_attempt_at",
            "cancel_at_period_end",
            "updated_at",
        ])

        # get_or_create (not create) so the webhook and the reconciler can't
        # both insert the same capture — razorpay_payment_id is unique and an
        # unconditional create would IntegrityError on the second path.
        payment, pay_created = Payment.objects.get_or_create(
            razorpay_payment_id=pay_entity["id"],
            defaults={
                "subscription": subscription,
                "amount_inr":   D(pay_entity["amount"]) / D(100),
                "status":       pay_entity.get("status", "captured"),
                "event_type":   event_type,
                "raw_payload":  raw_payload if raw_payload is not None else {
                    "subscription": sub_entity,
                    "payment":      pay_entity,
                    "source":       source,
                },
            },
        )

        # Reset monthly usage counter on each new billing period. Skipped on
        # the reconciler path (reset_usage=False) so a late replay doesn't wipe
        # usage the customer has already accrued this period.
        if reset_usage:
            UsageTracker.objects.update_or_create(
                user=subscription.user,
                defaults={
                    "messages_used": 0,
                    "period_start":  subscription.current_period_start.date(),
                },
            )

        # Issue GST tax invoice for the period that just got paid. Wrapped in
        # the same transaction so a numbering glitch rolls the whole event back
        # — Razorpay retries, WebhookEvent.status flips to failed for support.
        # Period dates in IST so fiscal-year allocation is correct at the
        # Mar/Apr seam.
        invoice = issue_invoice(
            subscription,
            period_start=to_ist_date(subscription.current_period_start),
            period_end=to_ist_date(subscription.current_period_end),
            payment=payment,
            razorpay_payment_id=pay_entity["id"],
            source=source,
        )

        # Soft reconciliation check: the tax invoice total should equal what
        # Razorpay actually captured. It currently can diverge (plan prices are
        # GST-exclusive in the UI but the Razorpay plan amount is seeded without
        # adding GST — see seed_plans). Don't block the charge; surface it for
        # finance instead of silently mis-stating tax.
        captured = (D(pay_entity["amount"]) / D(100)).quantize(D("0.01"))
        if invoice.total_inr != captured:
            logger.warning(
                "Invoice %s total ₹%s != captured ₹%s (sub %s, source %s) — "
                "GST inclusive/exclusive mismatch; finance to reconcile.",
                invoice.invoice_number, invoice.total_inr, captured,
                subscription.id, source,
            )

        # Email the receipt + invoice PDF exactly once — only the FIRST path to
        # record this capture sends it, so a reconciler replay of a missed
        # webhook doesn't double-send. Enqueued on_commit so it never fires on a
        # rolled-back transaction and never blocks the webhook ACK.
        if pay_created:
            from apps.billing.tasks import (
                capture_payment_method,
                send_payment_receipt_email,
            )
            transaction.on_commit(
                lambda inv_id=invoice.id: send_payment_receipt_email.delay(inv_id)
            )
            # Capture card metadata (last4 / network / expiry) for emails + the
            # card-expiry reminder. No-ops for non-card mandates.
            transaction.on_commit(
                lambda sid=subscription.id, pid=pay_entity["id"]:
                capture_payment_method.delay(sid, pid)
            )
    return True


def handle_charged(event: dict) -> bool:
    """
    subscription.charged — payment captured for a billing period.

    Thin wrapper over `apply_subscription_charge` (the reconciler shares that
    core). Actions: activate, advance period, reset usage, apply any pending
    downgrade, reset dunning, write Payment + GST invoice.
    """
    from apps.billing.models import Invoice

    payload = event["payload"]
    return apply_subscription_charge(
        payload["subscription"]["entity"],
        payload["payment"]["entity"],
        event_type=event["event"],
        source=Invoice.SOURCE_WEBHOOK,
        raw_payload=event,
    )


def handle_pending(event: dict) -> bool:
    """
    subscription.pending — first renewal attempt failed; Razorpay will retry.

    Move to past_due so dunning UI engages. Existing chat access stays open
    during this window (see gates_service grace logic).
    """
    from apps.billing.models import Subscription
    from apps.billing.tasks import send_payment_failed_email

    sub_entity = event["payload"]["subscription"]["entity"]
    now = timezone.now()
    # Razorpay typically retries on day 2 and day 4 after the initial failure.
    next_retry = now + timedelta(days=2)

    sub = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"],
    ).first()
    if not sub:
        return False

    sub.status = Subscription.STATUS_PAST_DUE
    sub.last_payment_attempt_at = now
    sub.next_payment_attempt_at = next_retry
    # Accumulate (was hardcoded to 1, so escalation logic could never tell
    # attempt 1 from attempt 3).
    sub.retry_count = (sub.retry_count or 0) + 1
    sub.save(update_fields=[
        "status", "last_payment_attempt_at", "next_payment_attempt_at",
        "retry_count", "updated_at",
    ])

    # Dunning email — "your payment didn't go through, we'll retry".
    transaction.on_commit(
        lambda sid=sub.id: send_payment_failed_email.delay(sid, False)
    )
    return True


def handle_halted(event: dict) -> bool:
    """
    subscription.halted — Razorpay gave up after retries.

    All chatbot creation is blocked here, and existing chatbot usage gets a
    short grace window (see gates_service._require_chatbot_usage_allowed).
    """
    from apps.billing.models import Subscription
    from apps.billing.tasks import send_payment_failed_email

    sub_entity = event["payload"]["subscription"]["entity"]
    now = timezone.now()
    sub = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"]
    ).first()
    if not sub:
        return False

    sub.status = Subscription.STATUS_HALTED
    sub.halted_at = now
    sub.last_payment_attempt_at = now
    sub.next_payment_attempt_at = None
    sub.save(update_fields=[
        "status", "halted_at", "last_payment_attempt_at",
        "next_payment_attempt_at", "updated_at",
    ])

    # Final dunning email — retries exhausted, access paused.
    transaction.on_commit(
        lambda sid=sub.id: send_payment_failed_email.delay(sid, True)
    )
    return True


def handle_cancelled(event: dict) -> bool:
    """User or Razorpay dashboard cancelled the subscription."""
    from apps.billing.models import Subscription

    sub_entity = event["payload"]["subscription"]["entity"]
    updated = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"]
    ).update(
        status=Subscription.STATUS_CANCELLED,
        cancelled_at=timezone.now(),
        updated_at=timezone.now(),
    )
    return updated > 0


def handle_completed(event: dict) -> bool:
    """
    subscription.completed — fixed total_count exhausted.

    Currently we provision subs with total_count=120 (10 years monthly), so
    this is effectively a "never" event for normal SaaS lifecycles. Still
    record it as expired so we don't keep charging.
    """
    from apps.billing.models import Subscription

    sub_entity = event["payload"]["subscription"]["entity"]
    updated = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"]
    ).update(
        status=Subscription.STATUS_EXPIRED,
        updated_at=timezone.now(),
    )
    return updated > 0


def handle_activated(event: dict) -> bool:
    """
    subscription.activated — fires when a subscription first becomes active
    (before any payment). Transitions pending → active.
    """
    from apps.billing.models import Subscription

    sub_entity = event["payload"]["subscription"]["entity"]
    updated = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"],
        status=Subscription.STATUS_PENDING,
    ).update(
        status=Subscription.STATUS_ACTIVE,
        updated_at=timezone.now(),
    )
    return updated > 0


def handle_paused(event: dict) -> bool:
    """Razorpay paused the subscription."""
    from apps.billing.models import Subscription

    sub_entity = event["payload"]["subscription"]["entity"]
    updated = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"]
    ).update(
        status=Subscription.STATUS_PAUSED,
        updated_at=timezone.now(),
    )
    return updated > 0


def handle_resumed(event: dict) -> bool:
    """Subscription resumed from paused state."""
    from apps.billing.models import Subscription

    sub_entity = event["payload"]["subscription"]["entity"]
    updated = Subscription.objects.filter(
        razorpay_subscription_id=sub_entity["id"]
    ).update(
        status=Subscription.STATUS_ACTIVE,
        updated_at=timezone.now(),
    )
    return updated > 0


# ─────────────────────────────────────────────────────────────────────────────
# Payment-level handlers — accounting + audit
# ─────────────────────────────────────────────────────────────────────────────

def handle_payment_failed(event: dict) -> bool:
    """
    payment.failed — single payment attempt failed.

    We don't change subscription status here (that's subscription.pending /
    subscription.halted's job). We DO record the failure in the Payment
    table so support can see why a renewal was retried.
    """
    from apps.billing.models import Payment, Subscription

    pay_entity = event["payload"]["payment"]["entity"]
    sub_id     = (
        event.get("payload", {})
            .get("subscription", {})
            .get("entity", {})
            .get("id", "")
    )

    # Find the subscription by Razorpay id if present; some payment events
    # arrive without subscription context (e.g. one-shot orders).
    subscription = None
    if sub_id:
        subscription = Subscription.objects.filter(
            razorpay_subscription_id=sub_id
        ).first()
    if not subscription:
        # Can't tie this failure to a sub — log + ignore.
        logger.warning(
            "payment.failed without resolvable subscription: payment=%s",
            pay_entity.get("id"),
        )
        return False

    # get_or_create (not create) on the unique razorpay_payment_id. A retried
    # payment.failed delivery, or a failed-then-captured payment reusing the id,
    # would otherwise IntegrityError → 500 → Razorpay retries the webhook
    # forever. Mirrors the idempotency of the charge path.
    Payment.objects.get_or_create(
        razorpay_payment_id=pay_entity["id"],
        defaults={
            "subscription": subscription,
            "amount_inr":   Decimal(pay_entity["amount"]) / Decimal(100),
            "status":       pay_entity.get("status", "failed"),
            "event_type":   event["event"],
            "raw_payload":  event,
        },
    )
    return True


def handle_order_paid(event: dict) -> bool:
    """
    order.paid — a one-shot Razorpay Order was captured.

    For SaaS renewals we use Razorpay Subscriptions (covered by
    `subscription.charged`). The only Orders we issue are upgrade
    prorations — `notes.type == "upgrade_proration"` from
    `upgrade_service.create_upgrade_order`.

    This handler is a SAFETY NET. The happy path is:
        Razorpay checkout success
        → frontend calls /api/v1/billing/verify-upgrade/
        → finalize_upgrade runs synchronously
        → webhook arrives later, finds Payment exists, returns False (ignored)

    But if the browser dies between checkout success and the verify call,
    the webhook is the only thing that can complete the upgrade.
    """
    from apps.billing.models import Plan, Subscription as Sub
    from apps.billing.services.upgrade_service import (
        UpgradeError,
        finalize_upgrade,
    )

    order_entity   = event["payload"]["order"]["entity"]
    payment_entity = event["payload"]["payment"]["entity"]

    notes = order_entity.get("notes") or {}
    if notes.get("type") != "upgrade_proration":
        # Some other order type we don't know about — ignore.
        logger.info(
            "order.paid received without upgrade_proration tag: order=%s",
            order_entity.get("id"),
        )
        return False

    try:
        subscription = Sub.objects.get(id=notes["subscription_id"])
        target_plan  = Plan.objects.get(id=notes["new_plan_id"])
    except (Sub.DoesNotExist, Plan.DoesNotExist, KeyError) as exc:
        logger.warning(
            "order.paid fallback: cannot resolve sub/plan from notes %s: %s",
            notes, exc,
        )
        return False

    try:
        finalize_upgrade(
            subscription, target_plan,
            razorpay_payment_id=payment_entity["id"],
            razorpay_order_id=order_entity["id"],
        )
    except UpgradeError as exc:
        # Don't raise — finalize_upgrade may have partially succeeded.
        # Log and mark the WebhookEvent as failed so support can replay.
        logger.exception(
            "order.paid fallback finalize failed for sub %s: %s",
            subscription.id, exc,
        )
        raise

    return True


def handle_refund(event: dict) -> bool:
    """
    refund.processed — money returned to the customer.

    If the refund matches a known Payment, mark it refunded. We do NOT
    automatically cancel the subscription here — that's a separate business
    decision (was it a goodwill refund or a real exit?). Support flips
    status via the admin if needed.
    """
    from apps.billing.models import Payment

    refund_entity = event["payload"]["refund"]["entity"]
    pay_id = refund_entity.get("payment_id", "")

    payment = Payment.objects.filter(razorpay_payment_id=pay_id).first()
    if not payment:
        logger.warning("refund.processed for unknown payment %s", pay_id)
        return False

    payment.status = "refunded"
    payment.save(update_fields=["status"])
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Event router
# ─────────────────────────────────────────────────────────────────────────────

# Events we deliberately ignore. Listing them keeps the WebhookEvent.status
# clean (ignored vs failed) and prevents the logs filling with noise.
IGNORED_EVENTS = {
    "payment.authorized",       # intermediate; wait for .captured / .failed
    "payment.captured",         # subscription.charged covers SaaS renewals
    "invoice.partially_paid",   # not applicable to recurring SaaS
}


HANDLERS: dict[str, callable] = {
    "subscription.charged":   handle_charged,
    "subscription.pending":   handle_pending,
    "subscription.halted":    handle_halted,
    "subscription.cancelled": handle_cancelled,
    "subscription.completed": handle_completed,
    "subscription.activated": handle_activated,
    "subscription.paused":    handle_paused,
    "subscription.resumed":   handle_resumed,
    "payment.failed":         handle_payment_failed,
    "refund.processed":       handle_refund,
    "order.paid":             handle_order_paid,
}


def dispatch(event: dict) -> bool:
    """
    Route an incoming webhook event to the correct handler.

    Returns:
        True  — handler ran and took action (WebhookEvent.status=processed)
        False — event was intentionally ignored (status=ignored)
    Raises on handler errors so the view can mark status=failed and retry.
    """
    event_type = event.get("event", "")

    if event_type in IGNORED_EVENTS:
        logger.debug("Webhook ignored (known no-op): %s", event_type)
        return False

    handler = HANDLERS.get(event_type)
    if handler is None:
        logger.info("Webhook unknown event type: %s", event_type)
        return False

    logger.info("Dispatching webhook event: %s", event_type)
    return bool(handler(event))
