from django.core.management.base import BaseCommand

from notifications.scheduled import run_all


class Command(BaseCommand):
    help = (
        "Send timed notifications: membership ending soon or ended, listing boosts ending, "
        "and airport pickup reminders. Run every hour; each reminder is only sent once."
    )

    def handle(self, *args, **options):
        stats = run_all()
        self.stdout.write(self.style.SUCCESS(", ".join(f"{k}={v}" for k, v in stats.items())))
