"""Hourly chaperone pricing: estimate, card hold, tracked time and the final charge."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APITestCase, APIClient

from services import chaperone_pricing as cp
from services.chaperone_pricing import ChaperonePricingError
from services.models import ChaperoneRate, ServiceProviderProfile, ServiceRequest

User = get_user_model()
D = Decimal


def au_rate():
    # Seeded by migration 0022.
    return ChaperoneRate.objects.get(country_code='AU')


class AustraliaRateSeedTests(TestCase):
    def test_australia_rates_are_seeded(self):
        r = au_rate()
        self.assertEqual((r.currency, r.hourly_rate, r.per_km_rate, r.commission_percent),
                         ('AUD', D('54.00'), D('0.30'), D('20.00')))
        self.assertEqual((r.min_hours, r.full_day_hours, r.max_services_per_booking),
                         (D('1.00'), D('8.00'), 2))


class QuoteTests(TestCase):
    def test_three_hours(self):
        q = cp.quote(au_rate(), '3')
        self.assertEqual(q.estimate, D('162.00'))
        # (3 + 1 buffer) x 54 + 30 km x 0.30
        self.assertEqual(q.hold_amount, D('225.00'))

    def test_under_an_hour_is_charged_as_one_hour(self):
        q = cp.quote(au_rate(), '0.5')
        self.assertEqual(q.hours, D('1.00'))
        self.assertEqual(q.estimate, D('54.00'))

    def test_full_day(self):
        q = cp.quote(au_rate(), None, is_full_day=True)
        self.assertEqual(q.estimate, D('432.00'))
        # A full day has no buffer: 8 x 54 + 9
        self.assertEqual(q.hold_amount, D('441.00'))

    def test_eight_hours_or_more_must_be_a_full_day(self):
        with self.assertRaises(ChaperonePricingError):
            cp.quote(au_rate(), '8')

    def test_hours_must_be_quarter_hours(self):
        for bad in ('1.1', '0', '-2', 'abc', '13', None):
            with self.assertRaises(ChaperonePricingError, msg=bad):
                cp.quote(au_rate(), bad)


class FinalChargeTests(TestCase):
    def _details(self, expected='3', full_day=False):
        from services.models import ChaperoneService
        r = au_rate()
        d = ChaperoneService()
        cp.apply_quote(d, cp.quote(r, expected, full_day), r)
        d.started_at = timezone.now()
        return d

    def test_rounds_up_to_15_minutes_and_splits_20_percent(self):
        d = self._details('3')
        fc = cp.final_charge(d, d.started_at + timedelta(hours=3, minutes=10), D('20'))
        self.assertEqual(fc.billed_minutes, 195)
        self.assertEqual(fc.hours_amount, D('175.50'))
        self.assertEqual(fc.km_amount, D('6.00'))
        self.assertEqual(fc.total, D('181.50'))
        # 20% of hours and petrol
        self.assertEqual(fc.platform_fee, D('36.30'))
        self.assertEqual(fc.provider_payout, D('145.20'))
        self.assertFalse(fc.capped)

    def test_short_service_is_charged_one_hour(self):
        d = self._details('1')
        fc = cp.final_charge(d, d.started_at + timedelta(minutes=20), D('0'))
        self.assertEqual(fc.billed_minutes, 60)
        self.assertEqual(fc.total, D('54.00'))

    def test_charge_never_exceeds_the_hold(self):
        d = self._details('3')
        fc = cp.final_charge(d, d.started_at + timedelta(hours=6), D('50'))
        self.assertTrue(fc.capped)
        self.assertEqual(fc.total, D('225.00'))
        self.assertEqual(fc.platform_fee, D('45.00'))
        self.assertEqual(fc.provider_payout, D('180.00'))

    def test_full_day_is_capped_at_eight_hours(self):
        d = self._details(full_day=True)
        fc = cp.final_charge(d, d.started_at + timedelta(hours=9), D('0'))
        self.assertEqual(fc.billed_minutes, 480)
        self.assertEqual(fc.hours_amount, D('432.00'))


class ChaperoneBookingApiTests(APITestCase):
    URL = '/api/services/'

    def setUp(self):
        self.customer = User.objects.create_user(
            username='cust', password='pass', current_country='AU', city='Sydney')
        self.client = APIClient()
        self.client.force_authenticate(self.customer)

    def _payload(self, **over):
        details = {'help_type': ['administration', 'shopping'], 'location': 'Sydney',
                   'address': '1 George St', 'expected_hours': '3'}
        details.update(over.pop('details', {}))
        data = {'service_type': 'chaperone', 'description': 'Help settling in',
                'country_code': 'AU', 'city': 'Sydney',
                'scheduled_at': (timezone.now() + timedelta(days=2)).isoformat(),
                'chaperone_details': details}
        data.update(over)
        return data

    def test_booking_sets_price_to_the_hold_amount(self):
        r = self.client.post(self.URL, self._payload(), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        sr = ServiceRequest.objects.get(pk=r.data['id'])
        self.assertEqual((sr.price, sr.currency), (D('225.00'), 'AUD'))
        cd = sr.chaperone_details
        self.assertEqual((cd.expected_hours, cd.hourly_rate, cd.per_km_rate, cd.commission_percent),
                         (D('3.00'), D('54.00'), D('0.30'), D('20.00')))
        self.assertEqual(cd.hold_amount, D('225.00'))

    def test_client_cannot_set_the_price(self):
        r = self.client.post(self.URL, self._payload(price='1.00'), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(ServiceRequest.objects.get(pk=r.data['id']).price, D('225.00'))

    def test_more_than_two_services_needs_a_full_day(self):
        three = ['administration', 'shopping', 'transport']
        r = self.client.post(self.URL, self._payload(details={'help_type': three}), format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'too_many_services')
        r = self.client.post(self.URL, self._payload(
            details={'help_type': three, 'is_full_day': True, 'expected_hours': None}), format='json')
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(ServiceRequest.objects.get(pk=r.data['id']).price, D('441.00'))

    def test_date_is_required_and_limited_to_six_days(self):
        r = self.client.post(self.URL, self._payload(scheduled_at=None), format='json')
        self.assertEqual(r.status_code, 400)
        far = (timezone.now() + timedelta(days=8)).isoformat()
        r = self.client.post(self.URL, self._payload(scheduled_at=far), format='json')
        self.assertEqual(r.data['code'], 'scheduled_too_far')
        self.assertFalse(ServiceRequest.objects.exists())

    def test_country_without_a_rate_cannot_book(self):
        ng = User.objects.create_user(username='ng', password='pass', current_country='NG')
        self.client.force_authenticate(ng)
        r = self.client.post(self.URL, self._payload(country_code='NG'), format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'chaperone_unavailable')

    def test_quote_endpoint(self):
        r = self.client.get('/api/services/chaperone/quote/?hours=3')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual((r.data['estimate'], r.data['hold_amount'], r.data['currency']),
                         ('162.00', '225.00', 'AUD'))
        r = self.client.get('/api/services/chaperone/quote/?full_day=1')
        self.assertEqual(r.data['hold_amount'], '441.00')


class ChaperoneServiceFlowTests(APITestCase):
    """Start, finish, final charge and the chaperone's 80% payout."""

    def setUp(self):
        self.customer = User.objects.create_user(
            username='cust', password='pass', current_country='AU', city='Sydney')
        self.chap = User.objects.create_user(
            username='chap', password='pass', current_country='AU', city='Sydney')
        ServiceProviderProfile.objects.create(
            user=self.chap, service_type='chaperone', country_code='AU', city='Sydney',
            is_active=True, approval_status='approved', stripe_account_id='acct_chap1')
        self.client = APIClient()
        self.client.force_authenticate(self.customer)
        r = self.client.post('/api/services/', {
            'service_type': 'chaperone', 'description': 'Help', 'country_code': 'AU',
            'city': 'Sydney', 'scheduled_at': (timezone.now() + timedelta(days=1)).isoformat(),
            'chaperone_details': {'help_type': ['administration'], 'expected_hours': '3'},
        }, format='json')
        assert r.status_code == 201, r.data
        self.sr = ServiceRequest.objects.get(pk=r.data['id'])
        self.sr.provider = self.chap
        self.sr.status = 'accepted'
        self.sr.payment_id = 'pay_1'
        self.sr.payment_status = 'authorized'
        self.sr.save()
        self.client.force_authenticate(self.chap)
        self.url = f'/api/services/{self.sr.id}/trip-status/'

    def test_start_records_the_time(self):
        r = self.client.patch(self.url, {'status': 'in_progress'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        self.sr.refresh_from_db()
        self.assertEqual(self.sr.status, 'in_progress')
        self.assertIsNotNone(self.sr.chaperone_details.started_at)

    def test_cannot_start_before_payment_is_held(self):
        self.sr.payment_status = 'unpaid'
        self.sr.save()
        r = self.client.patch(self.url, {'status': 'in_progress'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'payment_not_held')

    def test_cannot_finish_before_starting_or_without_km(self):
        r = self.client.patch(self.url, {'status': 'completed', 'km_driven': '5'}, format='json')
        self.assertEqual(r.data['code'], 'not_started')
        self.client.patch(self.url, {'status': 'in_progress'}, format='json')
        r = self.client.patch(self.url, {'status': 'completed'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data['code'], 'km_required')
        self.sr.refresh_from_db()
        self.assertEqual(self.sr.status, 'in_progress')

    @patch('utils.payment_client.payment_client.transfer_funds', return_value={'id': 'tr_1'})
    @patch('utils.payment_client.payment_client.capture_payment', return_value={'status': 'captured'})
    def test_finish_charges_actual_time_and_pays_out_80_percent(self, capture, transfer):
        self.client.patch(self.url, {'status': 'in_progress'}, format='json')
        cd = self.sr.chaperone_details
        cd.refresh_from_db()
        cd.started_at = timezone.now() - timedelta(hours=3, minutes=10)
        cd.save()

        r = self.client.patch(self.url, {'status': 'completed', 'km_driven': '20',
                                         'work_summary': 'Opened bank account, applied for TFN'},
                              format='json')
        self.assertEqual(r.status_code, 200, r.data)
        capture.assert_called_once_with(payment_id='pay_1', amount=D('181.50'))
        tr = transfer.call_args.kwargs
        self.assertEqual((tr['amount'], tr['currency'], tr['destination_account']),
                         (D('145.20'), 'AUD', 'acct_chap1'))

        self.sr.refresh_from_db()
        self.assertEqual((self.sr.status, self.sr.payment_status), ('completed', 'captured'))
        self.assertEqual((self.sr.price, self.sr.platform_fee, self.sr.provider_payout),
                         (D('181.50'), D('36.30'), D('145.20')))
        cd.refresh_from_db()
        self.assertEqual((cd.billed_minutes, cd.km_driven, cd.hours_amount, cd.km_amount),
                         (195, D('20.00'), D('175.50'), D('6.00')))
        self.assertEqual(cd.work_summary, 'Opened bank account, applied for TFN')
        self.assertEqual(r.data['chaperone']['charged'], '181.50')
        self.assertFalse(r.data['chaperone']['capped_at_hold'])

    @patch('utils.payment_client.payment_client.transfer_funds', return_value={'id': 'tr_1'})
    @patch('utils.payment_client.payment_client.capture_payment',
           return_value={'status': 'success', 'provider_fee': '6.66'})
    def test_stripe_card_fee_comes_off_before_the_80_20_split(self, capture, transfer):
        self.client.patch(self.url, {'status': 'in_progress'}, format='json')
        cd = self.sr.chaperone_details
        cd.refresh_from_db()
        cd.started_at = timezone.now() - timedelta(hours=3, minutes=10)
        cd.save()
        r = self.client.patch(self.url, {'status': 'completed', 'km_driven': '20',
                                         'work_summary': 'Done'}, format='json')
        self.assertEqual(r.status_code, 200, r.data)
        # 181.50 - 6.66 = 174.84; Jehostarter 20 % = 34.97; chaperone 139.87
        self.assertEqual(transfer.call_args.kwargs['amount'], D('139.87'))
        self.sr.refresh_from_db()
        self.assertEqual((self.sr.card_fee, self.sr.platform_fee, self.sr.provider_payout),
                         (D('6.66'), D('34.97'), D('139.87')))
        self.assertEqual(self.sr.card_fee + self.sr.platform_fee + self.sr.provider_payout, D('181.50'))
        self.assertEqual(r.data['card_fee'], 6.66)
