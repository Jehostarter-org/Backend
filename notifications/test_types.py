from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from memberships.models import UserMembership
from messaging.models import Conversation, Message
from notifications import scheduled, types
from notifications.models import Notification
from services.models import AirportPickup, ServiceRequest
from shops.models import Shop, ShopListing

IN_MEMORY = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}
User = get_user_model()


def kinds(user):
    return list(Notification.objects.filter(recipient=user).values_list('notification_type', flat=True))


class TypeListTests(TestCase):
    def test_every_type_has_a_category_and_fits_the_column(self):
        for t, label, cat in types.TYPES:
            self.assertLessEqual(len(t), 30, t)
            self.assertTrue(label)
            self.assertIn(cat, {types.MESSAGES, types.COMMUNITY, types.CHAPERONE, types.AIRPORT_PICKUP,
                                types.MARKETPLACE, types.MEMBERSHIP, types.ACCOUNT})

    def test_messages_chaperone_and_orders_are_different_types_and_categories(self):
        self.assertEqual(types.CATEGORY['direct_message'], types.MESSAGES)
        self.assertEqual(types.CATEGORY['chaperone_request'], types.CHAPERONE)
        self.assertEqual(types.CATEGORY['pickup_request'], types.AIRPORT_PICKUP)
        self.assertEqual(types.CATEGORY['order_approved'], types.MARKETPLACE)


@override_settings(CHANNEL_LAYERS=IN_MEMORY)
class ScheduledNotificationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='member', password='x', current_country='NG')

    def _membership(self, days_left, **extra):
        return UserMembership.objects.create(
            user=self.user, plan='gold', country_code='NG',
            expires_at=timezone.now() + timedelta(days=days_left),
            payment_reference=f'ref-{days_left}-{UserMembership.objects.count()}', **extra)

    def test_reminder_sent_once_before_membership_ends(self):
        self._membership(2)
        self.assertEqual(scheduled.membership_reminders(), 1)
        self.assertEqual(scheduled.membership_reminders(), 0)
        self.assertEqual(kinds(self.user), ['membership_expiry'])

    def test_no_reminder_when_plenty_of_time_left(self):
        self._membership(20)
        self.assertEqual(scheduled.membership_reminders(), 0)

    def test_ended_membership_switched_off_and_member_told(self):
        m = self._membership(-1)
        self.assertEqual(scheduled.expire_memberships_and_notify(), 1)
        m.refresh_from_db()
        self.assertFalse(m.is_active)
        self.assertEqual(kinds(self.user), ['membership_expired'])
        self.assertEqual(scheduled.expire_memberships_and_notify(), 0)
        self.assertEqual(len(kinds(self.user)), 1)

    def test_no_ended_message_if_already_renewed(self):
        self._membership(-1)
        self._membership(30)
        scheduled.expire_memberships_and_notify()
        self.assertEqual(kinds(self.user), [])

    def test_boost_ends_and_seller_told(self):
        shop = Shop.objects.create(owner=self.user, name='S', country_code='AU')
        listing = ShopListing.objects.create(shop=shop, title='Sofa', price=D('10.00'), is_boosted=True,
                                             boost_expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(scheduled.expire_boosts(), 1)
        listing.refresh_from_db()
        self.assertFalse(listing.is_boosted)
        self.assertEqual(kinds(self.user), ['boost_expired'])

    def test_pickup_reminder_to_traveller_and_driver_once(self):
        driver = User.objects.create_user(username='driver', password='x')
        sr = ServiceRequest.objects.create(requester=self.user, provider=driver, service_type='airport_pickup',
                                           status='accepted', country_code='AU', city='Sydney')
        AirportPickup.objects.create(service_request=sr, airport='SYD',
                                     arrival_datetime=timezone.now() + timedelta(hours=2))
        self.assertEqual(scheduled.pickup_reminders(), 2)
        self.assertEqual(scheduled.pickup_reminders(), 0)
        self.assertEqual(kinds(self.user), ['pickup_reminder'])
        self.assertEqual(kinds(driver), ['pickup_reminder'])


@override_settings(CHANNEL_LAYERS=IN_MEMORY)
class ActivityTypeTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(username='buyer_t', password='x', current_country='AU')
        self.seller = User.objects.create_user(username='seller_t', password='x', current_country='AU')

    def _conversation(self, linked=None):
        c = Conversation.objects.create(linked_object_type=linked)
        c.participants.add(self.buyer, self.seller)
        return c

    def test_listing_chat_is_a_shop_enquiry_and_reading_clears_it(self):
        c = self._conversation('shop_listing')
        Message.objects.create(conversation=c, sender=self.buyer, body='Is this available?')
        self.assertEqual(kinds(self.seller), ['shop_inquiry'])
        c.mark_read_for(self.seller)
        self.assertFalse(Notification.objects.filter(recipient=self.seller, is_read=False).exists())

    def test_plain_chat_stays_a_direct_message(self):
        c = self._conversation()
        Message.objects.create(conversation=c, sender=self.buyer, body='Hi')
        self.assertEqual(kinds(self.seller), ['direct_message'])

    def test_trip_updates_use_chaperone_or_pickup_types(self):
        from services.views import _notify_trip_status
        for service_type, prefix in (('chaperone', 'chaperone'), ('airport_pickup', 'pickup')):
            sr = ServiceRequest.objects.create(requester=self.buyer, provider=self.seller,
                                               service_type=service_type, status='in_progress',
                                               country_code='AU', city='Sydney')
            _notify_trip_status(sr, 'in_progress', self.seller)
            _notify_trip_status(sr, 'completed', self.seller)
            got = set(kinds(self.buyer))
            self.assertIn(f'{prefix}_update', got)
            self.assertIn(f'{prefix}_completed', got)
        self.assertNotIn('service_accepted', kinds(self.buyer))

    def test_customer_cancel_tells_the_provider(self):
        sr = ServiceRequest.objects.create(requester=self.buyer, provider=self.seller, service_type='chaperone',
                                           status='accepted', country_code='AU', city='Sydney')
        client = APIClient()
        client.force_authenticate(self.buyer)
        r = client.post(f'/api/services/{sr.pk}/cancel/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(kinds(self.seller), ['chaperone_cancelled'])

    def test_api_returns_category(self):
        from notifications.service import notify
        notify(self.buyer, 'order_approved', 'Order Approved', 'ok')
        client = APIClient()
        client.force_authenticate(self.buyer)
        r = client.get('/api/notifications/')
        rows = r.data['results'] if isinstance(r.data, dict) and 'results' in r.data else r.data
        self.assertEqual(rows[0]['category'], 'marketplace')
