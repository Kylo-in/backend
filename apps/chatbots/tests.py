# apps/chatbots/tests.py
#
# Regression tests for the chatbots hardening pass:
#   • SSRF guard on website discovery (assert_public_url)
#   • input bounds on the chat serializer history field
#   • multi-tenant isolation (IDOR) on chatbot endpoints
#
# Run: python manage.py test apps.chatbots

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.chatbots.models import AIModel, Chatbot
from apps.chatbots.serializers import ChatMessageSerializer
from apps.chatbots.views.training_views import assert_public_url, UnsafeURLError

User = get_user_model()


class SSRFGuardTests(TestCase):
    """assert_public_url must block internal/private addresses (item 7)."""

    def test_blocks_loopback_and_localhost(self):
        for url in ("http://127.0.0.1", "http://127.0.0.1:8000/x", "https://localhost"):
            with self.assertRaises(UnsafeURLError):
                assert_public_url(url)

    def test_blocks_metadata_and_private_ranges(self):
        for url in ("http://169.254.169.254/latest/meta-data/",
                    "http://10.0.0.5", "http://192.168.1.1", "http://172.16.0.1"):
            with self.assertRaises(UnsafeURLError):
                assert_public_url(url)

    def test_allows_public_ip(self):
        # Literal public IP — resolves to itself, no DNS needed.
        try:
            assert_public_url("https://8.8.8.8")
        except UnsafeURLError:
            self.fail("Public IP should be allowed")

    def test_rejects_garbage(self):
        with self.assertRaises(UnsafeURLError):
            assert_public_url("not-a-url")


class ChatHistoryBoundTests(TestCase):
    """The client-supplied preview transcript is length-bounded (item 8)."""

    def test_history_over_limit_invalid(self):
        s = ChatMessageSerializer(
            data={"message": "hi", "preview": True,
                  "history": [{"role": "user", "content": "x"}] * 101},
            context={"request": None},
        )
        self.assertFalse(s.is_valid())
        self.assertIn("history", s.errors)

    def test_history_within_limit_field_ok(self):
        s = ChatMessageSerializer(
            data={"message": "hi", "preview": True,
                  "history": [{"role": "user", "content": "x"}] * 10},
            context={"request": None},
        )
        s.is_valid()
        self.assertNotIn("history", s.errors)


class ChatbotIsolationTests(TestCase):
    """A user must not read another account's chatbot (item 1 / IDOR)."""

    def setUp(self):
        # The Chatbot.model FK defaults to this api_id, so the row must exist.
        AIModel.objects.get_or_create(
            api_id=Chatbot.DEFAULT_MODEL_API_ID,
            defaults={"label": "Test Model", "min_tier": "trial", "quality_tier": "nano"},
        )
        self.owner = User.objects.create_user(
            email="owner@iso.test", password="x", is_active=True, full_name="Owner")
        self.other = User.objects.create_user(
            email="other@iso.test", password="x", is_active=True, full_name="Other")
        self.bot = Chatbot.objects.create(user=self.owner, name="Owner Bot")

    def test_identity_get_blocked_for_other_account(self):
        c = APIClient()
        c.force_authenticate(self.other)
        r = c.get(f"/api/v1/chatbots/chatbot/{self.bot.id}/identity/")
        self.assertIn(r.status_code, (403, 404))

    def test_identity_get_ok_for_owner(self):
        c = APIClient()
        c.force_authenticate(self.owner)
        r = c.get(f"/api/v1/chatbots/chatbot/{self.bot.id}/identity/")
        self.assertEqual(r.status_code, 200)
