"""Public freshness in real observer/recovery/review entrypoints and bounded HTTP reads."""
import json
import importlib
import os
from pathlib import Path
import sys
import subprocess
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_public_skill_sources as source_tests
import test_topic_skills as local_tests
import public_skill_sources as public
import topic_skills as topics
import kernel_run_hook as hook
import kaggle_server
import run_resume
import experiment_run_review as reviews
import github_sync
import sources

LOCK_HOLDER = '''
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sources
nonce = None if sys.argv[4] == "none" else sys.argv[4]
with sources.store_lock(owner_nonce=nonce):
    Path(sys.argv[2]).write_text("ready")
    deadline = time.monotonic() + 15
    while not Path(sys.argv[3]).exists() and time.monotonic() < deadline:
        time.sleep(.01)
'''


class PublicWorkflowTests(unittest.TestCase):
    setUp = local_tests.TopicSkillsTests.setUp
    save = local_tests.TopicSkillsTests.save
    accept = local_tests.TopicSkillsTests.accept
    backend = source_tests.PublicSourceTests.backend

    def test_real_kaggle_observer_entry_refreshes_metadata_and_finishes_original_observation(self):
        self.backend(); directory = Path(self.folder.name) / 'observer'; directory.mkdir()
        hook._save(directory / 'receipt.json', {'ref': 'owner/notebook/7', 'account': 'alias',
            'acceptedAt': time.time(), 'deadline': time.time() + 100,
            'declaration': 'decl', 'competition': 'workflow-test'})
        follow = mock.Mock(); follow.read.return_value = ('', True)
        result_log = json.dumps([{'data': 'KAGGLE_RESULT {"outcome":"success","metrics":{}}\n'}])
        with mock.patch.object(hook, 'LogFollow', return_value=follow):
            with mock.patch.object(kaggle_server, 'run_kaggle', side_effect=[
                (0, 'owner/notebook/7 has status "KernelWorkerStatus.COMPLETE"', ''), (0, result_log, '')]):
                with mock.patch('stage_watch.process_identity', return_value=None): hook.observe(directory)
        self.assertIn('snapshot', public._source('relax-public')['refresh'])
        self.assertEqual(hook._read(directory / 'progress.json')['phase'], 'terminal')
        follow.close.assert_called_once(); self.assertEqual(self.api.writes(), [])

    def test_real_recovery_worker_refreshes_then_persists_its_terminal_state(self):
        self.backend(); path = Path(self.folder.name) / 'receipt.json'
        path.write_text(json.dumps({'competition': 'workflow-test', 'declaration': 'decl', 'account': 'alias',
            'ref': 'owner/notebook/7', 'kernelId': 123, 'acceptedAt': 900, 'deadline': time.time() + 100}), encoding='utf-8')
        context = run_resume._receipt(path, 'alias'); directory = run_resume._directory(context)
        state = {'phase': 'monitoring', 'network': {}, 'monitor_deadline': time.time() + 100}
        run_resume._save(directory / 'state.json', state)
        with mock.patch.object(run_resume, '_step', return_value={**state, 'phase': 'complete'}):
            with mock.patch.object(run_resume, '_pending'): run_resume.watch(str(path), context['receipt_sha256'], 'alias')
        self.assertEqual(run_resume._read(directory / 'state.json')['phase'], 'complete')
        self.assertEqual(public._source('relax-public')['refresh']['snapshot']['body_fetches'], 0)
        self.assertEqual(self.api.writes(), [])

    def test_review_completion_keeps_discovery_offline_and_preserves_review_request(self):
        self.backend(); directory = reviews._root('public-source-review') / 'one'; directory.mkdir(parents=True)
        (directory / 'receipt.json').write_text(json.dumps({'ref': 'owner/notebook/7', 'competition': 'public-source-review',
            'declaration': 'decl', 'account': 'alias', 'acceptedAt': 1000}), encoding='utf-8')
        (directory / 'progress.json').write_text('{"outcome":"success","phase":"complete"}', encoding='utf-8')
        before = len(self.api.calls)
        row = reviews.review_workflow('public-source-review', 'owner/notebook/7', 'record', {'decision': 'accepted',
            'reviewer': 'independent', 'summary': 'Checked real evidence.', 'acceptance': 'Exact selected scope passed.'})
        self.assertEqual(row['reviewDecision']['decision'], 'accepted')
        self.assertEqual(len(self.api.calls), before)
        self.assertEqual(json.loads((directory / 'topic-experience-request.json').read_text())['status'], 'awaiting_sanitized_candidate')

    def test_source_change_is_durable_but_does_not_start_new_worker_or_fetch(self):
        self.backend(); before = len(self.api.calls)
        with mock.patch('subprocess.Popen', side_effect=AssertionError('No extra watcher')):
            public.mark_changed(source_tests.REPO, 'main', 'c' * 40)
        self.assertEqual(public._source('relax-public')['changed_commit'], 'c' * 40)
        self.assertEqual(len(self.api.calls), before)

    def blocking_worker(self, processes, *, progress=None):
        def spawn(name, attempt):
            state = public._source(name)['refresh']
            self.assertEqual(state['attempt_id'], attempt); self.assertEqual(state['outcome'], 'read_pending')
            if progress is not None: self.assertEqual(hook._read(progress)['phase'], 'watching')
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
            processes.append(child)
            return child
        return spawn

    def test_real_blocked_worker_is_killed_and_restart_does_not_reset_persisted_budget(self):
        self.backend(7); topics.refresh('relax-public', 'workflow-start')
        before = public._source('relax-public')['refresh']['snapshot']; children = []
        started = time.monotonic()
        with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', .2):
            with mock.patch.object(public, '_spawn_refresh_worker', side_effect=self.blocking_worker(children)):
                result = public.workflow_event('workflow-start')['results'][0]
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(result['worker_timed_out']); self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        state = public._source('relax-public')['refresh']
        self.assertEqual(state['outcome'], 'read_pending'); self.assertEqual(result['error_type'], 'hard_wallclock_timeout')
        self.assertEqual(state['snapshot'], before)
        importlib.reload(public)
        with mock.patch.object(public, '_spawn_refresh_worker', side_effect=AssertionError('Do not spend a second attempt')) as spawn:
            again = public.workflow_event('task-resume')
        spawn.assert_not_called(); self.assertEqual(again['results'][0]['worker_processes'], 0)

    def test_observer_already_follows_logs_and_continues_after_real_refresh_timeout(self):
        self.backend(); directory = Path(self.folder.name) / 'bounded-observer'; directory.mkdir()
        hook._save(directory / 'receipt.json', {'ref': 'owner/notebook/7', 'account': 'alias',
            'acceptedAt': time.time(), 'deadline': time.time() + 100,
            'declaration': 'decl', 'competition': 'workflow-test'})
        follow = mock.Mock(); follow.read.return_value = ('', True); children = []
        result_log = json.dumps([{'data': 'KAGGLE_RESULT {"outcome":"success","metrics":{}}\n'}])
        with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', .2):
            with mock.patch.object(public, '_spawn_refresh_worker', side_effect=self.blocking_worker(children, progress=directory / 'progress.json')):
                with mock.patch.object(hook, 'LogFollow', return_value=follow):
                    with mock.patch.object(kaggle_server, 'run_kaggle', side_effect=[
                        (0, 'owner/notebook/7 has status "KernelWorkerStatus.COMPLETE"', ''), (0, result_log, '')]):
                        with mock.patch('stage_watch.process_identity', return_value=None): hook.observe(directory)
        self.assertEqual(hook._read(directory / 'progress.json')['phase'], 'terminal')
        follow.close.assert_called_once(); self.assertEqual(len(children), 1); self.assertIsNotNone(children[0].poll())

    def test_unconfigured_or_offline_event_creates_no_process_or_network_request(self):
        with mock.patch.object(public, '_spawn_refresh_worker', side_effect=AssertionError('No worker')) as spawn:
            result = public.workflow_event('workflow-start')
        self.assertEqual(result['sources_considered'], 0); spawn.assert_not_called()
        self.backend(); before = len(self.api.calls)
        with mock.patch.object(public, '_spawn_refresh_worker', side_effect=AssertionError('Offline stays local')) as spawn:
            result = public.workflow_event('review-completed', offline=True)
        spawn.assert_not_called(); self.assertEqual(len(self.api.calls), before)

    def start_lock_holder(self, *, nonce=None):
        number = len(list(Path(self.folder.name).glob('lock-ready-*')))
        ready = Path(self.folder.name) / ('lock-ready-' + str(number))
        release = Path(self.folder.name) / ('lock-release-' + str(number))
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
        child = subprocess.Popen([sys.executable, '-B', '-c', LOCK_HOLDER,
            str(Path(public.__file__).parent), str(ready), str(release), nonce or 'none'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **options)
        end = time.monotonic() + 3
        while not ready.exists() and child.poll() is None and time.monotonic() < end: time.sleep(.01)
        self.assertTrue(ready.exists(), 'Real lock holder must have acquired the shared source store')
        return child, release

    def release_lock_holder(self, child, release):
        release.write_text('release', encoding='utf-8'); child.wait(timeout=3)

    def test_foreign_process_store_lock_bounds_parent_reserve_without_worker_or_network(self):
        self.backend(); holder, release = self.start_lock_holder(); before = len(self.api.calls)
        try:
            path = Path(sources.store_dir()) / '.write.lock'
            old = time.time() - sources.LOCK_STALE_SECONDS - 1; os.utime(path, (old, old))
            started = time.monotonic()
            with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', .2):
                with mock.patch.object(public, '_spawn_refresh_worker', side_effect=AssertionError('No reserved ticket')) as spawn:
                    result = public.workflow_event('workflow-start')['results'][0]
                    again = public.workflow_event('task-resume')['results'][0]
            self.assertLess(time.monotonic() - started, .7)
            self.assertEqual(result['outcome'], 'lock_busy'); self.assertEqual(again['worker_processes'], 0)
            spawn.assert_not_called(); self.assertEqual(len(self.api.calls), before)
            self.assertTrue((Path(sources.store_dir()) / '.write.lock').exists())
        finally: self.release_lock_holder(holder, release)

    def test_foreign_store_writer_cannot_add_thirty_seconds_to_timeout_finalize(self):
        self.backend(); holders = []; children = []
        def spawn(name, attempt):
            holders.append(self.start_lock_holder())
            child = subprocess.Popen([sys.executable, '-c', 'pass'], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            children.append(child); return child
        started = time.monotonic()
        try:
            with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', 2):
                with mock.patch.object(public, '_spawn_refresh_worker', side_effect=spawn) as factory:
                    result = public.workflow_event('workflow-start')['results'][0]
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertEqual(result['outcome'], 'pending_finalize'); self.assertTrue(result['read_pending_preserved'])
            self.assertFalse(result['worker_lock_cleanup']['cleared']); self.assertEqual(factory.call_count, 1)
            self.assertEqual(public._source('relax-public')['refresh']['outcome'], 'read_pending')
            self.assertTrue((Path(sources.store_dir()) / '.write.lock').exists())
        finally:
            for holder, release in holders: self.release_lock_holder(holder, release)
        with mock.patch.object(public, '_spawn_refresh_worker', side_effect=AssertionError('No repeated read')) as factory:
            public.workflow_event('task-resume')
        factory.assert_not_called(); self.assertEqual(self.api.calls, [])

    def test_killed_child_own_nonce_lock_is_reclaimed_and_another_writer_can_enter(self):
        self.backend(); children = []
        def spawn(name, attempt):
            holder, release = self.start_lock_holder(nonce=attempt); children.append(holder); return holder
        with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', .35):
            with mock.patch.object(public, '_spawn_refresh_worker', side_effect=spawn):
                result = public.workflow_event('workflow-start')['results'][0]
        self.assertTrue(result['worker_timed_out']); self.assertTrue(result['worker_lock_cleanup']['cleared'])
        self.assertIsNotNone(children[0].poll()); self.assertEqual(result['outcome'], 'pending_finalize')
        with sources.store_lock(timeout=0): pass
        self.assertFalse((Path(sources.store_dir()) / '.write.lock').exists())

    def test_killed_child_wrong_nonce_lock_is_retained_without_retry(self):
        self.backend(); children = []
        def spawn(name, attempt):
            holder, release = self.start_lock_holder(nonce='f' * 32 if attempt != 'f' * 32 else 'e' * 32)
            children.append(holder); return holder
        with mock.patch.object(public, 'AUTO_REFRESH_SECONDS', .35):
            with mock.patch.object(public, '_spawn_refresh_worker', side_effect=spawn) as factory:
                result = public.workflow_event('workflow-start')['results'][0]
                again = public.workflow_event('task-resume')['results'][0]
        self.assertEqual(result['outcome'], 'pending_finalize'); self.assertFalse(result['worker_lock_cleanup']['cleared'])
        self.assertIsNotNone(children[0].poll()); self.assertEqual(factory.call_count, 1)
        self.assertEqual(again['outcome'], 'lock_busy'); self.assertTrue((Path(sources.store_dir()) / '.write.lock').exists())
        self.assertEqual(self.api.calls, [])


class BoundedGitHubReadTests(unittest.TestCase):
    def test_optional_response_bound_and_timeout_apply_without_changing_default_call(self):
        response = mock.MagicMock(); response.__enter__.return_value = response
        response.getcode.return_value = 200; response.read.return_value = b'{"ok":true}'
        with mock.patch.object(github_sync, 'resolve_token', return_value=('', 'none')):
            with mock.patch.object(github_sync.urllib.request, 'urlopen', return_value=response) as request:
                result = github_sync.api('GET', '/repos/example/public', timeout=2, max_bytes=32)
                self.assertEqual(result, ({'ok': True}, '', 200)); self.assertEqual(request.call_args.kwargs['timeout'], 2)
                response.read.assert_called_once_with(33); response.read.reset_mock()
                self.assertEqual(github_sync.api('GET', '/repos/example/public'), ({'ok': True}, '', 200))
                self.assertEqual(request.call_args.kwargs['timeout'], 30); response.read.assert_called_once_with()

    def test_oversized_response_is_not_parsed_or_exposed(self):
        response = mock.MagicMock(); response.__enter__.return_value = response
        response.getcode.return_value = 200; response.read.return_value = b'private provider body larger than limit'
        with mock.patch.object(github_sync, 'resolve_token', return_value=('', 'none')):
            with mock.patch.object(github_sync.urllib.request, 'urlopen', return_value=response):
                result, error, status = github_sync.api('GET', '/repos/example/public', timeout=1, max_bytes=8)
        self.assertIsNone(result); self.assertEqual(status, 0); self.assertNotIn('private provider body', error)

    def test_bounded_public_read_does_not_wait_for_github_cli_keyring(self):
        with mock.patch.dict(os.environ, {'GITHUB_TOKEN': '', 'GH_TOKEN': ''}):
            with mock.patch.object(github_sync, '_gh_token_from_hosts_file', return_value=None):
                with mock.patch.object(github_sync, '_load_store', return_value={}):
                    with mock.patch.object(github_sync, '_gh_token_from_cli', side_effect=AssertionError('No keyring subprocess')):
                        self.assertEqual(github_sync.resolve_token(allow_cli=False), (None, 'none'))


if __name__ == '__main__': unittest.main()
