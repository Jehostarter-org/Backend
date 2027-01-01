from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from .models import EligibilityCheck

User = get_user_model()
URL = '/api/plan/gold/eligibility/check/home'


class HomeEligibilitySubmitTests(TestCase):
    """The home-country form used to crash when a country name was sent instead of a code."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="mover", password="pass", email="mover@example.com",
            current_country="NG", destination_country="AU", migration_status="planning",
        )
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def post(self, country, phone='+2348000000000'):
        return self.client.post(URL, {
            'destination_country': country, 'destination_city': 'Sydney', 'email': 'mover@example.com',
            'phone': phone, 'passport_expiry': '2031-06-30',
            'passport': SimpleUploadedFile('passport.png', b'\x89PNG test', content_type='image/png'),
        }, format='multipart')

    def test_country_name_is_saved_as_its_code(self):
        res = self.post('Australia')
        self.assertIn(res.status_code, (200, 201), res.data)
        check = EligibilityCheck.objects.get(user=self.user)
        self.assertEqual(check.destination_country, 'AU')
        self.assertEqual(check.phone, '+2348000000000')

    def test_code_in_lower_case_is_accepted(self):
        res = self.post('au')
        self.assertIn(res.status_code, (200, 201), res.data)
        self.assertEqual(EligibilityCheck.objects.get(user=self.user).destination_country, 'AU')

    def test_unknown_country_is_a_clear_400_not_a_crash(self):
        res = self.post('Atlantis')
        self.assertEqual(res.status_code, 400)
        self.assertIn('destination_country', res.data)
        self.assertFalse(EligibilityCheck.objects.filter(user=self.user).exists())
