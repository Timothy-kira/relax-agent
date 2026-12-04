"""Contents chunk and readback contracts; all I/O stays inside the test."""
import base64
from contextlib import redirect_stderr
import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_inputs as inputs


class InputTransferTests(unittest.TestCase):
    def test_upload_uses_small_official_call_and_numbered_chunks(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(inputs, "CHUNK_BYTES", 3), redirect_stderr(io.StringIO()):
            source = Path(directory) / "source"
            contents = mock.Mock()
            for data in (b"", b"one"):
                source.write_bytes(data)
                self.assertEqual(inputs._upload(contents, source, "/content/out", len(data)), 1)
                contents.upload.assert_called_with(str(source), "/content/out")
            source.write_bytes(b"abcdefg")
            self.assertEqual(inputs._upload(contents, source, "/content/out", 7), 3)
            rows = [call.kwargs["json_data"] for call in contents._request.call_args_list]
            self.assertEqual([row["chunk"] for row in rows], [1, 2, -1])
            self.assertEqual(b"".join(base64.b64decode(row["content"]) for row in rows), b"abcdefg")

    def test_range_proofs_reject_wrong_total_short_extra_and_redirected_data(self):
        contents = mock.Mock(base_url="https://fixture.invalid", token="test")

        def response(status, range_header, body):
            reply = mock.MagicMock(status_code=status, headers={"Content-Range": range_header})
            reply.__enter__.return_value = reply
            reply.iter_content.return_value = [body]
            return reply

        with mock.patch("requests.Session") as session, mock.patch.object(inputs, "CHUNK_BYTES", 3), redirect_stderr(io.StringIO()):
            get = session.return_value.__enter__.return_value.get
            get.side_effect = [response(206, "bytes 0-2/4", b"abc"), response(206, "bytes 3-3/4", b"d")]
            proof = inputs._readback(contents, "/content/a b", 4)
            self.assertEqual(proof, {"bytes": 4, "sha256": hashlib.sha256(b"abcd").hexdigest(), "readback_requests": 2})
            self.assertTrue(all(call.args == ("https://fixture.invalid/files/content/a%20b",)
                                and call.kwargs["allow_redirects"] is False for call in get.call_args_list))
            for status, header, body in ((206, "bytes 0-2/3", b"abc"), (206, "bytes 0-2/4", b"ab"),
                                         (200, "", b"abcde"), (302, "", b"")):
                with self.subTest(status=status, header=header, body=body), self.assertRaises(inputs.InputTransferError):
                    get.side_effect = [response(status, header, body)]
                    inputs._readback(contents, "/content/a b", 4)

    def test_installed_console_interpreter_is_taken_from_its_own_shebang(self):
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / "colab"
            entry.write_text("#!/opt/explicit/bin/python3.12\n")
            entry.with_name("python").write_bytes(b"unrelated")
            with mock.patch.object(inputs.shutil, "which", return_value=str(entry)):
                self.assertEqual(inputs._cli_interpreter("colab"), ["/opt/explicit/bin/python3.12"])


if __name__ == "__main__":
    unittest.main()
