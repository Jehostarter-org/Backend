from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = ("Apply the Privacy Policy retention periods: anonymise accounts closed over 90 days ago, "
            "delete ID documents 2 years after an account closes and documents from rejected "
            "applications after 90 days. Run once a day.")

    def handle(self, *args, **options):
        from utils.data_retention import apply_data_retention
        stats = apply_data_retention()
        self.stdout.write(
            f"Data retention: {stats.accounts_anonymised} accounts anonymised, "
            f"{stats.documents_deleted} documents deleted, {stats.images_cleared} images cleared, "
            f"{len(stats.errors)} errors")
        for err in stats.errors:
            self.stderr.write(err)
