# apps/chatbots/test_lead_form_contract.py
#
# The backend↔widget contract behind the "form didn't reappear" bug
# (2026-07-13 transcript): the visitor ignores the first form, keeps
# chatting, agrees later. The backend's side of the contract is that EVERY
# capture_lead call on a form channel re-emits the form directive until the
# lead is actually captured — the widget decides how to present a repeat
# (it moves the live form to the bottom). These tests lock the backend half;
# widget_tests/test_leadform.js locks the JS half.

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.chatbots.channels.adapters import get_adapter
from apps.chatbots.models import Chatbot, Conversation
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import CaptureLeadTool


class LeadFormContractTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(email="form@example.com", password="x")
        cls.bot = Chatbot.objects.create(user=cls.owner, name="Bot")

    def call_tool(self, conv):
        tool = CaptureLeadTool(config={})
        ctx = ToolContext(chatbot=self.bot, channel="widget", conversation=conv)
        result = async_to_sync(tool.execute)({}, ctx)
        return result, ctx

    def test_form_directive_reemitted_on_every_call_until_captured(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        # Turn 1: visitor shows intent → form directive emitted.
        r1, c1 = self.call_tool(conv)
        self.assertTrue(r1.get("form_shown"))
        self.assertIsNotNone(c1.lead_request)
        # Turn N (visitor ignored the form, agreed later): the directive must
        # be emitted AGAIN — suppressing it here was never the tool's job.
        r2, c2 = self.call_tool(conv)
        self.assertTrue(r2.get("form_shown"))
        self.assertIsNotNone(c2.lead_request)

    def test_adapter_renders_lead_form_payload_each_time(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        for _ in range(2):
            _, ctx = self.call_tool(conv)
            payload = get_adapter("widget").render_lead_request(ctx.lead_request)
            form = payload.get("lead_form") or {}
            self.assertTrue(form.get("title"))
            self.assertTrue(form.get("fields"))

    def test_typo_consent_after_offer_forces_capture(self):
        # 2026-07-13 transcript: visitor answered "sur" (= sure) to "I can
        # connect you with our team" — the model read it as locality Sur.
        # Context makes it consent; the guard must fire deterministically.
        from apps.chatbots.services.chatbot_service import _consented_to_offer

        offer = [{"role": "assistant", "content":
                  "If you're interested in pricing or would like to arrange "
                  "a site visit, I can connect you with our team."}]
        for msg in ("sure", "sur", "yess", "ok", "oka", "yes please",
                    "haan", "Sure!", "shure"):
            self.assertTrue(_consented_to_offer(msg, offer), msg)

    def test_consent_guard_needs_both_halves(self):
        from apps.chatbots.services.chatbot_service import _consented_to_offer

        offer = [{"role": "assistant", "content":
                  "I can connect you with our team."}]
        chat = [{"role": "assistant", "content":
                 "Noida has excellent metro connectivity."}]
        # Affirmative without an offer → not consent (could be anything).
        for msg in ("sure", "ok"):
            self.assertFalse(_consented_to_offer(msg, chat), msg)
        # Offer without a short affirmative → not consent.
        for msg in ("sure but maybe later", "surat", "what about noida",
                    "no thanks", ""):
            self.assertFalse(_consented_to_offer(msg, offer), msg)

    def test_bare_contact_info_is_consent(self):
        from apps.chatbots.services.chatbot_service import _bare_contact_info

        for msg in ("9876543210", "+91 98765 43210", "call me 98765-43210",
                    "meghna.iyer@gmail.com", "my email is m@x.co",
                    "reach me at (987) 654-3210"):
            self.assertTrue(_bare_contact_info(msg), msg)

    def test_bare_contact_info_never_matches_amounts(self):
        from apps.chatbots.services.chatbot_service import _bare_contact_info

        for msg in ("my budget is 5000000", "under 50 lakhs", "sector 128",
                    "pincode 201304", "₹ 5000000000", "rs 1234567890",
                    "3 bhk in noida", "", "x" * 200):
            self.assertFalse(_bare_contact_info(msg), msg)

    def test_decline_after_offer_detected(self):
        from apps.chatbots.services.chatbot_service import _declined_offer

        offer = [{"role": "assistant", "content":
                  "Would you like me to connect you with our team?"}]
        for msg in ("no", "nope", "nah", "not now", "no thanks", "later",
                    "not interested", "nahi", "noo"):
            self.assertTrue(_declined_offer(msg, offer), msg)
        # Not declines: after plain chat, or substantive replies.
        chat = [{"role": "assistant", "content": "Noida has 40 projects."}]
        self.assertFalse(_declined_offer("no", chat))
        for msg in ("no plots please", "not in noida", "tell me more"):
            self.assertFalse(_declined_offer(msg, offer), msg)

    def test_withdrawal_after_form_counts_as_decline(self):
        from apps.chatbots.services.chatbot_service import _declined_offer

        form_shown = [{"role": "assistant", "content":
                       "I've displayed a contact form for you to fill out. "
                       "Please share your details."}]
        for msg in ("stop", "cancel", "forget it", "dont want", "no",
                    "rehne do"):
            self.assertTrue(_declined_offer(msg, form_shown), msg)
        # Substantive follow-ups are NOT withdrawal.
        for msg in ("do you have 3 bhk", "what about gurugram"):
            self.assertFalse(_declined_offer(msg, form_shown), msg)

    def test_booking_offer_consent_routes_to_slot_picker(self):
        from apps.chatbots.services.chatbot_service import (
            _BOOKING_OFFER_RE,
            _consented_to_offer,
        )

        visit_offer = [{"role": "assistant", "content":
                        "Would you like me to arrange a site visit for you?"}]
        contact_offer = [{"role": "assistant", "content":
                          "I can connect you with our team for pricing."}]
        got = _consented_to_offer("sure", visit_offer)
        self.assertTrue(got and _BOOKING_OFFER_RE.search(got))     # → booking
        got2 = _consented_to_offer("sure", contact_offer)
        self.assertTrue(got2 and not _BOOKING_OFFER_RE.search(got2))  # → form

    def test_no_form_after_lead_captured(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        conv.visitor_metadata = {"lead_captured": True}
        conv.save(update_fields=["visitor_metadata"])
        result, ctx = self.call_tool(conv)
        self.assertTrue(result.get("already_captured"))
        self.assertIsNone(ctx.lead_request)
