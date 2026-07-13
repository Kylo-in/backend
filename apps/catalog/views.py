# apps/catalog/views.py
#
# Catalog CRUD. Scoped to the ACCOUNT OWNER (team members operate on the
# owner's catalogs, like CRM connections). Writes require the 'edit' team
# permission; catalog deletion requires 'delete'.

import logging

from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.services.team import account_owner, can

from .models import Catalog, CatalogField, CatalogItem
from .services import (
    catalog_payload, clean_card_slots, clean_unit, clean_values, field_payload,
    generate_sku, item_payload, sanitize_options, seed_from_template,
    unique_field_key,
    used_by_map,
)
from .templates import VALID_TEMPLATE_IDS

logger = logging.getLogger(__name__)

FIELD_TYPES = {t for t, _ in CatalogField.TYPES}


def _forbid(action):
    return Response(
        {"detail": f"You don't have permission to {action} catalogs."},
        status=status.HTTP_403_FORBIDDEN,
    )


def _get_catalog(request, catalog_id) -> Catalog:
    return get_object_or_404(Catalog, id=catalog_id, user=account_owner(request.user))


class CatalogListCreateView(APIView):
    """GET /api/v1/catalog/ · POST /api/v1/catalog/"""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        owner = account_owner(request.user)
        used = used_by_map(owner)
        catalogs = (
            Catalog.objects.filter(user=owner)
            .prefetch_related("fields", "items")
        )
        return Response({
            "catalogs": [
                catalog_payload(c, used_by=used.get(str(c.id), 0)) for c in catalogs
            ],
        })

    def post(self, request):
        if not can(request.user, "edit"):
            return _forbid("create")
        owner = account_owner(request.user)
        name = str(request.data.get("name", "")).strip()
        template_id = request.data.get("template_id", "custom")
        if not name:
            return Response({"detail": "Catalog name is required."}, status=400)
        if template_id not in VALID_TEMPLATE_IDS:
            return Response({"detail": f"Unknown template '{template_id}'."}, status=400)
        with transaction.atomic():
            catalog = Catalog.objects.create(user=owner, name=name[:120])
            seed_from_template(catalog, template_id)
        return Response(catalog_payload(catalog), status=status.HTTP_201_CREATED)


class CatalogDetailView(APIView):
    """GET / PATCH / DELETE /api/v1/catalog/<id>/

    PATCH accepts any of:
      name        — rename
      card_slots  — full slot map (validated against schema)
      template_id — with reset=true: reseed fields+slots, DELETE all items
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, catalog_id):
        catalog = _get_catalog(request, catalog_id)
        used = used_by_map(catalog.user)
        return Response(catalog_payload(catalog, used_by=used.get(str(catalog.id), 0)))

    def patch(self, request, catalog_id):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)

        if "name" in request.data:
            name = str(request.data["name"]).strip()
            if not name:
                return Response({"detail": "Catalog name is required."}, status=400)
            catalog.name = name[:120]
            catalog.save(update_fields=["name", "updated_at"])

        if "card_slots" in request.data:
            cleaned, err = clean_card_slots(catalog, request.data["card_slots"])
            if err:
                return Response({"detail": err}, status=400)
            catalog.card_slots = cleaned
            catalog.save(update_fields=["card_slots", "updated_at"])

        if "template_id" in request.data:
            template_id = request.data["template_id"]
            if template_id not in VALID_TEMPLATE_IDS:
                return Response({"detail": f"Unknown template '{template_id}'."}, status=400)
            if template_id != catalog.template_id:
                if not request.data.get("reset"):
                    return Response(
                        {"detail": "Switching template requires reset=true (it clears fields and items)."},
                        status=400,
                    )
                with transaction.atomic():
                    catalog.items.all().delete()
                    seed_from_template(catalog, template_id)

        catalog.refresh_from_db()
        used = used_by_map(catalog.user)
        return Response(catalog_payload(catalog, used_by=used.get(str(catalog.id), 0)))

    def delete(self, request, catalog_id):
        if not can(request.user, "delete"):
            return _forbid("delete")
        catalog = _get_catalog(request, catalog_id)
        catalog.delete()
        # Bots configured with this catalog keep their tool_config — the
        # skill card goes amber ("catalog deleted") on next load, and
        # re-selecting a catalog heals it. See brief edge case 20.
        return Response(status=status.HTTP_204_NO_CONTENT)


class FieldListCreateView(APIView):
    """POST /api/v1/catalog/<id>/fields/"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, catalog_id):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        name = str(request.data.get("name", "")).strip()
        ftype = request.data.get("type", "text")
        if not name:
            return Response({"detail": "Field name is required."}, status=400)
        if ftype not in FIELD_TYPES:
            return Response({"detail": f"Unknown field type '{ftype}'."}, status=400)
        options = request.data.get("options") or []
        if ftype == CatalogField.TYPE_CHOICE and not isinstance(options, list):
            return Response({"detail": "options must be a list."}, status=400)
        unit, unit_err = clean_unit(request.data.get("unit"))
        if unit_err:
            return Response({"detail": unit_err}, status=400)
        field = CatalogField.objects.create(
            catalog=catalog,
            key=unique_field_key(catalog, name),
            name=name[:80],
            desc=str(request.data.get("desc", ""))[:200],
            type=ftype,
            options=sanitize_options(options) if ftype == "choice" else [],
            filterable=bool(request.data.get("filterable", False)),
            show_on_card=bool(request.data.get("show_on_card", True)),
            unit=unit,
            order=catalog.fields.count(),
        )
        return Response(field_payload(field), status=status.HTTP_201_CREATED)


class FieldDetailView(APIView):
    """PATCH / DELETE /api/v1/catalog/<id>/fields/<key>/"""
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, catalog_id, field_key):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        field = get_object_or_404(CatalogField, catalog=catalog, key=field_key)

        if "name" in request.data:
            name = str(request.data["name"]).strip()
            if not name:
                return Response({"detail": "Field name is required."}, status=400)
            field.name = name[:80]
        if "desc" in request.data:
            field.desc = str(request.data["desc"])[:200]
        if "type" in request.data:
            if request.data["type"] not in FIELD_TYPES:
                return Response({"detail": f"Unknown field type '{request.data['type']}'."}, status=400)
            field.type = request.data["type"]
        if "options" in request.data:
            options = request.data["options"] or []
            if not isinstance(options, list):
                return Response({"detail": "options must be a list."}, status=400)
            field.options = sanitize_options(options)
        if "filterable" in request.data:
            field.filterable = bool(request.data["filterable"])
        if "show_on_card" in request.data:
            field.show_on_card = bool(request.data["show_on_card"])
        if "unit" in request.data:
            unit, err = clean_unit(request.data["unit"])
            if err:
                return Response({"detail": err}, status=400)
            field.unit = unit
        field.save()
        return Response(field_payload(field))

    def delete(self, request, catalog_id, field_key):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        field = get_object_or_404(CatalogField, catalog=catalog, key=field_key)
        with transaction.atomic():
            field.delete()
            # Clear any card slot pointing at the deleted field. Item values
            # keep the orphaned key (hidden, not resurrected — brief EC 1).
            slots = catalog.card_slots or {}
            changed = False
            for slot_id, key in list(slots.items()):
                if key == field_key:
                    slots[slot_id] = None
                    changed = True
            if changed:
                catalog.card_slots = slots
                catalog.save(update_fields=["card_slots", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


class ItemListCreateView(APIView):
    """POST /api/v1/catalog/<id>/items/"""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, catalog_id):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        values, err = clean_values(catalog, request.data.get("values") or {})
        if err:
            return Response({"detail": err}, status=400)
        sku = str(request.data.get("sku", "")).strip() or generate_sku(catalog)
        try:
            item = CatalogItem.objects.create(
                catalog=catalog,
                sku=sku[:80],
                values=values,
                active=bool(request.data.get("active", True)),
                color=str(request.data.get("color", "#6366F1"))[:9],
            )
        except IntegrityError:
            return Response({"detail": f"An item with sku '{sku}' already exists."}, status=400)
        return Response(item_payload(item), status=status.HTTP_201_CREATED)

    def delete(self, request, catalog_id):
        """Bulk-delete items. Body: {"ids": [...]} for a selection, or
        {"all": true} to clear the whole catalog. One request, not N."""
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        qs = catalog.items.all()
        if not request.data.get("all"):
            ids = request.data.get("ids")
            if not (isinstance(ids, list) and ids):
                return Response(
                    {"detail": "Provide a non-empty 'ids' list or 'all': true."},
                    status=400,
                )
            qs = qs.filter(id__in=ids)
        count = qs.count()
        qs.delete()
        return Response({"deleted": count}, status=200)


class ItemImportView(APIView):
    """POST /api/v1/catalog/<id>/import/

    Bulk upsert for CSV / AI import. Body:
        {"rows": [{"sku": "optional", "values": {field_key: value, ...}}, ...]}

    Rows are matched to existing items by sku (update, values merged) or
    created (with a generated sku when absent). Values are validated against
    the schema exactly like single-item writes; rows that fail validation are
    skipped and reported — never imported half-broken. Option values first
    seen on choice fields are appended to the field's options, so imports can
    grow the schema (brief: options grow via import).
    """
    permission_classes = [permissions.IsAuthenticated]

    MAX_ROWS = 2000

    def post(self, request, catalog_id):
        if not can(request.user, "edit"):
            return _forbid("import into")
        catalog = _get_catalog(request, catalog_id)

        rows = request.data.get("rows")
        if not isinstance(rows, list) or not rows:
            return Response({"detail": "rows must be a non-empty list."}, status=400)
        if len(rows) > self.MAX_ROWS:
            return Response({"detail": f"Too many rows (max {self.MAX_ROWS} per request)."}, status=400)

        existing = {i.sku: i for i in catalog.items.all()}
        choice_fields = {f.key: f for f in catalog.fields.all() if f.type == CatalogField.TYPE_CHOICE}

        created = updated = 0
        errors = []
        palette = ["#6366F1", "#3B82F6", "#22C55E", "#8B5CF6", "#EC4899", "#F59E0B", "#14B8A6"]
        new_options = {}   # field_key -> set of option values unseen so far

        with transaction.atomic():
            for idx, row in enumerate(rows):
                if not isinstance(row, dict):
                    errors.append({"row": idx, "error": "Row must be an object."})
                    continue
                values, err = clean_values(catalog, row.get("values") or {})
                if err:
                    errors.append({"row": idx, "error": err})
                    continue
                if not values:
                    errors.append({"row": idx, "error": "No mappable values."})
                    continue

                # Collect unseen choice options (appended to the schema below).
                for key, f in choice_fields.items():
                    vals = values.get(key)
                    if isinstance(vals, list):
                        known = set(f.options or []) | new_options.setdefault(key, set())
                        new_options[key].update(v for v in vals if v not in known)

                sku = str(row.get("sku", "")).strip()[:80]
                item = existing.get(sku) if sku else None
                if item is not None:
                    item.values = {**(item.values or {}), **values}
                    item.save(update_fields=["values", "updated_at"])
                    updated += 1
                else:
                    if not sku:
                        sku = generate_sku(catalog)
                    item = CatalogItem.objects.create(
                        catalog=catalog, sku=sku, values=values,
                        color=palette[(len(existing) + created) % len(palette)],
                    )
                    existing[sku] = item
                    created += 1

            # Grow choice options with values first seen in this import —
            # sanitized, so an import can never smuggle in the tool's OOV
            # sentinel or casing duplicates.
            for key, opts in new_options.items():
                if not opts:
                    continue
                f = choice_fields[key]
                f.options = sanitize_options(list(f.options or []) + sorted(opts))
                f.save(update_fields=["options"])

        return Response({
            "created": created,
            "updated": updated,
            "skipped": len(errors),
            "errors": errors[:20],   # enough to debug, bounded payload
            "catalog": catalog_payload(catalog),
        })


class ItemDetailView(APIView):
    """PATCH / DELETE /api/v1/catalog/<id>/items/<item_id>/"""
    permission_classes = [permissions.IsAuthenticated]

    def patch(self, request, catalog_id, item_id):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        item = get_object_or_404(CatalogItem, catalog=catalog, id=item_id)

        if "values" in request.data:
            values, err = clean_values(catalog, request.data["values"])
            if err:
                return Response({"detail": err}, status=400)
            item.values = values
        if "active" in request.data:
            item.active = bool(request.data["active"])
        if "color" in request.data:
            item.color = str(request.data["color"])[:9]
        item.save()
        return Response(item_payload(item))

    def delete(self, request, catalog_id, item_id):
        if not can(request.user, "edit"):
            return _forbid("edit")
        catalog = _get_catalog(request, catalog_id)
        item = get_object_or_404(CatalogItem, catalog=catalog, id=item_id)
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
