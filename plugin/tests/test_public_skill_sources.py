"""Read-only public directory projection, exact body cache and real workflow entrypoints."""
import copy
import importlib
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_topic_skills as local_tests
import test_topic_skill_publication as publication_tests
import public_skill_sources as public
import topic_skill_publication as publisher
import topic_skills as topics
import kdense_index

REPO = publication_tests.REPO


class DirectoryGitHub(publication_tests.PublicGitHub):
    def __init__(self):
        super().__init__(); self.bounds = []; self.fail_witness = None

    def __call__(self, method, path, *, body=None, **bounds):
        self.bounds.append(bounds)
        if method == 'GET' and '/contents/skills?ref=' in path:
            self.calls.append((method, path, copy.deepcopy(body)))
            commit = path.split('?ref=', 1)[1]; files = self.trees[self.commits[commit]['tree']]
            names = sorted({name.split('/')[1] for name in files if name.startswith('skills/')})
            return [{'name': name, 'type': 'dir', 'sha': hashlib.sha1(json.dumps({k: v.decode() for k, v in files.items()
                       if k.startswith('skills/' + name + '/')}, sort_keys=True).encode()).hexdigest()} for name in names], '', 200
        if self.fail_witness and '/skills/' + self.fail_witness + '/relax-source.json' in path:
            self.calls.append((method, path, copy.deepcopy(body))); return None, 'offline', 0
        return super().__call__(method, path, body=body)


class InlineMetadataWorker:
    """Isolate provider/process I/O while executing the real reserved refresh path."""
    def __init__(self, name, attempt): self.name = name; self.attempt = attempt; self.returncode = None
    def wait(self, timeout=None):
        if self.returncode is None:
            result = topics.perform_refresh(self.name, self.attempt)
            self.returncode = 0 if result.get('outcome') == 'ok' else 2
        return self.returncode


class PublicSourceTests(unittest.TestCase):
    setUp = local_tests.TopicSkillsTests.setUp
    save = local_tests.TopicSkillsTests.save
    accept = local_tests.TopicSkillsTests.accept

    def backend(self, count=1, *, legacy=False):
        reference = self.accept()['reference']; self.api = DirectoryGitHub(); self.names = []
        files = publisher._public_files(reference, 'relax-topic-bounded-transport', 'public-reviewer', 'Reviewed generic privacy and limits.', renderer_version=1 if legacy else 2)
        for index in range(count):
            name = 'relax-topic-bounded-transport' + (f'-{index}' if count > 1 else ''); self.names.append(name)
            local = dict(files); local['SKILL.md'] = files['SKILL.md'].replace('name: relax-topic-bounded-transport\n', 'name: ' + name + '\n')
            manifest = json.loads(local['relax-source.json']); manifest['native_name'] = name
            manifest['skill_sha256'] = hashlib.sha256(local['SKILL.md'].encode()).hexdigest()
            audit = json.loads(local['audit.json']); audit['public_skill_sha256'] = manifest['skill_sha256']
            local['audit.json'] = publisher._json(audit); manifest['public_audit_sha256'] = hashlib.sha256(local['audit.json'].encode()).hexdigest()
            local['relax-source.json'] = publisher._json(manifest)
            self.api.trees[self.api.tree].update({'skills/' + name + '/' + key: raw.encode() for key, raw in local.items()})
        self.enterContext(mock.patch.object(public.github_sync, 'api', side_effect=self.api))
        self.enterContext(mock.patch.object(public, '_spawn_refresh_worker', side_effect=InlineMetadataWorker))
        public.register('relax-public', REPO, 'main')

    def refresh(self): return topics.refresh('relax-public', 'workflow-start')

    def test_directory_and_small_witness_projection_never_scan_skill_bodies(self):
        self.backend(); result = self.refresh(); snapshot = result['snapshot']
        self.assertEqual(snapshot['body_fetches'], 0); self.assertEqual(snapshot['commit'], 'a' * 40)
        self.assertEqual(snapshot['entries'][0]['metadata_status'], 'summary_available')
        self.assertFalse(any('/SKILL.md' in path for method, path, body in self.api.calls))
        self.assertEqual(self.api.writes(), [])
        self.assertTrue(all(0 < bounds['timeout'] <= 3 and bounds['max_bytes'] == 512 * 1024 for bounds in self.api.bounds))

    def test_partial_commit_cursor_continues_next_real_workflow_without_waiting_a_day(self):
        self.backend(7)
        first = self.refresh()['snapshot']; self.assertEqual(first['witness_read_attempts'], 4)
        self.assertTrue(first['partial']); self.assertEqual(first['metadata_cursor'], 4)
        public.workflow_event('workflow-start'); state = public._source('relax-public')['refresh']['snapshot']
        self.assertFalse(state['partial']); self.assertEqual(state['metadata_cursor'], 7)
        self.assertEqual(state['witness_read_attempts'], 3)
        before = len(self.api.calls); public.workflow_event('workflow-start'); self.assertEqual(len(self.api.calls), before)

    def test_weak_network_partial_progress_and_attempt_budget_survive_next_event(self):
        self.backend(6); self.api.fail_witness = self.names[2]
        result = self.refresh(); snapshot = result['snapshot']
        self.assertFalse(result['refreshed']); self.assertEqual(snapshot['metadata_cursor'], 3)
        self.assertEqual(snapshot['read_outcome'], 'partial_unavailable')
        before = len(self.api.calls); public.workflow_event('task-resume')
        self.assertEqual(len(self.api.calls), before)
        self.assertEqual(public._source('relax-public')['refresh']['outcome'], 'unavailable')

    def test_recommendation_is_offline_unreviewed_and_audited_local_stays_first(self):
        self.backend(); self.refresh(); before = len(self.api.calls)
        with mock.patch.object(kdense_index, 'recommend', return_value={'matches': [], 'indexSize': 0}):
            result = topics.recommend('transport', environment={'python': '3.13'}, hardware=['cpu'])
        self.assertEqual(result['matches'][0]['source'], 'relax-topic-skills')
        external = next(row for row in result['matches'] if row['source'] == 'relax-public-directory')
        self.assertTrue(external['review_required']); self.assertEqual(external['applicability'], 'requires_confirmation')
        self.assertEqual(external['evidence_scope'], 'unreviewed_public_metadata'); self.assertEqual(len(self.api.calls), before)

    def test_body_is_on_demand_then_offline_verified_without_execution(self):
        self.backend(); self.refresh()
        with mock.patch('subprocess.run', side_effect=AssertionError('Do not execute public instructions')):
            selected = public.read('relax-public', self.names[0])
            before = len(self.api.calls); cached = public.read('relax-public', self.names[0], offline=True)
        self.assertIn('## Method', selected['skill']); self.assertEqual(selected['candidate_evidence'], cached['candidate_evidence'])
        self.assertEqual(len(self.api.calls), before); self.assertFalse(selected['installed']); self.assertFalse(selected['reviewed'])

    def test_public_evidence_requires_sanitized_candidate_audit_and_explicit_selection(self):
        self.backend(); self.refresh(); selected = public.read('relax-public', self.names[0])
        payload = copy.deepcopy(self.payload); payload.update(id='reviewed-public-adaptation', title='Public-adaptation transport')
        payload['evidence'] = [selected['candidate_evidence']]; payload['tags'] = ['public-adaptation']
        reference = topics.candidate(payload, 0)['reference']
        reviewed = topics.audit(reference, 'local-reviewer', 'Reviewed public instructions and exact hashes; method has not been rerun.')
        self.assertIn('not independently reexecuted', reviewed['audit']['evidence_scope'])
        self.assertEqual(topics.search('public-adaptation')['skills'], [])
        topics.select(reference, None)
        self.assertEqual(topics.search('public-adaptation')['skills'][0]['reference'], reference)

    def test_visibility_loss_rejects_new_body_read(self):
        self.backend(); self.refresh(); self.api.private = True; self.api.calls.clear()
        with self.assertRaises(ValueError): public.read('relax-public', self.names[0])
        self.assertFalse(any('/SKILL.md' in path for method, path, body in self.api.calls))

    def test_body_tamper_or_cache_tamper_cannot_be_accepted(self):
        self.backend(); self.refresh()
        path = 'skills/' + self.names[0] + '/SKILL.md'; original = self.api.trees[self.api.tree][path]
        self.api.trees[self.api.tree][path] += b'\nchanged\n'
        with self.assertRaises(ValueError): public.read('relax-public', self.names[0])
        self.api.trees[self.api.tree][path] = original; selected = public.read('relax-public', self.names[0])
        cache = public._cache(REPO, 'a' * 40, self.names[0]); (cache / 'SKILL.md').write_bytes(b'changed')
        with self.assertRaises(ValueError): public.verify_cached_evidence(selected['candidate_evidence'])

    def test_new_commit_preserves_old_exact_evidence_and_does_not_install_update(self):
        self.backend(); self.refresh(); first = public.read('relax-public', self.names[0])
        self.api.head = 'c' * 40; self.api.commits[self.api.head] = {'tree': self.api.tree, 'parents': ['a' * 40]}
        public.mark_changed(REPO, 'main', self.api.head); public.workflow_event('workflow-start')
        self.assertEqual(public._source('relax-public')['refresh']['snapshot']['commit'], self.api.head)
        self.assertEqual(public.verify_cached_evidence(first['candidate_evidence'])['commit'], 'a' * 40)
        self.assertNotIn('selections', topics._index())

    def test_changed_commit_does_not_force_retry_after_a_weak_network_failure(self):
        self.backend(); self.refresh(); public.mark_changed(REPO, 'main', 'd' * 40); self.api.fail_witness = self.names[0]
        self.api.head = 'd' * 40; self.api.commits[self.api.head] = {'tree': self.api.tree, 'parents': ['a' * 40]}
        self.api.trees[self.api.tree]['skills/' + self.names[0] + '/audit.json'] += b' '
        public.workflow_event('workflow-start'); before = len(self.api.calls)
        public.workflow_event('task-resume'); self.assertEqual(len(self.api.calls), before)

    def test_legacy_witness_is_visible_without_invented_summary_or_body_scan(self):
        self.backend(legacy=True); result = self.refresh()['snapshot']
        self.assertEqual(result['summary_unavailable'], 1); self.assertFalse(result['partial'])
        self.assertEqual(result['entries'][0]['metadata_status'], 'legacy_witness_without_summary')
        self.assertEqual(public.summaries('transport')[0]['metadata_status'], 'legacy_witness_without_summary')
        self.assertFalse(any('/SKILL.md' in path for method, path, body in self.api.calls))

    def test_cache_capacity_returns_boundary_without_deleting_old_pins(self):
        self.backend(2); self.refresh()
        with mock.patch.object(public, 'MAX_CACHED_SKILLS', 1):
            first = public.read('relax-public', self.names[0]); second = public.read('relax-public', self.names[1])
        self.assertEqual(second['phase'], 'cache_full'); public.verify_cached_evidence(first['candidate_evidence'])

    def _bad_first_witness_continues_after_reload(self, *, missing):
        self.backend(7); path = 'skills/' + self.names[0] + '/relax-source.json'
        if missing: del self.api.trees[self.api.tree][path]
        else: self.api.trees[self.api.tree][path] = b'{malformed witness'
        first = self.refresh()['snapshot']
        self.assertEqual(first['metadata_failed'], 1); self.assertEqual(first['metadata_cursor'], 4)
        self.assertEqual(first['entries'][0]['witness_error']['attempts'], 1)
        importlib.reload(public)
        topics.refresh('relax-public', 'task-resume'); second = public._source('relax-public')['refresh']['snapshot']
        self.assertEqual(second['metadata_pending'], 0); self.assertEqual(second['metadata_failed'], 1)
        self.assertFalse(second['catalogue_complete']); self.assertEqual(second['entries'][0]['witness_error']['attempts'], 1)
        self.assertEqual(sum(bool(row.get('witness_sha256')) for row in second['entries']), 6)
        calls = [path for method, path, body in self.api.calls if '/skills/' + self.names[0] + '/relax-source.json' in path]
        self.assertEqual(len(calls), 1)

    def test_malformed_first_witness_does_not_starve_later_valid_skills_across_restart(self):
        self._bad_first_witness_continues_after_reload(missing=False)

    def test_missing_first_witness_does_not_starve_later_valid_skills_across_restart(self):
        self._bad_first_witness_continues_after_reload(missing=True)

    def test_same_bad_directory_has_two_attempt_budget_until_its_git_identity_changes(self):
        self.backend(); path = 'skills/' + self.names[0] + '/relax-source.json'
        original = self.api.trees[self.api.tree][path]; self.api.trees[self.api.tree][path] = b'{malformed'
        self.refresh(); first = public._source('relax-public')['refresh']['last_attempt']
        with mock.patch.object(topics.time, 'time', return_value=first + topics.REFRESH_TTL_SECONDS + 1): self.refresh()
        failed = public._source('relax-public')['refresh']['snapshot']['entries'][0]['witness_error']
        self.assertEqual(failed['attempts'], 2); self.assertTrue(failed['budget_exhausted'])
        before = len([url for method, url, body in self.api.calls if url.endswith('/relax-source.json?ref=' + 'a' * 40)])
        with mock.patch.object(topics.time, 'time', return_value=first + 2 * topics.REFRESH_TTL_SECONDS + 2): self.refresh()
        self.assertEqual(len([url for method, url, body in self.api.calls if url.endswith('/relax-source.json?ref=' + 'a' * 40)]), before)
        self.api.trees[self.api.tree][path] = original
        self.api.head = 'e' * 40; self.api.commits[self.api.head] = {'tree': self.api.tree, 'parents': ['a' * 40]}
        with mock.patch.object(topics.time, 'time', return_value=first + 3 * topics.REFRESH_TTL_SECONDS + 3): self.refresh()
        self.assertTrue(public._source('relax-public')['refresh']['snapshot']['catalogue_complete'])

    def test_reserved_worker_cli_dispatches_and_checkpoints_before_each_network_witness(self):
        self.backend(2); ticket = topics.begin_refresh('relax-public', 'workflow-start')
        original = self.api
        def inspect_before_get(method, path, *, body=None, **bounds):
            if path.endswith('/relax-source.json?ref=' + 'a' * 40):
                refresh = public._source('relax-public')['refresh']; snapshot = refresh['snapshot']
                self.assertEqual(refresh['attempt_id'], ticket['attempt_id'])
                name = path.split('/skills/', 1)[1].split('/', 1)[0]
                row = next(item for item in snapshot['entries'] if item['name'] == name)
                self.assertEqual(row['metadata_status'], 'witness_read_pending')
                self.assertEqual(row['witness_error']['attempts'], 1)
            return original(method, path, body=body, **bounds)
        with mock.patch.object(public.github_sync, 'api', side_effect=inspect_before_get):
            self.assertEqual(public.main(['--refresh-attempt', 'relax-public', '--attempt-id', ticket['attempt_id']]), 0)
        self.assertEqual(public._source('relax-public')['refresh']['outcome'], 'ok')

    def test_large_cached_directory_has_bounded_actual_index_writes(self):
        self.backend(1000); self.refresh()
        index = topics._index(); state = index['sources']['relax-public']['refresh']; snapshot = state['snapshot']
        for position, row in enumerate(snapshot['entries']):
            if position % 2 == 0:
                raw = self.api.trees[self.api.tree]['skills/' + row['name'] + '/relax-source.json']; witness = json.loads(raw)
                row.update(witness_sha256=hashlib.sha256(raw).hexdigest(), witness_git_blob=publication_tests.blob(raw),
                           skill_sha256=witness['skill_sha256'], metadata_status='summary_available')
                row.update(public._summary(witness)); row.pop('witness_error', None)
            else:
                for key in ('witness_sha256', 'witness_git_blob', 'skill_sha256'): row.pop(key, None)
                row.update(metadata_status='witness_read_error', witness_error={'attempts': 2,
                    'last_attempt': public.time.time(), 'error_type': 'ValueError', 'http_status': 404,
                    'commit': row['commit'], 'directory_sha': row['directory_sha'],
                    'retry_after': public.time.time() + topics.REFRESH_TTL_SECONDS, 'budget_exhausted': True})
        snapshot.update(metadata_pending=0, metadata_failed=500, metadata_cursor=1000, partial=True, catalogue_complete=False)
        topics._write(topics.store_root() / 'index.json', index)
        ticket = topics.begin_refresh('relax-public', 'source-changed'); self.api.calls.clear()
        writes = []; original = topics._write
        def bounded_write(path, value):
            if Path(path).name == 'index.json':
                writes.append(path)
                self.assertLessEqual(len(writes), 3, 'Cached/skipped rows must not rewrite the entire index individually')
            return original(path, value)
        with mock.patch.object(topics, '_write', side_effect=bounded_write):
            result = topics.perform_refresh('relax-public', ticket['attempt_id'])
        self.assertTrue(result['refreshed']); self.assertLessEqual(len(writes), 3)
        self.assertFalse(any('/relax-source.json' in path for method, path, body in self.api.calls))


if __name__ == '__main__': unittest.main()
