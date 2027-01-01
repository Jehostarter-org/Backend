"""One account per email (ignoring capital letters), enforced by the database."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from rest_framework.test import APIClient

from community.models import Community, Message
from users.serializers import _save_new_account
from rest_framework import serializers

User = get_user_model()


class DuplicateEmailTests(TestCase):
    def test_database_refuses_same_email_any_case(self):
        User.objects.create_user(username='a1', email='ada@example.com', password='x')
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username='a2', email='ADA@Example.com', password='x')

    def test_blank_emails_are_not_treated_as_duplicates(self):
        User.objects.create_user(username='b1', password='x')
        User.objects.create_user(username='b2', password='x')
        self.assertEqual(User.objects.filter(email='').count(), 2)

    def test_double_submitted_sign_up_gets_a_clear_error(self):
        # Simulates the second of two simultaneous sign-ups: the form's
        # "already exists" check passed, but the first request saved first.
        User.objects.create_user(username='c1', email='sam@example.com', password='x')
        second = User(username='c2', email='sam@example.com')
        second.set_password('x')
        with self.assertRaises(serializers.ValidationError) as ctx:
            _save_new_account(second)
        self.assertIn('email', ctx.exception.detail)

    def test_admin_form_rejects_duplicate_email(self):
        from django.contrib.admin.sites import site
        User.objects.create_user(username='d1', email='kim@example.com', password='x')
        other = User.objects.create_user(username='d2', email='kim2@example.com', password='x')
        other.email = 'KIM@example.com'
        with self.assertRaises(Exception) as ctx:
            other.full_clean(exclude=['password'])
        self.assertIn('already exists', str(ctx.exception))
        self.assertIn(User, site._registry)


class GoogleSignInNeverDeletesAccountsTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def _google(self, email):
        info = {'email': email, 'given_name': 'G', 'family_name': 'User'}
        with mock.patch('users.views.config', return_value='test-client-id'), \
             mock.patch('users.views.id_token.verify_oauth2_token', return_value=info):
            return self.client.post('/api/users/auth/google/', {'credential': 'x'}, format='json')

    def test_existing_account_is_used_whatever_the_case(self):
        user = User.objects.create_user(username='e1', email='eve@example.com', password='x')
        res = self._google('Eve@Example.com')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(User.objects.filter(email__iexact='eve@example.com').count(), 1)
        self.assertEqual(User.objects.get(email__iexact='eve@example.com').pk, user.pk)

    def test_new_email_creates_one_lowercase_account(self):
        res = self._google('New.Person@Example.com')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(User.objects.filter(email='new.person@example.com').exists())

    def test_sign_in_deletes_nothing(self):
        # Sign-in used to delete "extra" accounts sharing an email, and with
        # them all that person's group messages. It must only pick one.
        from users.views import _pick_account_for_email
        a = User.objects.create_user(username='f1', email='fay@example.com', password='x')
        community = Community.objects.create(name='G', slug='g', description='d', creator=a)
        Message.objects.create(community=community, sender=a, content='hello')
        self.assertEqual(_pick_account_for_email('FAY@example.com').pk, a.pk)
        res = self._google('fay@example.com')
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(User.objects.filter(pk=a.pk).exists())
        self.assertEqual(Message.objects.filter(sender=a).count(), 1)
