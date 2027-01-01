from ulid import ULID
from django.db import models
from django.conf import settings

from . import types as notification_types


def generate_ulid():
    return str(ULID())


class Notification(models.Model):
    """All activity notifications across the platform."""
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)

    # Every type and its category lives in notifications/types.py.
    NOTIF_TYPES = notification_types.CHOICES

    recipient         = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='notifications')
    actor             = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='sent_notifications')
    notification_type = models.CharField(max_length=30, choices=NOTIF_TYPES)
    title             = models.CharField(max_length=200)
    message           = models.TextField()
    is_read           = models.BooleanField(default=False)
    read_at           = models.DateTimeField(null=True, blank=True)
    link              = models.CharField(max_length=300, blank=True)
    data              = models.JSONField(null=True, blank=True)
    created_at        = models.DateTimeField(auto_now_add=True)

    @property
    def category(self):
        return notification_types.CATEGORY.get(self.notification_type, notification_types.ACCOUNT)

    class Meta:
        db_table = 'notifications'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.notification_type} → {self.recipient}"
