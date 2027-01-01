from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from notifications.models import Notification
from notifications.service import notify, notify_many

IN_MEMORY = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


@override_settings(CHANNEL_LAYERS=IN_MEMORY)
class LivePushTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username='alice_np', email='alice_np@x.test', password='x-Pass-123')
        self.bob = User.objects.create_user(username='bob_np', email='bob_np@x.test', password='x-Pass-123')
        self.layer = get_channel_layer()

    def _listen(self, user):
        channel = async_to_sync(self.layer.new_channel)()
        async_to_sync(self.layer.group_add)(f'user_notifications_{user.pk}', channel)
        return channel

    def _receive(self, channel):
        return async_to_sync(self.layer.receive)(channel)

    def test_notify_saves_and_pushes_full_payload(self):
        ch = self._listen(self.alice)
        notif = notify(self.alice, 'system', 'Order approved', 'Your plan is approved',
                       link='/dashboard/orders', actor=self.bob, data={'order_id': 7})
        self.assertIsNotNone(notif)
        self.assertTrue(Notification.objects.filter(pk=notif.pk, is_read=False).exists())
        event = self._receive(ch)
        self.assertEqual(event['type'], 'new_notification')
        p = event['payload']
        self.assertEqual(p['notification_id'], str(notif.pk))
        self.assertEqual(p['type'], 'system')
        self.assertEqual(p['title'], 'Order approved')
        self.assertEqual(p['link'], '/dashboard/orders')
        self.assertEqual(p['data'], {'order_id': 7})
        self.assertTrue(p['created_at'])

    def test_notify_many_pushes_each_recipient_with_ids(self):
        ca, cb = self._listen(self.alice), self._listen(self.bob)
        created = notify_many([
            Notification(recipient=self.alice, notification_type='service_accepted', title='Job', message='m', link='/dashboard/chaperone'),
            Notification(recipient=self.bob, notification_type='service_accepted', title='Job', message='m', link='/dashboard/chaperone'),
        ])
        self.assertEqual(len(created), 2)
        pa, pb = self._receive(ca)['payload'], self._receive(cb)['payload']
        self.assertEqual({pa['notification_id'], pb['notification_id']}, {str(n.pk) for n in created})
        self.assertTrue(pa['created_at'] and pb['created_at'])

    def test_push_failure_does_not_raise(self):
        with override_settings(CHANNEL_LAYERS={'default': {'BACKEND': 'does.not.Exist'}}):
            notif = notify(self.alice, 'system', 't', 'm')
        self.assertIsNotNone(notif)

    def test_instalment_notifications_are_pushed_live(self):
        from shops.instalments import _notify
        ch = self._listen(self.alice)
        _notify(self.alice, 'order_update', 'Instalment paid', 'Payment 2 of 4 received')
        p = self._receive(ch)['payload']
        self.assertEqual(p['title'], 'Instalment paid')
        self.assertEqual(p['link'], '/dashboard/orders')
        self.assertEqual((p['type'], p['category']), ('order_update', 'marketplace'))
        self.assertTrue(p['notification_id'])
