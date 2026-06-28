"""
Tests for the billing fixes:
  - proration rejects cross-cadence (monthly↔yearly) and same/lower price
  - per-bot tier clamping (resolve_routed_tier)

DB-free (SimpleTestCase) — uses unsaved model instances for the pure proration
guards, which run before any DB access.
"""
from datetime import timedelta

from django.test import SimpleTestCase
from django.utils import timezone

from apps.billing.models import Plan, Subscription
from apps.billing.services.upgrade_service import compute_proration, UpgradeError
from apps.billing.services.gates_service import resolve_routed_tier


def _active_sub(plan):
    now = timezone.now()
    return Subscription(
        status=Subscription.STATUS_ACTIVE,
        plan=plan,
        current_period_start=now - timedelta(days=10),
        current_period_end=now + timedelta(days=20),
    )


class ProrationGuardTests(SimpleTestCase):
    def test_rejects_cross_cadence_monthly_to_yearly(self):
        monthly = Plan(id=1, price_inr="1499.00", billing_period="monthly")
        yearly = Plan(id=2, price_inr="14388.00", billing_period="yearly")
        with self.assertRaises(UpgradeError):
            compute_proration(_active_sub(monthly), yearly)

    def test_rejects_same_or_lower_price(self):
        higher = Plan(id=1, price_inr="4999.00", billing_period="monthly")
        lower = Plan(id=2, price_inr="1499.00", billing_period="monthly")
        with self.assertRaises(UpgradeError):
            compute_proration(_active_sub(higher), lower)

    def test_same_cadence_upgrade_is_allowed(self):
        launch = Plan(id=1, price_inr="1499.00", billing_period="monthly", gst_rate=0)
        growth = Plan(id=2, price_inr="4999.00", billing_period="monthly", gst_rate=0)
        result = compute_proration(_active_sub(launch), growth)
        self.assertEqual(result["new_plan_id"], 2)
        self.assertGreater(result["subtotal_inr"], 0)


class TierClampTests(SimpleTestCase):
    def test_ceiling_clamps_down(self):
        self.assertEqual(
            resolve_routed_tier("advanced", minimum="auto", maximum="standard"),
            "standard",
        )

    def test_floor_clamps_up(self):
        self.assertEqual(
            resolve_routed_tier("standard", minimum="advanced", maximum="auto"),
            "advanced",
        )

    def test_auto_bounds_are_noop(self):
        self.assertEqual(resolve_routed_tier("advanced", "auto", "auto"), "advanced")
