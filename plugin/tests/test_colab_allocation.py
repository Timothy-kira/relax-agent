"""A reconciler may read the provider and bind only one exact allocation."""
from contextlib import redirect_stdout
import io
import json
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_allocation as allocation


class AllocationTests(unittest.TestCase):
    def test_error_receipt_keeps_only_safe_request_metadata(self):
        import colab_inputs

        for method, url_path, header, safe_method, safe_path, safe_retry in (
            ("POST", "/tun/m/assign", "35", "POST", "/tun/m/assign", "35"),
            ("GET", "/tun/m/assignments", "Mon, 30 Nov 2026 16:01:12 GMT",
             "GET", "/tun/m/assignments", "Mon, 30 Nov 2026 16:01:12 GMT"),
            ("PUT", "/private/sensitive", "sensitive", None, None, None),
        ):
            error = ValueError("sensitive error body")
            error.request = SimpleNamespace(method=method, url="https://sensitive.invalid"+url_path+"?opaque=sensitive")
            error.response = SimpleNamespace(status_code=503, headers={"Retry-After":header})
            argv = [allocation.__file__, "--cli-entrypoint", "fixture-cli", "new", "fixture.json",
                    "3"*32, "-s", "fixture"]
            captured = io.StringIO()
            with self.subTest(method=method), mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(colab_inputs, "use_official_modules", side_effect=error), \
                 redirect_stdout(captured), self.assertRaises(SystemExit) as failure:
                runpy.run_path(allocation.__file__, run_name="__main__")
            self.assertEqual(failure.exception.code, 1)
            self.assertEqual(json.loads(captured.getvalue()), {"failure_type":"ValueError","http_status":503,
                "http_method":safe_method,"http_path":safe_path,"retry_after":safe_retry})

    def setUp(self):
        self.client = mock.Mock(spec_set=["list_assignments", "get_consumption_user_info", "_get_assignment"])
        self.notebook = uuid.uuid4()
        self.variant = SimpleNamespace(name="GPU")
        self.accelerator = "A100"
        self.store = object()
        self.row = SimpleNamespace(endpoint="mine", accelerator=self.accelerator,
                                   machine_shape="high", variant=self.variant)

    def observe(self):
        return allocation.observe(self.client, self.store, self.notebook, "ka-fixture",
                                  self.variant, self.accelerator, "high")

    def test_empty_full_list_requires_zero_usage_as_well(self):
        self.client.list_assignments.return_value = []
        for count, rate, expected in [(0, 0.0, "empty"), (0, 1.0, "unknown"), (1, 0.0, "unknown")]:
            with self.subTest(count=count, rate=rate):
                self.client.get_consumption_user_info.return_value = SimpleNamespace(
                    assignments_count=count, consumption_rate_hourly=rate)
                self.assertEqual(self.observe(), {"status": expected, "server_count": 0,
                    "usage_assignments": count, "usage_rate_hourly": rate})
        self.client._get_assignment.assert_not_called()

    def test_same_gpu_or_duplicate_endpoint_is_insufficient(self):
        self.client._get_assignment.return_value = SimpleNamespace(endpoint="mine")
        foreign = SimpleNamespace(**{**vars(self.row), "endpoint": "other"})
        wrong_shape = SimpleNamespace(**{**vars(self.row), "machine_shape": "standard"})
        with mock.patch.object(allocation, "_bind") as bind:
            for rows in ([foreign], [self.row, self.row], [wrong_shape]):
                self.client.list_assignments.return_value = rows
                self.assertEqual(self.observe()["status"], "unknown")
            bind.assert_not_called()

    def test_exact_get_and_list_rebind_with_other_sessions_present(self):
        other = SimpleNamespace(**{**vars(self.row), "endpoint": "other"})
        self.client.list_assignments.return_value = [other, self.row]
        self.client._get_assignment.return_value = SimpleNamespace(endpoint="mine")
        with mock.patch.object(allocation, "_bind", return_value="c" * 64) as bind:
            self.assertEqual(self.observe(), {"status": "owned", "server_count": 2, "endpoint_sha256": "c" * 64})
        self.client._get_assignment.assert_called_once_with(self.notebook, self.variant, self.accelerator, "high")
        bind.assert_called_once_with(self.store, "ka-fixture", self.row, self.variant, self.accelerator, "high")


if __name__ == "__main__":
    unittest.main()
