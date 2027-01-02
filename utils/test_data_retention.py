import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from memberships.models import EligibilityCheck, EligibilityDocument
from services.models import ServiceProviderProfile
from shops.models import MarketplaceSettings
from utils.data_retention import apply_data_retention
from verification.models import KycDocument

MEDIA = tempfile.mkdtemp()
User = get_user_model()


def img(name='doc.jpg'):
    return SimpleUploadedFile(name, b'\xff\xd8\xff fake', content_type='image/jpeg')


@override_settings(MEDIA_ROOT=MEDIA)
class DataRetentionTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def make_user(self, name, closed_days_ago=None):
        u = User.objects.create_user(username=name, email=f'{name}@example.test', password='x-Pass-123',
                                     first_name=name.title(), last_name='Person', phone='0400000000')
        if closed_days_ago is not None:
            u.is_active = False
            u.closed_at = timezone.now() - timedelta(days=closed_days_ago)
            u.save()
        return u

    def test_closed_account_is_anonymised_after_90_days_only(self):
        old = self.make_user('oldclosed', closed_days_ago=91)
        recent = self.make_user('newclosed', closed_days_ago=10)
        staff_deactivated = self.make_user('deactivated')
        staff_deactivated.is_active = False
        staff_deactivated.save()

        stats = apply_data_retention()

        self.assertEqual(stats.accounts_anonymised, 1)
        old.refresh_from_db()
        self.assertEqual((old.email, old.first_name, old.phone), ('', '', ''))
        self.assertEqual(old.username, f'deleted-{old.pk}')
        self.assertFalse(old.has_usable_password())
        self.assertIsNotNone(old.anonymised_at)
        recent.refresh_from_db()
        self.assertEqual(recent.email, 'newclosed@example.test')
        staff_deactivated.refresh_from_db()
        self.assertEqual(staff_deactivated.email, 'deactivated@example.test')
        # Running again does nothing new.
        self.assertEqual(apply_data_retention().accounts_anonymised, 0)

    def test_id_documents_deleted_two_years_after_closing(self):
        gone = self.make_user('twoyears', closed_days_ago=731)
        kept = self.make_user('oneyear', closed_days_ago=365)
        for u in (gone, kept):
            KycDocument.objects.create(user=u, subject='provider', kind='photo_id', file=img())
        apply_data_retention()
        self.assertFalse(KycDocument.objects.filter(user=gone).exists())
        self.assertTrue(KycDocument.objects.filter(user=kept).exists())

    def test_rejected_documents_deleted_after_90_days(self):
        u = self.make_user('applicant')
        old_rejected = EligibilityCheck.objects.create(
            user=u, pathway='A', status='rejected', reviewed_at=timezone.now() - timedelta(days=91))
        new_rejected = EligibilityCheck.objects.create(
            user=u, pathway='A', status='rejected', reviewed_at=timezone.now() - timedelta(days=5))
        approved = EligibilityCheck.objects.create(
            user=u, pathway='A', status='approved', reviewed_at=timezone.now() - timedelta(days=400))
        for check in (old_rejected, new_rejected, approved):
            EligibilityDocument.objects.create(eligibility_check=check, document_type='visa_passport_page',
                                               file=img())
        profile = ServiceProviderProfile.objects.create(
            user=u, service_type='chaperone', country_code='AU', kyc_status='rejected',
            kyc_reviewed_at=timezone.now() - timedelta(days=100))
        KycDocument.objects.create(user=u, subject='provider', provider_profile=profile, kind='selfie', file=img())

        stats = apply_data_retention()

        self.assertEqual(stats.documents_deleted, 2)
        self.assertFalse(old_rejected.documents.exists())
        self.assertTrue(new_rejected.documents.exists())
        self.assertTrue(approved.documents.exists())
        self.assertFalse(KycDocument.objects.filter(provider_profile=profile).exists())

    def test_closing_own_account_records_when(self):
        u = self.make_user('closer')
        client = APIClient()
        client.force_authenticate(u)
        res = client.post('/api/users/delete-account/', {'password': 'x-Pass-123'}, format='json')
        self.assertEqual(res.status_code, 200)
        u.refresh_from_db()
        self.assertFalse(u.is_active)
        self.assertIsNotNone(u.closed_at)


class CancellationFeeDefaultTests(TestCase):
    def test_default_cancellation_fee_is_five_percent(self):
        self.assertEqual(MarketplaceSettings.load().cancellation_fee_percent, Decimal('5'))
