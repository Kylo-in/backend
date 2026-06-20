# apps/flows/services/flow_engine.py
# Core flow execution engine — traverses nodes, evaluates
# conditions, fills slots, and returns the next bot reply.
import re
import logging
from typing import Optional
from asgiref.sync import sync_to_async
from apps.flows.models import FlowDefinition

logger = logging.getLogger(__name__)


# ----------------------------------------------------------
# Template rendering  {{ variable }} → actual value
# ----------------------------------------------------------
def render_template(text: str, data: dict) -> str:
    """Replace {{ variable }} tokens in text with collected slot values."""
    if not text:
        return text

    def replacer(match):
        key = match.group(1).strip()
        # Fall back to empty string so unresolved vars don't leak into bot replies
        return str(data.get(key, ""))

    return re.sub(r"\{\{\s*(\w+)\s*\}\}", replacer, text)


def render_json_template(obj, data: dict):
    """Recursively render {{ }} tokens in a JSON-serialisable structure."""
    if isinstance(obj, str):
        return render_template(obj, data)
    if isinstance(obj, dict):
        return {k: render_json_template(v, data) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_json_template(item, data) for item in obj]
    return obj


# ----------------------------------------------------------
# Condition evaluation
# ----------------------------------------------------------
def _evaluate_condition(condition: dict, data: dict, user_message: str) -> bool:
    """
    Evaluate a single condition against collected slot data or the raw user message.

    Supported operators:
      is_set       — variable has a non-empty value
      equals       — variable == value
      contains     — variable contains value (case-insensitive)
      starts_with  — variable starts with value
      message_contains — raw user message contains value (keyword match)
    """
    variable = condition.get("variable", "")
    operator = condition.get("operator", "is_set")
    value    = condition.get("value", "")

    slot_val = str(data.get(variable, "")).strip().lower()
    cmp_val  = str(value).strip().lower()
    msg      = user_message.strip().lower()

    if operator == "is_set":
        return bool(data.get(variable))
    if operator == "equals":
        return slot_val == cmp_val
    if operator == "contains":
        return cmp_val in slot_val
    if operator == "starts_with":
        return slot_val.startswith(cmp_val)
    if operator == "message_contains":
        return cmp_val in msg

    return False


def evaluate_branches(node: dict, data: dict, user_message: str) -> str | None:
    """
    Evaluate the branches of a condition node and return the target node id.
    Branches are evaluated in order; first match wins.
    A branch with `"default": true` acts as the catch-all.
    """
    branches = node.get("data", {}).get("branches", [])
    default_target = None

    for branch in branches:
        if branch.get("default"):
            default_target = branch.get("next")
            continue

        condition = branch.get("condition", {})
        if _evaluate_condition(condition, data, user_message):
            return branch.get("next")

    return default_target


# ----------------------------------------------------------
# Main FlowEngine class
# ----------------------------------------------------------
class FlowEngine:
    """
    Stateless engine that processes one user message against the current
    FlowSession and returns a bot reply dict (or None to fall back to RAG).

    Usage (async):
        reply = await FlowEngine.process(conversation, user_message)
        if reply is None:
            # use RAG
    """

    @staticmethod
    async def get_active_flow(chatbot):
        """Return the active FlowDefinition for a chatbot, or None.

        is_active=True is the only gate — mode controls fallback behaviour
        (static vs dynamic) but does NOT disable the flow. rag_only is only
        meaningful when is_active=False.
        """
        from apps.flows.models import FlowDefinition

        @sync_to_async
        def _get():
            try:
                return FlowDefinition.objects.get(chatbot=chatbot, is_active=True)
            except FlowDefinition.DoesNotExist:
                return None

        return await _get()

    @staticmethod
    async def get_or_create_session(conversation, flow):
        """Get or create a FlowSession for this conversation."""
        from apps.flows.models import FlowSession

        @sync_to_async
        def _get_or_create():
            session, created = FlowSession.objects.get_or_create(
                conversation=conversation,
                defaults={
                    "flow": flow,
                    "current_node_id": "",
                    "collected_data": {},
                    "is_complete": False,
                },
            )
            if created:
                # Start at the 'start' node
                start_node = flow.get_start_node()
                if start_node:
                    # The start node itself just leads to the first real node
                    first_node_id = flow.get_next_node_id(start_node["id"])
                    session.current_node_id = first_node_id or ""
                    session.save(update_fields=["current_node_id", "updated_at"])
            return session, created

        return await _get_or_create()

    @staticmethod
    async def get_initial_message(chatbot) -> dict | None:
        """
        Returns the bot's opening message for a fresh flow session.
        Called right after the WebSocket connects (instead of/before the user speaks).
        """
        from apps.flows.models import FlowDefinition

        @sync_to_async
        def _get():
            try:
                fd = FlowDefinition.objects.get(chatbot=chatbot, is_active=True)
                start_node = fd.get_start_node()
                if not start_node:
                    return None
                first_node_id = fd.get_next_node_id(start_node["id"])
                if not first_node_id:
                    return None
                first_node = fd.get_node(first_node_id)
                if not first_node:
                    return None
                node_data = first_node.get("data", {})
                text = node_data.get("text") or node_data.get("label", "")
                return {
                    "text": text,
                    "quick_replies": node_data.get("quick_replies", []),
                    "node_type": first_node.get("type"),
                    "node_id": first_node_id,
                }
            except FlowDefinition.DoesNotExist:
                return None

        return await _get()

    @staticmethod
    @sync_to_async
    def _save_session(session, current_node_id: str, collected_data: dict, is_complete: bool):
        session.current_node_id = current_node_id
        session.collected_data  = collected_data
        session.is_complete     = is_complete
        session.save(update_fields=["current_node_id", "collected_data", "is_complete", "updated_at"])

    @staticmethod
    @sync_to_async
    def _get_webhooks_for_node(flow, node_id: str, trigger: str):
        from apps.flows.models import WebhookConfig
        return list(
            WebhookConfig.objects.filter(flow=flow, node_id=node_id, trigger=trigger, is_active=True)
        )

    @staticmethod
    @sync_to_async
    def _create_lead(chatbot, conversation, flow, data: dict):
        from apps.flows.models import LeadCapture
        return LeadCapture.objects.create(
            chatbot=chatbot,
            conversation=conversation,
            flow=flow,
            data=data,
        )

    # ----------------------------------------------------------
    # Entry point
    # ----------------------------------------------------------
    @staticmethod
    async def process(chatbot, conversation, user_message: str) -> dict | None:
        """
        Process user_message against the active flow for this conversation.

        Returns:
            dict with keys:
                text         : str — bot reply text
                quick_replies: list[str] — optional buttons
                node_type    : str — type of next node
                is_lead      : bool — True if lead data was saved
            OR
            None — caller should fall back to RAG
        """
        flow = await FlowEngine.get_active_flow(chatbot)
        if flow is None:
            return None

        session, _created = await FlowEngine.get_or_create_session(conversation, flow)

        if session.is_complete:
            # Flow already completed for this conversation — restart from beginning
            start_node = flow.get_start_node()
            first_node_id = flow.get_next_node_id(start_node["id"]) if start_node else None
            if not first_node_id:
                return None
            first_node = flow.get_node(first_node_id)
            if not first_node:
                return None
            # Reset the session
            await FlowEngine._save_session(session, first_node_id, {}, False)
            nd = first_node.get("data", {})
            return {
                "text": nd.get("text") or nd.get("label", ""),
                "quick_replies": nd.get("quick_replies", []),
                "node_type": first_node.get("type"),
            }

        if not session.current_node_id:
            # No current node — flow misconfigured
            logger.warning(f"FlowSession {session.id} has no current_node_id")
            return None

        current_node = flow.get_node(session.current_node_id)
        if not current_node:
            logger.warning(f"Node '{session.current_node_id}' not found in flow {flow.id}")
            return None

        node_type = current_node.get("type")
        node_data = current_node.get("data", {})
        collected = dict(session.collected_data)

        next_node_id = None

        # ── Fire enter webhooks on current node ────────────────────────────
        enter_webhooks = await FlowEngine._get_webhooks_for_node(flow, current_node["id"], "node_enter")
        for wh in enter_webhooks:
            await FlowEngine._fire_webhook_async(wh, collected, conversation, chatbot, flow)

        # ── Process by node type ────────────────────────────────────────────
        if node_type == "input_collect":
            # Store the user's message as the named variable
            variable = node_data.get("variable", "user_input")
            collected[variable] = user_message
            next_node_id = flow.get_next_node_id(current_node["id"])

        elif node_type == "condition":
            next_node_id = evaluate_branches(current_node, collected, user_message) or None
            # If branches have no 'next' set (only edges wired), fall back to edge navigation
            if not next_node_id:
                next_node_id = flow.get_next_node_id(current_node["id"])

        elif node_type in ("message", "api_call", "lead", "ai_response"):
            # User's reply just advances the flow
            next_node_id = flow.get_next_node_id(current_node["id"])

        else:
            # Unknown node type — advance
            next_node_id = flow.get_next_node_id(current_node["id"])

        # ── Fire exit webhooks on current node ─────────────────────────────
        exit_webhooks = await FlowEngine._get_webhooks_for_node(flow, current_node["id"], "node_exit")
        for wh in exit_webhooks:
            await FlowEngine._fire_webhook_async(wh, collected, conversation, chatbot, flow)

        # ── Handle 'end' or missing next node ──────────────────────────────
        if not next_node_id or next_node_id == "end":
            await FlowEngine._save_session(session, session.current_node_id, collected, True)
            # Save lead data if any meaningful fields collected
            if collected:
                await FlowEngine._create_lead(chatbot, conversation, flow, collected)
            # In dynamic mode, return None to let RAG take over
            if flow.mode == FlowDefinition.MODE_DYNAMIC:
                return None
            return {"text": node_data.get("end_message", "Thanks! Is there anything else I can help you with?"),
                    "quick_replies": [], "node_type": "end", "is_lead": bool(collected)}

        # ── Get next node ──────────────────────────────────────────────────
        next_node = flow.get_node(next_node_id)
        if not next_node:
            logger.warning(f"Next node '{next_node_id}' not found in flow {flow.id}")
            await FlowEngine._save_session(session, next_node_id, collected, True)
            return None

        next_type = next_node.get("type")
        next_data = next_node.get("data", {})

        # ── Save session state ─────────────────────────────────────────────
        is_complete = next_type == "end"
        await FlowEngine._save_session(session, next_node_id, collected, is_complete)

        if is_complete:
            if collected:
                await FlowEngine._create_lead(chatbot, conversation, flow, collected)
            if flow.mode == FlowDefinition.MODE_DYNAMIC:
                return None
            return {"text": next_data.get("text", "Thanks! Anything else?"),
                    "quick_replies": [], "node_type": "end", "is_lead": bool(collected)}

        # ── Build reply from next node ─────────────────────────────────────
        raw_text = next_data.get("text") or next_data.get("label", "")
        reply_text = render_template(raw_text, collected)

        # For 'api_call' nodes: fire the outbound call, optionally inject response
        if next_type == "api_call":
            api_webhooks = await FlowEngine._get_webhooks_for_node(flow, next_node_id, "node_enter")
            for wh in api_webhooks:
                api_result = await FlowEngine._fire_webhook_async(wh, collected, conversation, chatbot, flow)
                if api_result and next_data.get("inject_response"):
                    collected["api_response"] = str(api_result.get("body", ""))
            reply_text = render_template(next_data.get("text", ""), collected)

        # For 'lead' nodes: save captured data
        if next_type == "lead":
            await FlowEngine._create_lead(chatbot, conversation, flow, collected)

        # For 'ai_response' nodes: signal caller to use RAG, optionally store reply
        if next_type == "ai_response":
            return {
                "text": None,          # Caller fills this via RAG
                "use_rag": True,
                "rag_system_prompt": next_data.get("system_prompt", ""),
                "quick_replies": next_data.get("quick_replies", []),
                "node_type": "ai_response",
                "variable": next_data.get("variable"),  # store ai reply here if set
            }

        return {
            "text": reply_text,
            "quick_replies": next_data.get("quick_replies", []),
            "node_type": next_type,
            "is_lead": next_type == "lead",
            "variable": next_data.get("variable"),  # for input_collect nodes
        }

    # ----------------------------------------------------------
    # Webhook execution (async, direct — no Celery for now)
    # ----------------------------------------------------------
    @staticmethod
    async def _fire_webhook_async(webhook, collected: dict, conversation, chatbot, flow) -> dict | None:
        """Fire a webhook HTTP call. Uses asyncio-compatible httpx if available, else requests."""
        import json as _json
        from asgiref.sync import sync_to_async
        from apps.flows.models import WebhookLog

        rendered_url     = render_template(webhook.url, collected)
        rendered_headers = render_json_template(webhook.headers, collected)
        rendered_body    = render_json_template(webhook.body, collected)

        @sync_to_async
        def _call():
            import requests, time
            log = WebhookLog.objects.create(
                webhook=webhook,
                status=WebhookLog.STATUS_PENDING,
                request_body=rendered_body,
            )
            start = time.perf_counter()
            try:
                from apps.core.ssrf import assert_public_url
                # SSRF guard: webhook.url (and {{vars}} interpolated from
                # visitor-collected data) is user-controlled, and the response
                # is surfaced back into the conversation — block internal,
                # loopback, and cloud-metadata targets. A blocked URL raises
                # here and is recorded as a FAILED webhook by the except below.
                assert_public_url(rendered_url)
                resp = requests.request(
                    method=webhook.method,
                    url=rendered_url,
                    headers=rendered_headers,
                    json=rendered_body if webhook.method != "GET" else None,
                    params=rendered_body if webhook.method == "GET" else None,
                    timeout=10,
                )
                duration_ms = int((time.perf_counter() - start) * 1000)
                try:
                    resp_body = resp.json()
                except Exception:
                    resp_body = resp.text[:2000]

                log.status        = WebhookLog.STATUS_SUCCESS if resp.ok else WebhookLog.STATUS_FAILED
                log.http_status   = resp.status_code
                log.response_body = str(resp_body)[:4000]
                log.duration_ms   = duration_ms
                log.save()

                return {"status": resp.status_code, "body": resp_body, "ok": resp.ok}
            except Exception as e:
                duration_ms = int((time.perf_counter() - start) * 1000)
                log.status      = WebhookLog.STATUS_FAILED
                log.error       = str(e)
                log.duration_ms = duration_ms
                log.save()
                logger.error(f"Webhook {webhook.id} failed: {e}")
                return None

        return await _call()


# FlowDefinition is imported at the top of this file.
