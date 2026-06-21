# apps/billing/services/reconcile_service.py
#
# Reconciliation backstop for missed `subscription.charged` webhooks.
#
# An invoice for a normal purchase is only ever issued by the webhook handler
# (`handle_charged` → `issue_invoice`). If Razorpay can't deliver that webhook
# — the live-mode hook wasn't configured, our box was unreachable, a transient
# 5xx exhausted retries — the customer pays but no invoice (and no Payment row)
# is created. This module sweeps for that gap and fills it.
#
# Strategy = REPLAY, not re-derive. We ask Razorpay for the subscription's
# actual charge and run it through the SAME `apply_subscription_charge` core the
# webhook uses, with the real period and the real captured amount. So a
# reconciled invoice matches what the webhook would have produced — it never
# drifts to our DB's defensive period dates (R2) or the plan price (R3).
#
# Scope (per the edge-case doc §9): the CURRENT period only. Multiple
# historically-missed periods on one subscription are out of scope here.

from __future__ import annotations

import logging

from apps.billing.models import Invoice, Subscription
from apps.billing.services.invoice_service import to_ist_date
from apps.billing.services.razorpay_service import get_client
from apps.billing.services.webhook_service import apply_subscription_charge

logger = logging.getLogger(__name__)

# Hard cap on subscriptions inspected per sweep so a backlog can't blow the
# Celery task time limit. The sweep is frequent (every 15 min) so the next run
# picks up whatever this one didn't reach.
DEFAULT_LIMIT = 200

# How many recent Razorpay invoices to pull per subscription when looking for
# the latest paid charge.
_RP_INVOICE_FETCH = 10


def candidate_subscriptions():
    """
    Active, PAID subscriptions (not free, not trial, price > 0) that have a
    Razorpay subscription id. These are the only rows that can ever owe a GST
    invoice. Free/trial/₹0 plans and pending/cancelled/halted rows are excluded.
    """
    return (
        Subscription.objects
        .filter(
            status=Subscription.STATUS_ACTIVE,
            plan__is_trial=False,
            plan__is_free=False,
            plan__price_inr__gt=0,
        )
        .exclude(razorpay_subscription_id__isnull=True)
        .exclude(razorpay_subscription_id="")
        .select_related("plan", "user")
        .order_by("id")
    )


def _current_period_already_invoiced(sub) -> bool:
    """
    Cheap DB guard so we don't hit Razorpay for healthy subscriptions. True when
    we already hold a charge-scoped invoice whose period ends on this sub's
    current period end — the overwhelmingly common case.
    """
    if not sub.current_period_end:
        return False  # no known period → let the Razorpay check decide
    end = to_ist_date(sub.current_period_end)
    return (
        Invoice.objects
        .filter(subscription=sub, period_end=end)
        .exclude(razorpay_payment_id="")
        .exists()
    )


def _latest_paid_charge(client, razorpay_subscription_id: str):
    """
    Return (payment_id, amount_paise) for the most recent PAID Razorpay invoice
    on this subscription, or None. Defensive about response shape — a missing
    field yields None rather than an exception.
    """
    resp = client.invoice.all({
        "subscription_id": razorpay_subscription_id,
        "count":           _RP_INVOICE_FETCH,
    })
    items = resp.get("items", []) if isinstance(resp, dict) else []
    # Razorpay returns newest first; take the first paid one with a payment id.
    for inv in items:
        if not isinstance(inv, dict):
            continue
        if inv.get("status") != "paid":
            continue
        payment_id = inv.get("payment_id")
        amount = inv.get("amount")
        if payment_id and isinstance(amount, int):
            return payment_id, amount
    return None


def reconcile_subscription(sub, *, client=None, dry_run=False):
    """
    Ensure the current paid charge on `sub` has a local Invoice. Returns a small
    dict describing the action when it issued (or would issue) one, else None.

    Raises on Razorpay/DB errors — the caller isolates per-subscription failures.
    """
    client = client or get_client()

    charge = _latest_paid_charge(client, sub.razorpay_subscription_id)
    if charge is None:
        return None
    payment_id, amount_paise = charge

    # Already invoiced this exact capture? Nothing to do. (This is the
    # idempotency gate that makes overlapping sweeps safe.)
    if Invoice.objects.filter(razorpay_payment_id=payment_id).exists():
        return None

    if dry_run:
        logger.info(
            "reconcile[dry-run]: sub %s would invoice payment %s (₹%s)",
            sub.id, payment_id, amount_paise / 100,
        )
        return {
            "subscription_id": sub.id,
            "payment_id":      payment_id,
            "amount_paise":    amount_paise,
            "dry_run":         True,
        }

    # Pull the authoritative period straight from the Razorpay subscription so
    # the invoice uses the same boundaries the webhook would have.
    rp_sub = client.subscription.fetch(sub.razorpay_subscription_id)
    if not isinstance(rp_sub, dict):
        logger.warning("reconcile: unexpected subscription.fetch shape for sub %s", sub.id)
        return None
    current_start = rp_sub.get("current_start")
    current_end = rp_sub.get("current_end")
    if current_start is None or current_end is None:
        logger.warning(
            "reconcile: sub %s has no current_start/current_end at Razorpay — skip",
            sub.id,
        )
        return None

    sub_entity = {
        "id":            rp_sub.get("id", sub.razorpay_subscription_id),
        "current_start": current_start,
        "current_end":   current_end,
    }
    pay_entity = {"id": payment_id, "amount": amount_paise, "status": "captured"}

    apply_subscription_charge(
        sub_entity,
        pay_entity,
        event_type="reconcile.subscription.charged",
        source=Invoice.SOURCE_RECONCILER,
        reset_usage=False,  # financial backfill only — never wipe live usage
    )
    logger.info(
        "reconcile: issued invoice for sub %s payment %s (₹%s)",
        sub.id, payment_id, amount_paise / 100,
    )
    return {
        "subscription_id": sub.id,
        "payment_id":      payment_id,
        "amount_paise":    amount_paise,
    }


def reconcile_all(*, limit: int = DEFAULT_LIMIT, dry_run: bool = False) -> dict:
    """
    Sweep candidate subscriptions and backfill any missing current-period
    invoice. Per-subscription failures are logged and counted, never fatal — one
    bad row must not stop the sweep.

    Returns a summary dict suitable for logging / the management command.
    """
    client = get_client()
    summary = {
        "checked":    0,
        "skipped":    0,
        "reconciled": 0,
        "errors":     0,
        "items":      [],
    }

    for sub in candidate_subscriptions()[:limit]:
        summary["checked"] += 1

        # Cheap skip for the healthy majority — avoids a Razorpay round-trip.
        if _current_period_already_invoiced(sub):
            summary["skipped"] += 1
            continue

        try:
            outcome = reconcile_subscription(sub, client=client, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 — isolate per-sub failures
            summary["errors"] += 1
            logger.exception("reconcile: subscription %s failed: %s", sub.id, exc)
            continue

        if outcome:
            summary["reconciled"] += 1
            summary["items"].append(outcome)

    if summary["reconciled"] or summary["errors"]:
        logger.warning(
            "reconcile sweep: checked=%(checked)s skipped=%(skipped)s "
            "reconciled=%(reconciled)s errors=%(errors)s "
            "(reconciled>0 means the live webhook is missing charges)",
            summary,
        )
    return summary
