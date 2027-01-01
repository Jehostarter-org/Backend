import os

from django.db.models import Q
from rest_framework import permissions, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import rules, services
from .models import DOCUMENT_KINDS, KycDocument, KycEvent
from .permissions import IsKycReviewer

KIND_LABELS = dict(DOCUMENT_KINDS)
ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.heic', '.pdf'}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def _error(exc):
    return Response({'detail': exc.detail, 'code': exc.code, **exc.extra},
                    status=status.HTTP_404_NOT_FOUND if exc.code == 'not_found' else status.HTTP_400_BAD_REQUEST)


def _doc(d, request):
    return {
        'id': d.id, 'kind': d.kind, 'kind_label': KIND_LABELS.get(d.kind, d.kind),
        'name': d.original_name, 'uploaded_at': d.uploaded_at,
        'url': request.build_absolute_uri(d.file.url) if d.file else None,
    }


def _summary(subject, obj, request, *, for_reviewer=False):
    data = {
        'subject': subject,
        'id': str(obj.pk),
        'title': obj.name if subject == 'seller' else obj.get_service_type_display(),
        'service_type': getattr(obj, 'service_type', None),
        'status': obj.kyc_status,
        'reason': obj.kyc_reason,
        'submitted_at': obj.kyc_submitted_at,
        'reviewed_at': obj.kyc_reviewed_at,
        'deadline': obj.kyc_deadline,
        'required': [{'kind': k, 'label': KIND_LABELS[k]} for k in rules.required_documents(subject, obj)],
        'missing': rules.missing_documents(subject, obj),
        'documents': [_doc(d, request) for d in obj.kyc_documents.all()],
    }
    if subject == 'provider':
        data['offers_transport'] = obj.offers_transport
    if for_reviewer:
        owner = services.owner_of(subject, obj)
        data['applicant'] = {
            'id': owner.pk, 'name': owner.get_full_name() or owner.username, 'email': owner.email,
            'country': getattr(owner, 'current_country', ''),
        }
        if subject == 'provider':
            data['identity'] = {
                'first_name': obj.first_name, 'last_name': obj.last_name,
                'national_identity_number': obj.national_identity_number,
                'phone_number': obj.phone_number, 'city': obj.city, 'country_code': obj.country_code,
            }
        else:
            data['identity'] = {'shop_name': obj.name, 'city': obj.city, 'country_code': obj.country_code}
        data['history'] = [
            {'action': e.get_action_display(), 'reason': e.reason, 'at': e.created_at,
             'by': (e.actor.get_full_name() or e.actor.username) if e.actor else None}
            for e in KycEvent.objects.filter(**{('provider_profile' if subject == 'provider' else 'shop'): obj})
        ]
    return data


def _my_subjects(user):
    from services.models import ServiceProviderProfile
    from shops.models import Shop
    out = [('provider', p) for p in ServiceProviderProfile.objects.filter(user=user)]
    out += [('seller', s) for s in Shop.objects.filter(owner=user)]
    return out


class MyVerificationView(APIView):
    """GET /api/verification/me/ — my provider profiles and shop, with what is still needed."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response([_summary(s, o, request) for s, o in _my_subjects(request.user)])


class UploadDocumentView(APIView):
    """POST /api/verification/documents/ (multipart: subject, id, kind, file)."""
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        try:
            obj = services.get_subject(request.data.get('subject'), request.data.get('id'), user=request.user)
        except services.KycError as exc:
            return _error(exc)
        subject = request.data.get('subject')
        kind = request.data.get('kind')
        if kind not in KIND_LABELS:
            return Response({'detail': 'Unknown document type.', 'code': 'bad_kind'}, status=400)
        f = request.FILES.get('file')
        if not f:
            return Response({'detail': 'Choose a file to upload.', 'code': 'no_file'}, status=400)
        ext = os.path.splitext(f.name)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            return Response({'detail': 'Upload a photo (JPG, PNG, WEBP, HEIC) or a PDF.', 'code': 'bad_type'},
                            status=400)
        if f.size > MAX_UPLOAD_BYTES:
            return Response({'detail': 'The file is too big (10 MB at most).', 'code': 'too_big'}, status=400)
        if subject == 'provider' and 'offers_transport' in request.data:
            obj.offers_transport = str(request.data.get('offers_transport')).lower() in ('1', 'true', 'yes')
            obj.save(update_fields=['offers_transport'])

        # One current document per kind (except extra service documents).
        link = {'provider_profile' if subject == 'provider' else 'shop': obj}
        if kind != 'service_document':
            for old in KycDocument.objects.filter(kind=kind, **link):
                old.file.delete(save=False)
                old.delete()
        doc = KycDocument.objects.create(user=request.user, subject=subject, kind=kind, file=f,
                                         original_name=f.name[:255], **link)
        if kind in rules.IDENTITY_DOCUMENT_KINDS:
            services.back_to_review(subject, obj, actor=request.user)
        return Response({'document': _doc(doc, request),
                         'verification': _summary(subject, obj, request)}, status=201)


class DeleteDocumentView(APIView):
    """DELETE /api/verification/documents/<id>/ — only before the check is verified."""
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, pk):
        doc = KycDocument.objects.filter(pk=pk, user=request.user).first()
        if doc is None:
            return Response({'detail': 'Not found.'}, status=404)
        obj = doc.provider_profile or doc.shop
        if obj.kyc_status in ('pending', 'verified'):
            return Response({'detail': "Documents can't be removed while they're being reviewed or after "
                                       "approval. Upload a new one to replace it.", 'code': 'locked'}, status=400)
        doc.file.delete(save=False)
        doc.delete()
        return Response(status=204)


class SubmitVerificationView(APIView):
    """POST /api/verification/submit/ {subject, id}"""
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def post(self, request):
        subject = request.data.get('subject')
        try:
            obj = services.get_subject(subject, request.data.get('id'), user=request.user)
            services.submit(subject, obj, request.user)
        except services.KycError as exc:
            return _error(exc)
        return Response(_summary(subject, obj, request))


# ── reviewers ────────────────────────────────────────────────────────────────

class ReviewQueueView(APIView):
    """GET /api/verification/queue/?status=pending&subject=provider|seller&q=…"""
    permission_classes = [IsKycReviewer]

    def get(self, request):
        from services.models import ServiceProviderProfile
        from shops.models import Shop
        wanted = request.query_params.get('status') or 'pending'
        subject = request.query_params.get('subject')
        q = (request.query_params.get('q') or '').strip()
        rows = []
        if subject in (None, '', 'provider'):
            qs = ServiceProviderProfile.objects.select_related('user').filter(kyc_status=wanted)
            if q:
                qs = qs.filter(Q(user__email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q))
            rows += [('provider', o, o.user) for o in qs[:200]]
        if subject in (None, '', 'seller'):
            qs = Shop.objects.select_related('owner').filter(kyc_status=wanted)
            if q:
                qs = qs.filter(Q(owner__email__icontains=q) | Q(name__icontains=q))
            rows += [('seller', o, o.owner) for o in qs[:200]]
        rows.sort(key=lambda r: (r[1].kyc_submitted_at is None, r[1].kyc_submitted_at))
        return Response([{
            'subject': s, 'id': str(o.pk),
            'title': o.name if s == 'seller' else o.get_service_type_display(),
            'applicant': u.get_full_name() or u.username, 'email': u.email,
            'status': o.kyc_status, 'submitted_at': o.kyc_submitted_at, 'deadline': o.kyc_deadline,
            'document_count': o.kyc_documents.count(),
        } for s, o, u in rows])


class ReviewCountsView(APIView):
    permission_classes = [IsKycReviewer]

    def get(self, request):
        from memberships.models import EligibilityCheck
        from services.models import ServiceProviderProfile
        from shops.models import Order, Shop
        return Response({
            'providers_pending': ServiceProviderProfile.objects.filter(kyc_status='pending').count(),
            'sellers_pending': Shop.objects.filter(kyc_status='pending').count(),
            'eligibility_pending': EligibilityCheck.objects.filter(status='pending').count(),
            'orders_pending': Order.objects.filter(status='pending', payment_type='installment').count(),
        })


class ReviewDetailView(APIView):
    """GET /api/verification/queue/<subject>/<id>/"""
    permission_classes = [IsKycReviewer]

    def get(self, request, subject, pk):
        try:
            obj = services.get_subject(subject, pk)
        except services.KycError as exc:
            return _error(exc)
        return Response(_summary(subject, obj, request, for_reviewer=True))


class ReviewDecisionView(APIView):
    """POST /api/verification/queue/<subject>/<id>/decide/ {action: approve|reject, reason}"""
    permission_classes = [IsKycReviewer]

    def post(self, request, subject, pk):
        action = request.data.get('action')
        try:
            obj = services.get_subject(subject, pk)
            if services.owner_of(subject, obj) == request.user:
                return Response({'detail': "You can't review your own verification.", 'code': 'own_review'},
                                status=403)
            if action == 'approve':
                services.approve(subject, obj, request.user)
            elif action == 'reject':
                services.reject(subject, obj, request.user, request.data.get('reason'))
            else:
                return Response({'detail': 'Use "approve" or "reject".', 'code': 'bad_action'}, status=400)
        except services.KycError as exc:
            return _error(exc)
        return Response(_summary(subject, obj, request, for_reviewer=True))
