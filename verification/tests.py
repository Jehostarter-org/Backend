from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from memberships.models import EligibilityCheck
from notifications.models import Notification
from services.models import ServiceProviderProfile
from shops.instalments import expire_proposals
from shops.models import Order, Shop, ShopListing
from verification import services as kyc
from verification.models import KycDocument
from verification.permissions import REVIEWER_GROUP

User = get_user_model()


def jpg(name='id.jpg'):
    return SimpleUploadedFile(name, b'\xff\xd8\xff fake image', content_type='image/jpeg')


class Base(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.reviewer = User.objects.create_user(username='rev', email='rev@x.test', password='x')
        Group.objects.get_or_create(name=REVIEWER_GROUP)[0].user_set.add(self.reviewer)
        self.chap_user = User.objects.create_user(username='chap', email='chap@x.test', password='x',
                                                  current_country='AU')
        self.profile = ServiceProviderProfile.objects.create(
            user=self.chap_user, service_type='chaperone', country_code='AU', city='Sydney',
            first_name='Cara', last_name='Chap', national_identity_number='ID123',
            approval_status='pending', is_active=False)

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def upload(self, user, subject, pk, kind, **extra):
        return self.as_user(user).post('/api/verification/documents/',
                                       {'subject': subject, 'id': pk, 'kind': kind, 'file': jpg(f'{kind}.jpg'),
                                        **extra}, format='multipart')

    def upload_all(self, user, subject, obj):
        from verification.rules import required_documents
        for kind in required_documents(subject, obj):
            res = self.upload(user, subject, obj.pk, kind)
            self.assertEqual(res.status_code, 201, res.data)


class ProviderKycTests(Base):
    def test_required_documents_for_chaperone(self):
        res = self.as_user(self.chap_user).get('/api/verification/me/')
        row = res.data[0]
        self.assertEqual(row['status'], 'unverified')
        self.assertEqual(row['missing'], ['photo_id', 'selfie', 'police_check', 'right_to_work'])

    def test_transport_adds_driver_licence(self):
        self.upload(self.chap_user, 'provider', self.profile.pk, 'photo_id', offers_transport='true')
        self.profile.refresh_from_db()
        self.assertTrue(self.profile.offers_transport)
        self.assertIn('driver_licence', kyc.rules.missing_documents('provider', self.profile))

    def test_cannot_submit_with_missing_documents(self):
        self.upload(self.chap_user, 'provider', self.profile.pk, 'photo_id')
        res = self.as_user(self.chap_user).post('/api/verification/submit/',
                                                {'subject': 'provider', 'id': self.profile.pk}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'missing_documents')

    def test_full_flow_submit_then_reviewer_approves(self):
        self.upload_all(self.chap_user, 'provider', self.profile)
        res = self.as_user(self.chap_user).post('/api/verification/submit/',
                                                {'subject': 'provider', 'id': self.profile.pk}, format='json')
        self.assertEqual(res.data['status'], 'pending')
        # Nothing approves itself: still pending and not active.
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.kyc_status, self.profile.approval_status), ('pending', 'pending'))

        queue = self.as_user(self.reviewer).get('/api/verification/queue/').data
        self.assertEqual([r['id'] for r in queue], [str(self.profile.pk)])
        detail = self.as_user(self.reviewer).get(f'/api/verification/queue/provider/{self.profile.pk}/').data
        self.assertEqual(len(detail['documents']), 4)
        self.assertEqual(detail['identity']['national_identity_number'], 'ID123')

        res = self.as_user(self.reviewer).post(f'/api/verification/queue/provider/{self.profile.pk}/decide/',
                                               {'action': 'approve'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.kyc_status, self.profile.approval_status, self.profile.is_active),
                         ('verified', 'approved', True))
        self.assertTrue(Notification.objects.filter(recipient=self.chap_user,
                                                    notification_type='verification_result').exists())

    def test_reject_needs_reason_and_tells_the_person(self):
        self.upload_all(self.chap_user, 'provider', self.profile)
        url = f'/api/verification/queue/provider/{self.profile.pk}/decide/'
        self.assertEqual(self.as_user(self.reviewer).post(url, {'action': 'reject'}, format='json').status_code, 400)
        res = self.as_user(self.reviewer).post(url, {'action': 'reject', 'reason': 'Photo is blurry.'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.kyc_status, self.profile.kyc_reason), ('rejected', 'Photo is blurry.'))
        n = Notification.objects.get(recipient=self.chap_user, notification_type='verification_result')
        self.assertIn('Photo is blurry.', n.message)

    def test_old_approval_endpoint_also_needs_documents(self):
        res = self.as_user(self.reviewer).post(f'/api/services/admin/providers/{self.profile.pk}/process-approval/',
                                               {'action': 'approve'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'missing_documents')

    def test_identity_change_sends_verified_person_back_to_review(self):
        self.upload_all(self.chap_user, 'provider', self.profile)
        kyc.approve('provider', self.profile, self.reviewer)
        res = self.as_user(self.chap_user).patch(f'/api/services/provider-profiles/{self.profile.pk}/',
                                                 {'last_name': 'Changed'}, format='multipart')
        self.assertEqual(res.status_code, 200, res.data)
        self.profile.refresh_from_db()
        self.assertEqual((self.profile.kyc_status, self.profile.approval_status), ('pending', 'pending'))

    def test_bio_change_keeps_verification(self):
        self.upload_all(self.chap_user, 'provider', self.profile)
        kyc.approve('provider', self.profile, self.reviewer)
        self.as_user(self.chap_user).patch(f'/api/services/provider-profiles/{self.profile.pk}/',
                                           {'bio': 'Hello'}, format='multipart')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.kyc_status, 'verified')

    def test_new_id_photo_sends_back_to_review(self):
        self.upload_all(self.chap_user, 'provider', self.profile)
        kyc.approve('provider', self.profile, self.reviewer)
        self.upload(self.chap_user, 'provider', self.profile.pk, 'photo_id')
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.kyc_status, 'pending')

    def test_documents_are_private(self):
        self.upload(self.chap_user, 'provider', self.profile.pk, 'photo_id')
        doc = KycDocument.objects.get()
        self.assertTrue(doc.file.name.startswith('kyc_documents/'))
        self.assertNotIn('photo_id.jpg', doc.file.name)          # random name, not the upload's
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f'/media/{doc.file.name}').status_code, 404)  # no signature

    def test_other_users_cannot_see_or_upload_for_someone_else(self):
        stranger = User.objects.create_user(username='s', email='s@x.test', password='x')
        self.assertEqual(self.as_user(stranger).get('/api/verification/me/').data, [])
        res = self.upload(stranger, 'provider', self.profile.pk, 'photo_id')
        self.assertEqual(res.status_code, 404)

    def test_bad_file_type_refused(self):
        res = self.as_user(self.chap_user).post('/api/verification/documents/', {
            'subject': 'provider', 'id': self.profile.pk, 'kind': 'photo_id',
            'file': SimpleUploadedFile('x.exe', b'MZ', content_type='application/octet-stream')},
            format='multipart')
        self.assertEqual(res.status_code, 400)


class ReviewerRoleTests(Base):
    def test_ordinary_user_cannot_review(self):
        res = self.as_user(self.chap_user).get('/api/verification/queue/')
        self.assertEqual(res.status_code, 403)

    def test_reviewer_cannot_review_themselves(self):
        own = ServiceProviderProfile.objects.create(user=self.reviewer, service_type='chaperone',
                                                    country_code='AU', approval_status='pending')
        res = self.as_user(self.reviewer).post(f'/api/verification/queue/provider/{own.pk}/decide/',
                                               {'action': 'approve'}, format='json')
        self.assertEqual(res.status_code, 403)

    def test_reviewer_is_not_a_full_admin(self):
        self.assertFalse(self.reviewer.is_staff)
        # e.g. admin-only user management and payment views stay closed
        self.as_user(self.reviewer)
        self.assertEqual(self.client.get('/api/shops/admin/shops/stats/').status_code, 403)

    def test_reviewer_can_see_eligibility_queue_and_counts(self):
        EligibilityCheck.objects.create(user=self.chap_user, pathway='a', status='pending')
        res = self.as_user(self.reviewer).get('/api/verification/queue/counts/')
        self.assertEqual(res.data['eligibility_pending'], 1)


class SellerKycTests(Base):
    def setUp(self):
        super().setUp()
        self.seller = User.objects.create_user(username='seller', email='sell@x.test', password='x',
                                               current_country='AU')

    def test_new_shop_is_hidden_until_verified(self):
        res = self.as_user(self.seller).post('/api/shops/create/', {'name': 'My Shop', 'owner': self.seller.pk,
                                                                    'country_code': 'AU'}, format='json')
        self.assertIn(res.status_code, (200, 201), res.data)
        shop = Shop.objects.get(owner=self.seller)
        self.assertFalse(shop.is_active)
        self.upload_all(self.seller, 'seller', shop)
        kyc.submit('seller', shop, self.seller)
        kyc.approve('seller', shop, self.reviewer)
        shop.refresh_from_db()
        self.assertTrue(shop.is_active)
        self.assertEqual(shop.kyc_status, 'verified')

    def test_public_shop_shows_only_verified_badge(self):
        shop = Shop.objects.create(owner=self.seller, name='S', country_code='AU', is_active=True,
                                   kyc_status='verified')
        from shops.serializers import ShopBriefSerializer
        data = ShopBriefSerializer(shop).data
        self.assertTrue(data['is_verified'])
        for private in ('kyc_reason', 'kyc_documents', 'tax_number'):
            self.assertNotIn(private, data)


class GracePeriodTests(Base):
    def test_existing_accounts_reminded_then_paused(self):
        now = timezone.now()
        live = ServiceProviderProfile.objects.create(
            user=User.objects.create_user(username='old', email='old@x.test', password='x'),
            service_type='chaperone', country_code='AU', approval_status='approved', is_active=True,
            kyc_deadline=now + timedelta(days=2))
        self.assertEqual(kyc.grace_reminders(now), 1)
        self.assertEqual(kyc.grace_reminders(now), 0)            # only once
        self.assertEqual(kyc.pause_unverified(now), 0)
        self.assertEqual(kyc.pause_unverified(now + timedelta(days=3)), 1)
        live.refresh_from_db()
        self.assertEqual(live.approval_status, 'pending')

    def test_verified_accounts_are_not_paused(self):
        now = timezone.now()
        ServiceProviderProfile.objects.create(
            user=User.objects.create_user(username='ok', email='ok@x.test', password='x'),
            service_type='chaperone', country_code='AU', approval_status='approved', is_active=True,
            kyc_status='verified', kyc_deadline=now - timedelta(days=1))
        self.assertEqual(kyc.pause_unverified(now), 0)


class EligibilityReviewTests(Base):
    def test_submission_stays_pending_whatever_the_file_count(self):
        files = {'visa_document': jpg('v.jpg'), 'payslips': jpg('p.jpg'), 'bank_statement': jpg('b.jpg'),
                 'address_proof': jpg('a.jpg')}
        res = self.as_user(self.chap_user).post('/api/memberships/plan/gold/eligibility/check/destination', files,
                                                format='multipart')
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data['status'], 'pending')


@patch('utils.payment_client.payment_client.create_setup_intent',
       return_value={'client_secret': 's', 'customer_id': 'cus_1'})
class ProposalTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.seller = User.objects.create_user(username='seller', email='s@x.test', password='x', current_country='AU')
        self.buyer = User.objects.create_user(username='buyer', email='b@x.test', password='x', current_country='AU')
        self.shop = Shop.objects.create(owner=self.seller, name='S', country_code='AU', is_active=True,
                                        kyc_status='verified', stripe_account_id='acct_1',
                                        stripe_onboarding_completed=True)
        self.listing = ShopListing.objects.create(shop=self.shop, title='Sofa', price=Decimal('300.00'))

    def as_user(self, u):
        self.client.force_authenticate(u)
        return self.client

    def propose(self):
        res = self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': 'monthly'},
                                            format='json')
        return res

    def test_buyer_needs_eligibility_check_first(self, _):
        res = self.propose()
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data['code'], 'eligibility_required')

    def test_propose_accept_then_review(self, _):
        EligibilityCheck.objects.create(user=self.buyer, pathway='a', status='pending')
        res = self.propose()
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get()
        self.assertEqual(order.status, 'proposed')
        self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/payment-method/', {'payment_method_id': 'pm_1'},
                                      format='json')
        self.assertTrue(Notification.objects.filter(recipient=self.seller, notification_type='order_placed').exists())
        res = self.as_user(self.seller).post(f'/api/shops/orders/{order.id}/respond/', {'action': 'accept'},
                                             format='json')
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')
        # A reviewer can't approve while the buyer's eligibility is still pending.
        reviewer = User.objects.create_user(username='rev', email='r@x.test', password='x')
        Group.objects.get_or_create(name=REVIEWER_GROUP)[0].user_set.add(reviewer)
        res = self.as_user(reviewer).post(f'/api/shops/admin/orders/{order.id}/process-approval/',
                                          {'action': 'approve'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'buyer_not_verified')

    def test_seller_declines(self, _):
        EligibilityCheck.objects.create(user=self.buyer, pathway='a', status='approved')
        self.propose()
        order = Order.objects.get()
        self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/payment-method/', {'payment_method_id': 'pm_1'},
                                      format='json')
        res = self.as_user(self.seller).post(f'/api/shops/orders/{order.id}/respond/',
                                             {'action': 'decline', 'reason': 'Sold elsewhere'}, format='json')
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'declined')

    def test_only_the_seller_can_answer(self, _):
        EligibilityCheck.objects.create(user=self.buyer, pathway='a', status='approved')
        self.propose()
        order = Order.objects.get()
        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/respond/', {'action': 'accept'},
                                            format='json')
        self.assertEqual(res.status_code, 404)

    def test_unanswered_proposal_expires_after_a_day(self, _):
        EligibilityCheck.objects.create(user=self.buyer, pathway='a', status='approved')
        self.propose()
        order = Order.objects.get()
        self.assertEqual(expire_proposals(timezone.now()), 0)
        self.assertEqual(expire_proposals(timezone.now() + timedelta(hours=25)), 1)
        order.refresh_from_db()
        self.assertEqual(order.status, 'expired')
