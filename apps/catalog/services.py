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
        "unit": f.unit or {},
    }


def clean_unit(raw):
    """Validate a range-field unit. Returns (unit_dict, error_string|None).

    Shape: {"symbol": "₹", "position": "prefix"|"suffix"} — empty/None → {}.
    """
    if not raw:
        return {}, None
    if not isinstance(raw, dict):
        return {}, "unit must be an object like {\"symbol\": \"₹\", \"position\": \"prefix\"}."
    symbol = str(raw.get("symbol") or "").strip()[:8]
    if not symbol:
        return {}, None
    position = raw.get("position", "prefix")
    if position not in ("prefix", "suffix"):
        return {}, "unit.position must be 'prefix' or 'suffix'."
    return {"symbol": symbol, "position": position}, None


def format_range_half(field, half) -> str:
    """One half of a range value, with the field's unit applied.

    Purely numeric values get digit grouping + the unit symbol
    ("18500" → "₹18,500"). Anything textual ("78 lakhs", "₹2Cr") is
    returned untouched — the owner already formatted it.
    """
    s = str(half if half is not None else "").strip()
    if not s:
        return s
    unit_cfg = getattr(field, "unit", None) or {}
    sym_cfg = str(unit_cfg.get("symbol") or "").strip()
    # Value already carries the symbol ("₹2Cr") → owner formatted it, leave it.
    if sym_cfg and sym_cfg.lower() in s.lower():
        return s
    try:
        n = float(s.replace(",", ""))
    except ValueError:
        # Not a pure number. Semi-numeric values like "6 cr" / "95 Lakh
        # Onwards" still deserve a PREFIX symbol ("₹6 cr"); suffix units
        # ("g", "sqft") only make sense on pure numbers, and values that
        # don't start with a digit ("Price on request") stay untouched.
        if sym_cfg and s[0].isdigit() and unit_cfg.get("position", "prefix") == "prefix":
            return f"{sym_cfg}{s}"
        return s
    # Indian digit grouping (1,00,000) — matches the frontend's en-IN locale.
    int_part = str(abs(int(n)))
    if len(int_part) > 3:
        head, tail = int_part[:-3], int_part[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        int_part = ",".join(groups + [tail])
    frac = "" if n == int(n) else f"{abs(n) % 1:.2f}"[1:]
    num = ("-" if n < 0 else "") + int_part + frac
    unit = getattr(field, "unit", None) or {}
    symbol = str(unit.get("symbol") or "").strip()
    if not symbol:
        return num
    if unit.get("position", "prefix") == "suffix":
        return f"{num} {symbol}"
    return f"{symbol}{num}"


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
            unit=f.get("unit", {}),
            order=i,
        )
        for i, f in enumerate(tpl["fields"])
    ])


# Control parameters of the suggest_from_catalog tool schema (see
# apps/chatbots/tools/builtin.py). A catalog field keyed like one of these —
# or with the exclude_ prefix, or an option equal to the OOV sentinel — would
# collide with tool arguments and misroute filters. Field keys are
# auto-prefixed at creation; sentinel-shaped options are dropped at write
# time. Kept in sync with the tool by test_reserved_keys.py.
RESERVED_FIELD_KEYS = frozenset({"item", "reset", "show_more", "filters", "exclude"})
RESERVED_FIELD_PREFIX = "exclude_"
_OOV_NORM = "othernotlisted"    # normalized OOV_SENTINEL from the tool schema


def sanitize_options(options) -> list:
    """Clean a choice-field options list: trimmed, deduped (case/punct
    insensitive), and never containing the tool's OOV sentinel."""
    out, seen = [], set()
    for o in options or []:
        s = str(o).strip()
        n = re.sub(r"[^a-z0-9]+", "", s.lower())
        if not s or not n or n == _OOV_NORM or n in seen:
            continue
        seen.add(n)
        out.append(s)
    return out


def unique_field_key(catalog: Catalog, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40] or "field"
    # Reserved tool-argument names can never become field keys — a field
    # keyed `item` or `exclude_city` would hijack the tool's own parameters.
    if base in RESERVED_FIELD_KEYS or base.startswith(RESERVED_FIELD_PREFIX):
        base = f"f_{base}"[:40]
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
