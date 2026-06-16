# apps/analytics/scoping.py

from __future__ import annotations
from django.db.models import QuerySet


def scope_queryset(user, qs: QuerySet) -> QuerySet:
    if user.is_staff or user.is_superuser:
        return qs
    return qs.filter(user=user)
