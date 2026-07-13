# apps/billing/tests.py
#
# Smoke tests for the billing gate-and-meter wiring.
#
# These exist to prevent regressions of two bugs that shipped in v0:
#   1. `increment_message_count` was defined but never called → trial counters
#      stayed at 0 forever; users effectively got unlimited messages.
#   2. `check_message_limit` was defined but never called → paid users could
#      blow past their monthly cap with no enforcement.
#
# Each test runs the real gate functions against the real ORM (in a
# transaction). No mocks for the billing service — the whole point is to
# verify the wired path, not the abstraction.

import hashlib
import hmac
import json
from datetime import date
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from rest_framework.test import APIClient
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import (
    Invoice,
    InvoiceCounter,
    Payment,
    Plan,
    Subscription,
    UsageTracker,
    WebhookEvent,
)
from apps.billing.services.gates_service import (
    check_message_limit,
    get_subscription,
    increment_message_count,
)
from apps.billing.services.invoice_service import (
    fiscal_year_for,
    is_intra_state,
    issue_invoice,
)
from apps.billing.services.upgrade_service import (
    UpgradeError,
    compute_proration,
    create_upgrade_order,
    finalize_upgrade,
)
from apps.billing.services.webhook_service import dispatch


User = get_user_model()


def _ensure_trial_plan():
    """
    The gate auto-provisions a trial Subscription on first access, but only if
    a trial Plan row exists. Tests don't run `seed_plans` (it talks to
    Razorpay), so we create the minimal row by hand.
    """
    plan, _ = Plan.objects.get_or_create(
        name="trial",
        version=1,
        defaults={
            "display_name":                "Trial",
            "price_inr":                   "0.00",
            "sort_order":                  0,
            "is_trial":                    True,
            "requires_sales_call":         False,
            "max_chatbots":                1,
            "max_conversations_per_month": 0,
            "max_pages_scraped":           10,
            "max_documents":               0,
            "razorpay_plan_id":            "",
        },
    )
    return plan


class TrialCounterAdvancesTest(TestCase):
    """The headline bug: trial_messages_used must actually move."""

    def setUp(self):
        _ensure_trial_plan()
        self.user = User.objects.create_user(
            email="trial@example.com", password="x"
        )
        # Touching the gate auto-creates the Subscription row.
        self.sub = get_subscription(self.user)
        # get_subscription now lands new users on the active Free plan (the
        # 7-day trial was retired). This suite exercises the still-live legacy
        # trial counter, so put the row into trial state explicitly.
        self.sub.status = Subscription.STATUS_TRIAL
        self.sub.save(update_fields=["status"])
        # Defensive — confirm we're in the state we expect.
        self.assertEqual(self.sub.status, Subscription.STATUS_TRIAL)
        self.assertEqual(self.sub.trial_messages_used, 0)

    def test_increment_advances_trial_counter(self):
        # Counter now ticks per new CONVERSATION, not per raw message.
        # 5 distinct conversations → trial_messages_used == 5.
        for _ in range(5):
            increment_message_count(self.user, is_new_conversation=True)

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.trial_messages_used, 5)

    def test_increment_is_noop_for_followup_messages(self):
        # Follow-up messages inside an existing conversation must NOT
        # bump the counter — that's the whole point of the change.
        for _ in range(20):
            increment_message_count(self.user, is_new_conversation=False)

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.trial_messages_used, 0)

    def test_check_message_limit_blocks_when_trial_budget_drained(self):
        # Force the budget down to zero — same effect as sending 700 messages.
        self.sub.trial_messages_used  = self.sub.trial_messages_total
        self.sub.save(update_fields=["trial_messages_used"])

        with self.assertRaises(PermissionDenied):
            check_message_limit(self.user)

    def test_check_message_limit_allows_when_budget_remains(self):
        # Should not raise — the user still has the full 700-msg pool.
        check_message_limit(self.user)


class PaidMonthlyMeterTest(TestCase):
    """Paid users get a separate UsageTracker counter, not the trial field."""

    def setUp(self):
        _ensure_trial_plan()
        self.paid_plan = Plan.objects.create(
            name="starter_v1",
            version=1,
            display_name="Starter",
            price_inr="999.00",
            sort_order=1,
            is_trial=False,
            requires_sales_call=False,
            max_chatbots=10,
            max_conversations_per_month=3,   # tiny on purpose, makes the cap testable
            max_pages_scraped=50,
            max_documents=5,
            razorpay_plan_id="plan_test_abc",
        )
        self.user = User.objects.create_user(email="paid@example.com", password="x")
        self.sub = get_subscription(self.user)

        # Promote to active paid — what subscription.charged webhook does.
        now = timezone.now()
        self.sub.plan = self.paid_plan
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.current_period_start = now
        self.sub.current_period_end   = now + timezone.timedelta(days=30)
        self.sub.save()

    def test_increment_writes_to_usage_tracker_not_trial_field(self):
        # Per-conversation metering: 3 new conversations → 3 increments.
        for _ in range(3):
            increment_message_count(self.user, is_new_conversation=True)

        # Trial field should NOT have moved.
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.trial_messages_used, 0)

        # UsageTracker should have the count.
        usage = UsageTracker.objects.get(user=self.user)
        self.assertEqual(usage.messages_used, 3)

    def test_check_message_limit_blocks_at_plan_cap(self):
        # Fill the meter right up to the cap.
        UsageTracker.objects.update_or_create(
            user=self.user,
            defaults={
                "messages_used": self.paid_plan.max_conversations_per_month,
                "period_start":  timezone.now().date(),
            },
        )

        with self.assertRaises(PermissionDenied):
            check_message_limit(self.user)

    def test_check_message_limit_allows_below_cap(self):
        UsageTracker.objects.update_or_create(
            user=self.user,
            defaults={
                "messages_used": self.paid_plan.max_conversations_per_month - 1,
                "period_start":  timezone.now().date(),
            },
        )

        check_message_limit(self.user)   # no raise


# ─────────────────────────────────────────────────────────────────────────────
# v1 schema additions
# ─────────────────────────────────────────────────────────────────────────────

class PlanDefaultsTest(TestCase):
    """Plans created without explicit GST / model_tier get the right defaults."""

    def test_new_plan_defaults(self):
        plan = Plan.objects.create(
            name="defaults_test",
            display_name="Defaults Test",
            price_inr="1499.00",
            max_chatbots=1,
            max_conversations_per_month=1000,
        )
        # GST defaults to 0 — Kylo is not GST-registered yet, so invoices are
        # issued at the plan price with no tax added (total == subtotal).
        self.assertEqual(plan.gst_rate, 0)
        self.assertEqual(plan.hsn_code, "998314")
        self.assertEqual(plan.model_tier, Plan.MODEL_TIER_MINI)


class WebhookEventDedupeTest(TestCase):
    """Razorpay event_id must be unique — guarantees idempotency on retries."""

    def test_same_event_id_blocks_duplicate(self):
        WebhookEvent.objects.create(
            event_id="evt_abc123",
            event_type="subscription.charged",
            raw_payload={"foo": "bar"},
        )
        with self.assertRaises(Exception):
            # IntegrityError on second insert with the same key.
            WebhookEvent.objects.create(
                event_id="evt_abc123",
                event_type="subscription.charged",
                raw_payload={"foo": "bar"},
            )

    def test_status_lifecycle_fields(self):
        we = WebhookEvent.objects.create(
            event_id="evt_xyz",
            event_type="subscription.activated",
            raw_payload={},
        )
        # New rows default to received with no processed_at.
        self.assertEqual(we.status, WebhookEvent.STATUS_RECEIVED)
        self.assertIsNone(we.processed_at)


class InvoiceNumberingTest(TestCase):
    """
    The InvoiceCounter must increment atomically to keep the numbering series
    gapless — GST law requires it. This test simulates the
    select_for_update-bump pattern that issue_invoice will use.
    """

    def test_counter_increments_per_fiscal_year(self):
        # First invoice of the year.
        counter, _ = InvoiceCounter.objects.get_or_create(fiscal_year="2026-27")
        self.assertEqual(counter.last_number, 0)
        counter.last_number += 1
        counter.save()

        # Second invoice of the year.
        counter.refresh_from_db()
        counter.last_number += 1
        counter.save()
        self.assertEqual(counter.last_number, 2)

        # New fiscal year starts fresh.
        next_year, _ = InvoiceCounter.objects.get_or_create(fiscal_year="2027-28")
        self.assertEqual(next_year.last_number, 0)


class InvoiceCreationTest(TestCase):
    """Smoke-test that we can create an invoice tied to a subscription."""

    def setUp(self):
        _ensure_trial_plan()
        self.user = User.objects.create_user(email="inv@example.com", password="x")
        self.sub  = get_subscription(self.user)

    def test_invoice_smoke(self):
        inv = Invoice.objects.create(
            subscription=self.sub,
            invoice_number="KYL/2026-27/000001",
            period_start=timezone.now().date(),
            period_end=timezone.now().date(),
            subtotal_inr="999.00",
            cgst_inr="89.91",
            sgst_inr="89.91",
            total_inr="1178.82",
            place_of_supply="MH",
        )
        self.assertEqual(inv.status, Invoice.STATUS_DRAFT)
        self.assertEqual(self.sub.invoices.count(), 1)


# ─────────────────────────────────────────────────────────────────────────────
# Webhook idempotency + handler dispatch
# ─────────────────────────────────────────────────────────────────────────────

def _signed_post(client, payload: dict):
    """Sign the JSON payload with the webhook secret and POST to the endpoint."""
    body = json.dumps(payload).encode()
    sig = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    return client.post(
        reverse("billing-webhook-razorpay"),
        data=body,
        content_type="application/json",
        HTTP_X_RAZORPAY_SIGNATURE=sig,
        HTTP_X_RAZORPAY_EVENT_ID=payload.get("_event_id", "evt_default"),
    )


def _paid_subscription(email="webhook@example.com"):
    """Helper: trial plan + paid plan + a subscription pointed at the paid plan."""
    User = get_user_model()
    Plan.objects.get_or_create(
        name="trial", version=1,
        defaults={
            "display_name": "Trial", "price_inr": "0.00", "is_trial": True,
            "max_chatbots": 1, "max_conversations_per_month": 0,
            "max_pages_scraped": 10,
        },
    )
    paid = Plan.objects.create(
        name="growth_v1", version=1, display_name="Growth",
        price_inr="4999.00", sort_order=2,
        max_chatbots=3, max_conversations_per_month=3000,
        max_pages_scraped=150, max_documents=25,
        razorpay_plan_id="plan_test_growth",
    )
    user = User.objects.create_user(email=email, password="x")
    sub = get_subscription(user)
    sub.plan = paid
    sub.status = Subscription.STATUS_PENDING
    sub.razorpay_subscription_id = "sub_test_xyz"
    sub.save()
    return sub, paid


class WebhookIdempotencyTest(TestCase):
    """The view must collapse duplicate Razorpay deliveries by event_id."""

    def setUp(self):
        self.client = Client()
        self.sub, _ = _paid_subscription()

    def _activated_payload(self, event_id="evt_act_1"):
        return {
            "_event_id": event_id,
            "event": "subscription.activated",
            "payload": {
                "subscription": {"entity": {"id": self.sub.razorpay_subscription_id}},
            },
        }

    def test_first_delivery_processed(self):
        resp = _signed_post(self.client, self._activated_payload())
        self.assertEqual(resp.status_code, 200)

        we = WebhookEvent.objects.get(event_id="evt_act_1")
        self.assertEqual(we.status, WebhookEvent.STATUS_PROCESSED)

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, Subscription.STATUS_ACTIVE)

    def test_duplicate_delivery_short_circuits(self):
        _signed_post(self.client, self._activated_payload())
        # Mutate the sub between deliveries — a second handler run would
        # overwrite this; the dedupe must prevent that.
        self.sub.razorpay_customer_id = "cust_tag"
        self.sub.save(update_fields=["razorpay_customer_id"])

        resp = _signed_post(self.client, self._activated_payload())
        self.assertEqual(resp.status_code, 200)

        self.assertEqual(WebhookEvent.objects.count(), 1)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.razorpay_customer_id, "cust_tag")

    def test_invalid_signature_rejected(self):
        body = json.dumps({"event": "subscription.activated"}).encode()
        resp = self.client.post(
            reverse("billing-webhook-razorpay"),
            data=body,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="garbage",
            HTTP_X_RAZORPAY_EVENT_ID="evt_bad",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(WebhookEvent.objects.exists())


class WebhookFailureRecordingTest(TestCase):
    """Handler exceptions must mark the WebhookEvent failed + return 500."""

    def setUp(self):
        self.client = Client()
        _paid_subscription()

    def test_handler_exception_marks_failed(self):
        payload = {
            "_event_id":  "evt_boom",
            "event":      "subscription.charged",
            "payload": {
                # Missing 'payment' key — handler will KeyError.
                "subscription": {"entity": {"id": "sub_test_xyz"}},
            },
        }
        resp = _signed_post(self.client, payload)
        self.assertEqual(resp.status_code, 500)

        we = WebhookEvent.objects.get(event_id="evt_boom")
        self.assertEqual(we.status, WebhookEvent.STATUS_FAILED)
        self.assertTrue(we.error)


class WebhookHandlerActionsTest(TestCase):
    """Direct unit tests on dispatch() — no HTTP layer in the way."""

    def setUp(self):
        self.sub, self.paid = _paid_subscription()
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.save()

    def test_pending_moves_to_past_due(self):
        ok = dispatch({
            "event": "subscription.pending",
            "payload": {"subscription": {"entity": {"id": "sub_test_xyz"}}},
        })
        self.assertTrue(ok)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, Subscription.STATUS_PAST_DUE)
        self.assertEqual(self.sub.retry_count, 1)
        self.assertIsNotNone(self.sub.last_payment_attempt_at)
        self.assertIsNotNone(self.sub.next_payment_attempt_at)

    def test_halted_sets_halted_at(self):
        ok = dispatch({
            "event": "subscription.halted",
            "payload": {"subscription": {"entity": {"id": "sub_test_xyz"}}},
        })
        self.assertTrue(ok)
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, Subscription.STATUS_HALTED)
        self.assertIsNotNone(self.sub.halted_at)

    def test_pending_plan_swap_on_charged(self):
        # User requested a downgrade — pending_plan will be applied on the
        # next charge.
        cheaper = Plan.objects.create(
            name="launch_v1", version=1, display_name="Launch",
            price_inr="1499.00", sort_order=1,
            max_chatbots=1, max_conversations_per_month=1000,
            razorpay_plan_id="plan_test_launch",
        )
        self.sub.pending_plan = cheaper
        self.sub.save(update_fields=["pending_plan"])

        ok = dispatch({
            "event": "subscription.charged",
            "payload": {
                "subscription": {"entity": {
                    "id": "sub_test_xyz",
                    "current_start": 1750000000,
                    "current_end":   1752592000,
                }},
                "payment": {"entity": {
                    "id": "pay_test_1", "amount": 149900, "status": "captured",
                }},
            },
        })
        self.assertTrue(ok)

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.plan_id, cheaper.id)
        self.assertIsNone(self.sub.pending_plan_id)
        self.assertEqual(self.sub.status, Subscription.STATUS_ACTIVE)
        self.assertEqual(self.sub.retry_count, 0)

    def test_payment_failed_records_payment_row(self):
        ok = dispatch({
            "event": "payment.failed",
            "payload": {
                "subscription": {"entity": {"id": "sub_test_xyz"}},
                "payment": {"entity": {
                    "id": "pay_failed_1", "amount": 499900, "status": "failed",
                }},
            },
        })
        self.assertTrue(ok)
        p = Payment.objects.get(razorpay_payment_id="pay_failed_1")
        self.assertEqual(p.status, "failed")

        # Subscription status should NOT change here — only .pending / .halted move it.
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.status, Subscription.STATUS_ACTIVE)

    def test_refund_processed_marks_payment_refunded(self):
        Payment.objects.create(
            subscription=self.sub,
            razorpay_payment_id="pay_to_refund",
            amount_inr="999.00", status="captured",
            event_type="subscription.charged", raw_payload={},
        )
        ok = dispatch({
            "event": "refund.processed",
            "payload": {
                "refund": {"entity": {
                    "id": "rfnd_1", "payment_id": "pay_to_refund", "amount": 99900,
                }},
            },
        })
        self.assertTrue(ok)
        self.assertEqual(
            Payment.objects.get(razorpay_payment_id="pay_to_refund").status,
            "refunded",
        )

    def test_unknown_event_returns_false(self):
        # Returning False makes the view record WebhookEvent.status=ignored.
        ok = dispatch({"event": "subscription.does_not_exist", "payload": {}})
        self.assertFalse(ok)

    def test_known_ignored_event_returns_false(self):
        ok = dispatch({"event": "payment.captured", "payload": {}})
        self.assertFalse(ok)


# ─────────────────────────────────────────────────────────────────────────────
# GST invoice issuance
# ─────────────────────────────────────────────────────────────────────────────

class FiscalYearTest(TestCase):
    """India FY runs Apr 1 → Mar 31; verify the boundary math."""

    def test_april_starts_new_year(self):
        self.assertEqual(fiscal_year_for(date(2026, 4, 1)),  "2026-27")
        self.assertEqual(fiscal_year_for(date(2026, 6, 10)), "2026-27")

    def test_march_belongs_to_prior_year(self):
        self.assertEqual(fiscal_year_for(date(2027, 3, 31)), "2026-27")
        self.assertEqual(fiscal_year_for(date(2027, 1, 15)), "2026-27")

    def test_new_year_starts_correctly(self):
        self.assertEqual(fiscal_year_for(date(2027, 4, 1)),  "2027-28")


class GstSplitLogicTest(TestCase):
    """is_intra_state must default safely when state is unknown."""

    def test_intra_state_same_code(self):
        self.assertTrue(is_intra_state("MH", "MH"))

    def test_intra_state_case_insensitive(self):
        self.assertTrue(is_intra_state("mh", "MH"))

    def test_inter_state_different_codes(self):
        self.assertFalse(is_intra_state("KA", "MH"))

    def test_intra_state_when_customer_state_missing(self):
        # Defensive default: assume intra-state if we don't know. CGST+SGST
        # is easier to correct retrospectively than IGST.
        self.assertTrue(is_intra_state("", "MH"))


@override_settings(KYLO_STATE_CODE="MH", INVOICE_NUMBER_PREFIX="KYL")
class IssueInvoiceTest(TestCase):
    """End-to-end issue_invoice covering GST split, numbering, idempotency."""

    def setUp(self):
        Plan.objects.get_or_create(
            name="trial", version=1,
            defaults={
                "display_name": "Trial", "price_inr": "0.00", "is_trial": True,
                "max_chatbots": 1, "max_conversations_per_month": 0,
                "max_pages_scraped": 10,
            },
        )
        self.plan = Plan.objects.create(
            name="growth_v1", version=1, display_name="Growth",
            price_inr="4999.00", sort_order=2,
            max_chatbots=3, max_conversations_per_month=3000,
            max_pages_scraped=150, max_documents=25,
            razorpay_plan_id="plan_test_growth",
            gst_rate=Decimal("18.00"),
        )
        User = get_user_model()
        self.user = User.objects.create_user(email="inv@example.com", password="x")
        self.sub = get_subscription(self.user)
        self.sub.plan = self.plan
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.save()

    def test_intra_state_splits_cgst_sgst(self):
        self.sub.billing_state_code = "MH"
        self.sub.save()

        inv = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )

        self.assertEqual(inv.subtotal_inr, Decimal("4999.00"))
        # 18% on 4999 = 899.82 → split 449.91 / 449.91
        self.assertEqual(inv.cgst_inr, Decimal("449.91"))
        self.assertEqual(inv.sgst_inr, Decimal("449.91"))
        self.assertEqual(inv.igst_inr, Decimal("0.00"))
        self.assertEqual(inv.total_inr, Decimal("5898.82"))
        self.assertEqual(inv.place_of_supply, "MH")

    def test_inter_state_uses_igst(self):
        self.sub.billing_state_code = "KA"
        self.sub.save()

        inv = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )

        self.assertEqual(inv.cgst_inr, Decimal("0.00"))
        self.assertEqual(inv.sgst_inr, Decimal("0.00"))
        self.assertEqual(inv.igst_inr, Decimal("899.82"))
        self.assertEqual(inv.total_inr, Decimal("5898.82"))
        self.assertEqual(inv.place_of_supply, "KA")

    def test_invoice_number_is_gapless_per_fiscal_year(self):
        a = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )
        # Second user, second invoice in the same FY.
        User = get_user_model()
        user2 = User.objects.create_user(email="x2@e.com", password="x")
        sub2 = get_subscription(user2)
        sub2.plan = self.plan
        sub2.status = Subscription.STATUS_ACTIVE
        sub2.save()
        b = issue_invoice(
            sub2,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
        )

        self.assertEqual(a.invoice_number, "KYL/2026-27/000001")
        self.assertEqual(b.invoice_number, "KYL/2026-27/000002")

    def test_new_fiscal_year_resets_counter(self):
        in_fy26 = issue_invoice(
            self.sub,
            period_start=date(2027, 3, 15),
            period_end=date(2027, 3, 31),
        )
        in_fy27 = issue_invoice(
            self.sub,
            period_start=date(2027, 4, 1),
            period_end=date(2027, 4, 30),
        )
        self.assertEqual(in_fy26.invoice_number, "KYL/2026-27/000001")
        self.assertEqual(in_fy27.invoice_number, "KYL/2027-28/000001")

    def test_idempotent_reissue_for_same_period(self):
        """
        Calling twice for the same (subscription, period) returns the same
        invoice — no extra number burned. This is the property that protects
        the gapless series during Razorpay webhook retries.
        """
        a = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )
        b = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Invoice.objects.count(), 1)
        # Counter only burned ONE number, not two.
        self.assertEqual(
            InvoiceCounter.objects.get(fiscal_year="2026-27").last_number, 1,
        )

    def test_attaches_payment_on_second_call_if_initially_missing(self):
        """
        Workflow: proration may issue a draft invoice before the payment lands;
        when the charge webhook arrives, calling issue_invoice again should
        attach the payment without allocating a new number.
        """
        draft = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
            status=Invoice.STATUS_DRAFT,
        )
        self.assertIsNone(draft.payment_id)

        pay = Payment.objects.create(
            subscription=self.sub,
            razorpay_payment_id="pay_inv_attach",
            amount_inr=draft.total_inr, status="captured",
            event_type="subscription.charged", raw_payload={},
        )
        attached = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
            payment=pay,
        )
        self.assertEqual(attached.pk, draft.pk)
        self.assertEqual(attached.payment_id, pay.id)
        self.assertEqual(attached.status, Invoice.STATUS_PAID)

    def test_customer_gstin_persisted(self):
        self.sub.gst_number = "27AAAAA0000A1Z5"
        self.sub.save()

        inv = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )
        self.assertEqual(inv.gstin, "27AAAAA0000A1Z5")


class WebhookChargedIssuesInvoiceTest(TestCase):
    """handle_charged must end with an Invoice persisted for the period."""

    def setUp(self):
        self.sub, _ = _paid_subscription(email="charge-inv@example.com")
        self.sub.status = Subscription.STATUS_PENDING
        self.sub.save()

    def test_charged_creates_invoice(self):
        ok = dispatch({
            "event": "subscription.charged",
            "payload": {
                "subscription": {"entity": {
                    "id": "sub_test_xyz",
                    "current_start": 1750000000,
                    "current_end":   1752592000,
                }},
                "payment": {"entity": {
                    "id": "pay_charge_inv", "amount": 589882, "status": "captured",
                }},
            },
        })
        self.assertTrue(ok)
        self.assertEqual(self.sub.invoices.count(), 1)
        inv = self.sub.invoices.get()
        self.assertEqual(inv.status, Invoice.STATUS_PAID)
        self.assertIsNotNone(inv.payment_id)


class WebhookFailedReplayTest(TestCase):
    """A failed event row must be replayable on Razorpay retry."""

    def setUp(self):
        self.client = Client()
        _paid_subscription(email="replay@example.com")

    def _placeholder(self):
        return None

    def test_failed_row_is_replayed_then_succeeds(self):
        # Round 1 — handler blows up, row gets recorded as failed.
        broken = {
            "_event_id": "evt_replay",
            "event":     "subscription.charged",
            "payload": {
                "subscription": {"entity": {"id": "sub_test_xyz"}},
                # Missing 'payment' → handle_charged KeyErrors.
            },
        }
        resp = _signed_post(self.client, broken)
        self.assertEqual(resp.status_code, 500)
        we = WebhookEvent.objects.get(event_id="evt_replay")
        self.assertEqual(we.status, WebhookEvent.STATUS_FAILED)

        # Round 2 — Razorpay redelivers with the now-correct payload.
        fixed = {
            "_event_id": "evt_replay",
            "event":     "subscription.charged",
            "payload": {
                "subscription": {"entity": {
                    "id": "sub_test_xyz",
                    "current_start": 1750000000,
                    "current_end":   1752592000,
                }},
                "payment": {"entity": {
                    "id": "pay_replay_ok", "amount": 589882, "status": "captured",
                }},
            },
        }
        resp = _signed_post(self.client, fixed)
        self.assertEqual(resp.status_code, 200)

        we.refresh_from_db()
        self.assertEqual(we.status, WebhookEvent.STATUS_PROCESSED)


# ─────────────────────────────────────────────────────────────────────────────
# Upgrade (mid-cycle proration)
# ─────────────────────────────────────────────────────────────────────────────

def _upgrade_fixtures(state="MH"):
    """
    Build a Launch-tier active sub mid-period + a Growth target plan.
    Returns (subscription, launch_plan, growth_plan).
    """
    User = get_user_model()
    Plan.objects.get_or_create(
        name="trial", version=1,
        defaults={
            "display_name": "Trial", "price_inr": "0.00", "is_trial": True,
            "max_chatbots": 1, "max_conversations_per_month": 0,
            "max_pages_scraped": 10,
        },
    )
    # Explicit gst_rate=18 so these exercise the GST-registered proration path
    # (the model default is now 0 — Kylo is unregistered — which PlanDefaultsTest
    # covers separately).
    launch = Plan.objects.create(
        name="launch_v1", version=1, display_name="Launch",
        price_inr="1499.00", sort_order=1, gst_rate=Decimal("18.00"),
        max_chatbots=1, max_conversations_per_month=1000,
        razorpay_plan_id="plan_test_launch",
    )
    growth = Plan.objects.create(
        name="growth_v1", version=1, display_name="Growth",
        price_inr="4999.00", sort_order=2, gst_rate=Decimal("18.00"),
        max_chatbots=3, max_conversations_per_month=3000,
        razorpay_plan_id="plan_test_growth",
    )
    user = User.objects.create_user(email=f"up-{state}@example.com", password="x")
    sub  = get_subscription(user)
    sub.plan = launch
    sub.status = Subscription.STATUS_ACTIVE
    sub.razorpay_subscription_id = "sub_old_xyz"
    # 30-day period; we'll set "now" effectively 10 days in → 20 days left.
    sub.current_period_start = timezone.now() - timezone.timedelta(days=10)
    sub.current_period_end   = sub.current_period_start + timezone.timedelta(days=30)
    sub.billing_state_code   = state
    sub.save()
    return sub, launch, growth


@override_settings(KYLO_STATE_CODE="MH")   # pin: the intra/inter expectations below assume MH
class ProrationMathTest(TestCase):
    """compute_proration produces the right Decimal numbers per state."""

    def test_intra_state_split(self):
        sub, _, growth = _upgrade_fixtures(state="MH")

        q = compute_proration(sub, growth)

        # 20 days left of 30. The components round independently:
        #   old_credit = 1499 × 20/30 = 999.333… → 999.33
        #   new_charge = 4999 × 20/30 = 3332.666… → 3332.67
        #   subtotal   = 3332.67 - 999.33        = 2333.34
        # (NOT 2333.33 — rounding-then-subtracting matters; this is the
        # standard accounting convention and matches what the customer sees
        # on their invoice.)
        self.assertEqual(q["days_left"], 20)
        self.assertEqual(q["days_in_period"], 30)
        self.assertEqual(q["subtotal_inr"], Decimal("2333.34"))
        # 18% on 2333.34 → 420.00. Intra-state splits evenly → 210.00 each.
        self.assertEqual(q["cgst_inr"], Decimal("210.00"))
        self.assertEqual(q["sgst_inr"], Decimal("210.00"))
        self.assertEqual(q["igst_inr"], Decimal("0.00"))
        self.assertEqual(q["total_inr"], Decimal("2753.34"))

    def test_inter_state_igst(self):
        sub, _, growth = _upgrade_fixtures(state="KA")

        q = compute_proration(sub, growth)
        self.assertEqual(q["cgst_inr"], Decimal("0.00"))
        self.assertEqual(q["sgst_inr"], Decimal("0.00"))
        self.assertEqual(q["igst_inr"], Decimal("420.00"))
        self.assertEqual(q["total_inr"], Decimal("2753.34"))

    def test_downgrade_rejected(self):
        # Same-plan or lower-priced target ⇒ UpgradeError; downgrade flow is
        # a separate path (sub.pending_plan applied on next charge).
        sub, launch, growth = _upgrade_fixtures()
        sub.plan = growth
        sub.save()
        with self.assertRaises(UpgradeError):
            compute_proration(sub, launch)

    def test_same_plan_rejected(self):
        sub, launch, _ = _upgrade_fixtures()
        with self.assertRaises(UpgradeError):
            compute_proration(sub, launch)

    def test_non_active_sub_rejected(self):
        sub, _, growth = _upgrade_fixtures()
        sub.status = Subscription.STATUS_HALTED
        sub.save()
        with self.assertRaises(UpgradeError):
            compute_proration(sub, growth)


@override_settings(KYLO_STATE_CODE="MH")   # pin: GST split expectations assume MH
class CreateUpgradeOrderTest(TestCase):
    """create_upgrade_order calls Razorpay, persists draft Invoice."""

    @mock.patch("apps.billing.services.upgrade_service.get_client")
    def test_creates_order_and_draft_invoice(self, mock_client):
        sub, _, growth = _upgrade_fixtures(state="MH")
        mock_client.return_value.order.create.return_value = {"id": "order_test_1"}

        result = create_upgrade_order(sub, growth)

        self.assertEqual(result["order_id"], "order_test_1")
        self.assertEqual(result["amount"], 275334)   # ₹2753.34 in paise
        self.assertEqual(result["currency"], "INR")

        # Draft invoice persisted, with subtotal/GST split filled in.
        inv = Invoice.objects.get(subscription=sub, status=Invoice.STATUS_DRAFT)
        self.assertEqual(inv.subtotal_inr, Decimal("2333.34"))
        self.assertEqual(inv.cgst_inr, Decimal("210.00"))
        self.assertEqual(inv.total_inr, Decimal("2753.34"))

        # Razorpay was called with the right notes (the webhook fallback
        # depends on these).
        called_args = mock_client.return_value.order.create.call_args[0][0]
        self.assertEqual(called_args["amount"], 275334)
        self.assertEqual(called_args["currency"], "INR")
        self.assertEqual(called_args["notes"]["type"], "upgrade_proration")
        self.assertEqual(called_args["notes"]["new_plan_id"], str(growth.id))


class FinalizeUpgradeTest(TestCase):
    """finalize_upgrade swaps plan, calls Razorpay cancel + create, marks invoice paid."""

    def _arrange(self):
        sub, _, growth = _upgrade_fixtures(state="MH")
        # Pre-create the draft invoice that create_upgrade_order would have written.
        from datetime import date as date_cls
        Invoice.objects.create(
            subscription=sub,
            invoice_number="KYL/2026-27/000999",
            period_start=date_cls.today(),
            period_end=sub.current_period_end.date(),
            subtotal_inr="2333.33",
            cgst_inr="210.00", sgst_inr="210.00", igst_inr="0.00",
            total_inr="2753.33",
            place_of_supply="MH",
            status=Invoice.STATUS_DRAFT,
        )
        return sub, growth

    @mock.patch("apps.billing.services.upgrade_service.get_client")
    def test_happy_path_swaps_plan_and_marks_invoice_paid(self, mock_client):
        sub, growth = self._arrange()
        mock_client.return_value.subscription.cancel.return_value = {"status": "cancelled"}
        mock_client.return_value.subscription.create.return_value = {"id": "sub_new_abc"}
        # finalize_upgrade re-fetches the order to bind payment→plan (anti
        # bait-and-switch). Mock it as paid, with notes matching this upgrade.
        mock_client.return_value.order.fetch.return_value = {
            "status": "paid",
            "notes": {"subscription_id": str(sub.id), "new_plan_id": str(growth.id)},
        }

        finalize_upgrade(
            sub, growth,
            razorpay_payment_id="pay_up_1",
            razorpay_order_id="order_up_1",
        )

        sub.refresh_from_db()
        self.assertEqual(sub.plan_id, growth.id)
        self.assertEqual(sub.razorpay_subscription_id, "sub_new_abc")
        self.assertEqual(sub.status, Subscription.STATUS_ACTIVE)

        # Razorpay was told to cancel old sub immediately + create new one
        # starting at the existing period end.
        mock_client.return_value.subscription.cancel.assert_called_once_with(
            "sub_old_xyz", {"cancel_at_cycle_end": 0},
        )
        create_args = mock_client.return_value.subscription.create.call_args[0][0]
        self.assertEqual(create_args["plan_id"], "plan_test_growth")
        self.assertEqual(
            create_args["start_at"],
            int(sub.current_period_end.timestamp()),
        )

        # Invoice attached + flipped to PAID.
        inv = Invoice.objects.get(invoice_number="KYL/2026-27/000999")
        self.assertEqual(inv.status, Invoice.STATUS_PAID)
        self.assertIsNotNone(inv.payment_id)
        self.assertEqual(inv.payment.razorpay_payment_id, "pay_up_1")
        self.assertEqual(inv.payment.amount_inr, Decimal("2753.33"))   # fixture invoice value

    @mock.patch("apps.billing.services.upgrade_service.get_client")
    def test_idempotent_on_duplicate_payment_id(self, mock_client):
        sub, growth = self._arrange()
        mock_client.return_value.subscription.cancel.return_value = {}
        mock_client.return_value.subscription.create.return_value = {"id": "sub_new_abc"}
        mock_client.return_value.order.fetch.return_value = {
            "status": "paid",
            "notes": {"subscription_id": str(sub.id), "new_plan_id": str(growth.id)},
        }

        finalize_upgrade(
            sub, growth,
            razorpay_payment_id="pay_dup",
            razorpay_order_id="order_dup",
        )
        first_count = Payment.objects.count()

        # Second call (e.g. webhook fallback after verify already succeeded)
        # must be a no-op — no duplicate Payment, no second Razorpay cancel.
        finalize_upgrade(
            sub, growth,
            razorpay_payment_id="pay_dup",
            razorpay_order_id="order_dup",
        )
        self.assertEqual(Payment.objects.count(), first_count)
        # cancel + create were called exactly once each.
        self.assertEqual(mock_client.return_value.subscription.cancel.call_count, 1)
        self.assertEqual(mock_client.return_value.subscription.create.call_count, 1)


class UpgradeEndpointsTest(TestCase):
    """The HTTP wrappers around the service — auth + serialization."""

    def setUp(self):
        self.sub, _, self.growth = _upgrade_fixtures(state="MH")
        # The API uses DRF + JWT, so the stdlib `Client.force_login` (session
        # auth) doesn't satisfy IsAuthenticated. Use DRF's APIClient with
        # `force_authenticate`.
        self.client = APIClient()
        self.client.force_authenticate(user=self.sub.user)

    def test_upgrade_quote_returns_decimal_strings(self):
        resp = self.client.post(
            reverse("billing-upgrade-quote"),
            {"plan_id": self.growth.id},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        # Decimal values are serialized as strings so the frontend can render
        # them verbatim without float drift.
        self.assertEqual(body["total_inr"], "2753.34")
        self.assertEqual(body["days_left"], 20)

    def test_upgrade_quote_rejects_unknown_plan(self):
        resp = self.client.post(
            reverse("billing-upgrade-quote"),
            {"plan_id": 999999},
            format="json",
        )
        self.assertEqual(resp.status_code, 404)

    @mock.patch("apps.billing.services.upgrade_service.get_client")
    def test_upgrade_endpoint_returns_checkout_config(self, mock_client):
        mock_client.return_value.order.create.return_value = {"id": "order_view_1"}

        resp = self.client.post(
            reverse("billing-upgrade"),
            {"plan_id": self.growth.id},
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["order_id"], "order_view_1")
        self.assertEqual(body["amount"], 275334)
        self.assertEqual(body["currency"], "INR")
        self.assertEqual(body["new_plan"]["id"], self.growth.id)


# ─────────────────────────────────────────────────────────────────────────────
# Invoice PDF generation + amount-words helper
# ─────────────────────────────────────────────────────────────────────────────

class AmountInWordsTest(TestCase):
    """The Indian-numbering words helper must follow lakh/crore conventions."""

    def test_simple_rupees(self):
        from apps.billing.tasks import amount_to_indian_words
        self.assertEqual(
            amount_to_indian_words("1499.00"),
            "Rupees One Thousand Four Hundred Ninety Nine Only",
        )

    def test_rupees_with_paise(self):
        from apps.billing.tasks import amount_to_indian_words
        # 18% GST on 1499 = 269.82 → total 1768.82. Paise must come through.
        self.assertEqual(
            amount_to_indian_words("1768.82"),
            "Rupees One Thousand Seven Hundred Sixty Eight and Eighty Two Paise Only",
        )

    def test_lakh_formatting(self):
        from apps.billing.tasks import amount_to_indian_words
        # Annual Scale plan (1,43,988) — Indian comma grouping, lakh in words.
        self.assertEqual(
            amount_to_indian_words("143988.00"),
            "Rupees One Lakh Forty Three Thousand Nine Hundred Eighty Eight Only",
        )

    def test_zero(self):
        from apps.billing.tasks import amount_to_indian_words
        self.assertEqual(amount_to_indian_words("0.00"), "Rupees Zero Only")


class RenderInvoicePdfTest(TestCase):
    """End-to-end: issue_invoice → Celery task renders → pdf_url populated."""

    def setUp(self):
        _ensure_trial_plan()
        self.plan = Plan.objects.create(
            name="launch_v1", version=1, display_name="Launch",
            price_inr="1499.00", sort_order=1,
            max_chatbots=1, max_conversations_per_month=1000,
            razorpay_plan_id="plan_test_launch",
        )
        self.user = User.objects.create_user(
            email="invoice@example.com", password="x"
        )
        self.sub = get_subscription(self.user)
        now = timezone.now()
        self.sub.plan = self.plan
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.current_period_start = now
        self.sub.current_period_end   = now + timezone.timedelta(days=30)
        self.sub.save()

    def test_render_writes_pdf_url(self):
        """
        The render task must write a non-empty URL back to the Invoice row.
        Filesystem backend → URL starts with `/media/invoices/`. We don't
        assert exact bytes (font availability varies) — just structure.
        """
        from apps.billing.tasks import render_invoice_pdf

        invoice = issue_invoice(
            self.sub,
            period_start=date(2026, 6, 1),
            period_end=date(2026, 6, 30),
        )

        # transaction.on_commit only fires in a real transaction in tests with
        # TransactionTestCase. Plain TestCase wraps each test in a transaction
        # that rolls back, so the on_commit callback is never run. Drive the
        # task manually here to assert the rendering path.
        url = render_invoice_pdf(invoice.id)

        self.assertTrue(url, "expected a non-empty pdf_url")
        self.assertIn("invoices/", url)
        invoice.refresh_from_db()
        self.assertEqual(invoice.pdf_url, url)

    def test_render_is_idempotent(self):
        """Running twice replaces the file in place; URL stable."""
        from apps.billing.tasks import render_invoice_pdf

        invoice = issue_invoice(
            self.sub,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
        )
        first  = render_invoice_pdf(invoice.id)
        second = render_invoice_pdf(invoice.id)
        # Same filename → same URL.
        self.assertEqual(first, second)


class InvoiceEndpointsTest(TestCase):
    """List + per-row PDF endpoints — ownership-checked."""

    def setUp(self):
        _ensure_trial_plan()
        self.plan = Plan.objects.create(
            name="launch_v1", version=1, display_name="Launch",
            price_inr="1499.00", sort_order=1,
            max_chatbots=1, max_conversations_per_month=1000,
            razorpay_plan_id="plan_test_launch",
        )

        self.owner = User.objects.create_user(email="owner@example.com", password="x")
        self.other = User.objects.create_user(email="other@example.com", password="x")
        sub = get_subscription(self.owner)
        now = timezone.now()
        sub.plan = self.plan
        sub.status = Subscription.STATUS_ACTIVE
        sub.current_period_start = now
        sub.current_period_end   = now + timezone.timedelta(days=30)
        sub.save()
        self.sub = sub

        self.invoice = issue_invoice(
            self.sub,
            period_start=date(2026, 8, 1),
            period_end=date(2026, 8, 31),
        )

        # Authenticated APIClients for both users.
        self.owner_client = APIClient()
        self.owner_client.force_authenticate(user=self.owner)
        self.other_client = APIClient()
        self.other_client.force_authenticate(user=self.other)

    def test_list_returns_own_invoices(self):
        resp = self.owner_client.get(reverse("billing-invoices"))
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body), 1)
        self.assertEqual(body[0]["invoice_number"], self.invoice.invoice_number)
        self.assertEqual(body[0]["plan_name"], "Launch")

    def test_list_excludes_drafts(self):
        # Issuing a draft (no payment, status=draft) should not appear.
        draft = issue_invoice(
            self.sub,
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 30),
            status=Invoice.STATUS_DRAFT,
        )
        resp = self.owner_client.get(reverse("billing-invoices"))
        numbers = {row["invoice_number"] for row in resp.json()}
        self.assertNotIn(draft.invoice_number, numbers)

    def test_list_isolates_users(self):
        resp = self.other_client.get(reverse("billing-invoices"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    def test_pdf_endpoint_renders_on_demand(self):
        """If pdf_url is missing, hitting /pdf/ renders synchronously and then
        streams the PDF bytes back as an attachment (auth-protected, so it works
        even in prod where Django doesn't serve /media/)."""
        Invoice.objects.filter(id=self.invoice.id).update(pdf_url="")

        resp = self.owner_client.get(
            reverse("billing-invoice-pdf", args=[self.invoice.id])
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertIn("attachment", resp["Content-Disposition"])

        self.invoice.refresh_from_db()
        self.assertTrue(self.invoice.pdf_url)

    def test_pdf_endpoint_rejects_non_owner(self):
        """Another user must not be able to download someone else's invoice."""
        resp = self.other_client.get(
            reverse("billing-invoice-pdf", args=[self.invoice.id])
        )
        self.assertEqual(resp.status_code, 404)

    def test_pdf_endpoint_requires_auth(self):
        anon = APIClient()
        resp = anon.get(reverse("billing-invoice-pdf", args=[self.invoice.id]))
        self.assertIn(resp.status_code, (401, 403))


# ─────────────────────────────────────────────────────────────────────────────
# Charge-scoped idempotency (R1/R4 fixes)
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(KYLO_STATE_CODE="MH", INVOICE_NUMBER_PREFIX="KYL")
class ChargeScopedIdempotencyTest(TestCase):
    """issue_invoice must dedupe on the Razorpay payment id, not the period."""

    def setUp(self):
        # get_subscription() needs an active free/trial plan to land new users on.
        Plan.objects.create(
            name="free", version=1, display_name="Free",
            price_inr="0.00", is_free=True,
        )
        self.plan = Plan.objects.create(
            name="growth_v1", version=1, display_name="Growth",
            price_inr="4999.00", sort_order=2, gst_rate=Decimal("18.00"),
        )
        self.user = User.objects.create_user(email="idem@example.com", password="x")
        self.sub = get_subscription(self.user)
        self.sub.plan = self.plan
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.billing_state_code = "MH"
        self.sub.save()

    def test_same_payment_id_dedupes_across_different_periods(self):
        a = issue_invoice(
            self.sub, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            razorpay_payment_id="pay_X", source=Invoice.SOURCE_WEBHOOK,
        )
        # Same capture, different period dates (e.g. verify-defensive vs the
        # real Razorpay boundaries) must NOT mint a second invoice.
        b = issue_invoice(
            self.sub, period_start=date(2026, 7, 1), period_end=date(2026, 7, 31),
            razorpay_payment_id="pay_X", source=Invoice.SOURCE_RECONCILER,
        )
        self.assertEqual(a.id, b.id)
        self.assertEqual(Invoice.objects.count(), 1)
        # Only one gapless number was consumed for the FY.
        self.assertEqual(
            InvoiceCounter.objects.get(fiscal_year="2026-27").last_number, 1
        )

    def test_payment_id_derived_from_payment_object(self):
        p = Payment.objects.create(
            subscription=self.sub, razorpay_payment_id="pay_Y",
            amount_inr=Decimal("5898.82"), status="captured",
            event_type="subscription.charged", raw_payload={},
        )
        a = issue_invoice(
            self.sub, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            payment=p,
        )
        self.assertEqual(a.razorpay_payment_id, "pay_Y")
        self.assertEqual(a.status, Invoice.STATUS_PAID)
        # Re-issue for the same payment (different period) is a no-op.
        b = issue_invoice(
            self.sub, period_start=date(2026, 8, 1), period_end=date(2026, 8, 31),
            payment=p,
        )
        self.assertEqual(a.id, b.id)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_distinct_payments_get_distinct_invoices(self):
        a = issue_invoice(
            self.sub, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            razorpay_payment_id="pay_A",
        )
        b = issue_invoice(
            self.sub, period_start=date(2026, 7, 1), period_end=date(2026, 7, 31),
            razorpay_payment_id="pay_B",
        )
        self.assertNotEqual(a.id, b.id)
        self.assertEqual(Invoice.objects.count(), 2)
        self.assertEqual(
            InvoiceCounter.objects.get(fiscal_year="2026-27").last_number, 2
        )

    def test_unpaid_draft_still_dedupes_on_period(self):
        a = issue_invoice(
            self.sub, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            subtotal_inr=Decimal("100.00"), status=Invoice.STATUS_DRAFT,
            source=Invoice.SOURCE_UPGRADE,
        )
        b = issue_invoice(
            self.sub, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
            subtotal_inr=Decimal("100.00"), status=Invoice.STATUS_DRAFT,
            source=Invoice.SOURCE_UPGRADE,
        )
        self.assertEqual(a.id, b.id)
        self.assertEqual(Invoice.objects.count(), 1)


# ─────────────────────────────────────────────────────────────────────────────
# Reconciliation sweep (replay backstop for missed webhooks)
# ─────────────────────────────────────────────────────────────────────────────

@override_settings(KYLO_STATE_CODE="MH", INVOICE_NUMBER_PREFIX="KYL")
class ReconcileSweepTest(TestCase):
    def setUp(self):
        from datetime import datetime, timedelta, timezone as dt_tz

        # get_subscription() needs an active free plan to land new users on.
        self.free_plan = Plan.objects.create(
            name="free", version=1, display_name="Free",
            price_inr="0.00", is_free=True,
        )
        self.paid_plan = Plan.objects.create(
            name="growth_v1", version=1, display_name="Growth",
            price_inr="4999.00", sort_order=2, gst_rate=Decimal("18.00"),
            razorpay_plan_id="plan_growth",
        )
        self.user = User.objects.create_user(email="rec@example.com", password="x")
        self.sub = get_subscription(self.user)
        self.sub.plan = self.paid_plan
        self.sub.status = Subscription.STATUS_ACTIVE
        self.sub.billing_state_code = "MH"
        self.sub.razorpay_subscription_id = "sub_RP1"
        self.sub.current_period_start = timezone.now()
        self.sub.current_period_end = timezone.now() + timedelta(days=30)
        self.sub.save()

        self.cs = int(datetime(2026, 6, 1, 12, 0, tzinfo=dt_tz.utc).timestamp())
        self.ce = int(datetime(2026, 7, 1, 12, 0, tzinfo=dt_tz.utc).timestamp())

    def _fake_client(self, payment_id="pay_RP1", amount=589882):
        client = mock.Mock()
        client.invoice.all.return_value = {
            "items": [{"status": "paid", "payment_id": payment_id, "amount": amount}]
        }
        client.subscription.fetch.return_value = {
            "id": "sub_RP1", "current_start": self.cs, "current_end": self.ce,
        }
        return client

    def test_reconcile_issues_missing_invoice(self):
        # The user has accrued usage this period — it must survive reconcile.
        UsageTracker.objects.create(
            user=self.user, period_start=date(2026, 6, 1), messages_used=10,
        )
        from apps.billing.services import reconcile_service

        with mock.patch.object(reconcile_service, "get_client",
                               return_value=self._fake_client()):
            summary = reconcile_service.reconcile_all()

        self.assertEqual(summary["reconciled"], 1)
        inv = Invoice.objects.get()
        self.assertEqual(inv.razorpay_payment_id, "pay_RP1")
        self.assertEqual(inv.source, Invoice.SOURCE_RECONCILER)
        self.assertTrue(Payment.objects.filter(razorpay_payment_id="pay_RP1").exists())
        # Usage NOT wiped by the late replay.
        self.assertEqual(
            UsageTracker.objects.get(user=self.user).messages_used, 10
        )

    def test_reconcile_is_idempotent(self):
        from apps.billing.services import reconcile_service

        with mock.patch.object(reconcile_service, "get_client",
                               return_value=self._fake_client()):
            reconcile_service.reconcile_all()
            second = reconcile_service.reconcile_all()

        self.assertEqual(second["reconciled"], 0)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_webhook_then_reconcile_no_duplicate(self):
        from apps.billing.services import reconcile_service
        from apps.billing.services.webhook_service import apply_subscription_charge

        # Webhook lands first.
        apply_subscription_charge(
            {"id": "sub_RP1", "current_start": self.cs, "current_end": self.ce},
            {"id": "pay_RP1", "amount": 589882, "status": "captured"},
            event_type="subscription.charged", source=Invoice.SOURCE_WEBHOOK,
        )
        self.assertEqual(Invoice.objects.count(), 1)

        # Sweep runs later and must not duplicate.
        with mock.patch.object(reconcile_service, "get_client",
                               return_value=self._fake_client()):
            summary = reconcile_service.reconcile_all()

        self.assertEqual(summary["reconciled"], 0)
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(Invoice.objects.get().source, Invoice.SOURCE_WEBHOOK)

    def test_candidate_subscriptions_excludes_non_billable(self):
        from apps.billing.services.reconcile_service import candidate_subscriptions

        # self.free_plan already exists from setUp; just add a trial plan.
        trial_plan = Plan.objects.create(
            name="trial", version=1, display_name="Trial", price_inr="0.00",
            is_trial=True,
        )

        def _mk(email, plan, status, rp_id):
            u = User.objects.create_user(email=email, password="x")
            s = get_subscription(u)
            s.plan = plan
            s.status = status
            s.razorpay_subscription_id = rp_id
            s.save()
            return s

        free_sub    = _mk("f@e.com", self.free_plan, Subscription.STATUS_ACTIVE, "sub_f")
        trial_sub   = _mk("t@e.com", trial_plan, Subscription.STATUS_TRIAL, "sub_t")
        pending_sub = _mk("p@e.com", self.paid_plan, Subscription.STATUS_PENDING, "sub_p")
        no_rp_sub   = _mk("n@e.com", self.paid_plan, Subscription.STATUS_ACTIVE, "")

        ids = set(candidate_subscriptions().values_list("id", flat=True))
        self.assertIn(self.sub.id, ids)              # paid + active + rp id
        self.assertNotIn(free_sub.id, ids)
        self.assertNotIn(trial_sub.id, ids)
        self.assertNotIn(pending_sub.id, ids)
        self.assertNotIn(no_rp_sub.id, ids)


# ─────────────────────────────────────────────────────────────────────────────
# Follow-ups: uncancel endpoint, card capture, card-expiry reminders
# ─────────────────────────────────────────────────────────────────────────────

class UncancelEndpointTest(TestCase):
    """POST /uncancel/ creates a replacement mandate and clears the flag."""

    def setUp(self):
        self.sub, self.launch, _ = _upgrade_fixtures(state="MH")
        self.sub.cancel_at_period_end = True
        self.sub.save(update_fields=["cancel_at_period_end"])
        self.api = APIClient()
        self.api.force_authenticate(user=self.sub.user)

    @mock.patch("apps.billing.views.get_razorpay_client")
    def test_uncancel_replaces_and_clears_flag(self, mock_client):
        mock_client.return_value.subscription.create.return_value = {"id": "sub_new_uc"}
        mock_client.return_value.subscription.cancel.return_value = {"status": "cancelled"}

        expected_start = int(self.sub.current_period_end.timestamp())
        resp = self.api.post(reverse("billing-uncancel"))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["subscription_id"], "sub_new_uc")

        self.sub.refresh_from_db()
        self.assertFalse(self.sub.cancel_at_period_end)
        self.assertEqual(self.sub.razorpay_subscription_id, "sub_new_uc")

        # New Razorpay sub starts at the existing period end (no double charge).
        args = mock_client.return_value.subscription.create.call_args[0][0]
        self.assertEqual(args["start_at"], expected_start)

    def test_uncancel_rejected_when_not_scheduled(self):
        self.sub.cancel_at_period_end = False
        self.sub.save(update_fields=["cancel_at_period_end"])
        resp = self.api.post(reverse("billing-uncancel"))
        self.assertEqual(resp.status_code, 400)


class CapturePaymentMethodTest(TestCase):
    """capture_payment_method stores card metadata; no-ops for non-card."""

    def setUp(self):
        self.sub, _, _ = _upgrade_fixtures(state="MH")

    @mock.patch("apps.billing.services.razorpay_service.get_client")
    def test_captures_card_and_expiry(self, mock_client):
        from apps.billing.tasks import capture_payment_method
        mock_client.return_value.payment.fetch.return_value = {
            "method": "card", "card_id": "card_1",
            "card": {"last4": "4242", "network": "Visa"},  # no expiry → triggers card.fetch
        }
        mock_client.return_value.card.fetch.return_value = {
            "last4": "4242", "network": "Visa", "expiry_month": 8, "expiry_year": 2030,
        }
        capture_payment_method(self.sub.id, "pay_1")

        self.sub.refresh_from_db()
        self.assertEqual(self.sub.card_last4, "4242")
        self.assertEqual(self.sub.card_network, "Visa")
        self.assertEqual(self.sub.card_expiry_month, 8)
        self.assertEqual(self.sub.card_expiry_year, 2030)

    @mock.patch("apps.billing.services.razorpay_service.get_client")
    def test_non_card_is_noop(self, mock_client):
        from apps.billing.tasks import capture_payment_method
        mock_client.return_value.payment.fetch.return_value = {"method": "upi"}
        capture_payment_method(self.sub.id, "pay_2")
        self.sub.refresh_from_db()
        self.assertEqual(self.sub.card_last4, "")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                   DEFAULT_FROM_EMAIL="support@kylo.in")
class CardExpiryReminderTest(TestCase):
    """send_card_expiry_reminders nudges soon-expiring cards exactly once."""

    def setUp(self):
        self.sub, _, _ = _upgrade_fixtures(state="MH")
        self.sub.card_last4 = "4242"
        self.sub.card_network = "Visa"

    def test_reminds_card_expiring_this_month_once(self):
        from apps.billing.tasks import send_card_expiry_reminders
        now = timezone.now()
        self.sub.card_expiry_month = now.month
        self.sub.card_expiry_year = now.year
        self.sub.save()

        self.assertEqual(send_card_expiry_reminders()["sent"], 1)
        self.sub.refresh_from_db()
        self.assertIsNotNone(self.sub.card_expiry_reminded_at)
        # Idempotent — already reminded for this card.
        self.assertEqual(send_card_expiry_reminders()["sent"], 0)

    def test_skips_card_far_in_future(self):
        from apps.billing.tasks import send_card_expiry_reminders
        self.sub.card_expiry_month = 1
        self.sub.card_expiry_year = timezone.now().year + 5
        self.sub.save()
        self.assertEqual(send_card_expiry_reminders()["sent"], 0)
