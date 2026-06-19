# apps/chatbots/views/__init__.py
#
# Re-exports all view classes so `from apps.chatbots import views` + `views.X` works.

from apps.chatbots.views.chatbot_views import (      # noqa: F401
    ChatbotDetailView,
    ChatbotIdentityView,
    ChatbotListCreateView,
    ChatbotPreviewTokenView,
    ChatbotRestoreView,
    ChatbotTrashListView,
)
from apps.chatbots.views.chat_views import (          # noqa: F401
    ChatbotChatView,
)
from apps.chatbots.views.training_views import (      # noqa: F401
    ChatbotAddWebsiteView,
    ChatbotBuildView,
    ChatbotCrawledPagesView,
    ChatbotDiscoverWebsiteView,
    ChatbotRetrainView,
    ChatbotTrainModelView,
    ChatbotWebsiteView,
    CrawledPageDeleteView,
)
from apps.chatbots.views.conversation_views import (  # noqa: F401
    ConversationAgentReplyView,
    ConversationCountView,
    ConversationDetailView,
    ConversationHandBackView,
    ConversationListView,
    ConversationMarkViewedView,
    ConversationMessagesView,
    ConversationTakeOverView,
)
from apps.chatbots.views.template_views import (      # noqa: F401
    ChatbotSetupChecklistView,
    ImproveInstructionsView,
    ModelCatalogView,
    TemplateDetailView,
    TemplateListView,
    ToolCatalogView,
)
