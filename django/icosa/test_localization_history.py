from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.db import OperationalError, transaction
from django.test import TestCase, TransactionTestCase, override_settings

from icosa.localization import History, new_batch, writer_lock
from icosa.models import Asset, AssetOwner, Format, Resource
from icosa.models.helpers import download_to_tempfile
from icosa.tasks import localize_format, queue_localize_format


class LocalizationFixture:
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(
            CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
        ))
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.history = directory / "batches"
        self.enterContext(override_settings(LOCALIZATION_HISTORY_DIR=self.history))
        self.storage = FileSystemStorage(location=directory / "media")
        self.enterContext(patch.object(Resource._meta.get_field("file"), "storage", self.storage))
        self.download = self.enterContext(patch(
            "icosa.models.format.download_to_tempfile", side_effect=lambda url: BytesIO(b"content")
        ))
        cache.set("config_EXTERNAL_MEDIA_CORS_ALLOW_LIST", "")
        self.addCleanup(cache.clear)
        owner = AssetOwner.objects.create(url="owner", displayname="Owner")
        self.asset = Asset.objects.create(owner=owner, url="example", name="Example")
        self.root = Resource.objects.create(asset=self.asset, external_url="https://example.org/model.gltf")
        self.fmt = Format.objects.create(
            asset=self.asset, format_type="GLTF2", root_resource=self.root,
            zip_archive_url="https://example.org/archive.zip", is_preferred_for_gallery_viewer=True,
        )
        self.buffer = Resource.objects.create(
            asset=self.asset, format=self.fmt, external_url="https://example.org/model.bin", uploaded_file_path="old.bin"
        )
        self.output = StringIO()

    def localize(self, *args):
        call_command(
            "localize_external_formats", "--all-assets", "--all-formats", *args, stdout=self.output, stderr=self.output
        )

    def batch(self):
        return next(path for path in self.history.iterdir() if path.is_dir())

    def record(self):
        return History(self.batch(), self.fmt.pk)

    def undo(self, *args):
        call_command("undo_external_localization", "--batch-id", self.batch().name, *args,
                     stdout=self.output, stderr=self.output)

    def state(self):
        self.asset.refresh_from_db()
        self.fmt.refresh_from_db()
        return (list(Resource.objects.order_by("pk").values()), self.fmt.zip_archive_url, self.asset.is_viewer_compatible)


class LocalizationCommitTests(LocalizationFixture, TransactionTestCase):
    # TestCase wraps tests in a transaction, which would hide the real commit.
    def test_lost_commit_acknowledgement_keeps_files_for_retry_and_undo(self):
        original = self.state()
        batch = new_batch()
        connection = transaction.get_connection()
        commit = connection.commit

        def lose_acknowledgement():
            commit()
            raise OperationalError("lost commit acknowledgement")

        with patch.object(connection, "commit", side_effect=lose_acknowledgement):
            with self.assertRaisesRegex(OperationalError, "lost commit acknowledgement"):
                localize_format(self.fmt.pk, batch.name)

        record = self.record().data
        self.assertEqual(record["status"], "prepared")
        paths = set(Resource.objects.values_list("file", flat=True))
        self.assertEqual(paths, set(record["uploaded_files"]))
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(self.storage.exists(path) for path in paths))
        self.assertEqual(localize_format(self.fmt.pk, batch.name), 0)
        self.assertEqual(self.record().data["status"], "succeeded")
        self.assertEqual(self.download.call_count, 2)
        self.undo()
        self.assertEqual(self.state(), original)

    def test_failed_commit_keeps_rollback_uploads_identifiable_after_retry(self):
        original = self.state()
        batch = new_batch()
        with patch.object(transaction.get_connection(), "commit", side_effect=OperationalError("commit failed")):
            with self.assertRaisesRegex(OperationalError, "commit failed"):
                localize_format(self.fmt.pk, batch.name)

        self.assertEqual(self.state(), original)
        record = self.record().data
        self.assertEqual(record["status"], "prepared")
        retained = record["uploaded_files"]
        self.assertEqual(len(retained), 2)
        self.assertTrue(all(self.storage.exists(path) for path in retained))
        self.assertEqual(localize_format(self.fmt.pk, batch.name), 2)
        retried = self.record().data
        self.assertEqual(retried["status"], "succeeded")
        self.assertEqual(retried["retained_uploads"], retained)
        self.assertTrue(set(retained).isdisjoint(retried["uploaded_files"]))
        self.undo()
        self.assertEqual(self.state(), original)


class LocalizationHistoryTests(LocalizationFixture, TestCase):
    def test_round_trip_download_and_dry_runs(self):
        original = self.state()
        self.localize("--dry-run")
        self.assertFalse(self.history.exists())
        self.localize("--foreground")
        localized = self.state()
        self.assertTrue(self.asset.is_viewer_compatible)
        self.assertIsNone(self.fmt.zip_archive_url)
        self.assertTrue(self.fmt.is_cors_allowed)
        record = self.record()
        self.assertEqual(record.data["status"], "succeeded")
        self.assertEqual(len(record.data["uploaded_files"]), 2)
        self.assertEqual(record.data["linked_files"], [])
        self.assertFalse(record.data["compatible_before"])
        self.assertTrue(record.data["compatible_after"])
        self.assertIn(self.batch().name, self.output.getvalue())
        self.undo("--dry-run")
        self.assertEqual(self.state(), localized)
        self.assertEqual(self.record().data, record.data)
        self.assertFalse((self.batch() / "closed.json").exists())
        self.undo()
        self.assertEqual(self.state(), original)
        self.assertFalse(self.fmt.is_cors_allowed)
        self.assertEqual(self.record().data["status"], "undone")
        self.assertTrue(all(self.storage.exists(path) for path in record.data["uploaded_files"]))
        self.undo()
        self.assertEqual(self.state(), original)

    def test_relink_restores_local_root_url_and_existing_paths(self):
        self.root.file = "poly/A/model_(GLTFupdated).gltf"
        self.root.save()
        Resource.objects.create(format=self.fmt, file="poly/A/textures/a.png")
        self.storage.save("poly/A/model.bin", ContentFile(b"existing"))
        original = self.state()
        self.localize("--foreground")
        self.assertEqual(self.record().data["uploaded_files"], [])
        self.assertEqual(self.record().data["linked_files"], ["poly/A/model.bin"])
        self.undo()
        self.assertEqual(self.state(), original)
        self.assertTrue(self.storage.exists("poly/A/model.bin"))
        self.download.assert_not_called()

    def test_queue_and_delayed_retry_share_batch_and_cannot_reapply_after_undo(self):
        original = self.state()
        with patch("icosa.management.commands.localize_external_formats.queue_localize_format") as enqueue:
            self.localize()
        self.assertEqual(self.record().data["status"], "pending")
        enqueue.assert_called_once_with(self.fmt.pk, self.batch().name)
        queue_localize_format.call_local(*enqueue.call_args.args)
        self.assertEqual(self.record().data["status"], "succeeded")
        self.undo()
        queue_localize_format.call_local(*enqueue.call_args.args)
        self.assertEqual(self.state(), original)
        self.assertEqual(self.download.call_count, 2)

    def test_close_before_worker_starts(self):
        with patch("icosa.management.commands.localize_external_formats.queue_localize_format") as enqueue:
            self.localize()
        self.undo()
        queue_localize_format.call_local(*enqueue.call_args.args)
        self.download.assert_not_called()

    def test_later_edit_refused_without_partially_restoring_format(self):
        self.localize("--foreground")
        Resource.objects.filter(pk=self.buffer.pk).update(uploaded_file_path="user/edit.bin")
        edited = self.state()
        for args in (["--dry-run"], []):
            with self.assertRaisesRegex(CommandError, "conflicts"):
                self.undo(*args)
            self.assertEqual(self.state(), edited)
            self.assertEqual(self.record().data["status"], "succeeded")

    def test_missing_resource_refused(self):
        self.localize("--foreground")
        self.buffer.delete()
        with self.assertRaisesRegex(CommandError, "conflicts"):
            self.undo()

    def test_failed_download_record_and_no_changes(self):
        self.download.side_effect = OSError("download failed")
        original = self.state()
        with self.assertRaises(CommandError):
            self.localize("--foreground")
        self.assertEqual(self.record().data["status"], "failed")
        self.assertIn("download failed", self.record().data["error"])
        self.undo()
        self.assertEqual(self.state(), original)

    def test_error_page_in_any_resource_preserves_entire_format(self):
        self.download.side_effect = download_to_tempfile
        original = self.state()

        def respond(url, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.raw = BytesIO(b"<html>Unavailable</html>" if url.endswith(".gltf") else b"buffer")
            return response

        with patch("icosa.models.helpers.requests.get", side_effect=respond), self.assertRaises(CommandError):
            self.localize("--foreground")
        self.assertEqual(self.state(), original)
        self.assertEqual(self.record().data["status"], "failed")
        self.assertFalse(any(p.is_file() for p in Path(self.storage.location).rglob("*")))

    def test_failed_history_write_rolls_back_db_and_uploads(self):
        from icosa.localization import write_json

        def fail_prepare(path, data):
            if data.get("status") == "prepared":
                raise OSError("history disk full")
            write_json(path, data)

        original = self.state()
        with patch("icosa.localization.write_json", side_effect=fail_prepare), self.assertRaises(CommandError):
            self.localize("--foreground")
        self.assertEqual(self.state(), original)
        self.assertEqual(self.record().data["status"], "failed")
        self.assertFalse(any(p.is_file() for p in Path(self.storage.location).rglob("*")))

    def test_crash_after_commit_can_be_undone(self):
        original = self.state()
        with patch("icosa.models.format.clear_cors_cache", side_effect=RuntimeError("offline")):
            with self.assertRaises(CommandError):
                self.localize("--foreground")
        self.assertEqual(self.record().data["status"], "prepared")
        self.assertNotEqual(self.state(), original)
        self.undo()
        self.assertEqual(self.state(), original)

    def test_wrong_id_and_busy_writer_refused(self):
        with self.assertRaises(CommandError):
            call_command("undo_external_localization", "--batch-id", "../")
        batch = new_batch()
        with writer_lock(batch), self.assertRaisesRegex(CommandError, "busy"):
            self.undo()
        self.assertFalse((batch / "closed.json").exists())

    def test_partial_batch_restores_unedited_formats_only(self):
        other = Resource.objects.create(asset=self.asset, external_url="https://example.org/model.blocks")
        fmt = Format.objects.create(asset=self.asset, format_type="BLOCKS", root_resource=other)
        self.localize("--foreground")
        Format.objects.filter(pk=self.fmt.pk).update(zip_archive_url="https://example.org/later.zip")
        with self.assertRaisesRegex(CommandError, "1 conflicts"):
            self.undo()
        self.fmt.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.fmt.zip_archive_url, "https://example.org/later.zip")
        self.assertEqual(other.external_url, "https://example.org/model.blocks")
        self.assertEqual(History(self.batch(), fmt.pk).data["status"], "undone")

    def test_undo_restores_visible_import_even_when_strict_check_disagrees(self):
        self.root.file = "poly/A/model_(GLTFupdated).gltf"
        self.root.save()
        self.storage.save("poly/A/model.bin", ContentFile(b"existing"))
        self.asset.save(bypass_moderation_logging=True)
        original = self.state()
        self.assertTrue(self.asset.is_viewer_compatible)
        self.localize("--foreground")
        self.assertFalse(self.record().data["calculated_before"])
        self.undo()
        self.assertEqual(self.state(), original)

    def test_undo_preserves_a_later_compatibility_edit(self):
        Asset.objects.filter(pk=self.asset.pk).update(is_viewer_compatible=True)
        self.localize("--foreground")
        Asset.objects.filter(pk=self.asset.pk).update(is_viewer_compatible=False)
        self.undo()
        self.asset.refresh_from_db()
        self.assertFalse(self.asset.is_viewer_compatible)

    def test_undo_respects_a_new_preferred_format(self):
        self.localize("--foreground")
        self.fmt.is_preferred_for_gallery_viewer = False
        self.fmt.save(update_fields=["is_preferred_for_gallery_viewer"])
        other = Resource.objects.create(asset=self.asset, file="poly/A/new.glb")
        Format.objects.create(
            asset=self.asset, format_type="GLB", root_resource=other, is_preferred_for_gallery_viewer=True,
        )
        self.undo()
        self.asset.refresh_from_db()
        self.assertTrue(self.asset.is_viewer_compatible)

    def test_nonpreferred_format_cannot_override_another_formats_undo(self):
        Asset.objects.filter(pk=self.asset.pk).update(is_viewer_compatible=True)
        other = Resource.objects.create(asset=self.asset, external_url="https://example.org/model.blocks")
        fmt = Format.objects.create(asset=self.asset, format_type="BLOCKS", root_resource=other)
        original = self.state()
        self.localize("--foreground")
        self.assertIsNone(History(self.batch(), fmt.pk).data["calculated_before"])
        self.undo()
        self.assertEqual(self.state(), original)

    def test_older_history_without_calculated_flag_still_undoes(self):
        original = self.state()
        self.localize("--foreground")
        record = self.record()
        del record.data["calculated_before"]
        record.save("succeeded")
        self.undo()
        self.assertEqual(self.state(), original)

    def test_undo_recalculates_compatibility_without_clobbering_unrelated_edits(self):
        self.localize("--foreground")
        Asset.objects.filter(pk=self.asset.pk).update(name="Edited")
        cache.set("config_EXTERNAL_MEDIA_CORS_ALLOW_LIST", "example.org")
        self.undo()
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.name, "Edited")
        self.assertTrue(self.asset.is_viewer_compatible)

    def test_interrupted_undo_can_finish_after_cache_recovers(self):
        original = self.state()
        self.localize("--foreground")
        with patch("icosa.localization.clear_cors_cache", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                self.undo()
        self.assertEqual(self.state(), original)
        self.assertEqual(self.record().data["status"], "undoing")
        self.undo()
        self.assertEqual(self.record().data["status"], "undone")
        self.assertEqual(self.state(), original)

    def test_concurrent_change_during_download_is_preserved(self):
        def edit(url):
            Resource.objects.filter(pk=self.buffer.pk).update(external_url="https://example.org/new.bin")
            return BytesIO(b"new content")

        self.download.side_effect = edit
        with self.assertRaises(CommandError):
            self.localize("--foreground")
        self.buffer.refresh_from_db()
        self.assertEqual(self.buffer.external_url, "https://example.org/new.bin")
        self.assertFalse(self.buffer.file)
        self.assertEqual(self.record().data["status"], "failed")
        self.assertFalse(any(p.is_file() for p in Path(self.storage.location).rglob("*")))
