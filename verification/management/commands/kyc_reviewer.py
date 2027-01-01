from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError

from verification.permissions import REVIEWER_GROUP


class Command(BaseCommand):
    help = "Add, remove or list KYC reviewers: kyc_reviewer add|remove <email>, or kyc_reviewer list"

    def add_arguments(self, parser):
        parser.add_argument('action', choices=['add', 'remove', 'list'])
        parser.add_argument('email', nargs='?')

    def handle(self, action, email=None, **opts):
        group, _ = Group.objects.get_or_create(name=REVIEWER_GROUP)
        if action == 'list':
            for u in group.user_set.all():
                self.stdout.write(u.email)
            return
        if not email:
            raise CommandError('Give the email address.')
        user = get_user_model().objects.filter(email__iexact=email).first()
        if not user:
            raise CommandError(f'No user with email {email}.')
        (group.user_set.add if action == 'add' else group.user_set.remove)(user)
        self.stdout.write(self.style.SUCCESS(f'{action}: {user.email}'))
