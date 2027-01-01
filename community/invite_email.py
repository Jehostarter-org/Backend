"""Email a community invitation (HTML + plain text)."""
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone

INVITE_DAYS = 7


def send_invite_email(invite, inviter, invite_url: str) -> None:
    """Send the invitation. Raises on failure so the caller can report it."""
    context = {
        'inviter': inviter.get_full_name() or inviter.username,
        'community_name': invite.community.name,
        'invite_url': invite_url,
        'expiry_days': INVITE_DAYS,
        'year': timezone.now().year,
    }
    text_body = (
        f"Hi,\n\n"
        f"{context['inviter']} has invited you to join '{context['community_name']}' on Jehostarter.\n\n"
        f"Open this link to accept (you'll need to be signed in):\n{invite_url}\n\n"
        f"This invitation expires in {INVITE_DAYS} days. If you don't want to join, you can ignore this email.\n"
    )
    msg = EmailMultiAlternatives(
        f"You're invited to join {context['community_name']} on Jehostarter",
        text_body, settings.DEFAULT_FROM_EMAIL, [invite.email],
    )
    msg.attach_alternative(render_to_string('community/email/invite.html', context), 'text/html')
    msg.send(fail_silently=False)
