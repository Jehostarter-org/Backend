from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from notifications.models import Notification
from users.models import User

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'email-alert-tests'}}
URL = '/api/users/forgot-password/'


@override_settings(CACHES=LOCMEM)
class ForgotPasswordLimitsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.a = User.objects.create_user(username='a', email='a@jehostarter.test', password='x-Secret-123')
        self.b = User.objects.create_user(username='b', email='b@jehostarter.test', password='x-Secret-123')

    def tearDown(self):
        cache.clear()

    @mock.patch('users.views.send_password_reset_email')
    def test_limit_is_per_email_not_per_connection(self, send):
        for _ in range(3):
            self.assertEqual(self.client.post(URL, {'email': 'a@jehostarter.test'}).status_code, 200)
        blocked = self.client.post(URL, {'email': 'A@Jehostarter.test'})  # same inbox, other casing
        self.assertEqual(blocked.status_code, 429)
        # Someone else on the same connection is not blocked.
        self.assertEqual(self.client.post(URL, {'email': 'b@jehostarter.test'}).status_code, 200)

    @mock.patch('users.views.send_password_reset_email')
    def test_throttle_message_is_friendly(self, send):
        for _ in range(3):
            self.client.post(URL, {'email': 'a@jehostarter.test'})
        res = self.client.post(URL, {'email': 'a@jehostarter.test'})
        self.assertEqual(res.status_code, 429)
        self.assertTrue(res.data['detail'].startswith('Too many attempts. Please try again in '))
        self.assertRegex(res.data['detail'], r'in (\d+ minutes?|1 hour)\.$')
        self.assertNotIn('Expected available', res.data['detail'])
        self.assertEqual(res.data['code'], 'throttled')
        self.assertGreater(res.data['retry_after_seconds'], 0)

    @mock.patch('users.views.send_password_reset_email')
    def test_connection_limit_still_applies(self, send):
        for i in range(10):
            self.client.post(URL, {'email': f'nobody{i}@jehostarter.test'})
        self.assertEqual(self.client.post(URL, {'email': 'a@jehostarter.test'}).status_code, 429)


@override_settings(CACHES=LOCMEM)
class EmailFailureAlertTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create_user(username='u', email='u@jehostarter.test', password='x-Secret-123')
        self.staff = User.objects.create_user(username='s', email='s@jehostarter.test', password='x-Secret-123', is_staff=True)

    def tearDown(self):
        cache.clear()

    @mock.patch('users.views.send_password_reset_email', side_effect=ConnectionError('closed'))
    def test_failed_reset_alerts_staff_once_and_user_sees_normal_reply(self, send):
        res = self.client.post(URL, {'email': 'u@jehostarter.test'})
        self.assertEqual(res.status_code, 200)
        self.assertIn('If an account exists', res.data['detail'])
        alerts = Notification.objects.filter(notification_type='system_alert')
        self.assertEqual(list(alerts.values_list('recipient__username', flat=True)), ['s'])
        self.assertNotIn('closed', alerts.first().message)  # no raw error text
        # A second failure within the hour doesn't alert again.
        self.client.post(URL, {'email': 'u@jehostarter.test'})
        self.assertEqual(Notification.objects.filter(notification_type='system_alert').count(), 1)

    @mock.patch('users.views.send_verification_email', side_effect=ConnectionError('smtp secret detail'))
    def test_resend_failure_hides_raw_error(self, send):
        self.client.force_authenticate(self.user)
        res = self.client.post('/api/users/resend-verification/')
        self.assertEqual(res.status_code, 503)
        self.assertNotIn('smtp secret detail', res.data['detail'])
        self.assertTrue(Notification.objects.filter(notification_type='system_alert', recipient=self.staff).exists())


class WaitTextTests(TestCase):
    def test_wait_text(self):
        from utils.exception_handler import wait_text
        self.assertEqual(wait_text(20), '1 minute')
        self.assertEqual(wait_text(739), '13 minutes')
        self.assertEqual(wait_text(3600), '1 hour')
        self.assertEqual(wait_text(7201), '3 hours')
        self.assertEqual(wait_text(None), 'a little while')
