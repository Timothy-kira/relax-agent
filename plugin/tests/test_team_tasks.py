"""Behavioral team ledger/transport tests; all remote I/O uses a fake GitHub API."""

import base64
import copy
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp"))
import team_tasks

HEAD = "a" * 40
BASE = "b" * 40
NEXT = "c" * 40
BLOB = "d" * 40
REPO = "example/project"


def artifact(commit=HEAD):
    return [{"url": f"https://github.com/{REPO}/blob/{commit}/src/main.py", "sha256": "e" * 64}]


def setup_payload(quorum=2):
    return {"actor": "alice", "members": [
        {"github_login": login, "roles": ["leader", "contributor"]}
        for login in ("alice", "bob", "carol")
    ] + [{"github_login": "dev", "roles": ["contributor"]}],
        "leaders": ["alice", "bob", "carol"], "quorum": quorum,
        "requirements_revision": "requirements@v1", "base_source_commit": BASE,
        "required_checks": ["integration"], "work_items": [
            {"id": "code", "responsibility": "Implement the requested behavior",
             "depends_on": [], "scope_paths": ["src"], "branch": "codex/code"},
            {"id": "verify", "responsibility": "Verify integration",
             "depends_on": ["code"], "scope_paths": ["tests"], "branch": "codex/verify"}]}


class FakeGitHub:
    def __init__(self, data=None):
        self.data = copy.deepcopy(data)
        self.sha = BLOB if data is not None else None
        self.calls = []
        self.offline = False
        self.conflict = False
        self.login = "alice"

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if self.offline:
            return None, "offline", 0
        if path == "/user":
            return {"login": self.login}, "", 200
        if method == "GET":
            if self.data is None:
                return {"message": "Not Found"}, "Not Found", 404
            content = base64.b64encode(json.dumps(self.data).encode()).decode()
            return {"sha": self.sha, "content": content}, "", 200
        if self.conflict or body.get("sha") != self.sha:
            return {"message": "Conflict"}, "Conflict", 409
        self.data = json.loads(base64.b64decode(body["content"]))
        self.sha = NEXT
        return {"content": {"sha": self.sha}}, "", 200 if "sha" in body else 201


class TeamTaskTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(TemporaryDirectory())
        self.task = team_tasks.TeamTasks(REPO, "task-13", self.home)
        self.task.init(**setup_payload())

    def act(self, method, actor="alice", **kwargs):
        return getattr(self.task, method)(actor=actor, expected_revision=self.task.inspect()["revision"], **kwargs)

    def finish_work(self):
        for item_id in ("code", "verify"):
            self.act("claim", actor="dev", item_id=item_id, expected_item_revision=0)
            self.act("update", actor="dev", item_id=item_id, expected_item_revision=1,
                     status="complete", artifacts=artifact())

    def propose(self, head=HEAD, base=BASE):
        return self.act("propose", head_sha=head, integration_base_sha=base,
                        branch="codex/integration", requirements_revision="requirements@v1",
                        policy_revision=1, artifacts=artifact(head))

    def binding(self):
        return self.task._binding(self.task.inspect())

    def vote(self, actor, **overrides):
        binding = self.binding()
        binding.update(overrides)
        return self.act("approve", actor=actor, **binding)

    def checks(self, conclusion="success"):
        return [{"name": "integration", "conclusion": conclusion,
                 "url": f"https://github.com/{REPO}/actions/runs/123", "binding": self.binding()}]

    def test_two_of_three_does_not_require_all(self):
        self.finish_work()
        self.propose()
        self.assertEqual(self.vote("alice")["status"], "ready_for_review")
        self.assertEqual(self.vote("bob")["status"], "approved")
        result = self.act("merge_check", ci_evidence=self.checks())
        self.assertEqual(result["status"], "ready_to_merge")
        self.assertIsNone(result["merge_evidence"])

    def test_duplicate_voter_never_increases_quorum(self):
        self.finish_work()
        self.propose()
        self.vote("alice")
        result = self.vote("alice")
        self.assertEqual(result["status"], "ready_for_review")
        self.assertEqual(self.task._voters(result), ["alice"])

    def test_revoke_invalidates_ready_to_merge(self):
        self.finish_work()
        self.propose()
        self.vote("alice")
        self.vote("bob")
        self.act("merge_check", ci_evidence=self.checks())
        self.assertEqual(self.vote("bob", approved=False)["status"], "ready_for_review")

    def test_new_head_and_new_base_require_fresh_approvals(self):
        self.finish_work()
        self.propose()
        old_binding = self.binding()
        self.vote("alice")
        self.vote("bob")
        self.propose(head=NEXT)
        self.assertEqual(self.task._voters(self.task.inspect()), [])
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "stale"):
            self.act("approve", **old_binding)
        self.vote("alice")
        self.propose(head=NEXT, base=HEAD)
        self.assertEqual(self.task._voters(self.task.inspect()), [])

    def test_policy_edit_and_progress_cannot_bypass_approvals(self):
        payload = {"repo": REPO, "task_id": "task-13", "store_root": self.home,
                   "actor": "dev", "item_id": "code", "expected_revision": 1,
                   "expected_item_revision": 0, "status": "approved", "quorum": 1}
        result = team_tasks.dispatch("update", payload)
        self.assertFalse(result["ok"])
        self.assertEqual(self.task.inspect()["policy"]["approval_quorum"], 2)
        self.finish_work()
        self.propose()
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "leader"):
            self.vote("dev")

    def test_revision_cas_rejects_without_partial_write(self):
        before = self.task.shared_path.read_bytes()
        with self.assertRaises(team_tasks.RevisionConflict):
            self.task.claim(actor="dev", item_id="code", expected_revision=0, expected_item_revision=0)
        self.assertEqual(self.task.shared_path.read_bytes(), before)

    def test_item_revision_and_owner_are_enforced_without_lease_reclaim(self):
        self.act("claim", actor="dev", item_id="code", expected_item_revision=0)
        with self.assertRaises(team_tasks.RevisionConflict):
            self.act("claim", actor="dev", item_id="code", expected_item_revision=0)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "owned"):
            self.act("claim", actor="alice", item_id="code", expected_item_revision=1)

    def test_dependencies_block_claim_and_proposal(self):
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "dependencies"):
            self.act("claim", actor="dev", item_id="verify", expected_item_revision=0)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "dependencies"):
            self.propose()

    def test_exact_ci_failure_missing_and_stale_evidence(self):
        self.finish_work()
        self.propose()
        self.vote("alice")
        self.vote("bob")
        self.assertEqual(self.act("merge_check", ci_evidence=[])["status"], "integration_failed")
        self.assertEqual(self.act("merge_check", ci_evidence=self.checks("failure"))["status"], "integration_failed")
        checks = self.checks()
        checks[0]["binding"]["head_sha"] = NEXT
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "pin"):
            self.act("merge_check", ci_evidence=checks)

    def test_canonical_discovery_and_local_path_is_not_shared(self):
        self.task.join(actor="dev", workspace=self.home)
        discovered = team_tasks.TeamTasks("https://github.com/Example/Project.git", "task-13", self.home)
        self.assertEqual(discovered.shared_path, self.task.shared_path)
        text = self.task.shared_path.read_text(encoding="utf-8")
        self.assertNotIn(self.home, text)
        self.assertNotIn("workspace", text)
        self.assertNotIn("token", text)
        self.assertTrue(self.task.local_path.exists())

    def test_relative_scope_rejects_private_absolute_paths(self):
        for scope in ("C:/private", "../secrets", "/tmp/private", "src\\private"):
            payload = setup_payload()
            payload["work_items"][0]["scope_paths"] = [scope]
            with self.assertRaises(team_tasks.TeamTaskError):
                team_tasks.TeamTasks(REPO, "invalid", self.home).init(**payload)

    def test_setup_is_explicit_and_resume_does_not_reask(self):
        result = team_tasks.dispatch("init", {"repo": REPO, "task_id": "new", "store_root": self.home})
        self.assertTrue(result["needs_setup"])
        self.assertIn("leaders", result["required"])
        self.assertIn("quorum", result["required"])
        resumed = team_tasks.dispatch("inspect", {"repo": REPO, "task_id": "task-13", "store_root": self.home})
        self.assertFalse(resumed["needs_setup"])
        self.assertEqual(resumed["result"]["policy"]["approval_quorum"], 2)

    def test_task_creator_can_explicitly_choose_other_members_as_leaders(self):
        payload = setup_payload()
        payload["actor"] = "dev"
        created = team_tasks.TeamTasks(REPO, "other-leaders", self.home).init(**payload)
        self.assertEqual(created["policy"]["leader_ids"], ["alice", "bob", "carol"])
        self.assertNotIn("dev", created["policy"]["leader_ids"])
        self.assertEqual(created["policy"]["approval_quorum"], 2)

    def test_invalid_and_single_leader_quorums(self):
        for value in (0, 4, True):
            with self.assertRaises(team_tasks.TeamTaskError):
                team_tasks.TeamTasks(REPO, "bad-quorum", self.home).init(**setup_payload(value))
        payload = setup_payload(1)
        payload["leaders"] = ["alice"]
        payload["members"] = [payload["members"][0]]
        result = team_tasks.TeamTasks(REPO, "single", self.home).init(**payload)
        self.assertEqual(result["policy"]["approval_quorum"], 1)

    def test_event_dedup_and_conflicting_event_id(self):
        kwargs = {"event_id": "event-42", "direction": "inbox", "kind": "review_requested", "revision": 1}
        self.assertFalse(self.task.event(**kwargs)["duplicate"])
        self.assertTrue(self.task.event(**kwargs)["duplicate"])
        with self.assertRaises(team_tasks.RevisionConflict):
            self.task.event(**dict(kwargs, revision=2))

    def test_sync_offline_remains_pending_and_does_not_wake_model(self):
        api = FakeGitHub()
        api.offline = True
        result = self.task.sync(actor="alice", branch="main", authorized=True, api=api)
        self.assertTrue(result["pending_sync"])
        self.assertTrue(result["needs_online"])
        events = json.loads(self.task.events_path.read_text())
        self.assertEqual(events["outbox"]["revision-1"]["status"], "pending")
        self.assertFalse(any(method == "PUT" for method, _, _ in api.calls))

    def test_sync_create_then_cas_and_no_private_path_upload(self):
        api = FakeGitHub()
        self.task.join(actor="alice", workspace=self.home)
        result = self.task.sync(actor="alice", branch="main", authorized=True, api=api)
        self.assertFalse(result["pending_sync"])
        self.assertNotIn("workspace", json.dumps(api.data))
        self.act("claim", actor="dev", item_id="code", expected_item_revision=0)
        self.task.sync(actor="alice", branch="main", authorized=True, api=api)
        puts = [body for method, _, body in api.calls if method == "PUT"]
        self.assertNotIn("sha", puts[0])
        self.assertEqual(puts[1]["sha"], NEXT)

    def test_conflict_is_not_retried_and_outbox_not_acknowledged(self):
        api = FakeGitHub()
        self.task.sync(actor="alice", branch="main", authorized=True, api=api)
        self.act("claim", actor="dev", item_id="code", expected_item_revision=0)
        api.conflict = True
        api.calls.clear()
        result = self.task.sync(actor="alice", branch="main", authorized=True, api=api)
        self.assertTrue(result["needs_reconciliation"])
        self.assertTrue(result["pending_sync"])
        self.assertEqual(len([call for call in api.calls if call[0] == "PUT"]), 1)
        self.assertEqual(json.loads(self.task.events_path.read_text())["outbox"]["revision-2"]["status"], "pending")

    def test_identity_and_authorization_checked_before_write(self):
        api = FakeGitHub()
        cas = team_tasks.GitHubTaskCAS(REPO, "task-13", "main", api=api)
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "authorization"):
            cas.compare_and_swap(actor="alice", content=self.task.inspect(), expected_sha=None)
        api.login = "mallory"
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "identity"):
            cas.compare_and_swap(actor="alice", content=self.task.inspect(), expected_sha=None, authorized=True)
        self.assertFalse(any(call[0] == "PUT" for call in api.calls))

    def test_default_transport_sends_json_body_without_replacing_token(self):
        import github_sync

        class Response(io.BytesIO):
            def __init__(self, value, status):
                super().__init__(json.dumps(value).encode())
                self.status = status

            def getcode(self):
                return self.status

        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-token")
            if request.get_method() == "GET":
                self.assertTrue(request.full_url.endswith("/user"))
                return Response({"login": "alice"}, 200)
            self.assertEqual(request.get_method(), "PUT")
            body = json.loads(request.data)
            self.assertEqual(body["branch"], "main")
            self.assertEqual(body["sha"], BLOB)
            self.assertEqual(json.loads(base64.b64decode(body["content"])), self.task.inspect())
            return Response({"content": {"sha": NEXT}}, 200)

        with mock.patch.object(github_sync, "resolve_token", return_value=("fixture-token", "fixture")), \
                mock.patch.object(github_sync.urllib.request, "urlopen", side_effect=urlopen):
            transport = team_tasks.GitHubTaskCAS(REPO, "task-13", "main")
            result = transport.compare_and_swap(actor="alice", content=self.task.inspect(),
                                                expected_sha=BLOB, authorized=True)
        self.assertEqual(result["status"], 200)
        self.assertEqual(len(requests), 2)

    def test_cross_machine_refresh_discovery_and_duplicate_delivery(self):
        api = FakeGitHub(self.task.inspect())
        other_home = self.enterContext(TemporaryDirectory())
        other = team_tasks.TeamTasks(REPO, "task-13", other_home)
        other.refresh(branch="main", api=api)
        other.refresh(branch="main", api=api)
        other.join(actor="bob", workspace=other_home)
        events = json.loads(other.events_path.read_text())
        self.assertEqual(len(events["inbox"]), 1)
        self.assertEqual(other.inspect()["policy"]["leader_ids"], ["alice", "bob", "carol"])

    def test_refresh_refuses_policy_change_or_pending_local_overwrite(self):
        api = FakeGitHub(self.task.inspect())
        self.task.refresh(branch="main", api=api)
        self.act("claim", actor="dev", item_id="code", expected_item_revision=0)
        with self.assertRaises(team_tasks.RevisionConflict):
            self.task.refresh(branch="main", api=api)
        api.data["policy"]["approval_quorum"] = 1
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "policy"):
            self.task.refresh(branch="main", api=api)

    def test_shared_unknown_private_fields_rejected_before_upload(self):
        data = self.task.inspect()
        data["workspace"] = "C:/private"
        cas = team_tasks.GitHubTaskCAS(REPO, "task-13", "main", api=FakeGitHub())
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "schema"):
            cas.compare_and_swap(actor="alice", content=data, expected_sha=None, authorized=True)

    def test_refresh_rejects_requirement_or_initial_base_contract_changes(self):
        for key, value in (("requirements_revision", "requirements@v2"), ("base_source_commit", NEXT)):
            with self.subTest(field=key):
                api = FakeGitHub(self.task.inspect())
                self.task.refresh(branch="main", api=api)
                before = self.task.inspect()
                api.data[key] = value
                api.data["revision"] += 1
                api.sha = NEXT
                with self.assertRaisesRegex(team_tasks.TeamTaskError, "contract change"):
                    self.task.refresh(branch="main", api=api)
                self.assertEqual(self.task.inspect(), before)

    def test_stale_remote_candidate_cannot_reuse_ready_state_and_votes(self):
        self.finish_work()
        self.propose()
        self.vote("alice")
        self.vote("bob")
        self.act("merge_check", ci_evidence=self.checks())
        valid = self.task.inspect()
        for key, value in (("requirements_revision", "requirements@v2"), ("policy_revision", 2)):
            with self.subTest(field=key):
                stale = copy.deepcopy(valid)
                stale["candidate"][key] = value
                with self.assertRaisesRegex(team_tasks.TeamTaskError, "revision is stale"):
                    team_tasks._validate_remote(stale, REPO, "task-13")
                with self.assertRaisesRegex(team_tasks.TeamTaskError, "revision is stale"):
                    self.task._binding(stale)

    def test_explicit_merge_record_requires_leader_and_readiness(self):
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "after"):
            self.act("record_merge", merge_commit_sha=NEXT, merge_url=f"https://github.com/{REPO}/commit/{NEXT}")
        self.finish_work()
        self.propose()
        self.vote("alice")
        self.vote("bob")
        self.act("merge_check", ci_evidence=self.checks())
        result = self.act("record_merge", merge_commit_sha=NEXT, merge_url=f"https://github.com/{REPO}/commit/{NEXT}")
        self.assertEqual(result["status"], "merged")
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "immutable"):
            self.vote("alice")

    def test_review_repair_reopens_dependent_verification_and_requires_fresh_votes(self):
        self.finish_work()
        self.propose()
        self.vote("alice")
        self.vote("bob")
        self.act("merge_check", ci_evidence=self.checks())
        old_verify_revision = self.task.inspect()["work_items"]["verify"]["revision"]
        self.vote("bob", approved=False)
        repaired = self.act("update", actor="dev", item_id="code", expected_item_revision=2,
                            status="in_progress")
        self.assertEqual(repaired["work_items"]["verify"]["status"], "pending")
        self.assertEqual(repaired["work_items"]["verify"]["owner"], "dev")
        self.assertEqual(repaired["work_items"]["verify"]["artifacts"], [])
        self.assertEqual(repaired["approvals"], {})
        with self.assertRaises(team_tasks.RevisionConflict):
            self.act("update", actor="dev", item_id="verify", expected_item_revision=old_verify_revision,
                     status="complete", artifacts=artifact())
        self.act("update", actor="dev", item_id="code", expected_item_revision=3,
                 status="complete", artifacts=artifact(NEXT))
        with self.assertRaisesRegex(team_tasks.TeamTaskError, "dependencies"):
            self.propose(head=NEXT)
        revision = self.task.inspect()["work_items"]["verify"]["revision"]
        self.act("claim", actor="dev", item_id="verify", expected_item_revision=revision)
        self.act("update", actor="dev", item_id="verify", expected_item_revision=revision + 1,
                 status="complete", artifacts=artifact(NEXT))
        self.propose(head=NEXT)
        self.assertEqual(self.act("merge_check", ci_evidence=self.checks())["status"], "ready_for_review")
        self.vote("alice")
        self.vote("bob")
        self.assertEqual(self.act("merge_check", ci_evidence=self.checks())["status"], "ready_to_merge")


class NativeReviewTests(unittest.TestCase):
    def setUp(self):
        self.policy = {"leader_ids": ["alice", "bob", "carol"], "approval_quorum": 2}
        self.binding = {"head_sha": HEAD, "integration_base_sha": BASE,
                        "requirements_revision": "requirements@v1", "policy_revision": 1}
        self.pull = {"head": {"sha": HEAD}, "base": {"sha": BASE}}

    def review(self, identifier, login, state="APPROVED", commit=HEAD, binding=None):
        return {"id": identifier, "user": {"login": login}, "state": state,
                "commit_id": commit, "body": "kaggle-team-approval:" + json.dumps(binding or self.binding)}

    def check(self, reviews):
        return team_tasks.github_review_quorum(policy=self.policy, binding=self.binding,
                                              pull_request=self.pull, reviews=reviews)

    def test_native_reviews_distinct_authorized_and_exact_binding(self):
        reviews = [self.review(1, "alice"), self.review(2, "alice"), self.review(3, "mallory")]
        self.assertFalse(self.check(reviews)["approved"])
        reviews.append(self.review(4, "bob"))
        self.assertTrue(self.check(reviews)["approved"])
        reviews.append(self.review(5, "bob", "DISMISSED"))
        self.assertFalse(self.check(reviews)["approved"])

    def test_native_stale_commit_or_base_or_missing_attestation_rejected(self):
        reviews = [self.review(1, "alice"), self.review(2, "bob", commit=NEXT)]
        self.assertFalse(self.check(reviews)["approved"])
        reviews[1] = self.review(3, "bob", binding=dict(self.binding, integration_base_sha=NEXT))
        self.assertFalse(self.check(reviews)["approved"])
        reviews[1] = self.review(4, "bob")
        reviews[1]["body"] = "Looks good"
        self.assertFalse(self.check(reviews)["approved"])
        self.pull["base"]["sha"] = NEXT
        self.assertEqual(self.check(reviews)["reason"], "candidate_or_base_changed")

    def test_native_policy_comes_from_fixed_commit_not_candidate(self):
        home = self.enterContext(TemporaryDirectory())
        task = team_tasks.TeamTasks(REPO, "task-13", home)
        protected = task.init(**setup_payload())
        paths = []
        def api(method, path, body=None):
            paths.append(path)
            if "/contents/" in path:
                return {"content": base64.b64encode(json.dumps(protected).encode()).decode()}, "", 200
            if "/reviews?" in path:
                return [self.review(1, "alice"), self.review(2, "bob")], "", 200
            return dict(self.pull, state="open", base={"sha": BASE, "repo": {"full_name": REPO}}), "", 200
        cas = team_tasks.GitHubTaskCAS(REPO, "task-13", "candidate", api=api)
        result = cas.review_authority(pull_number=13, policy_commit_sha=BLOB, binding=self.binding)
        self.assertTrue(result["approved"])
        self.assertFalse(result["merge_authorized"])
        self.assertTrue(paths[0].endswith("ref=" + BLOB))


if __name__ == "__main__":
    unittest.main()
