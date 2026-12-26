from contextlib import nullcontext
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import urljoin
from zipfile import ZipFile

from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.db.models import QuerySet
from django.test import SimpleTestCase, TestCase, override_settings
from huey.exceptions import CancelExecution
import requests
from storages.backends.s3 import S3Storage

from icosa.models import Asset, AssetOwner, Format, Resource
from icosa.models.format import (
    ExternalResourceLocalizeException,
    format_cors_cache_key,
    is_permanent_localize_error,
)
from icosa.models.helpers import download_to_tempfile
from icosa.tasks import queue_localize_format


class ExternalLocalizationTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = FileSystemStorage(location=directory.name)
        self.enterContext(patch.object(Resource._meta.get_field("file"), "storage", self.storage))
        self.enterContext(patch("icosa.models.format.get_cloud_media_root", return_value=""))
        self.enterContext(patch("icosa.models.format.get_cached_cors_allow_list", return_value=[]))
        self.delete_many = self.enterContext(patch("icosa.models.format.cache.delete_many"))
        self.enterContext(patch("icosa.models.format.transaction.atomic", side_effect=nullcontext))
        self.enterContext(
            patch("icosa.models.format.download_to_tempfile", side_effect=lambda *args, **kwargs: BytesIO(b"content"))
        )

    def make_format(self, root_url, *resource_urls):
        resources = [Resource(pk=i, external_url=url) for i, url in enumerate([root_url, *resource_urls], start=1)]
        for resource in resources:
            resource.save = Mock()
        format = Mock(pk=1, format_type="GLTF2", root_resource=resources[0], zip_archive_url=None)
        format.asset.owner_id = 2
        format.asset.id = 3
        format.resource_set.all.return_value = resources[1:]
        format.get_all_resources.return_value = resources
        return format, resources

    def test_parent_relative_resources_preserve_layout(self):
        format, (root, texture) = self.make_format(
            "https://example.com/asset/models/model.gltf", "https://example.com/asset/textures/albedo.png"
        )

        Format.localize_external_resources(format)

        self.assertEqual(root.uploaded_file_path, "models/model.gltf")
        self.assertEqual(texture.uploaded_file_path, "textures/albedo.png")
        self.assertEqual(urljoin(root.file.name, "../textures/albedo.png"), texture.file.name)
        self.assertTrue(self.storage.exists(texture.file.name))
        self.assertIsNone(texture.external_url)
        texture.save.assert_called_once_with(update_fields=["file", "uploaded_file_path", "external_url"])

    def test_archive_org_urls_preserve_layout(self):
        for prefix in (
            "https://web.archive.org/web/https://poly.googleusercontent.com/downloads/x",
            "https://web.archive.org/web/20250101010101id_/https://poly.googleusercontent.com/downloads/x",
        ):
            with self.subTest(prefix=prefix):
                format, (root, texture, sibling) = self.make_format(
                    f"{prefix}/models/model.gltf",
                    f"{prefix}/models/textures/albedo.png",
                    f"{prefix}/shared/model.bin",
                )

                Format.localize_external_resources(format)

                self.assertEqual(root.uploaded_file_path, "models/model.gltf")
                self.assertEqual(texture.uploaded_file_path, "models/textures/albedo.png")
                self.assertEqual(sibling.uploaded_file_path, "shared/model.bin")
                self.assertEqual(urljoin(root.file.name, "textures/albedo.png"), texture.file.name)
                self.assertEqual(urljoin(root.file.name, "../shared/model.bin"), sibling.file.name)
                for resource in (root, texture, sibling):
                    self.storage.delete(resource.file.name)

    def test_ownerless_asset_is_refused_before_downloading(self):
        format, resources = self.make_format("https://example.com/asset/model.gltf")
        format.asset.owner_id = None

        with patch("icosa.models.format.download_to_tempfile") as download:
            with self.assertRaisesRegex(ExternalResourceLocalizeException, "has no owner"):
                Format.localize_external_resources(format)

        download.assert_not_called()

    def test_descendant_paths_keep_original_names(self):
        format, (root, texture) = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/textures/base%20color.png?download=1"
        )

        Format.localize_external_resources(format)

        self.assertEqual(root.uploaded_file_path, "model.gltf")
        self.assertEqual(texture.uploaded_file_path, "textures/base color.png")
        self.assertEqual(urljoin(root.file.name, "textures/base color.png"), texture.file.name)

    def test_resources_outside_root_directory_are_skipped(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf", "https://cdn.example.net/asset/texture.png"
        )

        with self.assertRaisesRegex(ExternalResourceLocalizeException, "not under the root"):
            Format.localize_external_resources(format)

        self.assert_storage_empty()
        self.assertTrue(all(not resource.file and resource.external_url for resource in resources))

    def test_unsafe_decoded_paths_are_refused_before_storage_lookup(self):
        for suffix in (
            "%2e%2e/B/model.bin",
            "nested%2F..%2Fmodel.bin",
            "..%5CB/model.bin",
            "%2Fmodel.bin",
            "./model.bin",
            "dir//model.bin",
            "bad%00name",
            "",
        ):
            with self.subTest(suffix=suffix), patch.object(self.storage, "size") as lookup:
                format, root, resource = self.make_local_root_format()
                url = f"https://example.com/asset/x/{suffix}"
                resource.external_url = url

                with self.assertRaisesRegex(ExternalResourceLocalizeException, "not under the root"):
                    Format.localize_external_resources(format)

                lookup.assert_not_called()
                self.assertEqual(resource.external_url, url)
                self.assertFalse(resource.file)

    def test_reserved_characters_in_stored_paths_block_the_entire_format(self):
        for root, dependency in (
            ("model%231.gltf", "model.bin"),
            ("model.gltf", "texture%3F2.png"),
            ("model.gltf", "folder%3f2/texture.png"),
            ("model.gltf", "texture%2520name.png"),
        ):
            with (
                self.subTest(root=root, dependency=dependency),
                patch("icosa.models.format.download_to_tempfile") as download,
            ):
                fmt, resources = self.make_format(f"https://example.com/{root}", f"https://example.com/{dependency}")
                with self.assertRaisesRegex(ExternalResourceLocalizeException, "reserved download URL") as exc:
                    Format.localize_external_resources(fmt)
                self.assertTrue(is_permanent_localize_error(exc.exception))
                download.assert_not_called()
                for resource in resources:
                    resource.save.assert_not_called()
                self.assert_storage_empty()

    def test_encoded_characters_outside_stored_path_do_not_block_localization(self):
        fmt, (root, texture) = self.make_format(
            "https://example.com/asset%231/model.gltf?key=%25",
            "https://example.com/asset%231/base%20color.png#part%3F2",
        )
        Format.localize_external_resources(fmt)
        self.assertEqual(root.uploaded_file_path, "model.gltf")
        self.assertEqual(texture.uploaded_file_path, "base color.png")

    def test_report_and_relink_refuse_unsafe_path_before_storage_lookup(self):
        fmt, root, resource = self.make_local_root_format()
        resource.external_url = "https://example.com/asset/x/texture%231.png"
        fmt.external_resources = [resource]
        output = StringIO()
        with patch.object(self.storage, "size") as lookup, patch.object(QuerySet, "iterator", return_value=iter([fmt])):
            call_command("report_unlinked_resources", stdout=output)
            with self.assertRaisesRegex(ExternalResourceLocalizeException, "reserved download URL"):
                Format.localize_external_resources(fmt)
            lookup.assert_not_called()
        self.assertIn("1 with unsafe download URLs", output.getvalue())
        self.assertIn("1 formats would be refused", output.getvalue())
        self.assertFalse(resource.file)

    def test_distinct_urls_cannot_overwrite_the_same_destination(self):
        for other in ("texture.png?v=2", "%74exture.png", "texture.png#other"):
            with self.subTest(other=other), patch("icosa.models.format.download_to_tempfile") as download:
                format, resources = self.make_format(
                    "https://example.com/asset/model.gltf",
                    "https://example.com/asset/texture.png?v=1",
                    f"https://example.com/asset/{other}",
                )

                with self.assertRaisesRegex(ExternalResourceLocalizeException, "same file: texture.png"):
                    Format.localize_external_resources(format)

                download.assert_not_called()
                self.assertTrue(all(not r.file and r.external_url for r in resources))
                self.assert_storage_empty()

    def test_report_flags_conflicts_even_when_the_file_exists(self):
        format, root, resource = self.make_local_root_format()
        other = Resource(pk=3, external_url=f"{resource.external_url}?v=2")
        format.external_resources = [resource, other]
        self.storage.save("poly/A/model.bin", ContentFile(b"one version"))
        output = StringIO()

        with patch.object(QuerySet, "iterator", return_value=iter([format])):
            call_command("report_unlinked_resources", stdout=output)

        self.assertIn("2 with conflicting destinations", output.getvalue())
        self.assertIn("1 formats would be refused", output.getvalue())

    def test_duplicate_urls_share_one_upload(self):
        format, (root, first, second) = self.make_format(
            "https://example.com/asset/model.gltf",
            "https://example.com/asset/texture.png",
            "https://example.com/asset/texture.png",
        )

        with patch("icosa.models.format.download_to_tempfile", side_effect=lambda *a, **k: BytesIO(b"x")) as download:
            Format.localize_external_resources(format)

        self.assertEqual(download.call_count, 2)
        self.assertEqual(first.file.name, second.file.name)
        self.assertIsNone(second.external_url)

    def test_fragment_is_stripped_from_stored_name(self):
        format, (root, texture) = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png#v2"
        )

        Format.localize_external_resources(format)

        self.assertEqual(texture.uploaded_file_path, "texture.png")

    def test_external_root_with_any_local_dependency_is_refused_before_download(self):
        for mixed in (False, True):
            with self.subTest(mixed=mixed), patch("icosa.models.format.download_to_tempfile") as download:
                urls = ["https://example.com/model.gltf", None]
                if mixed:
                    urls.append("https://example.com/texture.png")
                fmt, resources = self.make_format(*urls)
                resources[1].file.name = "poly/A/model.bin"
                with self.assertRaisesRegex(ExternalResourceLocalizeException, "local dependencies") as exc:
                    Format.localize_external_resources(fmt)
                self.assertTrue(is_permanent_localize_error(exc.exception))
                download.assert_not_called()
                for resource in resources:
                    resource.save.assert_not_called()
                self.assert_storage_empty()

    def make_local_root_format(self):
        format, (root, bin_resource) = self.make_format(
            "https://example.com/asset/x/model.gltf", "https://example.com/asset/x/model.bin"
        )
        root.file.name = "poly/A/model_(GLTFupdated).gltf"
        return format, root, bin_resource

    def test_local_root_links_resources_alongside_it(self):
        format, root, bin_resource = self.make_local_root_format()
        self.storage.save("poly/A/model.bin", ContentFile(b"updated"))

        with patch("icosa.models.format.download_to_tempfile") as download:
            self.assertEqual(Format.localize_external_resources(format), [bin_resource])

        download.assert_not_called()
        self.assertEqual(bin_resource.file.name, "poly/A/model.bin")
        self.assertEqual(bin_resource.uploaded_file_path, "model.bin")
        self.assertIsNone(bin_resource.external_url)
        self.assertIsNone(root.external_url)
        root.save.assert_called_once_with(update_fields=["external_url"])
        self.assertEqual(root.get_base_path(), "poly/A/")

    def test_local_root_links_existing_s3_object_with_overwrites_enabled(self):
        format, root, bin_resource = self.make_local_root_format()
        storage = S3Storage(file_overwrite=True)
        with (
            patch.object(S3Storage, "bucket") as bucket,
            patch.object(Resource._meta.get_field("file"), "storage", storage),
        ):
            bucket.Object.return_value.content_length = 0
            Format.localize_external_resources(format)

        bucket.Object.assert_called_once_with("poly/A/model.bin")
        self.assertEqual(bin_resource.file.name, "poly/A/model.bin")

    def test_local_root_with_missing_file_alongside_is_refused(self):
        format, root, bin_resource = self.make_local_root_format()

        with self.assertRaisesRegex(ExternalResourceLocalizeException, "does not exist alongside"):
            Format.localize_external_resources(format)

        self.assertFalse(bin_resource.file)
        self.assertIsNotNone(bin_resource.external_url)
        self.assertIsNotNone(root.external_url)
        self.assert_storage_empty()

    def test_cors_cache_is_cleared_for_every_resource(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png"
        )

        Format.localize_external_resources(format)

        keys = self.delete_many.call_args.args[0]
        self.assertIn("resource_is_cors_allowed-1-[]", keys)
        self.assertIn("resource_is_cors_allowed-2-[]", keys)
        self.assertIn("format_is_cors_allowed-1-1-2-[]", keys)

    def test_cors_cache_is_cleared_when_nothing_is_left_to_do(self):
        format, (root,) = self.make_format("https://example.com/asset/model.gltf")
        root.file.name = "poly/model.gltf"
        root.external_url = None

        self.assertEqual(Format.localize_external_resources(format), [])

        self.assertIn("format_is_cors_allowed-1-1-[]", self.delete_many.call_args.args[0])

    def test_format_cors_cache_key_ignores_resource_order(self):
        self.assertEqual(format_cors_cache_key(1, [3, 2], "x"), format_cors_cache_key(1, [2, 3], "x"))

    def test_replacement_zip_preserves_nested_local_files_and_new_links(self):
        format, (root, texture, buffer) = self.make_format(
            "https://example.com/asset/model.gltf",
            "https://example.com/asset/textures/base.png",
            "https://example.com/asset/model.bin",
        )
        format.zip_archive_url = "https://example.com/asset/archive.zip"
        root.file.name = "poly/A/model.gltf"
        texture.file.name = "poly/A/textures/base.png"
        self.storage.save("poly/A/model.bin", ContentFile(b"buffer"))

        self.assertEqual(Format.localize_external_resources(format), [buffer])

        self.assertIsNone(format.zip_archive_url)
        texture.save.assert_called_once_with(update_fields=["uploaded_file_path"])
        with patch.object(Resource, "is_cors_allowed", True):
            files = Format.get_resource_data(format, [root, texture, buffer])["files_to_zip"]
        self.assertEqual([folder for url, folder in files], ["", "textures", "."])

    def test_failed_archive_save_restores_missing_local_paths_for_retry(self):
        format, root, texture = self.make_local_root_format()
        format.zip_archive_url = "https://example.com/asset/archive.zip"
        root.uploaded_file_path = "models/model.gltf"
        texture.file.name = "poly/A/textures/base.png"
        format.save.side_effect = RuntimeError("Database save failed")

        with self.assertRaisesRegex(RuntimeError, "Database save failed"):
            Format.localize_external_resources(format)

        self.assertIsNone(texture.uploaded_file_path)
        format.save.side_effect = None
        Format.localize_external_resources(format)
        self.assertEqual(texture.uploaded_file_path, "models/textures/base.png")

    def test_local_resources_clear_external_archive(self):
        format = Format(
            pk=1,
            root_resource=Resource(pk=1, file="poly/model.gltf"),
            zip_archive_url="https://example.com/asset/archive.zip",
        )

        # Exercise Model.save() and mock only the database operations.
        with patch.object(Format, "resource_set") as resources, patch.object(format, "save_base") as save_base:
            resources.all.return_value = []
            self.assertEqual(format.localize_external_resources(), [])

        self.assertIsNone(format.zip_archive_url)
        save_base.assert_called_once()
        self.assertEqual(save_base.call_args.kwargs["update_fields"], {"zip_archive_url"})

    def assert_storage_empty(self):
        self.assertEqual([path for path in Path(self.storage.location).rglob("*") if path.is_file()], [])

    def test_archive_is_kept_when_there_are_no_resources(self):
        format = Mock(pk=1, format_type="GLTF2", root_resource=None, zip_archive_url="https://example.com/archive.zip")
        format.asset.owner_id = 2
        format.asset.id = 3
        format.resource_set.all.return_value = []

        self.assertEqual(Format.localize_external_resources(format), [])

        self.assertEqual(format.zip_archive_url, "https://example.com/archive.zip")
        format.save.assert_not_called()

    def test_failed_upload_removes_files_and_allows_retry(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png"
        )
        save = self.storage.save
        attempts = 0

        def fail_second_upload(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                raise OSError("Upload failed")
            return save(*args, **kwargs)

        with patch.object(self.storage, "save", side_effect=fail_second_upload):
            with self.assertRaisesRegex(OSError, "Upload failed"):
                Format.localize_external_resources(format)

        self.assert_storage_empty()
        self.assertTrue(all(not resource.file and resource.external_url for resource in resources))
        self.assertEqual(len(Format.localize_external_resources(format)), 2)

    def test_interrupted_upload_removes_files(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png"
        )
        save = self.storage.save
        saves = 0

        def interrupt_second_upload(*args, **kwargs):
            nonlocal saves
            saves += 1
            if saves == 2:
                raise KeyboardInterrupt
            return save(*args, **kwargs)

        with patch.object(self.storage, "save", side_effect=interrupt_second_upload):
            with self.assertRaises(KeyboardInterrupt):
                Format.localize_external_resources(format)

        self.assert_storage_empty()

    def test_failed_cleanup_delete_continues_and_reraises_original_error(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf",
            "https://example.com/asset/a.png",
            "https://example.com/asset/b.png",
        )
        save = self.storage.save
        delete = self.storage.delete
        saves = 0

        def fail_third_upload(*args, **kwargs):
            nonlocal saves
            saves += 1
            if saves == 3:
                raise OSError("Upload failed")
            return save(*args, **kwargs)

        def fail_first_delete(name):
            if name.endswith("a.png"):
                raise OSError("Delete failed")
            delete(name)

        with patch.object(self.storage, "save", side_effect=fail_third_upload):
            with patch.object(self.storage, "delete", side_effect=fail_first_delete):
                with self.assertRaisesRegex(OSError, "Upload failed"):
                    Format.localize_external_resources(format)

        remaining = [path.name for path in Path(self.storage.location).rglob("*") if path.is_file()]
        self.assertEqual(remaining, ["a.png"])

    def test_failed_database_save_removes_files_and_allows_retry(self):
        for fail_archive_save in (False, True):
            with self.subTest(fail_archive_save=fail_archive_save):
                format, resources = self.make_format("https://example.com/asset/model.gltf")
                archive_url = "https://example.com/asset/archive.zip"
                format.zip_archive_url = archive_url
                save = format.save if fail_archive_save else resources[0].save
                save.side_effect = RuntimeError("Database save failed")

                with self.assertRaisesRegex(RuntimeError, "Database save failed"):
                    Format.localize_external_resources(format)

                self.assert_storage_empty()
                self.assertFalse(resources[0].file)
                self.assertIsNotNone(resources[0].external_url)
                self.assertEqual(format.zip_archive_url, archive_url)
                save.side_effect = None
                self.assertEqual(len(Format.localize_external_resources(format)), 1)
                self.storage.delete(resources[0].file.name)

    def test_existing_directory_is_never_written_into(self):
        format, (root, texture) = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png"
        )
        existing_name = self.storage.save("2/3/GLTF2/model.gltf", ContentFile(b"existing"))
        Path(self.storage.path("2/3/GLTF2_2")).mkdir()

        Format.localize_external_resources(format)

        self.assertEqual(root.file.name, "2/3/GLTF2_3/model.gltf")
        self.assertEqual(texture.file.name, "2/3/GLTF2_3/texture.png")
        self.assertEqual(Path(self.storage.path(existing_name)).read_bytes(), b"existing")

    def test_storage_renaming_a_file_removes_new_files(self):
        format, resources = self.make_format(
            "https://example.com/asset/model.gltf", "https://example.com/asset/texture.png"
        )
        save = self.storage.save

        def rename(name, content, **kwargs):
            return save(f"{name}.renamed", content, **kwargs)

        with patch.object(self.storage, "save", side_effect=rename):
            with self.assertRaises(ExternalResourceLocalizeException):
                Format.localize_external_resources(format)

        self.assert_storage_empty()
        self.assertTrue(all(not resource.file and resource.external_url for resource in resources))

@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}})
class ViewerCompatibilityTests(TestCase):
    def setUp(self):
        owner = AssetOwner.objects.create(url="poly", displayname="Poly")
        self.asset = Asset.objects.create(owner=owner, name="Imported", url="imported", is_viewer_compatible=True)
        self.root = Resource.objects.create(asset=self.asset, file="poly/A/model_(GLTFupdated).gltf")
        self.fmt = Format.objects.create(
            asset=self.asset, format_type="GLTF2", root_resource=self.root, is_preferred_for_gallery_viewer=True,
        )

    def test_ordinary_saves_keep_local_root_with_external_dependency_visible(self):
        Resource.objects.create(asset=self.asset, format=self.fmt, external_url="https://example.org/model.bin")
        for field, value in (("downloads", 1), ("likes", 1), ("name", "Edited")):
            with self.subTest(field=field):
                setattr(self.asset, field, value)
                self.asset.save(bypass_moderation_logging=field != "name")
                self.asset.refresh_from_db()
                self.assertTrue(self.asset.is_viewer_compatible)

    def test_accessible_alternate_root_counts_when_a_preferred_format_exists(self):
        self.fmt.root_resource = None
        self.fmt.save()
        Format.objects.create(asset=self.asset, format_type="OBJ", root_resource=self.root)
        self.assertTrue(self.asset.calc_is_viewer_compatible())
        self.fmt.is_preferred_for_gallery_viewer = False
        self.fmt.save()
        self.assertFalse(self.asset.calc_is_viewer_compatible())

    def test_external_root_still_requires_cors_permission(self):
        self.root.file = ""
        self.root.external_url = "https://example.org/model.gltf"
        self.root.save()
        with patch("icosa.models.resource.get_cached_cors_allow_list", return_value=""):
            self.assertFalse(self.asset.calc_is_viewer_compatible())
        with patch("icosa.models.resource.get_cached_cors_allow_list", return_value="example.org"):
            self.assertTrue(self.asset.calc_is_viewer_compatible())


class DownloadValidationTests(SimpleTestCase):
    def download(self, filename, body, content_type="application/octet-stream", status=200):
        response = requests.Response()
        response.status_code = status
        response.headers["Content-Type"] = content_type
        response.raw = BytesIO(body)
        with patch("icosa.models.helpers.requests.get", return_value=response) as get:
            try:
                with download_to_tempfile(f"https://example.org/{filename}?token=1") as tmp:
                    return tmp.read()
            finally:
                get.assert_called_once()

    def test_bad_responses_are_refused_without_retrying(self):
        for args in (
            ("model.blocks", b""),
            ("model.bin", b"unavailable", "text/html; charset=utf-8"),
            ("model.blocks", b"\xef\xbb\xbf  <!-- archive -->\n<HTML>Missing</HTML>"),
            ("model.bin", b'<?xml version="1.0"?><Error>Denied</Error>'),
            ("model.bin", b'{"error":"unavailable"}'),
            ("model.bin", b"partial", "application/octet-stream", 206),
            ("model.gltf", b'{"asset":{"version":"2.0"}'),
            ("model.gltf", b'{"message":"unavailable"}'),
            ("model.glb", b"glTF" + bytes(20)),
            ("model.tilt", b"not an archive"),
            ("model.vox", b"wrong header"),
        ):
            with self.subTest(args=args), self.assertRaises(ExternalResourceLocalizeException) as exc:
                self.download(*args)
            self.assertTrue(is_permanent_localize_error(exc.exception))

    def test_valid_files_are_rewound_and_unchanged(self):
        tilt = BytesIO()
        tilt.write(b"tilT" + bytes(12))
        with ZipFile(tilt, "w") as archive:
            archive.writestr("metadata.json", b"{}")
            archive.writestr("data.sketch", bytes(20))
        for filename, body in (
            ("model.gltf", b'{"asset":{"version":"2.0"}}'),
            ("model.glb", b"glTF" + (2).to_bytes(4, "little") + (24).to_bytes(4, "little") + bytes(12)),
            ("model.tilt", tilt.getvalue()),
            ("model.vox", b"VOX " + bytes(20)),
            ("model.bin", b"\x00\x01"),
        ):
            with self.subTest(filename=filename):
                self.assertEqual(self.download(filename, body), body)


class DownloadRetryTests(SimpleTestCase):
    def download(self, error):
        with patch("icosa.models.helpers.requests.get", side_effect=error) as get:
            with patch("icosa.models.helpers.time.sleep"):
                with self.assertRaises(type(error)):
                    download_to_tempfile("https://example.com/model.gltf", retries=2)
        return get.call_count

    def http_error(self, status):
        return requests.HTTPError(response=Mock(status_code=status))

    def test_transient_errors_are_retried(self):
        for error in (
            requests.ConnectionError(),
            requests.Timeout(),
            self.http_error(408),
            self.http_error(429),
            self.http_error(503),
        ):
            with self.subTest(error=error):
                self.assertEqual(self.download(error), 3)

    def test_permanent_errors_are_not_retried(self):
        for error in (requests.exceptions.MissingSchema(), requests.exceptions.InvalidURL(), self.http_error(404)):
            with self.subTest(error=error):
                self.assertEqual(self.download(error), 1)



class PermanentLocalizeErrorTests(SimpleTestCase):
    def test_permanent_errors(self):
        for error in (
            Format.DoesNotExist(),
            ExternalResourceLocalizeException("refused"),
            requests.HTTPError(response=Mock(status_code=404)),
            requests.exceptions.InvalidURL(),
        ):
            with self.subTest(error=error):
                self.assertTrue(is_permanent_localize_error(error))

    def test_transient_or_unknown_errors(self):
        for error in (requests.ConnectionError(), requests.HTTPError(response=Mock(status_code=503)), OSError()):
            with self.subTest(error=error):
                self.assertFalse(is_permanent_localize_error(error))


class LocalizeTaskRetryTests(SimpleTestCase):
    def run_task(self, error):
        with patch("icosa.tasks.localize_format", side_effect=error):
            queue_localize_format.call_local(1)

    def test_permanent_failures_cancel_retries(self):
        with self.assertRaises(CancelExecution) as cm:
            self.run_task(requests.HTTPError(response=Mock(status_code=404)))
        self.assertIs(cm.exception.retry, False)

    def test_transient_failures_propagate_for_retry(self):
        with self.assertRaises(requests.ConnectionError):
            self.run_task(requests.ConnectionError())
