# apps/catalog/test_reserved_keys.py
#
# Control-param collision guard: a catalog field keyed `item`, `reset`,
# `show_more`, `filters`, `exclude` or `exclude_*` would hijack the
# suggest_from_catalog tool's own arguments, and an option valued like the
# OOV sentinel would collide with the schema's escape hatch. These tests lock
# the guards at every layer: key generation, option sanitization, and the
# tool's own legacy defenses.

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.catalog.models import Catalog, CatalogField, CatalogItem
from apps.catalog.services import (
    RESERVED_FIELD_KEYS,
    RESERVED_FIELD_PREFIX,
    _OOV_NORM,
    sanitize_options,
    unique_field_key,
)
from apps.chatbots.tools.builtin import (
    CONTROL_PARAMS,
    OOV_SENTINEL,
    SuggestFromCatalogTool,
    _norm_token,
)


class ContractSyncTests(TestCase):
    """The catalog app's reserved names must always mirror the tool's actual
    parameter names — this is the drift lock the comments point at."""

    def test_reserved_keys_match_tool_contract(self):
        self.assertEqual(RESERVED_FIELD_KEYS, CONTROL_PARAMS)
        self.assertEqual(RESERVED_FIELD_PREFIX, "exclude_")

    def test_oov_norm_matches_sentinel(self):
        self.assertEqual(_OOV_NORM, _norm_token(OOV_SENTINEL))


class UniqueFieldKeyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="keys@example.com", password="x")
        cls.catalog = Catalog.objects.create(user=cls.owner, name="C")

    def test_reserved_names_are_prefixed(self):
        for name, expected in [("Item", "f_item"), ("Reset", "f_reset"),
                               ("Show More", "f_show_more"),
                               ("Filters", "f_filters"),
                               ("Exclude", "f_exclude"),
                               ("Exclude City", "f_exclude_city")]:
            self.assertEqual(unique_field_key(self.catalog, name), expected, name)

    def test_normal_names_untouched(self):
        self.assertEqual(unique_field_key(self.catalog, "City"), "city")
        self.assertEqual(unique_field_key(self.catalog, "Excluded Zones"),
                         "excluded_zones")   # prefix rule is exclude_, not exclude*

    def test_collision_suffix_still_works(self):
        CatalogField.objects.create(catalog=self.catalog, key="f_item",
                                    name="Item", type="text")
        self.assertEqual(unique_field_key(self.catalog, "Item"), "f_item_2")


class SanitizeOptionsTests(TestCase):
    def test_sentinel_and_dupes_dropped(self):
        self.assertEqual(
            sanitize_options(["Noida", "OTHER_NOT_LISTED", "other not listed",
                              "  Noida ", "NOIDA", "", "Gurgaon"]),
            ["Noida", "Gurgaon"],
        )


class LegacyFieldShadowTests(TestCase):
    """Catalogs created BEFORE the reservation guard may already carry a
    reserved key — the tool must treat it as a control param, never a field."""

    @classmethod
    def setUpTestData(cls):
        from apps.chatbots.models import Chatbot
        User = get_user_model()
        cls.owner = User.objects.create_user(email="legacy@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Legacy",
            card_slots={"title": "name", "subtitle": "item", "chip1": None},
        )
        # A pre-guard catalog with a field literally keyed `item`.
        for order, (key, name, ftype, options, filterable) in enumerate([
            ("name", "Name", "text", [], False),
            ("item", "Item Code", "choice", ["A1", "B2"], True),
            ("city", "City", "choice", ["Noida", "Gurgaon"], True),
        ]):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        CatalogItem.objects.create(
            catalog=cls.catalog, sku="x1", active=True,
            values={"name": "Alpha", "item": ["A1"], "city": ["Noida"]},
        )

    def test_schema_never_shadows_control_params(self):
        tool = SuggestFromCatalogTool(config={"catalog_id": str(self.catalog.id)})
        props = tool.openai_schema()["function"]["parameters"]["properties"]
        # `item` must be the control param (a plain nullable string, no enum),
        # not the legacy field's A1/B2 vocabulary.
        self.assertNotIn("enum", str(props["item"]))
        self.assertIn("city", props)                     # real fields intact

    def test_fold_never_routes_control_args_to_fields(self):
        from asgiref.sync import async_to_sync
        from apps.chatbots.tools.base import ToolContext
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 3,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget")
        # `item` here is a detail lookup, NOT a filter on the `item` field.
        result = async_to_sync(tool.execute)({"item": "Alpha"}, ctx)
        self.assertEqual(result.get("mode"), "detail")
        self.assertEqual(result["item"]["sku"], "x1")
