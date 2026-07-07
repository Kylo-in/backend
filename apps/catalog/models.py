# apps/catalog/models.py
#
# Workspace-level Catalogs — items the agents can suggest in chat via the
# suggest_from_catalog skill. Schema-driven: a Catalog owns CatalogFields
# (name + one of five types + two toggles) and CatalogItems whose `values`
# are keyed by field key. `card_slots` maps the fixed card anatomy
# (image/title/subtitle/price/chip1-3/link) to field keys.
#
# Ownership: catalogs belong to the ACCOUNT OWNER (like CrmConnection) — a
# business has one set of product lines, many agents.

import uuid

from django.conf import settings
from django.db import models


class Catalog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="catalogs",
        help_text="Account owner this catalog belongs to.",
    )
    name = models.CharField(max_length=120)
    # Which template seeded this catalog. Presentation hints only after
    # creation (labels, preview copy) — the schema lives in CatalogField.
    template_id = models.CharField(max_length=30, default="custom", db_index=True)
    # Slot -> field key (or None). Fixed anatomy; see templates.CARD slots.
    card_slots = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "catalogs"
        ordering = ["created_at"]
        indexes = [models.Index(fields=["user", "created_at"])]

    def __str__(self):
        return f"Catalog {self.name} ({self.user_id})"


class CatalogField(models.Model):
    TYPE_TEXT = "text"
    TYPE_RANGE = "range"
    TYPE_CHOICE = "choice"
    TYPE_IMAGE = "image"
    TYPE_LINK = "link"
    TYPES = [
        (TYPE_TEXT, "Text"),
        (TYPE_RANGE, "Range"),
        (TYPE_CHOICE, "Choice"),
        (TYPE_IMAGE, "Image"),
        (TYPE_LINK, "Link"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    catalog = models.ForeignKey(Catalog, on_delete=models.CASCADE, related_name="fields")
    # Stable slug the item `values` and `card_slots` reference. The frontend
    # treats this as the field id — never rename in place.
    key = models.SlugField(max_length=60)
    name = models.CharField(max_length=80)
    desc = models.CharField(max_length=200, blank=True, default="")
    type = models.CharField(max_length=10, choices=TYPES, default=TYPE_TEXT)
    # For choice fields: the allowed chip values. Empty list = free-form
    # (options grow via import).
    options = models.JSONField(default=list, blank=True)
    # Drives the skill's qualifying questions.
    filterable = models.BooleanField(default=False)
    # Eligible for a card slot.
    show_on_card = models.BooleanField(default=True)
    # Display unit for RANGE fields: {"symbol": "₹", "position": "prefix"} or
    # {"symbol": "g", "position": "suffix"}. Applied at display time to purely
    # numeric values ("18500" → "₹18,500"); textual values ("78 lakhs") are
    # never touched. Empty dict = no unit.
    unit = models.JSONField(default=dict, blank=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "catalog_fields"
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["catalog", "key"], name="uniq_field_key_per_catalog"),
        ]

    def __str__(self):
        return f"{self.catalog_id}:{self.key} ({self.type})"


class CatalogItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    catalog = models.ForeignKey(Catalog, on_delete=models.CASCADE, related_name="items")
    # Upsert identity for CSV re-imports. Auto-generated when absent.
    sku = models.CharField(max_length=80)
    # Field key -> value. Shapes by field type:
    #   text/image/link -> str · range -> {"min": str, "max": str} ·
    #   choice -> [str, ...]
    values = models.JSONField(default=dict, blank=True)
    # Hidden items stay in the catalog but are never suggested.
    active = models.BooleanField(default=True, db_index=True)
    # Placeholder card tint while items have no image URL.
    color = models.CharField(max_length=9, blank=True, default="#6366F1")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "catalog_items"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["catalog", "sku"], name="uniq_sku_per_catalog"),
        ]
        indexes = [models.Index(fields=["catalog", "active"])]

    def __str__(self):
        return f"Item {self.sku} in {self.catalog_id}"
