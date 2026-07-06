"""
Tests for the book_meeting skill: the pure slot computation
(google_calendar.compute_slots), the Google Calendar auth-url endpoint
(auth + ownership), the widget book-slot endpoint's validation layer, and
the channel-adapter rendering of a meeting request.

All Google HTTP is either never reached (validation fails first) or mocked.

Run: python manage.py test apps.chatbots.test_book_meeting
"""
import asyncio
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from apps.chatbots.channels.adapters import ChannelAdapter, WidgetAdapter
from apps.chatbots.models import AIModel, ChannelConnection, Chatbot, Conversation
from apps.chatbots.services.google_calendar import compute_slots, slot_config
from apps.chatbots.tools import all_tool_keys, catalog
from apps.chatbots.tools.base import ToolContext
from apps.chatbots.tools.builtin import BookMeetingTool

User = get_user_model()

# Monday 2026-07-06 06:00 IST (00:30 UTC) — a fixed, tz-aware "now" so slot
# expectations are deterministic.
NOW = datetime(2026, 7, 6, 0, 30, tzinfo=dt_timezone.utc)

BASE_CFG = {
    "duration_min": 30,
    "days_ahead": 2,                 # Mon (today) + Tue + Wed
    "hours": {"start": "10:00", "end": "12:00"},
    "work_days": [0, 1],             # Mon + Tue only
    "timezone": "Asia/Kolkata",
    "min_notice_min": 120,
    "max_slots_per_day": 6,
}


class ComputeSlotsTests(SimpleTestCase):
    """compute_slots is a pure function — cover its business rules directly."""

    def test_basic_window_and_timezone(self):
        slots = compute_slots(BASE_CFG, [], now=NOW)
        # 10:00–12:00 at 30 min = 4/day × 2 work days (Wed excluded).
        self.assertEqual(len(slots), 8)
        self.assertTrue(slots[0]["start_iso"].startswith("2026-07-06T10:00:00"))
        self.assertIn("+05:30", slots[0]["start_iso"])       # config tz, not UTC
        self.assertEqual(slots[0]["time_label"], "10:00 AM")
        self.assertIn("Mon", slots[0]["day_label"])

    def test_work_days_excluded(self):
        days = {s["start_iso"][:10] for s in compute_slots(BASE_CFG, [], now=NOW)}
        self.assertEqual(days, {"2026-07-06", "2026-07-07"})  # never Wed 07-08

    def test_busy_overlap_excluded(self):
        # Busy 10:15–10:45 IST Monday overlaps BOTH the 10:00 and 10:30 slots.
        busy = [{"start": "2026-07-06T10:15:00+05:30", "end": "2026-07-06T10:45:00+05:30"}]
        slots = compute_slots(BASE_CFG, busy, now=NOW)
        monday = [s["start_iso"] for s in slots if s["start_iso"].startswith("2026-07-06")]
        self.assertEqual(len(monday), 2)                      # only 11:00 + 11:30 remain
        self.assertTrue(all("T11:" in s for s in monday))

    def test_busy_utc_and_z_suffix_parsed(self):
        # Same interval expressed in UTC with a Z suffix must still exclude.
        busy = [{"start": "2026-07-06T04:30:00Z", "end": "2026-07-06T05:00:00Z"}]  # 10:00–10:30 IST
        slots = compute_slots(BASE_CFG, busy, now=NOW)
        self.assertNotIn(
            "2026-07-06T10:00:00+05:30", [s["start_iso"] for s in slots],
        )

    def test_min_notice_excludes_near_slots(self):
        # Now = 09:00 IST Monday; 120 min notice → earliest 11:00 IST.
        now = datetime(2026, 7, 6, 3, 30, tzinfo=dt_timezone.utc)
        slots = compute_slots(BASE_CFG, [], now=now)
        monday = [s["start_iso"] for s in slots if s["start_iso"].startswith("2026-07-06")]
        self.assertEqual(len(monday), 2)
        self.assertTrue(monday[0].startswith("2026-07-06T11:00:00"))

    def test_max_slots_per_day_caps_output(self):
        cfg = dict(BASE_CFG, max_slots_per_day=1)
        slots = compute_slots(cfg, [], now=NOW)
        self.assertEqual(len(slots), 2)                       # 1 per work day


class MeetingAdapterTests(SimpleTestCase):
    """The widget renders a slot_picker; conversational channels render nothing."""

    REQ = {
        "slots": [{"start_iso": "2026-07-06T10:00:00+05:30",
                   "day_label": "Mon 06 Jul", "time_label": "10:00 AM",
                   "label": "Mon 06 Jul, 10:00 AM"}],
        "duration_min": 30, "title": "Pick a time", "need_email": True,
    }

    def test_widget_renders_slot_picker(self):
        out = WidgetAdapter().render_meeting_request(self.REQ)
        picker = out.get("slot_picker")
        self.assertIsNotNone(picker)
        self.assertEqual(picker["title"], "Pick a time")
        self.assertTrue(picker["need_email"])
        self.assertEqual(picker["slots"][0]["id"], "2026-07-06T10:00:00+05:30")
        self.assertEqual(picker["slots"][0]["day_label"], "Mon 06 Jul")

    def test_base_adapter_renders_nothing(self):
        self.assertEqual(ChannelAdapter().render_meeting_request(self.REQ), {})

    def test_registered_in_catalog_with_connection_hint(self):
        self.assertIn("book_meeting", all_tool_keys())
        entry = {c["key"]: c for c in catalog()}["book_meeting"]
        self.assertEqual(entry["name"], "Schedule meetings")
        self.assertEqual(entry["requires_connection"], "google_calendar")
        self.assertFalse(entry["baseline"])


def _mk_bot(user, **kw):
    AIModel.objects.get_or_create(
        api_id=Chatbot.DEFAULT_MODEL_API_ID,
        defaults={"label": "Test Model", "min_tier": "trial", "quality_tier": "nano"},
    )
    return Chatbot.objects.create(user=user, name="Bot", **kw)


@override_settings(
    GOOGLE_OAUTH_CLIENT_ID="cid.apps.googleusercontent.com",
    GOOGLE_OAUTH_CLIENT_SECRET="s3cr3t",
    GOOGLE_OAUTH_REDIRECT_URI="https://api.example.com/api/v1/chatbots/channels/google-calendar/callback/",
)
class AuthUrlEndpointTests(TestCase):
    URL = "/api/v1/chatbots/channels/google-calendar/auth-url/"

    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@gcal.test", password="x", is_active=True, full_name="Owner")
        self.other = User.objects.create_user(
            email="other@gcal.test", password="x", is_active=True, full_name="Other")
        self.bot = _mk_bot(self.owner)

    def test_requires_auth(self):
        r = APIClient().get(self.URL, {"chatbot_id": str(self.bot.id)})
        self.assertIn(r.status_code, (401, 403))

    def test_other_account_cannot_get_url(self):
        c = APIClient(); c.force_authenticate(self.other)
        r = c.get(self.URL, {"chatbot_id": str(self.bot.id)})
        self.assertEqual(r.status_code, 404)

    def test_owner_gets_signed_auth_url(self):
        c = APIClient(); c.force_authenticate(self.owner)
        r = c.get(self.URL, {"chatbot_id": str(self.bot.id)})
        self.assertEqual(r.status_code, 200)
        url = r.json()["auth_url"]
        self.assertIn("accounts.google.com/o/oauth2/v2/auth", url)
        self.assertIn("state=", url)
        self.assertIn("access_type=offline", url)
        self.assertIn("prompt=consent", url)

    def test_missing_chatbot_id_is_400(self):
        c = APIClient(); c.force_authenticate(self.owner)
        self.assertEqual(c.get(self.URL).status_code, 400)

    @override_settings(GOOGLE_OAUTH_CLIENT_ID="")
    def test_unconfigured_server_is_400_with_message(self):
        c = APIClient(); c.force_authenticate(self.owner)
        r = c.get(self.URL, {"chatbot_id": str(self.bot.id)})
        self.assertEqual(r.status_code, 400)
        self.assertIn("GOOGLE_OAUTH_CLIENT_ID", r.json()["detail"])


class BookSlotEndpointTests(TestCase):
    """Validation layer of POST /widget/<token>/book-slot/ — everything here
    fails before any Google HTTP call, so no mocking is required."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@slot.test", password="x", is_active=True, full_name="Owner")
        self.bot = _mk_bot(self.owner, is_embed_enabled=True)
        self.url = f"/api/v1/chatbots/widget/{self.bot.embed_token}/book-slot/"

    def _post(self, url, body):
        return self.client.post(url, body, content_type="application/json")

    def test_bad_token_is_404(self):
        r = self._post("/api/v1/chatbots/widget/not-a-real-token/book-slot/",
                       {"start_iso": "2026-07-06T10:00:00+05:30", "email": "a@b.co"})
        self.assertEqual(r.status_code, 404)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_missing_start_iso_is_400(self):
        r = self._post(self.url, {"email": "a@b.co"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("start_iso", r.json()["missing"])

    def test_invalid_email_is_400(self):
        r = self._post(self.url, {"start_iso": "2026-07-06T10:00:00+05:30",
                                  "email": "not-an-email"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("email", r.json()["missing"])

    def test_unknown_email_is_400(self):
        # No email in the body and no conversation to recover one from.
        r = self._post(self.url, {"start_iso": "2026-07-06T10:00:00+05:30"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("email", r.json()["missing"])

    def test_no_calendar_connection_is_400(self):
        r = self._post(self.url, {"start_iso": "2026-07-06T10:00:00+05:30",
                                  "email": "a@b.co"})
        self.assertEqual(r.status_code, 400)


_GCAL = "apps.chatbots.services.google_calendar"


class BookSlotBookingTests(TestCase):
    """Booking + double-book handling with all Google HTTP mocked."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@happy.test", password="x", is_active=True, full_name="Owner")
        self.bot = _mk_bot(self.owner, is_embed_enabled=True)
        self.conn = ChannelConnection.objects.create(
            chatbot=self.bot,
            platform=ChannelConnection.PLATFORM_GOOGLE_CALENDAR,
            external_id="cal@happy.test", external_name="cal@happy.test",
            access_token="refresh-token", metadata={"calendar_id": "primary"},
        )
        self.conv = Conversation.objects.create(
            chatbot=self.bot, session_id="s1", source=Conversation.SOURCE_WIDGET)
        self.url = f"/api/v1/chatbots/widget/{self.bot.embed_token}/book-slot/"
        # A start time the endpoint's own recompute will accept.
        self.slot = compute_slots(slot_config({}), [])[0]

    def _post(self, body):
        return self.client.post(self.url, body, content_type="application/json")

    def test_books_saves_message_and_lead(self):
        with patch(f"{_GCAL}.refresh_access_token", return_value="at"), \
             patch(f"{_GCAL}.get_busy", return_value=[]), \
             patch(f"{_GCAL}.create_event",
                   return_value={"ok": True, "id": "ev1", "htmlLink": "https://cal/ev1"}) as ce:
            r = self._post({"conversation_id": str(self.conv.id),
                            "start_iso": self.slot["start_iso"],
                            "name": "Vis Itor", "email": "vis@itor.test"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertIn("✅ Booked for", body["message"])
        self.assertIn("vis@itor.test", body["message"])
        # Event created with the visitor as attendee.
        self.assertEqual(ce.call_args.kwargs.get("attendee_email"), "vis@itor.test")
        # Assistant confirmation persisted + meeting stamped on the conversation.
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.visitor_metadata["meeting"]["event_link"], "https://cal/ev1")
        self.assertTrue(self.conv.messages.filter(role="assistant").exists())
        # Booking is also a lead.
        from apps.flows.models import LeadCapture
        lead = LeadCapture.objects.filter(chatbot=self.bot).first()
        self.assertIsNotNone(lead)
        self.assertEqual(lead.email, "vis@itor.test")

    def test_taken_slot_returns_refreshed_picker(self):
        # The clicked slot is busy on recompute → "taken" + fresh slots.
        busy = [{"start": self.slot["start_iso"], "end": self.slot["end_iso"]}]
        with patch(f"{_GCAL}.refresh_access_token", return_value="at"), \
             patch(f"{_GCAL}.get_busy", return_value=busy), \
             patch(f"{_GCAL}.create_event") as ce:
            r = self._post({"conversation_id": str(self.conv.id),
                            "start_iso": self.slot["start_iso"],
                            "email": "vis@itor.test"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["reason"], "taken")
        self.assertTrue(body["slot_picker"]["slots"])
        self.assertNotIn(
            self.slot["start_iso"],
            [s["start_iso"] for s in body["slot_picker"]["slots"]],
        )
        ce.assert_not_called()


class BookMeetingToolTests(TestCase):
    """The tool degrades gracefully when the bot has no calendar connected."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="owner@tool.test", password="x", is_active=True, full_name="Owner")
        self.bot = _mk_bot(self.owner)

    def test_no_connection_returns_apology_note(self):
        ctx = ToolContext(chatbot=self.bot, user_message="book a demo", channel="widget")
        result = asyncio.run(BookMeetingTool().execute({}, ctx))
        self.assertFalse(result["available"])
        self.assertEqual(result["reason"], "not_connected")
        self.assertIn("Apologize", result["note"])
        self.assertIsNone(ctx.meeting_request)   # no picker without a calendar
