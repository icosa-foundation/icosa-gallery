from io import StringIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from icosa.management.app_defaults import app_default_formats
from icosa.model_mixins import MOD_REPORTED
from icosa.models import Asset, Format, Resource


COMMAND = "icosa.management.commands.localize_external_formats"


class AppDefaultsTests(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(LOCALIZATION_HISTORY_DIR=directory))

    def make_format(self, name, kind="GLTF2", local=False, **kwargs):
        fields = dict(visibility="PUBLIC", license="CREATIVE_COMMONS_0", triangle_count=100, curated=True)
        fields.update(kwargs)
        asset = Asset.objects.create(name=name, url=name, **{f"has_{kind.lower()}": True}, **fields)
        root = Resource.objects.create(
            asset=asset, file=name if local else "", external_url=f"https://web.archive.org/{name}"
        )
        return Format.objects.create(asset=asset, format_type=kind, root_resource=root)

    def selected(self, app="both", screens=1):
        return [pk for pk, url, kind in app_default_formats(app, screens)]

    def test_only_public_remixable_visible_assets_in_app_ranges(self):
        for i, fields in enumerate((
            {"visibility": "PRIVATE"}, {"visibility": "UNLISTED"}, {"license": "ALL_RIGHTS_RESERVED"},
            {"license": "CREATIVE_COMMONS_BY_ND_4_0"}, {"triangle_count": 0}, {"triangle_count": 80001},
            {"has_tilt": True},
        )):
            self.make_format(f"hidden{i}", **fields)
        reported = self.make_format("reported")
        Asset.objects.filter(pk=reported.asset_id).update(moderation_state=MOD_REPORTED)
        self.make_format("large", "BLOCKS", triangle_count=9001)
        model = self.make_format("model", triangle_count=80000)
        blocks = self.make_format("blocks", "BLOCKS", triangle_count=9000)
        self.assertEqual(self.selected(), [model.pk, blocks.pk])

    def test_models_count_six_per_screen_before_skipping_local_files(self):
        models = [self.make_format(str(i), rank=i, local=i > 0) for i in range(7)]
        self.assertEqual(self.selected("open-brush"), [])
        self.assertEqual(self.selected("open-brush", 2), [models[0].pk])
        # Fresh ranks change the featured list without changing the title sort.
        Asset.objects.filter(pk=models[0].asset_id).update(rank=100)
        self.assertEqual(self.selected("open-brush"), [models[0].pk])

    def test_sketches_six_then_nine_and_separate_mobile_cutoff(self):
        sketches = [self.make_format(str(i), "TILT", rank=i, triangle_count=600001) for i in range(16)]
        mobile = self.make_format("mobile", "TILT", rank=-1, triangle_count=600000)
        self.assertEqual(set(self.selected("open-brush")), {mobile.pk, *(f.pk for f in sketches[-6:])})
        self.assertEqual(len(self.selected("open-brush", 2)), 16)
        self.assertEqual(len(self.selected("open-brush", 3)), 17)

    def test_blocks_newest_nine_per_device_deduplicated(self):
        mobile = self.make_format("mobile", "BLOCKS", curated=False, triangle_count=5000)
        desktop = [self.make_format(str(i), "BLOCKS", curated=False, triangle_count=5001) for i in range(10)]
        self.assertEqual(self.selected("open-blocks"), [mobile.pk, *(f.pk for f in reversed(desktop[1:]))])
        self.assertEqual(len(self.selected("open-blocks", 2)), 11)

    def test_select_download_before_checking_for_external_files(self):
        sketch = self.make_format("sketch", "TILT")
        local = Resource.objects.create(asset=sketch.asset, file="model.tilt")
        Format.objects.create(
            asset=sketch.asset, format_type="TILT", root_resource=local,
            is_preferred_for_download=False, zip_archive_url="https://example.org/sketch.zip",
        )
        model = self.make_format("model", local=True)
        Resource.objects.create(format=model, external_url="https://example.org/model.bin")
        obj = Format.objects.create(
            asset=model.asset, format_type="OBJ",
            root_resource=Resource.objects.create(asset=model.asset, external_url="https://example.org/model.obj"),
        )
        self.assertEqual(self.selected(), [model.pk])
        Format.objects.filter(pk=model.pk).update(is_preferred_for_download=False)
        self.assertEqual(self.selected(), [obj.pk])

    def test_shared_asset_can_have_two_different_downloads(self):
        blocks = self.make_format("shared", "BLOCKS")
        Asset.objects.filter(pk=blocks.asset_id).update(has_obj=True)
        obj = Format.objects.create(
            asset=blocks.asset, format_type="OBJ",
            root_resource=Resource.objects.create(asset=blocks.asset, external_url="https://example.org/shared.obj"),
        )
        self.assertEqual(self.selected(), [obj.pk, blocks.pk])

    @patch(COMMAND + ".queue_localize_format")
    def test_command_dry_run_and_global_limit(self, queue):
        first = self.make_format("first", rank=2)
        self.make_format("second", rank=1)
        output = StringIO()
        call_command("localize_external_formats", "--app-defaults", "both", "--dry-run", stdout=output)
        queue.assert_not_called()
        self.assertIn("Would queue 2 formats", output.getvalue())
        call_command(
            "localize_external_formats", "--app-defaults", "both", "--screens", "2", "--limit", "1", stdout=output
        )
        queue.assert_called_once()
        self.assertEqual(queue.call_args.args[0], first.pk)
        self.assertIn(queue.call_args.args[1], output.getvalue())

    def test_foreground_links_existing_buffer_and_rerun_skips_it(self):
        model = self.make_format("model", local=True)
        model.root_resource.file.name = "poly/A/model.gltf"
        model.root_resource.save()
        buffer = Resource.objects.create(format=model, external_url="https://web.archive.org/model.bin")
        with TemporaryDirectory() as directory:
            storage = FileSystemStorage(location=directory)
            storage.save("poly/A/model.bin", ContentFile(b"buffer"))
            with (
                patch.object(Resource._meta.get_field("file"), "storage", storage),
                patch("icosa.models.format.clear_cors_cache"),
            ):
                call_command("localize_external_formats", "--app-defaults", "both", "--foreground", stdout=StringIO())
        buffer.refresh_from_db()
        self.assertEqual(buffer.file.name, "poly/A/model.bin")
        self.assertIsNone(buffer.external_url)
        self.assertEqual(self.selected(), [])

    def test_manual_selection_still_includes_archive_only_formats(self):
        model = self.make_format("model", local=True)
        Format.objects.filter(pk=model.pk).update(zip_archive_url="https://example.org/model.zip")
        self.assertEqual(self.selected(), [])
        output = StringIO()
        call_command("localize_external_formats", "--all-assets", "--all-formats", "--dry-run", stdout=output)
        self.assertIn("Would queue 1 formats", output.getvalue())

    def test_command_rejects_ambiguous_selection(self):
        for args in (["--screens", "2"], ["--app-defaults", "both", "--screens", "0"],
                     ["--app-defaults", "open-brush", "--all-formats"]):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command("localize_external_formats", *args, "--dry-run")
