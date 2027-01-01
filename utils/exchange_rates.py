"""Live exchange rates, only for showing users a rough estimate in their own currency.

Payments are always charged in the listing's or service's own currency; the buyer's bank
does the real conversion at its own rate. These numbers are never used to charge anyone.
"""
import logging

import requests
from django.conf import settings
from django.core.cache import cache
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

RATES_URL = getattr(settings, 'EXCHANGE_RATES_URL', 'https://open.er-api.com/v6/latest/{base}')
CACHE_SECONDS = 12 * 60 * 60
# Charge currencies the app uses; anything else is refused so the cache can't be flooded.
BASES = {'AUD', 'NGN', 'USD', 'GBP', 'EUR', 'CAD', 'NZD', 'GHS', 'KES', 'ZAR', 'INR'}


def get_rates(base):
    """Rates for 1 unit of `base`, or None when the rate service can't be reached."""
    key = f'exchange_rates:{base}'
    data = cache.get(key)
    if data:
        return data
    try:
        res = requests.get(RATES_URL.format(base=base), timeout=5)
        res.raise_for_status()
        body = res.json()
        if body.get('result') != 'success' or not isinstance(body.get('rates'), dict):
            raise ValueError(body.get('error-type') or 'unexpected response')
        data = {'base': base, 'rates': body['rates'], 'updated_at': body.get('time_last_update_utc', '')}
    except Exception as exc:  # the estimate is optional; never break a payment page over it
        logger.warning('Exchange rates unavailable for %s: %s', base, exc)
        return None
    cache.set(key, data, CACHE_SECONDS)
    return data


class ExchangeRatesView(APIView):
    """GET /api/exchange-rates/?base=AUD&to=NGN — estimate-only rates, cached for 12 hours."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        base = (request.query_params.get('base') or '').upper()
        if base not in BASES:
            return Response({'detail': 'Unsupported currency.'}, status=400)
        data = get_rates(base)
        if not data:
            return Response({'detail': 'Rates are unavailable right now.'}, status=503)
        wanted = [c.strip().upper() for c in (request.query_params.get('to') or '').split(',') if c.strip()]
        rates = {c: data['rates'][c] for c in wanted if c in data['rates']} if wanted else data['rates']
        return Response({'base': base, 'rates': rates, 'updated_at': data['updated_at']})
