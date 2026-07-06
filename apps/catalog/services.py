# apps/catalog/services.py
#
# Serialization + seeding + validation helpers shared by views and the
# suggest_from_catalog tool. Payload shapes are the contract with
# frontend/src/services/catalogService.js — change them together.

import re
import uuid

from .models import Catalog, CatalogField, CatalogItem
from .parsing import parse_bound
from .templates import TEMPLATES

SLOT_IDS = ["image", "title", "subtitle", "price", "chip1", "chip2", "chip3", "link"]


# ── Serializers (hand-rolled, like apps/crm) ──────────────────────────────

def field_payload(f: CatalogField) -> dict:
    return {
        "id": f.key,  # frontend uses the key as the opaque field id
        "name": f.name,
        "desc": f.desc,
        "type": f.type,
        "options": f.options or [],
        "filterable": f.filterable,
        "show_on_card": f.show_on_card,
    }


def item_payload(i: CatalogItem) -> dict:
    return {
        "id": str(i.id),
        "sku": i.sku,
        "color": i.color,
        "active": i.active,
        "values": i.values or {},
    }


def catalog_payload(c: Catalog, used_by: int = 0, include_items: bool = True) -> dict:
    out = {
        "id": str(c.id),
        "name": c.name,
        "template_id": c.template_id,
        "used_by": used_by,
        "card_slots": c.card_slots or {},
        "fields": [field_payload(f) for f in c.fields.all()],
    }
    if include_items:
        out["items"] = [item_payload(i) for i in c.items.all()]
    return out


# ── Used-by (bots with the skill pointed at this catalog) ─────────────────

def used_by_map(owner) -> dict:
    """catalog_id(str) -> count of the owner's bots configured to use it."""
    from apps.chatbots.models import Chatbot

    counts: dict = {}
    rows = (
        Chatbot.objects
        .filter(user=owner, enabled_tools__contains="suggest_from_catalog")
        .values_list("tool_config", flat=True)
    )
    for cfg in rows:
        cat_id = ((cfg or {}).get("suggest_from_catalog") or {}).get("catalog_id")
        if cat_id:
            counts[str(cat_id)] = counts.get(str(cat_id), 0) + 1
    return counts


# ── Seeding ───────────────────────────────────────────────────────────────

def seed_from_template(catalog: Catalog, template_id: str) -> None:
    """(Re)build the catalog's schema from a template. Items untouched."""
    tpl = TEMPLATES[template_id]
    catalog.template_id = template_id
    catalog.card_slots = dict(tpl["card_slots"])
    catalog.save(update_fields=["template_id", "card_slots", "updated_at"])
    catalog.fields.all().delete()
    CatalogField.objects.bulk_create([
        CatalogField(
            catalog=catalog,
            key=f["key"], name=f["name"], desc=f.get("desc", ""),
            type=f["type"], options=f.get("options", []),
            filterable=f.get("filterable", False),
            show_on_card=f.get("show_on_card", True),
            order=i,
        )
        for i, f in enumerate(tpl["fields"])
    ])


def unique_field_key(catalog: Catalog, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40] or "field"
    key, n = base, 2
    existing = set(catalog.fields.values_list("key", flat=True))
    while key in existing:
        key, n = f"{base}_{n}", n + 1
    return key


def generate_sku(catalog: Catalog) -> str:
    while True:
        sku = f"sku-{uuid.uuid4().hex[:8]}"
        if not catalog.items.filter(sku=sku).exists():
            return sku


# ── Validation ────────────────────────────────────────────────────────────

def clean_values(catalog: Catalog, values: dict) -> tuple[dict, str | None]:
    """Validate item `values` against the schema. Returns (cleaned, error)."""
    if not isinstance(values, dict):
        return {}, "values must be an object."
    fields = {f.key: f for f in catalog.fields.all()}
    cleaned = {}
    for key, v in values.items():
        f = fields.get(key)
        if f is None:
            continue  # silently drop values for deleted/unknown fields
        if v in (None, "", []):
            continue
        if f.type == CatalogField.TYPE_RANGE:
            if not isinstance(v, dict):
                return {}, f"{f.name}: range values need {{min, max}}."
            lo_s = str(v.get("min", "")).strip()
            hi_s = str(v.get("max", "")).strip()
            if not lo_s and not hi_s:
                continue  # both empty → no value
            # Parse numeric bounds AT WRITE TIME (brief: unparseable range
            # values must fail loudly here, never silently hide the item
            # from budget filtering later).
            lo_n = parse_bound(lo_s) if lo_s else None
            hi_n = parse_bound(hi_s) if hi_s else None
            bad = (lo_s and lo_n is None) or (hi_s and hi_n is None)
            if bad:
                offender = lo_s if (lo_s and lo_n is None) else hi_s
                return {}, (
                    f"{f.name}: can't read '{offender}' as an amount — use "
                    "formats like 45,00,000 · 40L · 1.2Cr · 500k. Leave both "
                    "min and max empty if the value is on request."
                )
            val = {"min": lo_s, "max": hi_s}
            if lo_n is not None:
                val["min_num"] = lo_n
            if hi_n is not None:
                val["max_num"] = hi_n
            cleaned[key] = val
        elif f.type == CatalogField.TYPE_CHOICE:
            if not isinstance(v, list):
                return {}, f"{f.name}: choice values must be a list."
            cleaned[key] = [str(x).strip() for x in v if str(x).strip()]
        else:
            if not isinstance(v, str):
                return {}, f"{f.name}: must be text."
            cleaned[key] = v.strip()
    return cleaned, None


def clean_card_slots(catalog: Catalog, slots: dict) -> tuple[dict, str | None]:
    """Only known slot ids, mapped to existing field keys (or None)."""
    if not isinstance(slots, dict):
        return {}, "card_slots must be an object."
    field_keys = set(catalog.fields.values_list("key", flat=True))
    cleaned = {}
    for slot_id in SLOT_IDS:
        v = slots.get(slot_id)
        cleaned[slot_id] = v if (v in field_keys) else None
    return cleaned, None
