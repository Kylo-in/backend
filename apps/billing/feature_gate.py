# apps/billing/feature_gate.py
#
# DRF-level hard gate for paid-only product surfaces (analytics, conversations).
#
# Enforcement happens in DRF's `initial()` — BEFORE the view handler runs — so an
# ungated plan gets a 402 and the endpoint never fetches or returns any data.
# This is the server-side guarantee that data can't be pulled from the Network
# tab on a free plan; the frontend gate is just UX on top of it.

from rest_framework.exceptions import APIException

from apps.billing.services.gates_service import has_feature
from apps.users.services.team import account_owner


class FeatureLockedError(APIException):
    status_code = 402
    default_detail = "This feature isn't included in your current plan. Upgrade to unlock it."
    default_code = "upgrade_required"


class RequiresFeatureMixin:
    """Mix into any APIView/generic view and set `required_feature`.

    Raises 402 (upgrade_required) in initial() when the caller's account plan
    doesn't grant the feature — works for APIView and DRF generics alike.
    """
    required_feature = None

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        feat = self.required_feature
        if feat and request.user and request.user.is_authenticated:
            if not has_feature(account_owner(request.user), feat):
                raise FeatureLockedError({
                    "detail": "This feature isn't included in your current plan. "
                              "Upgrade to unlock it.",
                    "code": "upgrade_required",
                    "feature": feat,
                })
