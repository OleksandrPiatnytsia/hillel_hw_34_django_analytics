"""Bring the bookstore's old orders into Analytics (once, by hand).

    python manage.py backfill_orders                              every order
    python manage.py backfill_orders --from 2026-01-01 --to 2026-11-19
    python manage.py backfill_orders --page-size 500

In Docker: docker compose exec consumer python manage.py backfill_orders
(the consumer container reaches the bookstore at BOOKSTORE_API_URL).
Safe to run again: the orders are updated, never doubled. The logic is in
sales/backfill.py.
"""

from django.core.management.base import BaseCommand, CommandError

from reports.days import parse_day
from sales.backfill import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    BackfillError,
    BookstoreClient,
    backfill,
)


def page_size(text):
    value = int(text)
    if not 1 <= value <= MAX_PAGE_SIZE:
        raise ValueError(f"must be 1..{MAX_PAGE_SIZE}")
    return value


class Command(BaseCommand):
    help = "Load the bookstore's orders through its REST API and rebuild the report days."

    def add_arguments(self, parser):
        parser.add_argument(
            "--from", dest="first", type=parse_day, help="Orders created from YYYY-MM-DD"
        )
        parser.add_argument(
            "--to", dest="last", type=parse_day, help="Orders created up to YYYY-MM-DD"
        )
        parser.add_argument(
            "--page-size",
            type=page_size,
            default=DEFAULT_PAGE_SIZE,
            help=f"Orders per request, 1..{MAX_PAGE_SIZE} (default {DEFAULT_PAGE_SIZE})",
        )

    def handle(self, *args, first=None, last=None, page_size=DEFAULT_PAGE_SIZE, **options):
        if first and last and first > last:
            raise CommandError("--from must not be later than --to")

        client = BookstoreClient()
        self.stdout.write(f"Reading the orders from {client.base_url} ...")
        try:
            result = backfill(client, first, last, page_size, report=self.stdout.write)
        except BackfillError as error:
            # What was applied before the error stays (each order in its own
            # transaction) and its days are marked dirty: run the command
            # again after the fix, nothing is doubled
            raise CommandError(str(error)) from error

        days = result.rebuilt_days
        rebuilt = f"{len(days)} day(s) rebuilt: {days[0]} .. {days[-1]}" if days else "no days"
        style = self.style.WARNING if result.skipped else self.style.SUCCESS
        self.stdout.write(
            style(
                f"Done: {result.applied} order(s) applied, {result.skipped} skipped "
                f"(see the log), {rebuilt}"
            )
        )
