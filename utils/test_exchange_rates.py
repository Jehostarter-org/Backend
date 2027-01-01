from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

URL = '/api/exchange-rates/'
OK = {'result': 'success', 'time_last_update_utc': 'Fri, 01 Jan 2027 00:02:31 +0000',
      'rates': {'AUD': 1, 'NGN': 901.98, 'GBP': 0.51}}


def fake_get(status=200, body=OK):
    res = mock.Mock(status_code=status)
    res.json.return_value = body
    res.raise_for_status = mock.Mock(side_effect=None if status == 200 else Exception('boom'))
    return res


class ExchangeRatesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    @mock.patch('utils.exchange_rates.requests.get', return_value=fake_get())
    def test_returns_requested_rates_and_caches_them(self, get):
        res = self.client.get(URL, {'base': 'aud', 'to': 'NGN'})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['rates'], {'NGN': 901.98})
        self.client.get(URL, {'base': 'AUD', 'to': 'GBP'})
        self.assertEqual(get.call_count, 1)

    def test_unsupported_base_is_refused_without_calling_out(self):
        with mock.patch('utils.exchange_rates.requests.get') as get:
            res = self.client.get(URL, {'base': 'XYZ'})
        self.assertEqual(res.status_code, 400)
        get.assert_not_called()

    @mock.patch('utils.exchange_rates.requests.get', return_value=fake_get(500))
    def test_rate_service_down_is_503_and_not_cached(self, get):
        self.assertEqual(self.client.get(URL, {'base': 'AUD'}).status_code, 503)
        self.assertEqual(self.client.get(URL, {'base': 'AUD'}).status_code, 503)
        self.assertEqual(get.call_count, 2)
