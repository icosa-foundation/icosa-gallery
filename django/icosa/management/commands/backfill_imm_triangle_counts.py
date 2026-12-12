from itertools import islice

from django.core.management.base import BaseCommand, CommandError

from icosa.helpers.backfill_imm import backfill_imm_triangle_counts, missing_imm_formats


class Command(BaseCommand):
    help = "Fill missing IMM format triangle counts from Performa and refresh asset counts."

    def add_arguments(self, parser):
        parser.add_argument("--background", action="store_true", help="Queue batches using Huey.")
        parser.add_argument("--batch-size", type=int, default=100, help="Formats per batch (default: 100).")
        parser.add_argument("--after-id", type=int, default=0, help="Resume after this format primary key.")
        parser.add_argument("--limit", type=int, help="Maximum number of formats to inspect.")
        parser.add_argument("--dry-run", action="store_true", help="Inspect counts without updating the database.")
        parser.add_argument("--verbose", action="store_true", help="Print per-format results in foreground mode.")

    def handle(self, *args, **options):
        if options["batch_size"] < 1 or options["after_id"] < 0:
            raise CommandError("--batch-size must be positive and --after-id must be nonnegative.")
        if options["limit"] is not None and options["limit"] < 1:
            raise CommandError("--limit must be positive.")
        formats = missing_imm_formats().filter(pk__gt=options["after_id"]).order_by("pk")
        ids = formats.values_list("pk", flat=True)
        if options["limit"] is not None:
            ids = ids[:options["limit"]]
        iterator = ids.iterator(chunk_size=options["batch_size"])
        total = batches = 0
        while batch := list(islice(iterator, options["batch_size"])):
            if options["background"]:
                from icosa.tasks import queue_backfill_imm_triangle_counts

                queue_backfill_imm_triangle_counts(batch, dry_run=options["dry_run"])
            else:
                stats = backfill_imm_triangle_counts(batch, dry_run=options["dry_run"], verbose=options["verbose"])
                self.stdout.write(f"Batch ending at format {batch[-1]}: {stats}")
            total += len(batch)
            batches += 1
        action = "Queued" if options["background"] else "Inspected"
        self.stdout.write(f"{action} {total} formats in {batches} batches.")
