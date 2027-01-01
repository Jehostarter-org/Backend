"""Membership rules shared by every code path that sells, grants or reports a plan.

Payment callback, payment verify and the upgrade endpoint all grant memberships through
activate_membership(), and every check for "is this membership active" goes through
UserMembership.objects.active(), so the rules below live in one place.
"""
import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from notifications.service import notify
from .models import MembershipPlan, UserMembership

logger = logging.getLogger(__name__)

DEFAULT_DURATION_DAYS = 30
ARRIVED_MIGRATION_STATUSES = ("arrived", "settled")


def renewal_window_days():
    """How many days before Gold ends a member may renew it."""
    return int(getattr(settings, "GOLD_RENEWAL_WINDOW_DAYS", 7))


class MembershipPurchaseBlocked(Exception):
    """A plan the user may not buy right now. Carries the API error to return."""

    def __init__(self, code, detail, status_code, **extra):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code
        self.extra = extra

    def as_response_data(self):
        return {"code": self.code, "detail": self.detail, **self.extra}


def get_plan(plan_name, country):
    """The plan for the user's country, else any plan with that name, else None."""
    return (
        MembershipPlan.objects.filter(plan=plan_name, country_code=country).first()
        or MembershipPlan.objects.filter(plan=plan_name).first()
    )


def has_arrived(user):
    """True once the user is in their destination country.

    Gold only helps people who are still preparing to move, so it is not sold after this.
    """
    if getattr(user, "migration_status", "") in ARRIVED_MIGRATION_STATUSES:
        return True
    current = (getattr(user, "current_country", "") or "").upper()
    destination = (getattr(user, "destination_country", "") or "").upper()
    return bool(current and destination and current == destination)


def days_remaining(membership, now=None):
    now = now or timezone.now()
    seconds = (membership.expires_at - now).total_seconds()
    return max(0, int(seconds // 86400))


def can_renew(membership, now=None):
    return days_remaining(membership, now) <= renewal_window_days()


def check_can_buy(user, plan_name):
    """Raise MembershipPurchaseBlocked when the user may not start buying this plan."""
    if plan_name != "gold":
        return
    current = user.memberships.active().first()
    if current and current.plan == "gold" and not can_renew(current):
        raise MembershipPurchaseBlocked(
            "already_gold",
            "You already have Gold.",
            409,
            expires_at=current.expires_at.isoformat(),
            renewal_opens_at=(current.expires_at - timedelta(days=renewal_window_days())).isoformat(),
        )
    if has_arrived(user):
        raise MembershipPurchaseBlocked(
            "gold_not_available_after_arrival",
            "Gold is only available before you arrive in your destination country.",
            403,
        )


def activate_membership(user, plan_name, payment_reference, *, amount=None, currency="",
                        provider="stripe", country=None):
    """Grant a paid membership. Safe to call more than once for the same payment.

    Returns (membership, created). A payment that already granted a membership returns
    that membership with created=False and changes nothing.

    Renewing the same plan before it ends adds the new period on to the end of the
    current one, so no paid days are lost. Anything else starts the new period now.
    """
    User = get_user_model()
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)

        existing = UserMembership.objects.filter(payment_reference=payment_reference).first()
        if existing:
            return existing, False

        now = timezone.now()
        country = country or user.current_country or "AU"
        plan = get_plan(plan_name, country)
        duration = timedelta(days=plan.duration_days if plan else DEFAULT_DURATION_DAYS)

        current = user.memberships.active().first()
        renewing = current is not None and current.plan == plan_name
        starts = current.expires_at if renewing else now

        user.memberships.filter(is_active=True).update(is_active=False)
        if amount is None and plan is not None:
            amount = plan.price
        membership = UserMembership.objects.create(
            user=user,
            plan=plan_name,
            country_code=country,
            expires_at=starts + duration,
            is_active=True,
            payment_reference=payment_reference,
            payment_gateway=provider or "stripe",
            amount_paid=Decimal(str(amount)) if amount is not None else None,
            currency_paid=currency or (plan.currency if plan else "USD"),
            renewed_from=current if renewing else None,
        )
    notify(
        user, 'membership_activated',
        'Gold Membership Renewed' if renewing else f'{plan_name.title()} Membership Activated',
        f"Your {plan_name.title()} membership is active until {membership.expires_at:%d %B %Y}.",
        link='/dashboard/upgrade', data={'membership_id': str(membership.id)},
    )
    logger.info(
        "Activated %s membership %s for user %s until %s%s",
        plan_name, membership.id, user.pk, membership.expires_at,
        f" (renewal of {current.id})" if renewing else "",
    )
    return membership, True


def deactivate_refunded(payment_reference):
    """Switch off the membership bought with a fully refunded payment.

    If that membership was an early renewal, the period it extended is switched back on,
    as long as it has not ended yet and nothing newer is active.
    """
    with transaction.atomic():
        refunded = list(
            UserMembership.objects.select_for_update().filter(payment_reference=payment_reference)
        )
        for membership in refunded:
            membership.is_active = False
            membership.save(update_fields=["is_active"])
            previous = membership.renewed_from
            if (
                previous is not None
                and previous.expires_at > timezone.now()
                and not membership.user.memberships.active().exists()
            ):
                previous.is_active = True
                previous.save(update_fields=["is_active"])
                logger.info(
                    "Refund of renewal %s: restored earlier membership %s", membership.id, previous.id
                )
    return refunded


def expire_memberships(now=None):
    """Switch off memberships past their expiry date. Returns how many were switched off."""
    from notifications.scheduled import expire_memberships_and_notify
    return expire_memberships_and_notify(now)
