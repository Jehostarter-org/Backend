from decimal import Decimal
from django.core.management.base import BaseCommand
from memberships.models import MembershipPlan

# Default prices per currency
BASE_PRICES = {
    'USD': {'free': 0.0, 'silver': 10.0, 'gold': 25.0},
    'NGN': {'free': 0.0, 'silver': 15000.0, 'gold': 35000.0},
    'GBP': {'free': 0.0, 'silver': 8.0, 'gold': 20.0},
    'EUR': {'free': 0.0, 'silver': 9.0, 'gold': 22.0},
    'AUD': {'free': 0.0, 'silver': 15.0, 'gold': 35.0},
    'CAD': {'free': 0.0, 'silver': 14.0, 'gold': 32.0},
    'GHS': {'free': 0.0, 'silver': 120.0, 'gold': 300.0},
    'KES': {'free': 0.0, 'silver': 1300.0, 'gold': 3200.0},
    'ZAR': {'free': 0.0, 'silver': 180.0, 'gold': 450.0},
    'INR': {'free': 0.0, 'silver': 800.0, 'gold': 2000.0},
}

COUNTRY_MAP = {
    'US': 'USD', 'CA': 'CAD', 'GB': 'GBP', 'AU': 'AUD',
    'NG': 'NGN', 'GH': 'GHS', 'KE': 'KES', 'ZA': 'ZAR',
    'IN': 'INR', 'FR': 'EUR', 'ES': 'EUR', 'PT': 'EUR', 'CY': 'EUR',
}


class Command(BaseCommand):
    help = 'Seeds initial MembershipPlan records for all supported countries.'

    def handle(self, *args, **options):
        created_count = 0
        for country, currency in COUNTRY_MAP.items():
            price_map = BASE_PRICES.get(currency, BASE_PRICES['USD'])

            for plan_name, price in price_map.items():
                obj, created = MembershipPlan.objects.get_or_create(
                    plan=plan_name,
                    country_code=country,
                    defaults={
                        'price': Decimal(str(price)),
                        'currency': currency,
                        'duration_days': 30 if plan_name != 'free' else 365,
                        'can_create_shop': plan_name in ['silver', 'gold'],
                        'can_create_community': plan_name == 'gold',
                        'can_join_community': True,
                        'can_boost_products': plan_name == 'gold',
                        'can_request_home_inspection': plan_name == 'gold',
                        'can_use_airport_pickup': plan_name == 'gold',
                        'can_use_chaperon': plan_name == 'gold',
                        'max_shop_listings': 50 if plan_name == 'gold' else (10 if plan_name == 'silver' else 0),
                    }
                )
                if created:
                    created_count += 1

        self.stdout.write(self.style.SUCCESS(f'Successfully seeded {created_count} membership plans!'))
