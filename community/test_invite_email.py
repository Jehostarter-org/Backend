from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient, APITestCase

from notifications.models import Notification

from .models import Community, CommunityInvite, CommunityMember

User = get_user_model()


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'invite-tests'}},
)
class InviteByEmailTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.admin = User.objects.create_user(username='gadmin', email='gadmin@jehostarter.test', password='x', first_name='Ada', last_name='Admin')
        self.friend = User.objects.create_user(username='friend', email='Friend@Jehostarter.test', password='x')
        self.member = User.objects.create_user(username='member', email='member@jehostarter.test', password='x')
        self.staff = User.objects.create_user(username='staff', email='staff@jehostarter.test', password='x', is_staff=True)
        self.community = Community.objects.create(name='Sydney Newcomers', slug='sydney-newcomers', description='x', creator=self.admin)
        CommunityMember.objects.create(community=self.community, user=self.admin, role='admin', status='approved')
        CommunityMember.objects.create(community=self.community, user=self.member, role='member', status='approved')
        self.client.force_authenticate(self.admin)
        self.url = reverse('invite_email', args=[self.community.pk])

    def tearDown(self):
        cache.clear()

    def test_sends_branded_email_and_in_app_notification(self):
        res = self.client.post(self.url, {'emails': ['friend@jehostarter.test', 'FRIEND@jehostarter.test']}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['sent'], ['friend@jehostarter.test'])  # duplicate dropped, case ignored
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, [self.friend.email])
        self.assertIn('Sydney Newcomers', msg.subject)
        self.assertIn('Ada Admin', msg.body)
        invite = CommunityInvite.objects.get(community=self.community)
        self.assertIn(f'/invite/{invite.token}', msg.body)
        self.assertIn(f'/invite/{invite.token}', msg.alternatives[0][0])
        n = Notification.objects.get(recipient=self.friend, notification_type='community_invite')
        self.assertEqual(n.link, f'/invite/{invite.token}')

    def test_skips_members_and_unknown_emails(self):
        res = self.client.post(self.url, {'emails': ['member@jehostarter.test', 'nobody@jehostarter.test']}, format='json')
        self.assertEqual(res.data['sent'], [])
        self.assertEqual(sorted(res.data['skipped']), ['member@jehostarter.test', 'nobody@jehostarter.test'])
        self.assertEqual(len(mail.outbox), 0)

    @mock.patch('community.views.send_invite_email', side_effect=ConnectionError('closed'))
    def test_failed_email_is_reported_not_hidden(self, send):
        res = self.client.post(self.url, {'emails': ['friend@jehostarter.test']}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['sent'], [])
        self.assertEqual(res.data['failed'], ['friend@jehostarter.test'])
        self.assertIn("couldn't be emailed", res.data['detail'])
        # The invitee still sees it in the app, and staff are alerted.
        self.assertTrue(Notification.objects.filter(recipient=self.friend, notification_type='community_invite').exists())
        self.assertTrue(Notification.objects.filter(recipient=self.staff, notification_type='system_alert').exists())

    def test_non_admin_cannot_invite(self):
        self.client.force_authenticate(self.member)
        res = self.client.post(self.url, {'emails': ['friend@jehostarter.test']}, format='json')
        self.assertEqual(res.status_code, 403)
