"""Meta channel — webhook signature verification + payload parsing (DB-free)."""
import hashlib
import hmac

from django.test import SimpleTestCase, override_settings

from apps.chatbots.services import meta_client


class SignatureTests(SimpleTestCase):
    @override_settings(META_APP_SECRET="s3cr3t")
    def test_valid_signature_passes(self):
        body = b'{"object":"page"}'
        sig = "sha256=" + hmac.new(b"s3cr3t", body, hashlib.sha256).hexdigest()
        self.assertTrue(meta_client.verify_signature(body, sig))

    @override_settings(META_APP_SECRET="s3cr3t")
    def test_bad_signature_rejected(self):
        self.assertFalse(meta_client.verify_signature(b'{"object":"page"}', "sha256=deadbeef"))

    @override_settings(META_APP_SECRET="")
    def test_missing_secret_fails_closed(self):
        self.assertFalse(meta_client.verify_signature(b"{}", "sha256=whatever"))


class ParseTests(SimpleTestCase):
    def test_messenger_message(self):
        p = {"object": "page", "entry": [{"messaging": [
            {"sender": {"id": "P1"}, "recipient": {"id": "PAGE"}, "message": {"mid": "m1", "text": "hi"}}
        ]}]}
        ev = list(meta_client.iter_message_events(p))[0]
        self.assertEqual(ev["platform"], "messenger")
        self.assertEqual((ev["sender_id"], ev["recipient_id"], ev["text"]), ("P1", "PAGE", "hi"))
        self.assertFalse(ev["is_echo"])

    def test_instagram_echo_flagged(self):
        p = {"object": "instagram", "entry": [{"messaging": [
            {"sender": {"id": "I1"}, "recipient": {"id": "IGB"}, "message": {"mid": "m2", "text": "yo", "is_echo": True}}
        ]}]}
        ev = list(meta_client.iter_message_events(p))[0]
        self.assertEqual(ev["platform"], "instagram")
        self.assertTrue(ev["is_echo"])

    def test_non_message_events_skipped(self):
        p = {"object": "page", "entry": [{"messaging": [
            {"sender": {"id": "P1"}, "recipient": {"id": "PAGE"}, "delivery": {"mids": ["m"]}}
        ]}]}
        self.assertEqual(list(meta_client.iter_message_events(p)), [])
