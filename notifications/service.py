"""
One place to create notifications and push them live.

Every notification is saved first, then sent to the recipient's open tabs
over the `user_notifications_<id>` WebSocket group with the same payload
keys the web app reads (notification_id, type, title, message, link,
created_at, data). A push failure (e.g. Redis down) is logged and never
breaks the request that caused the notification.
"""
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

from . import types as notification_types
from .models import Notification

logger = logging.getLogger(__name__)


def payload_for(notif: Notification) -> dict:
    return {
        'notification_id': str(notif.id),
        'type': notif.notification_type,
        'category': notif.category,
        'title': notif.title,
        'message': notif.message,
        'link': notif.link,
        'created_at': notif.created_at.isoformat() if notif.created_at else None,
        'data': notif.data,
    }


def push(notif: Notification) -> None:
    """Send an already-saved notification to the recipient's open tabs."""
    try:
        layer = get_channel_layer()
        if layer is None:
            return
        async_to_sync(layer.group_send)(
            f'user_notifications_{notif.recipient_id}',
            {'type': 'new_notification', 'payload': payload_for(notif)},
        )
    except Exception as exc:  # live push is best effort
        logger.warning('Live notification push failed for %s: %s', notif.recipient_id, exc)


def notify(recipient, notification_type, title, message, link='', actor=None, data=None):
    """Create one notification and push it live. Returns it, or None if saving failed."""
    if notification_type not in notification_types.ALL:
        logger.warning('Unknown notification type %r; add it to notifications/types.py', notification_type)
    try:
        notif = Notification.objects.create(
            recipient=recipient, actor=actor, notification_type=notification_type,
            title=title, message=message, link=link, data=data,
        )
    except Exception as exc:  # a notification must never break the main action
        logger.warning('Could not create notification for %s: %s', getattr(recipient, 'pk', '?'), exc)
        return None
    push(notif)
    return notif


def notify_many(notifications):
    """Save a list of unsaved Notification objects in one query, then push each live."""
    if not notifications:
        return []
    created = Notification.objects.bulk_create(notifications)
    for notif in created:
        push(notif)
    return created
