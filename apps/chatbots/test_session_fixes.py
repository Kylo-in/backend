"""
Tests for the trimmed Skills catalog, the channel-agnostic capture_lead tool,
and the per-channel ChannelAdapters that render its lead requests.

These are DB-free (SimpleTestCase) so they run anywhere. Integration tests for
the widget_submit_lead endpoint (which needs a test DB) are a follow-up.
"""
import asyncio
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.chatbots.tools import all_tool_keys, catalog
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import CaptureLeadTool
from apps.chatbots.services.chatbot_service import _wants_contact
from apps.chatbots.channels.adapters import (
    get_adapter, WidgetAdapter, MessengerAdapter, ConversationalAdapter,
)


def _run(coro):
    return asyncio.run(coro)


class _FakeConv:
    """Minimal stand-in for a Conversation: holds visitor_metadata + save()."""

    def __init__(self, metadata=None):
        self.visitor_metadata = dict(metadata or {})

    def save(self, update_fields=None):
        pass


class ToolCatalogTests(SimpleTestCase):
    def test_only_shipped_skills_registered(self):
        self.assertEqual(
            set(all_tool_keys()),
            {"knowledge_search", "capture_lead", "book_meeting"},
        )

    def test_knowledge_search_is_baseline_capture_lead_is_optional(self):
        by_key = {c["key"]: c for c in catalog()}
        self.assertTrue(by_key["knowledge_search"]["baseline"])
        self.assertFalse(by_key["capture_lead"]["baseline"])


class CaptureLeadRequestTests(SimpleTestCase):
    """capture_lead is channel-agnostic: it only records an abstract
    ctx.lead_request; the adapter renders the presentation later."""

    def test_widget_records_a_form_request(self):
        ctx = ToolContext(chatbot=None, user_message="I want to get in touch",
                          conversation=None, channel="widget")
        result = _run(CaptureLeadTool().execute({}, ctx))
        self.assertTrue(result.get("form_shown"))
        self.assertIsNotNone(ctx.lead_request)
        self.assertIn("config", ctx.lead_request)

    def test_idempotent_when_already_captured(self):
        conv = SimpleNamespace(visitor_metadata={"lead_captured": True})
        ctx = ToolContext(chatbot=None, user_message="hello", conversation=conv)
        result = _run(CaptureLeadTool().execute({}, ctx))
        self.assertTrue(result.get("already_captured"))
        self.assertIsNone(ctx.lead_request)  # nothing requested again

    def test_messenger_records_request_missing_both(self):
        ctx = ToolContext(chatbot=None, user_message="get in touch",
                          conversation=None, channel="messenger")
        result = _run(CaptureLeadTool().execute({}, ctx))
        self.assertTrue(result.get("need_details"))
        self.assertEqual(ctx.lead_request["missing"], ["email", "phone"])

    def test_requires_phone_after_email(self):
        # Email gathered last turn; phone still required, so capture_lead must
        # NOT save — it records a request for the remaining field and remembers
        # the email for the next turn.
        conv = _FakeConv({"lead_partial": {"email": "a@b.com"}})
        ctx = ToolContext(chatbot=None, user_message="a@b.com",
                          conversation=conv, channel="messenger")
        result = _run(CaptureLeadTool().execute({"email": "a@b.com"}, ctx))
        self.assertTrue(result.get("need_details"))
        self.assertEqual(result.get("missing"), ["phone"])
        self.assertEqual(ctx.lead_request["missing"], ["phone"])
        self.assertEqual(conv.visitor_metadata["lead_partial"]["email"], "a@b.com")


class ChannelAdapterTests(SimpleTestCase):
    """Each adapter renders the same abstract lead_request differently."""

    def test_collection_modes(self):
        self.assertEqual(WidgetAdapter().collection_mode, "form")
        self.assertEqual(MessengerAdapter().collection_mode, "conversational")
        self.assertEqual(ConversationalAdapter().collection_mode, "conversational")

    def test_get_adapter_routing(self):
        self.assertIsInstance(get_adapter("widget"), WidgetAdapter)
        self.assertIsInstance(get_adapter("messenger"), MessengerAdapter)
        self.assertIsInstance(get_adapter("instagram"), ConversationalAdapter)
        # Unknown / dashboard / api fall back to conversational; None → widget.
        self.assertIsInstance(get_adapter("dashboard"), ConversationalAdapter)
        self.assertIsInstance(get_adapter(None), WidgetAdapter)

    def test_widget_renders_inline_form(self):
        out = WidgetAdapter().render_lead_request({"config": {}})
        self.assertIn("lead_form", out)
        keys = [f["key"] for f in out["lead_form"]["fields"]]
        self.assertIn("email", keys)
        self.assertIn("phone", keys)

    def test_messenger_renders_quick_replies_for_missing(self):
        both = MessengerAdapter().render_lead_request({"missing": ["email", "phone"]})
        self.assertEqual(
            {qr["content_type"] for qr in both["quick_replies"]},
            {"user_email", "user_phone_number"},
        )
        phone_only = MessengerAdapter().render_lead_request({"missing": ["phone"]})
        self.assertEqual(
            [qr["content_type"] for qr in phone_only["quick_replies"]],
            ["user_phone_number"],
        )
        # Nothing missing → no quick replies attached.
        self.assertEqual(MessengerAdapter().render_lead_request({"missing": []}), {})

    def test_conversational_renders_nothing(self):
        self.assertEqual(
            ConversationalAdapter().render_lead_request({"missing": ["email"]}), {}
        )


class ContactIntentTests(SimpleTestCase):
    """The deterministic trigger that forces capture_lead when intent is clear."""

    def test_positive_intents(self):
        for m in [
            "How do I get in touch?",
            "connect me with sales",
            "I want to talk to a human",
            "can I get a quote",
            "please reach out to the team",
            "call me back please",
            "I'd like to request a demo",
        ]:
            self.assertTrue(_wants_contact(m), msg=m)

    def test_negative_intents(self):
        for m in [
            "what are your prices?",
            "tell me about your product",
            "hello",
            "do you support refunds?",
        ]:
            self.assertFalse(_wants_contact(m), msg=m)
