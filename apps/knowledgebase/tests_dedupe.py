# apps/knowledgebase/tests_dedupe.py
#
# Account-wide source de-dupe: identity, the (user, content_key) unique
# constraint, the reuse-on-add helper, and the merge service. Requires the
# real DB (pgvector) — runs in CI, not the stdlib-only tests_identity.py.
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from apps.chatbots.models import Chatbot
from apps.knowledgebase.identity import website_key, document_key, text_key, normalize_url
from apps.knowledgebase.models import (
    KnowledgeSource, ChatbotSourceAttachment, Embedding, EMBED_DIM,
)
from apps.knowledgebase.services.library_service import (
    find_existing_source, attach_source, reuse_if_exists,
)
from apps.knowledgebase.services.dedupe_service import merge_account_duplicates

User = get_user_model()
ZERO_VEC = [0.0] * EMBED_DIM


def _src(user, key, source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE, title="s"):
    return KnowledgeSource.objects.create(
        user=user, source_type=source_type, title=title, content_key=key,
    )


def _emb(ks, n, idx=0):
    Embedding.objects.create(
        knowledge_source=ks, content="x" * n, chunk_index=idx, embedding_vector=ZERO_VEC,
    )


class NormalizationTests(SimpleTestCase):
    def test_variants_collapse(self):
        self.assertEqual(
            website_key("http://www.Example.com/"), website_key("https://example.com")
        )

    def test_path_significant(self):
        self.assertNotEqual(
            website_key("https://example.com/a"), website_key("https://example.com/b")
        )


class IdentityConstraintTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user(email="c@example.com", password="x")

    def test_duplicate_key_rejected(self):
        _src(self.u, website_key("https://example.com"))
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                _src(self.u, website_key("https://www.example.com/"))

    def test_null_keys_allowed_multiple(self):
        _src(self.u, None)
        _src(self.u, None)  # NULLs are distinct — no violation
        self.assertEqual(KnowledgeSource.objects.filter(user=self.u).count(), 2)

    def test_same_key_different_accounts_ok(self):
        other = User.objects.create_user(email="d@example.com", password="x")
        k = document_key("a" * 64)
        _src(self.u, k, source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT)
        _src(other, k, source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT)  # different user, fine


class ReuseTests(TestCase):
    def setUp(self):
        self.u = User.objects.create_user(email="r@example.com", password="x")
        self.bot_a = Chatbot.objects.create(user=self.u, name="A")
        self.bot_b = Chatbot.objects.create(user=self.u, name="B")
        self.key = text_key("z" * 64)
        self.src = _src(self.u, self.key, source_type=KnowledgeSource.SOURCE_TYPE_TEXT)

    def test_find_existing(self):
        self.assertEqual(find_existing_source(self.u, self.key), self.src)
        self.assertIsNone(find_existing_source(self.u, "web:nope"))
        self.assertIsNone(find_existing_source(self.u, None))

    def test_reuse_attaches_and_is_idempotent(self):
        got = reuse_if_exists(self.u, self.bot_a, self.key, by_user=self.u)
        self.assertEqual(got, self.src)
        reuse_if_exists(self.u, self.bot_a, self.key, by_user=self.u)  # again
        self.assertEqual(
            ChatbotSourceAttachment.objects.filter(chatbot=self.bot_a, source=self.src).count(), 1
        )

    def test_reuse_reactivates_paused(self):
        att, _ = attach_source(self.src, self.bot_a, by_user=self.u)
        att.is_active = False
        att.save(update_fields=["is_active"])
        reuse_if_exists(self.u, self.bot_a, self.key, by_user=self.u)
        att.refresh_from_db()
        self.assertTrue(att.is_active)

    def test_one_source_two_bots(self):
        reuse_if_exists(self.u, self.bot_a, self.key, by_user=self.u)
        reuse_if_exists(self.u, self.bot_b, self.key, by_user=self.u)
        self.assertEqual(KnowledgeSource.objects.filter(user=self.u, content_key=self.key).count(), 1)
        self.assertEqual(self.src.attachments.count(), 2)


class MergeTests(TransactionTestCase):
    """Merge needs duplicate (user, content_key) rows, which the unique
    constraint normally forbids — so we drop it for the test and restore it."""

    def setUp(self):
        with connection.cursor() as c:
            c.execute("ALTER TABLE knowledge_sources DROP CONSTRAINT IF EXISTS uniq_source_identity_per_account")
        self.u = User.objects.create_user(email="m@example.com", password="x")
        self.bot_a = Chatbot.objects.create(user=self.u, name="A")
        self.bot_b = Chatbot.objects.create(user=self.u, name="B")

    def tearDown(self):
        with connection.cursor() as c:
            c.execute(
                "ALTER TABLE knowledge_sources ADD CONSTRAINT uniq_source_identity_per_account "
                "UNIQUE (user_id, content_key)"
            )

    def test_merge_repoints_attachments_and_frees_chars(self):
        key = website_key("https://dup.com")
        survivor = _src(self.u, key, title="survivor")
        loser = _src(self.u, key, title="loser")
        _emb(survivor, 100)
        _emb(loser, 40)
        attach_source(survivor, self.bot_a, by_user=self.u)
        attach_source(loser, self.bot_b, by_user=self.u)

        report = merge_account_duplicates(owner=self.u, apply=True)

        self.assertEqual(report["merged_sources"], 1)
        self.assertEqual(report["chars_freed"], 40)
        # Only the survivor remains, now attached to BOTH bots.
        remaining = KnowledgeSource.objects.filter(user=self.u, content_key=key)
        self.assertEqual(remaining.count(), 1)
        self.assertEqual(remaining.first().id, survivor.id)
        self.assertEqual(
            set(survivor.attachments.values_list("chatbot_id", flat=True)),
            {self.bot_a.id, self.bot_b.id},
        )

    def test_divergent_group_flagged_not_merged(self):
        key = website_key("https://big.com")
        a = _src(self.u, key, title="big")
        b = _src(self.u, key, title="tiny")
        _emb(a, 1000)
        _emb(b, 10)  # >50% smaller -> manual review, no merge

        report = merge_account_duplicates(owner=self.u, apply=True)

        self.assertEqual(report["merged_sources"], 0)
        self.assertEqual(report["flagged_groups"], 1)
        self.assertEqual(KnowledgeSource.objects.filter(user=self.u, content_key=key).count(), 2)
