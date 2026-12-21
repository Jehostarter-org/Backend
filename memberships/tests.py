from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .internal_views import InternalPaymentCallbackView
from .models import MembershipPlan, UserMembership
from .services import activate_membership, check_can_buy, MembershipPurchaseBlocked

User = get_user_model()


def make_membership(user, days_left, plan="gold", ref=None, is_active=True):
    return UserMembership.objects.create(
        user=user,
        plan=plan,
        country_code="AU",
        expires_at=timezone.now() + timedelta(days=days_left),
        is_active=is_active,
        payment_reference=ref or f"pay_{plan}_{days_left}_{timezone.now().timestamp()}",
        amount_paid=Decimal("25.00"),
    )


class MembershipTestBase(TestCase):
    def setUp(self):
        MembershipPlan.objects.create(
            plan="gold", country_code="AU", price=Decimal("25.00"), currency="AUD", duration_days=30
        )
        self.user = User.objects.create_user(
            username="mover", password="pass", current_country="NG", destination_country="AU",
            migration_status="planning",
        )


class ActiveMembershipTests(MembershipTestBase):
    def test_expired_membership_is_not_active_before_the_daily_job_runs(self):
        make_membership(self.user, days_left=-1)
        self.assertIsNone(self.user.active_membership)
        self.assertEqual(self.user.membership_plan, "free")

    def test_current_membership_is_active(self):
        make_membership(self.user, days_left=10)
        self.assertEqual(self.user.membership_plan, "gold")

    def test_my_membership_returns_null_after_expiry(self):
        make_membership(self.user, days_left=-1)
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.get("/api/memberships/my/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data)

    def test_my_membership_reports_days_remaining_and_renewal(self):
        make_membership(self.user, days_left=5)
        client = APIClient()
        client.force_authenticate(self.user)
        data = client.get("/api/memberships/my/").json()
        self.assertEqual(data["plan"], "gold")
        self.assertIn(data["days_remaining"], (4, 5))
        self.assertTrue(data["can_renew"])


class ActivateMembershipTests(MembershipTestBase):
    def test_first_purchase_runs_for_the_plan_length(self):
        membership, created = activate_membership(self.user, "gold", "pay_1", amount="25.00")
        self.assertTrue(created)
        self.assertAlmostEqual(
            (membership.expires_at - timezone.now()).total_seconds(), 30 * 86400, delta=60
        )
        self.assertIsNone(membership.renewed_from)

    def test_same_payment_twice_creates_one_membership(self):
        first, created_first = activate_membership(self.user, "gold", "pay_1")
        second, created_second = activate_membership(self.user, "gold", "pay_1")
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(UserMembership.objects.count(), 1)

    def test_early_renewal_keeps_the_days_left(self):
        current = make_membership(self.user, days_left=5)
        renewed, _ = activate_membership(self.user, "gold", "pay_renew")
        self.assertEqual(renewed.expires_at, current.expires_at + timedelta(days=30))
        self.assertEqual(renewed.renewed_from, current)
        current.refresh_from_db()
        self.assertFalse(current.is_active)
        self.assertEqual(self.user.active_membership, renewed)

    def test_purchase_after_expiry_starts_now(self):
        make_membership(self.user, days_left=-3)
        membership, _ = activate_membership(self.user, "gold", "pay_again")
        self.assertAlmostEqual(
            (membership.expires_at - timezone.now()).total_seconds(), 30 * 86400, delta=60
        )
        self.assertIsNone(membership.renewed_from)

    def test_unknown_plan_falls_back_to_30_days(self):
        MembershipPlan.objects.all().delete()
        membership, _ = activate_membership(self.user, "gold", "pay_1", amount="25.00")
        self.assertAlmostEqual(
            (membership.expires_at - timezone.now()).total_seconds(), 30 * 86400, delta=60
        )


class PurchaseRuleTests(MembershipTestBase):
    def test_regular_user_can_buy_gold(self):
        check_can_buy(self.user, "gold")  # does not raise

    def test_gold_with_more_than_7_days_left_cannot_buy_again(self):
        make_membership(self.user, days_left=20)
        with self.assertRaises(MembershipPurchaseBlocked) as ctx:
            check_can_buy(self.user, "gold")
        self.assertEqual(ctx.exception.code, "already_gold")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_gold_in_last_7_days_can_renew(self):
        make_membership(self.user, days_left=5)
        check_can_buy(self.user, "gold")  # does not raise

    @override_settings(GOLD_RENEWAL_WINDOW_DAYS=3)
    def test_renewal_window_comes_from_settings(self):
        make_membership(self.user, days_left=5)
        with self.assertRaises(MembershipPurchaseBlocked):
            check_can_buy(self.user, "gold")

    def test_arrived_user_cannot_buy_gold(self):
        self.user.migration_status = "arrived"
        self.user.save()
        with self.assertRaises(MembershipPurchaseBlocked) as ctx:
            check_can_buy(self.user, "gold")
        self.assertEqual(ctx.exception.code, "gold_not_available_after_arrival")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_user_in_destination_country_cannot_buy_gold(self):
        self.user.current_country = "AU"
        self.user.save()
        with self.assertRaises(MembershipPurchaseBlocked):
            check_can_buy(self.user, "gold")

    def test_arrived_gold_member_cannot_renew(self):
        make_membership(self.user, days_left=5)
        self.user.migration_status = "settled"
        self.user.save()
        with self.assertRaises(MembershipPurchaseBlocked) as ctx:
            check_can_buy(self.user, "gold")
        self.assertEqual(ctx.exception.code, "gold_not_available_after_arrival")

    def test_initialize_refuses_second_gold_without_contacting_payments(self):
        make_membership(self.user, days_left=20)
        client = APIClient()
        client.force_authenticate(self.user)
        with mock.patch("memberships.payment_views.PaymentServiceClient") as payment_client:
            response = client.post("/api/payments/initialize", {"plan": "gold"}, format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "already_gold")
        payment_client.assert_not_called()

    def test_initialize_refuses_gold_after_arrival(self):
        self.user.migration_status = "arrived"
        self.user.save()
        client = APIClient()
        client.force_authenticate(self.user)
        with mock.patch("memberships.payment_views.PaymentServiceClient") as payment_client:
            response = client.post("/api/payments/initialize", {"plan": "gold"}, format="json")
        self.assertEqual(response.status_code, 403)
        payment_client.assert_not_called()

    def test_availability_endpoint(self):
        client = APIClient()
        client.force_authenticate(self.user)
        self.assertEqual(
            client.get("/api/memberships/gold/availability/").json(),
            {"available": True, "reason": None},
        )
        make_membership(self.user, days_left=20)
        data = client.get("/api/memberships/gold/availability/").json()
        self.assertFalse(data["available"])
        self.assertEqual(data["reason"], "already_gold")


class PaymentCallbackTests(MembershipTestBase):
    def callback(self, event, payment_id, amount="25.00"):
        return InternalPaymentCallbackView()._process_event(
            event, payment_id, self.user.pk, "membership", "gold", amount, "AUD", "stripe", "tx_1"
        )

    def test_paid_callback_twice_creates_one_membership(self):
        self.callback("payment.paid", "pay_1")
        self.callback("payment.paid", "pay_1")
        self.assertEqual(UserMembership.objects.filter(payment_reference="pay_1").count(), 1)
        self.assertEqual(self.user.membership_plan, "gold")

    def test_paid_callback_renews_early(self):
        current = make_membership(self.user, days_left=5)
        self.callback("payment.paid", "pay_renew")
        renewed = self.user.active_membership
        self.assertEqual(renewed.expires_at, current.expires_at + timedelta(days=30))

    def test_full_refund_of_renewal_restores_the_earlier_period(self):
        current = make_membership(self.user, days_left=5)
        self.callback("payment.paid", "pay_renew")
        self.callback("payment.refunded", "pay_renew", amount="25.00")
        current.refresh_from_db()
        self.assertTrue(current.is_active)
        self.assertEqual(self.user.active_membership, current)

    def test_full_refund_of_first_purchase_ends_gold(self):
        self.callback("payment.paid", "pay_1")
        self.callback("payment.refunded", "pay_1", amount="25.00")
        self.assertEqual(self.user.membership_plan, "free")

    def test_partial_refund_keeps_gold(self):
        self.callback("payment.paid", "pay_1")
        self.callback("payment.refunded", "pay_1", amount="5.00")
        self.assertEqual(self.user.membership_plan, "gold")


class ExpireMembershipsCommandTests(MembershipTestBase):
    def test_switches_off_only_expired_memberships(self):
        expired = make_membership(self.user, days_left=-1)
        other = User.objects.create_user(username="other", password="pass")
        current = make_membership(other, days_left=10)
        out = StringIO()
        call_command("expire_memberships", stdout=out)
        expired.refresh_from_db()
        current.refresh_from_db()
        self.assertFalse(expired.is_active)
        self.assertTrue(current.is_active)
        self.assertIn("Expired 1 membership", out.getvalue())
