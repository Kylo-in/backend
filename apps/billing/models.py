# apps/billing/models.py
from django.db import models
from django.conf import settings
from django.utils import timezone

from apps.billing.managers import SubscriptionManager, UsageTrackerManager


class Plan(models.Model):
    """
    Plans are immutable once users subscribe to them.
    To change limits: mark old plan is_active=False and create a new version.
    Existing subscribers keep their FK pointing to the old plan — limits never change for them.
    """
    # ── Model tier — gates which LLMs a plan may invoke at runtime ──
    # Four cumulative tiers, ordered cheap → rich. Each unlocks the cheapest N
    # models (see chatbots.AIModel.min_tier / gates_service):
    #   trial → 1 cheapest (GPT-5 Nano)      free trial
    #   mini  → 3 cheapest                    Launch plan
    #   mixed → 7 cheapest                    Growth plan
    #   all   → every model                   Scale / Enterprise
    # The enum strings stay mini/mixed/all for back-compat with stored rows; the
    # display labels carry the plan meaning.
    MODEL_TIER_TRIAL = "trial"  # GPT-5 Nano only (cheapest); free-trial tier
    MODEL_TIER_MINI  = "mini"   # 3 cheapest models; Launch tier
    MODEL_TIER_MIXED = "mixed"  # 7 cheapest models; Growth tier
    MODEL_TIER_ALL   = "all"    # every model; Scale / Enterprise tier
    MODEL_TIER_CHOICES = [
        (MODEL_TIER_TRIAL, "Trial — 1 cheapest"),
        (MODEL_TIER_MINI,  "Launch — 3 cheapest"),
        (MODEL_TIER_MIXED, "Growth — 7 cheapest"),
        (MODEL_TIER_ALL,   "Scale — all models"),
    ]

    # ── Billing period — drives Razorpay plan period + UI grouping ──
    # We model annual as a SEPARATE Plan row (not a flag on the same row)
    # because Razorpay plan IDs are immutable and price/interval are baked
    # in at create time. Pricing page toggles between rows of the same
    # `display_name` but different `billing_period`.
    BILLING_MONTHLY = "monthly"
    BILLING_YEARLY  = "yearly"
    BILLING_PERIOD_CHOICES = [
        (BILLING_MONTHLY, "Monthly"),
        (BILLING_YEARLY,  "Yearly"),
    ]

    name            = models.CharField(max_length=50)           # internal slug e.g. "launch_v1"
    display_name    = models.CharField(max_length=100)          # shown in UI e.g. "Launch"
    version         = models.PositiveIntegerField(default=1)    # increment when limits change
    price_inr       = models.DecimalField(max_digits=10, decimal_places=2)
    razorpay_plan_id = models.CharField(max_length=100, blank=True)  # blank for trial / enterprise

    sort_order      = models.PositiveIntegerField(default=0)
    is_trial        = models.BooleanField(default=False)        # the 7-day trial pseudo-plan
    requires_sales_call = models.BooleanField(default=False)    # enterprise — no Razorpay flow

    max_chatbots                = models.IntegerField(default=1)     # -1 = unlimited
    # Renamed from max_messages_per_month in migration 0004. The unit changed
    # from individual messages to whole conversations (≈6 messages each) to
    # match how every competitor advertises usage. Limit values were divided
    # by 6 at migration time.
    max_conversations_per_month = models.IntegerField(default=500)   # -1 = unlimited
    # Knowledge-base size cap, measured in INGESTED CHARACTERS (post-parse,
    # post-extraction). Language-neutral and predictable for customers — see
    # architecture-doc discussion on bytes-vs-chars. Locked ladder at launch:
    # Free 50K / Launch 2M / Growth 10M / Scale 50M / Enterprise unlimited.
    # `max_pages_scraped` + `max_documents` remain as belt-and-suspenders but
    # are loosened to -1 on paid plans so the character cap is what actually
    # fires. -1 = unlimited.
    max_kb_characters           = models.IntegerField(default=50000)
    max_pages_scraped           = models.IntegerField(default=25)    # -1 = unlimited
    max_documents               = models.IntegerField(default=0)     # -1 = unlimited

    # India tax fields. SaaS HSN is 998314. GST defaults to 0 because Kylo is
    # NOT GST-registered yet — we must not add tax on top of the plan price, or
    # the invoice total (price * 1.18) would diverge from what Razorpay actually
    # charges (the bare price). Kept per-plan so that, once registration is
    # done, the rate can be raised back to 18.00 and CGST/SGST/IGST math resumes
    # automatically everywhere it reads plan.gst_rate.
    gst_rate   = models.DecimalField(max_digits=5, decimal_places=2, default=0.00)
    hsn_code   = models.CharField(max_length=10, default="998314")
    model_tier = models.CharField(
        max_length=10, choices=MODEL_TIER_CHOICES, default=MODEL_TIER_MINI,
        help_text="LEGACY — kept for backward-compat during the quality-tier "
                  "cutover. New gating reads `allowed_quality_tiers`.",
    )

    # ── Quality-tier gating ───────────────────────────────────────────────
    # The list of customer-visible AI tiers this plan permits. Matches
    # AIModel.quality_tier (nano | standard | advanced | premium | flagship).
    # A model M is offered to a plan P when:
    #     M.is_active AND M.quality_tier IN P.allowed_quality_tiers
    # See architecture doc §3 (plan → tier gating) and §4.3 (single predicate).
    allowed_quality_tiers = models.JSONField(
        default=list, blank=True,
        help_text="Quality tiers this plan may use, e.g. "
                  '["standard", "advanced"]. Empty list = no AI access. '
                  "See architecture doc §3.",
    )

    # Pricing cadence. Trial and Enterprise rows default to "monthly" purely
    # because the field must have a value — they aren't actually purchasable.
    billing_period = models.CharField(
        max_length=10, choices=BILLING_PERIOD_CHOICES, default=BILLING_MONTHLY,
    )

    # ── Plan feature flags (non-limit entitlements) ───────────────────────
    # These are capability toggles, distinct from the numeric limits above.
    # Each is enforced server-side at its feature's entry point (see
    # gates_service.require_feature) and surfaced as a pricing-card bullet.
    # Launch ladder: white_label → Growth+; the rest → Scale+. All True on
    # Enterprise. Default False so a new/legacy row never silently grants a
    # paid capability.
    white_label = models.BooleanField(
        default=False,
        help_text="Allow hiding the 'Powered by Kylo' widget branding.",
    )
    team_management = models.BooleanField(
        default=False,
        help_text="Allow adding team members to the account.",
    )
    api_access = models.BooleanField(
        default=False,
        help_text="Grants access to the developer API (gate is wired at the "
                  "API-key issuance endpoint when that ships).",
    )
    priority_support = models.BooleanField(
        default=False,
        help_text="Marketing/SLA flag — priority support queue. No in-product "
                  "code path; surfaced as a pricing bullet only.",
    )
    # Paid-only product surfaces. Free/entry plans can build & deploy bots but
    # not view analytics or the conversation inbox until they upgrade. Enforced
    # server-side via require_feature (402) so data never leaks to ungated plans.
    analytics = models.BooleanField(
        default=False,
        help_text="Access the Analytics dashboard (volume, resolution, top questions).",
    )
    conversations = models.BooleanField(
        default=False,
        help_text="Access the Conversations inbox (read/handle visitor chats).",
    )
    leads = models.BooleanField(
        default=False,
        help_text="Access the Leads page (captured contacts, attribution, CSV export).",
    )

    # Team seats: how many people may belong to the workspace, INCLUDING the
    # owner and any pending invites. -1 = unlimited (Enterprise). Drives the
    # Team page seat meter and the invite gate. 1 = solo (Free).
    max_seats = models.IntegerField(
        default=1,
        help_text="Team seats incl. owner + pending invites. -1 = unlimited.",
    )

    is_active = models.BooleanField(default=True)  # False = retired; existing subs unaffected
    # The standing free tier (replaces the old 7-day trial). An is_free plan is
    # active and enforces its own limits, but is NOT "paid" — has_paid_access
    # stays False so upgrade CTAs keep showing. Exactly one plan should set this.
    is_free = models.BooleanField(
        default=False,
        help_text="The standing free tier new signups land on. Active but not paid.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "version"]
        # Soft uniqueness: only one active plan per display_name at a time
        # (enforced in admin/seed command, not DB constraint — supports versioning)

    def __str__(self):
        return f"{self.display_name} v{self.version} ({'active' if self.is_active else 'retired'})"


class Subscription(models.Model):
    STATUS_TRIAL          = "trial"
    STATUS_TRIAL_EXPIRED  = "trial_expired"
    STATUS_ACTIVE         = "active"
    STATUS_PAST_DUE       = "past_due"     # first payment retry pending (Razorpay auto-retries)
    STATUS_HALTED         = "halted"
    STATUS_CANCELLED      = "cancelled"
    STATUS_PENDING        = "pending"
    STATUS_EXPIRED        = "expired"
    STATUS_PAUSED         = "paused"

    STATUS_CHOICES = [
        (STATUS_TRIAL,         "Trial"),
        (STATUS_TRIAL_EXPIRED, "Trial Expired"),
        (STATUS_ACTIVE,        "Active"),
        (STATUS_PAST_DUE,      "Past Due"),
        (STATUS_HALTED,        "Halted"),
        (STATUS_CANCELLED,     "Cancelled"),
        (STATUS_PENDING,       "Pending"),
        (STATUS_EXPIRED,       "Expired"),
        (STATUS_PAUSED,        "Paused"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subscription",
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")

    # Deferred downgrade: when set, on the next `subscription.charged` webhook
    # the plan FK is swapped to this and the field cleared. Upgrades happen
    # immediately via the proration endpoint, not through this field.
    pending_plan = models.ForeignKey(
        Plan, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="pending_subscriptions",
    )

    razorpay_subscription_id = models.CharField(max_length=100, unique=True, null=True, blank=True)
    razorpay_customer_id     = models.CharField(max_length=100, blank=True)

    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_TRIAL, db_index=True
    )

    # Trial tracking
    trial_end               = models.DateTimeField(null=True, blank=True)
    trial_messages_used     = models.PositiveIntegerField(default=0)
    # Trial = 7-day preview of Free (Nano AI, 50 conversations). The settings
    # key TRIAL_MESSAGE_BALANCE is the runtime source for new signups; this
    # default is the schema floor in case the setting is unset.
    trial_messages_total    = models.PositiveIntegerField(default=50)

    # Paid period tracking
    current_period_start    = models.DateTimeField(null=True, blank=True)
    current_period_end      = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end    = models.BooleanField(default=False)

    halted_at    = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    # Admin comps: per-account feature overrides that WIN over the plan's
    # flags ({"analytics": true, "leads": false}). Keys are the flags in
    # gates_service._PLAN_FEATURES; anything else is ignored. Overrides apply
    # regardless of plan/status — a comped feature survives trial expiry and
    # Razorpay reconciliation (which only touches plan/status, never this).
    # Edited via Django admin; there is deliberately no self-serve surface.
    feature_overrides = models.JSONField(default=dict, blank=True)

    # ── Dunning fields — populated by the webhook handlers ─────────────────
    last_payment_attempt_at = models.DateTimeField(null=True, blank=True)
    next_payment_attempt_at = models.DateTimeField(null=True, blank=True)
    retry_count             = models.PositiveSmallIntegerField(default=0)

    # ── Saved payment-method metadata — captured from Razorpay on each charge
    # (apps.billing.tasks.capture_payment_method). Drives the "Visa ending 4242"
    # line on receipt/dunning emails and the card-expiry reminder job. Only
    # populated for card mandates (UPI/netbanking leave these blank).
    card_last4         = models.CharField(max_length=4, blank=True)
    card_network       = models.CharField(max_length=20, blank=True)  # Visa / Mastercard / RuPay …
    card_expiry_month  = models.PositiveSmallIntegerField(null=True, blank=True)
    card_expiry_year   = models.PositiveSmallIntegerField(null=True, blank=True)
    # Set when a card-expiry reminder has been sent for the CURRENT card; reset
    # whenever a different card is captured so a replacement card can re-remind.
    card_expiry_reminded_at = models.DateTimeField(null=True, blank=True)

    # ── India GST fields ──────────────────────────────────────────────────
    # Optional GSTIN (15-char). If present, the customer can claim input tax
    # credit; we must include it on every Invoice we issue.
    gst_number         = models.CharField(max_length=15, blank=True)
    # 2-char state code (e.g. "MH", "KA"). Determines whether GST splits as
    # CGST+SGST (intra-state) or IGST (inter-state). Falls back to a global
    # default at invoice time.
    billing_state_code = models.CharField(max_length=2, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SubscriptionManager()

    class Meta:
        db_table = "subscriptions"
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["trial_end"]),
            models.Index(fields=["current_period_end"]),
        ]

    def __str__(self):
        return f"{self.user.email} — {self.status} ({self.plan.display_name})"

    # ── Helpers ──────────────────────────────────────────────────────────────

    @property
    def is_on_trial(self):
        # PENDING means "checkout opened, not yet paid" — until the webhook
        # (or verify endpoint) flips the row to ACTIVE the user is still on
        # the trial plan FK and should be treated as a trial user for
        # banner/quota purposes. Otherwise opening the Razorpay modal makes
        # them disappear from "is_trial" until payment lands, which breaks
        # trial banners and the trial_messages_remaining surface.
        return self.status in (self.STATUS_TRIAL, self.STATUS_PENDING)

    @property
    def is_trial_expired(self):
        return self.status == self.STATUS_TRIAL_EXPIRED

    @property
    def trial_messages_remaining(self):
        return max(0, self.trial_messages_total - self.trial_messages_used)

    @property
    def has_paid_access(self):
        """True if the user is on an active PAID plan (excludes the free tier).

        The free tier is an active subscription too, but it isn't "paid" — we
        keep this False for it so upgrade CTAs/labels treat Free like a
        prospect, not a paying customer."""
        if self.status not in (self.STATUS_ACTIVE, self.STATUS_PAUSED):
            return False
        return not bool(self.plan and self.plan.is_free)

    def get_effective_plan(self):
        """
        Returns the plan whose limits should be enforced right now.
        - Trial:        return the trial plan (limits enforced via
                        trial_messages_used, not plan limits)
        - Pending:      checkout opened but not paid yet — fall back to the
                        user's existing plan FK (which CreateSubscriptionView
                        deliberately leaves on the trial plan). Without this
                        the user is locked out of every gate the moment they
                        open the Razorpay modal.
        - Trial expired: return None → gates block creation/editing
        - Cancelled but within paid period: still return paid plan
        - Active/Paused: return current plan
        - Halted/Expired: return None → gates block
        """
        if self.status in (self.STATUS_TRIAL, self.STATUS_PENDING):
            return self.plan
        if self.status == self.STATUS_TRIAL_EXPIRED:
            return None
        if self.status == self.STATUS_CANCELLED and self.cancel_at_period_end:
            if self.current_period_end and self.current_period_end > timezone.now():
                return self.plan
        # Active/Paused (paid OR free) → enforce that plan's limits.
        if self.status in (self.STATUS_ACTIVE, self.STATUS_PAUSED):
            return self.plan
        return None

    def check_trial_expiry(self):
        """Call this on each request to auto-expire trial. Returns True if just expired."""
        if self.status == self.STATUS_TRIAL and self.trial_end:
            if timezone.now() > self.trial_end:
                self.status = self.STATUS_TRIAL_EXPIRED
                self.save(update_fields=["status", "updated_at"])
                return True
        return False


class Payment(models.Model):
    subscription        = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="payments")
    razorpay_payment_id = models.CharField(max_length=100, unique=True)
    amount_inr          = models.DecimalField(max_digits=10, decimal_places=2)
    status              = models.CharField(max_length=20)    # captured / failed / refunded
    event_type          = models.CharField(max_length=100)
    raw_payload         = models.JSONField()
    created_at          = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.razorpay_payment_id} — ₹{self.amount_inr} ({self.status})"


class UsageTracker(models.Model):
    """
    For paid plans: monthly rolling counter (resets each billing cycle).
    Trial usage is tracked on Subscription.trial_messages_used instead.
    """
    user         = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="usage"
    )
    period_start = models.DateField()
    messages_used = models.PositiveIntegerField(default=0)
    updated_at   = models.DateTimeField(auto_now=True)

    objects = UsageTrackerManager()

    class Meta:
        db_table = "usage_trackers"

    def __str__(self):
        return f"{self.user.email} — {self.messages_used} msgs (since {self.period_start})"

    def reset_for_new_period(self, period_start):
        self.messages_used = 0
        self.period_start = period_start
        self.save(update_fields=["messages_used", "period_start", "updated_at"])


# ─────────────────────────────────────────────────────────────────────────────
# Webhook idempotency
# ─────────────────────────────────────────────────────────────────────────────

class WebhookEvent(models.Model):
    """
    One row per Razorpay webhook delivery, keyed by `X-Razorpay-Event-Id`.
    Razorpay retries 5xx responses, so without this table we'd double-process
    `subscription.charged` events (write two Payments, reset usage twice).

    Lifecycle:
      received  → handler dispatched, row inserted with raw payload
      processed → handler returned success
      failed    → handler raised; `error` populated for support replay
      ignored   → known event type with no business action (e.g. payment.authorized)
    """
    STATUS_RECEIVED  = "received"
    STATUS_PROCESSED = "processed"
    STATUS_FAILED    = "failed"
    STATUS_IGNORED   = "ignored"

    STATUS_CHOICES = [
        (STATUS_RECEIVED,  "Received"),
        (STATUS_PROCESSED, "Processed"),
        (STATUS_FAILED,    "Failed"),
        (STATUS_IGNORED,   "Ignored"),
    ]

    event_id     = models.CharField(max_length=100, unique=True)   # X-Razorpay-Event-Id
    event_type   = models.CharField(max_length=50)                 # subscription.charged etc.
    status       = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_RECEIVED, db_index=True
    )
    raw_payload  = models.JSONField()
    error        = models.TextField(blank=True)                    # populated when status=failed

    received_at  = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "webhook_events"
        indexes = [
            models.Index(fields=["event_type", "status"]),
            models.Index(fields=["received_at"]),
        ]

    def __str__(self):
        return f"{self.event_id} — {self.event_type} ({self.status})"


# ─────────────────────────────────────────────────────────────────────────────
# GST tax invoices (India)
# ─────────────────────────────────────────────────────────────────────────────

class InvoiceCounter(models.Model):
    """
    Gapless invoice numbering per fiscal year (April–March in India).
    GST law requires a continuous series; a missing number is treated as a
    suppressed invoice and can trigger audits.

    Concurrency: callers MUST use select_for_update inside a transaction:
        with transaction.atomic():
            counter = InvoiceCounter.objects.select_for_update().get(
                fiscal_year="2026-27"
            )
            counter.last_number += 1
            counter.save(update_fields=["last_number"])
    """
    fiscal_year = models.CharField(max_length=7, unique=True)   # e.g. "2026-27"
    last_number = models.PositiveIntegerField(default=0)
    updated_at  = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoice_counters"

    def __str__(self):
        return f"{self.fiscal_year} → #{self.last_number}"


class Invoice(models.Model):
    """
    Indian GST tax invoice. Issued on every successful charge (signup,
    renewal, proration). Distinct from `Payment`:
      - Payment is the Razorpay-side record (what they captured).
      - Invoice is the customer-facing tax document (what we billed).

    The two are linked but separable: a refund creates a credit note linked
    to an Invoice but not to a Payment.
    """
    STATUS_DRAFT    = "draft"
    STATUS_ISSUED   = "issued"
    STATUS_PAID     = "paid"
    STATUS_VOID     = "void"
    STATUS_REFUNDED = "refunded"

    STATUS_CHOICES = [
        (STATUS_DRAFT,    "Draft"),
        (STATUS_ISSUED,   "Issued"),
        (STATUS_PAID,     "Paid"),
        (STATUS_VOID,     "Void"),
        (STATUS_REFUNDED, "Refunded"),
    ]

    # Where this invoice was issued from — audit trail so a silently-broken
    # webhook is detectable (if `reconciler` rows start appearing, the live
    # webhook isn't landing). Blank for legacy rows issued before this field.
    SOURCE_WEBHOOK    = "webhook"      # subscription.charged handler (primary)
    SOURCE_RECONCILER = "reconciler"   # periodic sweep replayed a missed charge
    SOURCE_BACKFILL   = "backfill"     # one-shot management command
    SOURCE_UPGRADE    = "upgrade"      # proration draft / finalize
    SOURCE_CHOICES = [
        (SOURCE_WEBHOOK,    "Webhook"),
        (SOURCE_RECONCILER, "Reconciler"),
        (SOURCE_BACKFILL,   "Backfill"),
        (SOURCE_UPGRADE,    "Upgrade"),
    ]

    subscription   = models.ForeignKey(
        Subscription, on_delete=models.PROTECT, related_name="invoices",
    )
    payment        = models.ForeignKey(
        "Payment", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoices",
    )

    # Charge-scoped idempotency key. The Razorpay payment id that paid for this
    # invoice. This is the durable dedupe key (one capture → one tax invoice):
    # the webhook, the verify path and the reconciler can all race for the same
    # charge, and the partial-unique constraint below guarantees only one
    # Invoice wins. Blank for unpaid DRAFT proration holds (which still dedupe
    # on the period natural key) and for legacy rows.
    razorpay_payment_id = models.CharField(max_length=100, blank=True, db_index=True)
    source              = models.CharField(
        max_length=20, choices=SOURCE_CHOICES, blank=True, default="",
    )

    # Numbering. Composite of fiscal year + counter, e.g. "KYL/2026-27/000123".
    invoice_number = models.CharField(max_length=30, unique=True)
    issued_at      = models.DateTimeField(default=timezone.now)

    # Billing period — copied from the subscription at issue time so a later
    # period change doesn't rewrite history.
    period_start   = models.DateField()
    period_end     = models.DateField()

    # Money. All values in INR, stored ex-paise (₹999.00, not 99900). Decimal
    # for safety on accumulation.
    subtotal_inr   = models.DecimalField(max_digits=10, decimal_places=2)
    cgst_inr       = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    sgst_inr       = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    igst_inr       = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    total_inr      = models.DecimalField(max_digits=10, decimal_places=2)

    # GST metadata.
    gstin           = models.CharField(max_length=15, blank=True)   # customer GSTIN if any
    place_of_supply = models.CharField(max_length=2)                # state code at issue time
    hsn_code        = models.CharField(max_length=10, default="998314")

    pdf_url        = models.URLField(blank=True)                    # S3-compatible storage
    status         = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "invoices"
        indexes = [
            models.Index(fields=["subscription", "issued_at"]),
            models.Index(fields=["status"]),
        ]
        constraints = [
            # One paid capture maps to exactly one tax invoice. Partial (only
            # non-blank ids) so the many blank-id rows — unpaid drafts and
            # legacy invoices — are not forced unique against each other.
            models.UniqueConstraint(
                fields=["razorpay_payment_id"],
                condition=models.Q(razorpay_payment_id__gt=""),
                name="uniq_invoice_razorpay_payment_id_nonblank",
            ),
        ]

    def __str__(self):
        return f"{self.invoice_number} — ₹{self.total_inr} ({self.status})"
