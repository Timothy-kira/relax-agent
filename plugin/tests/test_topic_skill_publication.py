"""One-commit public skill publication, with real proposal code and isolated GitHub I/O."""
import base64
import copy
import difflib
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest import mock
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_topic_skills as local_tests
import topic_skills as topics
import topic_skill_publication as public
import kaggle_cli

REPO = 'timothy-kira/relax-agent'
NAME = 'relax-topic-bounded-transport'


def blob(raw):
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


class PublicGitHub:
    def __init__(self):
        self.calls = []; self.private = False; self.push = True; self.actor = {'id': 123, 'login': 'example-user'}
        self.head = 'a' * 40; self.tree = 'b' * 40
        self.trees = {self.tree: {'README.md': b'independent public skill library\n'}}
        self.commits = {self.head: {'tree': self.tree, 'parents': []}}
        self.lose_reply = None; self.drop_ref_write = False; self.ref_conflict = False; self.forbidden = None
        self.corrupt_commit_parent = False

    def __call__(self, method, path, *, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if path == '/repos/' + REPO:
            return {'id': 900, 'full_name': REPO, 'private': self.private, 'permissions': {'push': self.push}}, '', 200
        if path == '/user': return copy.deepcopy(self.actor), '', 200
        if path == f'/repos/{REPO}/git/ref/heads/main':
            return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': self.head}}, '', 200
        if '/git/commits/' in path and method == 'GET':
            sha = path.rsplit('/', 1)[1]; item = self.commits[sha]
            return {'sha': sha, 'tree': {'sha': item['tree']}, 'parents': [{'sha': parent} for parent in item['parents']]}, '', 200
        if '/contents/' in path and method == 'GET':
            relative, commit = path.split('/contents/', 1)[1].split('?ref=')
            relative = unquote(relative); files = self.trees[self.commits[commit]['tree']]
            if relative in files:
                raw = files[relative]
                return {'type': 'file', 'size': len(raw), 'sha': blob(raw), 'encoding': 'base64',
                        'content': base64.b64encode(raw).decode()}, '', 200
            prefix = relative + '/'
            entries = [{'name': name[len(prefix):], 'type': 'file'} for name in files if name.startswith(prefix)]
            return (entries, '', 200) if entries else (None, 'not found', 404)
        route = path.rsplit('/', 1)[1]
        if method == 'POST' and route == 'trees':
            if self.forbidden == 'tree': return None, 'denied', 403
            files = dict(self.trees[body['base_tree']])
            for item in body['tree']:
                if item['mode'] != '100644' or item['type'] != 'blob': raise AssertionError('Only normal skill files')
                files[item['path']] = item['content'].encode()
            sha = hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest(); self.trees[sha] = files
            return (None, 'unknown', 0) if self.lose_reply == 'tree' else ({'sha': sha}, '', 201)
        if method == 'POST' and route == 'commits':
            if self.forbidden == 'commit': return None, 'denied', 403
            sha = hashlib.sha1(json.dumps(body, sort_keys=True).encode()).hexdigest()
            self.commits[sha] = {'tree': body['tree'], 'parents': body['parents']}
            if self.corrupt_commit_parent: self.commits[sha]['parents'] = ['f' * 40]
            return (None, 'unknown', 0) if self.lose_reply == 'commit' else ({'sha': sha}, '', 201)
        if method == 'PATCH' and path == f'/repos/{REPO}/git/refs/heads/main':
            if body['force'] is not False: raise AssertionError('Force pushes are forbidden')
            if self.ref_conflict or self.commits[body['sha']]['parents'] != [self.head]:
                return None, 'not fast forward', 422
            if not self.drop_ref_write: self.head = body['sha']
            return (None, 'unknown', 0) if self.lose_reply == 'ref' else ({'object': {'sha': self.head}}, '', 200)
        raise AssertionError('Unexpected publication API: ' + method + ' ' + path)

    def writes(self): return [row for row in self.calls if row[0] in {'POST', 'PUT', 'PATCH', 'DELETE'}]


class TopicPublicPublicationTests(unittest.TestCase):
    setUp = local_tests.TopicSkillsTests.setUp
    save = local_tests.TopicSkillsTests.save
    accept = local_tests.TopicSkillsTests.accept

    def setup_api(self):
        self.api = PublicGitHub()
        self.enterContext(mock.patch.object(public.github_sync, 'api', side_effect=self.api))

    def prepare(self, reference=None, expected=None):
        if reference is None: reference = self.accept()['reference']
        return public.prepare(reference, REPO, 'main', NAME, 'public-reviewer',
                              'Reviewed generic method, privacy, conditions and counterexamples; no private logs included.', expected)

    def test_prepare_has_reviewable_diff_without_provider_write_or_private_coordinates(self):
        self.setup_api(); result = self.prepare()
        self.assertEqual(self.api.writes(), []); self.assertFalse(result['published'])
        text = json.dumps(result['diffs'])
        self.assertIn('not an official', text); self.assertNotIn('s-method', text)
        self.assertNotIn('s-method', json.dumps(public._proposal(result['proposal'])))
        self.assertEqual(set(result['files']), public.FILES)

    def test_one_commit_keeps_unrelated_files_and_uses_noreply_identity(self):
        self.setup_api(); proposal = self.prepare()['proposal']; result = public.publish(proposal, authorized=True)
        self.assertTrue(result['ok']); self.assertEqual(result['mutation_calls'], 3)
        files = self.api.trees[self.api.commits[self.api.head]['tree']]
        self.assertEqual(files['README.md'], b'independent public skill library\n')
        self.assertEqual({path for path in files if path.startswith('skills/')}, {'skills/' + NAME + '/' + item for item in public.FILES})
        commit_body = next(body for method, path, body in self.api.writes() if path.endswith('/git/commits'))
        self.assertEqual(commit_body['author']['email'], '123+example-user@users.noreply.github.com')
        before = len(self.api.writes()); self.assertTrue(public.publish(proposal, authorized=True)['ok'])
        self.assertEqual(len(self.api.writes()), before)

    def test_request_json_and_review_text_cannot_authorize_publication(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        with self.assertRaises(ValueError): topics.dispatch({'action': 'public-publish', 'proposal': proposal, 'authorized': True})
        with mock.patch.object(sys, 'stderr', new_callable=io.StringIO):
            code = kaggle_cli.main(['topics', 'public-publish', '--json', json.dumps({'proposal': proposal, 'authorized': True})])
        self.assertEqual(code, 2); self.assertEqual(self.api.writes(), [])

    def test_explicit_cli_publication_routes_to_real_adapter(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        with mock.patch.object(sys, 'stdout', new_callable=io.StringIO) as stream:
            code = kaggle_cli.main(['topics', 'public-publish', '--authorize-public-publish', '--json', json.dumps({'proposal': proposal})])
        self.assertEqual(code, 0); self.assertTrue(json.loads(stream.getvalue())['ok'])

    def test_target_allowlist_visibility_and_real_permissions_are_enforced(self):
        self.setup_api(); reference = self.accept()['reference']
        with self.assertRaises(ValueError): public.prepare(reference, 'someone/another-repo', 'main', NAME, 'reviewer', 'Checked.', None)
        self.assertEqual(self.api.calls, [])
        self.api.private = True
        with self.assertRaises(ValueError): self.prepare(reference)
        self.api.private = False; proposal = self.prepare(reference)['proposal']; self.api.push = False
        with self.assertRaises(ValueError): public.publish(proposal, authorized=True)
        self.assertEqual(self.api.writes(), [])

    def test_old_task_material_and_email_are_rejected_before_any_remote_call(self):
        self.setup_api(); self.payload['method'] = 'Specific Task13 source and output to reuse.'
        reference = self.accept()['reference']
        with self.assertRaises(ValueError): self.prepare(reference)
        self.assertEqual(self.api.calls, [])
        self.payload['method'] = 'Notify a personal mailbox: private-person@example.invalid'
        reference = topics.candidate(self.payload, 1)['reference']; topics.audit(reference, 'reviewer', 'Generic local audit.')
        with self.assertRaises(ValueError): self.prepare(reference)
        self.assertEqual(self.api.calls, [])

    def test_changed_branch_and_ref_conflict_do_not_overwrite(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.head = 'c' * 40
        self.assertEqual(public.publish(proposal, authorized=True)['phase'], 'conflict'); self.assertEqual(self.api.writes(), [])
        self.api.head = 'a' * 40
        with mock.patch.object(public.datetime, 'datetime') as clock:
            clock.now.return_value.isoformat.return_value = '2030-01-01T00:00:00+00:00'
            second = self.prepare()['proposal']
        self.api.ref_conflict = True
        result = public.publish(second, authorized=True)
        self.assertEqual(result['phase'], 'conflict'); self.assertEqual(self.api.head, 'a' * 40)
        before = len(self.api.writes()); public.publish(second, authorized=True); self.assertEqual(len(self.api.writes()), before)

    def test_unknown_tree_or_commit_reply_is_never_replayed(self):
        self.setup_api()
        for stage in ('tree', 'commit'):
            with self.subTest(stage=stage):
                self.api.lose_reply = stage
                with mock.patch.object(public.datetime, 'datetime') as clock:
                    clock.now.return_value.isoformat.return_value = '2030-01-0' + str(len(self.api.writes()) + 1) + 'T00:00:00+00:00'
                    proposal = self.prepare()['proposal']
                first = public.publish(proposal, authorized=True); before = len(self.api.writes())
                self.assertEqual(first['phase'], stage + '_unknown'); self.assertTrue(first['manual_resolution_required'])
                second = public.publish(proposal, authorized=True)
                self.assertFalse(second['mutation_replayed']); self.assertEqual(len(self.api.writes()), before)

    def test_unknown_reference_reply_is_resolved_only_by_exact_readback(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.lose_reply = 'ref'
        result = public.publish(proposal, authorized=True)
        self.assertTrue(result['ok']); self.assertEqual(result['mutation_calls'], 3)
        before = len(self.api.writes()); self.assertTrue(public.reconcile(proposal)['ok']); self.assertEqual(len(self.api.writes()), before)

    def test_unapplied_unknown_reference_is_not_retried(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.lose_reply = 'ref'; self.api.drop_ref_write = True
        self.assertEqual(public.publish(proposal, authorized=True)['phase'], 'ref_unknown')
        before = len(self.api.writes()); result = public.publish(proposal, authorized=True)
        self.assertFalse(result['mutation_replayed']); self.assertEqual(len(self.api.writes()), before)

    def test_managed_public_update_requires_exact_old_ref_and_rejects_dirty_upstream(self):
        self.setup_api(); first = self.prepare()['proposal']; public.publish(first, authorized=True)
        self.payload['method'] = 'Recover an interrupted read under a smaller measured deadline.'
        reference = topics.candidate(self.payload, 1)['reference']; topics.audit(reference, 'reviewer', 'Checked new limit.')
        with self.assertRaises(ValueError): self.prepare(reference)
        proposal = self.prepare(reference, 'bounded-transport@1')['proposal']; self.assertTrue(public.publish(proposal, authorized=True)['ok'])
        current = self.api.trees[self.api.commits[self.api.head]['tree']]
        current['skills/' + NAME + '/SKILL.md'] += b'\ndirty upstream\n'
        with self.assertRaises(ValueError): self.prepare(reference, 'bounded-transport@2')

    def test_tampered_proposal_cannot_publish(self):
        self.setup_api(); proposal = self.prepare()['proposal']; path = public._directory(proposal) / 'proposal.json'
        value = json.loads(path.read_text()); value['files']['SKILL.md'] += '\nchanged\n'; path.write_text(json.dumps(value))
        with self.assertRaises(ValueError): public.publish(proposal, authorized=True)
        self.assertEqual(self.api.writes(), [])

    def test_explicit_api_rejection_is_distinct_from_unknown_write_and_not_retried(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.forbidden = 'tree'
        result = public.publish(proposal, authorized=True)
        self.assertEqual(result['phase'], 'rejected'); self.assertFalse(result['manual_resolution_required'])
        before = len(self.api.writes()); public.publish(proposal, authorized=True)
        self.assertEqual(len(self.api.writes()), before)

    def test_deprecation_blocks_new_publication_but_preserves_existing_fixed_receipt(self):
        self.setup_api(); first = self.prepare()['proposal']; published = public.publish(first, authorized=True)
        topics.deprecate('bounded-transport@1', 'Evidence scope changed; retain historical witness.')
        self.assertEqual(public.reconcile(first)['commit'], published['commit'])
        with self.assertRaises(ValueError): self.prepare('bounded-transport@1')

    def test_even_rehashed_proposal_cannot_replace_unrelated_base_tree(self):
        self.setup_api(); original = self.prepare()['proposal']; value = public._proposal(original)
        value['base_tree'] = 'f' * 40; changed = topics._hash(value)
        directory = public._directory(changed); directory.mkdir(parents=True)
        topics._write(directory / 'proposal.json', value)
        with self.assertRaises(ValueError): public.publish(changed, authorized=True)
        self.assertEqual(self.api.writes(), [])

    def test_created_commit_parent_is_read_back_before_branch_update(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.corrupt_commit_parent = True
        result = public.publish(proposal, authorized=True)
        self.assertFalse(result['ok']); self.assertEqual(self.api.head, 'a' * 40)
        self.assertEqual([method for method, path, body in self.api.writes()], ['POST', 'POST'])

    def test_successful_http_nonobject_write_replies_keep_unknown_and_never_replay(self):
        self.setup_api(); case = 0
        for stage in ('tree', 'commit'):
            for reply in ('upstream gateway html', [], None):
                with self.subTest(stage=stage, reply=reply):
                    case += 1
                    with mock.patch.object(public.datetime, 'datetime') as clock:
                        clock.now.return_value.isoformat.return_value = f'2031-01-01T00:00:{case:02d}+00:00'
                        proposal = self.prepare()['proposal']
                    def malformed(method, path, *, body=None):
                        result = self.api(method, path, body=body)
                        if method == 'POST' and path.endswith('/git/' + ('trees' if stage == 'tree' else 'commits')):
                            return copy.deepcopy(reply), '', 200
                        return result
                    with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
                        result = public.publish(proposal, authorized=True)
                        self.assertEqual(result['phase'], stage + '_unknown')
                        self.assertTrue(result['manual_resolution_required'])
                        self.assertEqual(public._state(proposal)['phase'], stage + '_unknown')
                        before = len(self.api.writes()); public.publish(proposal, authorized=True)
                        self.assertEqual(len(self.api.writes()), before)
                    self.assertFalse(any(method == 'PATCH' for method, path, body in self.api.writes()))
                    self.assertNotIn('upstream gateway html', json.dumps(result))

    def test_malformed_prepare_commit_or_reference_is_typed_read_error_without_write(self):
        self.setup_api()
        cases = [('commit', 'gateway html'), ('commit', []), ('commit', None),
                 ('commit', {'tree': []}), ('commit', {'tree': None}),
                 ('reference', {'ref': 'refs/heads/main', 'object': None})]
        for endpoint, reply in cases:
            with self.subTest(endpoint=endpoint, reply=reply):
                def malformed(method, path, *, body=None):
                    result = self.api(method, path, body=body)
                    if method == 'GET' and ((endpoint == 'commit' and '/git/commits/' in path)
                                             or (endpoint == 'reference' and '/git/ref/heads/' in path)):
                        return copy.deepcopy(reply), '', 200
                    return result
                with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
                    with self.assertRaisesRegex(public.PublicResponseError, 'invalid JSON shape'):
                        self.prepare()
                self.assertEqual(self.api.writes(), [])

    def test_malformed_created_commit_read_keeps_known_commit_without_ref_write(self):
        self.setup_api()
        replies = ['gateway html', [], None, {'tree': []},
                   {'tree': {'sha': 'b' * 40}, 'parents': None},
                   {'tree': {'sha': 'b' * 40}, 'parents': ['not an object']}]
        for case, reply in enumerate(replies):
            with self.subTest(reply=reply):
                with mock.patch.object(public.datetime, 'datetime') as clock:
                    clock.now.return_value.isoformat.return_value = f'2032-01-01T00:00:{case:02d}+00:00'
                    proposal = self.prepare()['proposal']
                def malformed(method, path, *, body=None):
                    result = self.api(method, path, body=body)
                    if method == 'GET' and '/git/commits/' in path and not path.endswith('/' + 'a' * 40):
                        value = copy.deepcopy(reply)
                        if isinstance(value, dict) and isinstance(value.get('tree'), dict):
                            value['tree']['sha'] = result[0]['tree']['sha']
                        return value, '', 200
                    return result
                with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
                    result = public.publish(proposal, authorized=True)
                self.assertEqual(result['phase'], 'commit_created')
                self.assertEqual(public._state(proposal)['phase'], 'commit_created')
                self.assertIn('commit', public._state(proposal))
                self.assertEqual(self.api.head, 'a' * 40)
                self.assertFalse(any(method == 'PATCH' for method, path, body in self.api.writes()))

    def test_failed_reconciliation_read_preserves_unknown_as_structured_result(self):
        self.setup_api(); proposal = self.prepare()['proposal']; armed = False
        def malformed(method, path, *, body=None):
            nonlocal armed
            result = self.api(method, path, body=body)
            if method == 'POST' and path.endswith('/git/trees'):
                armed = True; return 'gateway html', '', 200
            if armed and path == '/user': return 'gateway html', '', 200
            return result
        with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
            result = public.publish(proposal, authorized=True); before = len(self.api.writes())
            again = public.publish(proposal, authorized=True)
        self.assertEqual(result['phase'], 'tree_unknown'); self.assertEqual(result['read_outcome'], 'unavailable')
        self.assertEqual(again['phase'], 'tree_unknown'); self.assertFalse(again['mutation_replayed'])
        self.assertEqual(public._state(proposal)['phase'], 'tree_unknown'); self.assertEqual(len(self.api.writes()), before)

    def test_successful_http_nonobject_ref_reply_uses_readback_without_repeating_write(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        def malformed(method, path, *, body=None):
            result = self.api(method, path, body=body)
            return ('gateway html', '', 200) if method == 'PATCH' else result
        with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
            result = public.publish(proposal, authorized=True)
        self.assertTrue(result['ok']); self.assertEqual(result['mutation_calls'], 3)
        self.assertEqual([method for method, path, body in self.api.writes()], ['POST', 'POST', 'PATCH'])

    def test_read_rejection_after_commit_does_not_reclassify_the_completed_write_as_rejected(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        def forbidden_read(method, path, *, body=None):
            result = self.api(method, path, body=body)
            if method == 'GET' and '/git/commits/' in path and not path.endswith('/' + 'a' * 40):
                return None, 'forbidden', 403
            return result
        with mock.patch.object(public.github_sync, 'api', side_effect=forbidden_read):
            result = public.publish(proposal, authorized=True)
        self.assertEqual(result['phase'], 'commit_created')
        self.assertEqual(public._state(proposal)['phase'], 'commit_created')
        self.assertEqual([method for method, path, body in self.api.writes()], ['POST', 'POST'])

    def test_new_witness_summary_and_legacy_renderer_receipts_survive_upgrade(self):
        self.setup_api(); prepared = self.prepare()['proposal']; current = public._proposal(prepared)
        self.assertEqual(current['renderer_version'], 2)
        self.assertEqual(json.loads(current['files']['relax-source.json'])['summary']['environment'], {'python': '3.13'})
        legacy = copy.deepcopy(current); legacy.pop('renderer_version')
        legacy['files'] = public._public_files(legacy['reference'], legacy['name'], legacy['reviewer'], legacy['findings'], renderer_version=1)
        legacy['diffs'] = {name: ''.join(difflib.unified_diff([], raw.splitlines(True), fromfile='base/' + name, tofile='proposal/' + name))
                           for name, raw in legacy['files'].items()}
        identifier = topics._hash(legacy); directory = public._directory(identifier); directory.mkdir(parents=True)
        topics._write(directory / 'proposal.json', legacy)
        self.assertTrue(public.publish(identifier, authorized=True)['ok'])
        self.assertTrue(public.reconcile(identifier)['ok'])
        self.assertNotIn('summary', json.loads(public._proposal(identifier)['files']['relax-source.json']))

    def test_successful_patch_and_failed_read_keep_distinct_sanitized_diagnostics(self):
        self.setup_api(); proposal = self.prepare()['proposal']; armed = False
        secret = 'sensitive-error-detail-never-persist'
        def fail_read(method, path, *, body=None):
            nonlocal armed
            result = self.api(method, path, body=body)
            if method == 'PATCH':
                armed = True
                return result[0], public.github_sync._ApiErrorText('', request_id='ABCD:1234:ABCD:5678', response_status=200), 200
            if armed and '/git/ref/heads/' in path:
                cause = urllib.error.URLError(TimeoutError(secret))
                return None, public.github_sync._ApiErrorText(secret, cause), 0
            return result
        with mock.patch.object(public.github_sync, 'api', side_effect=fail_read):
            result = public.publish(proposal, authorized=True); count = len(self.api.writes())
            again = public.publish(proposal, authorized=True)
        self.assertFalse(result['ok']); self.assertEqual(result['phase'], 'ref_unknown')
        self.assertEqual(len(self.api.writes()), count); self.assertFalse(again['mutation_replayed'])
        state = public._state(proposal); write = state['write_diagnostic']; read = state['read_failure_diagnostic']
        self.assertEqual((write['operation'], write['http_status'], write['outcome']), ('update_ref', 200, 'response_validated'))
        self.assertEqual(write['request_id'], 'ABCD:1234:ABCD:5678')
        self.assertEqual((read['method'], read['http_status'], read['operation']), ('GET', 0, 'read_ref'))
        self.assertEqual(read['exception_chain'], ['PublicRequestError', 'URLError', 'TimeoutError'])
        self.assertNotIn(secret, json.dumps(state)); self.assertNotIn(secret, json.dumps(result))
        self.assertTrue(public.reconcile(proposal)['ok'])

    def test_unknown_unapplied_patch_has_read_only_recovery_requirements_without_retry(self):
        self.setup_api(); proposal = self.prepare()['proposal']; self.api.drop_ref_write = True
        secret = 'raw-transport-reason-never-store'
        def failed_patch(method, path, *, body=None):
            result = self.api(method, path, body=body)
            if method == 'PATCH':
                return None, public.github_sync._ApiErrorText(secret, urllib.error.URLError(TimeoutError(secret))), 0
            return result
        with mock.patch.object(public.github_sync, 'api', side_effect=failed_patch):
            result = public.publish(proposal, authorized=True); count = len(self.api.writes())
            again = public.publish(proposal, authorized=True)
        self.assertEqual(len(self.api.writes()), count); self.assertFalse(again['mutation_replayed'])
        self.assertTrue(result['manual_resolution_required'])
        recovery = result['read_only_recovery']; state = public._state(proposal)
        self.assertEqual(recovery['known_commit'], state['commit'])
        self.assertEqual(recovery['observed_head'], 'a' * 40)
        self.assertFalse(recovery['preconditions_verified']); self.assertTrue(recovery['authorization_required'])
        self.assertEqual(recovery['writes_performed'], 0)
        self.assertEqual(state['write_diagnostic']['http_status'], 0)
        self.assertEqual(state['write_diagnostic']['exception_chain'], ['PublicRequestError', 'URLError', 'TimeoutError'])
        self.assertNotIn(secret, json.dumps(state))
        self.api.head = 'f' * 40
        changed = public.reconcile(proposal)
        self.assertIsNone(changed['read_only_recovery']); self.assertEqual(len(self.api.writes()), count)

    def test_explicit_rejection_keeps_http_request_id_without_error_body_or_url(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        private = 'private-response-body-and-location'
        def rejected(method, path, *, body=None):
            result = self.api(method, path, body=body)
            if method == 'POST' and path.endswith('/git/trees'):
                cause = urllib.error.HTTPError('https://example.invalid/' + private, 403, private, {}, None)
                return None, public.github_sync._ApiErrorText(private, cause, request_id='ABCD:1234', response_status=403), 403
            return result
        with mock.patch.object(public.github_sync, 'api', side_effect=rejected):
            result = public.publish(proposal, authorized=True)
        state = public._state(proposal); diagnostic = state['write_diagnostic']
        self.assertEqual(result['phase'], 'rejected')
        self.assertEqual((diagnostic['operation'], diagnostic['http_status']), ('create_tree', 403))
        self.assertEqual(diagnostic['exception_chain'], ['PublicRequestError', 'HTTPError'])
        self.assertEqual(diagnostic['request_id'], 'ABCD:1234')
        self.assertNotIn(private, json.dumps(state)); self.assertNotIn(private, json.dumps(result))

    def test_invalid_success_shape_retains_observed_http_status_and_not_the_body(self):
        self.setup_api(); proposal = self.prepare()['proposal']
        def malformed(method, path, *, body=None):
            result = self.api(method, path, body=body)
            return ('sensitive-gateway-body', public.github_sync._ApiErrorText('', response_status=201), 201) if method == 'POST' else result
        with mock.patch.object(public.github_sync, 'api', side_effect=malformed):
            result = public.publish(proposal, authorized=True)
        diagnostic = public._state(proposal)['write_diagnostic']
        self.assertEqual(result['phase'], 'tree_unknown'); self.assertEqual(diagnostic['http_status'], 201)
        self.assertEqual(diagnostic['exception_chain'], ['PublicResponseError'])
        self.assertNotIn('sensitive-gateway-body', json.dumps(public._state(proposal)))

    def test_transport_sidecar_keeps_tuple_string_compatibility_and_only_safe_request_id(self):
        response = mock.MagicMock(); response.__enter__.return_value = response
        response.getcode.return_value = 200; response.read.return_value = b'{"ok":true}'
        response.headers = {'X-GitHub-Request-Id': 'ABCD:1234', 'Authorization': 'private-header-content'}
        with mock.patch.object(public.github_sync, 'resolve_token', return_value=('', 'none')):
            with mock.patch.object(public.github_sync.urllib.request, 'urlopen', return_value=response):
                result = public.github_sync.api('GET', '/repos/example/public')
                self.assertEqual(result, ({'ok': True}, '', 200))
                self.assertEqual(result[1].request_id, 'ABCD:1234')
                self.assertEqual(result[1].response_status, 200)
                self.assertEqual(json.dumps(result[1]), '""')
                response.headers['X-GitHub-Request-Id'] = 'Bearer private-header-content'
                self.assertIsNone(public.github_sync.api('GET', '/repos/example/public')[1].request_id)
        rejected = urllib.error.HTTPError('https://example.invalid/private-location', 503, 'private-reason',
                    {'X-GitHub-Request-Id': 'ABCD:5678', 'Authorization': 'private-header-content'},
                    io.BytesIO(b'{"message":"private-response-body"}'))
        with mock.patch.object(public.github_sync, 'resolve_token', return_value=('', 'none')):
            with mock.patch.object(public.github_sync.urllib.request, 'urlopen', side_effect=rejected):
                with self.assertRaises(public.PublicRequestError) as caught:
                    public._call('GET', '/repos/example/public')
        self.assertEqual(caught.exception.diagnostic['request_id'], 'ABCD:5678')
        self.assertEqual(caught.exception.diagnostic['response_status'], 503)
        safe = json.dumps(caught.exception.diagnostic)
        self.assertNotIn('private-', safe); self.assertNotIn('Authorization', safe)


if __name__ == '__main__': unittest.main()
