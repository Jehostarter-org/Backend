from rest_framework import serializers
from .models import Notification


class NotificationSerializer(serializers.ModelSerializer):
    actor_username = serializers.ReadOnlyField(source='actor.username')
    category = serializers.ReadOnlyField()

    class Meta:
        model  = Notification
        fields = ['id', 'actor', 'actor_username', 'notification_type', 'category', 'title', 'message', 'is_read', 'read_at', 'link', 'data', 'created_at']
        read_only_fields = ['id', 'created_at']
