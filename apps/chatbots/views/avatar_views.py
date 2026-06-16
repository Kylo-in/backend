# apps/chatbots/views/avatar_views.py
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView
from django.shortcuts import get_object_or_404
from django.db import models  # ✅ FIXED: Added missing import
from apps.chatbots.models import Avatar, Chatbot
from apps.chatbots.serializers import AvatarSerializer
import logging

logger = logging.getLogger(__name__)


class AvatarListView(generics.ListAPIView):
    """
    List all available avatars for the authenticated user.
    
    ENDPOINT: GET /api/v1/chatbots/avatars/
    
    AUTHENTICATION: Required
    
    RETURNS:
    - Global/system avatars (owner=null)
    - User's custom avatars (owner=current_user)
    """
    serializer_class = AvatarSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        # ✅ Return global avatars + user's own avatars
        return Avatar.objects.filter(
            is_active=True
        ).filter(
            models.Q(owner__isnull=True) | models.Q(owner=user)
        ).order_by('created_at')


class AvatarCreateView(generics.CreateAPIView):
    """Create a custom avatar for the authenticated user."""
    serializer_class = AvatarSerializer
    permission_classes = [permissions.IsAuthenticated]

    def perform_create(self, serializer):
        """Set owner to current user."""
        serializer.save(owner=self.request.user)


class AvatarDetailView(generics.RetrieveUpdateDestroyAPIView):
    """Retrieve, update, or delete a user's custom avatar."""
    serializer_class = AvatarSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        """User can only access their own avatars."""
        return Avatar.objects.filter(owner=self.request.user)

    def perform_destroy(self, instance):
        """Soft delete or hard delete avatar."""
        logger.info(f"Deleting avatar {instance.id} for user {self.request.user.email}")
        
        # Check if any chatbots are using this avatar
        chatbots_using = Chatbot.objects.filter(avatar=instance).count()
        if chatbots_using > 0:
            logger.info(f"Avatar {instance.id} is used by {chatbots_using} chatbot(s). Setting to null.")
            # Set avatar to null for all chatbots using it
            Chatbot.objects.filter(avatar=instance).update(avatar=None)
        
        # Delete the avatar
        instance.delete()


class ChatbotAssignAvatarView(APIView):
    """Assign or remove an avatar from a chatbot."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, chatbot_id):
        # Verify chatbot ownership
        chatbot = get_object_or_404(Chatbot, id=chatbot_id, user=request.user, is_deleted=False)
        
        avatar_id = request.data.get('avatar_id')
        
        if avatar_id is None:
            # Remove avatar
            chatbot.avatar = None
            chatbot.save(update_fields=['avatar', 'updated_at'])
            
            return Response({
                "message": "Avatar removed successfully",
                "chatbot_id": str(chatbot.id),
                "avatar": None
            })
        
        # Assign avatar
        try:
            avatar = Avatar.objects.get(id=avatar_id, is_active=True)
            
            # Verify user can use this avatar (global or owned by user)
            if avatar.owner is not None and avatar.owner != request.user:
                return Response(
                    {"error": "You don't have permission to use this avatar"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            chatbot.avatar = avatar
            chatbot.save(update_fields=['avatar', 'updated_at'])
            
            return Response({
                "message": "Avatar assigned successfully",
                "chatbot_id": str(chatbot.id),
                "avatar": {
                    "id": str(avatar.id),
                    "image_url": avatar.image_url
                }
            })
            
        except Avatar.DoesNotExist:
            return Response(
                {"error": "Avatar not found or inactive"},
                status=status.HTTP_404_NOT_FOUND
            )


class GlobalAvatarsView(generics.ListAPIView):
    """List all global/system avatars available to everyone."""
    serializer_class = AvatarSerializer
    permission_classes = [permissions.AllowAny]

    def get_queryset(self):
        """Return only global avatars (owner=null)."""
        return Avatar.objects.filter(
            owner__isnull=True,
            is_active=True
        ).order_by('created_at')