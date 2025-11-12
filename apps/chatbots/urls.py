# ==========================================================
# File: apps/chatbots/urls.py (UPDATED)
# ==========================================================
from django.urls import path
from apps.chatbots import views

urlpatterns = [
    # Chatbots
    path("chatbot/", views.ChatbotListCreateView.as_view(), name="chatbot-list-create"),
    path("chatbot/<uuid:pk>/", views.ChatbotDetailView.as_view(), name="chatbot-detail"),

    # Website management
    path("chatbot/<uuid:chatbot_id>/website/", views.ChatbotWebsiteView.as_view(), name="chatbot-website"),
    path("chatbot/<uuid:chatbot_id>/add-website/", views.ChatbotAddWebsiteView.as_view(), name="chatbot-add-website"),
    
    # Crawled pages management
    path("chatbot/<uuid:chatbot_id>/crawled-pages/", views.ChatbotCrawledPagesView.as_view(), name="chatbot-crawled-pages"),
    path("crawled-pages/<uuid:page_id>/", views.CrawledPageDeleteView.as_view(), name="crawled-page-delete"),

    # ✅ NEW: Train model endpoint
    path("chatbot/<uuid:chatbot_id>/train/", views.ChatbotTrainModelView.as_view(), name="chatbot-train"),

    # Chat interaction
    path("chatbot/<uuid:chatbot_id>/chat/", views.ChatbotChatView.as_view(), name="chatbot-chat"),

    # Conversations
    path("chatbots/<uuid:chatbot_id>/conversations/", views.ConversationListView.as_view(), name="conversation-list"),
    path("conversations/<uuid:pk>/", views.ConversationDetailView.as_view(), name="conversation-detail"),
    path("conversations/<uuid:conversation_id>/messages/", views.ConversationMessagesView.as_view(), name="conversation-messages"),
]