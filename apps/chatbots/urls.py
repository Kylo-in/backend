# apps/chatbots/urls.py
from django.urls import path
from apps.chatbots import views
from apps.chatbots.views import (
    avatar_views, calendar_views, channel_views, embed_views, widget_views,
)

urlpatterns = [
    # ======================================================
    # TEMPLATES
    # ======================================================

    # List all active templates (used for the creation picker)
    path(
        "chatbot/templates/",
        views.TemplateListView.as_view(),
        name="template-list",
    ),
    # Single template detail by slug (used to re-fetch defaults mid-flow)
    path(
        "chatbot/templates/<slug:slug>/",
        views.TemplateDetailView.as_view(),
        name="template-detail",
    ),

    # Tool / capability catalog (renders the Skills toggle grid)
    path(
        "chatbot/tools/catalog/",
        views.ToolCatalogView.as_view(),
        name="tool-catalog",
    ),

    # AI model catalog (feeds the Behaviour-tab model picker)
    path(
        "chatbot/models/catalog/",
        views.ModelCatalogView.as_view(),
        name="model-catalog",
    ),

    # "Improve with AI" — LLM rewrite of a bot's system instructions
    path(
        "chatbot/<uuid:chatbot_id>/improve-instructions/",
        views.ImproveInstructionsView.as_view(),
        name="chatbot-improve-instructions",
    ),

    # ======================================================
    # CHATBOT CRUD
    # ======================================================
    path("chatbot/", views.ChatbotListCreateView.as_view(), name="chatbot-list-create"),
    # Trash + restore. `trash/` is listed before the <uuid:pk> detail route;
    # "trash" can't match a uuid converter anyway, but keeping it first makes
    # the intent obvious.
    path("chatbot/trash/", views.ChatbotTrashListView.as_view(), name="chatbot-trash"),
    path("chatbot/<uuid:pk>/restore/", views.ChatbotRestoreView.as_view(), name="chatbot-restore"),
    path("chatbot/<uuid:pk>/preview-token/", views.ChatbotPreviewTokenView.as_view(), name="chatbot-preview-token"),
    path("chatbot/<uuid:pk>/", views.ChatbotDetailView.as_view(), name="chatbot-detail"),

    # ======================================================
    # AVATAR MANAGEMENT
    # ======================================================
    
    # List available avatars (global + user's custom)
    path(
        "avatars/",
        avatar_views.AvatarListView.as_view(),
        name="avatar-list"
    ),
    
    # List only global avatars
    path(
        "avatars/global/",
        avatar_views.GlobalAvatarsView.as_view(),
        name="avatar-global-list"
    ),
    
    # Create custom avatar
    path(
        "avatars/create/",
        avatar_views.AvatarCreateView.as_view(),
        name="avatar-create"
    ),
    
    # Manage specific avatar (get, update, delete)
    path(
        "avatars/<uuid:pk>/",
        avatar_views.AvatarDetailView.as_view(),
        name="avatar-detail"
    ),
    
    # Assign avatar to chatbot
    path(
        "chatbots/<uuid:chatbot_id>/assign-avatar/",
        avatar_views.ChatbotAssignAvatarView.as_view(),
        name="chatbot-assign-avatar"
    ),

    # Chatbot identity endpoint (includes avatar info)
    path(
        "chatbot/<uuid:chatbot_id>/identity/",
        views.ChatbotIdentityView.as_view(),
        name="chatbot-identity"
    ),

    # Post-creation setup checklist (derived from the chatbot's template)
    path(
        "chatbot/<uuid:chatbot_id>/setup-checklist/",
        views.ChatbotSetupChecklistView.as_view(),
        name="chatbot-setup-checklist",
    ),

    # ======================================================
    # WEBSITE MANAGEMENT
    # ======================================================
    path("chatbot/<uuid:chatbot_id>/website/", views.ChatbotWebsiteView.as_view(), name="chatbot-website"),

    # NEW unified flow: discover (sync, returns URL list) → build (queues one pipeline job).
    path("chatbot/<uuid:chatbot_id>/discover/", views.ChatbotDiscoverWebsiteView.as_view(), name="chatbot-discover"),
    path("chatbot/<uuid:chatbot_id>/build/", views.ChatbotBuildView.as_view(), name="chatbot-build"),

    # Legacy aliases — /add-website/ now routes through discover, /train/ and /retrain/ through build.
    path("chatbot/<uuid:chatbot_id>/add-website/", views.ChatbotAddWebsiteView.as_view(), name="chatbot-add-website"),
    path("chatbot/<uuid:chatbot_id>/train/", views.ChatbotTrainModelView.as_view(), name="chatbot-train"),
    path("chatbot/<uuid:chatbot_id>/retrain/", views.ChatbotRetrainView.as_view(), name="chatbot-retrain"),

    # Crawled pages management
    path("chatbot/<uuid:chatbot_id>/crawled-pages/", views.ChatbotCrawledPagesView.as_view(), name="chatbot-crawled-pages"),
    path("crawled-pages/<uuid:page_id>/", views.CrawledPageDeleteView.as_view(), name="crawled-page-delete"),

    # ======================================================
    # CHAT INTERACTION
    # ======================================================
    path("chatbot/<uuid:chatbot_id>/chat/", views.ChatbotChatView.as_view(), name="chatbot-chat"),

    # ======================================================
    # CONVERSATIONS
    # ======================================================
    path("conversations/count/", views.ConversationCountView.as_view(), name="conversation-count"),
    path("chatbots/<uuid:chatbot_id>/conversations/", views.ConversationListView.as_view(), name="conversation-list"),
    path("conversations/<uuid:pk>/", views.ConversationDetailView.as_view(), name="conversation-detail"),
    path("conversations/<uuid:pk>/mark-viewed/", views.ConversationMarkViewedView.as_view(), name="conversation-mark-viewed"),
    path("conversations/<uuid:conversation_id>/messages/", views.ConversationMessagesView.as_view(), name="conversation-messages"),

    # ======================================================
    # CHANNELS — Meta (Messenger + Instagram)
    # ======================================================
    path("channels/meta/webhook/",  channel_views.meta_webhook,                 name="meta-webhook"),
    path("channels/meta/app-config/", channel_views.MetaAppConfigView.as_view(), name="meta-app-config"),
    path("channels/meta/pages/",     channel_views.MetaListPagesView.as_view(),  name="meta-pages"),
    path("channels/meta/connect/",   channel_views.MetaConnectView.as_view(),    name="meta-connect"),
    path("channels/whatsapp/connect/", channel_views.WhatsAppConnectView.as_view(), name="whatsapp-connect"),
    path("channels/",                channel_views.ChannelListView.as_view(),    name="channel-list"),
    path("channels/<uuid:pk>/disconnect/", channel_views.ChannelDisconnectView.as_view(), name="channel-disconnect"),

    # ======================================================
    # CHANNELS — Google Calendar (book_meeting skill)
    # ======================================================
    path(
        "channels/google-calendar/auth-url/",
        calendar_views.GoogleCalendarAuthUrlView.as_view(),
        name="gcal-auth-url",
    ),
    path(
        "channels/google-calendar/callback/",
        calendar_views.google_calendar_callback,
        name="gcal-callback",
    ),

    # ======================================================
    # WIDGET PUBLIC ENDPOINTS
    # ======================================================

    # Loader JS
    path(
        "widget/v1/widget.js",
        widget_views.serve_widget_js,
        name="widget-js",
    ),

    # Iframe UI
    path(
        "widget/<str:token>/",
        widget_views.serve_widget_iframe,
        name="widget-iframe",
    ),

    # Full-page preview
    path(
        "widget/preview/<str:token>/",
        widget_views.serve_widget_preview,
        name="widget-preview",
    ),

    # Widget config
    path(
        "widget/<str:token>/config/",
        widget_views.widget_get_config,
        name="widget-config",
    ),

    # Widget REST message fallback
    path(
        "widget/<str:token>/message/",
        widget_views.widget_send_message,
        name="widget-message",
    ),

    # Widget inline lead-form submit
    path(
        "widget/<str:token>/lead/",
        widget_views.widget_submit_lead,
        name="widget-lead",
    ),

    # Widget meeting-slot booking (book_meeting inline picker)
    path(
        "widget/<str:token>/book-slot/",
        widget_views.widget_book_slot,
        name="widget-book-slot",
    ),

    # Widget preview/test chat — SSE token stream (owner-only)
    path(
        "widget/<str:token>/preview-stream/",
        widget_views.widget_preview_stream,
        name="widget-preview-stream",
    ),

    # Widget async reply status (poll after a 202 from /message/)
    path(
        "widget/<str:token>/reply-status/",
        widget_views.widget_reply_status,
        name="widget-reply-status",
    ),

    # Widget conversation history
    path(
        "widget/<str:token>/history/",
        widget_views.widget_get_history,
        name="widget-history",
    ),

    # Widget message rating (thumbs up / down)
    path(
        "widget/<str:token>/rate/",
        widget_views.widget_rate_message,
        name="widget-rate-message",
    ),

    # ======================================================
    # EMBED / WIDGET SETTINGS
    # ======================================================

    # Get embed code snippet
    path(
        "chatbots/<uuid:chatbot_id>/embed-code/",
        embed_views.get_embed_code,
        name="chatbot-embed-code",
    ),

    # Update widget configuration
    path(
        "chatbots/<uuid:chatbot_id>/widget-config/",
        embed_views.update_widget_config,
        name="chatbot-widget-config",
    ),

    # Regenerate embed token
    path(
        "chatbots/<uuid:chatbot_id>/regenerate-token/",
        embed_views.regenerate_embed_token,
        name="chatbot-regenerate-token",
    ),

    # Enable/disable embedding
    path(
        "chatbots/<uuid:chatbot_id>/toggle-embed/",
        embed_views.toggle_embed,
        name="chatbot-toggle-embed",
    ),
]