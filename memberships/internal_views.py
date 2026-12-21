import hmac
import hashlib
import json
import logging
import time
from decimal import Decimal
from datetime import timedelta
from typing import Optional

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import OperationalError, connection, transaction
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.views import APIView

from .models import MembershipPlan, UserMembership
from shops.models import BoostRequest, ShopListing, Order, InstallmentSchedule
from services.models import ServiceRequest

logger = logging.getLogger("backend.internal_payments")


def verify_hmac(
    payload_bytes: bytes,
    signature_header: str,
    secret: str,
    tolerance: int = 300,
) -> bool:
    """
    Verify an inbound HMAC-SHA256 signature with replay-attack protection.
    Header format: t={timestamp},v1={hex_digest}
    Payload is computed as: {timestamp}.{payload_bytes}
    """
    if not signature_header or not secret:
        return False

    parts = dict(item.split("=", 1) for item in signature_header.split(",") if "=" in item)
    timestamp_str = parts.get("t")
    expected_v1 = parts.get("v1")

    if not timestamp_str or not expected_v1:
        return False

    try:
        timestamp = int(timestamp_str)
    except ValueError:
        return False

    current_time = int(time.time())
    if abs(current_time - timestamp) > tolerance:
        logger.warning(
            f"HMAC timestamp rejected: clock drift ({abs(current_time - timestamp)}s) exceeds tolerance ({tolerance}s)"
        )
        return False

    signed_payload = f"{timestamp_str}.".encode("utf-8") + payload_bytes
    computed_sig = hmac.new(
        key=secret.encode("utf-8"),
        msg=signed_payload,
        digestmod=hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(computed_sig, expected_v1)


def _covers_full_amount(refund_amount, paid_amount):
    """True when a refund covers the whole amount that was paid (within one cent).

    If either amount is unknown we keep the previous behaviour and treat it as a full refund.
    Each callback carries the amount of that single refund, so several partial refunds that
    add up to the full amount are not combined here."""
    if refund_amount is None or paid_amount is None:
        return True
    try:
        return Decimal(str(refund_amount)) >= Decimal(str(paid_amount)) - Decimal("0.01")
    except Exception:
        return True


class InternalPaymentCallbackView(APIView):
    """
    Private endpoint called exclusively by the Payment Microservice
    upon receiving verified payment events (e.g. Stripe webhook confirmation, checkout completion).
    Protected by shared secret token and HMAC-SHA256 cryptographic signature.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []  # Bypass standard Django user session / JWT auth

    def post(self, request, *args, **kwargs):
        # 1. Verify service token
        service_token = request.headers.get("X-Service-Token")
        expected_secret = (
            getattr(settings, "PAYMENT_SERVICE_TOKEN", None)
            or getattr(settings, "INTERNAL_SERVICE_SECRET", "")
        )

        if not service_token or not hmac.compare_digest(service_token, expected_secret):
            logger.warning("Rejected callback: Invalid or missing X-Service-Token")
            return JsonResponse({"detail": "Invalid or missing service token."}, status=403)

        # 2. Verify HMAC cryptographic signature
        signature_header = request.headers.get("X-Service-Signature")
        raw_body = request.body

        if not verify_hmac(raw_body, signature_header, expected_secret):
            logger.warning("Rejected callback: Invalid or expired HMAC signature")
            return JsonResponse({"detail": "Invalid or expired signature header."}, status=401)

        # 3. Parse and process payload
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as e:
            logger.error(f"Malformed JSON in payment callback: {e}")
            return JsonResponse({"detail": "Malformed JSON payload."}, status=400)

        event = payload.get("event")
        payment_id = payload.get("payment_id")
        user_id = payload.get("user_id")
        resource_type = payload.get("resource_type")
        resource_id = payload.get("resource_id")
        amount = payload.get("amount")
        currency = payload.get("currency")
        provider = payload.get("provider", "stripe")
        provider_tx_id = payload.get("provider_transaction_id", "")

        logger.info(
            f"Processing payment callback: event={event}, payment_id={payment_id}, "
            f"user_id={user_id}, resource={resource_type}:{resource_id}"
        )

        # 4. Handle events.
        # The payment service calls us while the originating request (order payment,
        # instalment approval, service hold...) may still hold row locks. Waiting for
        # those locks would stall both services until their timeouts, so give up after
        # 2s and answer 503: the payment service keeps the event in its retry queue and
        # re-delivers it once the originating request has committed.
        try:
            with transaction.atomic():
                if connection.vendor == "postgresql":
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '2000ms'")
                return self._process_event(
                    event, payment_id, user_id, resource_type, resource_id,
                    amount, currency, provider, provider_tx_id,
                )
        except OperationalError as exc:
            logger.warning(
                f"Callback {event} for {resource_type}:{resource_id} ({payment_id}) "
                f"could not get its row lock, asking for a retry: {exc}"
            )
            return JsonResponse({"detail": "Resource busy, retry later."}, status=503)

    def _process_event(self, event, payment_id, user_id, resource_type, resource_id,
                       amount, currency, provider, provider_tx_id):
        User = get_user_model()

        if event == "payment.authorized":
            with transaction.atomic():
                if resource_type == "service_request":
                    sr = (
                        ServiceRequest.objects.select_for_update().filter(id=resource_id).first()
                        or ServiceRequest.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if sr and sr.payment_status not in ("captured", "refunded", "released"):
                        sr.payment_status = 'authorized'
                        sr.payment_id = payment_id
                        sr.save()
                        logger.info(f"ServiceRequest {sr.id} payment hold authorized ({payment_id})")
                elif resource_type in ("order", "installment"):
                    inst = (
                        InstallmentSchedule.objects.select_for_update().filter(id=resource_id).first()
                        or InstallmentSchedule.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if inst and inst.status not in ("paid", "refunded"):
                        inst.status = 'authorized'
                        inst.payment_id = payment_id
                        inst.save()
                        logger.info(f"InstallmentSchedule {inst.id} payment hold authorized ({payment_id})")

        elif event in ("payment.paid", "payment.captured"):
            with transaction.atomic():
                if resource_type == "membership":
                    try:
                        user = User.objects.select_for_update().get(id=user_id)
                    except User.DoesNotExist:
                        logger.error(f"Callback user_id {user_id} not found in database")
                        return JsonResponse({"detail": "User not found."}, status=404)

                    if UserMembership.objects.filter(payment_reference=payment_id).exists():
                        logger.info(f"Ignoring duplicate membership callback for payment {payment_id}")
                        return JsonResponse({"status": "success", "event": event, "payment_id": payment_id, "duplicate": True})

                    plan_name = resource_id  # e.g. "gold" or "silver"
                    country = user.current_country or "AU"
                    plan = MembershipPlan.objects.filter(plan=plan_name, country_code=country).first()
                    if not plan:
                        plan = MembershipPlan.objects.filter(plan=plan_name).first()
                    duration = plan.duration_days if plan else 30

                    # Deactivate previous active memberships
                    user.memberships.filter(is_active=True).update(is_active=False)

                    # Create new active membership
                    UserMembership.objects.create(
                        user=user,
                        plan=plan_name,
                        country_code=country,
                        started_at=timezone.now(),
                        expires_at=timezone.now() + timedelta(days=duration),
                        is_active=True,
                        payment_reference=payment_id,
                        payment_gateway=provider,
                        amount_paid=Decimal(str(amount)) if amount is not None else None,
                        currency_paid=currency or "USD",
                    )
                    logger.info(f"Activated {plan_name} membership for user {user.id}")

                elif resource_type == "boost":
                    boost = BoostRequest.objects.select_for_update().filter(id=resource_id).first()
                    if not boost:
                        boost = BoostRequest.objects.select_for_update().filter(payment_reference=payment_id).first()

                    if boost:
                        if boost.approved:
                            logger.info(f"Ignoring duplicate boost callback for boost {boost.id} ({payment_id})")
                            return JsonResponse({"status": "success", "event": event, "payment_id": payment_id, "duplicate": True})

                        boost.approved = True
                        boost.approved_at = timezone.now()
                        if amount is not None:
                            boost.amount_paid = Decimal(str(amount))
                        boost.save()

                        listing = boost.listing
                        listing.is_boosted = True
                        listing.boost_expires_at = timezone.now() + timedelta(days=boost.duration_days)
                        listing.save()
                        logger.info(f"Approved boost {boost.id} for listing {listing.id}")
                    else:
                        logger.warning(f"Boost request {resource_id} not found for payment {payment_id}")

                elif resource_type == "service_request":
                    sr = (
                        ServiceRequest.objects.select_for_update().filter(id=resource_id).first()
                        or ServiceRequest.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if sr:
                        if sr.payment_status == 'captured':
                            logger.info(f"Ignoring duplicate service_request callback for {sr.id} ({payment_id})")
                            return JsonResponse({"status": "success", "event": event, "payment_id": payment_id, "duplicate": True})
                        sr.payment_status = 'captured'
                        sr.save()
                        logger.info(f"ServiceRequest {sr.id} payment captured for {amount} {currency}")

                elif resource_type in ("order", "installment"):
                    inst = (
                        InstallmentSchedule.objects.select_for_update().filter(id=resource_id).first()
                        or InstallmentSchedule.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if inst:
                        if inst.status == 'paid':
                            logger.info(f"Ignoring duplicate installment callback for {inst.id} ({payment_id})")
                            return JsonResponse({"status": "success", "event": event, "payment_id": payment_id, "duplicate": True})
                        inst.status = 'paid'
                        inst.paid_at = timezone.now()
                        inst.save()
                        order = Order.objects.select_for_update().get(pk=inst.order_id)
                        if order.status == 'approved':
                            order.status = 'in_fulfillment'
                            order.save()
                        logger.info(f"InstallmentSchedule {inst.id} marked as paid ({payment_id})")

        elif event in ("payment.released", "payment.canceled"):
            with transaction.atomic():
                if resource_type == "service_request":
                    sr = (
                        ServiceRequest.objects.select_for_update().filter(id=resource_id).first()
                        or ServiceRequest.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if sr and sr.payment_status not in ("captured", "refunded") and sr.status != "completed":
                        sr.payment_status = 'released'
                        sr.status = 'cancelled'
                        sr.save()
                        logger.info(f"ServiceRequest {sr.id} payment hold released and cancelled")
                elif resource_type in ("order", "installment"):
                    inst = (
                        InstallmentSchedule.objects.select_for_update().filter(id=resource_id).first()
                        or InstallmentSchedule.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if inst and inst.status not in ("paid", "refunded"):
                        inst.status = 'failed'
                        inst.save()
                        order = Order.objects.select_for_update().get(pk=inst.order_id)
                        if not order.installments.filter(status='paid').exists():
                            order.status = 'cancelled'
                            order.save()
                        logger.info(f"Order {order.id} installment hold released")

        elif event == "payment.refunded":
            # Only a refund that covers the whole amount paid undoes the purchase. A partial
            # refund is recorded by the payment service but leaves the membership, boost,
            # service request or instalment as it was.
            with transaction.atomic():
                if resource_type == "membership":
                    memberships = list(UserMembership.objects.filter(payment_reference=payment_id))
                    if any(not _covers_full_amount(amount, m.amount_paid) for m in memberships):
                        logger.info(f"Partial refund of {amount} for payment {payment_id}: membership kept active")
                    else:
                        UserMembership.objects.filter(payment_reference=payment_id).update(is_active=False)
                        logger.info(f"Deactivated membership for refunded payment {payment_id}")
                elif resource_type == "boost":
                    boost = (
                        BoostRequest.objects.select_for_update().filter(id=resource_id).first()
                        or BoostRequest.objects.select_for_update().filter(payment_reference=payment_id).first()
                    )
                    if boost and not _covers_full_amount(amount, boost.amount_paid):
                        logger.info(f"Partial refund of {amount} for payment {payment_id}: boost kept")
                    elif boost:
                        boost.approved = False
                        boost.save()
                        listing = ShopListing.objects.select_for_update().get(pk=boost.listing_id)
                        has_other_active_boost = BoostRequest.objects.filter(
                            listing=listing, approved=True
                        ).exclude(pk=boost.pk).exists()
                        if not has_other_active_boost:
                            listing.is_boosted = False
                            listing.save()
                        logger.info(f"Revoked boost for refunded payment {payment_id}")
                elif resource_type == "service_request":
                    sr = (
                        ServiceRequest.objects.select_for_update().filter(id=resource_id).first()
                        or ServiceRequest.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if sr and not _covers_full_amount(amount, sr.price):
                        logger.info(f"Partial refund of {amount} for ServiceRequest {sr.id}: status unchanged")
                    elif sr:
                        sr.payment_status = 'refunded'
                        sr.save()
                        logger.info(f"ServiceRequest {sr.id} marked as refunded")
                elif resource_type in ("order", "installment"):
                    inst = (
                        InstallmentSchedule.objects.select_for_update().filter(id=resource_id).first()
                        or InstallmentSchedule.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if inst and not _covers_full_amount(amount, inst.amount):
                        logger.info(f"Partial refund of {amount} for InstallmentSchedule {inst.id}: status unchanged")
                    elif inst:
                        inst.status = 'refunded'
                        inst.save()
                        logger.info(f"InstallmentSchedule {inst.id} marked as refunded")

        elif event == "payment.failed":
            with transaction.atomic():
                if resource_type == "service_request":
                    sr = (
                        ServiceRequest.objects.select_for_update().filter(id=resource_id).first()
                        or ServiceRequest.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if sr and sr.payment_status not in ("authorized", "captured", "refunded"):
                        sr.payment_status = 'failed'
                        sr.save()
                elif resource_type in ("order", "installment"):
                    inst = (
                        InstallmentSchedule.objects.select_for_update().filter(id=resource_id).first()
                        or InstallmentSchedule.objects.select_for_update().filter(payment_id=payment_id).first()
                    )
                    if inst and inst.status not in ("paid", "refunded"):
                        inst.status = 'failed'
                        inst.save()
            logger.warning(f"Recorded payment.failed for {resource_type}:{resource_id} ({payment_id})")

        elif event == "payment.setup_succeeded":
            logger.info(f"SetupIntent succeeded for {resource_type}:{resource_id} ({payment_id})")

        elif event == "payment.transferred":
            logger.info(f"Provider payout transfer completed for payment {payment_id}")

        return JsonResponse({"status": "success", "event": event, "payment_id": payment_id})
