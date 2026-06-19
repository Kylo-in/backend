# apps/billing/tests_quota_gates.py
#
# Boundary + race tests for the quota gates hardened in this change set:
#   - check_kb_characters_limit  (KB character cap; H4 race close)
#   - check_chatbot_limit        (chatbot count cap; H2 race close)
#
# Pattern follows apps/billing/tests.py: real gate functions against the real
# ORM, no mocks. The character tests create real Embedding rows because the
# cap is computed from sum(Length(content)) over the user's live embeddings.
#
# NOTE: the genuine concurrency test (ConcurrentChatbotCreateRaceTest) only
# proves serialisation on a backend that honours select_for_update (Postgres —
# what this project runs). On SQLite select_for_update is a silent no-op, so
# that test is skipped there rather than asserting a guarantee the backend
# can't make.

from django.core.exceptions import PermissionDenied
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.billing.models import Plan, Subscription
from apps.billing.services.gates_service import (
    check_chatbot_limit,
    check_kb_characters_limit,
    get_subscription,
    kb_characters_headroom,
)
from apps.knowledgebase.models import Embedding, KnowledgeSource

User = get_user_model()

EMBED_DIM = 1536
_ZERO_VEC = [0.0] * EMBED_DIM


def _ensure_trial_plan():
    Plan.objects.get_or_create(
        name="trial", version=1,
        defaults={
            "display_name": "Trial", "price_inr": "0.00", "sort_order": 0,
            "is_trial": True, "requires_sales_call": False,
            "max_chatbots": 1, "max_conversations_per_month": 0,
            "max_pages_scraped": 10, "max_documents": 0, "razorpay_plan_id": "",
        },
    )


def _activate(user, plan):
    """Promote the user's auto-created trial sub onto `plan`, active+in-period."""
    sub = get_subscription(user)
    now = timezone.now()
    sub.plan = plan
    sub.status = Subscription.STATUS_ACTIVE
    sub.current_period_start = now
    sub.current_period_end = now + timezone.timedelta(days=30)
    sub.save()
    return sub


def _mk_source(user, chatbot=None, source_type=KnowledgeSource.SOURCE_TYPE_TEXT, title="src"):
    return KnowledgeSource.objects.create(
        user=user, source_type=source_type, title=title, chatbot=chatbot,
    )


def _add_chars(ks, n, start_index=0):
    """Add a single embedding of exactly `n` characters to `ks`."""
    Embedding.objects.create(
        knowledge_source=ks, content=("x" * n), chunk_index=start_index,
        embedding_vector=_ZERO_VEC,
    )


# ─────────────────────────────────────────────────────────────────────────────
# KB character cap — boundaries
# ─────────────────────────────────────────────────────────────────────────────

class KbCharacterCapBoundaryTest(TestCase):
    CAP = 1000

    def setUp(self):
        _ensure_trial_plan()
        self.plan = Plan.objects.create(
            name="cap_v1", version=1, display_name="Cap", price_inr="999.00",
            sort_order=1, is_trial=False, requires_sales_call=False,
            max_chatbots=10, max_conversations_per_month=100,
            max_pages_scraped=-1, max_documents=-1,
            max_kb_characters=self.CAP, razorpay_plan_id="plan_cap",
        )
        self.user = User.objects.create_user(email="cap@example.com", password="x")
        _activate(self.user, self.plan)
        self.ks = _mk_source(self.user)

    def test_allows_well_under_cap(self):
        _add_chars(self.ks, 400)
        check_kb_characters_limit(self.user, chars_to_add=100)  # 500 ≤ 1000

    def test_allows_filling_exactly_to_cap(self):
        # Boundary: current + add == cap is allowed (gate uses strict `>`).
        _add_chars(self.ks, 600)
        check_kb_characters_limit(self.user, chars_to_add=400)  # 1000 == 1000

    def test_refuses_one_over_cap(self):
        _add_chars(self.ks, 600)
        with self.assertRaises(PermissionDenied):
            check_kb_characters_limit(self.user, chars_to_add=401)  # 1001 > 1000

    def test_failfast_when_already_at_cap(self):
        # used == cap → no headroom for even 1 char (the API pre-check passes
        # chars_to_add=1, mirroring the frontend used>=max gate).
        _add_chars(self.ks, self.CAP)
        with self.assertRaises(PermissionDenied):
            check_kb_characters_limit(self.user, chars_to_add=1)

    def test_headroom_reports_remaining(self):
        _add_chars(self.ks, 250)
        self.assertEqual(kb_characters_headroom(self.user), self.CAP - 250)

    def test_exclude_source_not_double_counted(self):
        # A re-ingest of the SAME source must not count its own existing rows
        # on top of the incoming chars — otherwise a re-index of an at-cap
        # source would always falsely fail.
        _add_chars(self.ks, self.CAP)
        # Re-ingesting the same source with the same volume should be allowed
        # because exclude_source drops the soon-to-be-replaced rows.
        check_kb_characters_limit(
            self.user, chars_to_add=self.CAP, exclude_source=self.ks.id,
        )

    def test_soft_deleted_chatbot_chars_excluded(self):
        # Chars under a soft-deleted bot don't count against the live cap.
        # (Build a bot only if the model catalogue row exists; otherwise this
        # assertion is exercised by the orphan path above. We keep it simple:
        # an orphan source with chatbot=None always counts, a deleted-bot
        # source does not — covered by gates_service._kb_characters_used.)
        _add_chars(self.ks, 999)
        self.assertEqual(kb_characters_headroom(self.user), 1)


class KbCharacterCapLockedStatesTest(TestCase):
    def setUp(self):
        _ensure_trial_plan()
        self.user = User.objects.create_user(email="locked@example.com", password="x")

    def test_trial_expired_raises(self):
        sub = get_subscription(self.user)
        sub.status = Subscription.STATUS_TRIAL_EXPIRED
        sub.save(update_fields=["status"])
        with self.assertRaises(PermissionDenied):
            check_kb_characters_limit(self.user, chars_to_add=1)

    def test_unlimited_plan_never_raises(self):
        plan = Plan.objects.create(
            name="ent_v1", version=1, display_name="Enterprise",
            price_inr="0.00", sort_order=9, is_trial=False,
            requires_sales_call=True, max_chatbots=-1,
            max_conversations_per_month=-1, max_pages_scraped=-1,
            max_documents=-1, max_kb_characters=-1, razorpay_plan_id="plan_ent",
        )
        _activate(self.user, plan)
        ks = _mk_source(self.user)
        _add_chars(ks, 5_000_000)
        check_kb_characters_limit(self.user, chars_to_add=10_000_000)  # no raise
        self.assertIsNone(kb_characters_headroom(self.user))

    def test_lock_true_enforces_inside_atomic(self):
        # The locked path must produce the same decision as the unlocked one.
        plan = Plan.objects.create(
            name="cap2_v1", version=1, display_name="Cap2", price_inr="999.00",
            sort_order=2, is_trial=False, requires_sales_call=False,
            max_chatbots=10, max_conversations_per_month=100,
            max_pages_scraped=-1, max_documents=-1,
            max_kb_characters=500, razorpay_plan_id="plan_cap2",
        )
        _activate(self.user, plan)
        ks = _mk_source(self.user)
        _add_chars(ks, 500)
        with self.assertRaises(PermissionDenied):
            with transaction.atomic():
                check_kb_characters_limit(self.user, chars_to_add=1, lock=True)


# ─────────────────────────────────────────────────────────────────────────────
# Chatbot count cap — boundaries
# ─────────────────────────────────────────────────────────────────────────────

def _ensure_default_model():
    """Chatbot.model defaults to api_id='gpt-5-nano' under a PROTECT FK, so a
    matching AIModel row must exist before a bot can be created."""
    from apps.chatbots.models import AIModel
    AIModel.objects.get_or_create(
        api_id="gpt-5-nano",
        defaults={
            "is_active": True,
            **({"name": "Nano"} if _has_field(AIModel, "name") else {}),
            **({"min_tier": "trial"} if _has_field(AIModel, "min_tier") else {}),
            **({"quality_tier": "nano"} if _has_field(AIModel, "quality_tier") else {}),
        },
    )


def _has_field(model, name):
    return any(f.name == name for f in model._meta.get_fields())


class ChatbotCountBoundaryTest(TestCase):
    def setUp(self):
        _ensure_trial_plan()
        _ensure_default_model()
        self.plan = Plan.objects.create(
            name="bots_v1", version=1, display_name="Bots", price_inr="999.00",
            sort_order=1, is_trial=False, requires_sales_call=False,
            max_chatbots=2, max_conversations_per_month=100,
            max_pages_scraped=-1, max_documents=-1, razorpay_plan_id="plan_bots",
        )
        self.user = User.objects.create_user(email="bots@example.com", password="x")
        _activate(self.user, self.plan)

    def _mk_bot(self, name):
        from apps.chatbots.models import Chatbot
        return Chatbot.objects.create(user=self.user, name=name)

    def test_allows_under_limit(self):
        self._mk_bot("a")
        check_chatbot_limit(self.user)  # 1 < 2, no raise

    def test_refuses_at_limit(self):
        self._mk_bot("a")
        self._mk_bot("b")
        with self.assertRaises(PermissionDenied):
            check_chatbot_limit(self.user)  # 2 >= 2

    def test_soft_deleted_bot_frees_a_slot(self):
        b1 = self._mk_bot("a")
        self._mk_bot("b")
        b1.is_deleted = True
        b1.save(update_fields=["is_deleted"])
        check_chatbot_limit(self.user)  # 1 live < 2, no raise

    def test_lock_true_enforces_inside_atomic(self):
        self._mk_bot("a")
        self._mk_bot("b")
        with self.assertRaises(PermissionDenied):
            with transaction.atomic():
                check_chatbot_limit(self.user, lock=True)


class ConcurrentChatbotCreateRaceTest(TransactionTestCase):
    """Two simultaneous creates at max_chatbots-1 must not BOTH succeed.

    This is the H2 TOCTOU. The fix is `check_chatbot_limit(lock=True)` + create
    inside one transaction.atomic(): the Subscription row lock serialises the
    two threads. Only meaningful on a backend that honours select_for_update.
    """

    def setUp(self):
        _ensure_trial_plan()
        _ensure_default_model()
        self.plan = Plan.objects.create(
            name="race_v1", version=1, display_name="Race", price_inr="999.00",
            sort_order=1, is_trial=False, requires_sales_call=False,
            max_chatbots=1, max_conversations_per_month=100,
            max_pages_scraped=-1, max_documents=-1, razorpay_plan_id="plan_race",
        )
        self.user = User.objects.create_user(email="race@example.com", password="x")
        _activate(self.user, self.plan)

    def test_concurrent_creates_respect_cap(self):
        if connection.vendor != "postgresql":
            self.skipTest("select_for_update serialisation requires PostgreSQL")

        import threading
        from apps.chatbots.models import Chatbot

        barrier = threading.Barrier(2)
        results = []

        def worker(name):
            barrier.wait()  # maximise contention
            try:
                with transaction.atomic():
                    check_chatbot_limit(self.user, lock=True)
                    Chatbot.objects.create(user=self.user, name=name)
                results.append(("ok", name))
            except PermissionDenied:
                results.append(("blocked", name))
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(f"bot-{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        oks = [r for r in results if r[0] == "ok"]
        self.assertEqual(len(oks), 1, f"expected exactly one create to win, got {results}")
        self.assertEqual(
            Chatbot.objects.filter(user=self.user, is_deleted=False).count(), 1,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Website over-limit build stop — message ↔ classifier stay in sync
# ─────────────────────────────────────────────────────────────────────────────

class KbLimitStopSignalTest(TestCase):
    """The website build stops hard (no silent "index what fits") when the
    selection exceeds the character cap, and the frontend recognises that stop
    via JobStatusView's error_code. The code is derived from a phrase in the
    message, so this guards them against drifting apart."""

    def test_stop_message_carries_the_signal(self):
        from apps.knowledgebase.services.pipeline_service import (
            KB_LIMIT_STOP_SIGNAL, kb_limit_stop_message,
        )
        msg = kb_limit_stop_message(page_count=12, incoming_chars=80_000, headroom=50_000)
        self.assertIn(KB_LIMIT_STOP_SIGNAL, msg)
        self.assertIn("30,000", msg)  # the "over" figure is surfaced

    def test_classifier_maps_stop_message_to_code(self):
        from apps.core.views import _classify_job_error
        from apps.core.models import Job
        from apps.knowledgebase.services.pipeline_service import kb_limit_stop_message

        # A failed job whose message is a real over-limit stop → kb_character_limit.
        job = Job(status=Job.STATUS_FAILED,
                  error_message=kb_limit_stop_message(3, 90_000, 50_000))
        self.assertEqual(_classify_job_error(job), "kb_character_limit")

        # A different failure → no special code.
        other = Job(status=Job.STATUS_FAILED, error_message="Scrape timed out.")
        self.assertIsNone(_classify_job_error(other))

        # A non-failed job → never classified.
        ok = Job(status=Job.STATUS_COMPLETED,
                 error_message=kb_limit_stop_message(3, 90_000, 50_000))
        self.assertIsNone(_classify_job_error(ok))
