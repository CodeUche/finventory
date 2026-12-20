from django.core.management.base import BaseCommand, CommandError

from apps.authentication.models import User
from apps.mobile.account import cancel_deletion


class Command(BaseCommand):
    help = "Support: reopen an account that asked to be deleted and is still inside its 30 days."

    def add_arguments(self, parser):
        parser.add_argument("email")

    def handle(self, *args, email, **options):
        user = User.objects.filter(email__iexact=email).first()
        if user is None or not cancel_deletion(user):
            raise CommandError("No pending deletion for that email.")
        self.stdout.write("Deletion cancelled. The person can sign in again.")
