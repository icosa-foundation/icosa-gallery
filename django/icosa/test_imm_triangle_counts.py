import io
import struct
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
import requests

from icosa.helpers.backfill_imm import backfill_imm_triangle_counts
from icosa.helpers.imm import read_imm_triangle_count_from_file, read_imm_triangle_count_from_url
from icosa.models import Asset, Format, Resource


def chunk(signature, payload):
    return struct.pack("<8sQ", signature, len(payload)) + payload


def imm(triangles=None):
    data = chunk(b"Immersiv", struct.pack("<I", 0x00010001))
    if triangles is not None:
        data += chunk(b"Performa", struct.pack("<4Q", 1000, 2, triangles, 0))
    return data


def response(data, status=206, headers=None):
    result = Mock()
    result.__enter__ = Mock(return_value=result)
    result.__exit__ = Mock(return_value=False)
    result.status_code = status
    result.headers = headers or {"Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"}
    result.raw.read.return_value = data
    return result


class ImmHeaderTests(SimpleTestCase):
    def test_positive_count_and_stream_position(self):
        stream = io.BytesIO(imm(12345))
        stream.seek(3)
        self.assertEqual(read_imm_triangle_count_from_file(stream), 12345)
        self.assertEqual(stream.tell(), 3)

    def test_missing_zero_and_malformed_counts(self):
        for data in (imm(), imm(0)):
            self.assertIsNone(read_imm_triangle_count_from_file(io.BytesIO(data)))
        for data in (b"not an IMM", imm(2**31), imm(1)[:-1]):
            with self.assertRaises(ValueError):
                read_imm_triangle_count_from_file(io.BytesIO(data))

    def test_geometry_is_skipped_before_later_metadata(self):
        data = imm() + chunk(b"Sequence", b"x" * 100000) + chunk(b"Performa", struct.pack("<4Q", 0, 0, 42, 0))
        stream = io.BytesIO(data)
        with patch.object(stream, "read", wraps=stream.read) as read:
            self.assertEqual(read_imm_triangle_count_from_file(stream), 42)
        self.assertLess(sum(call.args[0] for call in read.call_args_list), 128)

    def test_http_uses_one_bounded_range_for_normal_metadata(self):
        data = imm(12345)
        session = Mock()
        reply = response(data)
        session.get.return_value = reply
        self.assertEqual(read_imm_triangle_count_from_url("https://example.org/scene.imm", session), 12345)
        self.assertEqual(session.get.call_args.kwargs["headers"]["Range"], "bytes=0-4095")
        self.assertTrue(session.get.call_args.kwargs["stream"])
        reply.raw.read.assert_called_once_with(len(data), decode_content=False)
        session.get.assert_called_once()

    def test_ignored_range_does_not_download_large_file(self):
        prefix = imm() + struct.pack("<8sQ", b"Resource", 10000000) + b"x" * (4096 - 36)
        session = Mock()
        reply = response(prefix, 200, {"Content-Length": "10000036"})
        session.get.return_value = reply
        self.assertIsNone(read_imm_triangle_count_from_url("https://example.org/scene.imm", session))
        reply.raw.read.assert_called_once_with(4096, decode_content=False)

    def test_incorrect_content_range_is_rejected(self):
        session = Mock()
        session.get.return_value = response(imm(123), headers={"Content-Range": "bytes 1-68/69"})
        with self.assertRaises(ValueError):
            read_imm_triangle_count_from_url("https://example.org/scene.imm", session)


class ImmBackfillTests(TestCase):
    def setUp(self):
        self.asset = Asset(name="IMM backfill test", create_time=timezone.now())
        self.asset.save(bypass_custom_logic=True, bypass_moderation_logging=True)
        self.resource = Resource.objects.create(asset=self.asset, external_url="https://example.org/scene.imm")
        self.fmt = Format.objects.create(asset=self.asset, format_type="IMM", root_resource=self.resource)

    @patch("icosa.helpers.backfill_imm._read_resource", return_value=200)
    def test_updates_format_and_asset_maximum_and_is_idempotent(self, read):
        Format.objects.create(asset=self.asset, format_type="GLB", triangle_count=400)
        result = backfill_imm_triangle_counts([self.fmt.pk])
        self.fmt.refresh_from_db()
        self.asset.refresh_from_db()
        self.assertEqual(self.fmt.triangle_count, 200)
        self.assertEqual(self.asset.triangle_count, 400)
        self.assertEqual(result["updated"], 1)
        backfill_imm_triangle_counts([self.fmt.pk])
        read.assert_called_once()

    @patch("icosa.helpers.backfill_imm._read_resource", return_value=600)
    def test_zero_is_backfilled_and_dry_run_does_not_write(self, read):
        Format.objects.filter(pk=self.fmt.pk).update(triangle_count=0)
        result = backfill_imm_triangle_counts([self.fmt.pk], dry_run=True)
        self.fmt.refresh_from_db()
        self.assertEqual(result["would_update"], 1)
        self.assertEqual(self.fmt.triangle_count, 0)
        backfill_imm_triangle_counts([self.fmt.pk])
        self.asset.refresh_from_db()
        self.assertEqual(self.asset.triangle_count, 600)

    @patch("icosa.helpers.backfill_imm._read_resource")
    def test_missing_metadata_and_network_errors_do_not_write(self, read):
        for value in (None, requests.Timeout("test timeout")):
            read.side_effect = value if isinstance(value, Exception) else None
            read.return_value = None
            result = backfill_imm_triangle_counts([self.fmt.pk])
            self.assertEqual(result["missing"] + result["errors"], 1)
        self.fmt.refresh_from_db()
        self.assertIsNone(self.fmt.triangle_count)

    @patch("icosa.tasks.queue_backfill_imm_triangle_counts")
    def test_command_queues_bounded_batches_and_resumes(self, queue):
        second = Format.objects.create(asset=self.asset, format_type="IMM", root_resource=self.resource)
        third = Format.objects.create(asset=self.asset, format_type="IMM", root_resource=self.resource)
        Format.objects.create(asset=self.asset, format_type="IMM", triangle_count=99)
        out = io.StringIO()
        call_command("backfill_imm_triangle_counts", background=True, batch_size=1, after_id=self.fmt.pk, limit=2, stdout=out)
        self.assertEqual([call.args[0] for call in queue.call_args_list], [[second.pk], [third.pk]])
        self.assertIn("Queued 2 formats in 2 batches", out.getvalue())
