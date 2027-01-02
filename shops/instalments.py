"""
Marketplace instalments: the only shop purchases that go through Jehostarter.

Rules (decided 30 Dec 2026, see Backend issue #13):
- Plans: weekly or monthly. Jehostarter's fee is a percentage of each instalment, taken
  from the seller's share (the buyer pays the listed price).
- The seller is paid as each instalment is collected.
- The buyer collects the item after the last instalment.
- Buyer cancels / stops paying: refund of what was paid minus the cancellation fee.
  Seller cancels: full refund.
- Refund money is pulled back from the seller first; the buyer waits until it is. A seller
  who hasn't repaid within the settings window has their shop put on hold.
"""
import logging
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db import models, transaction
from django.utils import timezone

from notifications.models import Notification
from notifications.service import notify
from utils.payment_client import PaymentClientError

from .models import InstallmentSchedule, MarketplaceSettings, Order, Shop

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
INTERVAL_DAYS = {'weekly': 7, 'monthly': 30}
# Orders that still have money in play and can be cancelled
CANCELLABLE = ('proposed', 'pending', 'approved', 'in_fulfillment', 'ready_for_collection')


def q(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


class InstalmentError(Exception):
    """A rule was broken; shown to the user as a 400."""

    def __init__(self, detail, code='invalid'):
        super().__init__(detail)
        self.detail = detail
        self.code = code


# ── plans and fees ───────────────────────────────────────────────────────────

def plan_terms(plan: str, conf: MarketplaceSettings = None):
    """Return (number of instalments, days between them, fee percent) for a plan."""
    conf = conf or MarketplaceSettings.load()
    if plan == 'weekly':
        return conf.weekly_installments, INTERVAL_DAYS['weekly'], q(conf.weekly_fee_percent)
    if plan == 'monthly':
        return conf.monthly_installments, INTERVAL_DAYS['monthly'], q(conf.monthly_fee_percent)
    raise InstalmentError("Choose a weekly or monthly instalment plan.", 'invalid_plan')


def split_amount(amount, fee_percent):
    """Split one instalment into (Jehostarter fee, seller share)."""
    amount = q(amount)
    fee = q(amount * q(fee_percent) / Decimal(100))
    return fee, amount - fee


def build_schedule(order: Order, count: int, interval_days: int):
    """Create the instalment rows for a new order (first one due now)."""
    total = q(order.total_price)
    base = q(total / Decimal(count))
    now = timezone.now()
    rows = []
    for i in range(1, count + 1):
        amt = base if i < count else total - base * (count - 1)
        fee, seller = split_amount(amt, order.fee_percent)
        rows.append(InstallmentSchedule.objects.create(
            order=order,
            installment_number=i,
            amount=amt,
            platform_fee_amount=fee,
            seller_amount=seller,
            due_date=now + timedelta(days=interval_days * (i - 1)),
            status='pending',
        ))
    return rows


def reschedule_from_now(order: Order):
    """Due dates count from approval (when instalment 1 is charged), not from checkout."""
    days = INTERVAL_DAYS.get(order.plan, 30)
    now = timezone.now()
    for inst in order.installments.all():
        inst.due_date = now + timedelta(days=days * (inst.installment_number - 1))
        inst.save(update_fields=['due_date'])


def listing_is_reserved(listing, exclude=None) -> bool:
    """An item can only be on one live instalment plan at a time."""
    qs = Order.objects.exclude(pk=exclude.pk) if exclude is not None else Order.objects
    return qs.filter(
        listing=listing,
        # 'pending' = the seller accepted and a reviewer is checking the buyer.
        status__in=('pending', 'approved', 'in_fulfillment', 'ready_for_collection', 'refund_pending'),
    ).exists()


# ── proposals ────────────────────────────────────────────────────────────────

PROPOSAL_HOURS = 24


def buyer_can_propose(user):
    """The buyer must have an eligibility check in (not rejected) before proposing."""
    from memberships.models import EligibilityCheck
    return EligibilityCheck.objects.filter(user=user).exclude(status='rejected').exists()


def respond_to_proposal(order: Order, user, action: str, reason: str = ''):
    """Seller accepts or declines. Call inside a transaction with the order locked."""
    now = timezone.now()
    if order.shop.owner_id != user.id:
        raise InstalmentError("Only the seller can answer this proposal.", 'forbidden')
    if order.status != 'proposed' or not order.stripe_payment_method_id:
        raise InstalmentError("This proposal can't be answered now.", 'not_proposed')
    if order.proposal_expires_at and order.proposal_expires_at <= now:
        raise InstalmentError("This proposal has expired.", 'expired')
    order.seller_responded_at = now
    title = order.listing.title
    if action == 'accept':
        if listing_is_reserved(order.listing, exclude=order):
            raise InstalmentError("This item is already on another instalment plan.", 'reserved')
        order.status = 'pending'
        order.save(update_fields=['status', 'seller_responded_at'])
        _notify(order.buyer, 'order_update', 'Seller Accepted Your Proposal',
                f"The seller accepted your instalment plan for {title}. We're now checking your documents; "
                "nothing is charged until that's done.")
        return order
    if action == 'decline':
        order.status = 'declined'
        order.rejection_reason = (reason or '')[:1000]
        order.save(update_fields=['status', 'seller_responded_at', 'rejection_reason'])
        _notify(order.buyer, 'order_rejected', 'Proposal Declined',
                f"The seller declined your instalment proposal for {title}. Nothing was charged."
                + (f" Reason: {reason}" if reason else ''))
        return order
    raise InstalmentError('Use "accept" or "decline".', 'bad_action')


def expire_proposals(now=None):
    """Proposals the seller didn't answer in time, or never completed by the buyer."""
    now = now or timezone.now()
    stale = Order.objects.filter(status='proposed').filter(
        models.Q(proposal_expires_at__lte=now)
        | models.Q(proposal_expires_at__isnull=True, created_at__lte=now - timedelta(hours=PROPOSAL_HOURS))
    )
    count = 0
    for order in stale.select_related('listing', 'buyer'):
        updated = Order.objects.filter(pk=order.pk, status='proposed').update(status='expired')
        if not updated:
            continue
        count += 1
        if order.stripe_payment_method_id:
            _notify(order.buyer, 'order_cancelled', 'Proposal Expired',
                    f"The seller didn't answer your instalment proposal for {order.listing.title} within a day, "
                    "so it has expired. Nothing was charged. You can propose again.")
    return count


# ── notifications ────────────────────────────────────────────────────────────

def _notify(user, kind, title, message, link='/dashboard/orders'):
    # Saved and pushed live; never raises, so a payment step can't break.
    notify(user, kind, title, message, link=link)


def _money(order, amount):
    return f"{order.currency} {q(amount):,.2f}"


# ── after each successful instalment ─────────────────────────────────────────

def after_instalment_paid(order: Order):
    """Move the order on once an instalment is paid (reserve the item, or ready for collection)."""
    listing = order.listing
    if listing.is_available:
        listing.is_available = False
        listing.save(update_fields=['is_available'])
    if order.status == 'pending':
        order.status = 'approved'
    if not order.installments.exclude(status='paid').exists():
        order.status = 'ready_for_collection'
        order.save(update_fields=['status'])
        _notify(order.buyer, 'order_update', 'Fully paid: ready to collect',
                f"You've paid for {listing.title} in full. Arrange collection with the seller, "
                f"then confirm collection on your Orders page.")
        _notify(order.shop.owner, 'order_update', 'Order fully paid',
                f"{listing.title} is fully paid. The buyer will collect it from you.")
    else:
        order.save(update_fields=['status'])
        paid = order.installments.filter(status='paid').count()
        total = order.installments.count()
        _notify(order.buyer, 'order_update', 'Instalment Payment Received',
                f"Payment {paid} of {total} for {listing.title} went through.")


def confirm_collection(order: Order, user):
    if order.buyer_id != user.id:
        raise InstalmentError("Only the buyer can confirm collection.", 'forbidden')
    if order.status != 'ready_for_collection':
        raise InstalmentError("This order isn't ready for collection yet.", 'not_ready')
    order.status = 'completed'
    order.collected_at = timezone.now()
    order.save(update_fields=['status', 'collected_at'])
    _notify(order.shop.owner, 'order_update', 'Item collected', f"The buyer confirmed collecting {order.listing.title}.")
    return order


# ── cancellation and refunds ─────────────────────────────────────────────────

def refund_preview(order: Order, by: str, conf: MarketplaceSettings = None):
    """What the buyer would get back if the order were cancelled now by `by`."""
    conf = conf or MarketplaceSettings.load()
    paid = q(sum((i.amount for i in order.installments.all() if i.status == 'paid'), Decimal("0")))
    if by in ('buyer', 'missed_payment'):
        fee = q(paid * q(conf.cancellation_fee_percent) / Decimal(100))
    else:
        fee = Decimal("0.00")
    return {'paid': paid, 'cancellation_fee': fee, 'refund': paid - fee}


def cancel_order(order: Order, by: str, user=None, reason: str = ''):
    """Cancel an instalment order and start the refund. Call inside a transaction with the order locked."""
    if order.status not in CANCELLABLE:
        raise InstalmentError(f"This order can't be cancelled (status: {order.get_status_display()}).", 'not_cancellable')
    if by == 'buyer' and user is not None and order.buyer_id != user.id:
        raise InstalmentError("Only the buyer can cancel as the buyer.", 'forbidden')
    if by == 'seller' and user is not None and order.shop.owner_id != user.id:
        raise InstalmentError("Only the seller can cancel as the seller.", 'forbidden')

    preview = refund_preview(order, by)
    order.cancelled_by = by
    order.cancel_reason = (reason or '')[:1000]
    order.cancelled_at = timezone.now()
    order.cancellation_fee = preview['cancellation_fee']
    order.refund_amount = preview['refund']
    # Unpaid instalments will never be charged now
    order.installments.filter(status__in=('pending', 'failed', 'authorized')).update(status='failed', last_error='cancelled')

    if preview['paid'] <= 0:
        order.status = 'cancelled'
        order.save()
        _release_listing(order)
        _notify_cancelled(order)
        return order

    order.status = 'refund_pending'
    order.save()
    _notify_cancelled(order)
    settle_refund(order)
    return order


def _notify_cancelled(order: Order):
    who = {'buyer': 'the buyer', 'seller': 'the seller', 'missed_payment': 'a missed payment', 'admin': 'Jehostarter'}
    reason = who.get(order.cancelled_by, 'Jehostarter')
    refund_txt = (f" You'll get {_money(order, order.refund_amount)} back once the refund is processed."
                  if order.refund_amount > 0 else '')
    _notify(order.buyer, 'order_cancelled', 'Order cancelled', f"Your order for {order.listing.title} was cancelled by {reason}.{refund_txt}")
    _notify(order.shop.owner, 'order_cancelled', 'Order cancelled',
            f"The order for {order.listing.title} was cancelled by {reason}."
            + (" The buyer is being refunded, so your share of their payments will be taken back from your Stripe account."
               if order.refund_amount > 0 else ''))


def _release_listing(order: Order):
    listing = order.listing
    if not listing.is_available and not listing.is_deleted and not listing_is_reserved(listing):
        listing.is_available = True
        listing.save(update_fields=['is_available'])


def _seller_share_to_recover(inst: InstallmentSchedule) -> Decimal:
    if not inst.transfer_id:
        return Decimal("0.00")
    return max(q(inst.seller_amount) - q(inst.reversed_amount), Decimal("0.00"))


def settle_refund(order: Order, seller_repaid_outside=False):
    """
    Pull the seller's share back, then refund the buyer.

    The buyer is only refunded once every seller transfer for this order has been reversed
    (or an admin marked the debt as repaid outside Stripe). While the seller is short the
    order stays 'refund_pending' and the amount is recorded as owed.
    Returns True when the buyer has been refunded.
    """
    from utils.payment_client import payment_client

    if order.status != 'refund_pending':
        return False
    paid = [i for i in order.installments.all() if i.status == 'paid']

    owed = Decimal("0.00")
    if not seller_repaid_outside:
        for inst in paid:
            amount = _seller_share_to_recover(inst)
            if amount <= 0:
                continue
            try:
                payment_client.reverse_transfer(
                    transfer_id=inst.transfer_id, amount=amount, currency=order.currency,
                    metadata={'order_id': str(order.id), 'installment_id': str(inst.id)},
                )
                inst.reversed_amount = q(inst.reversed_amount) + amount
                inst.save(update_fields=['reversed_amount'])
            except PaymentClientError as exc:
                logger.warning("Reversal of %s for instalment %s failed: %s", amount, inst.id, exc)
                owed += amount
    if owed > 0:
        first_time = order.seller_owed_amount <= 0
        order.seller_owed_amount = owed
        if not order.seller_owed_since:
            order.seller_owed_since = timezone.now()
        order.save(update_fields=['seller_owed_amount', 'seller_owed_since'])
        if first_time:
            days = MarketplaceSettings.load().seller_repay_days
            _notify(order.shop.owner, 'refund_update', 'Refund: money owed',
                    f"A refund for {order.listing.title} needs {_money(order, owed)} back from you, but your Stripe "
                    f"balance is too low. Add funds to your Stripe account within {days} days, or your shop will be put on hold.")
            _notify(order.buyer, 'refund_update', 'Refund in progress',
                    f"Your refund for {order.listing.title} is waiting for the seller to return the money. "
                    "We'll let you know as soon as it's on its way.")
        return False

    # All seller money recovered: refund the buyer, spreading the cancellation fee over the payments
    remaining_fee = q(order.cancellation_fee)
    for inst in sorted(paid, key=lambda i: -i.installment_number):  # take the fee from the latest payments first
        keep = min(remaining_fee, q(inst.amount))
        remaining_fee -= keep
        to_refund = q(inst.amount) - keep - q(inst.refunded_amount)
        if to_refund <= 0:
            continue
        try:
            payment_client.refund_payment(payment_id=inst.payment_id, amount=to_refund, reason='requested_by_customer')
        except PaymentClientError as exc:
            logger.error("Refund of %s for instalment %s failed: %s", to_refund, inst.id, exc)
            return False  # retried by the daily job
        inst.refunded_amount = q(inst.refunded_amount) + to_refund
        inst.save(update_fields=['refunded_amount'])

    order.status = 'refunded'
    order.refunded_at = timezone.now()
    order.seller_owed_amount = Decimal("0.00")
    order.seller_owed_since = None
    order.save(update_fields=['status', 'refunded_at', 'seller_owed_amount', 'seller_owed_since'])
    _release_listing(order)
    _maybe_lift_hold(order.shop)
    _notify(order.buyer, 'refund_update', 'Refund sent',
            f"{_money(order, order.refund_amount)} for {order.listing.title} has been refunded to your card. "
            "It can take 5–10 business days to show.")
    return True


def _maybe_lift_hold(shop: Shop):
    if shop.on_hold and not Order.objects.filter(shop=shop, status='refund_pending', seller_owed_amount__gt=0).exists():
        shop.on_hold = False
        shop.hold_reason = ''
        shop.held_at = None
        shop.save(update_fields=['on_hold', 'hold_reason', 'held_at'])
        _notify(shop.owner, 'shop_status', 'Shop back online', "Thanks for repaying. Your shop is no longer on hold.")


def mark_seller_repaid(order: Order):
    """Admin: the seller repaid outside Stripe (e.g. bank transfer). Refund the buyer now."""
    if order.status != 'refund_pending':
        raise InstalmentError("This order has no refund waiting.", 'no_refund_pending')
    return settle_refund(order, seller_repaid_outside=True)


# ── daily job ────────────────────────────────────────────────────────────────

def process_instalments(now=None, charge=None):
    """
    Run once a day:
    1. charge instalments that are due (retrying failures),
    2. cancel orders whose failed instalment is past the retry window,
    3. pay sellers whose share of a paid instalment couldn't be sent earlier,
    4. retry refunds waiting on sellers, and put shops on hold when they're overdue.
    `charge` is the function that charges one instalment (injected to avoid a circular import).
    """
    now = now or timezone.now()
    conf = MarketplaceSettings.load()
    stats = {'charged': 0, 'failed': 0, 'cancelled': 0, 'refunded': 0, 'held': 0}

    due = (InstallmentSchedule.objects
           .filter(order__status__in=('approved', 'in_fulfillment'), status__in=('pending', 'failed'), due_date__lte=now)
           .exclude(last_error='cancelled')
           .select_related('order').order_by('due_date'))
    for inst_id in list(due.values_list('id', flat=True)):
        with transaction.atomic():
            inst = InstallmentSchedule.objects.select_for_update().select_related('order').get(pk=inst_id)
            order = Order.objects.select_for_update().get(pk=inst.order_id)
            if order.status not in ('approved', 'in_fulfillment') or inst.status == 'paid':
                continue
            if inst.first_failed_at and now - inst.first_failed_at > timedelta(days=conf.missed_payment_retry_days):
                cancel_order(order, 'missed_payment', reason=f"Instalment {inst.installment_number} could not be charged.")
                stats['cancelled'] += 1
                continue
            attempts = inst.attempts + 1
            try:
                charge(order, inst)
                stats['charged'] += 1
                after_instalment_paid(order)
            except Exception as exc:
                inst.refresh_from_db()
                inst.attempts = attempts
                inst.status = 'failed'
                inst.first_failed_at = inst.first_failed_at or now
                inst.last_error = str(exc)[:255]
                inst.save(update_fields=['status', 'first_failed_at', 'last_error', 'attempts'])
                stats['failed'] += 1
                _notify(order.buyer, 'payment_failed', 'Instalment payment failed',
                        f"We couldn't charge instalment {inst.installment_number} of {_money(order, inst.amount)} for "
                        f"{order.listing.title}. Please make sure your card has funds. We'll try again tomorrow; "
                        f"after {conf.missed_payment_retry_days} days the order will be cancelled.")
                continue
            inst.attempts = attempts
            inst.save(update_fields=['attempts'])

    stats['payouts_sent'] = retry_seller_payouts()

    for order_id in list(Order.objects.filter(status='refund_pending').values_list('id', flat=True)):
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=order_id)
            if settle_refund(order):
                stats['refunded'] += 1
                continue
            shop = order.shop
            if (order.seller_owed_amount > 0 and order.seller_owed_since and not shop.on_hold
                    and now - order.seller_owed_since > timedelta(days=conf.seller_repay_days)):
                shop.on_hold = True
                shop.hold_reason = f"Owes {_money(order, order.seller_owed_amount)} for a refund (order {order.id})."
                shop.held_at = now
                shop.save(update_fields=['on_hold', 'hold_reason', 'held_at'])
                stats['held'] += 1
                _notify(shop.owner, 'shop_status', 'Shop on hold',
                        f"Your shop is on hold because {_money(order, order.seller_owed_amount)} for a refund hasn't been repaid. "
                        "Add funds to your Stripe account and your shop will come back online automatically.")
    return stats


PAYOUT_ORDER_STATUSES = ('approved', 'in_fulfillment', 'ready_for_collection', 'completed')


def retry_seller_payouts():
    """Send the seller's share for paid instalments whose transfer failed earlier (for example the
    seller's Stripe account couldn't receive transfers yet). The payment service refuses to send a
    second transfer for the same payment, so a retry can't pay a seller twice."""
    from utils.payment_client import payment_client

    sent = 0
    waiting = (InstallmentSchedule.objects
               .filter(status='paid', transfer_id='', seller_amount__gt=0,
                       order__status__in=PAYOUT_ORDER_STATUSES)
               .exclude(payment_id='')
               .select_related('order__shop'))
    for inst in waiting:
        order = inst.order
        shop = order.shop
        if not shop.stripe_account_id:
            continue
        try:
            tr = payment_client.transfer_funds(
                destination_account=shop.stripe_account_id,
                amount=inst.seller_amount,
                currency=order.currency or 'USD',
                source_payment_id=inst.payment_id,
                transfer_group=order.transfer_group or f"order_{order.id}",
                metadata={'order_id': str(order.id), 'installment_id': str(inst.id),
                          'shop_id': str(shop.id), 'retry': 'true'},
            )
        except Exception as exc:  # noqa: BLE001 - try again tomorrow
            logger.warning("Seller payout still failing for instalment %s: %s", inst.id, exc)
            continue
        transfer_id = (tr or {}).get('provider_transfer_id') or (tr or {}).get('id') or ''
        if isinstance(transfer_id, str) and transfer_id:
            inst.transfer_id = transfer_id
            inst.save(update_fields=['transfer_id'])
            sent += 1
    return sent
