"""Offline account metadata/identity tests; never read actual ADC or keyring."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts as accounts
import colab_transport as transport


class ColabAccountsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.environ = mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)})
        self.environ.start()
        self.addCleanup(self.environ.stop)
        patch = mock.patch.object(transport, "is_windows", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)

    def add(self, name="first", **extra):
        return accounts.manage({"action": "add", "name": name, "transport": "native", **extra})["account"]

    def test_empty_list_does_not_read_or_migrate_kaggle_credentials(self):
        (self.root / "accounts.json").write_text('{"active":"kaggle-sentinel"}')
        self.assertEqual(accounts.manage({})["accounts"], [])
        self.assertFalse(accounts.store_path().exists())

    def test_add_stores_paths_only_and_never_assumes_browser_identity(self):
        profile = self.add("alice@example.com")
        self.assertEqual(profile["verified_email"], "")
        self.assertEqual(profile["expected_email"], "alice@example.com")
        self.assertEqual(accounts.resolve()["id"], profile["id"])
        self.assertFalse(Path(profile["credential_file"]).exists())
        self.assertNotIn("refresh_token", accounts.store_path().read_text())

    def test_explicit_resolution_does_not_switch_active_or_kaggle_store(self):
        sentinel = self.root / "accounts.json"
        sentinel.write_text('{"active":"kaggle-sentinel"}')
        self.add("first")
        self.add("second")
        self.assertEqual(accounts.resolve("second")["name"], "second")
        self.assertEqual(accounts.resolve()["name"], "first")
        accounts.manage({"action": "use", "name": "second"})
        self.assertEqual(accounts.resolve()["name"], "second")
        self.assertEqual(json.loads(sentinel.read_text())["active"], "kaggle-sentinel")

    def test_rename_preserves_identity_and_credential_paths(self):
        before = self.add()
        accounts.manage({"action": "rename", "name": "first", "new_name": "renamed"})
        after = accounts.resolve()
        self.assertEqual(after["name"], "renamed")
        for key in ("id", "credential_file", "config_path"):
            self.assertEqual(before[key], after[key])

    def test_claim_refuses_rename_and_remove(self):
        profile = self.add()
        claim = accounts.home_dir() / "experiments" / "account-claims" / (profile["id"] + ".json")
        claim.parent.mkdir(parents=True)
        claim.write_text("{}")
        for action in ("rename", "remove"):
            with self.assertRaises(accounts.AccountError):
                accounts.manage({"action": action, "name": "first", "new_name": "replacement"})
        self.assertEqual(accounts.resolve()["id"], profile["id"])

    def test_remove_does_not_delete_user_adc_file(self):
        adc = self.root / "user-owned-adc.json"
        adc.write_text("offline-test-marker")
        self.add(credential_file=str(adc))
        accounts.manage({"action": "remove", "name": "first"})
        self.assertEqual(adc.read_text(), "offline-test-marker")
        self.assertEqual(accounts.manage({})["accounts"], [])

    def test_shared_adc_or_session_file_rejected(self):
        profile = self.add()
        for field in ("credential_file", "config_path"):
            with self.assertRaises(accounts.AccountError):
                self.add("other", **{field: profile[field]})

    def test_wsl_registration_requires_explicit_native_linux_session_path(self):
        for config in (None, r"C:\state\sessions.json", "/mnt/c/state/sessions.json"):
            args = {"action": "add", "name": "wsl-profile", "transport": "wsl"}
            if config is not None:
                args["config_path"] = config
            with self.assertRaises((accounts.AccountError, ValueError)):
                accounts.manage(args)
        self.assertEqual(accounts.manage({})["accounts"], [])
        profile = accounts.manage({"action": "add", "name": "wsl-profile", "transport": "wsl",
                                   "config_path": "/fixture/profiles/private-colab/sessions.json",
                                   "credential_file": r"C:\user-owned\adc.json"})["account"]
        self.assertEqual(profile["config_path"], "/fixture/profiles/private-colab/sessions.json")
        self.assertEqual(profile["credential_file"], r"C:\user-owned\adc.json")

    def test_secret_payload_rejected_and_corruption_preserved(self):
        with self.assertRaises(accounts.AccountError):
            self.add(token="not-an-actual-token")
        accounts.home_dir().mkdir(parents=True)
        accounts.store_path().write_text("not json")
        with self.assertRaises(accounts.AccountError):
            self.add()
        self.assertEqual(accounts.store_path().read_text(), "not json")

    def test_whoami_verifies_email_without_persisting_audience(self):
        self.add(expected_email="alice@example.com")
        output = "Auth provider: adc\nEmail: alice@example.com\nAudience: do-not-store\nScopes:\n  - openid\n  - https://www.googleapis.com/auth/colaboratory\n"
        with mock.patch.object(transport, "run_colab", return_value={"exit_code": 0, "stdout": output, "stderr": ""}) as run:
            result = accounts.manage({"action": "verify", "name": "first"})
        self.assertEqual(result["email"], "alice@example.com")
        self.assertEqual(accounts.resolve()["verified_email"], "alice@example.com")
        self.assertNotIn("do-not-store", accounts.store_path().read_text())
        self.assertEqual(run.call_args.args[1], ["whoami"])

    def test_whoami_mismatch_and_missing_email_fail_closed(self):
        self.add(expected_email="alice@example.com")
        for output in ("Email: someone@example.com\n", "Email: <unavailable>\n", "Email: a@b.com\nEmail: x@y.com\n"):
            with mock.patch.object(transport, "run_colab", return_value={"exit_code": 0, "stdout": output, "stderr": ""}):
                with self.assertRaises(accounts.AccountError):
                    accounts.manage({"action": "verify", "name": "first"})
        self.assertEqual(accounts.resolve()["verified_email"], "")

    def test_auth_returns_profile_scoped_official_command_without_execution(self):
        profile = self.add()
        with mock.patch.object(transport.subprocess, "Popen") as popen:
            result = accounts.manage({"action": "auth", "name": "first"})
        popen.assert_not_called()
        self.assertEqual(result["command_argv"][:4], ["gcloud", "auth", "application-default", "login"])
        self.assertIn(profile["id"], result["environment"]["CLOUDSDK_CONFIG"])
        self.assertFalse(result["executed"])


if __name__ == "__main__":
    unittest.main()
