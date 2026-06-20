# apps/chatbots/views/embed_views.py
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.shortcuts import get_object_or_404
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from apps.chatbots.models import Chatbot
from apps.chatbots.serializers import ChatbotSerializer
from apps.billing.services.gates_service import check_can_create_or_edit_chatbot, has_feature


def _guard_edit(user):
    """
    Returns a 402 Response if the user's subscription disallows mutations,
    or None to continue. Used by the function-based views below.
    """
    try:
        check_can_create_or_edit_chatbot(user)
    except DjangoPermissionDenied as exc:
        return Response(
            {"detail": str(exc), "code": "subscription_required"},
            status=status.HTTP_402_PAYMENT_REQUIRED,
        )
    return None


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_embed_code(request, chatbot_id):
    """
    Generate embed code snippet for a chatbot.
    
    ENDPOINT: GET /api/chatbots/{chatbot_id}/embed-code/
    
    AUTHENTICATION: Required (Bearer token)
    
    PURPOSE: 
    - Provides the HTML/JavaScript code snippet users can copy-paste
    - Includes both vanilla HTML and React/Next.js integration examples
    - Returns preview URL for testing
    - Returns current widget configuration
    
    WORKFLOW:
    1. User goes to Widget Settings page in dashboard
    2. Frontend calls this endpoint
    3. Backend generates embed code with unique token
    4. User copies code and pastes on their website
    
    RETURNS:
    {
        "embed_code": "<script>...</script>",           # HTML snippet
        "react_example": "import { useEffect } ...",    # React component
        "preview_url": "https://domain/widget/preview/token",
        "configuration": {                               # Current settings
            "position": "bottom-right",
            "primary_color": "#0066FF",
            ...
        },
        "chatbot": {
            "id": "uuid",
            "name": "My Chatbot",
            "embed_token": "secure_token_abc123",
            "is_embed_enabled": true
        }
    }
    
    SECURITY:
    - Verifies user owns the chatbot
    - Checks if embedding is enabled
    - Returns 400 if embedding is disabled
    """
    # Verify ownership: Only chatbot owner can get embed code
    chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

    # Note: we used to 400 here when is_embed_enabled was False. That made the
    # Deploy tab unreachable as soon as the user paused embedding, which is the
    # opposite of what they want — they need to see the toggle to re-enable it.
    # The snippet itself is harmless (the token already lives in the DB and is
    # only useful while is_embed_enabled is True), so always return it and let
    # the frontend decide what to render based on the flag.

    # Get current domain for absolute URLs
    base_url = f"{request.scheme}://{request.get_host()}"
    
    # Generate vanilla HTML/JS embed code
    # This is what users will copy-paste on their websites
    embed_code = f"""<!-- Kylo AI Chatbot Widget -->
<script>
  (function(w,d,s,o,f,js,fjs){{
    w['KyloWidget']=o;w[o]=w[o]||function(){{(w[o].q=w[o].q||[]).push(arguments)}};
    js=d.createElement(s);fjs=d.getElementsByTagName(s)[0];
    js.id=o;js.src=f;js.async=1;fjs.parentNode.insertBefore(js,fjs);
  }}(window,document,'script','kylo','{base_url}/widget/v1/widget.js'));
  
  kylo('init', {{
    token: '{chatbot.embed_token}'
  }});
</script>
<!-- End Kylo Widget -->"""

    # Generate React/Next.js integration example
    react_example = f"""// React/Next.js Integration
import {{ useEffect }} from 'react';

export default function ChatWidget() {{
  useEffect(() => {{
    const script = document.createElement('script');
    script.src = '{base_url}/widget/v1/widget.js';
    script.async = true;
    script.onload = () => {{
      window.kylo('init', {{
        token: '{chatbot.embed_token}'
      }});
    }};
    document.body.appendChild(script);
    return () => document.body.removeChild(script);
  }}, []);
  
  return null;
}}"""

    return Response({
        "embed_code": embed_code,
        "react_example": react_example,
        # Trailing slash matters — Django's URL pattern is registered with one.
        "preview_url": f"{base_url}/widget/preview/{chatbot.embed_token}/",
        "configuration": chatbot.widget_config,
        "chatbot": {
            "id": str(chatbot.id),
            "name": chatbot.name,
            "embed_token": chatbot.embed_token,
            "is_embed_enabled": chatbot.is_embed_enabled,
        }
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def update_widget_config(request, chatbot_id):
    """
    Update widget customization settings.
    
    ENDPOINT: POST /api/chatbots/{chatbot_id}/widget-config/
    
    AUTHENTICATION: Required (Bearer token)
    
    PURPOSE: 
    - Saves user's widget customization (colors, messages, position, etc.)
    - Updates happen in real-time - no re-embedding needed
    - Widget automatically pulls latest config on load
    
    REQUEST BODY:
    {
        "position": "bottom-right",
        "primary_color": "#FF5733",
        "secondary_color": "#FF5733",  # ← CHANGED (Secondary/button color)
        "header_text_color": "#FFFFFF",          # Header text color
        "welcome_message": "Hello! Ask me anything.",
        "placeholder": "Type your message...",
        "bot_name": "AI Assistant",              # Displayed in header
        "bot_avatar": "https://...",             # Optional avatar URL
        "show_branding": true,                   # Show "Powered by Kylo"
        "theme": "light"                         # light or dark
    }
    
    WORKFLOW:
    1. User adjusts settings in Widget Settings page
    2. User clicks "Save Changes"
    3. Frontend calls this endpoint with new config
    4. Backend updates chatbot.widget_config (JSONField)
    5. Widget pulls new config on next load
    
    RETURNS:
    {
        "message": "Widget configuration updated successfully",
        "configuration": { ... updated config ... }
    }
    
    NOTES:
    - Config stored as JSON in database (flexible schema)
    - Changes apply immediately to all embedded instances
    - No need to update embed code on customer websites
    """
    blocked = _guard_edit(request.user)
    if blocked is not None:
        return blocked

    chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

    # `welcome_message` was historically stored inside widget_config. It now
    # lives on the model as `initial_greeting` so RAG and the widget both
    # read the same value. If a client still sends `welcome_message`, peel
    # it off and route it to the column instead — keeps older builds of the
    # dashboard working through the transition.
    incoming = dict(request.data)
    legacy_welcome = incoming.pop("welcome_message", None)
    update_fields = ["widget_config", "updated_at"]
    if isinstance(legacy_welcome, str) and legacy_welcome.strip():
        chatbot.initial_greeting = legacy_welcome.strip()[:300]
        update_fields.append("initial_greeting")

    # Merge new config with existing (preserves unspecified fields). Also
    # strip any stale welcome_message that may still be sitting in the
    # stored JSON so the source of truth stays clean.
    current_config = {k: v for k, v in (chatbot.widget_config or {}).items() if k != "welcome_message"}
    current_config.update(incoming)

    # White-label gate: only plans with `white_label` may hide the "Powered by
    # Kylo" branding. For everyone else we force show_branding back on, so a
    # client can't strip branding by POSTing show_branding=false. The widget
    # template also defaults this to True, so branding shows even if the key is
    # absent.
    if not has_feature(chatbot.user, "white_label"):
        current_config["show_branding"] = True

    chatbot.widget_config = current_config
    chatbot.save(update_fields=update_fields)

    return Response({
        "message": "Widget configuration updated successfully",
        "configuration": chatbot.widget_config,
        "initial_greeting": chatbot.initial_greeting,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def regenerate_embed_token(request, chatbot_id):
    """
    Regenerate the embed token (security reset).
    
    ENDPOINT: POST /api/chatbots/{chatbot_id}/regenerate-token/
    
    AUTHENTICATION: Required (Bearer token)
    
    PURPOSE: 
    - Security feature if token is compromised
    - Invalidates old embed code
    - Generates new unique token
    
    USE CASES:
    - Token accidentally exposed publicly
    - Suspected unauthorized usage
    - Revoking access from specific websites
    
    WORKFLOW:
    1. User suspects token compromise
    2. User clicks "Regenerate Token" in settings
    3. Backend generates new random token
    4. Old token becomes invalid immediately
    5. User must update embed code on all websites
    
    RETURNS:
    {
        "message": "Embed token regenerated successfully",
        "old_token": "previous_token_abc123",
        "new_token": "new_token_xyz789",
        "warning": "All existing widget installations must be updated with the new code"
    }
    
    SECURITY:
    - Old token stops working immediately
    - Uses cryptographically secure token generation
    - Token is 32 bytes URL-safe base64 encoded
    
    CAUTION:
    - Breaks all existing embedded widgets until updated
    - User must copy new embed code and update all sites
    """
    blocked = _guard_edit(request.user)
    if blocked is not None:
        return blocked

    chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

    # Store old token for reference
    old_token = chatbot.embed_token
    
    # Generate new token (uses secrets.token_urlsafe in model)
    new_token = chatbot.regenerate_embed_token()
    
    return Response({
        "message": "Embed token regenerated successfully",
        "old_token": old_token,
        "new_token": new_token,
        "warning": "All existing widget installations must be updated with the new code"
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def toggle_embed(request, chatbot_id):
    """
    Enable/disable widget embedding.
    
    ENDPOINT: POST /api/chatbots/{chatbot_id}/toggle-embed/
    
    AUTHENTICATION: Required (Bearer token)
    
    PURPOSE: 
    - Quick on/off switch for widget
    - Disabling stops widget from working without deleting config
    - Can re-enable anytime without changing code
    
    REQUEST BODY:
    {
        "enabled": true   # or false
    }
    
    If not provided, toggles current state (on→off, off→on)
    
    USE CASES:
    - Temporarily disable widget during maintenance
    - Testing period before public launch
    - Disable specific chatbot but keep others running
    - Emergency stop if issues detected
    
    WORKFLOW:
    1. User clicks "Enable/Disable Widget" toggle
    2. Frontend calls this endpoint
    3. Backend updates is_embed_enabled flag
    4. Widget checks this flag on every load
    5. If disabled, shows error message instead
    
    RETURNS:
    {
        "message": "Widget embedding enabled",  # or "disabled"
        "is_embed_enabled": true
    }
    
    BEHAVIOR WHEN DISABLED:
    - Widget shows "This chatbot is currently unavailable"
    - Embed code remains valid (no need to remove)
    - Configuration is preserved
    - Can re-enable instantly
    
    NOTES:
    - Safer than deleting chatbot (preserves config)
    - No need to update embed code on websites
    - Changes apply immediately (within seconds)
    """
    blocked = _guard_edit(request.user)
    if blocked is not None:
        return blocked

    chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)

    # Get desired state from request, or toggle current state
    enabled = request.data.get('enabled', not chatbot.is_embed_enabled)
    
    chatbot.is_embed_enabled = enabled
    chatbot.save(update_fields=["is_embed_enabled", "updated_at"])
    
    return Response({
        "message": f"Widget embedding {'enabled' if enabled else 'disabled'}",
        "is_embed_enabled": chatbot.is_embed_enabled
    })
