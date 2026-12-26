from collections import Counter
from contextlib import nullcontext

from django.core.management.base import BaseCommand, CommandError
from django.core.exceptions import ObjectDoesNotExist

from icosa.localization import History, batch_path, timestamp, write_json, writer_lock
from icosa.models.format import ExternalResourceLocalizeException


class Command(BaseCommand):
    help = """Restore format and resource metadata from one localization batch.
    Closes the batch to pending jobs and retries. Never deletes stored files.
    Later edits are reported as conflicts and left untouched."""

    def add_arguments(self, parser):
        parser.add_argument("--batch-id", required=True, help="Batch ID printed by localize_external_formats")
        parser.add_argument("--dry-run", action="store_true", help="Inspect without closing or changing the batch")

    def handle(self, *args, **options):
        batch = batch_path(options["batch_id"])
        dry_run = options["dry_run"]
        counts = Counter()
        with nullcontext() if dry_run else writer_lock(batch, undo=True):
            closed = batch / "closed.json"
            if not dry_run and not closed.exists():
                # Workers check this under the same lock, including delayed retries.
                write_json(closed, {"closed_at": timestamp()})
            for path in sorted(batch.glob("format-*.json")):
                try:
                    history = History(batch, int(path.stem.removeprefix("format-")))
                    if history.undo(dry_run):
                        counts["restored"] += 1
                        verb = "Would restore" if dry_run else "Restored"
                        self.stdout.write(f"{verb} format {history.format_id} of asset {history.data['asset_id']}")
                    else:
                        status = history.data["status"]
                        counts[status] += 1
                        self.stdout.write(f"Skipping format {history.format_id} ({status})")
                except (ObjectDoesNotExist, ExternalResourceLocalizeException) as exc:
                    counts["conflicts"] += 1
                    self.stderr.write(f"Conflict in {path.name}: {exc}")
        verb = "Would restore" if dry_run else "Restored"
        self.stdout.write(f"{verb} {counts['restored']} formats. Skipped {sum(counts.values()) - counts['restored']}.")
        if counts["conflicts"]:
            raise CommandError(f"{counts['conflicts']} conflicts. Review the records before retrying.")
