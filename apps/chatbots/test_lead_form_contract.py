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

    def test_no_form_after_lead_captured(self):
        conv = Conversation.objects.create(chatbot=self.bot)
        conv.visitor_metadata = {"lead_captured": True}
        conv.save(update_fields=["visitor_metadata"])
        result, ctx = self.call_tool(conv)
        self.assertTrue(result.get("already_captured"))
        self.assertIsNone(ctx.lead_request)
