# apps/catalog/test_suggest_tool.py
#
# Chat-time filtering for the suggest_from_catalog tool: numeric range
# constraints ("under 40 lakhs"), normalized choice matching, narrowing-
# question logic, and the widget card payload on ctx.catalog_request.

import uuid

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.catalog.models import Catalog, CatalogField, CatalogItem
from apps.chatbots.models import Chatbot, Conversation
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import (
    OOV_SENTINEL,
    SuggestFromCatalogTool,
    _affirmed_choice_values,
    _negated_choice_values,
)


class SuggestFromCatalogToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(
            email="owner@example.com", password="x"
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

    def run_with_conv(self, filters, conv, msg="", max_cards=3, **extra_args):
        """Run the tool bound to a conversation so filters persist across turns."""
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": max_cards,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          conversation=conv, user_message=msg)
        return async_to_sync(tool.execute)({"filters": filters, **extra_args}, ctx)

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
        # Live options: only localities present in the matched items, plus
        # the "Show N more" chip (more matches exist than card slots).
        self.assertEqual(
            sorted(ctx.catalog_request.get("quick_replies") or []),
            ["HSR", "Show 2 more", "Whitefield"],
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

    def test_no_match_returns_badged_near_misses(self):
        # Nothing fits the exact budget, but the tool offers the closest items
        # badged honestly ("above your price") rather than a dead end.
        result, _ = self.run_tool({"price": "under 10 lakhs"})
        self.assertFalse(result["found"])            # no exact match
        self.assertTrue(result.get("near_misses"))   # closest options offered
        self.assertTrue(result["items"])
        self.assertTrue(all("badge" in i for i in result["items"]))

    # ── Regression: multi-value choice stored as ONE combined string ──────────
    # Real catalogs store "2 BHK | 3 BHK | 4 BHK" as a single string (feed
    # import, or a text field retyped to choice without a re-import). A "3 BHK"
    # search must still find it — the bug that showed 1 of 18 Noida 3 BHKs.

    def test_choice_matches_pipe_joined_string_value(self):
        CatalogItem.objects.create(
            catalog=self.catalog, sku="combo",
            values={"name": "Combo Towers", "locality": "HSR",
                    "price": {"min": "60 L", "max": "90 L"},
                    "bhk": "2 BHK | 3 BHK | 4 BHK"},   # stored as a STRING
        )
        result, _ = self.run_tool({"bhk": "3 BHK"})
        self.assertIn("combo", {i["sku"] for i in result["items"]})

    def test_choice_matches_slash_joined_string_value(self):
        CatalogItem.objects.create(
            catalog=self.catalog, sku="combo2",
            values={"name": "Slash Villas", "locality": "HSR",
                    "price": {"min": "60 L", "max": "90 L"},
                    "bhk": "2 BHK / 3 BHK"},
        )
        result, _ = self.run_tool({"bhk": "3 BHK"})
        self.assertIn("combo2", {i["sku"] for i in result["items"]})

    def test_pipe_string_value_still_respects_options(self):
        # A part that is NOT a configured option must not suddenly match.
        CatalogItem.objects.create(
            catalog=self.catalog, sku="combo3",
            values={"name": "Odd Sizes", "locality": "HSR",
                    "price": {"min": "60 L", "max": "90 L"},
                    "bhk": "2 BHK | 3 BHK"},
        )
        result, _ = self.run_tool({"bhk": "5 BHK"})   # 5 BHK isn't an option
        self.assertNotIn("combo3", {i["sku"] for i in result["items"]})

    # ── Regression: never ask/filter on a field that can't filter ─────────────

    def test_qualifying_only_lists_filterable_covered_fields(self):
        result, _ = self.run_tool({})
        keys = {q["key"] for q in result["qualifying_fields"]}
        self.assertEqual(keys, {"locality", "price", "bhk"})
        self.assertNotIn("name", keys)   # name is not filterable

    def test_disabled_field_filter_reported_not_applied(self):
        # Owner turned "agent can filter" OFF for a field → a constraint on it
        # must be reported as disabled and must NOT narrow the results.
        CatalogField.objects.create(
            catalog=self.catalog, key="segment", name="Segment", type="choice",
            options=["Premium", "Value"], filterable=False, order=9,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "segment": ["Premium"]}
            it.save()
        result, _ = self.run_tool({"segment": "Value"})   # none are "Value"
        self.assertIn("segment", result.get("disabled_filters", []))
        self.assertEqual(result["total_matches"], 3)      # not narrowed at all

    # ── Regression: category named in the message auto-applies ────────────────

    def test_named_category_in_message_auto_filters(self):
        CatalogField.objects.create(
            catalog=self.catalog, key="ptype", name="Property Type", type="choice",
            options=["Apartment", "Plot"], filterable=True, order=9,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "ptype": ["Apartment"]}
            it.save()
        CatalogItem.objects.create(
            catalog=self.catalog, sku="plot1",
            values={"name": "Corner Plot", "locality": "HSR", "ptype": ["Plot"]},
        )
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 5,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          user_message="I'm looking for plots")
        result = async_to_sync(tool.execute)({"filters": {}}, ctx)
        self.assertEqual([i["sku"] for i in result["items"]], ["plot1"])

    # ── Regression: a missing value on a filtered field excludes the item ─────
    # Documents the exclusion that hid most listings when City was sparse —
    # so any future "fallback to locality" change is a conscious, tested choice.

    def test_missing_value_on_filtered_field_excludes_item(self):
        CatalogItem.objects.create(
            catalog=self.catalog, sku="nobhk",
            values={"name": "No BHK", "locality": "Whitefield",
                    "price": {"min": "40 L", "max": "50 L"}},   # no bhk
        )
        result, _ = self.run_tool({"bhk": "2 BHK"})
        self.assertNotIn("nobhk", {i["sku"] for i in result["items"]})

    # ── Regression: conversation memory across narrowing turns ────────────────
    # "3 BHK in Noida" → "Apartment" must stay in Noida. A small model that
    # re-sends only the new answer used to drop the earlier constraints.

    def test_conversation_memory_carries_prior_filters(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"locality": "whitefield"}, conv)     # turn 1
        r2 = self.run_with_conv({"bhk": "3 BHK"}, conv)          # turn 2: new value only
        # locality=whitefield is remembered, so only the Whitefield 3 BHK (p2),
        # NOT p3 (HSR) which a memoryless {bhk:3 BHK} would also return.
        self.assertEqual([i["sku"] for i in r2["items"]], ["p2"])

    def test_conversation_memory_category_pivot_resets(self):
        CatalogField.objects.create(
            catalog=self.catalog, key="ptype", name="Property Type", type="choice",
            options=["Apartment", "Plot"], filterable=True, order=9,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "ptype": ["Apartment"]}
            it.save()
        CatalogItem.objects.create(
            catalog=self.catalog, sku="plot1",
            values={"name": "Corner Plot", "locality": "HSR", "ptype": ["Plot"]},
        )
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"ptype": "Apartment", "locality": "whitefield"}, conv)
        r2 = self.run_with_conv({"ptype": "Plot"}, conv)   # category pivot
        skus = {i["sku"] for i in r2["items"]}
        self.assertIn("plot1", skus)      # plot returned — stale locality dropped
        self.assertNotIn("p1", skus)      # apartments gone

    def test_conversation_memory_drops_stale_category_on_zero(self):
        # Plots search, then "3 BHK": the remembered property_type=Plot would
        # zero the result (plots have no BHK). Memory must drop the stale Plot
        # and keep the locality, NOT return "no matching 3 BHK".
        CatalogField.objects.create(
            catalog=self.catalog, key="ptype", name="Property Type", type="choice",
            options=["Apartment", "Plot"], filterable=True, order=9,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "ptype": ["Apartment"]}
            it.save()
        CatalogItem.objects.create(
            catalog=self.catalog, sku="plotHSR",
            values={"name": "HSR Plot", "locality": "HSR", "ptype": ["Plot"]},
        )
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"ptype": "Plot", "locality": "hsr"}, conv)  # turn 1: plots
        r2 = self.run_with_conv({"bhk": "3 BHK"}, conv)                 # turn 2: 3 BHK
        # stale Plot dropped, locality kept → the HSR 3 BHK apartment (p3)
        self.assertEqual({i["sku"] for i in r2["items"]}, {"p3"})

    def test_city_misrouted_into_locality_reroutes_to_city_field(self):
        # gpt-4o-mini habitually sends the CITY as {'locality': 'Noida'}.
        # With locality filterable that used to REALLY apply (21 matches → 1).
        # A value exactly matching another choice field's option (City) must
        # re-route there instead of fuzzy-narrowing the wrong field.
        CatalogField.objects.create(
            catalog=self.catalog, key="city", name="City", type="choice",
            options=["Bangalore", "Noida"], filterable=True, order=8,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "city": ["Bangalore"]}
            it.save()
        # 'Bangalore' passed under locality (a text field: no locality
        # contains it, so unfixed this returns 0) → must apply as city=all 3.
        result, _ = self.run_tool({"locality": "Bangalore"})
        self.assertEqual(result["total_matches"], 3)
        # A REAL locality value must stay on locality, not get re-routed.
        result2, _ = self.run_tool({"locality": "Whitefield"})
        self.assertEqual(result2["total_matches"], 2)   # p1 + p2

    def test_category_value_matching_a_title_is_not_a_detail_request(self):
        # {'property_type': 'plots'} + an item titled '... Plots ...' used to
        # trip the title-match heuristic into DETAIL mode and return that one
        # item (a Mumbai plot for a Noida search). A value matching a choice
        # option is a filter, never an item name.
        CatalogField.objects.create(
            catalog=self.catalog, key="ptype", name="Property Type", type="choice",
            options=["Apartment", "Plot"], filterable=True, order=9,
        )
        CatalogField.objects.create(
            catalog=self.catalog, key="city", name="City", type="choice",
            options=["Noida", "Mumbai"], filterable=True, order=10,
        )
        CatalogItem.objects.create(
            catalog=self.catalog, sku="mum1",
            values={"name": "Birla Mrida Plots Boisar", "locality": "Boisar",
                    "ptype": ["Plot"], "city": ["Mumbai"]},
        )
        CatalogItem.objects.create(
            catalog=self.catalog, sku="noi1",
            values={"name": "Green Plot Noida", "locality": "Sector 150",
                    "ptype": ["Plot"], "city": ["Noida"]},
        )
        result, _ = self.run_tool({"ptype": "plots", "city": "Noida"})
        # Filtered search, NOT detail mode: only the Noida plot.
        self.assertEqual([i["sku"] for i in result["items"]], ["noi1"])
        # A real item name as a filter value still enters detail mode.
        result2, _ = self.run_tool({"locality": "Birla Mrida Plots Boisar"})
        self.assertEqual(result2.get("mode"), "detail")
        self.assertEqual(result2["item"]["sku"], "mum1")

    def test_developer_value_matching_title_prefix_filters_not_details(self):
        # {'developer': 'Eldeco'} + item 'Eldeco Live By The Greens': the
        # developer value exists only as ITEM VALUES (no schema options), and
        # 'Eldeco' substring-matches the title — used to detail-mode ONE
        # project instead of filtering all Eldeco ones.
        CatalogField.objects.create(
            catalog=self.catalog, key="developer", name="Developer", type="text",
            options=[], filterable=True, order=11,
        )
        CatalogItem.objects.create(
            catalog=self.catalog, sku="e1",
            values={"name": "Eldeco Live By The Greens", "locality": "Sector 150",
                    "developer": "Eldeco", "bhk": ["3 BHK"]},
        )
        CatalogItem.objects.create(
            catalog=self.catalog, sku="e2",
            values={"name": "Eldeco Echoes Of Eden", "locality": "Sector 22D",
                    "developer": "Eldeco", "bhk": ["3 BHK"]},
        )
        result, _ = self.run_tool({"developer": "Eldeco"})
        self.assertNotEqual(result.get("mode"), "detail")
        self.assertEqual({i["sku"] for i in result["items"]}, {"e1", "e2"})
        # A full project NAME still gets details.
        result2, _ = self.run_tool({"developer": "Eldeco Live By The Greens"})
        self.assertEqual(result2.get("mode"), "detail")
        self.assertEqual(result2["item"]["sku"], "e1")

    def test_word_inside_title_word_is_not_a_detail_request(self):
        # 'residential' is a substring of 'Elan The pRESIDENTIAL' once spaces
        # are stripped — the title heuristic must respect word boundaries and
        # NOT enter detail mode for {'property_type': 'residential'}.
        CatalogItem.objects.create(
            catalog=self.catalog, sku="elan1",
            values={"name": "Elan The Presidential", "locality": "Sector 106",
                    "bhk": ["3 BHK"]},
        )
        result, _ = self.run_tool({"property_type": "residential"})
        self.assertNotEqual(result.get("mode"), "detail")
        # Partial multi-word name match still reaches details.
        result2, _ = self.run_tool({"locality": "The Presidential"})
        self.assertEqual(result2.get("mode"), "detail")
        self.assertEqual(result2["item"]["sku"], "elan1")

    def test_single_word_place_in_title_is_not_a_detail_request(self):
        # 'any plots in Gurgaon' → {'locality': 'Gurgaon'}: one word shared
        # with the title 'Emaar Gurgaon Greens' must NOT open that item's
        # details — it's a place, not an item name.
        CatalogItem.objects.create(
            catalog=self.catalog, sku="emaar1",
            values={"name": "Emaar Gurgaon Greens", "locality": "Sector 102",
                    "bhk": ["3 BHK"]},
        )
        result, _ = self.run_tool({"locality": "Gurgaon"})
        self.assertNotEqual(result.get("mode"), "detail")
        # The full name (or a 2+ word chunk) still reaches details.
        result2, _ = self.run_tool({"locality": "Gurgaon Greens"})
        self.assertEqual(result2.get("mode"), "detail")
        self.assertEqual(result2["item"]["sku"], "emaar1")

    # ── reset & exclude (broadening escapes sticky memory) ───────────────

    def test_reset_drops_remembered_filters(self):
        # "show me all projects" after a narrow search: reset=True must stop
        # remembered constraints re-applying (the "stuck on ATS" trap).
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"locality": "whitefield", "bhk": "2 BHK"}, conv)
        r2 = self.run_with_conv({}, conv, reset=True)
        self.assertEqual(r2["total_matches"], 3)          # whole catalog again

    def test_exclude_removes_matching_items(self):
        # "apart from Whitefield" → only the HSR item remains.
        conv = Conversation.objects.create(chatbot=self.bot)
        r = self.run_with_conv({}, conv, exclude={"locality": "Whitefield"})
        self.assertEqual({i["sku"] for i in r["items"]}, {"p3"})

    def test_exclude_cancels_contradicting_remembered_filter(self):
        # Turn 1 remembers locality=whitefield; turn 2 "apart from Whitefield"
        # must drop that remembered filter AND exclude — not zero out.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"locality": "whitefield"}, conv)
        r2 = self.run_with_conv({}, conv, exclude={"locality": "Whitefield"})
        self.assertEqual({i["sku"] for i in r2["items"]}, {"p3"})
        self.assertIn("EXCLUDE", r2["guidance"])

    def _city_ptype_setup(self):
        """Live-bug fixture: City + Property Type fields, three Noida
        apartments (p1–p3) and one Mumbai plot; the Noida plot's locality
        contains 'Noida' (like 'Noida-Expressway' in production)."""
        CatalogField.objects.create(
            catalog=self.catalog, key="ptype", name="Property Type",
            type="choice", options=["Apartment", "Plot"], filterable=True,
            order=9,
        )
        CatalogField.objects.create(
            catalog=self.catalog, key="city", name="City", type="choice",
            options=["Noida", "Mumbai"], filterable=True, order=10,
        )
        for sku in ("p1", "p2", "p3"):
            it = CatalogItem.objects.get(catalog=self.catalog, sku=sku)
            it.values = {**it.values, "city": ["Noida"], "ptype": ["Apartment"]}
            it.save()
        CatalogItem.objects.create(
            catalog=self.catalog, sku="noi1",
            values={"name": "ATS Province D Olympia",
                    "locality": "Noida Expressway",
                    "ptype": ["Plot"], "city": ["Noida"]},
        )
        CatalogItem.objects.create(
            catalog=self.catalog, sku="mum1",
            values={"name": "Birla Mrida Plots Boisar", "locality": "Boisar",
                    "ptype": ["Plot"], "city": ["Mumbai"]},
        )

    def test_outside_city_exclusion_reroutes_to_city_field(self):
        # Live bug: remembered {ptype: Plot, city: Noida}; "any options
        # outside of Noida … in plots" arrives as filters={'type': 'plot'},
        # exclude={'locality': 'Noida'}. The exclusion must re-route to City
        # (Noida is a City option) and cancel the remembered city=Noida —
        # NOT exclude locality~'noida' while city=Noida keeps every "outside
        # Noida" result inside Noida.
        self._city_ptype_setup()
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"ptype": "plot", "city": "Noida"}, conv)  # noi1
        r2 = self.run_with_conv({"type": "plot"}, conv,
                                exclude={"locality": "Noida"})
        self.assertEqual({i["sku"] for i in r2["items"]}, {"mum1"})

    def test_this_turn_rescued_category_survives_memory_guard(self):
        # Remembered city=Noida; visitor pivots to plots via alias key
        # 'type'. No Noida plots match → the memory guard must drop the
        # remembered CITY, never the category the visitor JUST asked for
        # (silently substituting apartments for plots is forbidden).
        self._city_ptype_setup()
        CatalogItem.objects.get(catalog=self.catalog, sku="noi1").delete()
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"city": "Noida"}, conv)          # p1–p3
        r2 = self.run_with_conv({"type": "plot"}, conv)
        self.assertEqual({i["sku"] for i in r2["items"]}, {"mum1"})

    def test_city_suffixed_locality_keeps_the_locality_constraint(self):
        # Live bug: "anything in sec 129" → {'locality': 'Sector 129, Noida'}.
        # The whole value re-routed to City and (choice = ANY-of) matched
        # every Noida item — the sector constraint evaporated and the same
        # plot was "found in Sector 129", "Sector 20", anywhere. The Noida
        # part must go to City; 'Sector 129' must STAY a locality filter.
        self._city_ptype_setup()
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"ptype": "plot", "city": "Noida"}, conv)  # noi1
        r2 = self.run_with_conv(
            {"locality": "Sector 129, Noida", "type": "plot"}, conv)
        # noi1 is on 'Noida Expressway', NOT Sector 129 → no false match.
        self.assertNotIn("noi1", {i["sku"] for i in r2.get("items") or []})
        self.assertFalse(r2["found"])

    def test_bare_number_under_location_key_is_not_a_budget(self):
        # Live bug: "anything in sec 20" → {'sector': '20'} was amount-
        # rescued onto the price field. A bare number under a non-money key
        # must be reported as an unapplied unknown key instead.
        result, _ = self.run_tool({"sector": "20"})
        self.assertIn("sector", result.get("unknown_filter_keys") or [])
        # Real budget keys still get the amount rescue.
        result2, _ = self.run_tool({"budget": "under 50 lakhs"})
        self.assertEqual(result2["total_matches"], 1)

    def test_budget_on_disabled_price_field_gets_honest_script(self):
        # Live bug: prices are "on request" (price filter disabled); the
        # visitor gives "1cr" and the model replies "fits your budget" for an
        # item with no listed price. The guidance must carry the explicit
        # budget script (cannot match budget / team shares pricing) and the
        # budget must never silently apply.
        f = CatalogField.objects.get(catalog=self.catalog, key="price")
        f.filterable = False
        f.save()
        result, _ = self.run_tool({"budget": "1cr"})
        self.assertIn("price", result.get("disabled_filters") or [])
        g = result["guidance"]
        self.assertIn("cannot match", g)
        self.assertIn("capture_lead", g)
        self.assertEqual(result["total_matches"], 3)   # unfiltered by price

    def test_wildcard_value_clears_filter_instead_of_matching_nothing(self):
        # Live bug: "any apartments?" → {'bhk': 'any'} applied literally →
        # 0 matches → "no apartments exist in Noida" lie. A wildcard clears
        # the filter (including a remembered value).
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"bhk": "3 BHK"}, conv)
        r2 = self.run_with_conv({"bhk": "any"}, conv)
        self.assertEqual(r2["total_matches"], 3)          # bhk constraint gone
        # And the field is never offered as a narrowing question again.
        r3 = self.run_with_conv({}, conv, max_cards=1)
        ask = r3.get("ask_next") or {}
        self.assertNotEqual(ask.get("key"), "bhk")

    def test_same_narrow_question_never_asked_twice_for_same_filters(self):
        # Live bug: 32 matches → "which developer?" → visitor says "all" →
        # model re-sends the same filters → same question again, forever.
        # Second identical call must show results (paginated) instead.
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_with_conv({}, conv, max_cards=1)
        self.assertTrue(r1.get("ask_next"))               # asked once
        r2 = self.run_with_conv({}, conv, max_cards=1)
        self.assertFalse(r2.get("ask_next"))              # never twice
        self.assertTrue(r2["items"])                      # cards instead

    def test_guidance_recaps_active_filters_after_reset(self):
        # Live bug: reset dropped city=Noida but the model still said "238
        # options in Noida". Guidance must state there are NO active filters.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"locality": "whitefield"}, conv)
        r2 = self.run_with_conv({}, conv, reset=True)
        self.assertIn("NONE — this is the ENTIRE catalog", r2["guidance"])
        r3 = self.run_with_conv({"bhk": "2 BHK"}, conv)
        self.assertIn("ACTIVE FILTERS", r3["guidance"])
        self.assertIn("BHK", r3["guidance"])

    # ── Pagination ("any others?" returns the NEXT batch) ────────────────

    def test_same_filters_second_call_returns_next_batch(self):
        # "3 BHK" matches p2+p3 but max_cards=1 shows only one. Repeating the
        # SAME filters (visitor: "any others?") must return the OTHER item,
        # not the same card again ("Here are 6 more options" with no cards).
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)
        r2 = self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)
        first = {i["sku"] for i in r1["items"]}
        second = {i["sku"] for i in r2["items"]}
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first, second)
        self.assertEqual(first | second, {"p2", "p3"})

    def test_pagination_exhausted_says_so_and_restarts(self):
        # After every match has been shown, the next same-filter call must
        # say these are ALL the options (guidance) instead of pretending
        # more exist — and restarts the carousel from the top.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)   # batch 1
        self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)   # batch 2 (all shown)
        r3 = self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)
        self.assertIn("EVERY match", r3["guidance"])
        self.assertEqual(len(r3["items"]), 1)                     # restarted, not empty

    def test_case_drift_in_filter_value_does_not_reset_pagination(self):
        # Turn 1 sends developer='Ats', turn 2 'ATS' — same constraint, so the
        # visitor must NOT be shown the same batch again as if filters changed.
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_with_conv({"bhk": "3 bhk"}, conv, max_cards=1)
        r2 = self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)
        self.assertNotEqual({i["sku"] for i in r1["items"]},
                            {i["sku"] for i in r2["items"]})

    def test_changed_filters_reset_pagination(self):
        # A new filter set starts a fresh cycle — the first page of the new
        # results must include items even if they were "seen" under the old
        # filters.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=3)   # shows p2+p3
        r2 = self.run_with_conv({"bhk": "2 BHK"}, conv, max_cards=3)
        skus = {i["sku"] for i in r2["items"]}
        self.assertIn("p1", skus)

    def test_show_more_chip_when_matches_exceed_cards(self):
        # More matches than card slots → a tappable "Show more" chip must be
        # offered so the visitor doesn't have to type "any others?".
        conv = Conversation.objects.create(chatbot=self.bot)
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 1,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget", conversation=conv)
        async_to_sync(tool.execute)({"filters": {"bhk": "3 BHK"}}, ctx)
        self.assertIn("Show 1 more", ctx.catalog_request.get("quick_replies") or [])
        # Last batch (everything now shown) → NO "Show N more" chip.
        ctx2 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv)
        async_to_sync(tool.execute)({"filters": {"bhk": "3 BHK"}}, ctx2)
        self.assertFalse([q for q in ctx2.catalog_request.get("quick_replies") or []
                          if q.lower().startswith("show")])

    def test_guidance_flags_remaining_matches_for_more(self):
        # When more matches exist beyond the shown cards, guidance must tell
        # the model to CALL AGAIN for more — the "any others?" hallucination
        # guard.
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_with_conv({"bhk": "3 BHK"}, conv, max_cards=1)
        self.assertIn("call this tool again with the SAME filters",
                      r1["guidance"].replace("\n", " "))


class DynamicSchemaTests(TestCase):
    """Per-catalog strict schema: enum-constrained named parameters replace
    the free-form filters dict (openai_schema), and the structured args fold
    back into the legacy pipeline (execute)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="dyn@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": "price", "chip1": "ptype", "chip2": None,
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Gurgaon"], True),
            ("ptype", "Property Type", "choice", ["Plot", "Apartment"], True),
            ("locality", "Locality", "text", [], True),
            ("price", "Price", "range", [], True),
            ("floor", "Floor", "choice", ["High"], True),   # no item coverage
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )

        def item(sku, name, city, ptype, lo, hi):
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": city, "ptype": ptype,
                        "locality": f"Sector {sku}", "price": {"min": lo, "max": hi}},
            )

        item("s1", "Alpha", ["Noida"], ["Plot"], "30 L", "40 L")
        item("s2", "Beta", ["Gurgaon"], ["Plot"], "50 L", "60 L")
        item("s3", "Gamma", ["Lucknow"], ["Apartment"], "70 L", "90 L")  # observed-only city
        item("s4", "Delta", ["Gurgaon"], ["Apartment"], "45 L", "55 L")

    def make_tool(self, **cfg):
        return SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 3, **cfg,
        })

    def schema(self):
        return self.make_tool().openai_schema()

    def test_schema_is_strict_with_all_required_and_closed(self):
        fn = self.schema()["function"]
        self.assertTrue(fn["strict"])
        params = fn["parameters"]
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(set(params["required"]), set(params["properties"]))

    def test_choice_enum_is_the_matchable_vocabulary(self):
        props = self.schema()["function"]["parameters"]["properties"]
        # Options list set → it IS the enum (plus the OOV escape hatch).
        # Observed-only "Lucknow" is NOT advertised: values outside the
        # option list never satisfy a filter, so offering them would create
        # guaranteed-empty searches.
        self.assertEqual(sorted(props["city"]["anyOf"][0]["enum"]),
                         ["Gurgaon", "Noida", OOV_SENTINEL])
        # exclude_ mirror carries the same vocabulary.
        self.assertEqual(sorted(props["exclude_city"]["anyOf"][0]["enum"]),
                         ["Gurgaon", "Noida", OOV_SENTINEL])

    def test_optionless_choice_field_enumerates_observed_values(self):
        f = CatalogField.objects.get(catalog=self.catalog, key="city")
        f.options = []
        f.save()
        try:
            props = self.schema()["function"]["parameters"]["properties"]
            self.assertEqual(sorted(props["city"]["anyOf"][0]["enum"]),
                             ["Gurgaon", "Lucknow", "Noida", OOV_SENTINEL])
        finally:
            f.options = ["Noida", "Gurgaon"]
            f.save()

    def test_zero_coverage_field_left_out(self):
        props = self.schema()["function"]["parameters"]["properties"]
        self.assertNotIn("floor", props)          # nobody filled it
        self.assertNotIn("exclude_floor", props)

    def test_non_filterable_and_control_params(self):
        props = self.schema()["function"]["parameters"]["properties"]
        self.assertNotIn("filters", props)        # free-form dict is gone
        self.assertNotIn("exclude", props)
        for k in ("item", "show_more", "reset", "price", "locality"):
            self.assertIn(k, props)
        # Range fields get a free string, no exclude mirror.
        self.assertNotIn("exclude_price", props)

    def test_every_property_is_nullable(self):
        props = self.schema()["function"]["parameters"]["properties"]
        for key, p in props.items():
            self.assertIn({"type": "null"}, p["anyOf"], f"{key} not nullable")

    def test_oversized_enum_falls_back_to_free_string(self):
        f = CatalogField.objects.get(catalog=self.catalog, key="city")
        f.options = [f"City {i}" for i in range(60)]
        f.save()
        try:
            props = self.schema()["function"]["parameters"]["properties"]
            variants = props["city"]["anyOf"]
            self.assertNotIn("enum", variants[0])
            self.assertEqual(variants[0]["type"], "string")
        finally:
            f.options = ["Noida", "Gurgaon"]
            f.save()

    def test_missing_catalog_falls_back_to_static_schema(self):
        tool = SuggestFromCatalogTool(config={"catalog_id": str(uuid.uuid4())})
        fn = tool.openai_schema()["function"]
        self.assertNotIn("strict", fn)
        self.assertIn("filters", fn["parameters"]["properties"])

    # ── execute(): structured args fold into the legacy pipeline ────────────

    def run_tool(self, args, msg=""):
        tool = self.make_tool()
        ctx = ToolContext(chatbot=self.bot, channel="widget", user_message=msg)
        return async_to_sync(tool.execute)(args, ctx), ctx

    def test_flat_field_args_filter(self):
        result, _ = self.run_tool({"city": "Gurgaon", "ptype": None, "item": None})
        self.assertEqual(sorted(i["sku"] for i in result["items"]), ["s2", "s4"])

    def test_array_value_means_or(self):
        result, _ = self.run_tool({"city": ["Noida", "Gurgaon"]})
        self.assertEqual(sorted(i["sku"] for i in result["items"]),
                         ["s1", "s2", "s4"])

    def test_exclude_param_removes_and_wins_over_autofilter(self):
        # "plots out of noida": exclude_city=Noida must remove Noida items AND
        # stop the negation-blind message scan from re-adding city=Noida.
        result, _ = self.run_tool(
            {"ptype": "Plot", "exclude_city": "Noida"},
            msg="any plots out of noida",
        )
        self.assertEqual([i["sku"] for i in result["items"]], ["s2"])

    def test_show_more_skips_message_autofilter(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        tool = self.make_tool(max_cards=1)
        c1 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="plots please")
        r1 = async_to_sync(tool.execute)({"ptype": "Plot"}, c1)
        self.assertEqual(len(r1["items"]), 1)
        self.assertIn(r1["items"][0]["sku"], {"s1", "s2"})   # a plot
        # Continuation mentioning "noida" in a NEGATION: must not hijack the
        # remembered search into city=Noida — instead Noida gets excluded, so
        # only the Gurgaon plot remains, whatever the first batch showed.
        c2 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="show more besides the noida one")
        r2 = async_to_sync(tool.execute)({"show_more": True}, c2)
        self.assertEqual([i["sku"] for i in r2["items"]], ["s2"])

    def test_legacy_dict_args_still_work(self):
        result, _ = self.run_tool({"filters": {"city": "Gurgaon"},
                                   "exclude": {"ptype": "Apartment"}})
        self.assertEqual([i["sku"] for i in result["items"]], ["s2"])


class OovSentinelTests(TestCase):
    """OTHER_NOT_LISTED: the strict schema's escape hatch for values we don't
    carry ('anything in pune?'). The schema must offer it, the tool must never
    filter on it, never remember it, and must return honest guidance."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="oov@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": None, "chip1": "ptype", "chip2": None,
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Gurgaon"], True),
            ("ptype", "Property Type", "choice", ["Plot", "Apartment"], True),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        for sku, name, city, ptype in [("s1", "Alpha", "Noida", "Plot"),
                                       ("s2", "Beta", "Gurgaon", "Plot"),
                                       ("s3", "Gamma", "Gurgaon", "Apartment")]:
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": [city], "ptype": [ptype]},
            )

    def run_tool(self, args, msg="", conv=None):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 6,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          conversation=conv, user_message=msg)
        return async_to_sync(tool.execute)(args, ctx), ctx

    def skus(self, result):
        return sorted(i["sku"] for i in result["items"])

    # ── schema side ──────────────────────────────────────────────────────────

    def test_schema_offers_the_escape_hatch(self):
        tool = SuggestFromCatalogTool(config={"catalog_id": str(self.catalog.id)})
        fn = tool.openai_schema()["function"]
        props = fn["parameters"]["properties"]
        for param in ("city", "exclude_city", "ptype", "exclude_ptype"):
            variants = props[param]["anyOf"]
            self.assertIn(OOV_SENTINEL, variants[0]["enum"], param)
            self.assertIn(OOV_SENTINEL, variants[1]["items"]["enum"], param)
        # The rule lives where the model reads it: description + per-param.
        self.assertIn(OOV_SENTINEL, fn["description"])
        self.assertIn(OOV_SENTINEL, props["city"]["description"])

    # ── execute side ─────────────────────────────────────────────────────────

    def test_sentinel_is_never_filtered_on(self):
        # "plots in pune": city=sentinel must drop, ptype must still apply.
        result, _ = self.run_tool({"city": OOV_SENTINEL, "ptype": "Plot"},
                                  msg="plots in pune")
        self.assertEqual(self.skus(result), ["s1", "s2"])
        self.assertEqual(result["not_covered"], ["city"])
        self.assertIn("do NOT cover", result["guidance"])

    def test_guidance_offers_covered_options_as_chips(self):
        _, ctx = self.run_tool({"city": OOV_SENTINEL}, msg="anything in pune?")
        chips = (ctx.catalog_request or {}).get("quick_replies") or []
        self.assertTrue({"Noida", "Gurgaon"} & set(chips))

    def test_sentinel_is_never_remembered(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"city": OOV_SENTINEL, "ptype": "Plot"},
                      msg="plots in pune", conv=conv)
        conv.refresh_from_db()
        remembered = (conv.visitor_metadata or {}).get("catalog_filters") or {}
        self.assertNotIn("city", remembered)
        self.assertIn("ptype", remembered)   # the real filter IS remembered

    def test_mixed_value_keeps_the_real_part(self):
        # ["Noida", OTHER_NOT_LISTED]: filter on Noida, still flag honesty.
        result, _ = self.run_tool({"city": ["Noida", OOV_SENTINEL]},
                                  msg="noida or pune?")
        self.assertEqual(self.skus(result), ["s1"])
        self.assertEqual(result["not_covered"], ["city"])

    def test_oov_pivot_drops_remembered_city(self):
        # Turn 1 remembers Gurgaon; "anything in pune?" must NOT quietly
        # answer with Gurgaon items as if they matched.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"city": "Gurgaon"}, msg="projects in gurgaon", conv=conv)
        result, _ = self.run_tool({"city": OOV_SENTINEL},
                                  msg="anything in pune?", conv=conv)
        self.assertEqual(result["total_matches"], 3)   # city constraint gone
        self.assertEqual(result["not_covered"], ["city"])

    def test_excluding_an_unknown_value_is_a_noop(self):
        result, _ = self.run_tool({"exclude_city": OOV_SENTINEL},
                                  msg="not in pune")
        self.assertEqual(result["total_matches"], 3)
        self.assertNotIn("not_covered", result)

    def test_legacy_dict_sentinel_handled_too(self):
        result, _ = self.run_tool({"filters": {"city": OOV_SENTINEL}},
                                  msg="anything in pune?")
        self.assertEqual(result["total_matches"], 3)
        self.assertEqual(result["not_covered"], ["city"])


class IntentDetectorTests(TestCase):
    """Deterministic negation / more / wildcard guards: the visitor's own
    words correct the model's tool args (same pattern as _wants_contact)."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="intent@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": None, "chip1": "ptype", "chip2": None,
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Gurgaon", "Lucknow"], True),
            ("ptype", "Property Type", "choice", ["Plot", "Apartment"], True),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        data = [("n1", "Alpha", "Noida", "Plot"),
                ("n2", "Beta", "Noida", "Plot"),
                ("g1", "Gamma", "Gurgaon", "Plot"),
                ("l1", "Delta", "Lucknow", "Plot"),
                ("g2", "Epsilon", "Gurgaon", "Apartment")]
        for sku, name, city, ptype in data:
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": [city], "ptype": [ptype]},
            )
        cls.fields = list(cls.catalog.fields.all())

    def run_tool(self, args, msg="", conv=None, max_cards=6):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": max_cards,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          conversation=conv, user_message=msg)
        return async_to_sync(tool.execute)(args, ctx)

    def skus(self, result):
        return sorted(i["sku"] for i in result["items"])

    # ── negation scope parsing ───────────────────────────────────────────────

    def test_negation_scope_variants(self):
        for msg in ("any plots out of noida", "plots outside noida",
                    "plots outside of noida", "not in noida",
                    "apart from noida", "other than noida",
                    "except noida", "anywhere but noida",
                    "don't want noida", "avoid noida", "no noida projects"):
            self.assertEqual(
                _negated_choice_values(msg, self.fields), {"city": "Noida"},
                msg,
            )

    def test_negation_joins_multiple_values(self):
        self.assertEqual(
            _negated_choice_values("apart from noida and gurgaon", self.fields),
            {"city": "Noida or Gurgaon"},
        )

    def test_positive_mention_is_not_negation(self):
        self.assertEqual(_negated_choice_values("plots in noida", self.fields), {})
        self.assertEqual(_negated_choice_values("show me noida plots", self.fields), {})

    def test_double_negation_is_not_negation(self):
        for msg in ("plots not outside noida", "not out of noida",
                    "don't exclude noida", "do not avoid noida",
                    "no need to avoid noida", "never rule out noida",
                    "not other than noida"):
            self.assertEqual(_negated_choice_values(msg, self.fields), {}, msg)

    def test_discourse_no_is_not_negation(self):
        # 2026-07-13 live bug: "no want flats in thane" excluded Thane and
        # produced "215 apartments in Thane". "no" that CORRECTS the previous
        # statement must not negate what follows it.
        for msg in ("no want flats in noida", "no i want apartments in noida",
                    "no show me noida options", "no need noida is fine",
                    "no actually noida works", "no, noida please"):
            self.assertEqual(_negated_choice_values(msg, self.fields), {}, msg)

    def test_bare_no_still_negates(self):
        for msg in ("no noida projects please", "no gurgaon"):
            self.assertIn("city", _negated_choice_values(msg, self.fields), msg)

    def test_hedge_is_not_negation(self):
        for msg in ("i'm not sure about noida", "not certain about noida",
                    "not decided on noida yet"):
            self.assertEqual(_negated_choice_values(msg, self.fields), {}, msg)

    def test_affirmations_detected(self):
        for msg in ("actually noida is fine", "noida works too",
                    "include noida as well", "add noida back",
                    "don't exclude noida", "not outside noida"):
            self.assertEqual(
                _affirmed_choice_values(msg, self.fields), {"city": "Noida"},
                msg,
            )
        # Whole-clause affirmation accepts every value in it — "plots in
        # noida are fine" affirms Plot AND Noida (harmless: affirmations
        # only lift exclusions, they never narrow).
        self.assertEqual(
            _affirmed_choice_values("plots in noida are fine", self.fields),
            {"city": "Noida", "ptype": "Plot"},
        )

    def test_plain_negation_still_works_after_flip_logic(self):
        # Regression: the strip must not weaken ordinary negations.
        self.assertEqual(
            _negated_choice_values("plots out of noida", self.fields),
            {"city": "Noida"},
        )
        self.assertEqual(_affirmed_choice_values("plots out of noida", self.fields), {})

    # ── execute-level guards ─────────────────────────────────────────────────

    def test_negation_beats_wrong_positive_filter(self):
        # The live bug, worst-case model translation: visitor says "plots out
        # of noida", model passes city=Noida as a POSITIVE filter and no
        # exclude. The guard must flip it to an exclusion.
        r = self.run_tool({"filters": {"city": "Noida", "ptype": "Plot"}},
                          msg="any plots out of noida")
        self.assertEqual(self.skus(r), ["g1", "l1"])

    def test_negation_beats_missing_exclude(self):
        # Model passes nothing at all — message alone must still work.
        r = self.run_tool({}, msg="any plots out of noida")
        self.assertEqual(self.skus(r), ["g1", "l1"])

    def test_no_x_phrasing_excludes(self):
        r = self.run_tool({}, msg="no apartments please, plots only")
        self.assertEqual(self.skus(r), ["g1", "l1", "n1", "n2"])

    def test_more_intent_overrides_model_reset(self):
        # Seen live: "any others?" translated as reset=true wiped remembered
        # filters. The guard forces reset OFF and next-batch ON.
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_tool({"filters": {"ptype": "Plot", "city": "Noida"}},
                           conv=conv, max_cards=1, msg="plots in noida")
        r2 = self.run_tool({"reset": True}, conv=conv, max_cards=1,
                           msg="any others?")
        seen = set(self.skus(r1)) | set(self.skus(r2))
        self.assertEqual(seen, {"n1", "n2"})   # stayed inside noida plots

    def test_wildcard_survives_common_typos(self):
        from apps.chatbots.tools.builtin import _WILDCARD_INTENT_RE
        for msg in ("show me everthing", "evrything you have",
                    "show me everything"):
            self.assertTrue(_WILDCARD_INTENT_RE.search(msg), msg)
        self.assertFalse(_WILDCARD_INTENT_RE.search("any plots in noida"))

    def test_wildcard_intent_forces_reset(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"filters": {"city": "Gurgaon"}}, conv=conv,
                      msg="projects in gurgaon")
        # Model forgets reset — the wildcard guard drops the remembered city.
        r = self.run_tool({}, conv=conv, msg="show me everything you have")
        self.assertEqual(r["total_matches"], 5)


class DeadEndAlternativesTests(TestCase):
    """Zero matches → the tool returns VERIFIED alternatives (per filter,
    keeping the others), so the model can never suggest a combination that
    doesn't exist — the 2026-07-13 'try Eldeco → try Chennai → try DLF'
    dead-end cascade."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="alt@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": None, "chip1": "ptype", "chip2": "developer",
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Chennai", "Thane"], True),
            ("developer", "Developer", "choice", ["Eldeco", "DLF", "TVS"], True),
            ("ptype", "Property Type", "choice", ["Apartment", "Plot"], True),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        data = [
            ("e1", "Eldeco One", "Noida", "Eldeco", "Apartment"),
            ("e2", "Eldeco Two", "Noida", "Eldeco", "Apartment"),
            ("d1", "DLF Alpha", "Noida", "DLF", "Apartment"),
            ("t1", "TVS Chennai", "Chennai", "TVS", "Apartment"),
            ("th1", "Thane Flat", "Thane", "DLF", "Apartment"),
        ]
        for sku, name, city, dev, ptype in data:
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": [city],
                        "developer": [dev], "ptype": [ptype]},
            )

    def run_tool(self, args, msg=""):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 6,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget", user_message=msg)
        return async_to_sync(tool.execute)(args, ctx), ctx

    def test_zero_match_returns_only_valid_alternatives(self):
        # Eldeco apartments in Chennai: none. Alternatives must be exactly
        # what EXISTS: Eldeco → only Noida; Chennai → only TVS.
        result, _ = self.run_tool({"developer": "Eldeco", "city": "Chennai",
                                   "ptype": "Apartment"})
        self.assertEqual(result["total_matches"], 0)
        alts = result["valid_alternatives"]
        self.assertEqual(alts["city"], ["Noida"])          # where Eldeco is
        self.assertEqual(alts["developer"], ["TVS"])       # who's in Chennai
        self.assertNotIn("DLF", str(alts))                 # never a dead end
        g = result["guidance"]
        self.assertIn("VERIFIED alternatives", g)
        self.assertIn("Suggest ONLY from these lists", g)

    def test_every_alternative_actually_matches(self):
        # Property: applying any suggested value (with the other filters
        # kept) must yield ≥1 item. Checked by re-querying the tool.
        result, _ = self.run_tool({"developer": "Eldeco", "city": "Chennai"})
        for key, values in result["valid_alternatives"].items():
            for v in values:
                args = {"developer": "Eldeco", "city": "Chennai", key: v}
                r2, _ = self.run_tool(args)
                self.assertGreater(r2["total_matches"], 0, f"{key}={v}")

    def test_alternative_chips_offered(self):
        _, ctx = self.run_tool({"developer": "Eldeco", "city": "Chennai"})
        chips = (ctx.catalog_request or {}).get("quick_replies") or []
        self.assertTrue(chips)
        self.assertTrue(set(chips) <= {"Noida", "TVS"})

    def test_discourse_no_transcript_regression(self):
        # THE transcript: "no want flats in thane" + city=Thane args must
        # match the Thane flat — not exclude Thane and return everything else.
        result, _ = self.run_tool({"ptype": "Apartment", "city": "Thane"},
                                  msg="no want flats in thane")
        self.assertEqual([i["sku"] for i in result["items"]], ["th1"])
        self.assertEqual(result["total_matches"], 1)


class ContextBindingTests(TestCase):
    """Tier-2 short-reply handling: a reply to the bot's own narrowing
    question binds to THAT field (typo-tolerant, numeric shorthand), and
    typo'd choice values snap to the unique close option."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="bind@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": None, "chip1": "bhk", "chip2": "developer",
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Gurugram"], True),
            ("developer", "Developer", "choice", ["Eldeco", "ATS", "DLF"], True),
            ("bhk", "BHK", "choice", ["2 BHK", "3 BHK", "3.5 BHK"], True),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        data = [("e1", "Eldeco One", "Noida", "Eldeco", "3 BHK"),
                ("e2", "Eldeco Half", "Noida", "Eldeco", "3.5 BHK"),
                ("a1", "ATS One", "Noida", "ATS", "3 BHK"),
                ("d1", "DLF One", "Gurugram", "DLF", "2 BHK")]
        for sku, name, city, dev, bhk in data:
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": [city],
                        "developer": [dev], "bhk": [bhk]},
            )

    def run_tool(self, args, msg="", conv=None):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 6,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          conversation=conv, user_message=msg)
        return async_to_sync(tool.execute)(args, ctx)

    def _conv_with_pending(self, key):
        from apps.chatbots.tools.builtin import _save_catalog_narrow
        conv = Conversation.objects.create(chatbot=self.bot)
        _save_catalog_narrow(conv, "", key)
        return conv

    def skus(self, result):
        return sorted(i["sku"] for i in result["items"])

    # ── candidate matching semantics ─────────────────────────────────────────

    def test_fuzzy_candidates(self):
        from apps.chatbots.tools.builtin import _fuzzy_option_candidates as fc
        devs = ["Eldeco", "ATS", "DLF"]
        bhks = ["2 BHK", "3 BHK", "3.5 BHK"]
        self.assertEqual(fc("eldco", devs), ["Eldeco"])     # one-edit typo
        self.assertEqual(fc("eld", devs), ["Eldeco"])       # prefix ≥3 chars
        self.assertEqual(fc("ats", devs), ["ATS"])          # exact
        self.assertEqual(fc("3", bhks), ["3 BHK"])          # digit boundary:
        self.assertEqual(fc("35", bhks), ["3.5 BHK"])       #   3 ≠ 3.5
        self.assertEqual(fc("2", bhks), ["2 BHK"])
        self.assertEqual(fc("xyz", devs), [])               # nonsense: nothing
        self.assertEqual(fc("a", devs), [])                 # 1 letter: too loose

    # ── binding to the pending question ─────────────────────────────────────

    def test_typo_reply_binds_to_asked_field(self):
        conv = self._conv_with_pending("developer")
        r = self.run_tool({}, msg="eldco", conv=conv)
        self.assertEqual(self.skus(r), ["e1", "e2"])        # Eldeco only

    def test_numeric_shorthand_binds_with_boundary(self):
        conv = self._conv_with_pending("bhk")
        r = self.run_tool({}, msg="3", conv=conv)
        self.assertEqual(self.skus(r), ["a1", "e1"])        # 3 BHK, not 3.5

    def test_no_pending_question_no_binding(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        r = self.run_tool({}, msg="eldco", conv=conv)
        self.assertEqual(r["total_matches"], 4)             # safe no-op

    def test_model_answer_wins_over_binding(self):
        # The model already mapped the reply — binding must not override.
        conv = self._conv_with_pending("developer")
        r = self.run_tool({"developer": "ATS"}, msg="ats please", conv=conv)
        self.assertEqual(self.skus(r), ["a1"])

    # ── fuzzy value snap ─────────────────────────────────────────────────────

    def test_typo_value_snaps_to_unique_option(self):
        r = self.run_tool({"city": "noda"}, msg="plots in noda")
        self.assertEqual(self.skus(r), ["a1", "e1", "e2"])  # Noida items
        self.assertEqual(r["interpreted"]["city"],
                         {"given": "noda", "used": "Noida"})
        self.assertIn("interpreted 'noda' as Noida", r["guidance"])

    def test_matching_value_never_snapped(self):
        r = self.run_tool({"developer": "eldeco"}, msg="")
        self.assertNotIn("interpreted", r)
        self.assertEqual(self.skus(r), ["e1", "e2"])

    # ── ordinal references to shown cards ────────────────────────────────────

    def test_ordinal_reference_parsing(self):
        from apps.chatbots.tools.builtin import _ordinal_reference as ref
        self.assertEqual(ref("tell me more about the second one", 5), 1)
        self.assertEqual(ref("the first", 5), 0)
        self.assertEqual(ref("2nd option", 5), 1)
        self.assertEqual(ref("last one", 5), 4)
        self.assertEqual(ref("that one", 1), 0)
        self.assertIsNone(ref("that one", 5))              # ambiguous
        self.assertIsNone(ref("im a first time buyer", 5)) # prose
        self.assertIsNone(ref("second floor apartments", 5))
        self.assertIsNone(ref("the fourth one", 3))        # out of range
        self.assertIsNone(ref("the second one", 0))        # nothing shown

    def test_ordinal_opens_detail_of_shown_card(self):
        from apps.chatbots.tools.builtin import _save_catalog_shown
        conv = Conversation.objects.create(chatbot=self.bot)
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 6,
        })
        c1 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="show me noida options")
        r1 = async_to_sync(tool.execute)({"city": "Noida"}, c1)
        shown = [i["sku"] for i in r1["items"]]
        self.assertGreaterEqual(len(shown), 2)
        c2 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="tell me more about the second one")
        r2 = async_to_sync(tool.execute)({}, c2)
        self.assertEqual(r2.get("mode"), "detail")
        self.assertEqual(r2["item"]["sku"], shown[1])

    # ── corrections ──────────────────────────────────────────────────────────

    def test_correction_replaces_remembered_value(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"city": "Noida"}, msg="options in noida", conv=conv)
        # Model sends nothing — the correction detector must rebind city.
        r = self.run_tool({}, msg="i meant gurugram", conv=conv)
        self.assertEqual(self.skus(r), ["d1"])
        r2 = self.run_tool({}, msg="*noida", conv=conv)     # chat-typo style
        self.assertEqual(sorted(self.skus(r2)), ["a1", "e1", "e2"])

    def test_correction_never_narrows_on_affirmation(self):
        # "actually noida is fine" lifts a rejection — it must NOT become a
        # positive city filter via the correction path.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"exclude_city": "Noida"}, msg="not noida", conv=conv)
        r = self.run_tool({}, msg="actually noida is fine", conv=conv)
        self.assertEqual(r["total_matches"], 4)             # all items back

    def test_unambiguous_typo_snaps_even_on_bhk(self):
        # '3bh' is one edit from '3 BHK' only (two from '3.5 BHK') → snaps.
        r = self.run_tool({"bhk": "3bh"}, msg="")
        self.assertEqual(r["interpreted"]["bhk"]["used"], "3 BHK")

    def test_ambiguous_typo_not_snapped(self):
        # 'bhk' is one edit from BOTH '2 BHK' and '3 BHK' → ambiguous, leave
        # it alone (the unknown-value honesty path handles it instead).
        r = self.run_tool({"bhk": "bhk"}, msg="")
        self.assertNotIn("interpreted", r)


class ExclusionMemoryTests(TestCase):
    """Rejections persist across turns: 'plots out of noida' → 'any others?'
    must not quietly re-offer Noida. Escape hatches: reset/wildcard clears,
    a this-turn positive request beats its own old rejection, and a stale
    remembered rejection never zeroes a live search."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="exmem@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")
        cls.catalog = Catalog.objects.create(
            user=cls.owner, name="Projects",
            card_slots={"image": None, "title": "name", "subtitle": "city",
                        "price": None, "chip1": "ptype", "chip2": None,
                        "chip3": None, "link": None},
        )
        fields = [
            ("name", "Name", "text", [], False),
            ("city", "City", "choice", ["Noida", "Gurgaon", "Lucknow"], True),
            ("ptype", "Property Type", "choice", ["Plot", "Apartment"], True),
        ]
        for order, (key, name, ftype, options, filterable) in enumerate(fields):
            CatalogField.objects.create(
                catalog=cls.catalog, key=key, name=name, type=ftype,
                options=options, filterable=filterable, order=order,
            )
        for sku, name, city, ptype in [("n1", "Alpha", "Noida", "Plot"),
                                       ("n2", "Beta", "Noida", "Plot"),
                                       ("g1", "Gamma", "Gurgaon", "Plot"),
                                       ("l1", "Delta", "Lucknow", "Plot"),
                                       ("g2", "Epsilon", "Gurgaon", "Apartment")]:
            CatalogItem.objects.create(
                catalog=cls.catalog, sku=sku, active=True,
                values={"name": name, "city": [city], "ptype": [ptype]},
            )

    def run_tool(self, args, msg="", conv=None):
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 6,
        })
        ctx = ToolContext(chatbot=self.bot, channel="widget",
                          conversation=conv, user_message=msg)
        return async_to_sync(tool.execute)(args, ctx)

    def skus(self, result):
        return sorted(i["sku"] for i in result["items"])

    def test_exclusion_survives_the_next_turn(self):
        # THE gap: turn 2's model call drops the exclude entirely.
        conv = Conversation.objects.create(chatbot=self.bot)
        r1 = self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                           msg="plots out of noida", conv=conv)
        self.assertEqual(self.skus(r1), ["g1", "l1"])
        r2 = self.run_tool({}, msg="any others?", conv=conv)
        self.assertEqual(self.skus(r2), ["g1", "l1"])   # Noida stays out

    def test_positive_request_beats_old_rejection(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                      msg="plots out of noida", conv=conv)
        r = self.run_tool({"city": "Noida"},
                          msg="actually show me the noida ones", conv=conv)
        self.assertEqual(self.skus(r), ["n1", "n2"])
        conv.refresh_from_db()
        self.assertNotIn(
            "city",
            (conv.visitor_metadata or {}).get("catalog_excludes") or {},
        )

    def test_wildcard_clears_remembered_exclusions(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                      msg="plots out of noida", conv=conv)
        r = self.run_tool({}, msg="show me everything you have", conv=conv)
        self.assertEqual(r["total_matches"], 5)

    def test_rejections_accumulate_per_field(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                      msg="plots not in noida", conv=conv)
        r = self.run_tool({"exclude_city": "Gurgaon"},
                          msg="hmm not gurgaon either", conv=conv)
        self.assertEqual(self.skus(r), ["l1"])          # only Lucknow left
        conv.refresh_from_db()
        saved = (conv.visitor_metadata or {}).get("catalog_excludes") or {}
        self.assertEqual(
            sorted(saved.get("city", "").split(" or ")), ["Gurgaon", "Noida"])

    def test_stale_rejection_never_zeroes_a_live_search(self):
        # Turn 1 rejects every city; turn 2 pivots to apartments — the only
        # apartment is in Gurgaon (excluded by memory). The guard must drop
        # the remembered rejection instead of answering "nothing exists".
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot",
                       "exclude_city": ["Noida", "Gurgaon", "Lucknow"]},
                      msg="plots outside these cities?", conv=conv)
        r = self.run_tool({"ptype": "Apartment", "reset": False},
                          msg="okay what apartments do you have", conv=conv)
        self.assertEqual(self.skus(r), ["g2"])

    def test_affirmation_lifts_remembered_exclusion(self):
        # "actually noida is fine" with NO model args must bring Noida back
        # and erase the stored rejection.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                      msg="plots out of noida", conv=conv)
        r = self.run_tool({}, msg="actually noida is fine", conv=conv)
        self.assertEqual(self.skus(r), ["g1", "l1", "n1", "n2"])
        conv.refresh_from_db()
        self.assertNotIn(
            "city",
            (conv.visitor_metadata or {}).get("catalog_excludes") or {},
        )

    def test_double_negation_beats_wrong_model_exclude(self):
        # Visitor: "plots not outside noida" — model mistranslates it as
        # exclude_city=Noida. The affirm guard must scrub that exclusion.
        r = self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                          msg="plots not outside noida")
        self.assertEqual(self.skus(r), ["g1", "l1", "n1", "n2"])

    def test_affirmation_lifts_only_the_named_value(self):
        # "gurgaon is fine" after rejecting Noida AND Gurgaon → only Gurgaon
        # comes back; the Noida rejection stands.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot",
                       "exclude_city": ["Noida", "Gurgaon"]},
                      msg="plots, not noida or gurgaon", conv=conv)
        r = self.run_tool({}, msg="hmm gurgaon is fine actually", conv=conv)
        self.assertEqual(self.skus(r), ["g1", "l1"])
        conv.refresh_from_db()
        saved = (conv.visitor_metadata or {}).get("catalog_excludes") or {}
        self.assertEqual(saved.get("city"), "Noida")

    def test_hedge_neither_excludes_nor_lifts(self):
        # "not sure about noida" after rejecting Noida: uncertainty must not
        # exclude anything new NOR silently lift the standing rejection.
        conv = Conversation.objects.create(chatbot=self.bot)
        self.run_tool({"ptype": "Plot", "exclude_city": "Noida"},
                      msg="plots out of noida", conv=conv)
        r = self.run_tool({}, msg="i'm still not sure about noida", conv=conv)
        self.assertEqual(self.skus(r), ["g1", "l1"])

    def test_exclusion_survives_show_more_pagination(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        tool = SuggestFromCatalogTool(config={
            "catalog_id": str(self.catalog.id), "max_cards": 1,
        })
        c1 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="plots out of noida")
        r1 = async_to_sync(tool.execute)(
            {"ptype": "Plot", "exclude_city": "Noida"}, c1)
        c2 = ToolContext(chatbot=self.bot, channel="widget", conversation=conv,
                         user_message="show more")
        r2 = async_to_sync(tool.execute)({"show_more": True}, c2)
        seen = set(self.skus(r1)) | set(self.skus(r2))
        self.assertEqual(seen, {"g1", "l1"})            # never a Noida card
