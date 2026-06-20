# apps/users/signals.py
#
# Ensure every user has a Personal workspace (Organization) — Phase 1.
# Existing users were backfilled by migration 0016; this covers everyone
# created afterwards (email signup, Google signup, admin, etc.) so the
# "every user owns exactly one Personal org" invariant always holds.

import logging

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_personal_org(sender, instance, created, **kwargs):
    if not created:
        return
    try:
        from apps.users.services.organizations import ensure_personal_org
        ensure_personal_org(instance)
    except Exception as exc:  # never let org creation break user creation
        logger.warning("Could not create personal org for %s: %s", instance.email, exc)
