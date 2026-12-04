"""Cloud-runnable regressions for the actual SDK wrappers and push evidence."""
from __future__ import annotations

import builtins
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import push_diagnostics as pd
import push_transport as pt


class Session:
    def __init__(self, actions):
        self.actions, self.calls = list(actions), []

    def send(self, request, **kwargs):
        self.calls.append((request, kwargs))
        action = self.actions.pop(0)
        if isinstance(action, BaseException):
            raise action
        return action


class Client:
    def __init__(self, session):
        self.session = session

    def call(self, service_name, request_name, request, response_type):
        wire = types.SimpleNamespace(url=self._get_request_url(service_name, request_name),
                                     typed_request=request)
        return self.session.send(wire)

    def _get_request_url(self, service_name, request_name):
        return "https://api.kaggle.com/v1/" + service_name + "/" + request_name


class ReadContracts(unittest.TestCase):
    def test_each_exact_read_recovers_once_and_preserves_typed_input(self):
        for method in sorted(pt.READ_METHODS):
            with self.subTest(method=method):
                session = Session([http.client.RemoteDisconnected("do not print"), {"ok": True}])
                request = object()
                with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
                    result = Client(session).call(*method.split("/"), request, object())
                self.assertEqual(result, {"ok": True})
                self.assertEqual(len(session.calls), 2)
                self.assertTrue(all(row[0].typed_request is request for row in session.calls))
                self.assertTrue(all(0 < row[1]["timeout"] <= 15 for row in session.calls))

    def test_second_transient_failure_is_final_and_redacted(self):
        session = Session([ssl.SSLEOFError("private bearer secret"), ssl.SSLEOFError("private bearer secret")])
        with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
            with self.assertRaises(pt.SDKReadError) as caught:
                Client(session).call("security.OAuthService", "IntrospectToken", object(), object())
        self.assertEqual(len(session.calls), 2)
        self.assertIn("attempts=2", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))

    def test_proxy_recovery_uses_typed_nested_cause(self):
        error = requests.exceptions.ProxyError(http.client.RemoteDisconnected("arbitrary text"))
        session = Session([error, "ok"])
        with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
            self.assertEqual(Client(session).call("security.OAuthService", "IntrospectToken", None, None), "ok")
        self.assertEqual(len(session.calls), 2)

    def test_http_certificate_dns_json_and_string_proxy_errors_never_retry(self):
        errors = [requests.exceptions.HTTPError("403"), ssl.SSLCertVerificationError("cert"),
                  socket.gaierror("dns"), ValueError("bad JSON"),
                  requests.exceptions.ProxyError("RemoteDisconnected is only text")]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                session = Session([error, "must not use"])
                with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
                    with self.assertRaises(pt.SDKReadError):
                        Client(session).call("security.OAuthService", "IntrospectToken", None, None)
                self.assertEqual(len(session.calls), 1)

    def test_save_and_unlisted_methods_are_called_once_without_read_timeout_override(self):
        for name in ("SaveKernel", "DeleteKernel"):
            session = Session([ssl.SSLEOFError("lost reply"), "must not use"])
            with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
                with self.assertRaises(ssl.SSLEOFError):
                    Client(session).call("kernels.KernelsApiService", name, None, None)
            self.assertEqual(len(session.calls), 1)
            self.assertNotIn("timeout", session.calls[0][1])

    def test_read_methods_on_other_origins_are_not_retried(self):
        for origin in ("http://api.kaggle.com", "https://other.example", "https://api.kaggle.com:444"):
            with self.subTest(origin=origin):
                session = Session([ssl.SSLEOFError("lost reply"), "must not use"])
                def url(service, name):
                    return origin + "/v1/" + service + "/" + name
                with mock.patch.object(Client, "_get_request_url", side_effect=url):
                    with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session):
                        with self.assertRaises(ssl.SSLEOFError):
                            Client(session).call("security.OAuthService", "IntrospectToken", None, None)
                self.assertEqual(len(session.calls), 1)
                self.assertNotIn("timeout", session.calls[0][1])

    def test_retry_uses_original_deadline_and_refuses_expired_second_attempt(self):
        session = Session([TimeoutError("expired")])
        with mock.patch.object(pt.time, "monotonic", side_effect=[10.0, 10.0, 12.1]):
            with pt.recover_sdk_reads(12.0, Client, Session):
                with self.assertRaises(pt.SDKReadError):
                    Client(session).call("security.OAuthService", "IntrospectToken", None, None)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][1]["timeout"], 2.0)

    def test_initial_deadline_expiry_never_sends_and_hooks_restore(self):
        original_call, original_send = Client.call, Session.send
        session = Session([])
        with pt.recover_sdk_reads(time.monotonic() - 1, Client, Session):
            with self.assertRaises(pt.SDKReadError):
                Client(session).call("security.OAuthService", "IntrospectToken", None, None)
        self.assertEqual(session.calls, [])
        self.assertIs(Client.call, original_call)
        self.assertIs(Session.send, original_send)


class ResponseMetadataContracts(unittest.TestCase):
    @staticmethod
    def response(body, content_type="application/json", status=200):
        return types.SimpleNamespace(status_code=status, headers={"Content-Type": content_type}, _content=body)

    def test_empty_html_malformed_and_valid_json_have_only_safe_shapes(self):
        rows = [(b"", "application/json", False, "invalid"),
                (b"<html>private token</html>", "text/html", False, "invalid"),
                (b'{"private":', "application/json", False, "invalid"),
                (b'{"private":"secret"}', "application/json", True, "object"),
                (b"[]", "application/json", True, "array"),
                (b'"secret"', "application/json", True, "string"),
                (b"10", "application/json", True, "number"),
                (b"true", "application/json", True, "boolean"),
                (b"null", "application/json", True, "null")]
        for body, media_type, valid, kind in rows:
            with self.subTest(kind=kind, body_length=len(body)):
                result = pt.safe_response_metadata(self.response(body, media_type, 503))
                self.assertEqual(result["http_status"], 503)
                self.assertEqual(result["response_bytes"], len(body))
                self.assertIs(result["json_parseable"], valid)
                self.assertEqual(result["json_type"], kind)
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn("secret", json.dumps(result))
                self.assertNotIn("token", json.dumps(result))

    def test_unbuffered_and_oversized_responses_are_not_consumed_or_parsed(self):
        class Unbuffered:
            status_code, headers, _content = 200, {}, False
            @property
            def content(self):
                raise AssertionError("must not consume stream")
            @property
            def text(self):
                raise AssertionError("must not decode response")
            def json(self):
                raise AssertionError("must not invoke response parser")
        unchecked = pt.safe_response_metadata(Unbuffered())
        self.assertIsNone(unchecked["response_bytes"])
        self.assertIsNone(unchecked["json_parseable"])
        self.assertEqual(unchecked["json_check"], "not_buffered")
        with mock.patch.object(pt.json, "loads", side_effect=AssertionError("must not parse oversized body")):
            large = pt.safe_response_metadata(self.response(b"x" * (pt.MAX_RESPONSE_JSON_BYTES + 1)))
        self.assertEqual(large["json_check"], "too_large")
        self.assertIsNone(large["json_parseable"])

    def test_content_type_is_an_enum_and_never_exposes_parameter_or_other_headers(self):
        response = self.response(b"{}", "application/json; charset=utf-8; private=secret")
        response.headers["Authorization"] = "Bearer secret"
        result = pt.safe_response_metadata(response)
        self.assertEqual(result["content_type_category"], "application/json")
        self.assertNotIn("secret", json.dumps(result))
        result = pt.safe_response_metadata(self.response(b"{}", "private/secret"))
        self.assertEqual(result["content_type_category"], "other")
        self.assertNotIn("secret", json.dumps(result))


class WitnessContracts(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.folder = Path(self.directory.name)
        (self.folder / "notebook.ipynb").write_text('{"cells": []}', encoding="utf-8")
        (self.folder / "kernel-metadata.json").write_text(json.dumps({"code_file": "notebook.ipynb"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.folder / "state")}):
            self.env, self.expected = pt.parent_context(["kernels", "push", "-p", str(self.folder)], 30,
                                                       claim_id="claim-under-test")
        context = json.loads(Path(self.expected["context_path"]).read_text())
        self.witness = pt.PushWitness(context, self.expected["context_sha256"])

    def proof(self, returncode=1):
        return pt.verify_witness(self.expected, os.getpid(), returncode)

    def test_complete_pre_save_failure_is_bound_to_exact_claim_nonce_pid_and_files(self):
        self.witness.write("started")
        self.witness.write("pre_save_error", "SDKReadError")
        proof = self.proof()
        self.assertTrue(proof["verified"])
        self.assertEqual(proof["save_calls"], 0)
        self.assertEqual(proof["expected"]["claim_id"], "claim-under-test")
        self.assertTrue(pt.recorded_witness_is_not_sent(proof))
        self.assertFalse(pt.verify_witness(self.expected, os.getpid() + 1000, 1)["verified"])
        self.assertFalse(self.proof(returncode=0)["verified"])
        changed = {**self.expected, "nonce": "another attempt"}
        self.assertFalse(pt.verify_witness(changed, os.getpid(), 1)["verified"])

    def test_missing_partial_and_changed_witness_never_authorize_retry(self):
        self.assertFalse(self.proof()["verified"])
        path = Path(self.expected["witness_path"])
        path.write_text("{", encoding="utf-8")
        self.assertFalse(self.proof()["verified"])
        self.witness.write("pre_save_error", "SDKReadError")
        proof = self.proof()
        row = json.loads(path.read_text())
        row["nonce"] = "replaced"
        path.write_text(json.dumps(row))
        self.assertFalse(pt.recorded_witness_is_not_sent(proof))

    def test_changed_context_or_proof_hash_refuses_not_sent(self):
        self.witness.write("pre_save_error", "SDKReadError")
        proof = self.proof()
        self.assertFalse(pt.recorded_witness_is_not_sent({**proof, "witness_sha256": "0" * 64}))
        path = Path(self.expected["context_path"])
        path.write_bytes(path.read_bytes() + b" ")
        self.assertFalse(pt.recorded_witness_is_not_sent(proof))

    def test_changed_source_refuses_entry_before_original_save(self):
        (self.folder / "notebook.ipynb").write_text("changed", encoding="utf-8")
        calls = []
        class SaveClient:
            def save_kernel(self, request=None):
                calls.append(request)
        with pd.capture_errors(SaveClient, requests.exceptions.HTTPError, self.witness):
            with self.assertRaises(ValueError):
                SaveClient().save_kernel(types.SimpleNamespace(text="ok"))
        self.assertEqual(calls, [])

    def test_witness_write_failure_prevents_any_save(self):
        calls = []
        class SaveClient:
            def save_kernel(self, request=None):
                calls.append(request)
        with mock.patch.object(self.witness, "write", side_effect=OSError("disk unavailable")):
            with pd.capture_errors(SaveClient, requests.exceptions.HTTPError, self.witness):
                with self.assertRaises(OSError):
                    SaveClient().save_kernel(types.SimpleNamespace(text="ok"))
        self.assertEqual(calls, [])

    def test_save_transport_loss_is_one_call_and_unknown(self):
        calls = []
        class SaveClient:
            def save_kernel(self, request=None):
                calls.append(request)
                raise requests.exceptions.SSLError("secret must not appear")
        request = types.SimpleNamespace(text="ok")
        with pd.capture_errors(SaveClient, requests.exceptions.HTTPError, self.witness):
            with self.assertRaises(requests.exceptions.HTTPError) as caught:
                SaveClient().save_kernel(request)
        self.assertEqual(calls, [request])
        self.assertNotIn("secret must not appear", str(caught.exception))
        self.assertIn('"submissionStatus": "unknown"', str(caught.exception))
        proof = self.proof()
        self.assertEqual(proof["save_calls"], 1)
        self.assertEqual(proof["phase"], "save_error")
        self.assertFalse(pt.recorded_witness_is_not_sent(proof))

    def test_save_response_decode_error_records_metadata_and_stays_one_unknown_call(self):
        response = types.SimpleNamespace(status_code=502, headers={"Content-Type": "text/html"},
                                         _content=b"<html>private upstream</html>")
        session = Session([response])
        sdk = Client(session)
        class SaveClient:
            def save_kernel(self, request=None):
                returned = sdk.call("kernels.KernelsApiService", "SaveKernel", request, None)
                return json.loads(returned._content)
        with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session, witness=self.witness):
            with pd.capture_errors(SaveClient, requests.exceptions.HTTPError, self.witness):
                with self.assertRaises(requests.exceptions.HTTPError) as caught:
                    SaveClient().save_kernel(types.SimpleNamespace(text="ok"))
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(self.witness.exception_type, "JSONDecodeError")
        self.assertNotIn("private upstream", str(caught.exception))
        report = json.loads(str(caught.exception).removeprefix(pd.PREFIX))
        self.assertEqual(report["submissionStatus"], "unknown")
        self.assertEqual(report["responseMetadata"]["http_status"], 502)
        self.assertEqual(report["responseMetadata"]["content_type_category"], "text/html")
        self.assertEqual(report["responseMetadata"]["json_type"], "invalid")
        row = json.loads(Path(self.expected["witness_path"]).read_text())
        self.assertEqual(row["response_metadata"], report["responseMetadata"])
        self.assertFalse(pt.recorded_witness_is_not_sent(self.proof()))

    def test_observer_preserves_response_object_and_ignores_optional_diagnostic_write_failure(self):
        response = types.SimpleNamespace(status_code=200, headers={"Content-Type": "application/json"}, _content=b"{}")
        self.witness.enter_save()
        session = Session([response])
        with mock.patch.object(self.witness, "record_response", side_effect=OSError("local disk unavailable")):
            with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session, witness=self.witness):
                returned = Client(session).call("kernels.KernelsApiService", "SaveKernel", None, None)
        self.assertIs(returned, response)
        self.assertEqual(len(session.calls), 1)

    def test_response_observer_ignores_other_endpoints_and_has_no_pre_save_proof(self):
        response = types.SimpleNamespace(status_code=200, headers={"Content-Type": "application/json"}, _content=b"{}")
        self.witness.enter_save()
        session = Session([response])
        with mock.patch.object(self.witness, "record_response", wraps=self.witness.record_response) as record:
            with pt.recover_sdk_reads(time.monotonic() + 30, Client, Session, witness=self.witness):
                Client(session).call("kernels.KernelsApiService", "GetKernel", None, None)
        self.assertEqual(record.call_count, 0)
        self.witness.record_response(response)
        self.assertEqual(self.proof()["phase"], "save_response_received")
        self.assertFalse(pt.recorded_witness_is_not_sent(self.proof()))

    def test_main_preserves_real_json_decode_cause_across_cli_systemexit(self):
        real_import = builtins.__import__
        class SaveClient:
            def save_kernel(self, request=None):
                raise json.JSONDecodeError("private response", "", 0)
        def cli_main():
            try:
                SaveClient().save_kernel(types.SimpleNamespace(text="ok"))
            except requests.exceptions.HTTPError:
                raise SystemExit(1)
        def intercept(name, *args, **kwargs):
            if name == "kagglesdk.kernels.services.kernels_api_service":
                return types.SimpleNamespace(KernelsApiClient=SaveClient)
            if name == "kagglesdk.kaggle_http_client":
                return types.SimpleNamespace(KaggleHttpClient=Client)
            if name == "kaggle.cli":
                return types.SimpleNamespace(main=cli_main)
            return real_import(name, *args, **kwargs)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(os, "getppid", return_value=os.getpid()):
            with mock.patch("builtins.__import__", side_effect=intercept):
                with self.assertRaises(SystemExit) as caught:
                    pd.main(["kernels", "push", "-p", str(self.folder)])
        self.assertEqual(caught.exception.code, 1)
        row = json.loads(Path(self.expected["witness_path"]).read_text())
        self.assertEqual(row["exception_type"], "JSONDecodeError")
        self.assertEqual(row["exit_type"], "SystemExit")
        self.assertEqual(row["save_calls"], 1)

    def test_source_size_limit_remains_before_save(self):
        calls = []
        class SaveClient:
            def save_kernel(self, request=None):
                calls.append(request)
        request = types.SimpleNamespace(text="x" * pd.MAX_SOURCE_UTF8_BYTES, to_dict=lambda: {})
        with pd.capture_errors(SaveClient, requests.exceptions.HTTPError, self.witness):
            with self.assertRaises(requests.exceptions.HTTPError) as caught:
                SaveClient().save_kernel(request)
        self.assertEqual(calls, [])
        self.assertEqual(self.witness.save_calls, 0)
        self.assertIn("KAGGLE_NOTEBOOK_SOURCE_TOO_LARGE", str(caught.exception))

    def test_authentication_import_is_instrumented_before_cli_import(self):
        real_import = builtins.__import__
        class SaveClient:
            def save_kernel(self, request=None):
                raise AssertionError("Save must not be reached")
        session = Session([http.client.RemoteDisconnected("first"), http.client.RemoteDisconnected("second")])
        def intercept(name, *args, **kwargs):
            if name == "kagglesdk.kernels.services.kernels_api_service":
                return types.SimpleNamespace(KernelsApiClient=SaveClient)
            if name == "kagglesdk.kaggle_http_client":
                return types.SimpleNamespace(KaggleHttpClient=Client)
            if name == "kaggle.cli":
                Client(session).call("security.OAuthService", "IntrospectToken", object(), object())
                raise AssertionError("authentication should fail before import returns")
            return real_import(name, *args, **kwargs)
        # The parent-generated context belongs to the mocked parent of this test child.
        with mock.patch.dict(os.environ, self.env), mock.patch.object(os, "getppid", return_value=os.getpid()):
            with mock.patch("builtins.__import__", side_effect=intercept):
                with mock.patch.object(pt, "recover_sdk_reads", wraps=pt.recover_sdk_reads) as installed:
                    with mock.patch("sys.stderr", new_callable=__import__("io").StringIO):
                        self.assertEqual(pd.main(["kernels", "push", "-p", str(self.folder)]), 1)
        self.assertEqual(installed.call_count, 1)
        self.assertEqual(len(session.calls), 2)
        self.assertTrue(pt.recorded_witness_is_not_sent(self.proof()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
