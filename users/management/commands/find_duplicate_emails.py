"""
List accounts that share an email address (ignoring capital letters).

Read-only: it changes nothing. Emails must be unique before migration
users.0006 can add the database rule that enforces it, so run this first,
then give each extra account a different email in Django admin.

    python manage.py find_duplicate_emails
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Count
from django.db.models.functions import Lower


class Command(BaseCommand):
    help = 'List accounts that share an email address (read-only).'

    def handle(self, *args, **options):
        User = get_user_model()
        dupes = (
            User.objects.exclude(email='')
            .annotate(e=Lower('email')).values('e')
            .annotate(n=Count('id')).filter(n__gt=1)
            .order_by('e')
        )
        if not dupes:
            self.stdout.write(self.style.SUCCESS('No duplicate emails.'))
            return

        for row in dupes:
            self.stdout.write(f"\n{row['e']}  ({row['n']} accounts)")
            for u in User.objects.filter(email__iexact=row['e']).order_by('created_at'):
                last_login = f'{u.last_login:%Y-%m-%d}' if u.last_login else 'never'
                self.stdout.write(
                    f"  id={u.pk}  username={u.username}  created={u.created_at:%Y-%m-%d}  last_login={last_login}"
                )
                self.stdout.write(
                    f"      active={u.is_active}  staff={u.is_staff}  verified={getattr(u, 'is_verified', '-')}  "
                    f"group_messages={u.community_messages.count()}  posts={u.posts.count()}"
                )
        self.stdout.write(
            '\nKeep the account the person actually uses. Give the other one a '
            'different email in Django admin (e.g. add "+old"), then deploy again.'
        )
