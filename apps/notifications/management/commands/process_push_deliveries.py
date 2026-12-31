import json

from django.core.management.base import BaseCommand

from apps.notifications.delivery import maintain_push_deliveries


class Command(BaseCommand):
    help = "Send due push retries and check Expo receipts without replaying successful deliveries."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=500)

    def handle(self, *args, **options):
        limit = max(1, min(options["limit"], 1000))
        self.stdout.write(json.dumps(maintain_push_deliveries(limit=limit)))
