from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from shops.models import BoostRequest, Shop, ShopListing

User = get_user_model()


class BoostTests(TestCase):
    def setUp(self):
        self.seller = User.objects.create_user(username='seller', password='x', current_country='AU')
        self.buyer = User.objects.create_user(username='buyer', password='x', current_country='AU')
        self.shop = Shop.objects.create(owner=self.seller, name='Shop', country_code='AU', is_active=True,
                                        currency='AUD')
        now = timezone.now()
        mk = lambda title, price, **kw: ShopListing.objects.create(shop=self.shop, title=title, price=D(price), **kw)
        self.cheap = mk('Cheap lamp', '10.00')
        self.pricey = mk('Pricey sofa', '900.00')
        self.boosted = mk('Boosted desk', '500.00', is_boosted=True, boost_expires_at=now + timedelta(days=3))
        # Flag still set but the boost ran out (hourly job hasn't switched it off yet).
        self.lapsed = mk('Lapsed chair', '5.00', is_boosted=True, boost_expires_at=now - timedelta(hours=1))
        self.client = APIClient()

    def titles(self, user, **params):
        self.client.force_authenticate(user)
        res = self.client.get('/api/shops/listings/', {'country': 'AU', **params})
        self.assertEqual(res.status_code, 200, res.data)
        rows = res.data['results'] if isinstance(res.data, dict) else res.data
        return [r['title'] for r in rows], rows

    def test_boosted_first_in_every_sort(self):
        for ordering in ('price', '-price', 'created_at', '-created_at', None):
            params = {'ordering': ordering} if ordering else {}
            titles, _ = self.titles(self.buyer, **params)
            self.assertEqual(titles[0], 'Boosted desk', ordering)
        titles, _ = self.titles(self.buyer, ordering='price')
        self.assertEqual(titles[1:], ['Lapsed chair', 'Cheap lamp', 'Pricey sofa'])

    def test_boosted_first_with_search_filter(self):
        titles, _ = self.titles(self.buyer, search='s', ordering='price')
        self.assertEqual(titles[0], 'Boosted desk')

    def test_buyers_never_see_the_boost(self):
        _, rows = self.titles(self.buyer)
        self.assertTrue(all(r['is_boosted'] is False and r['boost_expires_at'] is None for r in rows))
        res = self.client.get(f'/api/shops/listings/{self.boosted.id}/')
        self.assertFalse(res.data['is_boosted'])

    def test_seller_sees_their_boost(self):
        _, rows = self.titles(self.seller)
        desk = next(r for r in rows if r['title'] == 'Boosted desk')
        self.assertTrue(desk['is_boosted'])
        self.assertIsNotNone(desk['boost_expires_at'])

    def test_prices_and_status_for_the_seller_only(self):
        self.client.force_authenticate(self.seller)
        res = self.client.get(f'/api/shops/listings/{self.boosted.id}/boost/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['currency'], 'AUD')
        self.assertEqual([o['days'] for o in res.data['options']], [7, 14, 30])
        self.assertEqual(res.data['options'][0]['amount'], '7.50')
        self.assertTrue(res.data['is_boosted'])
        self.client.force_authenticate(self.buyer)
        self.assertEqual(self.client.get(f'/api/shops/listings/{self.boosted.id}/boost/').status_code, 404)

    def test_boosting_again_adds_the_days(self):
        from memberships.internal_views import InternalPaymentCallbackView  # noqa: F401 (import check)
        before = self.boosted.boost_expires_at
        boost = BoostRequest.objects.create(listing=self.boosted, user=self.seller, duration_days=7,
                                            approved=False, payment_reference='pay_x')
        view = InternalPaymentCallbackView()
        view._process_event('payment.paid', 'pay_x', self.seller.id, 'boost', str(boost.id),
                            D('7.50'), 'AUD', 'stripe', 'pi_x')
        self.boosted.refresh_from_db()
        self.assertEqual(self.boosted.boost_expires_at, before + timedelta(days=7))
