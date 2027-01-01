"""
KYC steps: submit, approve, reject, back-to-review after identity changes, and
the grace-period job for accounts that were live before KYC existed.

Subjects:
- 'provider': a services.ServiceProviderProfile. Approval lets them take jobs.
- 'seller':   a shops.Shop. Approval makes the shop and its listings visible.
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from notifications.service import notify

from . import rules
from .models import KycEvent

VERIFY_LINK = '/dashboard/verification'


class KycError(Exception):
    def __init__(self, detail, code, **extra):
        super().__init__(detail)
        self.detail, self.code, self.extra = detail, code, extra


def get_subject(subject, pk, user=None):
    """The provider profile or shop; with user, only one they own."""
    if subject == 'provider':
        from services.models import ServiceProviderProfile as Model
        owner = 'user'
    elif subject == 'seller':
        from shops.models import Shop as Model
        owner = 'owner'
    else:
        raise KycError('Unknown verification type.', 'bad_subject')
    qs = Model.objects.all()
    if user is not None:
        qs = qs.filter(**{owner: user})
    obj = qs.filter(pk=pk).first()
    if obj is None:
        raise KycError('Not found.', 'not_found')
    return obj


def owner_of(subject, obj):
    return obj.user if subject == 'provider' else obj.owner


def label(subject, obj):
    if subject == 'seller':
        return f'shop "{obj.name}"'
    return f'{obj.get_service_type_display().lower()} profile'


def _event(subject, obj, action, actor=None, reason=''):
    KycEvent.objects.create(subject=subject, actor=actor, reason=reason or '', action=action,
                            **{('provider_profile' if subject == 'provider' else 'shop'): obj})


def shop_can_go_live(shop):
    """A shop is visible once its owner is verified and any business review is approved."""
    if shop.kyc_status != 'verified':
        return False
    try:
        request = shop.approval_request
    except Exception:
        request = None
    return request is None or request.status == 'approved'


def in_grace(obj, now=None):
    now = now or timezone.now()
    return obj.kyc_deadline is not None and obj.kyc_deadline > now


def submit(subject, obj, user):
    if obj.kyc_status == 'verified':
        raise KycError('You are already verified.', 'already_verified')
    missing = rules.missing_documents(subject, obj)
    if missing:
        raise KycError('Upload all the required documents first.', 'missing_documents', missing=missing)
    obj.kyc_status = 'pending'
    obj.kyc_reason = ''
    obj.kyc_submitted_at = timezone.now()
    obj.save(update_fields=['kyc_status', 'kyc_reason', 'kyc_submitted_at'])
    _event(subject, obj, 'submitted', actor=user)
    return obj


@transaction.atomic
def approve(subject, obj, reviewer):
    missing = rules.missing_documents(subject, obj)
    if missing:
        raise KycError('Required documents are missing, so this cannot be approved.', 'missing_documents',
                       missing=missing)
    now = timezone.now()
    obj.kyc_status = 'verified'
    obj.kyc_reason = ''
    obj.kyc_reviewed_at = now
    obj.kyc_reviewed_by = reviewer
    obj.kyc_deadline = None
    fields = ['kyc_status', 'kyc_reason', 'kyc_reviewed_at', 'kyc_reviewed_by', 'kyc_deadline']
    if subject == 'provider':
        obj.approval_status = 'approved'
        obj.is_active = True
        obj.reviewed_by = reviewer
        obj.reviewed_at = now
        obj.rejection_reason = ''
        fields += ['approval_status', 'is_active', 'reviewed_by', 'reviewed_at', 'rejection_reason']
    obj.save(update_fields=fields)
    if subject == 'seller' and shop_can_go_live(obj) and not obj.is_active:
        obj.is_active = True
        obj.save(update_fields=['is_active'])
    _event(subject, obj, 'approved', actor=reviewer)
    what = 'Your shop is now live.' if subject == 'seller' else 'You can now accept jobs.'
    notify(owner_of(subject, obj), 'verification_result', 'Identity Verified',
           f'Your {label(subject, obj)} is verified. {what}', link=VERIFY_LINK,
           data={'subject': subject, 'id': str(obj.pk), 'status': 'verified'})
    return obj


@transaction.atomic
def reject(subject, obj, reviewer, reason):
    reason = (reason or '').strip()
    if not reason:
        raise KycError('Give a reason for the rejection.', 'reason_required')
    now = timezone.now()
    obj.kyc_status = 'rejected'
    obj.kyc_reason = reason
    obj.kyc_reviewed_at = now
    obj.kyc_reviewed_by = reviewer
    fields = ['kyc_status', 'kyc_reason', 'kyc_reviewed_at', 'kyc_reviewed_by']
    # Someone still in the grace period keeps working until it ends, so they can fix and resubmit.
    if not in_grace(obj, now):
        if subject == 'provider':
            obj.approval_status = 'rejected'
            obj.rejection_reason = reason
            obj.reviewed_by = reviewer
            obj.reviewed_at = now
            fields += ['approval_status', 'rejection_reason', 'reviewed_by', 'reviewed_at']
        else:
            obj.is_active = False
            fields.append('is_active')
    obj.save(update_fields=fields)
    _event(subject, obj, 'rejected', actor=reviewer, reason=reason)
    notify(owner_of(subject, obj), 'verification_result', 'Verification Not Approved',
           f'Your {label(subject, obj)} was not verified. Reason: {reason} '
           'Please upload the correct documents and submit again.', link=VERIFY_LINK,
           data={'subject': subject, 'id': str(obj.pk), 'status': 'rejected'})
    return obj


def back_to_review(subject, obj, actor=None):
    """Identity details changed: a verified person must be checked again before working."""
    if obj.kyc_status != 'verified':
        return False
    obj.kyc_status = 'pending'
    obj.kyc_submitted_at = timezone.now()
    fields = ['kyc_status', 'kyc_submitted_at']
    if subject == 'provider':
        obj.approval_status = 'pending'
        fields.append('approval_status')
    else:
        obj.is_active = False
        fields.append('is_active')
    obj.save(update_fields=fields)
    _event(subject, obj, 'reset', actor=actor)
    notify(owner_of(subject, obj), 'verification_result', 'Verification Needed Again',
           'You changed your identity details, so we need to check them again. '
           'This usually takes a short time.', link=VERIFY_LINK,
           data={'subject': subject, 'id': str(obj.pk), 'status': 'pending'})
    return True


def _grace_queryset(subject):
    if subject == 'provider':
        from services.models import ServiceProviderProfile
        return ServiceProviderProfile.objects.filter(approval_status='approved').select_related('user')
    from shops.models import Shop
    return Shop.objects.filter(is_active=True).select_related('owner')


def grace_reminders(now=None):
    now = now or timezone.now()
    soon = now + timedelta(days=rules.REMINDER_DAYS_BEFORE)
    sent = 0
    for subject in ('provider', 'seller'):
        for obj in (_grace_queryset(subject)
                    .exclude(kyc_status='verified')
                    .filter(kyc_deadline__gt=now, kyc_deadline__lte=soon, kyc_reminded=False)):
            obj.kyc_reminded = True
            obj.save(update_fields=['kyc_reminded'])
            notify(owner_of(subject, obj), 'verification_reminder', 'Verify Your Identity',
                   f'Please verify your identity by {obj.kyc_deadline:%d %B}. After that your '
                   f'{label(subject, obj)} will be paused until you are verified.',
                   link=VERIFY_LINK, data={'subject': subject, 'id': str(obj.pk)})
            sent += 1
    return sent


def pause_unverified(now=None):
    """End of the grace period: pause anyone still not verified."""
    now = now or timezone.now()
    paused = 0
    for subject in ('provider', 'seller'):
        for obj in (_grace_queryset(subject)
                    .exclude(kyc_status='verified')
                    .filter(kyc_deadline__isnull=False, kyc_deadline__lte=now)):
            if subject == 'provider':
                obj.approval_status = 'pending'
                obj.save(update_fields=['approval_status'])
            else:
                obj.is_active = False
                obj.save(update_fields=['is_active'])
            _event(subject, obj, 'paused')
            notify(owner_of(subject, obj), 'verification_reminder', 'Account Paused Until Verified',
                   f'Your {label(subject, obj)} is paused because your identity was not verified in time. '
                   'Upload your documents and submit them; you will be back as soon as a reviewer approves.',
                   link=VERIFY_LINK, data={'subject': subject, 'id': str(obj.pk)})
            paused += 1
    return paused
