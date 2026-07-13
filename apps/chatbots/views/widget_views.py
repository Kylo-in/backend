# apps/chatbots/views/widget_views.py
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.clickjacking import xframe_options_exempt
from django.http import JsonResponse, HttpResponse
from django.shortcuts import render, get_object_or_404
from django.utils import timezone
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.chatbots.services.chatbot_service import ChatbotService
from apps.billing.services.gates_service import (
    check_chatbot_usage_allowed_for_owner,
    check_message_limit,
    increment_conversation_count,
)
from apps.chatbots.services.widget_rate_limit import check_widget_message_rate
from apps.chatbots.services.preview_token import is_valid_preview_token
from apps.chatbots.tasks import generate_widget_reply, _build_widget_reply
from django.core.exceptions import PermissionDenied
from asgiref.sync import async_to_sync
import json
import re
import uuid
import logging

logger = logging.getLogger(__name__)


# Fallback shown when a bot hasn't customised its starters — mirrors the
# dashboard Behaviour tab's DEFAULT_STARTERS so the editor and the live widget
# agree. The editor shows these as a placeholder; if the user never edits a row
# they're never persisted, so the stored list stays empty. Without this
# fallback the widget would render no starter chips at all.
DEFAULT_SUGGESTED_PROMPTS = [
    "What are your opening hours?",
    "How do I get in touch?",
    "Tell me about your services",
]


def _preview_reply(chatbot, user_message, history):
    """
    Run the RAG pipeline statelessly for an ephemeral preview / test chat.

    `history` is the client-held transcript ([{"role","content"}, …]) — the
    dashboard preview keeps the conversation in memory and replays it here so
    the model has context WITHOUT us persisting anything. No Conversation /
    Message rows are written and no usage is metered. The owner is testing
    their own bot; it must never touch the inbox, analytics or quota.
    """
    conversation_history = [
        {"role": m.get("role"), "content": m.get("content", "")}
        for m in history
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
    ][-20:]  # cap replayed context

    response_text = "I'm sorry, I encountered an error. Please try again."
    citations = []
    catalog_cards = None
    quick_replies = None
    try:
        response_data = async_to_sync(ChatbotService.generate_response)(
            chatbot=chatbot,
            user_message=user_message,
            conversation_history=conversation_history,
            conversation=None,
        )
        response_text = response_data.get("answer", response_text)
        citations = response_data.get("sources", [])
        catalog_cards = response_data.get("catalog_cards")
        quick_replies = response_data.get("quick_replies")
    except Exception as e:
        logger.exception("Preview reply error for chatbot %s: %s", chatbot.id, e)

    avatar_data = {"url": chatbot.avatar.image_url} if chatbot.avatar else None
    return JsonResponse({
        'success': True,
        'preview': True,
        'response': response_text,
        'citations': citations,
        'conversation_id': 'preview',   # sentinel — never a real row
        'message_id': None,
        'avatar': avatar_data,
        'catalog_cards': catalog_cards,
        'quick_replies': quick_replies,
    })


def _preview_stream_response(chatbot, user_message, history):
    """
    SSE variant of `_preview_reply`: stream tokens to the dashboard test chat as
    they generate, so the owner's preview feels as live as the deployed widget.

    Generation runs in a background thread (so this sync WSGI worker can yield as
    tokens arrive); `on_delta` pushes the growing text onto a queue the SSE
    generator drains. Owner-only + throttled, so holding a worker thread for the
    stream's lifetime is acceptable. Nothing is persisted or metered — identical
    semantics to `_preview_reply`, just streamed.
    """
    import queue as _queue
    import threading
    from django.db import connection
    from django.http import StreamingHttpResponse

    conversation_history = [
        {"role": m.get("role"), "content": m.get("content", "")}
        for m in history
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")
    ][-20:]

    q = _queue.Queue()
    _SENTINEL = object()

    def on_delta(text_so_far):
        # generate_response throttles these to ~10/s and hands us the full
        # accumulated text each time — the client just re-renders it.
        q.put(("partial", text_so_far))

    def _run():
        try:
            data = async_to_sync(ChatbotService.generate_response)(
                chatbot=chatbot,
                user_message=user_message,
                conversation_history=conversation_history,
                on_delta=on_delta,
            )
            q.put(("done", {
                "answer": data.get("answer", ""),
                "sources": data.get("sources", []),
                "catalog_cards": data.get("catalog_cards"),
                "quick_replies": data.get("quick_replies"),
            }))
        except Exception as exc:
            logger.exception("Preview stream error for chatbot %s: %s", chatbot.id, exc)
            q.put(("error", "I'm sorry, I encountered an error. Please try again."))
        finally:
            q.put(_SENTINEL)
            try:
                connection.close()   # release this thread's own DB connection
            except Exception:
                pass

    threading.Thread(target=_run, daemon=True).start()

    def event_stream():
        # A leading comment line flushes headers immediately and defeats any
        # proxy that waits for first output before streaming.
        yield ": open\n\n"
        while True:
            item = q.get()
            if item is _SENTINEL:
                break
            kind, payload = item
            yield "data: " + json.dumps({"type": kind, "payload": payload}) + "\n\n"

    resp = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    resp["Cache-Control"] = "no-cache"
    resp["X-Accel-Buffering"] = "no"   # tell nginx not to buffer the stream
    return resp


@csrf_exempt
def widget_preview_stream(request, token):
    """
    POST /api/v1/chatbots/widget/<token>/preview-stream/

    SSE endpoint for the dashboard "Test your bot" chat. Requires a valid signed
    preview token (minted by the authenticated owner), runs the AI statelessly
    and streams tokens as they generate. Public visitors can't reach it (no
    preview token), and the same subscription + rate gates as the normal preview
    apply.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        chatbot = Chatbot.objects.select_related('avatar', 'user').prefetch_related('knowledge_sources').get(
            embed_token=token, is_active=True, is_deleted=False,
        )
        data = json.loads(request.body)
        user_message = (data.get('message') or '').strip()
        if not user_message:
            return JsonResponse({'error': 'Message is required'}, status=400)

        # Streaming preview is owner-only — a valid signed token is mandatory.
        if not is_valid_preview_token(data.get('preview_token'), chatbot):
            return JsonResponse({'error': 'Invalid preview token'}, status=403)

        try:
            check_chatbot_usage_allowed_for_owner(chatbot.user)
            check_message_limit(chatbot.user)
        except PermissionDenied as e:
            return JsonResponse({'error': 'subscription_required', 'message': str(e)}, status=402)

        rate = check_widget_message_rate(
            token=token, ip=request.META.get('REMOTE_ADDR'), message_length=len(user_message),
        )
        if not rate.allowed:
            resp = JsonResponse({'error': 'rate_limited', 'message': rate.reason}, status=429)
            if rate.retry_after:
                resp['Retry-After'] = str(rate.retry_after)
            return resp

        raw_history = data.get('history') or []
        raw_history = raw_history[:200] if isinstance(raw_history, list) else []
        return _preview_stream_response(chatbot, user_message, raw_history)

    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid chatbot token'}, status=404)
    except Exception as e:
        logger.exception("Widget preview-stream error: %s", e)
        return JsonResponse({'error': 'Something went wrong. Please try again.'}, status=500)


@xframe_options_exempt
def serve_widget_js(request):
    """Serve the main widget JavaScript loader file."""
    context = {
        'api_base_url': request.build_absolute_uri('/api/v1/'),
        'ws_protocol': 'wss' if request.is_secure() else 'ws',
        'host': request.get_host()
    }
    
    response = render(
        request,
        'widget/widget.js',
        context,
        content_type='application/javascript; charset=utf-8'
    )
    
    # Don't long-cache the loader while it's still evolving, otherwise widget
    # fixes don't reach embedded sites for up to an hour. Revalidate each load;
    # bump to a longer max-age once the widget is stable for production.
    response['Cache-Control'] = 'no-cache, must-revalidate'
    response['Access-Control-Allow-Origin'] = '*'

    return response


@xframe_options_exempt
def serve_embed_js(request, token):
    """
    One-line embed: <script src="/embed/<token>.js" async></script>

    Serves the same loader as serve_widget_js, but with the token from the URL
    baked in so the script self-initialises — no separate kylo('init') call.
    Keeps the snippet a single tag (Noupe-style). Existing installs that use
    widget.js + kylo('init') keep working unchanged.
    """
    from django.template.loader import render_to_string
    import json

    context = {
        'api_base_url': request.build_absolute_uri('/api/v1/'),
        'ws_protocol': 'wss' if request.is_secure() else 'ws',
        'host': request.get_host(),
    }
    loader = render_to_string('widget/widget.js', context, request=request)
    auto_init = (
        "\n;try{window.kylo&&window.kylo('init',{token:"
        + json.dumps(token)
        + "});}catch(e){}\n"
    )
    response = HttpResponse(
        loader + auto_init,
        content_type='application/javascript; charset=utf-8',
    )
    response['Cache-Control'] = 'no-cache, must-revalidate'
    response['Access-Control-Allow-Origin'] = '*'
    return response


@xframe_options_exempt
def serve_widget_iframe(request, token):
    """Serve the chat widget HTML interface with avatar support."""
    try:
        # ✔️ Include avatar data in select_related
        chatbot = Chatbot.objects.select_related('user', 'avatar').get(
            embed_token=token,
            is_embed_enabled=True,
            is_active=True
        )

        # ✔️ Subscription gate: if owner's trial/plan has expired, block the widget
        try:
            check_chatbot_usage_allowed_for_owner(chatbot.user)
        except PermissionDenied:
            return render(request, 'widget/error.html', {
                'error': 'Chatbot unavailable',
                'message': 'This chatbot is currently unavailable. Please try again later.'
            }, status=402)

        ws_protocol = 'wss' if request.is_secure() else 'ws'
        ws_url = f"{ws_protocol}://{request.get_host()}/ws/widget/{token}/"

        # Merge widget config. `welcome_message` is no longer stored inside
        # widget_config — it's the bot's `initial_greeting` column, a single
        # source of truth shared with the RAG service. We compute the final
        # welcome here so the template's `{{ config.welcome_message }}`
        # doesn't need to change: flow override beats the column, the column
        # beats nothing.
        widget_config = dict(chatbot.widget_config) if chatbot.widget_config else {}
        widget_config.pop("welcome_message", None)
        welcome_text = chatbot.initial_greeting or ""

        flow_quick_replies = []
        try:
            from apps.flows.models import FlowDefinition
            flow = FlowDefinition.objects.filter(chatbot=chatbot, is_active=True).first()
            if flow:
                start = flow.get_start_node()
                if start:
                    first_id = flow.get_next_node_id(start["id"])
                    first_node = flow.get_node(first_id) if first_id else None
                    if first_node:
                        nd = first_node.get("data", {})
                        flow_text = nd.get("text") or nd.get("label", "")
                        if flow_text:
                            welcome_text = flow_text
                            flow_quick_replies = nd.get("quick_replies", [])
        except Exception:
            pass

        widget_config["welcome_message"] = welcome_text

        context = {
            'chatbot': chatbot,
            'token': token,
            'websocket_url': ws_url,
            'config': widget_config,
            'flow_quick_replies': flow_quick_replies,
            'suggested_prompts': chatbot.suggested_prompts or DEFAULT_SUGGESTED_PROMPTS,
            'avatar_url': chatbot.avatar.image_url if chatbot.avatar else None,
            'avatar_name': chatbot.avatar_name,
        }

        response = render(request, 'widget/chatbot_widget.html', context)
        response['Access-Control-Allow-Origin'] = '*'
        response['X-Frame-Options'] = 'ALLOWALL'
        # The widget HTML is config-driven and changes often — never let the
        # browser serve a stale cached copy (that's what made layout fixes not
        # show up without a hard refresh).
        response['Cache-Control'] = 'no-cache, no-store, must-revalidate'

        return response

    except Chatbot.DoesNotExist:
        return render(request, 'widget/error.html', {
            'error': 'Invalid chatbot token',
            'message': 'This chatbot does not exist or has been disabled'
        }, status=404)


@xframe_options_exempt
def serve_widget_preview(request, token):
    """Full-page preview of the widget with avatar."""
    try:
        chatbot = get_object_or_404(
            Chatbot.objects.select_related('avatar'),
            embed_token=token,
            is_deleted=False,
        )

        # Optional `?site=` — the user's own website, shown as a full-bleed
        # background behind the live widget so the preview looks like a real
        # embed. Accept full http(s) URLs or a bare domain; reject anything
        # else (javascript:, data:, …) so it can't become an injection vector.
        raw_site = (request.GET.get('site') or '').strip()
        site_url = ''
        if raw_site:
            if re.match(r'^https?://', raw_site, re.IGNORECASE):
                site_url = raw_site
            elif '://' not in raw_site and re.match(r'^[\w.-]+\.[\w.-]+', raw_site):
                site_url = 'https://' + raw_site

        # Optional `?pt=` — an opaque signed preview token minted by the
        # dashboard. We don't validate it here (the message endpoint does); we
        # just forward it so the embedded widget runs in ephemeral mode and its
        # test chats are never stored. Restrict charset so it can't inject.
        raw_pt = (request.GET.get('pt') or '').strip()
        preview_token = raw_pt if re.match(r'^[\w:.\-]+$', raw_pt) else ''

        return render(request, 'widget/preview.html', {
            'chatbot': chatbot,
            'token': token,
            'base_url': f"{request.scheme}://{request.get_host()}",
            'site_url': site_url,
            'preview_token': preview_token,
            # ✅ NEW: Avatar info
            'avatar_url': chatbot.avatar.image_url if chatbot.avatar else None,
            'avatar_name': chatbot.avatar_name,
        })
    except Chatbot.DoesNotExist:
        return HttpResponse("Chatbot not found", status=404)


@csrf_exempt
def widget_get_config(request, token):
    """
    Get widget configuration including avatar.
    
    RESPONSE:
    {
        "success": true,
        "config": {
            "position": "bottom-right",
            "primary_color": "#0066FF",
            ...
        },
        "chatbot_name": "My Chatbot",
        "avatar": {
            "url": "https://...",
            "name": "Assistant"
        }
    }
    """
    try:
        chatbot = Chatbot.objects.select_related('avatar').get(
            embed_token=token,
            is_embed_enabled=True,
            is_active=True
        )
        
        # ✅ Prepare avatar data
        avatar_data = None
        if chatbot.avatar:
            avatar_data = {
                "url": chatbot.avatar.image_url,
            }
        
        # Resolve the welcome message from `Chatbot.initial_greeting` (the
        # single source of truth) and let an active flow override it with
        # its first-node text. Anything stale in `widget_config` is dropped
        # so clients don't accidentally render an old value.
        config = dict(chatbot.widget_config) if chatbot.widget_config else {}
        config.pop("welcome_message", None)
        welcome_text = chatbot.initial_greeting or ""

        try:
            from apps.flows.models import FlowDefinition
            flow = FlowDefinition.objects.filter(chatbot=chatbot, is_active=True).first()
            if flow:
                start = flow.get_start_node()
                if start:
                    first_id = flow.get_next_node_id(start["id"])
                    first_node = flow.get_node(first_id) if first_id else None
                    if first_node:
                        nd = first_node.get("data", {})
                        flow_text = nd.get("text") or nd.get("label", "")
                        if flow_text:
                            welcome_text = flow_text
                            config["welcome_quick_replies"] = nd.get("quick_replies", [])
        except Exception:
            pass

        config["welcome_message"] = welcome_text

        response = JsonResponse({
            'success': True,
            'config': config,
            'chatbot_name': chatbot.avatar_name,
            'avatar': avatar_data,
            # Clickable starter questions shown before user types anything
            'suggested_prompts': chatbot.suggested_prompts or DEFAULT_SUGGESTED_PROMPTS,
        })
        # The loader script (widget.js) fetches this from the customer's own
        # domain — a cross-origin request. Without an explicit allow-origin the
        # fetch is blocked and the launcher button falls back to default colors
        # (the iframe still renders correctly because iframes aren't CORS-gated).
        # Same wildcard the other public widget endpoints already use.
        response['Access-Control-Allow-Origin'] = '*'
        return response

    except Chatbot.DoesNotExist:
        response = JsonResponse({
            'success': False,
            'error': 'Invalid token'
        }, status=404)
        response['Access-Control-Allow-Origin'] = '*'
        return response


@csrf_exempt
def widget_send_message(request, token):
    """
    REST API endpoint for widget messages with avatar support.
    Returns avatar info in response for consistent display.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        # ✔️ Pre-fetch avatar. We DON'T require is_embed_enabled in the query so
        # an owner can preview a bot before it's deployed; the embed gate is
        # re-applied below for non-preview (public) traffic.
        chatbot = Chatbot.objects.select_related('avatar', 'user').prefetch_related('knowledge_sources').get(
            embed_token=token,
            is_active=True,
            is_deleted=False,
        )

        data = json.loads(request.body)
        user_message = data.get('message', '').strip()

        if not user_message:
            return JsonResponse({'error': 'Message is required'}, status=400)

        # ── Ephemeral preview / test chat ───────────────────────────
        # A valid signed preview token (minted by the authenticated owner in
        # the dashboard) switches us to a stateless path: run the AI but
        # persist NOTHING and meter NOTHING. This keeps in-app test chats out
        # of the inbox, analytics and usage counters. The token can't be forged
        # from the public endpoint, so anonymous visitors can't reach it.
        is_preview = is_valid_preview_token(data.get('preview_token'), chatbot)

        # ✔️ Zero-leakage gate: owner's subscription is checked on BOTH paths
        # (preview AND public). Preview was previously bypassing this — a
        # trial-expired owner could mint a token, then curl-loop this endpoint
        # for unlimited free LLM until the token's 1h TTL expired. Even though
        # preview doesn't increment the counter, the LLM call still costs us,
        # so the gate applies to it too.
        try:
            check_chatbot_usage_allowed_for_owner(chatbot.user)
            check_message_limit(chatbot.user)
        except PermissionDenied as e:
            return JsonResponse({
                'error': 'subscription_required',
                'message': str(e),
            }, status=402)

        # Embed-enabled check is the ONE thing that stays preview-conditional.
        # An owner previewing their own un-deployed bot should be able to test
        # it; an anonymous visitor reaching a non-embedded bot is invalid.
        if not is_preview:
            if not chatbot.is_embed_enabled:
                return JsonResponse({'success': False, 'error': 'Invalid token'}, status=404)

        # ── Abuse + cost guards ─────────────────────────────────────
        # Public unauth endpoint → without these a malicious visitor or
        # a buggy embed loop can directly spend the customer's OpenAI
        # budget. Three concentric limits: per-IP/min, per-token/min,
        # per-token/day. Applied to preview too — cheap and bounded.
        rate = check_widget_message_rate(
            token=token,
            ip=request.META.get('REMOTE_ADDR'),
            message_length=len(user_message),
        )
        if not rate.allowed:
            headers = {}
            if rate.retry_after:
                headers['Retry-After'] = str(rate.retry_after)
            resp = JsonResponse(
                {'error': 'rate_limited', 'message': rate.reason},
                status=429,
            )
            for k, v in headers.items():
                resp[k] = v
            return resp

        # Stateless preview reply — no Conversation/Message writes, no metering.
        if is_preview:
            # Bound the client-supplied transcript before processing (a hostile
            # client could otherwise send a huge list to exhaust memory).
            raw_history = data.get('history') or []
            if isinstance(raw_history, list):
                raw_history = raw_history[:200]
            else:
                raw_history = []
            return _preview_reply(chatbot, user_message, raw_history)

        conversation_id = data.get('conversation_id')
        session_id = data.get('session_id', str(uuid.uuid4()))
        
        # Get or create conversation
        if conversation_id:
            try:
                conversation = Conversation.objects.get(
                    id=conversation_id,
                    chatbot=chatbot
                )
            except Conversation.DoesNotExist:
                conversation = None
        else:
            conversation = None

        # ── Inactivity sessionisation ─────────────────────────────────────
        # A visitor who returns after a long gap should start a FRESH
        # conversation (and be metered as a new one) rather than forever
        # appending to one thread. If the resolved conversation's last
        # activity is older than CONVERSATION_INACTIVITY_MINUTES, drop it so
        # the block below creates a new one.
        if conversation:
            from django.conf import settings as _settings
            from datetime import timedelta
            window = timedelta(minutes=getattr(_settings, "CONVERSATION_INACTIVITY_MINUTES", 30))
            last_active = (
                conversation.last_message_at
                or conversation.updated_at
                or conversation.created_at
            )
            if last_active and (timezone.now() - last_active) > window:
                conversation = None

        # Track whether this request opened a brand-new conversation
        # thread so we can bump the usage counter exactly once per
        # conversation (Chatbase-style metering).
        is_new_conversation = False
        if not conversation:
            visitor_metadata = {
                'name': data.get('visitor_name', ''),
                'email': data.get('visitor_email', ''),
                'referrer': request.META.get('HTTP_REFERER', ''),
                'user_agent': request.META.get('HTTP_USER_AGENT', ''),
                'ip': request.META.get('REMOTE_ADDR', ''),
            }

            conversation = Conversation.create_widget_conversation(
                chatbot=chatbot,
                session_id=session_id,
                title=user_message[:100],
                **visitor_metadata
            )
            is_new_conversation = True
        
        # Save user message
        user_msg = Message.objects.create(
            conversation=conversation,
            role=Message.ROLE_USER,
            content=user_message
        )

        # Keep last_message_at fresh on every inbound message so the
        # inactivity sessionisation check above reads an accurate timestamp.
        conversation.last_message_at = timezone.now()
        conversation.save(update_fields=["last_message_at", "updated_at"])

        # ── Human takeover gate ───────────────────────────────────
        # A human agent has taken over this conversation: do NOT run the AI.
        # The visitor's message is already persisted above; we just bump the
        # timestamp and return a marker. The widget shows no AI bubble and
        # relies on history polling to receive the agent's reply. No usage is
        # metered because no AI call is made.
        if conversation.human_active:
            conversation.last_message_at = timezone.now()
            conversation.save(update_fields=["last_message_at", "updated_at"])
            return JsonResponse({
                'success': True,
                'human_active': True,
                'conversation_id': str(conversation.id),
            })

        # ── Generate the AI reply OFF the web request ───────────────
        # The visitor's message is persisted above. We hand the OpenAI round-trip
        # to a Celery worker so this WSGI worker isn't blocked for seconds — it
        # returns 202 + a task_id immediately and the widget polls /reply-status/.
        # If the broker is unavailable we fall back to running it inline so chat
        # still works (just blocking, as before).
        avatar_data = {"url": chatbot.avatar.image_url} if chatbot.avatar else None
        try:
            task = generate_widget_reply.delay(
                str(conversation.id), str(user_msg.id), user_message, is_new_conversation,
            )
            return JsonResponse({
                'success': True,
                'pending': True,
                'task_id': task.id,
                'conversation_id': str(conversation.id),
                'avatar': avatar_data,
            }, status=202)
        except Exception as enqueue_exc:
            logger.warning(
                "Celery enqueue failed (%s) — generating widget reply inline.",
                enqueue_exc,
            )
            result = _build_widget_reply(
                str(conversation.id), str(user_msg.id), user_message, is_new_conversation,
            )
            payload = {k: v for k, v in result.items() if k != "quick_replies"}
            if result.get("quick_replies"):
                payload["quick_replies"] = result["quick_replies"]
            return JsonResponse(payload)

    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid chatbot token'}, status=404)
    except Exception as e:
        # Public, unauthenticated endpoint — log the detail, return a generic
        # message so internal error text (stack/DB details) never leaks.
        logger.exception(f"Widget message error: {e}")
        return JsonResponse(
            {'error': 'Something went wrong handling your message. Please try again.'},
            status=500,
        )


@csrf_exempt
def widget_reply_status(request, token):
    """
    GET /api/v1/chatbots/widget/<token>/reply-status/?task_id=<id>

    Polled by the widget after a 202 from /message/. Reports the Celery task's
    state and, once ready, relays the generated reply. task_ids are random and
    only returned to the client that created them, so this stays per-visitor.
    """
    task_id = request.GET.get('task_id')
    if not task_id:
        return JsonResponse({'error': 'task_id required'}, status=400)

    try:
        from kylobackend.celery import app as celery_app
        res = celery_app.AsyncResult(task_id)
        state = res.state
    except Exception as exc:
        logger.warning("reply-status lookup failed for %s: %s", task_id, exc)
        return JsonResponse({'status': 'pending'})

    if state in ('PENDING', 'RECEIVED', 'STARTED', 'RETRY'):
        # Relay any partial text the worker has streamed to Redis so the widget
        # can render a live typing effect instead of waiting for the full reply.
        # Best-effort: if the cache read fails or nothing's there yet, fall back
        # to a plain "pending" and the widget keeps polling.
        try:
            from django.core.cache import cache
            partial = cache.get(f"widget_stream:{task_id}")
        except Exception:
            partial = None
        if partial:
            return JsonResponse({'status': 'streaming', 'response': partial})
        return JsonResponse({'status': 'pending'})

    if state == 'SUCCESS':
        result = res.result if isinstance(res.result, dict) else {}
        return JsonResponse({'status': 'ready', **result})

    # FAILURE / REVOKED / unknown
    return JsonResponse({
        'status': 'error',
        'response': "I'm sorry, I encountered an error. Please try again.",
    })


@csrf_exempt
def widget_submit_lead(request, token):
    """
    POST /api/v1/chatbots/widget/<token>/lead/

    Save a lead submitted via the inline form the agent rendered in the widget.
    Body: {"conversation_id"?, "session_id"?, "data": {name?, email?, phone?, company?, notes?}}.
    At least an email or phone is required.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        chatbot = Chatbot.objects.get(embed_token=token, is_active=True, is_deleted=False)
    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid token'}, status=404)

    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    import re
    raw = body.get('data') if isinstance(body.get('data'), dict) else {}
    _LIMITS = {'name': 100, 'email': 254, 'phone': 30, 'company': 120, 'notes': 1000}
    data = {}
    for k in ('name', 'email', 'phone', 'company', 'notes'):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            data[k] = v.strip()[:_LIMITS.get(k, 200)]

    # Server-side validation (defense-in-depth — never trust the client form).
    # Invalid contact fields are dropped; at least one valid contact is required.
    email = data.get('email')
    if email:
        email = email.lower()
        if re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$", email):
            data['email'] = email
        else:
            data.pop('email')
    phone = data.get('phone')
    if phone:
        # Optional leading +, then 7–15 digits with only space/dot/dash/paren
        # separators. An internal '+' or any stray character (e.g. "946142+23")
        # fails the pattern and the phone is dropped as invalid.
        if re.match(r"^\+?[\d(][\d\s().\-]{5,}$", phone.strip()):
            digits = re.sub(r"\D", "", phone)
            if not (7 <= len(digits) <= 15):
                data.pop('phone')
        else:
            data.pop('phone')

    # Enforce the SAME required fields the rendered form uses — defense-in-depth
    # and keeps the widget consistent with Messenger/Instagram, which require the
    # same set. (A bypassed/old client can otherwise submit partial data.)
    # Resolve required fields from the SAME canonical helper the form renderer
    # uses, so server validation and the rendered form can never disagree.
    # (`capture_lead.fields` is a {field: mode} dict — iterating it as a list of
    # field objects was the AttributeError: 'str' object has no attribute 'get'.)
    from apps.chatbots.channels.adapters import resolve_required_lead_keys
    _cfg = (chatbot.tool_config or {}).get('capture_lead') or {}
    _required = resolve_required_lead_keys(_cfg)
    _missing = [k for k in _required if not data.get(k)]
    if _missing:
        return JsonResponse(
            {'error': 'Please provide: ' + ', '.join(_missing) + '.', 'missing': _missing},
            status=400,
        )
    if not (data.get('email') or data.get('phone')):
        return JsonResponse({'error': 'A valid email or phone is required.'}, status=400)

    conversation = None
    conv_id = body.get('conversation_id')
    if conv_id:
        try:
            conversation = Conversation.objects.filter(id=conv_id, chatbot=chatbot).first()
        except Exception:
            conversation = None

    from apps.flows.models import LeadCapture

    # Denormalized source for the Leads page. This is the widget endpoint, so
    # the channel is "widget" unless the linked conversation says otherwise.
    _src = LeadCapture.SOURCE_WIDGET
    _cs = getattr(conversation, "source", None) if conversation is not None else None
    if _cs in ("widget", "messenger", "instagram", "api"):
        _src = _cs

    try:
        # Upsert: dedupe by email/phone within the account (one contact, many
        # touchpoints) and mirror into the indexed columns for the Leads page.
        lead, created = LeadCapture.record_capture(
            chatbot=chatbot, conversation=conversation, data=data, source=_src,
        )
    except Exception as e:
        logger.exception("widget_submit_lead failed: %s", e)
        return JsonResponse({'error': 'Could not save'}, status=500)

    # Notify the owner only on a brand-new contact — best-effort, after commit.
    if created:
        try:
            from django.db import transaction
            from apps.flows.tasks import notify_new_lead
            transaction.on_commit(lambda: notify_new_lead.delay(str(lead.id)))
        except Exception:
            logger.warning("widget_submit_lead: could not enqueue new-lead notification", exc_info=True)

    # Flag the conversation so the agent knows the details are in and stops
    # asking / telling the visitor to fill the form (read in generate_with_tools).
    if conversation is not None:
        try:
            meta = dict(conversation.visitor_metadata or {})
            meta["lead_captured"] = True
            conversation.visitor_metadata = meta
            conversation.save(update_fields=["visitor_metadata"])
        except Exception:
            pass

    # Optional outbound webhook configured on the capture_lead skill (SSRF-guarded).
    webhook_url = ((chatbot.tool_config or {}).get('capture_lead') or {}).get('webhook_url')
    if webhook_url:
        try:
            from apps.core.ssrf import assert_public_url
            assert_public_url(webhook_url)
            import requests
            resp = requests.post(webhook_url, json={'lead': data}, timeout=8, allow_redirects=False)
            lead.webhook_fired = True
            lead.webhook_response = {'status': resp.status_code}
            lead.save(update_fields=['webhook_fired', 'webhook_response'])
        except Exception as e:
            logger.warning("widget_submit_lead webhook failed: %s", e)

    return JsonResponse({'success': True, 'lead_id': str(lead.id)})


@csrf_exempt
def widget_book_slot(request, token):
    """
    POST /api/v1/chatbots/widget/<token>/book-slot/

    Book a meeting slot the inline picker (book_meeting skill) offered.
    Body: {"conversation_id"?, "start_iso", "name"?, "email"?}.

    The slot is re-validated against the connected Google Calendar before
    booking — a slot that was taken between render and click returns
    {"ok": false, "reason": "taken", "slot_picker": {...}} with refreshed
    slots so the widget can re-render the picker.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        chatbot = Chatbot.objects.get(embed_token=token, is_active=True, is_deleted=False)
    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid token'}, status=404)

    try:
        body = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    start_iso = str(body.get('start_iso') or '').strip()[:64]
    if not start_iso:
        return JsonResponse({'error': 'start_iso is required.', 'missing': ['start_iso']}, status=400)
    name = str(body.get('name') or '').strip()[:100]
    email = str(body.get('email') or '').strip().lower()[:254]
    if email and not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$", email):
        return JsonResponse({'error': 'Enter a valid email address.', 'missing': ['email']}, status=400)

    conversation = None
    conv_id = body.get('conversation_id')
    if conv_id:
        try:
            conversation = Conversation.objects.filter(id=conv_id, chatbot=chatbot).first()
        except Exception:
            conversation = None

    # No email in the request → fall back to what the conversation already
    # knows (widget open params, partial lead, or a submitted lead form).
    _meta = dict(getattr(conversation, "visitor_metadata", None) or {}) if conversation else {}
    if not email:
        email = (_meta.get('email') or (_meta.get('lead_partial') or {}).get('email') or '').strip().lower()
    if not email and conversation is not None:
        from apps.flows.models import LeadCapture as _LC
        _lead = _LC.objects.filter(conversation=conversation).order_by('-last_seen_at').first()
        if _lead and _lead.email:
            email = _lead.email
    if not email:
        return JsonResponse(
            {'error': 'Please share your email so we can send the invite.', 'missing': ['email']},
            status=400,
        )
    if not name:
        name = _meta.get('name') or (_meta.get('lead_partial') or {}).get('name') or ''

    from apps.chatbots.models import ChannelConnection
    from apps.chatbots.services import google_calendar as gcal

    conn = (
        ChannelConnection.objects
        .filter(chatbot=chatbot,
                platform=ChannelConnection.PLATFORM_GOOGLE_CALENDAR,
                status=ChannelConnection.STATUS_CONNECTED)
        .first()
    )
    if conn is None:
        return JsonResponse({'error': 'Booking is not available right now.'}, status=400)

    access = gcal.refresh_access_token(conn.access_token)
    if not access:
        return JsonResponse({'error': 'Booking is temporarily unavailable. Please try again.'}, status=503)

    from datetime import datetime, timedelta, timezone as dt_timezone

    cfg = gcal.slot_config((chatbot.tool_config or {}).get('book_meeting'))
    calendar_id = (conn.metadata or {}).get('calendar_id') or 'primary'
    now = datetime.now(dt_timezone.utc)
    busy = gcal.get_busy(
        access, now.isoformat(),
        (now + timedelta(days=int(cfg['days_ahead']) + 1)).isoformat(),
        calendar_id,
    )
    if busy is None:
        return JsonResponse({'error': 'Booking is temporarily unavailable. Please try again.'}, status=503)

    # Re-validate: the clicked slot must still be free AND within the
    # configured availability (never trust a client-supplied time).
    slots = gcal.compute_slots(cfg, busy, now=now)
    slot = next((s for s in slots if s['start_iso'] == start_iso), None)
    if slot is None:
        try:
            _want = datetime.fromisoformat(start_iso.replace('Z', '+00:00'))
            slot = next(
                (s for s in slots if datetime.fromisoformat(s['start_iso']) == _want), None,
            )
        except ValueError:
            return JsonResponse({'error': 'Invalid start time.'}, status=400)

    def _refreshed_picker():
        from apps.chatbots.channels.adapters import WidgetAdapter
        rendered = WidgetAdapter().render_meeting_request({
            'slots': slots,
            'duration_min': cfg['duration_min'],
            'title': ((chatbot.tool_config or {}).get('book_meeting') or {}).get('title') or 'Pick a time',
            'need_email': False,
        })
        return (rendered or {}).get('slot_picker')

    if slot is None:
        # Taken (or stale) — hand back fresh slots for a re-render.
        return JsonResponse({'ok': False, 'reason': 'taken', 'slot_picker': _refreshed_picker()})

    who = name or email
    desc_lines = ["Booked via Kylo chat (widget).", f"Email: {email}"]
    if name:
        desc_lines.insert(1, f"Name: {name}")
    if conversation is not None:
        desc_lines.append(f"Kylo conversation: {conversation.id}")
    _raw_cfg = (chatbot.tool_config or {}).get('book_meeting') or {}
    try:
        summary = (_raw_cfg.get('event_summary') or 'Meeting with {name}').format(name=who)
    except Exception:
        summary = f'Meeting with {who}'

    # Location: "google_meet" attaches a fresh Meet link per booking;
    # "custom" carries a fixed address / meeting URL from the config.
    _loc_type = str(_raw_cfg.get('location_type') or 'none').strip().lower()
    _custom_loc = str(_raw_cfg.get('location') or '').strip()
    result = gcal.create_event(
        access, calendar_id, slot['start_iso'], slot['end_iso'],
        summary, "\n".join(desc_lines),
        attendee_email=email, timezone=str(cfg.get('timezone') or 'Asia/Kolkata'),
        location=_custom_loc if _loc_type == 'custom' else '',
        create_meet=(_loc_type == 'google_meet'),
    )
    if not result.get('ok'):
        return JsonResponse({'ok': False, 'reason': 'taken', 'slot_picker': _refreshed_picker()})

    confirmation = f"✅ Booked for {slot['label']}. You'll get an invite at {email}."
    if result.get('meet_link'):
        confirmation += f"\n\nJoin here: {result['meet_link']}"
    elif _loc_type == 'custom' and _custom_loc:
        confirmation += f"\n\nLocation: {_custom_loc}"

    # Booking is also a lead — same upsert the lead form uses. Best-effort.
    from apps.flows.models import LeadCapture
    try:
        LeadCapture.record_capture(
            chatbot=chatbot, conversation=conversation,
            data={k: v for k, v in (('name', name), ('email', email)) if v}
            | {'notes': f"Meeting booked for {slot['label']}"},
            source=LeadCapture.SOURCE_WIDGET,
        )
    except Exception:
        logger.exception("widget_book_slot: lead capture failed (booking succeeded)")

    # Persist the confirmation as an assistant message + stamp the meeting on
    # the conversation so a returning visitor (and the agent) can see it.
    if conversation is not None:
        try:
            Message.objects.create(
                conversation=conversation, role=Message.ROLE_ASSISTANT, content=confirmation,
            )
            meta = dict(conversation.visitor_metadata or {})
            meta['meeting'] = {
                'start': slot['start_iso'],
                'label': slot['label'],
                'event_link': result.get('htmlLink') or '',
                'meet_link': result.get('meet_link') or '',
            }
            conversation.visitor_metadata = meta
            conversation.last_message_at = timezone.now()
            conversation.save(update_fields=['visitor_metadata', 'last_message_at', 'updated_at'])
        except Exception:
            logger.exception("widget_book_slot: could not persist confirmation message")

    return JsonResponse({'ok': True, 'message': confirmation, 'event_link': result.get('htmlLink') or ''})


@csrf_exempt
def widget_get_history(request, token):
    """Get conversation history including avatar for consistent display."""
    try:
        chatbot = Chatbot.objects.select_related('avatar').get(
            embed_token=token,
            is_deleted=False,
        )
        conversation_id = request.GET.get('conversation_id')
        
        if not conversation_id:
            return JsonResponse(
                {'error': 'conversation_id required'}, 
                status=400
            )
        
        conversation = get_object_or_404(
            Conversation,
            id=conversation_id,
            chatbot=chatbot
        )

        # ── Transcript restore expiry ────────────────────────────────
        # A returning visitor should get a FRESH chat after the inactivity
        # window (same window that sessionises new messages) — not their old
        # transcript. Only the restore pass (?restore=1) is gated; the live
        # agent-reply polling loop keeps working on an open conversation.
        if request.GET.get('restore') == '1':
            from django.conf import settings as _settings
            from datetime import timedelta
            window = timedelta(minutes=getattr(
                _settings, "CONVERSATION_INACTIVITY_MINUTES", 30))
            last_active = (
                conversation.last_message_at
                or conversation.updated_at
                or conversation.created_at
            )
            if last_active and (timezone.now() - last_active) > window:
                return JsonResponse({
                    'success': True,
                    'expired': True,
                    'messages': [],
                })

        messages = list(conversation.messages.all().values(
            'id', 'role', 'content', 'cited_sources', 'created_at', 'metadata'
        ))
        # Only expose the metadata the widget needs (catalog cards for
        # transcript restore) — never the whole internal blob.
        for m in messages:
            meta = m.pop('metadata', None) or {}
            if meta.get('catalog_cards'):
                m['catalog_cards'] = meta['catalog_cards']
        
        # ✅ Prepare avatar data
        avatar_data = None
        if chatbot.avatar:
            avatar_data = {
                "url": chatbot.avatar.image_url,
            }
        
        return JsonResponse({
            'success': True,
            'messages': list(messages),
            'conversation_id': str(conversation.id),
            # ✅ NEW: Include avatar
            'avatar': avatar_data,
        })
        
    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid token'}, status=404)


@csrf_exempt
def widget_rate_message(request, token):
    """
    POST /api/v1/chatbots/widget/<token>/rate/

    Allow a widget visitor to rate a bot message thumbs-up or thumbs-down,
    with an optional comment (usually only filled for thumbs-down).

    Body JSON:
        {
            "message_id": "<uuid>",
            "rating":     "up" | "down",
            "comment":    "optional text"   (ignored for thumbs-up)
        }

    Security:
    - No auth required (widget is public), but we verify:
        1. The token maps to a real, active chatbot.
        2. The message belongs to a conversation of that chatbot.
        3. Only assistant messages can be rated.
    - Rating is idempotent — calling again updates the existing rating.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    try:
        chatbot = Chatbot.objects.get(
            embed_token=token,
            is_embed_enabled=True,
            is_active=True,
        )
    except Chatbot.DoesNotExist:
        return JsonResponse({'error': 'Invalid token'}, status=404)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    message_id = body.get('message_id', '').strip()
    rating     = body.get('rating', '').strip().lower()
    comment    = body.get('comment', '').strip()

    if not message_id:
        return JsonResponse({'error': 'message_id is required'}, status=400)

    if rating not in ('up', 'down'):
        return JsonResponse({'error': "rating must be 'up' or 'down'"}, status=400)

    # Verify the message belongs to this chatbot and is an assistant message
    try:
        msg = Message.objects.select_related('conversation__chatbot').get(
            id=message_id,
            role=Message.ROLE_ASSISTANT,
            conversation__chatbot=chatbot,
        )
    except Message.DoesNotExist:
        return JsonResponse({'error': 'Message not found'}, status=404)

    # Update rating — idempotent
    msg.rating = rating
    msg.rating_comment = comment if rating == 'down' else ''
    msg.save(update_fields=['rating', 'rating_comment'])

    logger.info(
        "Message %s rated '%s' on chatbot %s (comment: %s)",
        message_id, rating, chatbot.id, bool(comment),
    )

    return JsonResponse({
        'success':    True,
        'message_id': message_id,
        'rating':     rating,
    })