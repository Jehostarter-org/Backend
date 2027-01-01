"""
Identity verification (KYC) for service providers and sellers.

The documents a person uploads are private: only they and staff reviewers
can open them, through short-lived signed links (see utils/media.py).
Nothing is approved automatically; a reviewer approves or rejects, and every
step is recorded in KycEvent.
"""
from django.conf import settings
from django.db import models
from ulid import ULID


def generate_ulid():
    return str(ULID())


SUBJECT_CHOICES = [('provider', 'Service provider'), ('seller', 'Seller')]

KYC_STATUS = [
    ('unverified', 'Not verified'),
    ('pending', 'Waiting for review'),
    ('verified', 'Verified'),
    ('rejected', 'Rejected'),
]

DOCUMENT_KINDS = [
    ('photo_id', 'Photo ID (passport, driver licence or national ID)'),
    ('selfie', 'Selfie holding the photo ID'),
    ('police_check', 'Police check (last 12 months)'),
    ('right_to_work', 'Proof of the right to work'),
    ('driver_licence', "Driver's licence"),
    ('service_document', 'Other document for a service'),
]


class KycDocument(models.Model):
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='kyc_documents')
    subject = models.CharField(max_length=10, choices=SUBJECT_CHOICES)
    provider_profile = models.ForeignKey('services.ServiceProviderProfile', on_delete=models.CASCADE,
                                         null=True, blank=True, related_name='kyc_documents')
    shop = models.ForeignKey('shops.Shop', on_delete=models.CASCADE, null=True, blank=True,
                             related_name='kyc_documents')
    kind = models.CharField(max_length=20, choices=DOCUMENT_KINDS)
    file = models.FileField(upload_to='kyc_documents/%Y/%m/')
    original_name = models.CharField(max_length=255, blank=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f'{self.get_kind_display()} for {self.subject} ({self.user_id})'


class KycEvent(models.Model):
    """History: every submission and decision."""
    ACTIONS = [
        ('submitted', 'Submitted for review'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('reset', 'Back to review after identity details changed'),
        ('paused', 'Paused: not verified in time'),
    ]
    id = models.CharField(primary_key=True, max_length=26, default=generate_ulid, editable=False)
    subject = models.CharField(max_length=10, choices=SUBJECT_CHOICES)
    provider_profile = models.ForeignKey('services.ServiceProviderProfile', on_delete=models.CASCADE,
                                         null=True, blank=True, related_name='kyc_events')
    shop = models.ForeignKey('shops.Shop', on_delete=models.CASCADE, null=True, blank=True,
                             related_name='kyc_events')
    action = models.CharField(max_length=10, choices=ACTIONS)
    reason = models.TextField(blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
