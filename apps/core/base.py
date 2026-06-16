# apps/core/base.py
#
# Shared base ViewSet for all Kylo API ViewSets.
# All domain ViewSets should inherit from AppBaseViewSet.
#
# Provides:
#   • Standard permission enforcement (IsAuthenticated by default)
#   • Admin-only destroy guard
#   • Consistent get_serializer_class() hook (List / Detail / Write pattern)
#   • Section-divider convention for long view files (see §6)

from __future__ import annotations

# ── DRF ───────────────────────────────────────────────────────────────────────
from rest_framework import permissions, status, viewsets
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied
from rest_framework.response import Response

# ── Constants ─────────────────────────────────────────────────────────────────
# Override in subclass to add admin-role check on destroy.
ADMIN_ONLY_DESTROY = False


class AppBaseViewSet(viewsets.ModelViewSet):
    """
    Base ViewSet for all Kylo apps.

    Subclass conventions
    --------------------
    • Define list_serializer_class / detail_serializer_class / write_serializer_class
      and get_serializer_class() will pick the right one automatically.
    • Override get_queryset() — put ALL filtering, annotation, select_related there.
    • Use update_fields=[...] on every .save() call.
    • Raise DRF exceptions instead of returning guard Responses.
    """

    permission_classes    = [permissions.IsAuthenticated]
    list_serializer_class   = None   # lightweight — used for list action
    detail_serializer_class = None   # full nested — used for retrieve
    write_serializer_class  = None   # writable fields — used for create/update

    # ── Serializer routing ────────────────────────────────────────────────────

    def get_serializer_class(self):
        if self.action == "list" and self.list_serializer_class:
            return self.list_serializer_class
        if self.action in ("create", "update", "partial_update") and self.write_serializer_class:
            return self.write_serializer_class
        if self.detail_serializer_class:
            return self.detail_serializer_class
        # Fallback: subclass must define serializer_class
        return super().get_serializer_class()

    # ── Destroy guard ─────────────────────────────────────────────────────────

    def destroy(self, request, *args, **kwargs):
        if ADMIN_ONLY_DESTROY and not getattr(request.user, "is_staff", False):
            raise PermissionDenied("Only admins can delete this resource.")
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response(status=status.HTTP_204_NO_CONTENT)

    # ── Ownership shortcut ────────────────────────────────────────────────────

    def get_owned_queryset(self, qs):
        """Filter a queryset to rows owned by the current user (user= field)."""
        return qs.filter(user=self.request.user)
