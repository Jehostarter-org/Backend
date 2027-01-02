"""Marketplace instalments: plans and fees, the daily job, collection, cancellation, refunds and seller holds."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from memberships.models import EligibilityCheck
from shops import instalments as ins
from shops.models import InstallmentSchedule, MarketplaceSettings, Order, Shop, ShopListing
from shops.views import _charge_installment
from utils.payment_client import PaymentClientError

User = get_user_model()
D = Decimal
PC = "utils.payment_client.payment_client"


class FakePayments:
    """Stand-in for the payment service: records calls, can be told to fail."""

    def __init__(self):
        self.n = 0
        self.charge_fails = False
        self.reversal_fails = False
        self.refunds = []
        self.reversals = []
        self.transfers = []

    def create_payment(self, **kw):
        self.n += 1
        return {'id': f'pay_{self.n}'}

    def create_hold(self, **kw):
        if self.charge_fails:
            raise PaymentClientError("card declined", status_code=402)
        return {'status': 'success'}

    card_fee = None

    def capture_payment(self, **kw):
        resp = {'status': 'success'}
        if self.card_fee is not None:
            resp['provider_fee'] = self.card_fee
        return resp

    def release_hold(self, **kw):
        return {'status': 'success'}

    def transfer_funds(self, **kw):
        self.transfers.append(kw)
        return {'provider_transfer_id': f"tr_{len(self.transfers)}", 'status': 'success'}

    def reverse_transfer(self, **kw):
        if self.reversal_fails:
            raise PaymentClientError("insufficient", status_code=409)
        self.reversals.append(kw)
        return {'status': 'success'}

    def refund_payment(self, **kw):
        self.refunds.append(kw)
        return {'status': 'success'}

    def create_setup_intent(self, **kw):
        return {'client_secret': 'seti_secret', 'customer_id': 'cus_1'}


class Base(TestCase):
    def setUp(self):
        self.fake = FakePayments()
        self.patches = [patch(f"{PC}.{name}", side_effect=getattr(self.fake, name)) for name in (
            'create_payment', 'create_hold', 'capture_payment', 'release_hold', 'transfer_funds',
            'reverse_transfer', 'refund_payment', 'create_setup_intent')]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

        self.seller = User.objects.create_user(username='seller', password='x', current_country='AU')
        self.buyer = User.objects.create_user(username='buyer', password='x', current_country='AU')
        self.other = User.objects.create_user(username='other', password='x', current_country='AU')
        self.admin = User.objects.create_user(username='admin', password='x', current_country='AU', is_staff=True)
        self.shop = Shop.objects.create(owner=self.seller, name='Shop', country_code='AU',
                                        stripe_account_id='acct_1', stripe_onboarding_completed=True,
                                        is_active=True, kyc_status='verified')
        self.listing = ShopListing.objects.create(shop=self.shop, title='Sofa', price=D('300.00'))
        # Buyers a reviewer has approved (needed to propose and to be approved)
        for u in (self.buyer, self.other):
            EligibilityCheck.objects.create(user=u, pathway='a', status='approved')
        self.client = APIClient()

    def as_user(self, user):
        self.client.force_authenticate(user)
        return self.client

    def create_order(self, plan='monthly'):
        """Buyer proposes and saves a card, then the seller accepts."""
        order = self.propose(plan)
        res = self.as_user(self.seller).post(f'/api/shops/orders/{order.id}/respond/', {'action': 'accept'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual(order.status, 'pending')
        return order

    def propose(self, plan='monthly', buyer=None):
        buyer = buyer or self.buyer
        res = self.as_user(buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': plan}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        order = Order.objects.get(pk=res.data['order']['id'])
        self.assertEqual(order.status, 'proposed')
        res = self.as_user(buyer).post(f'/api/shops/orders/{order.id}/payment-method/', {'payment_method_id': 'pm_1'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        return order

    def approve(self, order):
        res = self.as_user(self.admin).post(f'/api/shops/admin/orders/{order.id}/process-approval/', {'action': 'approve'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        return order

    def run_job(self, now):
        return ins.process_instalments(now=now, charge=_charge_installment)


class PlanTests(Base):
    def test_full_payment_is_refused(self):
        res = self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'payment_type': 'full'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data['code'], 'contact_seller')

    def test_monthly_plan_three_payments_three_and_a_half_percent(self):
        order = self.create_order('monthly')
        self.assertEqual((order.plan, order.fee_percent), ('monthly', D('3.50')))
        rows = list(order.installments.values_list('amount', 'platform_fee_amount', 'seller_amount'))
        self.assertEqual(rows, [(D('100.00'), D('3.50'), D('96.50'))] * 3)

    def test_weekly_plan_four_payments_two_percent(self):
        order = self.create_order('weekly')
        rows = list(order.installments.values_list('amount', 'platform_fee_amount', 'seller_amount'))
        self.assertEqual(rows, [(D('75.00'), D('1.50'), D('73.50'))] * 4)

    def test_unknown_plan(self):
        res = self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': 'daily'}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_fee_rates_come_from_settings(self):
        conf = MarketplaceSettings.load()
        conf.monthly_fee_percent = D('4.00')
        conf.save()
        self.assertEqual(self.create_order('monthly').fee_percent, D('4.00'))

    def test_shop_on_hold_takes_no_orders(self):
        Shop.objects.filter(pk=self.shop.pk).update(on_hold=True)
        res = self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': 'monthly'}, format='json')
        self.assertEqual(res.status_code, 409)

    def test_order_response_hides_stripe_ids(self):
        res = self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': 'monthly'}, format='json')
        self.assertEqual(res.status_code, 201, res.data)
        for key in ('stripe_customer_id', 'stripe_payment_method_id', 'transfer_group'):
            self.assertNotIn(key, res.data['order'])
        self.assertNotIn('payment_id', res.data['order']['installments'][0])


class CheckoutRetryTests(Base):
    """A card step that fails must not leave the buyer stuck with "already have a proposal"."""

    def start(self, plan='weekly'):
        return self.as_user(self.buyer).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': plan}, format='json')

    def test_retry_after_card_step_failed_starts_again(self):
        first = self.start()
        self.assertEqual(first.status_code, 201, first.data)
        # The card was never attached; the buyer tries again (here with another plan).
        second = self.start('monthly')
        self.assertEqual(second.status_code, 201, second.data)
        self.assertFalse(Order.objects.filter(pk=first.data['order']['id']).exists())
        order = Order.objects.get(pk=second.data['order']['id'])
        self.assertEqual((order.plan, order.installments.count()), ('monthly', 3))

    def test_complete_proposal_still_blocks_a_second_one(self):
        self.propose('weekly')
        res = self.start()
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data['code'], 'duplicate')


class FlowTests(Base):
    def test_approval_charges_first_instalment_and_reserves_item(self):
        order = self.approve(self.create_order('monthly'))
        first = order.installments.get(installment_number=1)
        self.assertEqual((first.status, first.transfer_id), ('paid', 'tr_1'))
        self.assertEqual(self.fake.transfers[0]['amount'], D('96.50'))
        self.listing.refresh_from_db()
        self.assertFalse(self.listing.is_available)
        # Nobody else can start a plan on the same item
        res = self.as_user(self.other).post('/api/shops/orders/', {'listing_id': self.listing.id, 'plan': 'monthly'}, format='json')
        self.assertEqual(res.status_code, 404)

    def test_stripe_card_fee_comes_off_before_the_seller_split(self):
        # A$100 monthly instalment, Stripe fee A$3.80: 96.20 left, Jehostarter 3.5 % = 3.37
        self.fake.card_fee = '3.80'
        order = self.approve(self.create_order('monthly'))
        first = order.installments.get(installment_number=1)
        self.assertEqual((first.card_fee, first.platform_fee_amount, first.seller_amount),
                         (D('3.80'), D('3.37'), D('92.83')))
        self.assertEqual(self.fake.transfers[0]['amount'], D('92.83'))

    def test_full_plan_then_collection(self):
        order = self.approve(self.create_order('monthly'))
        start = timezone.now()
        self.assertEqual(self.run_job(start + timedelta(days=1))['charged'], 0)  # nothing due yet
        self.assertEqual(self.run_job(start + timedelta(days=31))['charged'], 1)
        self.assertEqual(self.run_job(start + timedelta(days=61))['charged'], 1)
        order.refresh_from_db()
        self.assertEqual(order.status, 'ready_for_collection')
        self.assertEqual(len(self.fake.transfers), 3)

        # Only the buyer confirms collection
        res = self.as_user(self.seller).post(f'/api/shops/orders/{order.id}/confirm-collection/')
        self.assertEqual(res.status_code, 404)
        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/confirm-collection/')
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'completed')
        self.assertIsNotNone(order.collected_at)

    def test_collection_before_fully_paid_is_refused(self):
        order = self.approve(self.create_order('monthly'))
        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/confirm-collection/')
        self.assertEqual(res.status_code, 400)

    def test_missed_payment_retries_then_cancels_with_fee(self):
        conf = MarketplaceSettings.load()
        conf.cancellation_fee_percent = D('10.00')
        conf.save()
        order = self.approve(self.create_order('monthly'))
        start = timezone.now()
        self.fake.charge_fails = True
        self.assertEqual(self.run_job(start + timedelta(days=31))['failed'], 1)
        self.assertEqual(self.run_job(start + timedelta(days=32))['failed'], 1)
        inst2 = order.installments.get(installment_number=2)
        self.assertEqual((inst2.status, inst2.attempts), ('failed', 2))
        # Past the 3-day retry window: cancelled, buyer refunded 100 - 10 % = 90
        stats = self.run_job(start + timedelta(days=35))
        self.assertEqual(stats['cancelled'], 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.cancelled_by), ('refunded', 'missed_payment'))
        self.assertEqual((order.cancellation_fee, order.refund_amount), (D('10.00'), D('90.00')))
        self.assertEqual(self.fake.reversals[0]['amount'], D('96.50'))
        self.assertEqual(self.fake.refunds[0]['amount'], D('90.00'))
        self.listing.refresh_from_db()
        self.assertTrue(self.listing.is_available)


class CancelTests(Base):
    def paid_twice(self):
        order = self.approve(self.create_order('monthly'))
        self.run_job(timezone.now() + timedelta(days=31))
        order.refresh_from_db()
        return order

    def test_buyer_cancel_keeps_cancellation_fee(self):
        conf = MarketplaceSettings.load()
        conf.cancellation_fee_percent = D('10.00')
        conf.save()
        order = self.paid_twice()
        res = self.as_user(self.buyer).get(f'/api/shops/orders/{order.id}/')
        self.assertEqual(res.data['cancel_preview'], {'paid': '200.00', 'cancellation_fee': '20.00', 'refund': '180.00'})

        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/cancel/', {'reason': 'changed my mind'}, format='json')
        self.assertEqual(res.status_code, 200, res.data)
        order.refresh_from_db()
        self.assertEqual((order.status, order.cancelled_by), ('refunded', 'buyer'))
        self.assertEqual(sorted(r['amount'] for r in self.fake.reversals), [D('96.50'), D('96.50')])
        # Fee taken from the latest payment first: 80 + 100
        self.assertEqual(sorted(r['amount'] for r in self.fake.refunds), [D('80.00'), D('100.00')])
        # The third instalment will never be charged
        self.assertEqual(order.installments.get(installment_number=3).status, 'failed')
        self.assertEqual(self.run_job(timezone.now() + timedelta(days=70))['charged'], 0)

    def test_seller_cancel_is_full_refund(self):
        conf = MarketplaceSettings.load()
        conf.cancellation_fee_percent = D('10.00')
        conf.save()
        order = self.paid_twice()
        res = self.as_user(self.seller).post(f'/api/shops/orders/{order.id}/cancel/', {}, format='json')
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual((order.cancelled_by, order.cancellation_fee, order.refund_amount), ('seller', D('0.00'), D('200.00')))
        self.assertEqual(sum(r['amount'] for r in self.fake.refunds), D('200.00'))

    def test_outsider_cannot_cancel_or_see(self):
        order = self.paid_twice()
        self.assertEqual(self.as_user(self.other).post(f'/api/shops/orders/{order.id}/cancel/').status_code, 404)
        self.assertEqual(self.as_user(self.other).get(f'/api/shops/orders/{order.id}/').status_code, 404)

    def test_cancel_before_any_payment(self):
        order = self.create_order('monthly')
        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/cancel/')
        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, 'cancelled')
        self.assertEqual(self.fake.refunds, [])

    def test_completed_order_cannot_be_cancelled(self):
        order = self.paid_twice()
        Order.objects.filter(pk=order.pk).update(status='completed')
        res = self.as_user(self.buyer).post(f'/api/shops/orders/{order.id}/cancel/')
        self.assertEqual(res.status_code, 400)


class SellerOwesTests(Base):
    def setUp(self):
        super().setUp()
        self.order = self.approve(self.create_order('monthly'))
        self.fake.reversal_fails = True
        res = self.as_user(self.seller).post(f'/api/shops/orders/{self.order.id}/cancel/')
        self.assertEqual(res.status_code, 200)
        self.order.refresh_from_db()

    def test_buyer_waits_while_seller_is_short(self):
        self.assertEqual(self.order.status, 'refund_pending')
        self.assertEqual(self.order.seller_owed_amount, D('96.50'))
        self.assertEqual(self.fake.refunds, [])

    def test_shop_goes_on_hold_after_seven_days_and_is_hidden(self):
        self.assertEqual(self.run_job(timezone.now() + timedelta(days=3))['held'], 0)
        self.assertEqual(self.run_job(timezone.now() + timedelta(days=8))['held'], 1)
        self.shop.refresh_from_db()
        self.assertTrue(self.shop.on_hold)
        other_listing = ShopListing.objects.create(shop=self.shop, title='Lamp', price=D('20.00'))
        res = self.as_user(self.other).get(f'/api/shops/listings/{other_listing.id}/')
        self.assertEqual(res.status_code, 404)
        # The owner still sees their shop and why it's on hold; others don't see the reason
        res = self.as_user(self.seller).get('/api/shops/my/')
        self.assertTrue(res.data['on_hold'])
        self.assertIn('hold_reason', res.data)
        # No new buyers of any kind: no chat about its items, no new listings, no boosts
        res = self.as_user(self.other).post('/api/messaging/start/', {
            'linked_object_type': 'shop_listing', 'linked_object_id': other_listing.id,
            'recipient_id': self.seller.id, 'initial_message': 'Is this available?'}, format='json')
        self.assertEqual(res.status_code, 409)
        res = self.as_user(self.seller).post('/api/shops/listings/', {'title': 'Chair', 'price': '10.00'}, format='json')
        self.assertEqual(res.status_code, 403)
        res = self.as_user(self.seller).post(f'/api/shops/listings/{other_listing.id}/boost/', {'duration_days': 7}, format='json')
        self.assertEqual(res.status_code, 409)

    def test_repaid_in_stripe_refunds_buyer_and_lifts_hold(self):
        self.run_job(timezone.now() + timedelta(days=8))
        self.fake.reversal_fails = False
        self.assertEqual(self.run_job(timezone.now() + timedelta(days=9))['refunded'], 1)
        self.order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(self.order.status, 'refunded')
        self.assertFalse(self.shop.on_hold)
        self.assertEqual(self.fake.refunds[0]['amount'], D('100.00'))

    def test_admin_marks_seller_repaid(self):
        self.assertEqual(self.as_user(self.buyer).post(f'/api/shops/admin/orders/{self.order.id}/seller-repaid/').status_code, 403)
        res = self.as_user(self.admin).post(f'/api/shops/admin/orders/{self.order.id}/seller-repaid/')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['buyer_refunded'])
        self.assertEqual(self.fake.reversals, [])
        self.assertEqual(self.fake.refunds[0]['amount'], D('100.00'))


class SellerPayoutRetryTests(Base):
    def test_failed_seller_payout_is_sent_by_the_daily_job(self):
        order = self.approve(self.create_order('weekly'))
        first = order.installments.get(installment_number=1)
        self.assertTrue(first.transfer_id)
        # Simulate the first payout having failed (e.g. seller's account couldn't take transfers).
        first.transfer_id = ''
        first.save(update_fields=['transfer_id'])
        sent_before = len(self.fake.transfers)

        stats = self.run_job(timezone.now())

        self.assertEqual(stats['payouts_sent'], 1)
        first.refresh_from_db()
        self.assertTrue(first.transfer_id)
        retry = self.fake.transfers[sent_before]
        self.assertEqual(retry['amount'], first.seller_amount)
        self.assertEqual(retry['source_payment_id'], first.payment_id)
        # Nothing left to retry on the next run.
        self.assertEqual(self.run_job(timezone.now())['payouts_sent'], 0)

    def test_no_payout_retry_for_cancelled_orders(self):
        order = self.approve(self.create_order('weekly'))
        first = order.installments.get(installment_number=1)
        first.transfer_id = ''
        first.save(update_fields=['transfer_id'])
        Order.objects.filter(pk=order.pk).update(status='refunded')
        self.assertEqual(self.run_job(timezone.now())['payouts_sent'], 0)
