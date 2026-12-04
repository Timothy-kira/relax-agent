"""Actual topic/archive lifecycle with provider I/O isolated; no publisher code is executed."""
import base64
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_topic_skills as local_topic_tests
from test_github_artifact_store import FakeGitHub, FakeTransfer, REPO
import github_artifact_store as archives
import topic_skills as topics
import kaggle_cli


class CatalogueGitHub(FakeGitHub):
    def __init__(self):
        super().__init__(); self.actor = 'alice'; self.drop_catalogue_reply = False
        self.drop_catalogue_write = False; self.conflict_catalogue = False

    def __call__(self, method, path, *, body=None):
        if path == '/user':
            self.calls.append((method, path, copy.deepcopy(body)))
            return {'login': self.actor}, '', 200
        catalogue = '/contents/' + topics.CATALOG_PATH in path
        if catalogue and method == 'PUT':
            old = self.objects.get(topics.CATALOG_PATH, {})
            if self.conflict_catalogue or body.get('sha') != old.get('sha'):
                self.calls.append((method, path, copy.deepcopy(body)))
                return None, 'conflict', 409
            if self.drop_catalogue_write:
                self.calls.append((method, path, copy.deepcopy(body)))
                return None, 'unknown', 0
        result, error, status = super().__call__(method, path, body=body)
        if catalogue and method == 'GET' and status == 200:
            result.update(encoding='base64', content=base64.b64encode(self.blobs[result['sha']]).decode())
        if catalogue and method == 'PUT' and self.drop_catalogue_reply:
            return None, 'reply lost', 0
        return result, error, status


class TopicSharingTests(unittest.TestCase):
    setUp = local_topic_tests.TopicSkillsTests.setUp
    save = local_topic_tests.TopicSkillsTests.save
    accept = local_topic_tests.TopicSkillsTests.accept

    def backend(self):
        self.api = CatalogueGitHub(); self.transfer = FakeTransfer(self.api)
        def make(repo=None, branch=None):
            return archives.GitHubArchive(REPO, root=topics.credentials.home_dir(), api=self.api, transfer=self.transfer)
        self.factory = make
        self.enterContext(mock.patch.object(topics, '_archive', side_effect=make))
        make().configure(actor='alice', authorized=True)

    def publish(self):
        row = self.accept(); self.assertTrue(topics.share(row['reference'], authorized=True)['ok']); return row['reference']

    def subscriber(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        patch = mock.patch.dict(os.environ, {'KAGGLE_AGENT_HOME': directory})
        patch.start(); self.addCleanup(patch.stop); self.api.actor = 'bob'
        self.factory().configure(actor='bob', authorized=True)
        return directory

    def test_private_publish_two_store_import_review_and_native_rollback(self):
        self.backend(); first = self.publish(); publisher = os.environ['KAGGLE_AGENT_HOME']
        subscriber = self.subscriber(); topics.subscribe('infra', first)
        before = len(self.api.writes())
        topics.pull('infra', first, 0)
        self.assertEqual(topics.search()['skills'], [])
        with mock.patch.object(topics.sources, 'get', side_effect=AssertionError('Publisher evidence is not local')):
            reviewed = topics.audit(first, 'bob-reviewer', 'Reviewed publisher evidence assertions and bounded conditions.')
        self.assertIn('not independently reexecuted', reviewed['audit']['evidence_scope'])
        self.assertEqual(topics.search()['skills'], [])
        topics.select(first, None)
        native = Path(subscriber) / 'native-skills'
        result = topics.native_export(first, str(native))
        self.assertEqual(result['commands_executed'], 0)
        body = (native / result['managed_name'] / 'SKILL.md').read_text()
        self.assertTrue(body.startswith('---\nname: relax-topic-bounded-transport\n'))
        self.assertIn('## Tested environment and evidence', body)
        self.assertFalse(result['capabilities']['host_load_verified'])
        self.assertEqual(len(self.api.writes()), before)
        with mock.patch.dict(os.environ, {'KAGGLE_AGENT_HOME': publisher}):
            self.api.actor = 'alice'; self.payload['method'] = 'Recover a read with a shorter measured deadline.'
            second = topics.candidate(self.payload, 1)['reference']
            topics.audit(second, 'alice-reviewer', 'Checked changed deadline and failure boundary.')
            topics.share(second, authorized=True)
        self.api.actor = 'bob'
        self.assertEqual(topics.updates('infra')['updates'][0]['reference'], second)
        topics.pull('infra', second, 1); topics.audit(second, 'bob-reviewer', 'Reviewed the update explicitly.')
        self.assertEqual(topics.search()['skills'][0]['reference'], first)
        topics.select(second, first); topics.native_export(second, str(native), expected_reference=first)
        topics.select(first, second); topics.native_export(first, str(native), expected_reference=second)
        self.assertEqual(topics.native_status(first, str(native))['manifest']['reference'], first)
        self.assertEqual(topics.read(second)['metadata']['status'], 'audited')

    def test_snapshot_and_json_cannot_authorize_sharing(self):
        self.backend(); reference = self.accept()['reference']; count = len(self.api.writes())
        with self.assertRaises(ValueError):
            topics.dispatch({'action': 'share', 'reference': reference, 'authorized': True})
        self.assertEqual(len(self.api.writes()), count)
        with mock.patch.object(sys, 'stderr', new_callable=io.StringIO):
            code = kaggle_cli.main(['topics', 'share', '--json', json.dumps({'reference': reference, 'authorized': True})])
        self.assertEqual(code, 2)

    def test_cli_remote_authorization_routes_to_real_archive(self):
        self.backend(); reference = self.accept()['reference']
        with mock.patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
            code = kaggle_cli.main(['topics', 'share', '--authorize-remote-write', '--json', json.dumps({'reference': reference})])
        self.assertEqual(code, 0); result = json.loads(output.getvalue())
        self.assertTrue(result['ok']); self.assertEqual(result['visibility'], 'private')
        self.assertFalse(result['access_granted'])

    def test_candidate_cannot_be_shared_and_public_repository_is_rejected(self):
        self.backend(); reference = self.save()['reference']
        with self.assertRaises(ValueError): topics.share(reference, authorized=True)
        topics.audit(reference, 'reviewer', 'Checked.'); self.api.private = False
        with self.assertRaises(ValueError): topics.share(reference, authorized=True)
        self.assertEqual(self.api.writes(), [])

    def test_uncertain_catalogue_write_never_replays(self):
        self.backend(); reference = self.accept()['reference']; self.api.drop_catalogue_write = True
        first = topics.share(reference, authorized=True)
        self.assertEqual(first['phase'], 'write_unknown'); before = len(self.api.writes())
        second = topics.share(reference, authorized=True)
        self.assertTrue(second['needs_reconciliation']); self.assertEqual(len(self.api.writes()), before)

    def test_lost_reply_reconciles_exact_existing_entry_without_rewrite(self):
        self.backend(); reference = self.accept()['reference']; self.api.drop_catalogue_reply = True
        self.assertFalse(topics.share(reference, authorized=True)['ok']); before = len(self.api.writes())
        result = topics.share(reference, authorized=True)
        self.assertTrue(result['ok']); self.assertTrue(result['idempotent']); self.assertEqual(len(self.api.writes()), before)

    def test_conflict_does_not_overwrite_remote_catalogue(self):
        self.backend(); reference = self.accept()['reference']; self.api.conflict_catalogue = True
        result = topics.share(reference, authorized=True)
        self.assertEqual(result['phase'], 'conflict'); self.assertNotIn(topics.CATALOG_PATH, self.api.objects)

    def test_offline_pinned_import_uses_verified_cache_without_provider_call(self):
        self.backend(); reference = self.publish(); self.subscriber(); topics.subscribe('infra', reference)
        topics.pull('infra', reference, 0); before = len(self.api.calls); self.api.offline = True
        self.assertTrue(topics.pull('infra', reference, 1, offline=True)['deduplicated'])
        self.assertEqual(len(self.api.calls), before)
        with self.assertRaises(ValueError): topics.pull('infra', 'bounded-transport@2', 1, offline=True)

    def test_imported_publisher_audit_tampering_and_bad_evidence_are_rejected(self):
        self.backend(); reference = self.publish(); self.subscriber(); topics.subscribe('infra', reference); topics.pull('infra', reference, 0)
        path = topics._directory(reference) / 'publisher-audit.json'; value = json.loads(path.read_text()); value['findings'] = 'changed'
        path.write_text(json.dumps(value))
        with self.assertRaises(ValueError): topics.audit(reference, 'reviewer', 'Checked.')
        bundle = {'schema': 'topic-skill-bundle/v1', 'reference': reference, 'experience': self.payload,
                  'skill': 'untrusted text', 'audit': {'content_sha256': topics._hash(self.payload)}}
        bundle['experience'] = copy.deepcopy(self.payload); bundle['experience']['evidence'] = ['not an object']
        bundle['audit']['content_sha256'] = topics._hash(bundle['experience'])
        with self.assertRaises(ValueError): topics._import_payload(bundle)

    def test_native_export_refuses_unmanaged_or_modified_user_skill(self):
        reference = self.accept()['reference']; destination = Path(self.folder.name) / 'native'
        target = destination / 'relax-topic-bounded-transport'; target.mkdir(parents=True)
        (target / 'SKILL.md').write_text('user authored')
        with self.assertRaises(ValueError): topics.native_export(reference, str(destination))
        self.assertEqual((target / 'SKILL.md').read_text(), 'user authored')

    def test_same_name_revision_from_another_origin_cannot_replace_local_history(self):
        self.backend(); reference = self.publish(); original = topics.read(reference)
        topics.subscribe('another-origin', reference)
        with self.assertRaisesRegex(ValueError, 'collision'):
            topics.pull('another-origin', reference, 1)
        self.assertEqual(topics.read(reference), original)

    def test_native_dirty_content_is_not_overwritten_even_if_sidecar_hash_is_edited(self):
        reference = self.accept()['reference']; destination = Path(self.folder.name) / 'native'
        installed = topics.native_export(reference, str(destination)); directory = destination / installed['managed_name']
        raw = (directory / 'SKILL.md').read_bytes() + b'\nlocal edits\n'; (directory / 'SKILL.md').write_bytes(raw)
        manifest = json.loads((directory / 'relax-source.json').read_text())
        import hashlib
        manifest['skill_sha256'] = hashlib.sha256(raw).hexdigest()
        (directory / 'relax-source.json').write_text(json.dumps(manifest))
        with self.assertRaises(ValueError): topics.native_export(reference, str(destination), expected_reference=reference)
        self.assertEqual((directory / 'SKILL.md').read_bytes(), raw)

    def test_deprecation_preserves_evidence_and_requires_explicit_alternative(self):
        reference = self.accept()['reference']; before = topics.read(reference)
        topics.deprecate(reference, 'New evidence invalidates this context')
        self.assertEqual(topics.search()['skills'], []); self.assertEqual(topics.read(reference), before)
        with self.assertRaises(ValueError): topics.select(reference, None)
        with self.assertRaises(ValueError): topics.deprecate(reference, 'Rewrite history')


if __name__ == '__main__': unittest.main()
