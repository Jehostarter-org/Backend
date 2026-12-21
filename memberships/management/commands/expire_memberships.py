from django.core.management.base import BaseCommand

from memberships.services import expire_memberships


class Command(BaseCommand):
    help = (
        "Switch off memberships whose expiry date has passed. Run once a day. "
        "Access is already correct without it (an expired membership never counts as "
        "active); this keeps the is_active flag tidy for the admin and reports."
    )

    def handle(self, *args, **options):
        count = expire_memberships()
        self.stdout.write(self.style.SUCCESS(f"Expired {count} membership(s)."))
