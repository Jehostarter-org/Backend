"""
Chaperone pricing.

Customers pay for time and distance, the same for all chaperone services:

    charge = billed hours x hourly rate + km x per-km rate

Jehostarter keeps the country's commission (20% in Australia) of the charge;
tips go 100% to the chaperone. Rates live in ChaperoneRate, one row per
country, and are copied onto each booking so later rate changes don't affect
it.

Flow:
  1. Booking: the customer gives expected hours (or a full day). The server
     sets the price to the hold amount: (expected hours + buffer) x rate plus
     a petrol allowance. That amount is held on the card.
  2. The chaperone starts and finishes the service. Time is rounded up to the
     next 15 minutes, at least the minimum booking, at most a full day for
     full-day bookings. The chaperone enters the km for the whole trip.
  3. The final charge is capped at the hold; only that is captured.
"""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING

from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import ChaperoneRate

CENT = Decimal('0.01')
BILLING_STEP_MINUTES = 15
MAX_EXPECTED_HOURS = Decimal('12')


class ChaperonePricingError(APIException):
    status_code = 400
    default_code = 'chaperone_pricing_error'

    def __init__(self, detail, code):
        super().__init__({'detail': detail, 'code': code}, code)


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def get_rate(country_code) -> ChaperoneRate:
    rate = ChaperoneRate.objects.filter(
        country_code=(country_code or '').upper(), is_active=True
    ).first()
    if rate is None:
        raise ChaperonePricingError(
            'Chaperone services are not available in this country yet.',
            'chaperone_unavailable',
        )
    return rate


def parse_hours(value) -> Decimal:
    try:
        hours = Decimal(str(value))
    except Exception:
        raise ChaperonePricingError('Expected hours must be a number.', 'invalid_hours')
    if hours <= 0 or hours > MAX_EXPECTED_HOURS:
        raise ChaperonePricingError(
            f'Expected hours must be between 0 and {MAX_EXPECTED_HOURS}.', 'invalid_hours'
        )
    # Bookable in quarter hours.
    if (hours * 4) != (hours * 4).to_integral_value():
        raise ChaperonePricingError('Expected hours must be in steps of 15 minutes.', 'invalid_hours')
    return hours


@dataclass
class Quote:
    country_code: str
    currency: str
    hourly_rate: Decimal
    per_km_rate: Decimal
    commission_percent: Decimal
    hours: Decimal            # hours the estimate is for
    is_full_day: bool
    estimate: Decimal         # hours x rate, before petrol
    hold_hours: Decimal
    hold_travel_km: Decimal
    hold_amount: Decimal      # what gets held on the card

    def as_dict(self):
        return {
            'country_code': self.country_code,
            'currency': self.currency,
            'hourly_rate': str(self.hourly_rate),
            'per_km_rate': str(self.per_km_rate),
            'commission_percent': str(self.commission_percent),
            'hours': str(self.hours),
            'is_full_day': self.is_full_day,
            'estimate': str(self.estimate),
            'hold_hours': str(self.hold_hours),
            'hold_travel_km': str(self.hold_travel_km),
            'hold_amount': str(self.hold_amount),
        }


def quote(rate: ChaperoneRate, expected_hours=None, is_full_day=False) -> Quote:
    if is_full_day:
        hours = rate.full_day_hours
        hold_hours = rate.full_day_hours           # a full day is capped at full_day_hours
    else:
        if expected_hours in (None, ''):
            raise ChaperonePricingError('Expected hours are required.', 'invalid_hours')
        hours = max(parse_hours(expected_hours), rate.min_hours)
        if hours >= rate.full_day_hours:
            raise ChaperonePricingError(
                f'For {rate.full_day_hours} hours or more, book a full day.', 'book_full_day'
            )
        hold_hours = hours + rate.hold_buffer_hours
    estimate = money(hours * rate.hourly_rate)
    hold_amount = money(hold_hours * rate.hourly_rate + rate.hold_travel_km * rate.per_km_rate)
    return Quote(
        country_code=rate.country_code, currency=rate.currency,
        hourly_rate=rate.hourly_rate, per_km_rate=rate.per_km_rate,
        commission_percent=rate.commission_percent,
        hours=hours, is_full_day=bool(is_full_day), estimate=estimate,
        hold_hours=hold_hours, hold_travel_km=rate.hold_travel_km, hold_amount=hold_amount,
    )


def validate_booking(rate: ChaperoneRate, help_types, is_full_day, scheduled_at):
    if not is_full_day and len(help_types or []) > rate.max_services_per_booking:
        raise ChaperonePricingError(
            f'A standard booking covers up to {rate.max_services_per_booking} services. '
            'Book a full day for more.',
            'too_many_services',
        )
    if scheduled_at is None:
        raise ChaperonePricingError('Choose a date and time for the booking.', 'scheduled_at_required')
    now = timezone.now()
    if scheduled_at < now - timedelta(minutes=5):
        raise ChaperonePricingError('The booking time is in the past.', 'scheduled_in_past')
    if scheduled_at > now + timedelta(days=rate.max_advance_days):
        raise ChaperonePricingError(
            f'Bookings can be made at most {rate.max_advance_days} days ahead.', 'scheduled_too_far'
        )


def apply_quote(details, q: Quote, rate: ChaperoneRate):
    """Copy the booking's rates and hold amount onto a ChaperoneService."""
    details.expected_hours = q.hours
    details.is_full_day = q.is_full_day
    details.hourly_rate = q.hourly_rate
    details.per_km_rate = q.per_km_rate
    details.commission_percent = q.commission_percent
    details.min_hours = rate.min_hours
    details.full_day_hours = rate.full_day_hours
    details.hold_amount = q.hold_amount


@dataclass
class FinalCharge:
    billed_minutes: int
    hours_amount: Decimal
    km_amount: Decimal
    total: Decimal            # what the customer is charged (capped at the hold)
    capped: bool
    platform_fee: Decimal     # estimate before Stripe's card fee; the real split is done at capture
    provider_payout: Decimal
    commission_percent: Decimal = Decimal("0")


def billed_minutes(details, started_at, finished_at) -> int:
    worked = max((finished_at - started_at).total_seconds() / 60, 0)
    steps = (Decimal(str(worked)) / BILLING_STEP_MINUTES).to_integral_value(rounding=ROUND_CEILING)
    minutes = int(steps) * BILLING_STEP_MINUTES
    minutes = max(minutes, int((details.min_hours or 0) * 60))
    if details.is_full_day and details.full_day_hours:
        minutes = min(minutes, int(details.full_day_hours * 60))
    return minutes


def final_charge(details, finished_at, km_driven) -> FinalCharge:
    minutes = billed_minutes(details, details.started_at, finished_at)
    hours_amount = money(Decimal(minutes) / 60 * details.hourly_rate)
    km_amount = money(Decimal(str(km_driven)) * (details.per_km_rate or 0))
    total = hours_amount + km_amount
    cap = details.hold_amount
    capped = cap is not None and total > cap
    if capped:
        total = cap
    fee = money(total * (details.commission_percent or 0) / 100)
    return FinalCharge(
        billed_minutes=minutes, hours_amount=hours_amount, km_amount=km_amount,
        total=total, capped=capped, platform_fee=fee, provider_payout=total - fee,
        commission_percent=Decimal(str(details.commission_percent or 0)),
    )


def parse_km(value) -> Decimal:
    if value in (None, ''):
        raise ChaperonePricingError('Enter the km driven for the whole trip (0 if none).', 'km_required')
    try:
        km = Decimal(str(value))
    except Exception:
        raise ChaperonePricingError('Km driven must be a number.', 'invalid_km')
    if km < 0 or km > 2000:
        raise ChaperonePricingError('Km driven must be between 0 and 2000.', 'invalid_km')
    return km.quantize(CENT, rounding=ROUND_HALF_UP)
