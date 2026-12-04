"""Offline process-route tests; no sockets, official CLI or project code runs."""
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import colab_accounts as accounts
import colab_jobs as jobs
import colab_network as network
import colab_transport as transport
import resource_pool
import requests


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "route.json"
        self.value = {"schema": network.SCHEMA, "host": network.HOST, "port": 443,
            "addresses": ["216.239.32.180", "216.239.38.180"],
            "created_at": time.time() - 1, "expires_at": time.time() + 7100}
        self.write()

    def write(self, **extra):
        self.path.write_text(json.dumps({**self.value, **extra}))
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_valid_spec_is_bounded_nonsecret_metadata_and_hash_bound(self):
        sha = self.write()
        self.assertEqual(network.load_spec(self.path, sha)["sha256"], sha)
        with self.assertRaises(ValueError):
            network.load_spec(self.path, "0" * 64)

    def test_expired_future_long_or_nonfinite_times_are_rejected(self):
        for extra in ({"expires_at": time.time() - 1}, {"expires_at": time.time() + 8000},
                      {"created_at": time.time() + 100}, {"created_at": True}, {"expires_at": float("nan")}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.write(**extra)
                network.load_spec(self.path)

    def test_only_one_fixed_https_host_and_no_insecure_or_secret_keys(self):
        for extra in ({"host": "api.kaggle.com"}, {"port": 80}, {"port": True},
                      {"verify": False}, {"access_token": "not-an-actual-token"}, {"schema": "unknown"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.write(**extra)
                network.load_spec(self.path)

    def test_public_ipv4_only_no_private_fake_ipv6_or_duplicates(self):
        for addresses in (["127.0.0.1"], ["198.18.0.53"], ["10.0.0.1"], ["::1"], ["2001:4860:4860::8888"],
                          ["216.239.32.180"] * 2, [], [{}]):
            with self.subTest(addresses=addresses), self.assertRaises(ValueError):
                self.write(addresses=addresses)
                network.load_spec(self.path)

    def test_oversized_spec_is_rejected_before_parsing(self):
        self.path.write_bytes(b" " * (network.MAX_SPEC_BYTES + 1))
        with self.assertRaises(ValueError):
            network.load_spec(self.path)

    def test_socket_route_changes_only_fixed_host_on443(self):
        calls = []
        def original(host, port, *args, **kwargs):
            calls.append((host, port, args, kwargs))
            return [(host, port)]
        with mock.patch.object(socket, "getaddrinfo", original):
            with network.installed_route(network.load_spec(self.path)):
                self.assertEqual(socket.getaddrinfo(network.HOST, 443), [("216.239.32.180", 443), ("216.239.38.180", 443)])
                self.assertEqual(socket.getaddrinfo("other.example", 80), [("other.example", 80)])
                with self.assertRaises(ValueError):
                    socket.getaddrinfo(network.HOST, 80)
            self.assertIs(socket.getaddrinfo, original)
        self.assertEqual(calls[-1][:2], ("other.example", 80))

    def test_requests_preserves_url_for_host_sni_and_forces_verified_direct_route(self):
        seen = []
        def original(session, request, **kwargs):
            seen.append((request.url, dict(request.headers), kwargs))
            return "fake-response"
        request = requests.Request("GET", "https://" + network.HOST + "/tun/m/assignments").prepare()
        session = requests.Session()
        with mock.patch.object(requests.Session, "send", original), network.installed_route(network.load_spec(self.path)):
            self.assertEqual(session.send(request, proxies={"https": "http://bad-proxy"}), "fake-response")
        url, headers, kwargs = seen[0]
        self.assertEqual(url, request.url)
        self.assertEqual(headers["Host"], network.HOST)
        self.assertIs(kwargs["verify"], True)
        self.assertEqual(kwargs["proxies"], {})

    def test_explicit_or_session_verify_false_is_refused_before_send(self):
        request = requests.Request("GET", "https://" + network.HOST).prepare()
        with mock.patch.object(requests.Session, "send") as original, network.installed_route(network.load_spec(self.path)):
            session = requests.Session()
            with self.assertRaises(ValueError):
                session.send(request, verify=False)
            session.verify = False
            with self.assertRaises(ValueError):
                session.send(request)
        original.assert_not_called()

    def test_bad_proxy_is_ignored_only_for_target_and_parent_environment_unchanged(self):
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://bad-proxy", "NO_PROXY": ""}):
            with network.installed_route(network.load_spec(self.path)):
                session = requests.Session()
                target = session.merge_environment_settings("https://" + network.HOST, {}, None, None, None)
                other = session.merge_environment_settings("https://other.example", {}, None, None, None)
                self.assertEqual(target["proxies"], {})
                self.assertTrue(other["proxies"])
                with self.assertRaises(ValueError):
                    session.merge_environment_settings("https://" + network.HOST, {}, None, False, None)
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://bad-proxy")

    def test_target_http_or_non443_url_is_refused_other_domains_unchanged(self):
        for url in ("http://" + network.HOST, "https://" + network.HOST + ":444", "https://user@" + network.HOST):
            with self.subTest(url=url), self.assertRaises(ValueError):
                network._target(url)
        self.assertFalse(network._target("http://other.example:80"))

    def test_expiration_is_rechecked_during_process(self):
        spec = network.load_spec(self.path)
        with mock.patch.object(socket, "getaddrinfo", return_value=[]), network.installed_route(spec):
            with mock.patch.object(network.time, "time", return_value=spec["expires_at"] + 1):
                with self.assertRaises(ValueError):
                    socket.getaddrinfo(network.HOST, 443)
                self.assertEqual(socket.getaddrinfo("other.example", 443), [])

    def test_routed_native_argv_uses_known_helper_and_same_venv_python(self):
        profile = {"id": "a" * 32, "transport": "native", "executable": "/private/venv/bin/colab",
            "credential_file": str(self.root / "adc.json"), "config_path": str(self.root / "sessions.json"),
            "network_route_spec": str(self.path), "network_route_sha256": self.write()}
        with mock.patch.object(transport, "is_windows", return_value=False):
            command, _ = transport.build_process(profile, ["sessions"])
        self.assertEqual(command[:2], ["/private/venv/bin/python", "-B"])
        self.assertEqual(Path(command[2]).name, "colab_network.py")
        self.assertEqual(command[-1], "sessions")
        self.assertIn("--official-cli", command)

    def test_wsl_uses_mapped_helper_spec_and_literal_same_venv_argv(self):
        profile = {"id": "a" * 32, "transport": "wsl", "distribution": "Ubuntu-24.04",
            "executable": "/fixture/profiles/venv/bin/colab", "credential_file": "C:/user/adc.json",
            "config_path": "/fixture/profiles/private/sessions.json",
            "network_route_spec": str(self.path), "network_route_sha256": self.write()}
        with mock.patch.object(transport, "is_windows", return_value=True):
            command, _ = transport.build_process(profile, ["sessions"])
        self.assertEqual(command[:4], ["wsl.exe", "--distribution", "Ubuntu-24.04", "--exec"])
        self.assertIn("/fixture/profiles/venv/bin/python", command)
        self.assertIn(transport.target_path(profile, str(Path(network.__file__))), command)
        self.assertIn(transport.target_path(profile, str(self.path)), command)
        self.assertEqual(command[-1], "sessions")

    def test_route_content_change_is_rejected_before_spawn(self):
        sha = self.write()
        profile = {"id": "a" * 32, "transport": "native", "executable": "/private/venv/bin/colab",
            "credential_file": str(self.root / "adc.json"), "config_path": str(self.root / "sessions.json"),
            "network_route_spec": str(self.path), "network_route_sha256": sha}
        self.write(addresses=["216.239.34.180"])
        with mock.patch.object(transport, "is_windows", return_value=False), self.assertRaises(ValueError):
            transport.build_process(profile, ["sessions"])

    def test_bootstrap_rejects_arbitrary_python_path_before_loading_any_entry(self):
        with mock.patch.object(network.importlib.metadata, "distribution") as distribution:
            with self.assertRaises(ValueError):
                network.official_entrypoint(str(self.root / "project.py"))
        distribution.assert_not_called()

    def test_bootstrap_uses_official_distribution_in_selected_venv_across_upgrades(self):
        venv = self.root / "venv"
        cli = venv / "bin/colab"
        cli.parent.mkdir(parents=True)
        cli.write_text("raise RuntimeError('ENTRY_FILE_MUST_NOT_EXECUTE')")
        entry = mock.Mock(group="console_scripts", value="colab_cli.cli:main")
        entry.name = "colab"
        dist = mock.Mock(version="0.8.0", metadata={"Name": "google-colab-cli"}, entry_points=[entry])
        dist.locate_file.return_value = venv / "lib/python3.12/site-packages"
        with mock.patch.object(network.sys, "executable", str(venv / "bin/python")), mock.patch.object(network.sys, "prefix", str(venv)), mock.patch.object(network.importlib.metadata, "distribution", return_value=dist):
            self.assertIs(network.official_entrypoint(str(cli)), entry.load.return_value)
            dist.metadata = {"Name": "foreign-distribution"}
            with self.assertRaises(ValueError):
                network.official_entrypoint(str(cli))
        entry.load.assert_called_once()

    def test_account_network_metadata_is_frozen_and_external_pool_claim_blocks_changes(self):
        with mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)}), mock.patch.object(transport, "is_windows", return_value=False):
            profile = accounts.manage({"action": "add", "name": "test", "transport": "native", "executable": "/private/venv/bin/colab"})["account"]
            before = jobs._profile_fingerprint(profile)
            changed = accounts.manage({"action": "network", "name": "test", "network_route_spec": str(self.path)})
            after = accounts.resolve("test")
            self.assertEqual(changed["network_route_sha256"], self.write())
            self.assertNotEqual(before, jobs._profile_fingerprint(after))
            resource_pool.register_external(provider="colab", account_id=profile["id"], notebook_ref="external", run_id="external", accelerator="cpu", thread_id="other-chat")
            for action in ("network", "remove", "rename"):
                with self.subTest(action=action), self.assertRaises(accounts.AccountError):
                    accounts.manage({"action": action, "name": "test", "new_name": "replacement"})

    def test_plan_freezes_route_hash_and_requires_lifetime_through_cleanup(self):
        with mock.patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.root)}), mock.patch.object(transport, "is_windows", return_value=False):
            tree = jobs.experiment_tree.empty_tree()
            tree["tree"]["nodes"]["e1"] = {"id": "e1", "kind": "experiment", "status": "planned"}
            jobs.experiment_tree.save("demo", tree)
            accounts.manage({"action": "add", "name": "test", "transport": "native", "executable": "/private/venv/bin/colab"})
            with accounts._transaction() as data:
                data["accounts"]["test"]["verified_email"] = "alice@example.com"
            accounts.manage({"action": "network", "name": "test", "network_route_spec": str(self.path)})
            source = self.root / "never_execute.py"
            source.write_text("raise RuntimeError('NEVER_EXECUTE_LOCALLY')")
            args = {"account": "test", "script": str(source), "competition": "demo", "declares": "e1", "timeout_seconds": 100}
            manifest = jobs.plan(args)["manifest"]
            self.assertEqual(manifest["network_route_sha256"], self.write())
            self.assertEqual(manifest["network_route_spec"], str(self.path))
            self.write(expires_at=time.time() + 950)
            accounts.manage({"action": "network", "name": "test", "network_route_spec": str(self.path)})
            with self.assertRaisesRegex(ValueError, "cleanup reserve"):
                jobs.plan(args)


if __name__ == "__main__":
    unittest.main()
