"""Which documents each kind of applicant must upload before they can be reviewed."""

# Basic chaperone services (decided 1 January 2027). Specialist services may
# add their own documents later.
CHAPERONE_DOCS = ['photo_id', 'selfie', 'police_check', 'right_to_work']
DEFAULT_PROVIDER_DOCS = ['photo_id', 'selfie']
SELLER_DOCS = ['photo_id', 'selfie']

# Identity details whose change sends a verified person back to review.
PROVIDER_IDENTITY_FIELDS = ('first_name', 'last_name', 'national_identity_number')
IDENTITY_DOCUMENT_KINDS = ('photo_id', 'selfie')

GRACE_DAYS = 14
REMINDER_DAYS_BEFORE = 3


def required_documents(subject, obj):
    if subject == 'seller':
        return list(SELLER_DOCS)
    if obj.service_type == 'chaperone':
        docs = list(CHAPERONE_DOCS)
        if getattr(obj, 'offers_transport', False):
            docs.append('driver_licence')
        return docs
    # Drivers already upload their licence and vehicle photos on their profile.
    return list(DEFAULT_PROVIDER_DOCS)


def uploaded_kinds(subject, obj):
    return set(obj.kyc_documents.values_list('kind', flat=True))


def missing_documents(subject, obj):
    have = uploaded_kinds(subject, obj)
    return [k for k in required_documents(subject, obj) if k not in have]
