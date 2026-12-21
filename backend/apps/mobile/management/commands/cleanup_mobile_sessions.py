from django.core.management.base import BaseCommand

from apps.mobile.cleanup import cleanup_mobile_sessions


class Command(BaseCommand):
    help = "Delete expired phone refresh passes and long-ended phone sessions (retention rules)."

    def handle(self, *args, **options):
        result = cleanup_mobile_sessions()
        self.stdout.write(f"Removed {result['refresh_rows']} refresh rows and {result['sessions']} sessions "
                          f"and {result['daily_totals']} old daily totals.")
