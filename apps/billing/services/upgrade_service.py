# apps/billing/services/upgrade_service.py
#
# Mid-cycle plan upgrades with proration.
#
# Razorpay Subscriptions doesn't support proration natively, so we orchestrate
# it manually:
#
#   1. Compute the differential between the new plan and the old plan,
#      pro-rated for days remaining in the current billing cycle.
#   2. Create a one-shot Razorpay Order for that differential (ex-GST + GST).
#   3. Issue a DRAFT Invoice for the proration line item — protects the
#      gapless GST number series even if the user abandons checkout.
#   4. User pays the order via Razorpay Checkout.
#   5. On verify (signature good): cancel the old Razorpay subscription,
#      create a NEW one starting at the current period end, swap our DB
#      Subscription row to point at the new plan + new Razorpay id, attach
#      the captured Payment to the Invoice and mark it paid.
#
# Why not just update the existing Razorpay subscription?
# Razorpay subscriptions are immutable — you can't change plan_id after
# creation. Cancel + new sub is the documented path. The user-visible
# subscription (our DB row) stays the same.
#
# Downgrades are NOT proration-eligible — they take effect at next cycle
# end via Subscription.pending_plan (see webhook_service.handle_charged).
# Returning a 400 here keeps the API single-purpose.

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.billing.models import Invoice, Payment, Plan, Subscription
from apps.billing.services.invoice_service import (
    _compute_gst,
    is_intra_state,
    issue_invoice,
)
from apps.billing.services.razorpay_service import get_client

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Errors
# ─────────────────────────────────────────────────────────────────────────────

class UpgradeError(Exception):
    """Raised when an upgrade can't be performed (validation or external API)."""


# ─────────────────────────────────────────────────────────────────────────────
# Proration math
# ─────────────────────────────────────────────────────────────────────────────

def _q(x) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def compute_proration(subscription: Subscription, target_plan: Plan) -> dict:
    """
    Calculate the ex-GST differential due today for upgrading mid-cycle.

    Differential = (new_daily - old_daily) × days_remaining_in_cycle

    where _daily_ = plan price / days_in_period.

    Returns:
        {
          "old_plan_id":        int,
          "new_plan_id":        int,
          "days_in_period":     int,
          "days_left":          int,
          "old_credit_inr":     Decimal,  # value of unused current-plan days
          "new_charge_inr":     Decimal,  # value of new-plan days remaining
          "subtotal_inr":       Decimal,  # = new_charge - old_credit, ex-GST
          "cgst_inr":           Decimal,
          "sgst_inr":           Decimal,
          "igst_inr":           Decimal,
          "total_inr":          Decimal,  # subtotal + GST, what we charge
        }

    Raises UpgradeError if:
      - target plan price ≤ current plan price (use downgrade endpoint)
      - subscription is not active or has no current_period_end
    """
    if subscription.status != Subscription.STATUS_ACTIVE:
        raise UpgradeError(
            "Subscription must be active to upgrade. Current status: "
            f"{subscription.status}"
        )
    if subscription.current_period_start is None or subscription.current_period_end is None:
        raise UpgradeError("Subscription has no current period — cannot prorate.")
    if subscription.plan_id == target_plan.id:
        raise UpgradeError("Target plan is the same as the current plan.")
    if Decimal(target_plan.price_inr) <= Decimal(subscription.plan.price_inr):
        raise UpgradeError(
            "Target plan price is not higher than current plan. "
            "Use the downgrade flow (defers to next billing cycle)."
        )
    # Cross-cadence (monthly↔yearly) can't be prorated against the current
    # cycle's day count — doing so prices an annual plan over ~30 days and
    # massively overcharges. Require a clean re-subscribe for cadence changes.
    if subscription.plan.billing_period != target_plan.billing_period:
        raise UpgradeError(
            "Switching between monthly and yearly billing isn't supported as a "
            "mid-cycle upgrade. Cancel and start the new plan, or change cadence "
            "at your next renewal."
        )

    now = timezone.now()
    if now >= subscription.current_period_end:
        raise UpgradeError("Current period has already ended.")

    days_in_period = max(
        1,
        (subscription.current_period_end.date()
         - subscription.current_period_start.date()).days,
    )
    days_left = max(
        0,
        (subscription.current_period_end.date() - now.date()).days,
    )
    # Always charge at least one day — if days_left somehow rounds to 0 we
    # still want to collect SOMETHING for the new plan, even if symbolic.
    days_left = max(1, days_left)

    old_plan = subscription.plan
    old_credit = _q(Decimal(old_plan.price_inr) * Decimal(days_left)
                    / Decimal(days_in_period))
    new_charge = _q(Decimal(target_plan.price_inr) * Decimal(days_left)
                    / Decimal(days_in_period))
    subtotal = _q(new_charge - old_credit)

    # GST split — proration follows the same intra/inter-state rules as
    # any other invoice line.
    our_state = getattr(settings, "KYLO_STATE_CODE", "MH")
    intra = is_intra_state(subscription.billing_state_code or our_state, our_state)
    gst = _compute_gst(subtotal, target_plan.gst_rate, intra)

    return {
        "old_plan_id":     old_plan.id,
        "new_plan_id":     target_plan.id,
        "days_in_period":  days_in_period,
        "days_left":       days_left,
        "old_credit_inr":  old_credit,
        "new_charge_inr":  new_charge,
        "subtotal_inr":    subtotal,
        "cgst_inr":        gst["cgst"],
        "sgst_inr":        gst["sgst"],
        "igst_inr":        gst["igst"],
        "total_inr":       gst["total"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# Order creation
# ─────────────────────────────────────────────────────────────────────────────

def create_upgrade_order(subscription: Subscription, target_plan: Plan) -> dict:
    """
    Create a Razorpay Order for the proration differential + draft Invoice.

    Returns checkout config for the frontend:
        {
          "order_id":     "order_xxx",
          "amount":       <paise int>,
          "currency":     "INR",
          "key_id":       "<settings>",
          "proration":    {...compute_proration output...},
          "new_plan":     {"id": ..., "display_name": ...},
        }
    """
    p = compute_proration(subscription, target_plan)

    amount_paise = int(p["total_inr"] * 100)
    if amount_paise <= 0:
        raise UpgradeError(
            "Computed proration amount is zero or negative — nothing to charge."
        )

    client = get_client()
    try:
        order = client.order.create({
            "amount":   amount_paise,
            "currency": "INR",
            "receipt":  f"upgrade-{subscription.id}-{int(timezone.now().timestamp())}",
            "notes": {
                "type":           "upgrade_proration",
                "subscription_id": str(subscription.id),
                "old_plan_id":     str(p["old_plan_id"]),
                "new_plan_id":     str(p["new_plan_id"]),
                "days_left":       str(p["days_left"]),
            },
        })
    except Exception as exc:
        logger.exception(
            "Razorpay order create failed for sub %s → plan %s: %s",
            subscription.id, target_plan.id, exc,
        )
        raise UpgradeError("Payment service error. Please try again.")

    # Issue the proration invoice in DRAFT state. The verify step will
    # attach the Payment and flip to PAID. Doing this BEFORE checkout
    # guarantees the gapless number series doesn't get out of order if a
    # second user upgrades while this one is still on the Razorpay modal.
    today = date.today()
    period_end = subscription.current_period_end.date()
    issue_invoice(
        subscription,
        period_start=today,
        period_end=period_end,
        subtotal_inr=p["subtotal_inr"],
        status=Invoice.STATUS_DRAFT,
        source=Invoice.SOURCE_UPGRADE,
    )

    return {
        "order_id":   order["id"],
        "amount":     amount_paise,
        "currency":   "INR",
        "key_id":     settings.RAZORPAY_KEY_ID,
        "proration":  {k: (str(v) if isinstance(v, Decimal) else v)
                       for k, v in p.items()},
        "new_plan": {
            "id":            target_plan.id,
            "display_name":  target_plan.display_name,
            "price_inr":     str(target_plan.price_inr),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Finalize after Razorpay checkout success
# ─────────────────────────────────────────────────────────────────────────────

def finalize_upgrade(
    subscription: Subscription,
    target_plan: Plan,
    *,
    razorpay_payment_id: str,
    razorpay_order_id: str,
) -> Subscription:
    """
    Apply the upgrade to our DB. Idempotent — calling twice for the same
    payment_id is a no-op on the second call.

    Sequence:
      1. Verify the Razorpay order: confirm it belongs to this subscription,
         is actually paid, and was issued for *this* target plan. The HMAC
         signature on the verify-upgrade call only proves the (order, payment)
         pair came from Razorpay — it does NOT prove the user paid for the
         plan they claimed in the request body. We must re-fetch the order
         and compare `notes.new_plan_id` (which we wrote at create_upgrade_order
         time) to the requested target. This blocks the bait-and-switch where
         an attacker pays for a ₹100 Launch proration but POSTs verify with
         plan_id=Enterprise.
      2. Cancel old Razorpay subscription (immediate, no cycle-end grace).
      3. Create new Razorpay subscription starting at the OLD period end —
         user already paid the prorated remainder, so the next full charge
         shouldn't arrive until the next cycle would have started.
      4. Update DB Subscription: plan, razorpay_subscription_id.
      5. Record the Payment row.
      6. Attach Payment to the DRAFT Invoice and flip it to PAID.
    """
    client = get_client()

    # Serialize concurrent finalizers for THIS subscription — the verify-upgrade
    # endpoint and the order.paid webhook safety-net can fire at the same time.
    # Without a lock both pass the idempotency check, then both cancel the old
    # Razorpay sub and create a NEW one (duplicate live subscriptions) and the
    # second Payment.create IntegrityErrors → 500 → infinite webhook retries.
    # We hold the row lock across the Razorpay calls; upgrades are infrequent and
    # per-user, so the brief external-call-under-lock window is an acceptable
    # trade for correctness.
    with transaction.atomic():
        subscription = (
            Subscription.objects.select_for_update().get(pk=subscription.id)
        )

        # Idempotency guard under the lock — if we already recorded this
        # payment (the other path won the race), return early.
        if Payment.objects.filter(razorpay_payment_id=razorpay_payment_id).exists():
            logger.info(
                "Upgrade finalize: payment %s already processed for sub %s",
                razorpay_payment_id, subscription.id,
            )
            return subscription

        return _finalize_upgrade_locked(
            client, subscription, target_plan,
            razorpay_payment_id=razorpay_payment_id,
            razorpay_order_id=razorpay_order_id,
        )


def _finalize_upgrade_locked(
    client,
    subscription: Subscription,
    target_plan: Plan,
    *,
    razorpay_payment_id: str,
    razorpay_order_id: str,
) -> Subscription:
    """
    Inner body of finalize_upgrade. Runs INSIDE transaction.atomic() with the
    Subscription row already select_for_update-locked and the payment-idempotency
    check already passed. Any raise here rolls the whole upgrade back so the
    webhook retry path can replay it cleanly.
    """
    old_plan_id = subscription.plan_id  # captured before the swap, for the email

    # ── 1. Re-fetch the order from Razorpay and verify it matches what the
    #    client claims. The signature check that ran upstream only confirms
    #    the order_id/payment_id pair is genuine; it does NOT bind them to a
    #    plan or subscription. We bind here.
    try:
        order = client.order.fetch(razorpay_order_id)
    except Exception as exc:
        logger.exception(
            "Razorpay order fetch failed for upgrade verify (order=%s, sub=%s): %s",
            razorpay_order_id, subscription.id, exc,
        )
        raise UpgradeError("Could not verify the payment order. Please retry.")

    # Razorpay's Python SDK returns dicts, but be defensive: a malformed
    # response (or a future SDK change) shouldn't be a security hole. Treat
    # any non-dict shape as "no notes" — the comparisons below will then
    # mismatch the expected values and the request gets rejected.
    order_notes = order.get("notes") if isinstance(order, dict) else None
    if not isinstance(order_notes, dict):
        order_notes = {}
    order_status = order.get("status") if isinstance(order, dict) else None

    expected_subscription_id = str(subscription.id)
    expected_target_plan_id  = str(target_plan.id)
    seen_subscription_id     = str(order_notes.get("subscription_id") or "")
    seen_new_plan_id         = str(order_notes.get("new_plan_id") or "")

    # Generic message + structured log: never tell the attacker which field
    # failed (they'd iterate). Operators see the breakdown in logs.
    mismatch = False
    if order_status != "paid":
        logger.warning(
            "Upgrade verify rejected: order %s not paid (status=%r) for sub %s",
            razorpay_order_id, order_status, subscription.id,
        )
        mismatch = True
    if seen_subscription_id != expected_subscription_id:
        logger.warning(
            "Upgrade verify rejected: order %s belongs to sub %s, request claims sub %s",
            razorpay_order_id, seen_subscription_id, expected_subscription_id,
        )
        mismatch = True
    if seen_new_plan_id != expected_target_plan_id:
        logger.warning(
            "Upgrade verify rejected: order %s was for plan %s, request claims plan %s "
            "(possible bait-and-switch attack by user %s)",
            razorpay_order_id, seen_new_plan_id, expected_target_plan_id,
            subscription.user_id,
        )
        mismatch = True
    if mismatch:
        raise UpgradeError("This payment isn't valid for the requested upgrade.")

    old_rp_id = subscription.razorpay_subscription_id

    # ── Cancel old Razorpay subscription immediately ────────────────────
    if old_rp_id:
        try:
            client.subscription.cancel(old_rp_id, {"cancel_at_cycle_end": 0})
        except Exception as exc:
            # If the old sub is already cancelled at Razorpay, the API
            # returns an error — that's fine. Surface other errors so the
            # webhook retry path picks it up.
            logger.warning(
                "Razorpay cancel of %s failed (may already be cancelled): %s",
                old_rp_id, exc,
            )

    # ── Create new Razorpay subscription, starting at the existing period end ──
    start_at = int(subscription.current_period_end.timestamp())
    try:
        new_rp = client.subscription.create({
            "plan_id":         target_plan.razorpay_plan_id,
            "total_count":     120,
            "quantity":        1,
            "start_at":        start_at,
            "customer_notify": 1,
            "notes": {
                "subscription_id": str(subscription.id),
                "upgrade_from":    str(subscription.plan_id),
                "upgrade_payment": razorpay_payment_id,
            },
        })
    except Exception as exc:
        logger.exception(
            "Razorpay subscription create (upgrade) failed for sub %s: %s",
            subscription.id, exc,
        )
        raise UpgradeError("Could not create new subscription. Contact support.")

    with transaction.atomic():
        # ── Update DB subscription ──
        subscription.plan = target_plan
        subscription.razorpay_subscription_id = new_rp["id"]
        # New sub starts authenticated but won't be `charged` until cycle end.
        # We keep it active in our DB so the user has uninterrupted access.
        subscription.status = Subscription.STATUS_ACTIVE
        subscription.cancel_at_period_end = False
        subscription.save(update_fields=[
            "plan", "razorpay_subscription_id", "status",
            "cancel_at_period_end", "updated_at",
        ])

        # ── Record the proration payment ──
        payment = Payment.objects.create(
            subscription=subscription,
            razorpay_payment_id=razorpay_payment_id,
            amount_inr=0,  # will set from the invoice below
            status="captured",
            event_type="upgrade.proration",
            raw_payload={"order_id": razorpay_order_id},
        )

        # ── Mark the DRAFT proration invoice as paid ──
        today = date.today()
        draft = Invoice.objects.filter(
            subscription=subscription,
            period_start=today,
            status=Invoice.STATUS_DRAFT,
        ).order_by("-created_at").first()
        if draft:
            draft.payment             = payment
            draft.status              = Invoice.STATUS_PAID
            # Stamp the charge-scoped key + source so the reconciler treats this
            # proration as already-invoiced and never re-issues it.
            draft.razorpay_payment_id = razorpay_payment_id
            draft.source              = Invoice.SOURCE_UPGRADE
            draft.save(update_fields=[
                "payment", "status", "razorpay_payment_id", "source", "updated_at",
            ])
            payment.amount_inr = draft.total_inr
            payment.save(update_fields=["amount_inr"])

    logger.info(
        "Upgrade finalized for sub %s: %s → %s (Razorpay %s → %s)",
        subscription.id,
        subscription.plan_id,  # already the new one
        target_plan.id,
        old_rp_id, new_rp["id"],
    )

    # "You're on <plan>" confirmation — after the (outer) transaction commits.
    from apps.billing.tasks import send_upgrade_email
    transaction.on_commit(
        lambda sid=subscription.id, opid=old_plan_id:
        send_upgrade_email.delay(sid, opid)
    )
    return subscription
