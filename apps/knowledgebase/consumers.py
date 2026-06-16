# apps/knowledgebase/consumers.py
import json
import logging
from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from apps.chatbots.models import Chatbot

logger = logging.getLogger(__name__)


class CrawlProgressConsumer(AsyncWebsocketConsumer):
    """WebSocket consumer for real-time crawl updates."""

    async def connect(self):
        """Accept connection and join the knowledge source's crawl group."""
        self.chatbot_id = self.scope['url_route']['kwargs']['chatbot_id']
        
        try:
            # Get the knowledge source ID for this chatbot
            knowledge_source_id = await self.get_knowledge_source_id()
            
            if not knowledge_source_id:
                logger.warning(f"No knowledge source for chatbot {self.chatbot_id}")
                await self.close()
                return
            
            # Join the group that the crawler broadcasts to
            self.group_name = f"crawl_{knowledge_source_id}"
            
            await self.channel_layer.group_add(self.group_name, self.channel_name)
            await self.accept()
            
            logger.info(f"✅ WebSocket connected: chatbot {self.chatbot_id} → group {self.group_name}")
            
            # Send confirmation
            await self.send(text_data=json.dumps({
                "type": "connection_established",
                "message": "Connected to crawl updates"
            }))
            
        except Exception as e:
            logger.error(f"❌ WebSocket connection error: {e}")
            await self.close()

    async def disconnect(self, close_code):
        """Leave group on disconnect."""
        if hasattr(self, 'group_name'):
            await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def crawl_update(self, event):
        """Forward crawler broadcasts to the WebSocket client."""
        await self.send(text_data=json.dumps(event["message"]))

    @database_sync_to_async
    def get_knowledge_source_id(self):
        """Return ONE knowledge source ID for this chatbot (most recent), or
        None if it has none. A bot can own many sources after the M2O
        refactor; this WS consumer historically scoped itself to a single KS
        and only needed an id, so we surface the newest. Callers wanting the
        full set should iterate `chatbot.knowledge_sources.all()`."""
        try:
            chatbot = Chatbot.objects.get(id=self.chatbot_id)
            ks = chatbot.knowledge_sources.order_by("-created_at").first()
            return str(ks.id) if ks else None
        except Chatbot.DoesNotExist:
            return None