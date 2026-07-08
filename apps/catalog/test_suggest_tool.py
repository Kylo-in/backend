# apps/catalog/test_suggest_tool.py
#
# Chat-time filtering for the suggest_from_catalog tool: numeric range
# constraints ("under 40 lakhs"), normalized choice matching, narrowing-
# question logic, and the widget card payload on ctx.catalog_request.

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.catalog.models import Catalog, CatalogField, CatalogItem
from apps.chatbots.models import Chatbot
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import SuggestFromCatalogTool


class SuggestFromCatalogToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(
            username="owner@example.com", email="owner@example.com", password="x"
        )
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")

        cls.catalog = Catalog.objects.create(
            user=cls.owner,
            name="Projects",
            card_slots={
                "image": "image", "title": "name", "subtitle": "locality",
                "price": "price", "chip1": "bhk", "chip2": None,
                "chip3": None, "link": "page",
            },
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("locality", "Locality", "text", [], True),
            ("price", "Price", "range", [], True),
            ("bhk", "BHK", "choice", ["2 BHK", "3 BHK", "4 BHK"], True),
            ("image", "Image", "image", [], False),
            ("page", "Page", "link", [], False),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )

        def item(sku, name, locality, lo, hi, bhk, active=True):
            return CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=active,
                values={
                    "name": name, "locality": locality,
                    "price": {"min": lo, "max": hi}, "bhk": bhk,
                    "page": "https://example.com/" + sku,
                },
            )

        item("p1", "Green Acres", "Whitefield", "35 L", "48 L", ["2 BHK"])
        item("p2", "Sky Towers", "Whitefield", "55 L", "80 L", ["2 BHK", "3 BHK"])
        item("p3", "Lake View", "HSR", "1.1 cr", "1.6 cr", ["3 BHK", "4 BHK"])
        item("p4", "Hidden Gem", "HSR", "30 L", "40 L", ["2 BHK"], active=False)

    def run_tool(self, filters=None, channel="widget", max_cards=3):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": max_cards,
        })
        ctx = ToolContext(chatbot=self.bot, channel=channel)
        result = async_to_sync(tool.execute)({"filters": filters or {}}, ctx)
        return result, ctx

    def test_numeric_under_constraint(self):
        result, _ = self.run_tool({"price": "under 50 lakhs"})
        self.assertEqual(result["total_matches"], 1)  # p1 only; p4 inactive
        self.assertEqual(result["items"][0]["sku"], "p1")

    def test_numeric_between_constraint(self):
        result, _ = self.run_tool({"price": "between 50L and 1 cr"})
        self.assertEqual([i["sku"] for i in result["items"]], ["p2"])

    def test_unparseable_numeric_is_ignored_not_excluding(self):
        result, _ = self.run_tool({"price": "something affordable"})
        self.assertEqual(result["total_matches"], 3)
        self.assertIn("price", result["ignored_filters"])

    def test_choice_normalization(self):
        result, _ = self.run_tool({"bhk": "3bhk"})
        self.assertEqual(
            sorted(i["sku"] for i in result["items"]), ["p2", "p3"]
        )

    def test_narrowing_midband_shows_cards_and_question(self):
        # Mid-sized sets (≤ 3×max_cards): top cards AND the narrowing
        # question ship in ONE turn — chips come from the LIVE matched set.
        result, ctx = self.run_tool(max_cards=1)
        self.assertEqual(result["total_matches"], 3)
        self.assertEqual(len(result["items"]), 1)       # top card shown
        self.assertEqual(result["ask_next"]["key"], "locality")
        self.assertIsNotNone(ctx.catalog_request)
        self.assertTrue(ctx.catalog_request.get("items"))
        # Live options: only localities present in the matched items.
        self.assertEqual(
            sorted(ctx.catalog_request.get("quick_replies") or []),
            ["HSR", "Whitefield"],
        )

    def test_narrowing_bigset_asks_before_cards(self):
        # Huge sets (> 3×max_cards): narrow first, no cards yet.
        for i in range(5):
            CatalogItem.objects.create(
                catalog=self.catalog, sku=f"x{i}",
                values={"name": f"Extra {i}", "locality": "HSR",
                        "price": {"min": "50 L", "max": "60 L"},
                        "bhk": ["2 BHK"]},
            )
        result, ctx = self.run_tool(max_cards=1)
        self.assertEqual(result["total_matches"], 8)
        self.assertEqual(result["items"], [])           # no cards yet
        self.assertEqual(result["ask_next"]["key"], "locality")
        # Chips still offered so the visitor can tap an answer.
        self.assertEqual(
            sorted(ctx.catalog_request.get("quick_replies") or []),
            ["HSR", "Whitefield"],
        )

    def test_wrong_filter_key_amount_rescued_to_price(self):
        # Models invent keys like "budget" — an amount-shaped value must be
        # routed to the range field instead of silently dropped.
        result, _ = self.run_tool({"budget": "under 50 lakhs"})
        self.assertEqual(result["total_matches"], 1)
        self.assertEqual(result["items"][0]["sku"], "p1")
        self.assertNotIn("unknown_filter_keys", result)

    def test_widget_cards_recorded_on_ctx(self):
        result, ctx = self.run_tool({"locality": "whitefield", "bhk": "2 BHK"})
        self.assertTrue(result["cards_rendered"])
        self.assertIsNotNone(ctx.catalog_request)
        card = ctx.catalog_request["items"][0]
        self.assertEqual(card["title"], "Green Acres")
        self.assertEqual(card["subtitle"], "Whitefield")
        self.assertEqual(card["price"], "35 L – 48 L")
        self.assertEqual(card["chips"], ["2 BHK"])
        self.assertEqual(card["link"], "https://example.com/p1")

    def test_conversational_channel_gets_no_cards_request(self):
        _, ctx = self.run_tool({"bhk": "2 BHK"}, channel="whatsapp")
        self.assertIsNone(ctx.catalog_request)

    def test_no_match_guides_honestly(self):
        result, _ = self.run_tool({"price": "under 10 lakhs"})
        self.assertFalse(result["found"])
        self.assertEqual(result["items"], [])
