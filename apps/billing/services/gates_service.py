# apps/billing/services/gates_service.py
"""
Feature gates for billing enforcement.

Trial state:
  - trial         → can create/edit chatbots; 50 total messages on Nano AI
                    (7-day preview of Free; tracked on Subscription.trial_messages_used)
  - trial_expired → ALL chatbot usage BLOCKED (create, edit, AND chat) until purchase

Paid state:
  - active/paused → full access per plan limits
  - halted        → payment failed; chatbot create BLOCKED; existing bots keep working
                    until period_end, then fully blocked
  - cancelled     → access until current_period_end, then trial_expired-like lockout
"""
import logging
import os
from datetime import timedelta
from django.core.exceptions import PermissionDenied
from django.db import models as db_models, transaction, IntegrityError
from django.utils import timezone

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_subscription(user):
    """
    Get or create a trial subscription for the user.
    Called on every gate check — also auto-expires the trial if time is up.

    Concurrency: the first request after signup is a race. Two simultaneous
    gate checks both read DoesNotExist and both try to insert a Subscription,
    one of which dies on the OneToOneField uniqueness constraint. We
    serialise the insert inside a transaction and treat an IntegrityError
    as "someone else won the race" — fetch their row instead.
    """
    from django.conf import settings
    from apps.billing.models import Subscription, Plan

    try:
        sub = user.subscription
    except Subscription.DoesNotExist:
        # New signups land on the standing FREE plan (active, no time limit) —
        # the 7-day trial has been retired. Free enforces its own plan limits
        # via get_effective_plan like any active plan.
        free_plan = (
            Plan.objects.filter(is_free=True, is_active=True).first()
            # Fallback to the legacy trial plan only if Free isn't seeded yet,
            # so a half-migrated environment never 500s on signup.
            or Plan.objects.filter(is_trial=True, is_active=True).first()
        )
        if not free_plan:
            raise RuntimeError("No active free plan found. Run: python manage.py seed_plans")
        try:
            with transaction.atomic():
                sub = Subscription.objects.create(
                    user=user,
                    plan=free_plan,
                    status=Subscription.STATUS_ACTIVE,
                    current_period_start=timezone.now(),
                )
        except IntegrityError:
            # Lost the race — another concurrent request inserted first.
            sub = Subscription.objects.get(user=user)
        return sub

    # No-op for active/free; still expires any legacy trial rows that linger.
    sub.check_trial_expiry()
    return sub


def _add_months(d, n=1):
    """Add `n` calendar months to a date, clamping the day to the target
    month's length (e.g. Jan 31 + 1mo → Feb 28/29)."""
    import calendar
    from datetime import date as _date
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return _date(y, m, day)


def ensure_usage_period(user, sub):
    """Lazily roll the monthly conversation-usage window for EVERY plan.

    The window is anchored to the subscription's join/activation date
    (current_period_start), so it resets on that day-of-month each month. When
    the anniversary passes we zero the counter and advance the anchor. No cron
    needed — the rollover lands on the next access after the reset date (the
    dashboard polls subscription status, so it's effectively automatic).

    Returns the up-to-date UsageTracker.
    """
    from apps.billing.models import UsageTracker
    from django.utils import timezone as tz

    today = tz.now().date()
    ut = UsageTracker.objects.filter(user=user).first()
    if ut is None:
        anchor = (
            sub.current_period_start.date() if sub.current_period_start
            else (sub.created_at.date() if getattr(sub, "created_at", None) else today)
        )
        if anchor > today:
            anchor = today
        ut, _ = UsageTracker.objects.get_or_create(
            user=user, defaults={"period_start": anchor, "messages_used": 0}
        )

    rolled = False
    end = _add_months(ut.period_start, 1)
    while today >= end:
        ut.period_start = end
        end = _add_months(ut.period_start, 1)
        rolled = True
    if rolled:
        ut.messages_used = 0
        ut.save(update_fields=["period_start", "messages_used", "updated_at"])
    return ut


def usage_reset_date(user, sub):
    """The next date the conversation counter resets (anchor + 1 month)."""
    ut = ensure_usage_period(user, sub)
    return _add_months(ut.period_start, 1)


def lock_subscription(user):
    """Acquire a row-level write lock on the user's Subscription.

    MUST be called inside a `transaction.atomic()` block — the lock is held
    until that transaction commits. This is the serialisation point for every
    quota-gated write (chatbot create, KB ingestion): a second concurrent
    request for the SAME user blocks here until the first commits, then reads
    the post-commit totals, so two requests can never both pass a check at the
    cap boundary (closes the H2 / H4 TOCTOU races).

    Returns the locked, trial-expiry-refreshed Subscription. We `get_subscription`
    first so a brand-new user's trial row exists before we try to lock it.
    """
    from apps.billing.models import Subscription
    get_subscription(user)  # ensure the row exists (auto-creates trial)
    sub = Subscription.objects.select_for_update().get(user=user)
    sub.check_trial_expiry()
    return sub


def _require_not_locked(sub, action="perform this action"):
    """
    Raises PermissionDenied if the subscription state blocks create/edit actions.
    'halted' blocks new creation but not editing of existing bots.
    """
    if sub.status in (sub.STATUS_TRIAL_EXPIRED, sub.STATUS_EXPIRED):
        raise PermissionDenied(
            "Your trial has ended. Please choose a plan to continue."
        )
    if sub.status == sub.STATUS_HALTED:
        raise PermissionDenied(
            "Your payment failed and your subscription is on hold. "
            "Please update your payment method to continue."
        )
    # cancelled-but-within-period is fine — get_effective_plan handles it


def _require_chatbot_usage_allowed(sub):
    """
    Raises PermissionDenied if the user is NOT allowed to USE (chat with)
    any chatbot — regardless of whether they created it or not.

    Blocking conditions (zero-leakage policy):
      - trial_expired / expired  → hard block; must upgrade
      - halted                   → payment failed; block all usage
      - cancelled + period_end passed → block all usage

    Allowed conditions:
      - trial (active, messages remaining)  → allow
      - active / paused                     → allow
      - cancelled + still within period_end → allow
    """
    # Expired / cancelled-past-period → hard block
    if sub.status in (sub.STATUS_TRIAL_EXPIRED, sub.STATUS_EXPIRED):
        raise PermissionDenied(
            "Your free trial has expired. Please upgrade to keep using your chatbots."
        )

    if sub.status == sub.STATUS_HALTED:
        raise PermissionDenied(
            "Your subscription is on hold due to a failed payment. "
            "Please update your payment method to restore access."
        )

    if sub.status == sub.STATUS_CANCELLED:
        # Grace period: allow until current_period_end
        if sub.current_period_end and timezone.now() > sub.current_period_end:
            raise PermissionDenied(
                "Your subscription has ended. Please renew to continue using your chatbots."
            )

    # Trial active: check message balance
    if sub.is_on_trial:
        if sub.trial_messages_remaining <= 0:
            raise PermissionDenied(
                "You've used all your trial messages. "
                "Please upgrade to keep chatting."
            )


# ─────────────────────────────────────────────────────────────────────────────
# Public gate functions
# ─────────────────────────────────────────────────────────────────────────────

def check_can_create_or_edit_chatbot(user):
    """
    Blocks chatbot creation AND editing when trial is expired or subscription halted.
    Call this in chatbot create + update views.
    """
    sub = get_subscription(user)
    _require_not_locked(sub)


def check_chatbot_usage_allowed(user):
    """
    Zero-leakage gate: blocks ALL chatbot message usage when the user's
    subscription is in any blocking state (trial expired, halted, cancelled+past period).

    Call this at EVERY message entry point:
      - ChatbotChatView (dashboard internal chat)
      - widget_send_message (REST widget fallback)
      - WidgetChatConsumer.connect + handle_message (WebSocket)
    """
    sub = get_subscription(user)
    _require_chatbot_usage_allowed(sub)


def check_chatbot_usage_allowed_for_owner(chatbot_owner_user):
    """
    Convenience wrapper: given the OWNER of the chatbot (not the visitor),
    checks if that owner's subscription allows the chatbot to serve messages.
    Used in public/widget endpoints where the visitor is anonymous.
    """
    sub = get_subscription(chatbot_owner_user)
    _require_chatbot_usage_allowed(sub)


def check_chatbot_limit(user, lock=False):
    """
    Checks both the lock state AND the plan's chatbot count limit.
    Call this only on chatbot CREATION (not editing).

    Pass `lock=True` from inside a `transaction.atomic()` block to serialise
    concurrent creates for this user on the Subscription row — the count read
    below then reflects any create that committed first, so N concurrent POSTs
    at N-1 of N can no longer all succeed (H2).
    """
    sub = lock_subscription(user) if lock else get_subscription(user)
    _require_not_locked(sub)

    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("No active plan. Please subscribe to create chatbots.")

    if plan.max_chatbots == -1:
        return  # unlimited

    # `is_active=False` is also set when a user pauses a bot — counting only
    # active rows would let users dodge the cap by pausing old bots. The
    # right tombstone field is `is_deleted` (soft-delete).
    current = user.chatbots.filter(is_deleted=False).count()
    if current >= plan.max_chatbots:
        raise PermissionDenied(
            f"Your {plan.display_name} plan allows {plan.max_chatbots} chatbot(s). "
            "Upgrade to add more."
        )


def check_message_limit(user):
    """
    Conversation-based quota check (NOT raw messages).

    A "conversation" matches what Chatbase / chatbot.com count: one
    visitor thread, regardless of how many back-and-forth messages it
    contains. The counter (`UsageTracker.messages_used`, kept under its
    historical column name for migration safety) is incremented exactly
    once per Conversation row created — see
    `increment_conversation_count`. With ~6 messages per conversation
    on average, switching from per-message to per-conversation
    accounting prevents users hitting the cap ~6× too early.

    For trial users we still use `trial_messages_remaining` as the
    budget, but it is also incremented per conversation now.
    """
    sub = get_subscription(user)

    # Trial: use trial balance
    if sub.is_on_trial:
        if sub.trial_messages_remaining <= 0:
            raise PermissionDenied(
                "You've used all your trial conversations. "
                "Choose a plan to keep chatting."
            )
        return

    # Trial expired or no plan: block messages too
    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("Your trial has ended. Please subscribe to continue.")

    if plan.max_conversations_per_month == -1:
        return  # unlimited

    # Roll the monthly window first so a new period's quota is available the
    # moment the reset date passes.
    usage = ensure_usage_period(user, sub)
    if usage and usage.messages_used >= plan.max_conversations_per_month:
        raise PermissionDenied(
            f"You've used all {plan.max_conversations_per_month:,} conversations for this month. "
            "Upgrade your plan for more."
        )


def increment_conversation_count(user, is_new_conversation: bool):
    """
    Conversation-counter increment. The contract is:

        is_new_conversation=True  → bump the counter by 1
        is_new_conversation=False → no-op

    Callers determine `is_new_conversation` from the request — the
    dashboard and widget code paths both know whether they just
    `created` a Conversation row or attached to an existing one via
    `conversation_id`. Counting on creation (rather than on every
    message) is how Chatbase / chatbot.com / Intercom measure usage and
    is what `max_conversations_per_month` is denominated in.
    """
    if not is_new_conversation:
        return

    from apps.billing.models import UsageTracker
    from django.utils import timezone as tz

    sub = get_subscription(user)

    if sub.is_on_trial:
        # Atomic increment (F-expression) so concurrent new conversations can't
        # lose updates and under-count trial usage (matches the paid path below).
        type(sub).objects.filter(pk=sub.pk).update(
            trial_messages_used=db_models.F("trial_messages_used") + 1,
            updated_at=tz.now(),
        )
        return

    # Roll the monthly window (creates the tracker anchored to the join date if
    # absent, and resets the counter if the reset date has passed) BEFORE we
    # increment, so the bump always lands in the current period.
    ensure_usage_period(user, sub)
    UsageTracker.objects.filter(user=user).update(
        messages_used=db_models.F("messages_used") + 1
    )


def increment_message_count(user, is_new_conversation: bool = False):
    """
    Backward-compat shim. Existing call sites that haven't been updated
    to pass `is_new_conversation` will be a no-op (default False), so
    they stop double-counting raw messages. New code should call
    `increment_conversation_count` directly with an explicit flag.
    """
    increment_conversation_count(user, is_new_conversation)


def _document_count(user) -> int:
    """
    Single source of truth for the user's current document count.

    Sources owned by a SOFT-DELETED chatbot do not count against the limit:
    the user deleted that bot, so its documents must not eat into the quota
    of the bots they still have. `.exclude(chatbot__is_deleted=True)` keeps
    rows where chatbot IS NULL (orphans) — those are reaped by the
    abandoned-crawl TTL job, not double-penalised here.
    """
    from apps.knowledgebase.models import KnowledgeSource
    return KnowledgeSource.objects.filter(
        user=user,
        source_type=KnowledgeSource.SOURCE_TYPE_DOCUMENT,
    ).exclude(chatbot__is_deleted=True).count()


def _page_count(user) -> int:
    """
    Single source of truth for the user's current crawled-page count.

    Pages belonging to a SOFT-DELETED chatbot are excluded — same rationale
    as `_document_count`: a deleted bot must not consume the page quota of
    the bots the user still has.
    """
    from apps.knowledgebase.models import CrawledPage
    return CrawledPage.objects.filter(
        crawl__knowledge_source__user=user,
        status="success",
    ).exclude(crawl__knowledge_source__chatbot__is_deleted=True).count()


# Pricing describes each plan's KB allowance as "~N pages", derived as
# max_kb_characters / CHARS_PER_PAGE. Keep this in sync with the frontend
# (SubscriptionSection shows `chars / 2000`). Characters are the REAL bound;
# pages is an estimate for the discovery UI.
CHARS_PER_PAGE = 2000


def page_limit_info(user, chatbot=None) -> dict:
    """How many more pages the user can add — for the discovery UI.

    The binding KB limit on every paid plan is CHARACTERS, account-wide and
    shared across all agents (`max_pages_scraped` is a legacy belt-and-
    suspenders cap, usually -1). So "pages you can still add" is derived from
    the remaining character budget (chars / CHARS_PER_PAGE — the SAME estimate
    the pricing page shows), then bounded by any explicit page cap and the
    per-build safety backstop. This is an ESTIMATE surfaced upfront; the exact
    limit is enforced by the character gate at build time.

    Earlier this returned the raw per-build backstop (10000) for any plan whose
    `max_pages_scraped` was -1 — which is why a Growth user (10M chars ≈ 5,000
    pages) saw a bogus "10000". `remaining` is always a concrete integer so the
    client can show + enforce it.
    """
    build_cap = int(os.getenv("KYLO_MAX_URLS_PER_BUILD", "10000"))

    sub = get_subscription(user)
    plan = sub.get_effective_plan() if sub else None
    char_cap = getattr(plan, "max_kb_characters", None) if plan else None
    page_cap = getattr(plan, "max_pages_scraped", None) if plan else None

    # 1) Pages the remaining CHARACTER budget can hold (account-wide, the real
    #    limit). -1/None = unlimited characters (Enterprise).
    if char_cap is None or char_cap == -1:
        chars_used = 0
        char_pages = build_cap
        approx = False
    else:
        chars_used = _kb_characters_used(user)
        char_pages = max(0, (char_cap - chars_used) // CHARS_PER_PAGE)
        approx = True

    # 2) Legacy explicit page cap, if the plan sets a finite one (rare).
    if page_cap is None or page_cap == -1:
        page_pages = build_cap
    else:
        page_pages = max(0, page_cap - _page_count(user))

    remaining = min(char_pages, page_pages, build_cap)
    return {
        "remaining": remaining,     # concrete integer the UI shows/enforces
        "unlimited": False,
        "approx": approx,           # True → chars→pages estimate (show "~N")
        "shared": True,             # KB quota is account-wide across agents
        "char_cap": char_cap,
        "chars_used": chars_used,
        "chars_per_page": CHARS_PER_PAGE,
        "page_cap": page_cap,
        "per_build_cap": build_cap,
        # Back-compat aliases for any existing reader.
        "cap": char_cap if char_cap not in (None, -1) else -1,
        "used": chars_used,
    }


def check_documents_limit(user, documents_to_add: int = 1):
    """
    Checks uploaded document count against the active plan's max_documents.
    Documents and crawled pages are separate caps because they correspond to
    different ingest pipelines and pricing tiers.

    Trial plans default to max_documents=0 — a hard "no docs on trial"
    policy. Paid plans use a per-tier cap; once reached, the user must
    delete an existing source to free room OR upgrade.
    """
    sub = get_subscription(user)
    _require_not_locked(sub)

    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("No active plan. Please subscribe to upload documents.")

    if plan.max_documents == -1:
        return

    current = _document_count(user)
    if current + documents_to_add > plan.max_documents:
        if plan.max_documents == 0:
            raise PermissionDenied(
                "Document uploads aren't included in your current plan. "
                "Upgrade to add documents."
            )
        raise PermissionDenied(
            f"You've reached the {plan.max_documents}-document limit on the "
            f"{plan.display_name} plan. Delete an existing document to free "
            "room, or upgrade for more."
        )


def _kb_characters_used(user, exclude_source=None) -> int:
    """Total characters stored across every source this ACCOUNT owns.

    Library model ("train once, use everywhere"): a source is account-owned and
    counts against the character budget ONCE, regardless of how many bots it's
    attached to — or whether it's attached at all. Detaching or deleting a bot
    never frees quota (the source stays in the Library, story 19/22); only
    deleting the SOURCE does. So we sum over the user's sources and do NOT
    subtract sources whose (legacy) bot was soft-deleted — those are just
    unattached library sources now, and they still occupy the budget.

    Dedupe makes this exact: merging duplicate sources deletes the losers'
    embeddings, so freed characters show up here immediately.

    Computed on demand — fine at V1 volumes; if this gets hot we denormalise
    onto UsageTracker later.

    `exclude_source` (a KnowledgeSource id) drops that source's existing
    embeddings from the total. The build pipelines pass their own source id
    when re-ingesting: a rebuild replaces that source's embeddings (the old
    rows are purged in _finalize AFTER this gate runs), so counting both the
    old rows AND the incoming chars_to_add would double-charge the source
    against its own cap and falsely block a re-crawl.
    """
    from apps.knowledgebase.models import Embedding
    from django.db.models import Sum
    from django.db.models.functions import Length
    qs = Embedding.objects.filter(knowledge_source__user=user)
    if exclude_source is not None:
        qs = qs.exclude(knowledge_source_id=exclude_source)
    total = qs.aggregate(t=Sum(Length("content")))["t"]
    return int(total or 0)


def check_kb_characters_limit(user, chars_to_add: int = 0, exclude_source=None, lock=False):
    """Refuse ingestion that would push the user past their KB character cap.

    Called from the three knowledge pipelines (website / document / text)
    BEFORE they commit a batch of Embedding rows. The pipeline catches the
    PermissionDenied, marks the Job as FAILED with the message, and surfaces
    it to the user — so a customer who tries to ingest 3M characters on a 2M
    plan sees a clear "upgrade or trim" message instead of partial-save chaos.

    The character cap is account-wide, so it already spans every knowledge
    source the user has (multiple websites, documents, text snippets). Pass
    `exclude_source` = the source being (re)built so its soon-to-be-replaced
    embeddings aren't counted on top of `chars_to_add`.

    Pass `lock=True` from inside a `transaction.atomic()` block AND keep the
    embedding `bulk_create` in that same transaction: the Subscription row
    lock serialises concurrent ingestions for this user, so the
    aggregate-and-check below sees every batch that committed first and two
    near-boundary ingestions can no longer both pass (H4). `chars_to_add=0`
    + `lock=False` is a cheap "is the KB already full?" pre-flight gate for
    API entry points.

    -1 on the plan = unlimited (Enterprise). Locked-out states inherit the
    standard "no active plan" error from _require_not_locked.
    """
    sub = lock_subscription(user) if lock else get_subscription(user)
    _require_not_locked(sub)

    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("No active plan. Please subscribe to ingest content.")

    cap = getattr(plan, "max_kb_characters", None)
    if cap is None or cap == -1:
        return

    current = _kb_characters_used(user, exclude_source=exclude_source)
    if current + chars_to_add > cap:
        remaining = max(0, cap - current)
        raise PermissionDenied(
            f"Knowledge base full — this would exceed the "
            f"{cap:,}-character limit on the {plan.display_name} plan. "
            f"You have ~{remaining:,} characters of headroom. "
            "Trim a source or upgrade to make room."
        )


def kb_characters_headroom(user, exclude_source=None):
    """How many more characters the user may ingest right now.

    Returns None when the plan is unlimited (Enterprise / cap == -1). Raises
    PermissionDenied for locked / no-plan states — the same gate as
    check_kb_characters_limit — so callers that trim-to-fit still respect
    subscription locks. `exclude_source` mirrors check_kb_characters_limit:
    pass the source being rebuilt so its soon-to-be-replaced rows don't count.
    """
    sub = get_subscription(user)
    _require_not_locked(sub)
    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("No active plan. Please subscribe to ingest content.")
    cap = getattr(plan, "max_kb_characters", None)
    if cap is None or cap == -1:
        return None
    return max(0, cap - _kb_characters_used(user, exclude_source=exclude_source))


def check_pages_limit(user, pages_to_add: int = 0, chatbot=None, exclude_source=None):
    """
    Checks crawled page limit against the active plan.

    Scoping notes:
      • When `chatbot` is supplied, the count is restricted to that bot's
        sources — and a bot can own MANY website sources, so this correctly
        sums success pages across every website attached to the bot. The
        Knowledge tab is bot-scoped (sources from other bots and orphans
        with chatbot=NULL are hidden from the list), so gating account-wide
        produced confusing "Page limit reached" errors for users who had
        zero sources visible in the current bot but leftover crawled pages
        elsewhere.
      • When `chatbot` is None we still count account-wide — useful for
        admin / cross-bot gates if those ever ship.
      • `exclude_source` drops one KnowledgeSource's pages from the count.
        A rebuild deletes the source's CrawledPage rows and re-creates them,
        so without this the source's existing success pages would be counted
        on top of the same URLs in `pages_to_add` and falsely trip the cap.
    """
    sub = get_subscription(user)
    plan = sub.get_effective_plan()
    if plan is None:
        raise PermissionDenied("No active plan. Please subscribe to scrape pages.")

    if plan.max_pages_scraped == -1:
        return

    from apps.knowledgebase.models import CrawledPage
    qs = CrawledPage.objects.filter(
        crawl__knowledge_source__user=user,
        status="success",
    ).exclude(crawl__knowledge_source__chatbot__is_deleted=True)
    if chatbot is not None:
        qs = qs.filter(crawl__knowledge_source__chatbot=chatbot)
    if exclude_source is not None:
        qs = qs.exclude(crawl__knowledge_source_id=exclude_source)

    current = qs.count()
    if current + pages_to_add > plan.max_pages_scraped:
        scope = "this chatbot" if chatbot is not None else "your plan"
        cap = plan.max_pages_scraped
        remaining = max(0, cap - current)
        if current >= cap:
            # Genuinely at/over the cap.
            raise PermissionDenied(
                f"You've used all {cap} pages on {scope}. "
                "Delete some pages or upgrade to add more."
            )
        # Has headroom, but this request would overflow it. State the real
        # numbers (used / cap / how many can still be added) so the message
        # matches what the user sees in their source list — "Page limit
        # reached" at 7/10 read as a bug.
        attempt = f"{pages_to_add} page{'s' if pages_to_add != 1 else ''}"
        raise PermissionDenied(
            f"Adding {attempt} would exceed your {cap}-page limit on {scope}. "
            f"You've used {current} of {cap}; you can add up to {remaining} more, "
            "or upgrade for a higher limit."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Model-tier enforcement
#
# Plan.model_tier decides which LLMs a plan may invoke. Nothing used to enforce
# it: chatbot_service called model=chatbot.model directly, so a cheap-tier user
# could point their bot at gpt-4o and bill us at GPT-4o rates — a pure cost
# leak. These helpers are the single source of truth for "what may this user
# run", used both as a hard gate on save and a soft downgrade at call time.
#
# The catalogue lives in the AIModel registry (apps.chatbots.models.AIModel):
# each row carries a `min_tier` — the cheapest plan tier allowed to use it.
# Availability is registry-driven so admins can add/move models without a
# deploy. The hardcoded fallback below is a SAFETY net only — used when the
# registry is empty or unreachable (fresh deploy before the seed migration, or
# a DB hiccup) so the app always has a known-cheap baseline and never errors
# open onto an expensive model.
# ─────────────────────────────────────────────────────────────────────────────

# Which model `min_tier` values qualify for a given PLAN tier. A plan may use
# any model whose min_tier is at or below its own (trial < mini < mixed < all),
# so each tier is a superset of the cheaper one — trial(1) ⊂ Launch(3) ⊂
# Growth(7) ⊂ Scale(all).
_QUALIFYING_MIN_TIERS = {
    "trial": ("trial",),
    "mini":  ("trial", "mini"),
    "mixed": ("trial", "mini", "mixed"),
    "all":   ("trial", "mini", "mixed", "all"),
}

# Minimal safe sets used ONLY when the registry has no active rows / is down.
# gpt-5-nano is the cheapest model and the trial-tier floor, so it's always safe.
_FALLBACK_TIER_MODELS = {
    "trial": {"gpt-5-nano"},
    "mini":  {"gpt-5-nano", "gpt-4o-mini", "gpt-5.4-nano"},
    "mixed": {"gpt-5-nano", "gpt-4o-mini", "gpt-5.4-nano",
              "gpt-5-mini", "o4-mini", "gpt-5.4-mini", "gpt-5.1"},
}

# Cheapest capable model — the floor every tier (incl. free trial) falls back to.
_TIER_FALLBACK_MODEL = "gpt-5-nano"


def _effective_tier(user) -> str:
    """
    The legacy model_tier to enforce for this user right now. Locked-out states
    (trial-expired / halted / cancelled-past-period → no effective plan)
    collapse to the most restrictive tier so they can never reach an
    expensive model.

    LEGACY — kept as a fallback for the new quality-tier predicate (see
    `_effective_quality_tiers`).
    """
    from apps.billing.models import Plan
    sub = get_subscription(user)
    plan = sub.get_effective_plan()
    return plan.model_tier if plan else Plan.MODEL_TIER_TRIAL


def effective_model_tier(user) -> str:
    """Public accessor for the legacy model_tier — see `_effective_tier`."""
    return _effective_tier(user)


# ── New: quality-tier predicate (architecture doc §4.3) ──────────────────────
#
# `model.is_active AND model.quality_tier IN plan.allowed_quality_tiers`
#
# This is the single predicate that supersedes the (model_tier, min_tier) pair.
# We keep the legacy path live as a fallback during the cutover — if a plan
# row hasn't been backfilled, gating routes through the old logic so existing
# customers never get locked out by an incomplete migration.


def _effective_quality_tiers(user):
    """The quality tiers the user's plan permits, or None to signal the caller
    should fall back to the legacy model_tier predicate.

    Returns:
        list[str] — the explicit tiers from Plan.allowed_quality_tiers
        []        — locked-out / no effective plan (no AI access)
        None      — plan exists but hasn't been backfilled with the new field
                    (use legacy path)
    """
    sub = get_subscription(user)
    plan = sub.get_effective_plan()
    if plan is None:
        return []  # locked-out → no access
    tiers = getattr(plan, "allowed_quality_tiers", None)
    if tiers is None:
        return None  # plan not migrated yet; fall back to legacy path
    return list(tiers)


def _models_for_quality_tiers(tiers):
    """Set of api_ids whose quality_tier is in `tiers`. Empty set if tiers is
    empty (locked-out). Registry-driven, with a static fallback on registry
    outage so we never error open onto an expensive model.
    """
    if not tiers:
        return set()
    from apps.chatbots.models import AIModel
    try:
        rows = AIModel.objects.filter(
            is_active=True, quality_tier__in=list(tiers)
        ).values_list("api_id", flat=True)
        result = set(rows)
    except Exception:
        logger.exception("AIModel registry unavailable — falling back on safe set")
        result = set()
    if not result:
        # Registry empty or down. Map the requested tier list onto the legacy
        # safe sets so the floor model is always reachable.
        if "flagship" in tiers or "premium" in tiers or "advanced" in tiers:
            result = set(_FALLBACK_TIER_MODELS.get("mixed", ()))
        elif "standard" in tiers:
            result = set(_FALLBACK_TIER_MODELS.get("mini", ()))
        else:
            result = {_TIER_FALLBACK_MODEL}
    return result


def _models_for_tier_from_rows(rows, tier) -> set:
    """Pure mapping: given (api_id, min_tier) rows, the set allowed for `tier`."""
    qualifying = _QUALIFYING_MIN_TIERS.get(tier, ("trial",))
    return {api_id for api_id, min_tier in rows if min_tier in qualifying}


def _active_model_rows():
    """(api_id, min_tier) for every active registry model. Isolated for tests."""
    from apps.chatbots.models import AIModel
    return list(
        AIModel.objects.filter(is_active=True).values_list("api_id", "min_tier")
    )


def allowed_models_for_tier(tier):
    """
    LEGACY accessor — set of model ids the legacy plan tier may use, or None
    meaning "any model" (the 'all' tier). Kept for callers that still operate
    on the old tier vocabulary (model-catalog view, admin tooling).

    New code should resolve allowed models via `_models_for_quality_tiers` off
    Plan.allowed_quality_tiers instead.
    """
    from apps.billing.models import Plan
    if tier == Plan.MODEL_TIER_ALL:
        return None
    try:
        rows = _active_model_rows()
    except Exception:
        logger.exception("AIModel registry unavailable — using safe fallback set")
        rows = None
    if not rows:
        return set(_FALLBACK_TIER_MODELS.get(tier, {_TIER_FALLBACK_MODEL}))
    return _models_for_tier_from_rows(rows, tier)


def _allowed_models_for_user(user):
    """The model id set this user may use right now. Routes through the new
    quality-tier predicate when the plan has been migrated; falls back to the
    legacy min_tier path otherwise."""
    qt = _effective_quality_tiers(user)
    if qt is not None:
        # Plan has been migrated — new single-predicate path.
        return _models_for_quality_tiers(qt)
    # Plan not migrated yet — legacy path.
    legacy = allowed_models_for_tier(_effective_tier(user))
    return legacy  # may be None meaning "any model" on the legacy 'all' tier


def allowed_models_for_user(user):
    """Public one-shot accessor for a user's allowed model-id set (or None for
    'any model'). Resolve ONCE and check membership in-memory to avoid an N+1
    when rendering the whole model catalog (vs. calling is_model_allowed per row)."""
    return _allowed_models_for_user(user)


def is_model_allowed(user, model) -> bool:
    """True if `model` is permitted for this user."""
    allowed = _allowed_models_for_user(user)
    return allowed is None or model in allowed


def check_model_allowed(user, model):
    """
    Hard gate: raise PermissionDenied if `model` exceeds the user's plan.

    Call on chatbot create/update so a cheap-plan user can never PERSIST an
    expensive model. The chatbot views translate PermissionDenied into a 402
    so the frontend routes the user into the upgrade flow, same as the other
    billing gates.
    """
    if model and not is_model_allowed(user, model):
        allowed = _allowed_models_for_user(user)
        pretty = ", ".join(sorted(allowed)) if allowed else "any model"
        raise PermissionDenied(
            f"The '{model}' model isn't included in your current plan "
            f"(available: {pretty}). Upgrade to use more capable models."
        )


def cheapest_allowed_model(user) -> str:
    """The cheapest model the user's plan can actually run, as an api_id.

    Customers buy quality TIERS, not model names (architecture §1–3). The
    global default model (gpt-5-nano) lives in the `nano` tier, which ONLY the
    Free plan permits — so a paid plan's floor is NOT nano. It's the cheapest
    model inside that plan's lowest allowed tier (e.g. Launch → Standard →
    GPT-4o Mini). Selection order: lowest quality-tier rank, then
    routing_priority, then input cost — i.e. the same "cheapest capable" rule
    the router uses (§5).

    Falls back to the hardcoded nano floor only when the user has no allowed
    models at all (locked out / registry down), so callers always get a usable
    string and never error open onto an expensive model.
    """
    from apps.chatbots.models import AIModel

    allowed = _allowed_models_for_user(user)  # None ⇒ "any model" (legacy 'all')
    qs = AIModel.objects.filter(is_active=True)
    if allowed is not None:
        if not allowed:
            return _TIER_FALLBACK_MODEL  # locked out — no AI access
        qs = qs.filter(api_id__in=list(allowed))
    rows = list(
        qs.values_list("api_id", "quality_tier", "routing_priority", "input_cost_per_mtok")
    )
    if not rows:
        return _TIER_FALLBACK_MODEL
    rows.sort(key=lambda r: (AIModel.quality_rank(r[1]), r[2], r[3]))
    return rows[0][0]


def resolve_allowed_model(user, requested_model) -> str:
    """
    Soft runtime safeguard for the generation path. Returns `requested_model`
    when the tier allows it, else the cheapest capable model THIS PLAN allows.

    Never raises: a plan downgrade (or a legacy model grandfathered onto a bot)
    must not hard-break an existing bot's chat — but it must also never keep
    billing us at the richer model's rate, NOR fall back to a model the plan
    can't run (nano is Free-only). So we silently clamp to the plan's cheapest
    in-plan model instead.
    """
    if requested_model and is_model_allowed(user, requested_model):
        return requested_model
    return cheapest_allowed_model(user)


# Canonical low→high ladder for routing/clamping (architecture §2).
_QUALITY_ORDER = ["nano", "standard", "advanced", "premium", "flagship"]


def _plan_max_tier(user):
    """Highest quality tier the user's plan permits, or None when locked out."""
    ranked = [t for t in effective_quality_tiers(user) if t in _QUALITY_ORDER]
    if not ranked:
        return None
    return max(ranked, key=_QUALITY_ORDER.index)


def plan_max_quality_tier(user):
    """Public accessor: highest quality tier the user's plan permits, or None
    when locked out. Used to clamp per-bot tier bounds so a bot can never be
    saved with a ceiling/floor above what its plan allows."""
    return _plan_max_tier(user)


def resolve_routed_tier(desired, minimum="auto", maximum="auto"):
    """Clamp a router-desired quality tier into a per-bot [minimum, maximum]
    window (architecture §6). Pure function — no DB, no plan logic; the plan
    ceiling is applied separately by `cheapest_model_in_tier`.

    "auto" on either bound means "unbounded on that side": an "auto" floor
    imposes no minimum, an "auto" maximum imposes no ceiling. If both bounds
    are "auto" (the default for every bot), `desired` is returned unchanged —
    which is why adding the per-bot fields is behaviour-preserving. An unknown
    `desired` tier is returned as-is for the caller to handle.
    """
    if desired not in _QUALITY_ORDER:
        return desired
    di = _QUALITY_ORDER.index(desired)
    if minimum in _QUALITY_ORDER:
        di = max(di, _QUALITY_ORDER.index(minimum))
    if maximum in _QUALITY_ORDER:
        di = min(di, _QUALITY_ORDER.index(maximum))
    # A floor above the ceiling (the serializer validates min <= max, but be
    # safe) leaves `di` pinned to the ceiling set just above.
    return _QUALITY_ORDER[di]


def clamp_quality_bound(user, tier):
    """Clamp a single per-bot tier bound DOWN to the plan's max tier.

    "auto" passes through unchanged (it's unbounded and the plan ceiling is
    enforced at routing time anyway). A concrete tier above the plan's max is
    lowered to the plan max so the stored bound never advertises a tier the
    plan can't actually run; a tier at or below the plan max is kept. Locked-out
    users (no plan) collapse any concrete bound to the nano floor.
    """
    if tier == "auto" or tier not in _QUALITY_ORDER:
        return tier if tier == "auto" else "auto"
    max_tier = _plan_max_tier(user)
    if max_tier is None:
        return _QUALITY_ORDER[0]  # locked out → nano floor
    if _QUALITY_ORDER.index(tier) > _QUALITY_ORDER.index(max_tier):
        return max_tier
    return tier


def cheapest_model_in_tier(user, desired_tier) -> str:
    """Cheapest in-plan model for `desired_tier`, CLAMPED to the plan's ceiling.

    Implements the routing step from architecture §5: the router asks for a
    tier based on retrieval confidence (strong→standard, weak→advanced,
    very-weak→premium) and we return the cheapest active model in that tier —
    but never above what the plan allows. A Launch (Standard-only) plan
    therefore stays on Standard no matter what tier the router requests; a
    Growth plan can escalate Standard→Advanced but not to Premium. Falls back
    to the plan's overall cheapest model, and never raises — routing must not
    break a live chat.
    """
    from apps.chatbots.models import AIModel

    if desired_tier not in _QUALITY_ORDER:
        return cheapest_allowed_model(user)

    max_tier = _plan_max_tier(user)
    target = desired_tier
    if max_tier is not None and _QUALITY_ORDER.index(desired_tier) > _QUALITY_ORDER.index(max_tier):
        target = max_tier  # clamp down to the plan ceiling

    allowed = _allowed_models_for_user(user)  # None ⇒ any model (legacy 'all')
    qs = AIModel.objects.filter(is_active=True, quality_tier=target)
    if allowed is not None:
        if not allowed:
            return cheapest_allowed_model(user)
        qs = qs.filter(api_id__in=list(allowed))
    rows = list(qs.values_list("api_id", "routing_priority", "input_cost_per_mtok"))
    if not rows:
        return cheapest_allowed_model(user)
    rows.sort(key=lambda r: (r[1], r[2]))  # routing_priority, then input cost
    return rows[0][0]


def effective_quality_tiers(user):
    """Public accessor: the quality tiers the user's plan currently permits.
    Returns [] when locked out; the legacy model_tier list when the plan
    hasn't been migrated yet (so callers can still render something useful)."""
    tiers = _effective_quality_tiers(user)
    if tiers is not None:
        return tiers
    # Plan not migrated — synthesise from the legacy mapping so the UI still
    # has a clean answer to "which tiers does this user get?"
    legacy = _effective_tier(user)
    return {
        "trial": ["nano"],
        "mini":  ["standard"],
        "mixed": ["standard", "advanced"],
        "all":   ["standard", "advanced", "premium", "flagship"],
    }.get(legacy, ["nano"])


# ─────────────────────────────────────────────────────────────────────────────
# Feature-flag gates (non-limit entitlements)
#
# Distinct from the numeric quota gates above: these are capability toggles on
# the Plan (white_label / team_management / api_access / priority_support).
# Each is enforced at its feature's entry point via `require_feature`, which
# raises Django's PermissionDenied — the views translate that to a 402 so the
# frontend routes the user into the upgrade flow, consistent with every other
# gate here.
# ─────────────────────────────────────────────────────────────────────────────

_PLAN_FEATURES = ("white_label", "team_management", "api_access", "priority_support",
                  "analytics", "conversations", "leads")


def _overrides(sub) -> dict:
    """Admin comps (Subscription.feature_overrides): {flag: bool} entries
    that WIN over the plan, restricted to known flags. Applied regardless of
    plan/status so a comp survives trial expiry and billing reconciliation."""
    raw = getattr(sub, "feature_overrides", None) or {}
    return {f: bool(raw[f]) for f in _PLAN_FEATURES if f in raw}


def plan_features(user) -> dict:
    """The user's current feature entitlements as {flag: bool}. Locked-out /
    no effective plan → every feature False, except admin overrides."""
    sub = get_subscription(user)
    plan = sub.get_effective_plan()
    base = (
        {f: False for f in _PLAN_FEATURES} if plan is None
        else {f: bool(getattr(plan, f, False)) for f in _PLAN_FEATURES}
    )
    base.update(_overrides(sub))
    return base


def has_feature(user, flag) -> bool:
    """True if the user's effective plan grants `flag` — unless an admin
    override says otherwise (an override wins in BOTH directions)."""
    sub = get_subscription(user)
    ov = _overrides(sub)
    if flag in ov:
        return ov[flag]
    plan = sub.get_effective_plan()
    return bool(plan and getattr(plan, flag, False))


def require_feature(user, flag, message=None):
    """Hard gate: raise PermissionDenied unless the plan grants `flag`. Callers
    in DRF views catch this and return 402 (upgrade required)."""
    if not has_feature(user, flag):
        raise PermissionDenied(
            message or "This feature isn't included in your current plan. "
                       "Upgrade to unlock it."
        )


def get_subscription_status(user):
    """
    Returns a dict of the user's current billing state.
    Used by the frontend to decide what to show.
    """
    from apps.billing.models import UsageTracker

    sub = get_subscription(user)
    plan = sub.get_effective_plan()

    pending_plan = None
    if sub.pending_plan_id:
        pp = sub.pending_plan
        pending_plan = {
            "id":           pp.id,
            "display_name": pp.display_name,
            "price_inr":    str(pp.price_inr),
        }

    data = {
        "status":           sub.status,
        "plan_id":          sub.plan_id,
        "plan_name":        sub.plan.display_name,
        "plan_version":     sub.plan.version,
        "billing_period":   sub.plan.billing_period,
        "plan_is_active":   sub.plan.is_active,   # False if on a retired tier
        "pending_plan":     pending_plan,
        "is_trial":         sub.is_on_trial,
        "is_trial_expired": sub.is_trial_expired,
        "has_paid_access":  sub.has_paid_access,
        "trial_end":        sub.trial_end.isoformat() if sub.trial_end else None,
        "trial_messages_remaining": sub.trial_messages_remaining if sub.is_on_trial else None,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "cancel_at_period_end": sub.cancel_at_period_end,
    }

    if plan:
        data["limits"] = {
            "max_chatbots":                plan.max_chatbots,
            "max_conversations_per_month": plan.max_conversations_per_month,
            "max_pages_scraped":           plan.max_pages_scraped,
            "max_documents":               plan.max_documents,
            # Characters is the real KB cap the UI gauges against.
            "max_kb_characters":           plan.max_kb_characters,
            # Team seats (owner + members + pending invites). -1 = unlimited.
            "max_seats":                   plan.max_seats,
        }

        # Non-limit feature entitlements — lets the dashboard gate UI (e.g.
        # disable the "Add team member" button or the branding toggle) to match
        # the server-side `require_feature` gates.
        data["features"] = {
            "white_label":      plan.white_label,
            "team_management":  plan.team_management,
            "api_access":       plan.api_access,
            "priority_support": plan.priority_support,
            "analytics":        plan.analytics,
            "conversations":    plan.conversations,
            "leads":            plan.leads,
        }

        # On a trial, the conversation allowance is the fixed trial-message
        # balance (Subscription.trial_messages_total — defaults to 50), NOT
        # the trial plan's monthly cap. Surface the real trial balance so the
        # dashboard reads "used / <trial budget>" instead of the unset plan
        # column. Trial = 7-day preview of Free (Nano AI, 50 messages).
        if sub.is_on_trial and sub.trial_messages_total:
            data["limits"]["max_conversations_per_month"] = sub.trial_messages_total

        # Usage snapshot — surfaced regardless of trial vs paid so the
        # frontend can render the 80% soft warning and 100% hard-cap CTA
        # off a single object. Chatbots/documents/pages are computed
        # cheaply; conversations come from UsageTracker (paid) or the
        # subscription's trial counter.
        chatbots_used = user.chatbots.filter(is_deleted=False).count()
        documents_used = _document_count(user)
        pages_used     = _page_count(user)
        characters_used = _kb_characters_used(user)

        if sub.is_on_trial:
            conversations_used = sub.trial_messages_used
        else:
            # Roll the monthly window so the count + reset date are current.
            usage = ensure_usage_period(user, sub)
            conversations_used = usage.messages_used if usage else 0
            # Next reset date (anchor + 1 month) — surfaced for the sidebar
            # "Resets on …" line and the 7-days-before warning.
            data["usage_reset_date"] = _add_months(usage.period_start, 1).isoformat()

        data["usage"] = {
            "chatbots_used":      chatbots_used,
            "conversations_used": conversations_used,
            "documents_used":     documents_used,
            "pages_used":         pages_used,
            "characters_used":    characters_used,
            # Back-compat alias for any caller still reading messages_used.
            "messages_used":      conversations_used,
        }

    return data
