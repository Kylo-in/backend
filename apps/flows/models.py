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

    # All collected slot data (name, email, phone, etc.)
    data = models.JSONField(default=dict)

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
        ]

    def __str__(self):
        email = self.data.get("email") or self.data.get("user_email", "unknown")
        return f"Lead: {email} — {self.chatbot.name}"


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
