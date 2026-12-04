"""Offline transport contracts of the real ownership RPC function, without server imports."""

import ast
from collections.abc import Iterator
from contextlib import contextmanager
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import socket
import ssl
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request


SOURCE = Path(os.environ.get(
    "KAGGLE_OWNERSHIP_RPC_SOURCE", Path(__file__).resolve().parents[1] / "mcp" / "kaggle_server.py"
))
SECRET = "private-test-token-and-payload"
GET = "kernels.KernelsApiService/GetKernel"
STATUS = "kernels.KernelsApiService/GetKernelSessionStatus"


class Response(io.BytesIO):
    def __init__(self, value: bytes = b'{"ok": true}', error: BaseException | None = None) -> None:
        super().__init__(value)
        self.read_sizes: list[int] = []
        self.error = error

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        if self.error is not None:
            raise self.error
        return super().read(size)


class OwnershipRpcTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        source = SOURCE.read_text(encoding="utf-8-sig")
        names = {"_OWNERSHIP_READ_METHODS", "_OwnershipReadError", "_ownership_rpc"}
        nodes = []
        for node in ast.parse(source, filename=str(SOURCE)).body:
            name = getattr(node, "name", None)
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                name = node.target.id
            if name in names:
                nodes.append(node)
        if len(nodes) != len(names):
            raise AssertionError("The actual ownership RPC definitions are missing")
        namespace = {
            "__name__": "_ownership_rpc_under_test", "os": os, "json": json,
            "time": time, "re": re, "urllib": urllib, "http": http, "ssl": ssl,
        }
        module = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
        exec(compile(module, str(SOURCE), "exec"), namespace)
        cls.rpc = staticmethod(namespace["_ownership_rpc"])
        cls.read_error = namespace["_OwnershipReadError"]
        cls.source_sha256 = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
        cls.definitions_ast_sha256 = hashlib.sha256(ast.dump(module).encode("utf-8")).hexdigest()

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {"KAGGLE_API_ENVIRONMENT": "PROD"})
        patcher.start()
        self.addCleanup(patcher.stop)

    @contextmanager
    def network(self, effects: list, ticks: list[float] | None = None) -> Iterator[mock.Mock]:
        with mock.patch.object(urllib.request, "urlopen", side_effect=effects) as opener:
            with mock.patch.object(time, "monotonic", side_effect=ticks or [0.0, 1.0]):
                yield opener

    def call_rpc(self, method: str = GET) -> dict:
        return self.rpc(method, {"private_payload": SECRET}, SECRET, 20.0)

    def assert_safe(self, error: BaseException, suffix: str, attempts: int) -> None:
        self.assertIn(suffix, str(error))
        self.assertIn(f"attempts={attempts}", str(error))
        self.assertNotIn(SECRET, str(error))

    def test_each_read_rpc_recovers_once_without_extending_deadline(self) -> None:
        methods = [
            "security.OAuthService/IntrospectToken", GET, STATUS,
            "kernels.KernelsApiService/ListKernels",
        ]
        for method in methods:
            with self.subTest(method=method):
                reply = Response()
                with self.network([urllib.error.URLError(TimeoutError(SECRET)), reply], [0.0, 17.0]) as opener:
                    self.assertEqual(self.call_rpc(method), {"ok": True})
                self.assertEqual(opener.call_count, 2)
                self.assertEqual([call.kwargs["timeout"] for call in opener.call_args_list], [15, 3])
                self.assertEqual(reply.read_sizes, [8 * 1024 * 1024 + 1])

    def test_eof_and_response_read_disconnect_can_recover(self) -> None:
        failures = [
            urllib.error.URLError(ssl.SSLEOFError(ssl.SSL_ERROR_EOF, SECRET)),
            Response(error=http.client.RemoteDisconnected(SECRET)),
        ]
        for failure in failures:
            with self.subTest(kind=type(failure).__name__):
                with self.network([failure, Response()]) as opener:
                    self.assertEqual(self.call_rpc(), {"ok": True})
                self.assertEqual(opener.call_count, 2)

    def test_second_transport_failure_is_final_and_sanitized(self) -> None:
        with self.network([urllib.error.URLError(TimeoutError(SECRET)), ConnectionResetError(SECRET)]) as opener:
            with self.assertRaises(ValueError) as caught:
                self.call_rpc()
        self.assertEqual(opener.call_count, 2)
        self.assert_safe(caught.exception, "GetKernel", 2)
        self.assertIn("ConnectionResetError", str(caught.exception))

    def test_exhausted_deadline_prevents_a_second_request(self) -> None:
        with self.network([TimeoutError(SECRET), Response()], [0.0, 21.0]) as opener:
            with self.assertRaises(ValueError) as caught:
                self.call_rpc()
        self.assertEqual(opener.call_count, 1)
        self.assert_safe(caught.exception, "GetKernel", 1)
        self.assertIn("deadline", str(caught.exception))

    def test_initially_expired_deadline_makes_no_request(self) -> None:
        with self.network([Response()], [21.0]) as opener:
            with self.assertRaises(ValueError) as caught:
                self.call_rpc()
        opener.assert_not_called()
        self.assert_safe(caught.exception, "GetKernel", 0)

    def test_http_permission_error_is_never_retried(self) -> None:
        error = urllib.error.HTTPError("https://example.invalid/?" + SECRET, 403, SECRET, {}, io.BytesIO(SECRET.encode()))
        with self.network([error, Response()]) as opener:
            with self.assertRaises(self.read_error) as caught:
                self.call_rpc()
        self.assertEqual(opener.call_count, 1)
        self.assert_safe(caught.exception, "GetKernel", 1)
        self.assertFalse(caught.exception.no_runs)
        self.assertIn("HTTP 403", str(caught.exception))

    def test_only_exact_status_404_preserves_no_runs_proof(self) -> None:
        proof = {"error": {"code": 404, "status": "NOT_FOUND", "message": "No runs found for this kernel."}}
        for body, method, expected in [(proof, STATUS, True), ({"error": SECRET}, STATUS, False), (proof, GET, False)]:
            with self.subTest(method=method, expected=expected):
                error = urllib.error.HTTPError("https://example.invalid/", 404, SECRET, {}, io.BytesIO(json.dumps(body).encode()))
                with self.network([error, Response()]) as opener:
                    with self.assertRaises(self.read_error) as caught:
                        self.call_rpc(method)
                self.assertEqual(opener.call_count, 1)
                self.assertEqual(caught.exception.no_runs, expected)
                self.assertNotIn(SECRET, str(caught.exception))

    def test_bad_json_and_response_structure_do_not_retry(self) -> None:
        for body in [b"not-json", b"[]", b'{"error": "private-test-token-and-payload"}', b'{"code": 403}']:
            with self.subTest(body_type=body[:8]):
                with self.network([Response(body), Response()]) as opener:
                    with self.assertRaises(ValueError) as caught:
                        self.call_rpc()
                self.assertEqual(opener.call_count, 1)
                self.assert_safe(caught.exception, "GetKernel", 1)

    def test_certificate_and_permanent_dns_errors_do_not_retry(self) -> None:
        reasons = [ssl.SSLCertVerificationError(1, SECRET), socket.gaierror(socket.EAI_NONAME, SECRET), SECRET]
        for reason in reasons:
            with self.subTest(kind=type(reason).__name__):
                with self.network([urllib.error.URLError(reason), Response()]) as opener:
                    with self.assertRaises(ValueError) as caught:
                        self.call_rpc()
                self.assertEqual(opener.call_count, 1)
                self.assert_safe(caught.exception, "GetKernel", 1)

    def test_save_and_unlisted_methods_are_never_retried(self) -> None:
        for method in ["kernels.KernelsApiService/SaveKernel", "unrelated.Service/GetKernel"]:
            with self.subTest(method=method):
                with self.network([TimeoutError(SECRET), Response()]) as opener:
                    with self.assertRaises(ValueError) as caught:
                        self.call_rpc(method)
                self.assertEqual(opener.call_count, 1)
                self.assert_safe(caught.exception, method.rsplit("/", 1)[-1], 1)

    def test_response_size_limit_does_not_retry(self) -> None:
        reply = Response(b"x" * (8 * 1024 * 1024 + 1))
        with self.network([reply, Response()]) as opener:
            with self.assertRaises(ValueError) as caught:
                self.call_rpc()
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(reply.read_sizes, [8 * 1024 * 1024 + 1])
        self.assert_safe(caught.exception, "GetKernel", 1)


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    summary = {
        "tests": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
        "skipped": len(result.skipped),
        "source_sha256": getattr(OwnershipRpcTransportTests, "source_sha256", None),
        "definitions_ast_sha256": getattr(OwnershipRpcTransportTests, "definitions_ast_sha256", None),
    }
    print("KAGGLE_PLUGIN_RPC_TEST_RESULT " + json.dumps(summary), flush=True)
    output = os.environ.get("KAGGLE_OWNERSHIP_RPC_TEST_RESULT")
    if output:
        Path(output).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    raise SystemExit(not (result.wasSuccessful() and result.testsRun > 0 and not result.skipped))
