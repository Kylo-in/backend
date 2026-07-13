# apps/billing/test_feature_overrides.py
#
# Admin comps: Subscription.feature_overrides wins over the plan's feature
# flags in BOTH directions, survives trial expiry, ignores unknown keys, and
# flows through every gate reader (has_feature / require_feature /
# plan_features — the dict the frontend's FeatureGate consumes).

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone

from apps.billing.models import Plan, Subscription
from apps.billing.services.gates_service import (
    has_feature,
    plan_features,
    require_feature,
)


class FeatureOverrideTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.free_plan = Plan.objects.create(
            name="free_t", price_inr=0, analytics=False, conversations=False,
            leads=False,
        )
        cls.paid_plan = Plan.objects.create(
            name="pro_t", price_inr=999, analytics=True, conversations=True,
            leads=True,
        )
        cls.user = User.objects.create_user(email="comp@example.com", password="x")

    def _sub(self, plan, status=Subscription.STATUS_ACTIVE, overrides=None):
        sub, _ = Subscription.objects.update_or_create(
            user=self.user,
            defaults={"plan": plan, "status": status,
                      "feature_overrides": overrides or {}},
        )
        # Gate checks walk user.subscription — drop the cached relation so
        # the second _sub() in a test isn't read through a stale instance.
        self.user = get_user_model().objects.get(pk=self.user.pk)
        return sub

    def test_no_override_falls_back_to_plan(self):
        self._sub(self.free_plan)
        self.assertFalse(has_feature(self.user, "analytics"))
        self._sub(self.paid_plan)
        self.assertTrue(has_feature(self.user, "analytics"))

    def test_override_grants_gated_feature_to_free_user(self):
        self._sub(self.free_plan, overrides={"analytics": True, "leads": True})
        self.assertTrue(has_feature(self.user, "analytics"))
        self.assertTrue(has_feature(self.user, "leads"))
        self.assertFalse(has_feature(self.user, "conversations"))  # not comped
        require_feature(self.user, "analytics")   # must not raise

    def test_override_can_revoke_from_paid_plan(self):
        self._sub(self.paid_plan, overrides={"leads": False})
        self.assertFalse(has_feature(self.user, "leads"))
        self.assertTrue(has_feature(self.user, "analytics"))
        with self.assertRaises(PermissionDenied):
            require_feature(self.user, "leads")

    def test_comp_survives_trial_expiry(self):
        # get_effective_plan() → None, every plan feature False — but the
        # comp is a promise from the admin, not the plan.
        self._sub(self.free_plan, status=Subscription.STATUS_TRIAL_EXPIRED,
                  overrides={"analytics": True})
        sub = Subscription.objects.get(user=self.user)
        sub.trial_end = timezone.now() - timezone.timedelta(days=1)
        sub.save(update_fields=["trial_end"])
        self.assertTrue(has_feature(self.user, "analytics"))
        self.assertFalse(has_feature(self.user, "leads"))

    def test_plan_features_dict_reflects_overrides(self):
        # This dict feeds the frontend FeatureGate — overrides must show here
        # too or the UI would gate what the API allows.
        self._sub(self.free_plan, overrides={"conversations": True})
        feats = plan_features(self.user)
        self.assertTrue(feats["conversations"])
        self.assertFalse(feats["analytics"])

    def test_unknown_keys_ignored(self):
        self._sub(self.free_plan,
                  overrides={"totally_fake_flag": True, "analytics": True})
        feats = plan_features(self.user)
        self.assertNotIn("totally_fake_flag", feats)
        self.assertTrue(feats["analytics"])

    def test_truthy_strings_coerced(self):
        # Admin JSON editing is stringly-typed; a "true"-ish value must not
        # silently deny (bool("false") is True in Python — accept truthiness
        # of the JSON value as stored).
        self._sub(self.free_plan, overrides={"analytics": 1})
        self.assertTrue(has_feature(self.user, "analytics"))
