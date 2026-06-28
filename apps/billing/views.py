# apps/billing/views.py
#
# Billing API views — HTTP layer only.
# All business logic lives in apps/billing/services/.

from __future__ import annotations

# ── stdlib ────────────────────────────────────────────────────────────────────
import json
import logging

# ── Django ────────────────────────────────────────────────────────────────────
from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.http import FileResponse, HttpResponse, HttpResponseRedirect
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

# ── Local — same app ──────────────────────────────────────────────────────────
from apps.billing.models import Invoice, Payment, Plan, Subscription, WebhookEvent
from apps.billing.services.gates_service import get_subscription, get_subscription_status
from apps.billing.services.razorpay_service import (
    get_client as get_razorpay_client,
    verify_payment_signature,
    verify_subscription_signature,
    verify_webhook_signature,
)
from apps.billing.services.upgrade_service import (
    UpgradeError,
    compute_proration,
    create_upgrade_order,
    finalize_upgrade,
)
from apps.billing.services.webhook_service import dispatch as dispatch_webhook

logger = logging.getLogger(__name__)


# ── Plans ─────────────────────────────────────────────────────────────────────

class PlansListView(APIView):
    """GET /api/v1/billing/plans/ — active purchasable plans for the pricing page."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # Active, non-trial plans for the pricing grid. PLUS the user's own
        # plan even if it's been retired (`is_active=False`) — otherwise a
        # user grandfathered into a discontinued tier sees no "current plan"
        # indicator anywhere, which makes upgrade/downgrade comparisons
        # break (`currentPrice` defaults to 0 → every plan looks like an
        # upgrade). We still mark the row as retired via `is_active` so the
        # frontend can show a "your tier is retired, please move to a
        # current one" hint without writing it twice.
        from django.db.models import Q
        try:
            user_plan_id = request.user.subscription.plan_id
        except (AttributeError, Subscription.DoesNotExist):
            user_plan_id = None

        plans = (
            Plan.objects
            .filter(
                Q(is_active=True, is_trial=False)
                | Q(pk=user_plan_id)
                # Always return the active trial plan too. It's the de-facto
                # free tier, and the frontend builds the "Free" pricing card
                # from its REAL limits (max_kb_characters etc.) instead of
                # hardcoding them — keeps the card in sync with the DB. The
                # `is_trial` flag lets the grid keep it out of the purchasable
                # list (it's only used to source the Free card's numbers).
                | Q(is_active=True, is_trial=True)
            )
            .order_by("sort_order")
            .distinct()
        )

        # Which models / tiers each plan unlocks. Both the legacy "N AI models"
        # numbers AND the new quality-tier list are exposed during the cutover
        # so the frontend can switch over without a coordinated deploy. The
        # tier-name list (`quality_tiers` + `quality_tier_labels`) is what the
        # rewritten pricing card reads; the legacy fields stay until the
        # frontend rollout settles.
        from apps.billing.services.gates_service import allowed_models_for_tier
        from apps.chatbots.models import AIModel
        active = list(
            AIModel.objects.filter(is_active=True)
            .order_by("sort_order", "label")
            .values_list("api_id", "label")
        )
        ordered_ids = [api_id for api_id, _ in active]
        label_of    = dict(active)

        def _tier_models(tier):
            allowed = allowed_models_for_tier(tier)   # None ⇒ every model
            ids = ordered_ids if allowed is None else [i for i in ordered_ids if i in allowed]
            return len(ids), allowed is None, [label_of[i] for i in ids]

        tier_models = {p.model_tier: _tier_models(p.model_tier) for p in plans}

        # Customer-visible quality-tier labels (architecture doc §2 §3).
        _QUALITY_LABELS = dict(AIModel.QUALITY_TIER_CHOICES)

        def _quality_tier_data(plan):
            tiers = list(plan.allowed_quality_tiers or [])
            return tiers, [_QUALITY_LABELS.get(t, t) for t in tiers]

        return Response([
            (lambda tiers_qt_labels: {
                "id":                          p.id,
                "name":                        p.name,
                "display_name":                p.display_name,
                "version":                     p.version,
                "price_inr":                   str(p.price_inr),
                "requires_sales_call":         p.requires_sales_call,
                "max_chatbots":                p.max_chatbots,
                "max_conversations_per_month": p.max_conversations_per_month,
                # New customer-visible KB cap. Legacy page/document caps stay
                # in the payload during the cutover so any older client that
                # still reads them keeps working.
                "max_kb_characters":           p.max_kb_characters,
                "max_pages_scraped":           p.max_pages_scraped,
                "max_documents":               p.max_documents,
                # New quality-tier surface — primary for the rewritten UI.
                "quality_tiers":               tiers_qt_labels[0],
                "quality_tier_labels":         tiers_qt_labels[1],
                # Non-limit feature entitlements — drive the pricing-card
                # capability bullets (White Label, Team Management, …).
                "white_label":                 p.white_label,
                "team_management":             p.team_management,
                "api_access":                  p.api_access,
                "priority_support":            p.priority_support,
                "analytics":                   p.analytics,
                "conversations":               p.conversations,
                "max_seats":                   p.max_seats,
                # Legacy — retained during the cutover so older client code
                # doesn't break. Remove after the frontend rollout settles.
                "model_tier":                  p.model_tier,
                "model_count":                 tier_models[p.model_tier][0],
                "model_all":                   tier_models[p.model_tier][1],
                "model_names":                 tier_models[p.model_tier][2],
                "billing_period":              p.billing_period,
                "sort_order":                  p.sort_order,
                "is_active":                   p.is_active,
                # Exposed so the pricing grid can hide the trial pseudo-plan
                # (it's still returned because we include the user's own plan
                # for "current plan" lookups, but it's not purchasable).
                "is_trial":                    p.is_trial,
                # The standing Free tier — the grid shows it as its own lead
                # card and must exclude it from the purchasable plans.
                "is_free":                     p.is_free,
            })(_quality_tier_data(p))
            for p in plans
        ])


# ── Subscription ──────────────────────────────────────────────────────────────

class SubscriptionDetailView(APIView):
    """GET /api/v1/billing/subscription/ — current user's full subscription state."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(get_subscription_status(request.user))


class CreateSubscriptionView(APIView):
    """
    POST /api/v1/billing/subscribe/
    Body: { "plan_id": <Plan.id> }

    Validates plan → creates Razorpay subscription → saves pending row.
    Returns { subscription_id, key_id } for the frontend Razorpay checkout.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        plan_id = request.data.get("plan_id")
        if not plan_id:
            raise ValidationError({"plan_id": "This field is required."})

        try:
            plan = Plan.objects.get(
                id=plan_id,
                is_active=True,
                is_trial=False,
                requires_sales_call=False,
            )
        except Plan.DoesNotExist:
            return Response(
                {"detail": "Invalid or unavailable plan."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not plan.razorpay_plan_id:
            raise ValidationError(
                {"detail": "This plan is not yet configured for payment. Contact support."}
            )

        user = request.user
        sub  = get_subscription(user)

        if sub.has_paid_access:
            raise ValidationError({"detail": "You already have an active subscription."})

        client = get_razorpay_client()

        # ── Cancel any orphan Razorpay subscription from an abandoned checkout ──
        # When a user clicks "Get Started", we create a Razorpay subscription
        # and stash its id on `sub.razorpay_subscription_id`. If they then
        # close the modal without paying and start over with a different
        # plan, this view runs again — overwriting the id. Without cancelling
        # the old one first, the previous Razorpay subscription lingers and
        # may eventually fire authorisation flows, webhook events, or even
        # charge attempts under a sub our DB no longer points at. Cancel it
        # first; ignore any error (it may already be expired or cancelled at
        # Razorpay's side).
        if sub.razorpay_subscription_id and sub.status == Subscription.STATUS_PENDING:
            try:
                client.subscription.cancel(
                    sub.razorpay_subscription_id,
                    {"cancel_at_cycle_end": 0},
                )
                logger.info(
                    "Cancelled orphan Razorpay sub %s for user %s before re-subscribe",
                    sub.razorpay_subscription_id, user.email,
                )
            except Exception as exc:
                logger.warning(
                    "Razorpay cancel of orphan %s failed (continuing): %s",
                    sub.razorpay_subscription_id, exc,
                )

        try:
            rp_sub = client.subscription.create({
                "plan_id":         plan.razorpay_plan_id,
                "total_count":     120,
                "quantity":        1,
                "customer_notify": 1,
                "notes": {
                    "user_id":    str(user.id),
                    "user_email": user.email,
                    "plan_name":  plan.display_name,
                },
            })
        except Exception as exc:
            logger.exception(
                "Razorpay subscription create failed for user %s: %s", user.email, exc
            )
            return Response(
                {"detail": "Payment service error. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # IMPORTANT: don't overwrite `sub.plan` until payment lands. If we
        # flip the FK to the target tier here, the user is "on Launch with
        # no payment" — `get_effective_plan()` returns None for PENDING and
        # every limit gate raises "no active plan" until they pay. Worse,
        # the UI shows them as already on the paid plan, which is misleading
        # and triggers chatbot-limit-reached modals at 0/1 usage. Stash the
        # intended plan on `pending_plan` instead; `handle_charged` and
        # VerifyPaymentView promote it to `plan` on success.
        sub.razorpay_subscription_id = rp_sub["id"]
        sub.pending_plan = plan
        sub.status = Subscription.STATUS_PENDING
        sub.save(update_fields=[
            "razorpay_subscription_id", "pending_plan", "status", "updated_at",
        ])

        # Prefill contact for the Razorpay modal — without it, the SDK shows
        # the "Contact details" gate even though we already know the user.
        # Razorpay expects E.164-ish format. Concatenate cc + number when both
        # are present; pass empty string when either is missing so the modal
        # falls back to its own field (instead of sending "+91None").
        cc = (getattr(user, "phone_country_code", "") or "").strip().lstrip("+")
        num = (getattr(user, "phone_number", "") or "").strip()
        contact = f"+{cc}{num}" if cc and num else (num or "")

        return Response({
            "subscription_id": rp_sub["id"],
            "key_id":          settings.RAZORPAY_KEY_ID,
            "amount":          int(plan.price_inr * 100),
            "currency":        "INR",
            "plan_name":       plan.display_name,
            "prefill": {
                "name":    getattr(user, "full_name", "") or "",
                "email":   user.email,
                "contact": contact,
            },
        })


class VerifyPaymentView(APIView):
    """
    POST /api/v1/billing/verify-payment/
    Body: { razorpay_payment_id, razorpay_subscription_id, razorpay_signature }

    Frontend calls this after checkout succeeds. Verifies HMAC signature and
    optimistically activates. The webhook remains the authoritative source of truth.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        payment_id      = request.data.get("razorpay_payment_id", "")
        subscription_id = request.data.get("razorpay_subscription_id", "")
        signature       = request.data.get("razorpay_signature", "")

        if not all([payment_id, subscription_id, signature]):
            raise ValidationError({"detail": "Missing payment verification fields."})

        if not verify_subscription_signature(payment_id, subscription_id, signature):
            logger.warning("Payment signature mismatch for user %s", request.user.email)
            return Response(
                {"detail": "Payment verification failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Fetch the Razorpay payment up front (network, read-only) so the row
        # lock below isn't held across an external call. The webhook stays
        # authoritative, so a transient fetch error falls back to optimistic
        # activation rather than blocking a paying customer.
        try:
            payment = get_razorpay_client().payment.fetch(payment_id)
        except Exception as exc:
            logger.warning(
                "verify-payment: Razorpay payment fetch failed for %s "
                "(activating optimistically, webhook will reconcile): %s",
                payment_id, exc,
            )
            payment = None

        # 'failed' is the one state that must never activate a plan.
        if isinstance(payment, dict) and payment.get("status") == "failed":
            logger.warning(
                "verify-payment rejected: payment %s status=failed for user %s",
                payment_id, request.user.email,
            )
            return Response(
                {"detail": "Payment verification failed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                # Lock the row and re-read under the lock so we don't race the
                # `subscription.charged` webhook. If the webhook already
                # activated the sub and wrote the REAL current_period_end, we
                # see it here and the PENDING branch is skipped — we must never
                # overwrite the webhook's authoritative period with the estimate
                # below (the bug: a stale in-memory read clobbering the real end).
                sub = Subscription.objects.select_for_update().get(
                    razorpay_subscription_id=subscription_id,
                    user=request.user,
                )

                if sub.status == Subscription.STATUS_PENDING:
                    # Plan being activated — captured before we promote
                    # pending→plan so the amount check + period use the right tier.
                    target_plan = sub.pending_plan or sub.plan

                    # Amount sanity check. price_inr is the per-period price and
                    # the Razorpay plan matches it, so paid == price*100. A
                    # mismatch is logged for finance, never hard-failed — paise
                    # edge cases must not lock a real customer out.
                    if isinstance(payment, dict):
                        paid_amount = payment.get("amount")
                        if (target_plan and target_plan.price_inr is not None
                                and isinstance(paid_amount, int)):
                            expected_amount = int(round(float(target_plan.price_inr) * 100))
                            if paid_amount < expected_amount:
                                # Confirmed underpayment — the signature proves
                                # authenticity, NOT amount. Never activate a plan
                                # that wasn't fully paid; let the webhook reconcile.
                                logger.warning(
                                    "verify-payment REJECTED (underpaid): paid=%s expected=%s "
                                    "plan=%s user=%s",
                                    paid_amount, expected_amount,
                                    getattr(target_plan, "id", None), request.user.email,
                                )
                                return Response(
                                    {"detail": "Payment amount doesn't match the plan price."},
                                    status=status.HTTP_400_BAD_REQUEST,
                                )
                            if paid_amount != expected_amount:
                                logger.warning(
                                    "verify-payment amount mismatch (overpaid/rounding): "
                                    "paid=%s expected=%s plan=%s user=%s",
                                    paid_amount, expected_amount,
                                    getattr(target_plan, "id", None), request.user.email,
                                )

                    # Optimistic flip — webhook is still source of truth.
                    sub.status = Subscription.STATUS_ACTIVE
                    update_fields = ["status", "updated_at"]
                    if sub.pending_plan_id:
                        sub.plan = sub.pending_plan
                        sub.pending_plan = None
                        update_fields += ["plan", "pending_plan"]

                    # Defensive period defaults — ONLY when the webhook hasn't
                    # set them yet (still None). Seed by billing period so an
                    # annual subscriber isn't cut off after 30 days when the
                    # webhook is late; the webhook overwrites with real values.
                    now = timezone.now()
                    if sub.current_period_start is None:
                        sub.current_period_start = now
                        update_fields.append("current_period_start")
                    if sub.current_period_end is None:
                        from datetime import timedelta
                        period_days = 365 if getattr(target_plan, "billing_period", "") == Plan.BILLING_YEARLY else 30
                        sub.current_period_end = now + timedelta(days=period_days)
                        update_fields.append("current_period_end")
                    sub.save(update_fields=update_fields)
        except Subscription.DoesNotExist:
            return Response(
                {"detail": "Subscription not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response({
            "detail": "Payment verified. Your subscription is now active.",
            "status": sub.status,
            "plan":   sub.plan.display_name,
        })


# ── Upgrade (mid-cycle proration) ─────────────────────────────────────────────

def _resolve_target_plan(plan_id):
    """Shared helper for the three upgrade endpoints."""
    try:
        return Plan.objects.get(
            id=plan_id,
            is_active=True,
            is_trial=False,
            requires_sales_call=False,
        )
    except Plan.DoesNotExist:
        return None


class UpgradeQuoteView(APIView):
    """
    POST /api/v1/billing/upgrade-quote/
    Body: { "plan_id": <target Plan.id> }

    Returns a non-binding preview of the proration breakdown. No external
    calls, no DB mutation. The frontend uses this to render a "you'll be
    charged ₹X today, full Y/mo from next cycle" confirmation.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        plan_id = request.data.get("plan_id")
        target  = _resolve_target_plan(plan_id)
        if target is None:
            return Response({"detail": "Invalid or unavailable plan."}, status=404)

        sub = get_subscription(request.user)
        try:
            quote = compute_proration(sub, target)
        except UpgradeError as exc:
            raise ValidationError({"detail": str(exc)})

        # Decimal isn't JSON-serializable by DRF without a renderer — cast.
        return Response({k: (str(v) if hasattr(v, "quantize") else v)
                         for k, v in quote.items()})


class CreateUpgradeView(APIView):
    """
    POST /api/v1/billing/upgrade/
    Body: { "plan_id": <target Plan.id> }

    Creates a Razorpay Order for the proration differential. Returns the
    checkout config for the frontend Razorpay modal. A DRAFT Invoice is
    issued at this point — verify endpoint attaches the payment + flips
    to PAID.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        plan_id = request.data.get("plan_id")
        target  = _resolve_target_plan(plan_id)
        if target is None:
            return Response({"detail": "Invalid or unavailable plan."}, status=404)
        if not target.razorpay_plan_id:
            raise ValidationError(
                {"detail": "This plan is not yet configured for payment. Contact support."}
            )

        sub = get_subscription(request.user)
        try:
            checkout = create_upgrade_order(sub, target)
        except UpgradeError as exc:
            raise ValidationError({"detail": str(exc)})

        return Response(checkout)


class VerifyUpgradeView(APIView):
    """
    POST /api/v1/billing/verify-upgrade/
    Body: {
        razorpay_payment_id,
        razorpay_order_id,
        razorpay_signature,
        plan_id            (target plan; verified against original quote)
    }

    Verifies the HMAC signature, then runs finalize_upgrade — cancels the
    old Razorpay subscription, creates the new one, swaps our DB pointer,
    attaches the payment to the draft invoice.

    Idempotent: a re-call with the same payment_id is a no-op.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        payment_id = request.data.get("razorpay_payment_id", "")
        order_id   = request.data.get("razorpay_order_id", "")
        signature  = request.data.get("razorpay_signature", "")
        plan_id    = request.data.get("plan_id")

        if not all([payment_id, order_id, signature, plan_id]):
            raise ValidationError({"detail": "Missing upgrade verification fields."})

        if not verify_payment_signature(order_id, payment_id, signature):
            logger.warning("Upgrade signature mismatch for user %s", request.user.email)
            return Response({"detail": "Payment verification failed."}, status=400)

        target = _resolve_target_plan(plan_id)
        if target is None:
            return Response({"detail": "Invalid plan."}, status=404)

        sub = get_subscription(request.user)
        try:
            finalize_upgrade(
                sub, target,
                razorpay_payment_id=payment_id,
                razorpay_order_id=order_id,
            )
        except UpgradeError as exc:
            # finalize_upgrade raises UpgradeError for both client-side
            # mismatches (bait-and-switch attempts, wrong subscription, unpaid
            # order) and genuine Razorpay-side outages. We can't distinguish
            # without leaking which fail to the client — return 400 so an
            # attacker iterating doesn't get useful signal. Real outages will
            # surface in logs.
            return Response({"detail": str(exc)}, status=400)

        return Response({
            "detail": f"Upgraded to {target.display_name}.",
            "plan":   target.display_name,
            "status": sub.status,
        })


class DowngradeView(APIView):
    """
    POST /api/v1/billing/downgrade/
    Body: { "plan_id": <target Plan.id> }

    Schedules a downgrade for the next billing cycle. We deliberately do NOT
    proration this — the user paid for the higher tier through to
    current_period_end, so they keep those features until then. At cycle end
    `handle_charged` reads `Subscription.pending_plan` and swaps the FK.

    Idempotent: setting the same pending plan twice is a no-op. Clearing
    happens by passing `plan_id` of the user's current plan (returns to the
    same plan = effectively "cancel the pending downgrade").

    Validation:
      - Target must be a real, purchasable, lower-priced plan.
      - User must currently have paid access (cannot downgrade from trial).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        plan_id = request.data.get("plan_id")
        target  = _resolve_target_plan(plan_id)
        if target is None:
            return Response({"detail": "Invalid or unavailable plan."}, status=404)

        sub = get_subscription(request.user)

        if not sub.has_paid_access:
            raise ValidationError(
                {"detail": "Downgrade requires an active paid subscription."}
            )

        # Same plan → clear any pending downgrade (acts as undo).
        if target.id == sub.plan_id:
            if sub.pending_plan_id is not None:
                sub.pending_plan = None
                sub.save(update_fields=["pending_plan", "updated_at"])
                return Response({"detail": "Pending downgrade cancelled.", "pending_plan": None})
            raise ValidationError({"detail": "You're already on this plan."})

        # Only allow downgrades — upgrades go through the proration endpoint
        # so the user gets immediate access and we collect the differential.
        from decimal import Decimal
        if Decimal(target.price_inr) >= Decimal(sub.plan.price_inr):
            raise ValidationError({
                "detail": "Use the upgrade flow for higher-priced plans."
            })

        sub.pending_plan = target
        sub.save(update_fields=["pending_plan", "updated_at"])

        end = sub.current_period_end.isoformat() if sub.current_period_end else None
        return Response({
            "detail": f"You'll move to {target.display_name} at the end of your current billing period.",
            "pending_plan": {
                "id":           target.id,
                "display_name": target.display_name,
            },
            "effective_at": end,
        })


class CancelSubscriptionView(APIView):
    """
    POST /api/v1/billing/cancel/
    Cancels at cycle end — user keeps access until current_period_end.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        try:
            sub = user.subscription
        except Subscription.DoesNotExist:
            return Response(
                {"detail": "No subscription found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not sub.has_paid_access:
            raise ValidationError({"detail": "No active paid subscription to cancel."})

        if sub.cancel_at_period_end:
            raise ValidationError(
                {"detail": "Subscription is already scheduled for cancellation."}
            )

        try:
            client = get_razorpay_client()
            client.subscription.cancel(
                sub.razorpay_subscription_id, {"cancel_at_cycle_end": 1}
            )
        except Exception as exc:
            logger.exception(
                "Razorpay cancel failed for user %s: %s", user.email, exc
            )
            return Response(
                {"detail": "Could not cancel with payment provider. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        sub.cancel_at_period_end = True
        sub.save(update_fields=["cancel_at_period_end", "updated_at"])

        # Confirm the scheduled cancellation by email (access continues until
        # period end; the expiry sweep sends the final "moved to Free" notice).
        from apps.billing.tasks import send_subscription_ended_email
        transaction.on_commit(
            lambda sid=sub.id: send_subscription_ended_email.delay(sid, "scheduled")
        )

        period_end = (
            sub.current_period_end.strftime("%d %b %Y")
            if sub.current_period_end else "end of period"
        )
        return Response({
            "detail": f"Subscription cancelled. You have access until {period_end}.",
            "current_period_end": (
                sub.current_period_end.isoformat() if sub.current_period_end else None
            ),
        })


# ── Uncancel (undo a pending cancellation while still active) ──────────────────

class UncancelSubscriptionView(APIView):
    """
    POST /api/v1/billing/uncancel/

    Undo a pending cancellation: the sub is still ACTIVE but cancel_at_period_end
    is set, so Razorpay will stop it at cycle end. Razorpay has no "un-cancel"
    for a cycle-end cancellation, so we create a REPLACEMENT subscription that
    starts exactly at the current period end (seamless, no double charge), cancel
    the old one, and clear the flag. Returns a Razorpay Checkout config so the
    user can authorise the new mandate.

    Safe to abandon: if the user closes the checkout, the old sub is already
    cancelling and the new mandate is never authorised → they lapse to Free at
    period end, the same outcome the original cancellation would have produced.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        sub = get_subscription(request.user)

        if not (sub.status == Subscription.STATUS_ACTIVE and sub.cancel_at_period_end):
            raise ValidationError({"detail": "No pending cancellation to undo."})
        if not sub.current_period_end or sub.current_period_end <= timezone.now():
            raise ValidationError(
                {"detail": "Your billing period has already ended — use reactivate instead."}
            )

        plan = sub.plan
        if not plan.razorpay_plan_id:
            raise ValidationError(
                {"detail": "This plan is not configured for payment. Contact support."}
            )

        client  = get_razorpay_client()
        old_rp_id = sub.razorpay_subscription_id

        # New sub picks up exactly where the paid period ends — no charge today.
        start_at = int(sub.current_period_end.timestamp())
        try:
            rp_sub = client.subscription.create({
                "plan_id":         plan.razorpay_plan_id,
                "total_count":     120,
                "quantity":        1,
                "start_at":        start_at,
                "customer_notify": 1,
                "notes": {
                    "user_id":    str(request.user.id),
                    "user_email": request.user.email,
                    "plan_name":  plan.display_name,
                    "uncancel":   "true",
                },
            })
        except Exception as exc:
            logger.exception(
                "Razorpay subscription create (uncancel) failed for user %s: %s",
                request.user.email, exc,
            )
            return Response(
                {"detail": "Payment service error. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # Only after the new sub exists do we cancel the old one — so a failed
        # create never leaves the user with no subscription at all.
        if old_rp_id:
            try:
                client.subscription.cancel(old_rp_id, {"cancel_at_cycle_end": 0})
            except Exception as exc:
                logger.warning(
                    "Razorpay cancel of %s during uncancel failed: %s",
                    old_rp_id, exc,
                )

        # Stay ACTIVE — the user keeps access through the paid period and the new
        # mandate just continues it. pending_plan = same plan, so handle_charged's
        # deferred-plan swap is a harmless no-op when the first charge lands.
        sub.razorpay_subscription_id = rp_sub["id"]
        sub.pending_plan             = plan
        sub.cancel_at_period_end     = False
        sub.cancelled_at             = None
        sub.save(update_fields=[
            "razorpay_subscription_id", "pending_plan",
            "cancel_at_period_end", "cancelled_at", "updated_at",
        ])

        cc  = (getattr(request.user, "phone_country_code", "") or "").strip().lstrip("+")
        num = (getattr(request.user, "phone_number", "") or "").strip()
        contact = f"+{cc}{num}" if cc and num else (num or "")
        return Response({
            "subscription_id": rp_sub["id"],
            "key_id":          settings.RAZORPAY_KEY_ID,
            "amount":          int(round(float(plan.price_inr) * 100)),
            "currency":        "INR",
            "plan_name":       plan.display_name,
            "detail":          "Cancellation reversed — confirm the mandate to keep your plan.",
            "prefill": {
                "name":    getattr(request.user, "full_name", "") or "",
                "email":   request.user.email,
                "contact": contact,
            },
        })


# ── Reactivate (halted → new mandate) ─────────────────────────────────────────

class ReactivateSubscriptionView(APIView):
    """
    POST /api/v1/billing/reactivate/
    Optional body: { "plan_id": <Plan.id> }   # defaults to current plan

    For users in `halted` (Razorpay gave up after retries) or `cancelled`
    (cycle already ended) states. Razorpay e-mandates are immutable once
    halted — you can't "update payment method" on the existing sub. The
    only path is: cancel the old Razorpay subscription, open a fresh
    checkout with a new mandate.

    Returns the same checkout config shape as /subscribe/ so the frontend
    can drop right into Razorpay Checkout.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        sub = get_subscription(request.user)

        if sub.status not in (
            Subscription.STATUS_HALTED,
            Subscription.STATUS_CANCELLED,
            Subscription.STATUS_EXPIRED,
            Subscription.STATUS_TRIAL_EXPIRED,
        ):
            raise ValidationError({
                "detail": "Your subscription doesn't need reactivation.",
            })

        # Resolve target plan — default to the user's existing one so the
        # "Reactivate" sidebar button just works without parameters.
        plan_id = request.data.get("plan_id") or sub.plan_id
        target  = _resolve_target_plan(plan_id)
        if target is None:
            return Response({"detail": "Invalid or unavailable plan."}, status=404)
        if not target.razorpay_plan_id:
            raise ValidationError({
                "detail": "This plan is not yet configured for payment. Contact support."
            })

        client = get_razorpay_client()

        # Best-effort cancel of the previous Razorpay subscription so we don't
        # leave dangling mandates that could mistrigger Razorpay webhooks
        # against a sub our DB no longer owns.
        if sub.razorpay_subscription_id:
            try:
                client.subscription.cancel(
                    sub.razorpay_subscription_id, {"cancel_at_cycle_end": 0}
                )
            except Exception as exc:
                logger.warning(
                    "Razorpay cancel of %s during reactivate failed: %s",
                    sub.razorpay_subscription_id, exc,
                )

        try:
            rp_sub = client.subscription.create({
                "plan_id":         target.razorpay_plan_id,
                "total_count":     120,
                "quantity":        1,
                "customer_notify": 1,
                "notes": {
                    "user_id":     str(request.user.id),
                    "user_email":  request.user.email,
                    "plan_name":   target.display_name,
                    "reactivate":  "true",
                },
            })
        except Exception as exc:
            logger.exception(
                "Razorpay subscription create (reactivate) failed for user %s: %s",
                request.user.email, exc,
            )
            return Response(
                {"detail": "Payment service error. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        # Same rationale as CreateSubscriptionView: park the target plan on
        # `pending_plan` until payment lands. The user's prior plan FK stays
        # intact so the dashboard doesn't look like they've already upgraded.
        sub.razorpay_subscription_id = rp_sub["id"]
        sub.pending_plan = target
        sub.status = Subscription.STATUS_PENDING
        sub.halted_at = None
        sub.cancelled_at = None
        sub.cancel_at_period_end = False
        sub.save(update_fields=[
            "razorpay_subscription_id", "pending_plan", "status",
            "halted_at", "cancelled_at", "cancel_at_period_end", "updated_at",
        ])

        # Same shape as /subscribe/ so the frontend Razorpay-Checkout helper
        # can reuse the existing openRazorpayCheckout function unchanged.
        cc  = (getattr(request.user, "phone_country_code", "") or "").strip().lstrip("+")
        num = (getattr(request.user, "phone_number", "") or "").strip()
        contact = f"+{cc}{num}" if cc and num else (num or "")
        return Response({
            "subscription_id": rp_sub["id"],
            "key_id":          settings.RAZORPAY_KEY_ID,
            "amount":          int(target.price_inr * 100),
            "currency":        "INR",
            "plan_name":       target.display_name,
            "prefill": {
                "name":    getattr(request.user, "full_name", "") or "",
                "email":   request.user.email,
                "contact": contact,
            },
        })


# ── Invoices ──────────────────────────────────────────────────────────────────

class InvoiceListView(APIView):
    """
    GET /api/v1/billing/invoices/

    Returns the authenticated user's invoices, newest first. Only includes
    rows in a customer-visible state — DRAFT invoices (proration holds that
    haven't been paid yet) are filtered out so abandoned-checkout artifacts
    don't leak into the UI.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        invoices = (
            Invoice.objects
            .filter(subscription__user=request.user)
            .exclude(status=Invoice.STATUS_DRAFT)
            .order_by("-issued_at")
        )
        return Response([
            {
                "id":              inv.id,
                "invoice_number":  inv.invoice_number,
                "issued_at":       inv.issued_at.isoformat(),
                "period_start":    inv.period_start.isoformat(),
                "period_end":      inv.period_end.isoformat(),
                "subtotal_inr":    str(inv.subtotal_inr),
                "cgst_inr":        str(inv.cgst_inr),
                "sgst_inr":        str(inv.sgst_inr),
                "igst_inr":        str(inv.igst_inr),
                "total_inr":       str(inv.total_inr),
                "status":          inv.status,
                "pdf_url":         inv.pdf_url or None,
                "plan_name":       inv.subscription.plan.display_name,
            }
            for inv in invoices
        ])


class InvoicePdfView(APIView):
    """
    GET /api/v1/billing/invoices/<int:invoice_id>/pdf/

    Streams the PDF bytes (or 202 + retry hint if it's still rendering).
    Ownership-checked: only the subscription owner can fetch their own invoice.

    Why stream instead of returning the URL: local-storage PDFs live at a
    relative MEDIA path ("/media/invoices/...") that Django only serves when
    DEBUG=True. In prod the browser would resolve that relative path against
    the *frontend* origin and land on the SPA (which redirects to /chatbots).
    Streaming the bytes through this authenticated endpoint works in every
    environment. For S3 the stored URL is already an absolute, time-limited
    presigned link, so we just redirect the client to it.

    Re-renders on demand if `pdf_url` is missing — covers the case where
    Celery was down when the invoice was issued.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, invoice_id):
        try:
            invoice = (
                Invoice.objects
                .select_related("subscription__user")
                .get(id=invoice_id, subscription__user=request.user)
            )
        except Invoice.DoesNotExist:
            return Response(
                {"detail": "Invoice not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not invoice.pdf_url:
            # Synchronous render here is acceptable — it's user-initiated and
            # only fires on the (rare) cache-miss path. Keeps the retry story
            # simple: a 200 with a download link is always the response.
            try:
                from apps.billing.tasks import render_invoice_pdf
                render_invoice_pdf(invoice.id)
                invoice.refresh_from_db(fields=["pdf_url"])
            except Exception as exc:
                logger.exception("On-demand invoice render failed: %s", exc)
                return Response(
                    {"detail": "Invoice PDF is not ready yet. Try again in a moment."},
                    status=status.HTTP_202_ACCEPTED,
                )

        if not invoice.pdf_url:
            return Response(
                {"detail": "Invoice PDF is not ready yet. Try again in a moment."},
                status=status.HTTP_202_ACCEPTED,
            )

        filename = invoice.invoice_number.replace("/", "_") + ".pdf"

        # Stream the bytes through this authenticated, same-origin endpoint —
        # regardless of backend (local disk OR S3). Streaming (rather than
        # redirecting to a presigned S3 URL) is what makes the frontend's blob
        # download work: a cross-origin redirect to a private bucket fails CORS
        # in the browser (Origin: null). It also sidesteps presigned-URL expiry
        # and the URLField length limit entirely.
        import io
        from apps.billing.services.pdf_storage import read_pdf_bytes

        data = read_pdf_bytes(invoice.invoice_number)
        if data is None:
            return Response(
                {"detail": "Invoice PDF is not ready yet. Try again in a moment."},
                status=status.HTTP_202_ACCEPTED,
            )
        return FileResponse(
            io.BytesIO(data),
            as_attachment=True,
            filename=filename,
            content_type="application/pdf",
        )


# ── Webhook ───────────────────────────────────────────────────────────────────

@csrf_exempt
@require_POST
def razorpay_webhook(request):
    """
    POST /api/v1/billing/webhook/razorpay/

    Razorpay delivers each event with a unique `X-Razorpay-Event-Id` header
    and retries on any non-2xx response (up to 5 attempts over ~24h). We
    persist every received event before dispatching so that:
      - duplicate deliveries collapse into a single processing run
      - failed runs leave a row support can inspect + replay
      - unhandled event types are recorded (status=ignored) instead of
        silently dropped

    Authentication: HMAC-SHA256 on the raw body using
    `RAZORPAY_WEBHOOK_SECRET`. We never trust query params or headers other
    than the signature itself.
    """
    signature     = request.headers.get("X-Razorpay-Signature", "")
    event_id      = request.headers.get("X-Razorpay-Event-Id", "")
    payload_bytes = request.body

    if not verify_webhook_signature(payload_bytes, signature):
        logger.warning("Razorpay webhook: invalid signature")
        return HttpResponse(status=400)

    try:
        event = json.loads(payload_bytes)
    except json.JSONDecodeError:
        return HttpResponse(status=400)

    event_type = event.get("event", "unknown")

    # Fallback event id if Razorpay ever omits the header — derive a stable
    # hash from the payload so we still get dedupe protection.
    if not event_id:
        import hashlib
        event_id = "sha:" + hashlib.sha256(payload_bytes).hexdigest()[:50]

    # Idempotency: atomic get_or_create keyed by event_id. If `created` is
    # False we have to decide whether to short-circuit or replay:
    #   - status=processed / ignored → genuine duplicate, return 200.
    #   - status=failed              → previous run blew up. We WANT Razorpay
    #     to retry; reset the row to received and re-dispatch below so the
    #     handler gets another chance and the audit trail stays accurate.
    we, created = WebhookEvent.objects.get_or_create(
        event_id=event_id,
        defaults={
            "event_type":  event_type,
            "raw_payload": event,
            "status":      WebhookEvent.STATUS_RECEIVED,
        },
    )
    if not created:
        if we.status in (WebhookEvent.STATUS_PROCESSED, WebhookEvent.STATUS_IGNORED):
            logger.info(
                "Webhook duplicate ignored: %s (%s)", event_id, event_type,
            )
            return HttpResponse(status=200)
        # Previously received / failed → reset and replay.
        logger.info(
            "Webhook retry of previously %s row: %s (%s)",
            we.status, event_id, event_type,
        )
        we.status      = WebhookEvent.STATUS_RECEIVED
        we.error       = ""
        we.raw_payload = event
        we.save(update_fields=["status", "error", "raw_payload"])

    # Dispatch under the row's lifecycle. Handler errors flip status to
    # 'failed' and surface a 500 so Razorpay retries; unknown event types
    # land on 'ignored' so they aren't re-tried indefinitely.
    try:
        handled = dispatch_webhook(event)
    except Exception as exc:
        logger.exception("Webhook handler failed: %s (event_id=%s)", event_type, event_id)
        we.status = WebhookEvent.STATUS_FAILED
        we.error  = f"{type(exc).__name__}: {exc}"[:5000]
        we.save(update_fields=["status", "error"])
        return HttpResponse(status=500)

    from django.utils import timezone as tz
    we.status = (
        WebhookEvent.STATUS_PROCESSED if handled
        else WebhookEvent.STATUS_IGNORED
    )
    we.processed_at = tz.now()
    we.save(update_fields=["status", "processed_at"])
    return HttpResponse(status=200)
