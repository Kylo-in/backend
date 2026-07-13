# apps/flows/models.py
# Chatbot Flow System — static/dynamic flows + webhooks + leads
import uuid
from django.db import models
from django.conf import settings


class FlowDefinition(models.Model):
    """
    A complete flow attached to a chatbot.
    Stores all nodes and edges as JSON (React Flow compatible format).

    mode:
      - static   : pure scripted paths, no AI fallback
      - dynamic  : conditional branching + AI fallback when no match
      - rag_only : existing behaviour, flows disabled
    """

    MODE_STATIC  = "static"
    MODE_DYNAMIC = "dynamic"
    MODE_RAG     = "rag_only"

    MODE_CHOICES = [
        (MODE_STATIC,  "Static — scripted flow only"),
        (MODE_DYNAMIC, "Dynamic — flow + AI fallback"),
        (MODE_RAG,     "RAG Only — no flow"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    chatbot = models.OneToOneField(
        "chatbots.Chatbot",
        on_delete=models.CASCADE,
        related_name="flow_definition",
    )

    name = models.CharField(max_length=200, default="Default Flow")
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default=MODE_RAG)
    is_active = models.BooleanField(default=False)

    # React Flow nodes — list of node objects
    # Each node: { id, type, position, data: { label, text, variable, quick_replies, ... } }
    nodes = models.JSONField(default=list, blank=True)

    # React Flow edges — list of edge objects
    # Each edge: { id, source, target, sourceHandle, label }
    edges = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "flow_definitions"

    def __str__(self):
        return f"Flow: {self.name} [{self.mode}] — {self.chatbot.name}"

    def get_node(self, node_id: str) -> dict | None:
        """Return a node dict by id."""
        for node in self.nodes:
            if node.get("id") == node_id:
                return node
        return None

    def get_start_node(self) -> dict | None:
        """Return the node marked as type 'start'."""
        for node in self.nodes:
            if node.get("type") == "start":
                return node
        return None

    def get_next_node_id(self, current_node_id: str, handle: str = "default") -> str | None:
        """
        Follow edge from current_node_id via the given handle.
        handle = 'default' | 'yes' | 'no' | any custom handle label
        """
        for edge in self.edges:
            if edge.get("source") == current_node_id:
                # If a specific sourceHandle is requested, match it
                if handle == "default":
                    # Take the first edge with no specific handle or 'default'
                    src_handle = edge.get("sourceHandle") or "default"
                    if src_handle in ("default", None, ""):
                        return edge.get("target")
                elif edge.get("sourceHandle") == handle:
                    return edge.get("target")
        # Fallback: just take the first outgoing edge
        for edge in self.edges:
            if edge.get("source") == current_node_id:
                return edge.get("target")
        return None


class WebhookConfig(models.Model):
    """
    An outbound HTTP webhook fired when a specific flow node is reached.
    Supports variable interpolation in URL, headers, and body via {{ variable }} syntax.
    """

    METHOD_POST  = "POST"
    METHOD_GET   = "GET"
    METHOD_PUT   = "PUT"
    METHOD_PATCH = "PATCH"

    METHOD_CHOICES = [
        (METHOD_POST,  "POST"),
        (METHOD_GET,   "GET"),
        (METHOD_PUT,   "PUT"),
        (METHOD_PATCH, "PATCH"),
    ]

    TRIGGER_NODE_ENTER = "node_enter"
    TRIGGER_NODE_EXIT  = "node_exit"

    TRIGGER_CHOICES = [
        (TRIGGER_NODE_ENTER, "On entering node"),
        (TRIGGER_NODE_EXIT,  "On leaving node"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    flow = models.ForeignKey(
        FlowDefinition,
        on_delete=models.CASCADE,
        related_name="webhooks",
    )

    # Which node triggers this webhook
    node_id   = models.CharField(max_length=100, help_text="Flow node ID that triggers this webhook")
    trigger   = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default=TRIGGER_NODE_ENTER)

    name      = models.CharField(max_length=200)
    url       = models.TextField(help_text="Endpoint URL. Supports {{ variable }} interpolation.")
    method    = models.CharField(max_length=10, choices=METHOD_CHOICES, default=METHOD_POST)

    # JSON objects — support {{ variable }} tokens in values
    headers   = models.JSONField(default=dict, blank=True, help_text='e.g. {"Authorization": "Bearer {{ api_key }}"}')
    body      = models.JSONField(default=dict, blank=True, help_text='e.g. {"email": "{{ user_email }}", "name": "{{ user_name }}"}')

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "webhook_configs"
        indexes  = [models.Index(fields=["flow", "node_id"])]

    def __str__(self):
        return f"Webhook: {self.name} → {self.url[:60]}"


class FlowSession(models.Model):
    """
    Runtime state of a flow for a single conversation.
    Tracks which node the user is currently at and what data has been collected.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    flow = models.ForeignKey(
        FlowDefinition,
        on_delete=models.CASCADE,
        related_name="sessions",
    )
    conversation = models.OneToOneField(
        "chatbots.Conversation",
        on_delete=models.CASCADE,
        related_name="flow_session",
    )

    # The node the user is currently at
    current_node_id = models.CharField(max_length=100, blank=True)

    # Slot-filled values: { "user_name": "John", "user_email": "john@..." }
    collected_data = models.JSONField(default=dict, blank=True)

    # True once an 'end' node is reached — fall through to RAG after this
    is_complete = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "flow_sessions"

    def __str__(self):
        return f"FlowSession[{self.current_node_id}] — conv {self.conversation_id}"


class LeadCapture(models.Model):
    """
    A captured lead or activity record from a flow conversation.
    Created whenever a flow session completes or a 'lead' node fires.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    chatbot = models.ForeignKey(
        "chatbots.Chatbot",
        on_delete=models.CASCADE,
        related_name="leads",
    )
    conversation = models.ForeignKey(
        "chatbots.Conversation",
        on_delete=models.CASCADE,
        related_name="leads",
        null=True,
        blank=True,
    )
    flow = models.ForeignKey(
        FlowDefinition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="leads",
    )

    # All collected slot data (name, email, phone, etc.) — raw source of truth.
    data = models.JSONField(default=dict)

    # ── Denormalized, queryable copies of the most-used `data` keys ─────────
    # `data` stays the raw bag; these mirror the common contact fields as real
    # indexed columns so the account-wide Leads page can filter / search / sort
    # without scanning JSON. Populated at capture time (capture_lead tool) and
    # backfilled for historical rows (migration 0004).
    name    = models.CharField(max_length=200, blank=True, default="")
    email   = models.CharField(max_length=320, blank=True, default="", db_index=True)
    phone   = models.CharField(max_length=40,  blank=True, default="")
    company = models.CharField(max_length=200, blank=True, default="")

    # Channel the lead arrived on. Denormalized from conversation.source at
    # capture time so it stays filterable without a join and survives even if
    # the conversation is later pruned.
    SOURCE_WIDGET    = "widget"
    SOURCE_MESSENGER = "messenger"
    SOURCE_INSTAGRAM = "instagram"
    SOURCE_WHATSAPP  = "whatsapp"
    SOURCE_API       = "api"
    SOURCE_OTHER     = "other"
    SOURCE_CHOICES = [
        (SOURCE_WIDGET,    "Website widget"),
        (SOURCE_MESSENGER, "Messenger"),
        (SOURCE_INSTAGRAM, "Instagram"),
        (SOURCE_WHATSAPP,  "WhatsApp"),
        (SOURCE_API,       "API"),
        (SOURCE_OTHER,     "Other"),
    ]
    source = models.CharField(
        max_length=20, choices=SOURCE_CHOICES,
        default=SOURCE_WIDGET, db_index=True,
    )

    # ── Dedup / touchpoint tracking ─────────────────────────────────────────
    # A lead is one CONTACT, deduped by email within the account (market
    # standard). `source` is the first/primary channel; `sources` is the full
    # set they came in on; `capture_count` is how many times we captured them;
    # `last_seen_at` is the most recent capture (created_at stays first-seen).
    sources       = models.JSONField(default=list, blank=True)
    capture_count = models.PositiveIntegerField(default=1)
    last_seen_at  = models.DateTimeField(auto_now=True)
    # One entry per capture: [{"source": ..., "at": ISO8601}] — the contact's
    # touchpoint timeline shown in the lead drawer.
    touchpoints   = models.JSONField(default=list, blank=True)

    # Webhook execution result
    webhook_fired    = models.BooleanField(default=False)
    webhook_response = models.JSONField(default=dict, blank=True)
    webhook_error    = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table  = "lead_captures"
        ordering  = ["-created_at"]
        indexes   = [
            models.Index(fields=["chatbot", "-created_at"]),
            models.Index(fields=["source", "-created_at"]),
        ]

    def __str__(self):
        email = self.data.get("email") or self.data.get("user_email", "unknown")
        return f"Lead: {email} — {self.chatbot.name}"

    @classmethod
    def record_capture(cls, *, chatbot, conversation, data, source):
        """Upsert a lead, deduped by email (then phone) within the account.

        Market-standard 'one contact, many touchpoints': a repeat contact updates
        the existing lead — fills blank fields, merges the raw data, records the
        new source, bumps the count and points at the latest conversation —
        instead of creating a duplicate row. Returns (lead, created).
        """
        from django.utils import timezone

        data = data or {}
        email = (data.get("email") or "").strip()
        phone = (data.get("phone") or "").strip()
        owner_id = chatbot.user_id
        # One timeline entry per capture: which channel, which agent, when, and
        # a link back to that specific conversation.
        touchpoint = {
            "source": source or "",
            "at": timezone.now().isoformat(),
            "agent": getattr(chatbot, "name", "") or "",
            "conversation_id": str(conversation.id) if conversation is not None else None,
        }

        # ── Leads tie-in: catalog interest ──────────────────────────────────
        # suggest_from_catalog stashes what the visitor asked about on the
        # conversation (the lead usually doesn't exist yet while they browse).
        # Drain it here — the one chokepoint every capture path (tool, widget
        # form, Meta channels) goes through — into "asked about" timeline
        # events plus lead.data, so the CRM push carries it too.
        catalog_events = []
        interest_titles = []
        if conversation is not None:
            meta = dict(getattr(conversation, "visitor_metadata", None) or {})
            stash = meta.pop("catalog_interests", None) or []
            # Two intent levels, two timeline shapes (mirrors
            # tools.builtin._record_catalog_interest): items the visitor
            # explicitly ASKED about get one event each; items merely SHOWN
            # as cards collapse into ONE grouped browse event — a 6-card
            # batch must never become 6 timeline rows.
            asked = [it for it in stash if it.get("kind") == "asked"]
            shown = [it for it in stash if it.get("kind") != "asked"]

            def _title(it):
                return str(it.get("title") or it.get("sku") or "")[:200]

            common = {
                "source": source or "",
                "agent": touchpoint["agent"],
                "conversation_id": touchpoint["conversation_id"],
            }
            for it in asked:
                catalog_events.append({
                    "event": "catalog_view", "item": _title(it),
                    "sku": it.get("sku"),
                    "at": it.get("at") or touchpoint["at"], **common,
                })
            if shown:
                # items/skus stay parallel (title falls back to the sku) so
                # dedupe can zip them safely.
                catalog_events.append({
                    "event": "catalog_browse",
                    "items": [_title(it) for it in shown],
                    "skus": [it.get("sku") for it in shown],
                    "at": shown[-1].get("at") or touchpoint["at"], **common,
                })
            # Asked-about items lead the interest list — they're the
            # stronger signal (email chips and CRM read this). They're ALSO
            # kept separately in data["catalog_asked"]: "tell me more about
            # X" is a different statement than "was shown X in a batch", and
            # the notification email shows only the former when it exists.
            asked_titles = list(dict.fromkeys(
                [_title(it) for it in asked if _title(it)]
            ))
            interest_titles = list(dict.fromkeys(
                asked_titles + [_title(it) for it in shown if _title(it)]
            ))
            if asked_titles:
                data = dict(data)
                data["catalog_asked"] = asked_titles
            if stash:
                try:
                    conversation.visitor_metadata = meta
                    conversation.save(update_fields=["visitor_metadata"])
                except Exception:
                    pass  # stash drain is best-effort; worst case = dup event
        if interest_titles:
            data = dict(data)
            data["catalog_interests"] = interest_titles

        existing = None
        if email:
            existing = (cls.objects
                        .filter(chatbot__user_id=owner_id, email__iexact=email)
                        .order_by("created_at").first())
        elif phone:
            existing = (cls.objects
                        .filter(chatbot__user_id=owner_id, phone=phone)
                        .order_by("created_at").first())

        def _t(key, limit):
            return str(data.get(key) or "")[:limit]

        if existing is not None:
            merged = dict(existing.data or {})
            prior_interests = list(merged.get("catalog_interests") or [])
            prior_asked = list(merged.get("catalog_asked") or [])
            for k, v in data.items():
                if v:
                    merged[k] = v
            if interest_titles:
                # Union, not overwrite — a repeat contact accumulates interests.
                merged["catalog_interests"] = list(
                    dict.fromkeys(prior_interests + interest_titles)
                )[:20]
            if data.get("catalog_asked"):
                merged["catalog_asked"] = list(
                    dict.fromkeys(prior_asked + list(data["catalog_asked"]))
                )[:20]
            existing.data = merged
            existing.name = existing.name or _t("name", 200)
            existing.email = existing.email or _t("email", 320)
            existing.phone = existing.phone or _t("phone", 40)
            existing.company = existing.company or _t("company", 200)
            srcs = list(existing.sources or [])
            for s in (existing.source, source):
                if s and s not in srcs:
                    srcs.append(s)
            existing.sources = srcs
            # Promote the primary (indexed) source: a capture from a REAL
            # channel must win over a prior "other" (dashboard "Test your bot")
            # capture, otherwise the merged lead stays source="other" and the
            # account Leads page — which excludes "other" — hides it forever.
            # Most-recent real channel wins.
            _real = {cls.SOURCE_WIDGET, cls.SOURCE_MESSENGER, cls.SOURCE_INSTAGRAM,
                     cls.SOURCE_WHATSAPP, cls.SOURCE_API}
            if source in _real:
                existing.source = source
            existing.capture_count = (existing.capture_count or 1) + 1
            # Catalog events go before the capture touchpoint (they happened
            # first), deduped by sku against events already on the timeline
            # (both per-item views and grouped browse events).
            seen_skus = set()
            for t in existing.touchpoints or []:
                if t.get("event") == "catalog_view":
                    seen_skus.add(t.get("sku"))
                elif t.get("event") == "catalog_browse":
                    seen_skus.update(t.get("skus") or [])
            new_events = []
            for e in catalog_events:
                if e.get("event") == "catalog_browse":
                    keep = [(s, i) for s, i in zip(e.get("skus") or [],
                                                   e.get("items") or [])
                            if s not in seen_skus]
                    if keep:
                        new_events.append({**e,
                                           "skus": [s for s, _ in keep],
                                           "items": [i for _, i in keep]})
                elif e.get("sku") not in seen_skus:
                    new_events.append(e)
            existing.touchpoints = (
                list(existing.touchpoints or []) + new_events + [touchpoint]
            )
            if conversation is not None:
                existing.conversation = conversation
            existing.save()
            return existing, False

        lead = cls.objects.create(
            chatbot=chatbot, conversation=conversation, data=data,
            name=_t("name", 200), email=_t("email", 320),
            phone=_t("phone", 40), company=_t("company", 200),
            source=source, sources=[source] if source else [],
            touchpoints=catalog_events + [touchpoint],
        )
        return lead, True


class WebhookLog(models.Model):
    """Audit log for every outbound webhook call."""

    STATUS_SUCCESS = "success"
    STATUS_FAILED  = "failed"
    STATUS_PENDING = "pending"

    STATUS_CHOICES = [
        (STATUS_SUCCESS, "Success"),
        (STATUS_FAILED,  "Failed"),
        (STATUS_PENDING, "Pending"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    webhook      = models.ForeignKey(WebhookConfig, on_delete=models.SET_NULL, null=True, related_name="logs")
    lead         = models.ForeignKey(LeadCapture, on_delete=models.SET_NULL, null=True, blank=True, related_name="webhook_logs")

    status       = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    http_status  = models.IntegerField(null=True, blank=True)
    request_body = models.JSONField(default=dict, blank=True)
    response_body= models.TextField(blank=True)
    error        = models.TextField(blank=True)
    duration_ms  = models.IntegerField(default=0)

    fired_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "webhook_logs"
        ordering = ["-fired_at"]
