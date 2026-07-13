# apps/flows/test_lead_email.py
#
# The new-lead notification email, tested through the REAL pipeline: catalog
# interest stashed on the conversation → drained by LeadCapture.record_capture
# → notify_new_lead task → Django mail outbox. Locks the "Showed interest in"
# section, the "What they asked" quote, the captured timestamp, and escaping
# of visitor-typed values.

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings

from apps.chatbots.models import Chatbot, Conversation, Message
from apps.flows.models import LeadCapture
from apps.flows.tasks import notify_new_lead
from apps.users.services.email.templates.new_lead import NewLeadEmail


def _html(msg):
    return next(c for c, t in msg.alternatives if t == "text/html")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class LeadEmailPipelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(
            email="owner@example.com", password="x",
        )
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Kashvi Skincare")

    def _capture(self, *, interests=None, message=None, referrer=None,
                 data=None):
        conv = Conversation.objects.create(chatbot=self.bot, source="widget")
        meta = {}
        if interests:
            meta["catalog_interests"] = [
                {"sku": f"s{i}", "title": t} for i, t in enumerate(interests)
            ]
        if referrer:
            meta["referrer"] = referrer
        if meta:
            conv.visitor_metadata = meta
            conv.save(update_fields=["visitor_metadata"])
        if message:
            Message.objects.create(conversation=conv, role="user",
                                   content=message)
        lead, _ = LeadCapture.record_capture(
            chatbot=self.bot, conversation=conv, source="widget",
            data={"name": "Meghna Iyer", "email": "meghna.iyer@gmail.com",
                  "phone": "+91 98453 17620", **(data or {})},
        )
        return lead

    def test_interests_flow_from_conversation_to_email(self):
        lead = self._capture(
            interests=["HydraFacial Deluxe", "Vitamin C Peel"],
            message="What are the prices for a hydrafacial package?",
            referrer="https://kashvi.in/treatments?utm=x",
        )
        # The chokepoint drained the stash into lead.data.
        self.assertEqual(lead.data["catalog_interests"],
                         ["HydraFacial Deluxe", "Vitamin C Peel"])

        notify_new_lead(str(lead.id))
        self.assertEqual(len(mail.outbox), 1)
        html = _html(mail.outbox[0])

        self.assertIn("Showed interest in", html)
        self.assertIn("HydraFacial Deluxe", html)
        self.assertIn("Vitamin C Peel", html)
        self.assertIn("What they asked", html)
        self.assertIn("hydrafacial package", html)
        self.assertIn("Meghna Iyer", html)
        self.assertIn("Website widget — /treatments", html)   # referrer path
        self.assertIn("Today,", html)                          # captured label
        self.assertIn("Kashvi Skincare", html)
        # Plain-text mirror.
        self.assertIn("Showed interest in: HydraFacial Deluxe, Vitamin C Peel",
                      mail.outbox[0].body)

    def test_email_shows_asked_items_not_whole_browsed_batch(self):
        # 2026-07-13 report: visitor was SHOWN 6 cards but asked details on
        # only 2 — the email must chip those 2, not all 6.
        conv = Conversation.objects.create(chatbot=self.bot, source="widget")
        conv.visitor_metadata = {"catalog_interests": [
            {"sku": "a1", "title": "ATS Province D Olympia", "kind": "asked"},
            {"sku": "a2", "title": "Eldeco Echoes Of Eden", "kind": "asked"},
            {"sku": "s1", "title": "Eldeco La Vida Bella", "kind": "shown"},
            {"sku": "s2", "title": "Eldeco Seven Peaks", "kind": "shown"},
        ]}
        conv.save(update_fields=["visitor_metadata"])
        Message.objects.create(conversation=conv, role="user",
                               content="do you have 3 bhk in noida")
        lead, _ = LeadCapture.record_capture(
            chatbot=self.bot, conversation=conv, source="widget",
            data={"name": "K", "email": "asked-only@example.com"},
        )
        notify_new_lead(str(lead.id))
        html = _html(mail.outbox[0])
        self.assertIn("ATS Province D Olympia", html)
        self.assertIn("Eldeco Echoes Of Eden", html)
        self.assertNotIn("Eldeco La Vida Bella", html)   # shown-only: not in email
        self.assertNotIn("Eldeco Seven Peaks", html)
        # Shown items still reach the CRM-facing full list.
        self.assertIn("Eldeco La Vida Bella", lead.data["catalog_interests"])

    def test_what_they_asked_skips_consent_words(self):
        # The capture was triggered by "sure" — the email must quote the real
        # question, not the consent word.
        conv = Conversation.objects.create(chatbot=self.bot, source="widget")
        for content in ("do you have 3 bhk in noida", "sure"):
            Message.objects.create(conversation=conv, role="user", content=content)
        lead, _ = LeadCapture.record_capture(
            chatbot=self.bot, conversation=conv, source="widget",
            data={"name": "K", "email": "consent@example.com"},
        )
        notify_new_lead(str(lead.id))
        html = _html(mail.outbox[0])
        self.assertIn("3 bhk in noida", html)
        self.assertNotIn("“sure”", html)

    def test_api_referrer_never_shown_as_page(self):
        lead = self._capture(
            referrer="http://localhost:8000/api/v1/chatbots/widget/tok-123/",
        )
        notify_new_lead(str(lead.id))
        html = _html(mail.outbox[0])
        self.assertNotIn("/api/v1/chatbots", html)
        self.assertIn("Website widget", html)

    def test_no_interests_no_section(self):
        lead = self._capture(message="hi, call me back please")
        notify_new_lead(str(lead.id))
        html = _html(mail.outbox[0])
        self.assertNotIn("Showed interest in", html)
        self.assertIn("What they asked", html)

    def test_owner_preference_respected(self):
        self.owner.notif_new_leads = False
        self.owner.save()
        try:
            lead = self._capture()
            notify_new_lead(str(lead.id))
            self.assertEqual(len(mail.outbox), 0)
        finally:
            self.owner.notif_new_leads = True
            self.owner.save()


class InterestTimelineShapeTests(TestCase):
    """A browse batch collapses into ONE timeline event; explicit asks stay
    per-item — the 2026-07-13 'six Asked-about rows for one turn' fix."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="shape@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")

    def _capture_with_stash(self, stash):
        conv = Conversation.objects.create(chatbot=self.bot, source="widget")
        conv.visitor_metadata = {"catalog_interests": stash}
        conv.save(update_fields=["visitor_metadata"])
        lead, _ = LeadCapture.record_capture(
            chatbot=self.bot, conversation=conv, source="widget",
            data={"name": "V", "email": f"v{conv.id.hex[:6]}@e.com"},
        )
        return lead

    def test_shown_batch_collapses_to_one_browse_event(self):
        lead = self._capture_with_stash([
            {"sku": f"s{i}", "title": f"Project {i}", "kind": "shown"}
            for i in range(6)
        ])
        browses = [t for t in lead.touchpoints if t.get("event") == "catalog_browse"]
        views = [t for t in lead.touchpoints if t.get("event") == "catalog_view"]
        self.assertEqual(len(browses), 1)
        self.assertEqual(len(views), 0)
        self.assertEqual(len(browses[0]["items"]), 6)
        # Interests data still carries every title (email/CRM need them).
        self.assertEqual(len(lead.data["catalog_interests"]), 6)

    def test_asked_items_stay_per_item_and_lead_the_interest_list(self):
        lead = self._capture_with_stash([
            {"sku": "a1", "title": "Dream Villa", "kind": "asked"},
            {"sku": "s1", "title": "Shown One", "kind": "shown"},
            {"sku": "s2", "title": "Shown Two", "kind": "shown"},
        ])
        views = [t for t in lead.touchpoints if t.get("event") == "catalog_view"]
        browses = [t for t in lead.touchpoints if t.get("event") == "catalog_browse"]
        self.assertEqual([v["item"] for v in views], ["Dream Villa"])
        self.assertEqual(len(browses), 1)
        # Asked-about leads the list — it's the stronger signal.
        self.assertEqual(lead.data["catalog_interests"][0], "Dream Villa")

    def test_legacy_stash_without_kind_treated_as_shown(self):
        lead = self._capture_with_stash([
            {"sku": "x1", "title": "Old Entry"},   # pre-`kind` stash shape
        ])
        self.assertEqual(
            [t.get("event") for t in lead.touchpoints if t.get("event")],
            ["catalog_browse"],
        )

    def test_post_capture_browse_grouped_and_deduped(self):
        # Lead already captured → _record_catalog_interest appends directly.
        from apps.chatbots.tools.base import ToolContext
        from apps.chatbots.tools.builtin import _record_catalog_interest

        lead = self._capture_with_stash([])
        conv = lead.conversation
        conv.visitor_metadata = {**(conv.visitor_metadata or {}),
                                 "lead_captured": True}
        conv.save(update_fields=["visitor_metadata"])
        ctx = ToolContext(chatbot=self.bot, channel="widget", conversation=conv)
        cards = [{"sku": f"c{i}", "title": f"Card {i}"} for i in range(5)]
        _record_catalog_interest(ctx, cards, kind="shown")
        _record_catalog_interest(ctx, cards, kind="shown")   # same turn again
        lead.refresh_from_db()
        browses = [t for t in lead.touchpoints if t.get("event") == "catalog_browse"]
        self.assertEqual(len(browses), 1)          # deduped, still one event
        self.assertEqual(len(browses[0]["items"]), 5)
        _record_catalog_interest(ctx, [{"sku": "c0", "title": "Card 0"}],
                                 kind="asked")     # already browsed → no dup
        lead.refresh_from_db()
        views = [t for t in lead.touchpoints if t.get("event") == "catalog_view"]
        self.assertEqual(views, [])


class LeadEmailTemplateTests(TestCase):
    """Template-level: capping and escaping, without the pipeline."""

    def _render(self, **overrides):
        captured = {}
        svc = NewLeadEmail()
        svc._send = lambda subject, email, html, text: captured.update(
            subject=subject, html=html, text=text) or True
        kwargs = dict(
            email="o@example.com", full_name="K", lead_name="Visitor",
            lead_email="v@example.com", lead_phone="", source_label="Website widget",
            agent_name="Bot", notes="", leads_url="https://app/leads",
        )
        kwargs.update(overrides)
        svc.send(**kwargs)
        return captured

    def test_interest_chips_capped_at_six(self):
        out = self._render(interests=[f"Item {i}" for i in range(9)])
        self.assertIn("Item 5", out["html"])
        self.assertNotIn("Item 6", out["html"])
        self.assertIn("+3 more", out["html"])
        self.assertIn("(+3 more)", out["text"])

    def test_visitor_typed_values_are_escaped(self):
        out = self._render(
            lead_name="<script>alert(1)</script>",
            interests=["<img src=x onerror=alert(1)>Serum"],
            asked_text="<b>bold?</b>",
        )
        self.assertNotIn("<script>", out["html"])
        self.assertNotIn("<img src=x", out["html"])
        self.assertNotIn("<b>bold?</b>", out["html"])
        self.assertIn("&lt;script&gt;", out["html"])

    def test_blank_interests_ignored(self):
        out = self._render(interests=["  ", "", "Facial Kit"])
        self.assertIn("Facial Kit", out["html"])
        self.assertNotIn("+0 more", out["html"])
