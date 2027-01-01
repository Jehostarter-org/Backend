"""
Stripe card fees are shared, not paid by Jehostarter alone (decided 2027-01-02).

When money is split between Jehostarter and another person (a chaperone or a
marketplace seller), Stripe's processing fee for the charge is taken off first and
what is left is split by the usual percentage. Example, a A$75 instalment on the
2 % weekly plan with a A$2.93 Stripe fee:

    75.00 - 2.93 = 72.07 to split
    Jehostarter 2 %  = 1.44
    seller           = 70.63

If the payment service couldn't read the fee (it reports None), the fee is treated
as 0 so the person is never under-paid because of a missing number.
"""
from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def card_fee_from_capture(capture_response) -> Decimal:
    """Stripe's fee from the payment service's capture response, or 0 if not reported."""
    if not isinstance(capture_response, dict):
        return Decimal("0.00")
    fee = capture_response.get("provider_fee")
    if fee in (None, ""):
        return Decimal("0.00")
    try:
        return max(_money(fee), Decimal("0.00"))
    except Exception:
        return Decimal("0.00")


def split_after_card_fee(amount, card_fee, percent):
    """
    Returns (card_fee, platform_fee, payout) for a charged amount.
    The card fee is capped at the amount, so nobody ends up owing money.
    """
    amount = _money(amount)
    card_fee = min(_money(card_fee), amount)
    to_split = amount - card_fee
    platform_fee = _money(to_split * Decimal(str(percent or 0)) / Decimal(100))
    return card_fee, platform_fee, to_split - platform_fee
