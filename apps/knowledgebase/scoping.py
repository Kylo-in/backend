# apps/knowledgebase/scoping.py
#
# Row-level queryset scoping by role — §4.
# Views and QuerySets must NOT contain role-based filtering directly.
# Import and call scope_queryset() from get_queryset() in ViewSets instead.

from __future__ import annotations

from django.db.models import QuerySet


def scope_queryset(user, qs: QuerySet) -> QuerySet:
    """
    Return qs filtered to rows the given user is allowed to see.

    Current rule: users only see their own rows (user= ownership).
    Extend this when team/org multi-tenancy is introduced.
    """
    if user.is_staff or user.is_superuser:
        return qs          # admins see everything
    return qs.filter(user=user)
