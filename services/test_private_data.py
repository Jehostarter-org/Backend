import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from services.models import ServiceProviderProfile
from utils.media import MEDIA_LINK_MAX_AGE, is_private

User = get_user_model()

PRIVATE_FIELDS = (
    'national_identity_number', 'tax_file_number_reference', 'sim_card_reference',
    'emergency_contact', 'phone_number', 'user_email', 'home_base_location',
    'home_base_latitude', 'home_base_longitude', 'driver_license_image',
    'license_number', 'stripe_account_id',
)


class ChaperoneListHidesPrivateDetailsTests(APITestCase):
    def test_customers_only_get_public_fields(self):
        chap = User.objects.create_user(username='chap', email='chap@example.com',
                                        current_country='AU', city='Sydney')
        ServiceProviderProfile.objects.create(
            user=chap, service_type='chaperone', country_code='AU', city='Sydney',
            approval_status='approved', kyc_status='verified', is_active=True, first_name='Cara', last_name='Chap',
            national_identity_number='NIN123', tax_file_number_reference='TFN999',
            sim_card_reference='SIM1', emergency_contact='+61400000000',
            phone_number='+61411111111', home_base_location='1 Secret St',
        )
        customer = User.objects.create_user(username='cust', email='cust@example.com',
                                            current_country='AU', city='Sydney')
        client = APIClient()
        client.force_authenticate(customer)
        r = client.get('/api/services/chaperones/available/')
        self.assertEqual(r.status_code, 200, r.data)
        rows = r.data['results'] if isinstance(r.data, dict) else r.data
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['full_name'], 'Cara Chap')
        self.assertTrue(row['is_verified'])
        for field in PRIVATE_FIELDS:
            self.assertNotIn(field, row)
        body = str(r.content)
        for secret in ('NIN123', 'TFN999', 'SIM1', '+61400000000', '1 Secret St', 'chap@example.com'):
            self.assertNotIn(secret, body)


class PrivateUploadsNeedSignedLinksTests(APITestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        self.addCleanup(self.override.disable)

    def _storage(self):
        from utils.media import SignedMediaStorage
        return SignedMediaStorage(location=self.media, base_url='/media/')

    def test_private_file_needs_a_valid_signed_link(self):
        st = self._storage()
        name = st.save('eligibility_documents/2027/01/passport.jpg', SimpleUploadedFile('passport.jpg', b'secret'))
        self.assertTrue(is_private(name))
        url = st.url(name)
        self.assertIn('?t=', url)

        bare = url.split('?')[0]
        self.assertEqual(self.client.get(bare).status_code, 404)
        self.assertEqual(self.client.get(bare + '?t=1abc:forged').status_code, 404)

        ok = self.client.get(url)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(b''.join(ok.streaming_content), b'secret')
        self.assertIn('no-store', ok['Cache-Control'])

    def test_signed_link_expires(self):
        from unittest import mock
        st = self._storage()
        name = st.save('driver_licenses/lic.jpg', SimpleUploadedFile('lic.jpg', b'x'))
        url = st.url(name)
        with mock.patch('django.core.signing.time.time', return_value=__import__('time').time() + MEDIA_LINK_MAX_AGE + 60):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_link_for_one_file_does_not_open_another(self):
        st = self._storage()
        a = st.save('eligibility_documents/a.pdf', SimpleUploadedFile('a.pdf', b'a'))
        b = st.save('eligibility_documents/b.pdf', SimpleUploadedFile('b.pdf', b'b'))
        token = st.url(a).split('?t=')[1]
        self.assertEqual(self.client.get(f'/media/{b}?t={token}').status_code, 404)

    def test_public_images_still_open_without_a_link(self):
        st = self._storage()
        name = st.save('avatars/me.png', SimpleUploadedFile('me.png', b'img'))
        url = st.url(name)
        self.assertNotIn('?t=', url)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_new_uploads_get_random_names(self):
        field = ServiceProviderProfile._meta.get_field('driver_license_image')
        name = field.generate_filename(None, 'my passport scan.JPG')
        self.assertTrue(name.startswith('driver_licenses/'))
        self.assertNotIn('passport', name)
        self.assertTrue(name.endswith('.jpg'))

    def test_path_traversal_is_refused(self):
        self.assertEqual(self.client.get('/media/../backend/settings.py').status_code, 404)
