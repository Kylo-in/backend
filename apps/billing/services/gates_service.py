# apps/billing/services/gates_service.py
"""
Feature gates for billing enforcement.

Trial state:
  - trial         → can create/edit chatbots; 700 total messages (tracked on subscription)
  - trial_expired → ALL chatbot usage BLOCKED (create, edit, AND chat) until purchase

Paid state:
  - active/paused → full access per plan limits
  - halted        → payment failed; chatbot create BLOCKED; existing bots keep working
                    until period_end, then fully blocked
  - cancelled     → access until current_period_end, then trial_expired-like lockout
"""
from datetime import timedelta
from django.core.exceptions import PermissionDenied
from django.db import models as db_models, transaction, IntegrityError
from django.utils import timezone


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
        trial_plan = Plan.objects.filter(is_trial=True, is_active=True).first()
        if not trial_plan:
            raise RuntimeError("No active trial plan found. Run: python manage.py seed_plans")
        trial_days    = getattr(settings, "TRIAL_DAYS", 7)
        trial_balance = getattr(settings, "TRIAL_MESSAGE_BALANCE", 700)
        try:
            with transaction.atomic():
                sub = Subscription.objects.create(
                    user=user,
                    plan=trial_plan,
                    status=Subscription.STATUS_TRIAL,
                    trial_end=timezone.now() + timedelta(days=trial_days),
                    trial_messages_total=trial_balance,
                )
        except IntegrityError:
            # Lost the race — another concurrent request inserted first.
            sub = Subscription.objects.get(user=user)
        return sub

    # Auto-expire trial on every access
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


def check_chatbot_limit(user):
    """
    Checks both the lock state AND the plan's chatbot count limit.
    Call this only on chatbot CREATION (not editing).
    """
    sub = get_subscription(user)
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

    usage = getattr(user, "usage", None)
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
        sub.trial_messages_used += 1
        sub.save(update_fields=["trial_messages_used", "updated_at"])
        return

    # Paid: ensure UsageTracker exists. `period_start` is NOT NULL, so we
    # can't use `update_or_create(defaults={})` — that would attempt an
    # insert with NULL. Use get_or_create with a sensible default (the
    # current billing period start, or today as fallback for accounts that
    # haven't seen a webhook yet).
    period_start_default = (
        sub.current_period_start.date()
        if sub.current_period_start
        else tz.now().date()
    )
    UsageTracker.objects.get_or_create(
        user=user,
        defaults={
            "period_start":  period_start_default,
            "messages_used": 0,
        },
    )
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


def check_pages_limit(user, pages_to_add: int = 0, chatbot=None):
    """
    Checks crawled page limit against the active plan.

    Scoping notes:
      • When `chatbot` is supplied, the count is restricted to that bot's
        sources. The Knowledge tab is bot-scoped (sources from other bots
        and orphans with chatbot=NULL are hidden from the list), so
        gating account-wide produced confusing "Page limit reached" errors
        for users who had zero sources visible in the current bot but
        leftover crawled pages elsewhere.
      • When `chatbot` is None we still count account-wide — useful for
        admin / cross-bot gates if those ever ship.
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

    current = qs.count()
    if current + pages_to_add > plan.max_pages_scraped:
        scope = "this chatbot" if chatbot is not None else "your current plan"
        raise PermissionDenied(
            f"Page limit of {plan.max_pages_scraped} reached on {scope}."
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
        }

        # On a trial, the conversation allowance is the fixed trial message
        # balance (trial_messages_total), NOT the trial plan's monthly cap —
        # that column is 0 for the trial plan, which made the dashboard show
        # "used / 0". Surface the real trial balance so it reads "used / 700".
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

        if sub.is_on_trial:
            conversations_used = sub.trial_messages_used
        else:
            usage = getattr(user, "usage", None)
            conversations_used = usage.messages_used if usage else 0

        data["usage"] = {
            "chatbots_used":      chatbots_used,
            "conversations_used": conversations_used,
            "documents_used":     documents_used,
            "pages_used":         pages_used,
            # Back-compat alias for any caller still reading messages_used.
            "messages_used":      conversations_used,
        }

    return data
