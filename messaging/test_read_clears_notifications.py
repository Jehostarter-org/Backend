from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from notifications.models import Notification

from .models import Conversation, Message

User = get_user_model()


class ReadingAChatClearsItsNotificationsTests(APITestCase):
    """Opening a DM marks its messages and its new-message notifications read."""

    def setUp(self):
        self.me = User.objects.create_user(username='me', email='me@example.com', password='pw-12345678')
        self.them = User.objects.create_user(username='them', email='them@example.com', password='pw-12345678')
        self.other = User.objects.create_user(username='other', email='other@example.com', password='pw-12345678')
        self.chat = Conversation.objects.create()
        self.chat.participants.add(self.me, self.them)
        self.other_chat = Conversation.objects.create()
        self.other_chat.participants.add(self.me, self.other)

    def _send(self, chat, sender, body):
        # The post_save signal creates the recipient's notification.
        return Message.objects.create(conversation=chat, sender=sender, body=body)

    def _unread_notifs(self, user):
        return Notification.objects.filter(recipient=user, is_read=False)

    def test_new_message_creates_notification_with_thread_link(self):
        self._send(self.chat, self.them, 'hi')
        n = self._unread_notifs(self.me).get()
        self.assertEqual(n.notification_type, 'direct_message')
        self.assertEqual(n.link, f'/messages/{self.chat.pk}/')

    def test_mark_read_endpoint_clears_all_of_this_threads_notifications(self):
        for body in ('one', 'two', 'three'):
            self._send(self.chat, self.them, body)
        self._send(self.other_chat, self.other, 'elsewhere')
        self.assertEqual(self._unread_notifs(self.me).count(), 4)

        self.client.force_authenticate(self.me)
        r = self.client.post(f'/api/messaging/conversations/{self.chat.pk}/read/')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data['marked_read'], 3)

        left = self._unread_notifs(self.me)
        self.assertEqual(left.count(), 1)
        self.assertEqual(left.get().link, f'/messages/{self.other_chat.pk}/')
        self.assertFalse(self.chat.messages.filter(is_read=False).exists())
        self.assertIsNotNone(Notification.objects.filter(recipient=self.me, link=f'/messages/{self.chat.pk}/').first().read_at)

    def test_mark_read_leaves_the_senders_own_notifications_alone(self):
        self._send(self.chat, self.them, 'hi')
        self._send(self.chat, self.me, 'hello back')
        self.chat.mark_read_for(self.me)
        self.assertEqual(self._unread_notifs(self.them).count(), 1)
        self.assertFalse(self.chat.messages.filter(sender=self.me, is_read=True).exists())

    def test_non_participant_cannot_mark_read(self):
        self._send(self.chat, self.them, 'hi')
        self.client.force_authenticate(self.other)
        r = self.client.post(f'/api/messaging/conversations/{self.chat.pk}/read/')
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self._unread_notifs(self.me).count(), 1)


class LiveDMNotificationPayloadTests(APITestCase):
    """The live alert for a DM uses the same keys as other notifications."""

    def test_payload_has_standard_keys(self):
        from unittest import mock
        me = User.objects.create_user(username='me2', email='me2@example.com')
        them = User.objects.create_user(username='them2', email='them2@example.com')
        chat = Conversation.objects.create()
        chat.participants.add(me, them)
        sent = []
        layer = mock.Mock()
        layer.group_send = mock.AsyncMock(side_effect=lambda group, event: sent.append((group, event)))
        with mock.patch('channels.layers.get_channel_layer', return_value=layer):
            Message.objects.create(conversation=chat, sender=them, body='hi')
        group, event = sent[0]
        self.assertEqual(group, f'user_notifications_{me.id}')
        payload = event['payload']
        notif = Notification.objects.get(recipient=me)
        self.assertEqual(payload['notification_id'], str(notif.id))
        self.assertEqual(payload['type'], 'direct_message')
        self.assertEqual(payload['link'], f'/messages/{chat.pk}/')
        self.assertIn('created_at', payload)
        self.assertEqual(payload['conversation_id'], chat.pk)


class OpeningAThreadClearsItsNotificationsTests(APITestCase):
    def test_loading_messages_marks_them_and_their_notifications_read(self):
        me = User.objects.create_user(username='me3', email='me3@example.com')
        them = User.objects.create_user(username='them3', email='them3@example.com')
        chat = Conversation.objects.create()
        chat.participants.add(me, them)
        Message.objects.create(conversation=chat, sender=them, body='a')
        Message.objects.create(conversation=chat, sender=them, body='b')
        self.client.force_authenticate(me)
        r = self.client.get(f'/api/messaging/conversations/{chat.pk}/messages/')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(chat.messages.filter(is_read=False).exists())
        self.assertFalse(Notification.objects.filter(recipient=me, is_read=False).exists())
