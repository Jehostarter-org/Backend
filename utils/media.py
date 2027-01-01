"""
Uploaded-file storage and serving.

Identity and other private uploads (documents, licences, plate photos, chat
attachments, inspection reports) are only served with a signed, expiring
link. The link is added by the storage's url(), so whoever the API already
lets see a file (its owner, the people in a chat, staff) gets a working link,
while a bare or guessed /media/ address is refused. Public images (avatars,
listing photos, shop logos, vehicle photos) are served as before.

New uploads also get random file names, so addresses can't be guessed.
"""
import os
import posixpath
import uuid
from urllib.parse import quote

from django.conf import settings
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.http import Http404
from django.views.static import serve

PRIVATE_MEDIA_PREFIXES = (
    'eligibility_documents/',
    'kyc_documents/',
    'driver_licenses/',
    'plate_photos/',
    'shop_documents/',
    'inspection_reports/',
    'messaging/',
    'community_attachments/',
)

# How long a signed link works. API responses are refetched far more often.
MEDIA_LINK_MAX_AGE = 6 * 60 * 60
_SALT = 'jehostarter.media'


def is_private(name: str) -> bool:
    name = name.lstrip('/')
    return name.startswith(PRIVATE_MEDIA_PREFIXES)


def _signer():
    return signing.TimestampSigner(salt=_SALT)


def media_token(name: str) -> str:
    """The 'timestamp:signature' part of a signed link for this file."""
    return _signer().sign(name)[len(name) + 1:]


def valid_token(name: str, token: str) -> bool:
    if not token:
        return False
    try:
        return _signer().unsign(f'{name}:{token}', max_age=MEDIA_LINK_MAX_AGE) == name
    except signing.BadSignature:
        return False


class SignedMediaStorage(FileSystemStorage):
    def url(self, name):
        url = super().url(name)
        if name and is_private(name):
            url = f'{url}?t={quote(media_token(name))}'
        return url

    def generate_filename(self, filename):
        filename = super().generate_filename(filename)
        dirname, basename = posixpath.split(filename)
        ext = os.path.splitext(basename)[1].lower()[:10]
        return posixpath.join(dirname, f'{uuid.uuid4().hex}{ext}')


def serve_media(request, path):
    """Serve /media/<path>; private files need a valid signed link."""
    name = posixpath.normpath(path).lstrip('/')
    if name.startswith('..'):
        raise Http404
    if is_private(name) and not valid_token(name, request.GET.get('t', '')):
        # 404, not 403, so the response doesn't confirm a file exists.
        raise Http404
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    if is_private(name):
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
    return response
