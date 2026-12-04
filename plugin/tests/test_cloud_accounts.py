"""Unified provider routing reuses existing accounts without switching run identities."""
from contextlib import redirect_stdout, redirect_stderr
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import cloud_accounts
import colab_cli
import credentials
import kaggle_cli


class CloudAccountRoutingTests(unittest.TestCase):
    def test_colab_profiles_use_the_existing_cli_only(self):
        with mock.patch.object(colab_cli, "main", return_value=0) as call:
            self.assertEqual(cloud_accounts.main(["--provider", "colab", "rename", "old", "new"]), 0)
        call.assert_called_once_with(["accounts", "rename", "old", "new"])

    def test_kaggle_list_uses_existing_store_without_mutating_active_account(self):
        with mock.patch.object(kaggle_cli, "main", return_value=0) as call, mock.patch.object(credentials, "use_account") as use:
            self.assertEqual(cloud_accounts.main(["--provider", "kaggle", "list"]), 0)
        call.assert_called_once_with(["accounts"])
        use.assert_not_called()

    def test_kaggle_rename_reuses_identity_preserving_store_operation(self):
        with mock.patch.object(credentials, "rename_account", return_value="new") as rename, redirect_stdout(io.StringIO()):
            self.assertEqual(cloud_accounts.main(["--provider", "kaggle", "rename", "old", "new"]), 0)
        rename.assert_called_once_with("old", "new")

    def test_conflicting_account_rename_is_reported_without_retry(self):
        with mock.patch.object(credentials, "rename_account", side_effect=credentials.AccountError("alias exists")) as rename, redirect_stderr(io.StringIO()):
            self.assertEqual(cloud_accounts.main(["--provider", "kaggle", "rename", "old", "new"]), 2)
        self.assertEqual(rename.call_count, 1)

    def test_unified_command_does_not_accept_global_account_switch_for_provider_routing(self):
        with mock.patch.object(credentials, "use_account") as use, redirect_stderr(io.StringIO()):
            self.assertEqual(kaggle_cli.main(["--as", "someone", "accounts", "--provider", "colab", "list"]), 2)
        use.assert_not_called()

    def test_missing_provider_does_not_guess_or_read_credentials(self):
        with mock.patch.object(credentials, "status") as status, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            cloud_accounts.main(["list"])
        self.assertEqual(error.exception.code, 2)
        status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
