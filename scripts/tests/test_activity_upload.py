from contextlib import closing, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.garmin import garmin_sync_coros
from coros.coros_client import CorosActivityUploadError
from coros.importer import CorosImporter
from oss.ali_oss_client import AliOssClient
from oss.aws_oss_client import AwsOssClient
from oss.credentials import CredentialManager, UploadSession


class AliActivityUploadTest(unittest.TestCase):
    def setUp(self):
        self.client = AliOssClient.__new__(AliOssClient)
        self.bucket = Mock()
        self.bucket.put_object_from_file.return_value.status = 200
        self.bucket.init_multipart_upload.return_value = SimpleNamespace(status=200, upload_id="test-upload")
        self.bucket.upload_part.return_value = SimpleNamespace(status=200, etag="test-etag")
        self.bucket.complete_multipart_upload.return_value.status = 200
        self.client._upload_client = Mock(return_value=self.bucket)
        self.client._credentials = CredentialManager(lambda: UploadSession("test-bucket", self.bucket))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "test.zip"
        self.path.write_bytes(b"synthetic-fit")

    def test_small_files_use_one_request_and_preserve_the_object_key(self):
        self.assertEqual(self.client.multipart_upload(str(self.path), "user/test.zip"), "fit_zip/user/test.zip")
        self.bucket.put_object_from_file.assert_called_once_with("fit_zip/user/test.zip", str(self.path))

    def test_small_upload_failure_propagates(self):
        self.bucket.put_object_from_file.return_value.status = 503
        with self.assertRaises(RuntimeError):
            self.client.multipart_upload(str(self.path), "user/test.zip")

    def test_large_files_use_multipart_and_abort_failed_parts(self):
        with self.path.open("wb") as output:
            output.truncate(6 * 1024 * 1024)
        self.assertEqual(self.client.multipart_upload(str(self.path), "user/test.zip"), "fit_zip/user/test.zip")
        self.assertGreater(self.bucket.upload_part.call_count, 1)
        self.bucket.complete_multipart_upload.assert_called_once()
        self.bucket.upload_part.side_effect = RuntimeError("synthetic-failure")
        with self.assertRaises(RuntimeError):
            self.client.multipart_upload(str(self.path), "user/test.zip")
        self.bucket.abort_multipart_upload.assert_called_once_with("fit_zip/user/test.zip", "test-upload")

    def test_upload_threshold_and_multipart_request_counts(self):
        mib = 1024 * 1024
        cases = (
            (5 * mib - 1, []),
            (5 * mib, [5 * mib]),
            (5 * mib + 1, [5 * mib, 1]),
            (6 * mib, [5 * mib, mib]),
            (10 * mib, [5 * mib, 5 * mib]),
            (32 * mib, [5 * mib] * 6 + [2 * mib]),
            (256 * mib, [5 * mib] * 51 + [mib]),
        )
        for size, expected_sizes in cases:
            with self.subTest(size=size):
                self.bucket.reset_mock()
                with self.path.open("wb") as output:
                    output.truncate(size)

                self.client.multipart_upload(str(self.path), "user/test.zip")
                sizes = [call.args[3].len for call in self.bucket.upload_part.call_args_list]
                self.assertEqual(sizes, expected_sizes)
                self.assertEqual(self.bucket.put_object_from_file.call_count, int(not expected_sizes))
                requests = len(expected_sizes) + 2 if expected_sizes else 1
                self.assertEqual(len(self.bucket.method_calls), requests)

    def test_multipart_preserves_bytes_tail_and_completion_order(self):
        part_size = 5 * 1024 * 1024
        payloads = [b"a" * part_size, b"b" * part_size, b"tail"]
        self.path.write_bytes(b"".join(payloads))
        received = []

        def upload_part(key, upload_id, part_number, data):
            received.append((part_number, data.read()))
            self.assertFalse(data.read(1))
            return SimpleNamespace(status=200, etag=f"etag-{part_number}")

        self.bucket.upload_part.side_effect = upload_part
        self.client.multipart_upload(str(self.path), "user/test.zip")

        self.assertEqual(received, list(enumerate(payloads, start=1)))
        self.assertEqual(
            [call[0] for call in self.bucket.method_calls],
            ["init_multipart_upload", "upload_part", "upload_part", "upload_part",
             "complete_multipart_upload"],
        )
        parts = self.bucket.complete_multipart_upload.call_args.args[2]
        self.assertEqual(
            [(part.part_number, part.etag) for part in parts],
            [(1, "etag-1"), (2, "etag-2"), (3, "etag-3")],
        )


class CorosActivityUploadTest(unittest.TestCase):
    def setUp(self):
        self.client = garmin_sync_coros.CorosClient(
            "test@example.invalid", "test-password"
        )
        self.client.accessToken = "test-access-token"
        self.client.regionId = 2
        self.client.teamapi = "https://test.example.invalid"
        self.client.req = Mock()
        self.set_response({"result": "0000", "data": {"status": 2}})

    def set_response(self, payload, status=200):
        self.client.req.request.return_value = SimpleNamespace(
            status=status, data=json.dumps(payload).encode()
        )

    def upload(self):
        return self.client.uploadActivity(
            "fit_zip/test-user/test.zip", "test-md5", "test.zip", 10
        )

    def test_accepted_import_returns_success_without_dumping_response_data(self):
        self.set_response(
            {"result": "0000", "data": {"status": 2, "token": "private-test-marker"}}
        )
        output = io.StringIO()

        with redirect_stdout(output):
            self.assertTrue(self.upload())

        self.assertEqual(output.getvalue(), "")

    def test_rejected_import_raises_with_result_and_status(self):
        self.set_response({"result": "0000", "data": {"status": 1}})

        with self.assertRaisesRegex(CorosActivityUploadError, "status=1"):
            self.upload()

    def test_error_response_without_data_raises_instead_of_exiting(self):
        self.set_response({"result": "9999", "data": None})

        with self.assertRaisesRegex(CorosActivityUploadError, "result=9999"):
            self.upload()

    def test_http_failure_is_not_treated_as_an_accepted_import(self):
        self.set_response({"result": "0000", "data": {"status": 2}}, status=503)

        with self.assertRaisesRegex(CorosActivityUploadError, "HTTP 503"):
            self.upload()

    def test_malformed_response_raises_instead_of_exiting(self):
        self.client.req.request.return_value = SimpleNamespace(
            status=200, data=b"not JSON"
        )

        with self.assertRaises(CorosActivityUploadError):
            self.upload()

    def test_network_failure_raises_instead_of_exiting(self):
        self.client.req.request.side_effect = ConnectionError("test network failure")

        with self.assertRaises(CorosActivityUploadError):
            self.upload()

    def test_import_uses_the_actual_uploaded_bucket(self):
        self.client.uploadActivity(
            "fit_zip/test-user/test.zip", "test-md5", "test.zip", 10,
            bucket="sts-selected-bucket",
        )

        parameter = self.client.req.request.call_args.kwargs["fields"]["jsonParameter"]
        self.assertEqual(json.loads(parameter)["bucket"], "sts-selected-bucket")

    def test_import_checksums_the_partial_final_block_with_bounded_reads(self):
        content = bytes(range(256)) * 4096 + b"partial"
        checksum = hashlib.md5(content).hexdigest()
        self.client.userId = "test-user"
        storage = Mock(bucket="test-bucket")
        storage.multipart_upload.return_value = "fit_zip/test.zip"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "42.zip"
            path.write_bytes(content)
            reader = Mock(wraps=io.BytesIO(content))
            with patch("utils.md5_utils.open", return_value=closing(reader)):
                CorosImporter(self.client, storage).import_activity(42, path)

        storage.multipart_upload.assert_called_once_with(str(path), f"test-user/{checksum}.zip")
        parameter = json.loads(self.client.req.request.call_args.kwargs["fields"]["jsonParameter"])
        self.assertEqual(parameter["md5"], checksum)
        self.assertEqual(parameter["size"], len(content))
        self.assertLessEqual(reader.read.call_count + reader.readinto.call_count, 18)


class AwsActivityUploadTest(unittest.TestCase):
    def setUp(self):
        self.client = AwsOssClient.__new__(AwsOssClient)
        self.client.bucket = "test-bucket"
        self.client.client = Mock()
        self.client._credentials = CredentialManager(lambda: UploadSession(self.client.bucket, self.client.client))

    def test_successful_upload_returns_the_uploaded_object_key(self):
        object_key = self.client.multipart_upload("test.zip", "test-user/test.zip")

        self.assertEqual(object_key, "fit_zip/test-user/test.zip")
        self.assertEqual(
            self.client.client.upload_file.call_args.kwargs["Bucket"], "test-bucket"
        )
        self.assertEqual(
            self.client.client.upload_file.call_args.kwargs["Key"], object_key
        )

    def test_failed_upload_propagates_to_the_sync_pipeline(self):
        self.client.client.upload_file.side_effect = RuntimeError("test upload failure")

        with self.assertRaisesRegex(RuntimeError, "test upload failure"):
            self.client.multipart_upload("test.zip", "test-user/test.zip")

    def test_file_upload_does_not_expand_the_outer_pool_with_nested_workers(self):
        self.client.multipart_upload("test.zip", "test-user/test.zip")
        transfer = self.client.client.upload_file.call_args.kwargs["Config"]
        self.assertFalse(transfer.use_threads)
        self.assertEqual(transfer.max_concurrency, 1)




if __name__ == "__main__":
    unittest.main()
