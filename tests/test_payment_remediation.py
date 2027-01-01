"""Regression tests for Phase 1 & Phase 2 backend payment remediations."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from memberships.payment_views import InitializePaymentView, VerifyPaymentStatusView
from memberships.views import UpgradeMembershipView
from services.serializers import ServiceRequestSerializer
from services.views import (
    ClaimServiceView,
    ServiceRequestPaymentHoldView,
    UpdateTripStatusView,
)
from shops.views import BoostListingView, _charge_installment


def test_verify_payment_rejects_other_users_payment():
    """Bug 2: VerifyPaymentStatusView must return 403 if payment belongs to another user."""
    factory = APIRequestFactory()
    user = MagicMock(id="01USER_B_000000000000000000", is_authenticated=True)
    user.memberships.filter.return_value.first.return_value = None
    user.memberships.active.return_value.filter.return_value.first.return_value = None

    with patch("memberships.payment_views.PaymentServiceClient") as mock_cls:
        mock_cls.return_value.get_payment.return_value = {
            "id": "01PAY_A",
            "user_id": "01USER_A_000000000000000000",
            "resource_type": "membership",
            "resource_id": "gold",
            "status": "paid",
        }
        req = factory.get("/api/payments/verify/cs_test_1/")
        force_authenticate(req, user=user)
        res = VerifyPaymentStatusView.as_view()(req, reference="cs_test_1")
        assert res.status_code == status.HTTP_403_FORBIDDEN


def test_initialize_payment_rejects_invalid_plan():
    """Phase B1: InitializePaymentView must reject arbitrary plan names."""
    factory = APIRequestFactory()
    user = MagicMock(id="01USER_A_000000000000000000", current_country="US", is_authenticated=True)
    req = factory.post("/api/payments/initialize/", {"plan": "free_vip"}, format="json")
    force_authenticate(req, user=user)
    res = InitializePaymentView.as_view()(req)
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_upgrade_membership_rejects_plan_mismatch():
    """Phase B1: UpgradeMembershipView must reject using a silver payment for gold."""
    factory = APIRequestFactory()
    user = MagicMock(id="01USER_A_000000000000000000", current_country="US", is_authenticated=True)
    user.memberships.filter.return_value.first.return_value = None
    user.memberships.active.return_value.filter.return_value.first.return_value = None
    plan_mock = MagicMock(plan="gold", price=Decimal("25.00"), currency="USD", duration_days=30)

    with patch("memberships.views.MembershipPlan.objects.filter") as mock_filter, \
         patch("utils.payment_client.PaymentServiceClient") as mock_cls:
        mock_filter.return_value.first.return_value = plan_mock
        mock_cls.return_value.get_payment.return_value = {
            "id": "01PAY_SILVER",
            "user_id": "01USER_A_000000000000000000",
            "resource_type": "membership",
            "resource_id": "silver",
            "status": "paid",
        }
        req = factory.post(
            "/api/plans/gold/upgrade/",
            {"plan": "gold", "payment_reference": "01PAY_SILVER"},
            format="json",
        )
        force_authenticate(req, user=user)
        res = UpgradeMembershipView.as_view()(req)
        assert res.status_code == status.HTTP_403_FORBIDDEN


def test_boost_listing_initiates_checkout_instead_of_free_approval():
    """Phase A1: BoostListingView must initiate payment and keep approved=False."""
    factory = APIRequestFactory()
    user = MagicMock(id="01SELLER_00000000000000000", email="seller@test.com", is_authenticated=True)
    listing = MagicMock(id="01LIST_1", shop=MagicMock(currency="USD", on_hold=False))
    boost = MagicMock(id="01BOOST_1", duration_days=7)

    with patch("shops.views.ShopListing.objects.select_related") as mock_qs, \
         patch("shops.views.BoostRequestSerializer") as mock_ser_cls, \
         patch("utils.payment_client.payment_client.create_payment") as mock_pay, \
         patch("utils.payment_client.payment_client.initiate_payment") as mock_init:
        mock_qs.return_value.get.return_value = listing
        mock_ser = mock_ser_cls.return_value
        mock_ser.validated_data = {"duration_days": 7}
        mock_ser.save.return_value = boost
        mock_pay.return_value = {"id": "01PAY_BOOST"}
        mock_init.return_value = {"checkout_url": "https://stripe.test/cs_1", "session_id": "cs_1"}

        req = factory.post("/api/shops/listings/01LIST_1/boost/", {"duration_days": 7}, format="json")
        force_authenticate(req, user=user)
        res = BoostListingView.as_view()(req, pk="01LIST_1")

        assert res.status_code == status.HTTP_200_OK
        assert res.data["checkout_url"] == "https://stripe.test/cs_1"
        assert mock_ser.save.call_args[1]["approved"] is False
        assert listing.is_boosted is not True


def test_service_request_serializer_marks_price_currency_status_read_only():
    """Phase A2: price, currency, status must be read-only on ServiceRequestSerializer."""
    ro = set(ServiceRequestSerializer.Meta.read_only_fields)
    assert {"price", "currency", "status"}.issubset(ro)


def test_service_hold_ignores_client_amount_and_uses_hold_client_secret():
    """Bug 4 + Phase A4: Hold uses sr.price and returns hold_resp['client_secret']."""
    factory = APIRequestFactory()
    user = MagicMock(id="01REQ_00000000000000000000", stripe_customer_id="cus_1", is_authenticated=True, is_staff=False,
                     current_country="AU", destination_country="", membership_plan="free")
    sr = MagicMock(
        id="01SR_1",
        requester=user,
        service_type="airport_pickup",
        country_code="AU",
        status="accepted",
        payment_status="unpaid",
        price=Decimal("85.00"),
        total_price=Decimal("85.00"),
        currency="USD",
    )

    with patch("services.views.transaction.atomic"), \
         patch("services.views.get_object_or_404", return_value=sr), \
         patch("utils.payment_client.payment_client.create_payment") as mock_pay, \
         patch("utils.payment_client.payment_client.create_hold") as mock_hold:
        mock_pay.return_value = {"id": "01PAY_SR"}
        mock_hold.return_value = {"hold_id": "pi_hold_1", "client_secret": "pi_sec_hold_1", "status": "success"}

        req = factory.post(
            "/api/services/01SR_1/authorize-hold/",
            {"amount": "0.01", "payment_method_id": "pm_1"},
            format="json",
        )
        force_authenticate(req, user=user)
        res = ServiceRequestPaymentHoldView.as_view()(req, pk="01SR_1")

        assert res.status_code == status.HTTP_200_OK
        assert mock_pay.call_args[1]["amount"] == Decimal("85.00")
        assert res.data["client_secret"] == "pi_sec_hold_1"


def test_claim_service_requires_approved_provider_profile():
    """Phase B2: ClaimServiceView must return 403 if user has no approved ServiceProviderProfile."""
    factory = APIRequestFactory()
    requester = MagicMock(id="01REQ_00000000000000000000")
    claimer = MagicMock(id="01USR_00000000000000000000", is_authenticated=True)
    sr = MagicMock(id="01SR_1", requester=requester, service_type="airport_pickup", status="pending")

    with patch("services.views.transaction.atomic"), \
         patch("services.views.ServiceRequest.objects.select_for_update") as mock_sr_qs, \
         patch("services.views.ServiceProviderProfile.objects.filter") as mock_prof_qs:
        mock_sr_qs.return_value.get.return_value = sr
        mock_prof_qs.return_value.exists.return_value = False

        req = factory.post("/api/services/01SR_1/claim/")
        force_authenticate(req, user=claimer)
        res = ClaimServiceView.as_view()(req, pk="01SR_1")
        assert res.status_code == status.HTTP_403_FORBIDDEN


def test_charge_installment_uses_installment_resource_and_saves_payment_id_early():
    """Phase A3: _charge_installment sends resource_type='installment', resource_id=installment.id."""
    order = MagicMock(
        id="01ORD_1",
        buyer_id="01BUYER_000000000000000000",
        currency="USD",
        transfer_group="order_01ORD_1",
        stripe_customer_id="cus_1",
        stripe_payment_method_id="pm_1",
        shop=MagicMock(id="01SHOP_1", stripe_account_id="acct_1"),
        fee_percent=Decimal("5.00"),
    )
    inst = MagicMock(id="01INST_1", installment_number=1, amount=Decimal("100.00"), payment_id="")

    with patch("utils.payment_client.payment_client.create_payment") as mock_pay, \
         patch("utils.payment_client.payment_client.create_hold"), \
         patch("utils.payment_client.payment_client.capture_payment"), \
         patch("utils.payment_client.payment_client.transfer_funds"):
        mock_pay.return_value = {"id": "01PAY_INST"}
        res = _charge_installment(order, inst)

        assert mock_pay.call_args[1]["resource_type"] == "installment"
        assert mock_pay.call_args[1]["resource_id"] == "01INST_1"
        assert inst.payment_id == "01PAY_INST"
        assert inst.status == "paid"
        assert res["seller_transferred"] is True



def test_distance_and_vehicle_updates_blocked_after_hold():
    """Phase 3: UpdateServiceRequestDistanceView and ConfirmVehicleView reject mutations after hold."""
    from services.views import ConfirmVehicleView, UpdateServiceRequestDistanceView

    factory = APIRequestFactory()
    user = MagicMock(id="01REQ_00000000000000000000", is_authenticated=True)
    sr = MagicMock(id="01SR_HELD", requester=user, status="accepted", payment_status="authorized")

    with patch("services.views.ServiceRequest.objects.get", return_value=sr):
        req1 = factory.patch("/api/services/01SR_HELD/distance/", {"pickup_address": "A", "arrival_address": "B"}, format="json")
        force_authenticate(req1, user=user)
        res1 = UpdateServiceRequestDistanceView.as_view()(req1, pk="01SR_HELD")
        assert res1.status_code == status.HTTP_400_BAD_REQUEST

        req2 = factory.patch("/api/services/01SR_HELD/confirm-vehicle/", {"vehicle_type": "premium"}, format="json")
        force_authenticate(req2, user=user)
        res2 = ConfirmVehicleView.as_view()(req2, pk="01SR_HELD")
        assert res2.status_code == status.HTTP_400_BAD_REQUEST


def test_cancel_service_request_returns_502_if_release_hold_fails():
    """Phase 3: CancelServiceRequestView must not mark cancelled if release_hold fails."""
    from services.views import CancelServiceRequestView

    factory = APIRequestFactory()
    user = MagicMock(id="01REQ_00000000000000000000", is_authenticated=True, is_staff=False)
    sr = MagicMock(
        id="01SR_CANCEL_FAIL",
        requester=user,
        status="accepted",
        payment_id="01PAY_1",
        payment_status="authorized",
    )

    with patch("services.views.transaction.atomic"), \
         patch("services.views.get_object_or_404", return_value=sr), \
         patch("utils.payment_client.payment_client.release_hold", side_effect=RuntimeError("Stripe down")):
        req = factory.post("/api/services/01SR_CANCEL_FAIL/cancel/", {}, format="json")
        force_authenticate(req, user=user)
        res = CancelServiceRequestView.as_view()(req, pk="01SR_CANCEL_FAIL")
        assert res.status_code == status.HTTP_502_BAD_GATEWAY
        assert sr.status == "accepted"
        sr.save.assert_not_called()


def test_internal_callback_idempotency_and_failed_event():
    """Phase 3: InternalPaymentCallbackView handles payment.failed and deduplicates payment.paid."""
    import json
    from memberships.internal_views import InternalPaymentCallbackView

    factory = APIRequestFactory()
    view = InternalPaymentCallbackView.as_view()

    # 1. Duplicate boost payment.paid is ignored
    boost_mock = MagicMock(id="01BOOST_DUP", approved=True, listing=MagicMock())
    payload_dup = {
        "event": "payment.paid",
        "payment_id": "01PAY_BOOST",
        "user_id": "01USER_1",
        "resource_type": "boost",
        "resource_id": "01BOOST_DUP",
        "amount": "5.00",
        "currency": "USD",
    }
    with patch("memberships.internal_views.verify_hmac", return_value=True), \
         patch("memberships.internal_views.hmac.compare_digest", return_value=True), \
         patch("memberships.internal_views.transaction.atomic"), \
         patch("memberships.internal_views.BoostRequest.objects.select_for_update") as mock_boost_qs:
        mock_boost_qs.return_value.filter.return_value.first.return_value = boost_mock
        req = factory.post(
            "/api/internal/payments/callback/",
            payload_dup,
            format="json",
            HTTP_X_SERVICE_TOKEN="tok",
            HTTP_X_SERVICE_SIGNATURE="t=1,v1=sig",
        )
        res = view(req)
        assert res.status_code == status.HTTP_200_OK
        assert json.loads(res.content)["duplicate"] is True
        boost_mock.save.assert_not_called()

    # 2. payment.failed updates ServiceRequest payment_status='failed'
    sr_mock = MagicMock(id="01SR_FAIL", payment_status="pending")
    payload_fail = {
        "event": "payment.failed",
        "payment_id": "01PAY_FAIL",
        "user_id": "01USER_1",
        "resource_type": "service_request",
        "resource_id": "01SR_FAIL",
        "amount": "50.00",
        "currency": "USD",
    }
    with patch("memberships.internal_views.verify_hmac", return_value=True), \
         patch("memberships.internal_views.hmac.compare_digest", return_value=True), \
         patch("memberships.internal_views.transaction.atomic"), \
         patch("memberships.internal_views.ServiceRequest.objects.select_for_update") as mock_sr_qs:
        mock_sr_qs.return_value.filter.return_value.first.return_value = sr_mock
        req = factory.post(
            "/api/internal/payments/callback/",
            payload_fail,
            format="json",
            HTTP_X_SERVICE_TOKEN="tok",
            HTTP_X_SERVICE_SIGNATURE="t=1,v1=sig",
        )
        res = view(req)
        assert res.status_code == status.HTTP_200_OK
        assert sr_mock.payment_status == "failed"
        sr_mock.save.assert_called_once()



def test_safe_frontend_redirect_url_blocks_lookalike_domains():
    """Phase 4: safe_frontend_redirect_url rejects prefix-spoofed domains."""
    from django.conf import settings
    from utils.payment_client import safe_frontend_redirect_url

    base = getattr(settings, "FRONTEND_URL", "http://localhost:3000").rstrip("/")
    assert safe_frontend_redirect_url(f"{base}.evil.com/phish", "/fallback") == f"{base}/fallback"
    assert safe_frontend_redirect_url("javascript:alert(1)", "/fallback") == f"{base}/fallback"
    assert safe_frontend_redirect_url(f"{base}/dashboard/payouts", "/fallback") == f"{base}/dashboard/payouts"


def test_payment_client_raises_on_non_json_200_response():
    """Phase 4: PaymentServiceClient raises PaymentClientError on invalid JSON 2xx responses."""
    import pytest
    from utils.payment_client import PaymentClientError, PaymentServiceClient

    client = PaymentServiceClient(base_url="http://testserver:8001", token="tok")
    bad_res = MagicMock(ok=True, status_code=200, text="<html>bad gateway</html>")
    bad_res.json.side_effect = ValueError("No JSON")

    with patch("requests.get", return_value=bad_res):
        with pytest.raises(PaymentClientError):
            client.get_payment("01PAY_1")


def test_internal_callback_rejects_invalid_token_and_hmac():
    """Phase 4: InternalPaymentCallbackView rejects invalid X-Service-Token (403) and HMAC (401)."""
    from memberships.internal_views import InternalPaymentCallbackView

    factory = APIRequestFactory()
    view = InternalPaymentCallbackView.as_view()

    req_bad_tok = factory.post(
        "/api/internal/payments/callback/",
        {"event": "payment.paid"},
        format="json",
        HTTP_X_SERVICE_TOKEN="wrong-token",
    )
    res1 = view(req_bad_tok)
    assert res1.status_code == status.HTTP_403_FORBIDDEN

    with patch("memberships.internal_views.hmac.compare_digest", return_value=True):
        req_bad_hmac = factory.post(
            "/api/internal/payments/callback/",
            {"event": "payment.paid"},
            format="json",
            HTTP_X_SERVICE_TOKEN="tok",
            HTTP_X_SERVICE_SIGNATURE="t=1,v1=bad",
        )
        res2 = view(req_bad_hmac)
        assert res2.status_code == status.HTTP_401_UNAUTHORIZED
