# ==========================================================
# File: apps/chatbots/views.py (UPDATED)
# ==========================================================
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from django.shortcuts import get_object_or_404
from django.db import transaction
from apps.chatbots.models import Chatbot, Conversation, Message
from apps.chatbots.serializers import (
    ChatbotSerializer,
    ConversationSerializer,
    MessageSerializer,
    ChatMessageSerializer,
)
from rest_framework.exceptions import ValidationError
from apps.chatbots.services.chatbot_service import ChatbotService
from apps.knowledgebase.models import KnowledgeSource, WebsiteCrawl
from apps.knowledgebase.serializers import WebsiteCrawlCreateSerializer, CrawledPageSerializer
from apps.core.models import Job
from apps.core.tasks import trigger_queue_processing
import asyncio
import logging
from django.utils import timezone
logger = logging.getLogger(__name__)
from apps.knowledgebase.models import CrawledPage


# ----------------------------------------------------------
# Chatbot CRUD
# ----------------------------------------------------------
class ChatbotListCreateView(generics.ListCreateAPIView):
    """List all chatbots or create a new one."""

    serializer_class = ChatbotSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # ✅ One-to-One field, so use select_related instead of prefetch_related
        return Chatbot.objects.filter(user=self.request.user).select_related("knowledge_source")

    def perform_create(self, serializer):
        """Validate plan limit only; user assignment handled in serializer."""
        user = self.request.user
        if Chatbot.objects.filter(user=user).count() >= 20:
            raise ValidationError("Free plan allows up to 20 chatbots only.")
        serializer.save()  # ✅ Do not pass `user=user` here


class ChatbotDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    Retrieve, update, or delete a chatbot.
    Ensures correct relation handling with knowledge_source (OneToOneField).
    """

    serializer_class = ChatbotSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # ✅ Use select_related (not prefetch_related) since it's OneToOne
        return (
            Chatbot.objects.filter(user=self.request.user)
            .select_related("knowledge_source")
        )

    def perform_destroy(self, instance):
        """Soft-delete or cascade delete chatbot’s associated knowledge source."""
        logger.info(
            f"Deleting chatbot {instance.id} ({instance.name}) for user {self.request.user.email}"
        )

        # ✅ Safely delete linked knowledge source (if exists)
        knowledge_source = getattr(instance, "knowledge_source", None)
        if knowledge_source:
            knowledge_source.delete()

        # ✅ Finally delete chatbot itself
        instance.delete()

        logger.info(f"✅ Chatbot {instance.id} and linked knowledge source deleted.")


# ----------------------------------------------------------
# NEW: Add Website to Chatbot (creates job immediately)
# ----------------------------------------------------------
class ChatbotAddWebsiteView(APIView):
    """
    Attach a website to the chatbot’s single KnowledgeSource.
    Creates WebsiteCrawl + Job and starts the crawl.
    """
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, chatbot_id):
        # ✅ 1. Verify chatbot ownership
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)

        # ✅ 2. Validate input
        data = request.data.copy()
        if "url" in data and "base_url" not in data:
            data["base_url"] = data["url"]

        serializer = WebsiteCrawlCreateSerializer(data=data)
        serializer.is_valid(raise_exception=True)

        base_url = serializer.validated_data["base_url"]
        max_pages = serializer.validated_data.get("max_pages")
        if not max_pages or int(max_pages) <= 0:
            max_pages = None  # No limit
        max_depth = serializer.validated_data.get("max_depth", 3)

        if not base_url.startswith(("http://", "https://")):
            base_url = f"https://{base_url}"

        # ✅ 3. Get or create KnowledgeSource (1 chatbot → 1 knowledge source)
        knowledge_source = chatbot.knowledge_source
        if not knowledge_source:
            knowledge_source = KnowledgeSource.objects.create(
                user=request.user,
                source_type=KnowledgeSource.SOURCE_TYPE_WEBSITE,
                title=f"Website: {base_url}",
                is_processing=True,
            )
            chatbot.knowledge_source = knowledge_source
            chatbot.save(update_fields=["knowledge_source"])
        else:
            knowledge_source.source_type = KnowledgeSource.SOURCE_TYPE_WEBSITE
            knowledge_source.is_processing = True
            knowledge_source.title = f"Website: {base_url}"
            knowledge_source.save(update_fields=["title", "is_processing", "source_type"])

        # ✅ 4. Create WebsiteCrawl linked to this KnowledgeSource
        crawl = WebsiteCrawl.objects.create(
            knowledge_source=knowledge_source,
            base_url=base_url,
            max_pages=max_pages,
            max_depth=max_depth,
            status=WebsiteCrawl.STATUS_PENDING,
        )

        # ✅ 5. Create Job for crawling
        job = Job.objects.create(
            user=request.user,
            job_type=Job.JOB_TYPE_CRAWL,
            knowledge_source=knowledge_source,
            status=Job.STATUS_QUEUED,
            progress_total=max_pages or 0,  # 0 = unlimited
            queued_at=timezone.now(),
        )

        # ✅ 6. Link Job to Crawl
        crawl.job = job
        crawl.save(update_fields=["job"])

        # ✅ 7. Trigger queue AFTER commit
        def start_queue_after_commit():
            try:
                trigger_queue_processing()
                logger.info(f"Queue triggered for job {job.id}")
            except Exception as e:
                logger.warning(f"⚠️ Could not trigger queue: {e}")

        transaction.on_commit(start_queue_after_commit)

        # ✅ 8. Response
        logger.info(f"Website crawl job created for chatbot '{chatbot.name}': {base_url}")
        return Response(
            {
                "message": "Website added successfully. Crawling started.",
                "chatbot_id": str(chatbot.id),
                "knowledge_source_id": str(knowledge_source.id),
                "job_id": str(job.id),
                "crawl_status": crawl.status,
                "base_url": base_url,
            },
            status=status.HTTP_201_CREATED,
        )

# ----------------------------------------------------------
# NEW: Fetch Websites Added for a Chatbot
# ----------------------------------------------------------
class ChatbotWebsiteView(APIView):
    """
    Returns all website crawl info linked to a chatbot’s knowledge source.
    If chatbot exists but has no knowledge source or website crawls,
    returns an empty 200 OK response.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id):
        # Step 1: Verify chatbot ownership
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)

        # Step 2: Get linked KnowledgeSource
        knowledge_source = getattr(chatbot, "knowledge_source", None)
        if not knowledge_source:
            return Response([], status=status.HTTP_200_OK)

        # Step 3: Fetch website crawls safely
        crawls_qs = WebsiteCrawl.objects.filter(
            knowledge_source=knowledge_source
        ).select_related("job")

        # ✅ Dynamic ordering — pick the first available timestamp-like field
        available_fields = [f.name for f in WebsiteCrawl._meta.get_fields()]

        if "created_at" in available_fields:
            crawls_qs = crawls_qs.order_by("-created_at")
        elif "started_at" in available_fields:
            crawls_qs = crawls_qs.order_by("-started_at")
        elif "completed_at" in available_fields:
            crawls_qs = crawls_qs.order_by("-completed_at")
        # else: leave unordered (safe default)

        crawls = list(crawls_qs)

        # Step 4: Return empty array if none found
        if not crawls:
            return Response([], status=status.HTTP_200_OK)

        # Step 5: Serialize crawl info
        results = []
        for crawl in crawls:
            job = getattr(crawl, "job", None)
            progress_current = getattr(job, "progress_current", 0)
            progress_total = getattr(job, "progress_total", 0)
            progress_percent = (
                round((progress_current / progress_total) * 100, 2)
                if progress_total > 0
                else 0
            )

            results.append({
                "knowledge_source_id": str(knowledge_source.id),
                "base_url": crawl.base_url,
                "crawl_status": crawl.status,
                "progress": progress_percent,
                "progress_current": progress_current,
                "progress_total": progress_total,
                "job_status": getattr(job, "status", None),
                "started_at": getattr(crawl, "started_at", None),
                "completed_at": getattr(crawl, "completed_at", None),
            })

        return Response(results, status=status.HTTP_200_OK)

# ----------------------------------------------------------
# Chat Interaction
# ----------------------------------------------------------
class ChatbotChatView(APIView):
    """Send a message to a chatbot and get a RAG response."""
    
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)

        # Validate message input
        serializer = ChatMessageSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_message = serializer.validated_data["message"]
        conversation_id = serializer.validated_data.get("conversation_id")

        # Retrieve or create a conversation
        if conversation_id:
            conversation = get_object_or_404(Conversation, id=conversation_id, chatbot=chatbot)
        else:
            title = (user_message[:100] + "...") if len(user_message) > 100 else user_message
            conversation = Conversation.objects.create(chatbot=chatbot, title=title)

        # Save user message
        user_msg = Message.objects.create(
            conversation=conversation,
            role=Message.ROLE_USER,
            content=user_message
        )

        try:
            # Prepare conversation history
            history_messages = conversation.messages.exclude(id=user_msg.id).order_by("created_at")
            conversation_history = [{"role": m.role, "content": m.content} for m in history_messages]

            # Run RAG response generation safely
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                response_data = loop.run_until_complete(
                    ChatbotService.generate_response(
                        chatbot=chatbot,
                        user_message=user_message,
                        conversation_history=conversation_history,
                    )
                )
            finally:
                loop.close()

            # Save assistant response
            assistant_msg = Message.objects.create(
                conversation=conversation,
                role=Message.ROLE_ASSISTANT,
                content=response_data["answer"],
                cited_sources=response_data["sources"],
            )

            # Return structured response
            return Response(
                {
                    "conversation_id": str(conversation.id),
                    "user_message": MessageSerializer(user_msg).data,
                    "assistant_message": MessageSerializer(assistant_msg).data,
                },
                status=status.HTTP_200_OK,
            )

        except Exception as e:
            logger.error(f"[Chatbot:{chatbot.id}] Error generating response: {e}")
            return Response(
                {"detail": f"Error generating chatbot response: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ----------------------------------------------------------
# Conversations
# ----------------------------------------------------------
class ConversationListView(generics.ListAPIView):
    """List all conversations for a chatbot."""
    
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        chatbot_id = self.kwargs.get("chatbot_id")
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=self.request.user)
        return chatbot.conversations.all().order_by("-updated_at")


class ConversationDetailView(generics.RetrieveDestroyAPIView):
    """Retrieve or delete a conversation."""
    
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Conversation.objects.filter(chatbot__user=self.request.user)

    def perform_destroy(self, instance):
        """Hard delete a conversation and its messages."""
        logger.info(f"Deleting conversation {instance.id} for chatbot {instance.chatbot_id}")
        instance.messages.all().delete()
        instance.delete()


class ConversationMessagesView(generics.ListAPIView):
    """List all messages in a conversation."""
    
    serializer_class = MessageSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        conversation_id = self.kwargs.get("conversation_id")
        conversation = get_object_or_404(Conversation, id=conversation_id, chatbot__user=self.request.user)
        return conversation.messages.all().order_by("created_at")
    



# ----------------------------------------------------------
# NEW: Fetch Crawled Pages for a Chatbot
# ----------------------------------------------------------
class ChatbotCrawledPagesView(APIView):
    """
    Fetch all crawled pages for a chatbot's website.
    Supports real-time polling during crawl process.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, chatbot_id):
        # 1️⃣ Verify chatbot ownership
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)

        # 2️⃣ Get knowledge source and website crawl
        knowledge_source = chatbot.knowledge_source
        if not knowledge_source:
            return Response(
                {"detail": "No knowledge source found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # 3️⃣ Get the website crawl
        try:
            crawl = WebsiteCrawl.objects.get(knowledge_source=knowledge_source)
        except WebsiteCrawl.DoesNotExist:
            return Response(
                {"detail": "No website crawl found for this chatbot."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # 4️⃣ Get all crawled pages
        pages = CrawledPage.objects.filter(crawl=crawl).order_by('-crawled_at')

        # 5️⃣ Serialize and return
        serialized_pages = []
        for page in pages:
            serialized_pages.append({
                "id": str(page.id),
                "url": page.url,
                "title": page.title,
                "status": page.status,
                "word_count": page.word_count,
                "depth": page.depth,
                "is_embedded": page.is_embedded,
                "crawled_at": page.crawled_at.isoformat(),
            })

        return Response({
            "crawl_status": crawl.status,
            "pages_found": crawl.pages_found,
            "pages_crawled": crawl.pages_crawled,
            "pages_failed": crawl.pages_failed,
            "pages": serialized_pages,
        }, status=status.HTTP_200_OK)


# ----------------------------------------------------------
# NEW: Delete a Crawled Page
# ----------------------------------------------------------
class CrawledPageDeleteView(APIView):
    """
    Delete a specific crawled page.
    Also deletes associated embeddings.
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, page_id):
        # 1️⃣ Get the page and verify ownership
        page = get_object_or_404(CrawledPage, id=page_id)
        
        # Verify user owns the chatbot that owns this crawl
        crawl = page.crawl
        knowledge_source = crawl.knowledge_source
        
        # Check if this knowledge source belongs to a chatbot owned by the user
        if not Chatbot.objects.filter(
            user=request.user,
            knowledge_source=knowledge_source
        ).exists():
            return Response(
                {"detail": "You don't have permission to delete this page."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # 2️⃣ Delete associated embeddings first
        page.embeddings.all().delete()

        # 3️⃣ Delete the page
        page_url = page.url
        page.delete()

        # 4️⃣ Update crawl statistics
        crawl.pages_crawled = max(0, crawl.pages_crawled - 1)
        crawl.pages_found = max(0, crawl.pages_found - 1)
        crawl.save(update_fields=['pages_crawled', 'pages_found'])

        logger.info(f"Deleted crawled page: {page_url}")

        return Response(
            {"message": "Page deleted successfully", "url": page_url},
            status=status.HTTP_200_OK,
        )
    
# ----------------------------------------------------------
# NEW: Trigger Chatbot Model Training (Embedding Generation)
# ----------------------------------------------------------
class ChatbotTrainModelView(APIView):
    """
    Generate embeddings for a chatbot's knowledge source.
    This should only be triggered by explicit user action.
    """
    permission_classes = [permissions.IsAuthenticated]

    @transaction.atomic
    def post(self, request, chatbot_id):
        # 1️⃣ Verify chatbot ownership
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user)
        
        # 2️⃣ Get knowledge source
        knowledge_source = chatbot.knowledge_source
        if not knowledge_source:
            return Response(
                {"detail": "No knowledge source found. Please add a website first."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        # 3️⃣ Check if there's content to train on
        if knowledge_source.source_type == KnowledgeSource.SOURCE_TYPE_WEBSITE:
            # Check for crawled pages
            crawl = WebsiteCrawl.objects.filter(knowledge_source=knowledge_source).first()
            if not crawl:
                return Response(
                    {"detail": "No website crawl found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if crawl.status != WebsiteCrawl.STATUS_COMPLETED:
                return Response(
                    {"detail": f"Website crawl not completed yet. Status: {crawl.status}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            pages_count = CrawledPage.objects.filter(
                crawl=crawl, 
                status=CrawledPage.STATUS_SUCCESS
            ).count()
            
            if pages_count == 0:
                return Response(
                    {"detail": "No successfully crawled pages to train on."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            progress_total = pages_count
        
        elif knowledge_source.source_type == KnowledgeSource.SOURCE_TYPE_DOCUMENT:
            # Check for document
            doc = Document.objects.filter(knowledge_source=knowledge_source).first()
            if not doc:
                return Response(
                    {"detail": "No document found."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            progress_total = 100
        
        else:
            return Response(
                {"detail": "Unsupported knowledge source type."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        # 4️⃣ Check if there's already an active embedding job
        existing_job = Job.objects.filter(
            knowledge_source=knowledge_source,
            job_type=Job.JOB_TYPE_EMBEDDING,
            status__in=[Job.STATUS_QUEUED, Job.STATUS_PROCESSING]
        ).first()
        
        if existing_job:
            return Response(
                {
                    "detail": "Training already in progress.",
                    "job_id": str(existing_job.id),
                    "status": existing_job.status,
                },
                status=status.HTTP_409_CONFLICT,
            )
        
        # 5️⃣ Create embedding generation job
        job = Job.objects.create(
            user=request.user,
            job_type=Job.JOB_TYPE_EMBEDDING,
            knowledge_source=knowledge_source,
            status=Job.STATUS_QUEUED,
            progress_total=progress_total,
            queued_at=timezone.now(),
        )
        
        # 6️⃣ Mark knowledge source as processing
        knowledge_source.is_processing = True
        knowledge_source.save(update_fields=["is_processing"])
        
        # 7️⃣ Trigger queue processing
        def start_queue_after_commit():
            try:
                trigger_queue_processing()
                logger.info(f"✅ Embedding job {job.id} queued for chatbot {chatbot.name}")
            except Exception as e:
                logger.warning(f"⚠️ Could not trigger queue: {e}")
        
        transaction.on_commit(start_queue_after_commit)
        
        # 8️⃣ Return success response
        logger.info(f"🎓 Training started for chatbot '{chatbot.name}' (Job: {job.id})")
        return Response(
            {
                "message": "Model training started successfully.",
                "job_id": str(job.id),
                "knowledge_source_id": str(knowledge_source.id),
                "progress_total": progress_total,
            },
            status=status.HTTP_201_CREATED,
        )