"""
Applies the retention periods promised in the Privacy Policy (section 6).

- Closed accounts: anonymised 90 days after the user closes them. The user
  row itself is kept (with no personal details) because payment, booking and
  order records point at it and must be kept for 7 years.
- Identity and eligibility documents: deleted 2 years after the account
  closes.
- Documents from rejected applications: deleted 90 days after the rejection.

Run once a day: python manage.py apply_data_retention
If you change a period here, change the Privacy Policy text too.
"""
from dataclasses import dataclass, field
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.utils import timezone

CLOSED_ACCOUNT_DAYS = 90
ID_DOCUMENT_DAYS = 365 * 2
REJECTED_DOCUMENT_DAYS = 90

PROVIDER_ID_IMAGES = (
    'driver_license_image', 'front_view_picture', 'back_view_picture', 'side_view_picture',
    'interior_picture', 'plate_number_front_view_picture', 'plate_number_back_view_picture',
)


@dataclass
class RetentionStats:
    accounts_anonymised: int = 0
    documents_deleted: int = 0
    images_cleared: int = 0
    errors: list = field(default_factory=list)


def _delete_file(field_file):
    """Remove a stored file; a missing file is not an error."""
    if field_file:
        try:
            field_file.delete(save=False)
        except Exception:  # noqa: BLE001 - storage can be missing the file already
            pass


def _clear_images(obj, names, stats):
    changed = []
    for name in names:
        f = getattr(obj, name, None)
        if f:
            _delete_file(f)
            setattr(obj, name, None)
            changed.append(name)
    if changed:
        obj.save(update_fields=changed)
        stats.images_cleared += len(changed)


def _delete_documents(queryset, stats):
    for doc in queryset:
        _delete_file(doc.file)
        doc.delete()
        stats.documents_deleted += 1


def anonymise_user(user):
    """Remove personal details from a closed account, keeping the row for records."""
    _delete_file(user.avatar)
    user.avatar = None
    user.username = f'deleted-{user.pk}'
    user.email = ''
    user.first_name = ''
    user.last_name = ''
    user.phone = ''
    user.bio = ''
    user.city = ''
    user.state_province = ''
    user.birth_country = ''
    user.location = None
    user.is_active = False
    user.set_unusable_password()
    user.anonymised_at = timezone.now()
    user.save()
    for profile in user.provider_profiles.all():
        _clear_images(profile, ('profile_photo',), RetentionStats())
        for name in ('first_name', 'last_name', 'phone_number', 'emergency_contact', 'bio'):
            if hasattr(profile, name):
                setattr(profile, name, '')
        profile.is_active = False
        profile.save()


def apply_data_retention(now=None):
    from memberships.models import EligibilityDocument
    from verification.models import KycDocument

    now = now or timezone.now()
    stats = RetentionStats()
    User = get_user_model()

    # 1. Closed accounts, 90 days on: anonymise.
    for user in User.objects.filter(closed_at__lte=now - timedelta(days=CLOSED_ACCOUNT_DAYS),
                                    anonymised_at__isnull=True):
        try:
            anonymise_user(user)
            stats.accounts_anonymised += 1
        except Exception as exc:  # noqa: BLE001 - keep going with the others
            stats.errors.append(f'anonymise {user.pk}: {exc}')

    # 2. Closed accounts, 2 years on: delete identity and eligibility documents.
    cutoff = now - timedelta(days=ID_DOCUMENT_DAYS)
    _delete_documents(KycDocument.objects.filter(user__closed_at__lte=cutoff), stats)
    _delete_documents(EligibilityDocument.objects.filter(eligibility_check__user__closed_at__lte=cutoff), stats)
    from services.models import ServiceProviderProfile
    for profile in ServiceProviderProfile.objects.filter(user__closed_at__lte=cutoff):
        _clear_images(profile, PROVIDER_ID_IMAGES, stats)
        if profile.national_identity_number:
            profile.national_identity_number = ''
            profile.save(update_fields=['national_identity_number'])

    # 3. Rejected applications, 90 days on: delete their documents.
    rejected = now - timedelta(days=REJECTED_DOCUMENT_DAYS)
    _delete_documents(KycDocument.objects.filter(
        provider_profile__kyc_status='rejected', provider_profile__kyc_reviewed_at__lte=rejected), stats)
    _delete_documents(KycDocument.objects.filter(
        shop__kyc_status='rejected', shop__kyc_reviewed_at__lte=rejected), stats)
    _delete_documents(EligibilityDocument.objects.filter(
        eligibility_check__status='rejected', eligibility_check__reviewed_at__lte=rejected), stats)

    return stats
