"""
Notifications that are sent on a timer rather than by someone doing something:
a membership ending soon or ended, a listing boost ending, and an airport
pickup coming up. Run by `python manage.py send_scheduled_notifications`
(hourly). Every function is safe to run again: each reminder is sent once.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import Notification
from .service import notify

logger = logging.getLogger(__name__)

MEMBERSHIP_REMINDER_DAYS = 3
PICKUP_REMINDER_HOURS = 3


def _already_sent(user, kind, key, value):
    return Notification.objects.filter(
        recipient=user, notification_type=kind, **{f'data__{key}': value}
    ).exists()


def membership_reminders(now=None):
    """Remind members a few days before their paid membership ends."""
    from memberships.models import UserMembership

    now = now or timezone.now()
    soon = now + timedelta(days=MEMBERSHIP_REMINDER_DAYS)
    sent = 0
    for m in (UserMembership.objects
              .filter(is_active=True, expires_at__gt=now, expires_at__lte=soon)
              .exclude(plan='free').select_related('user')):
        key = str(m.id)
        if _already_sent(m.user, 'membership_expiry', 'membership_id', key):
            continue
        days = max(1, (m.expires_at - now).days)
        notify(m.user, 'membership_expiry', f'{m.plan.title()} Membership Ending Soon',
               f"Your {m.plan.title()} membership ends in {days} day{'s' if days != 1 else ''} "
               f"({m.expires_at:%d %B %Y}). Renew to keep access to your destination country.",
               link='/dashboard/upgrade', data={'membership_id': key})
        sent += 1
    return sent


def expire_memberships_and_notify(now=None):
    """Switch off ended memberships and tell each member. Returns how many ended."""
    from memberships.models import UserMembership

    now = now or timezone.now()
    ended = 0
    for m in (UserMembership.objects
              .filter(is_active=True, expires_at__lte=now).select_related('user')):
        with transaction.atomic():
            updated = UserMembership.objects.filter(pk=m.pk, is_active=True).update(is_active=False)
        if not updated:
            continue
        ended += 1
        # A member who already renewed has a newer active membership: no need to tell them.
        if m.plan == 'free' or m.user.memberships.active().exists():
            continue
        notify(m.user, 'membership_expired', f'{m.plan.title()} Membership Ended',
               f'Your {m.plan.title()} membership has ended. You can now only see services in your current country. '
               'Upgrade again any time.',
               link='/dashboard/upgrade', data={'membership_id': str(m.id)})
    return ended


def expire_boosts(now=None):
    """End listing boosts whose time is up and tell the seller. Returns how many ended."""
    from shops.models import ShopListing

    now = now or timezone.now()
    ended = 0
    for listing in (ShopListing.objects
                    .filter(is_boosted=True, boost_expires_at__isnull=False, boost_expires_at__lte=now)
                    .select_related('shop__owner')):
        updated = ShopListing.objects.filter(pk=listing.pk, is_boosted=True).update(is_boosted=False)
        if not updated:
            continue
        ended += 1
        notify(listing.shop.owner, 'boost_expired', 'Boost Ended',
               f'The boost on "{listing.title}" has ended, so it no longer shows at the top of the marketplace. '
               'You can boost it again from your products page.',
               link='/dashboard/sellers-product', data={'listing_id': str(listing.id)})
    return ended


def pickup_reminders(now=None):
    """Remind the traveller and driver a few hours before an accepted airport pickup."""
    from services.models import ServiceRequest

    now = now or timezone.now()
    window = now + timedelta(hours=PICKUP_REMINDER_HOURS)
    sent = 0
    qs = (ServiceRequest.objects
          .filter(service_type='airport_pickup', status='accepted')
          .select_related('requester', 'provider', 'airport_pickup_details'))
    for sr in qs:
        details = getattr(sr, 'airport_pickup_details', None)
        when = (details.arrival_datetime if details else None) or sr.scheduled_at
        if when is None or not (now < when <= window):
            continue
        key = str(sr.id)
        place = details.airport if details else 'the airport'
        time_text = f'{timezone.localtime(when):%H:%M on %d %B}'
        if not _already_sent(sr.requester, 'pickup_reminder', 'service_request_id', key):
            notify(sr.requester, 'pickup_reminder', 'Airport Pickup Coming Up',
                   f'Your driver will meet you at {place} at {time_text}.',
                   link='/dashboard/notification', data={'service_request_id': key})
            sent += 1
        if sr.provider and not _already_sent(sr.provider, 'pickup_reminder', 'service_request_id', key):
            notify(sr.provider, 'pickup_reminder', 'Pickup Coming Up',
                   f'You have an airport pickup at {place} at {time_text}.',
                   link='/dashboard/airport-pickup/drivers-airport-pickup/drivers-pickup/available-jobs',
                   data={'service_request_id': key})
            sent += 1
    return sent


def run_all(now=None):
    return {
        'membership_reminders': membership_reminders(now),
        'memberships_ended': expire_memberships_and_notify(now),
        'boosts_ended': expire_boosts(now),
        'pickup_reminders': pickup_reminders(now),
        'proposals_expired': _expire_proposals(now),
        'verification_reminders': _kyc('grace_reminders', now),
        'paused_unverified': _kyc('pause_unverified', now),
    }


def _expire_proposals(now=None):
    from shops.instalments import expire_proposals
    return expire_proposals(now)


def _kyc(name, now=None):
    from verification import services
    return getattr(services, name)(now)
