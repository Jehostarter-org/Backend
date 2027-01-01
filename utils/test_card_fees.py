from decimal import Decimal as D

from django.test import SimpleTestCase

from utils.card_fees import card_fee_from_capture, split_after_card_fee


class CardFeeSplitTests(SimpleTestCase):
    def test_instalment_example(self):
        # A$75 weekly instalment, 2 % fee, Stripe took A$2.93
        self.assertEqual(split_after_card_fee('75.00', '2.93', '2'), (D('2.93'), D('1.44'), D('70.63')))

    def test_parts_always_add_up(self):
        for amount, fee, pct in [('57.00', '2.30', '20'), ('100.00', '3.80', '3.5'), ('0.99', '0.33', '20')]:
            card, platform, payout = split_after_card_fee(amount, fee, pct)
            self.assertEqual(card + platform + payout, D(amount))

    def test_fee_never_more_than_the_amount(self):
        self.assertEqual(split_after_card_fee('0.50', '0.80', '20'), (D('0.50'), D('0.00'), D('0.00')))

    def test_missing_fee_counts_as_zero(self):
        self.assertEqual(card_fee_from_capture({'status': 'success'}), D('0.00'))
        self.assertEqual(card_fee_from_capture({'provider_fee': None}), D('0.00'))
        self.assertEqual(card_fee_from_capture(None), D('0.00'))
        self.assertEqual(card_fee_from_capture({'provider_fee': '2.93'}), D('2.93'))
