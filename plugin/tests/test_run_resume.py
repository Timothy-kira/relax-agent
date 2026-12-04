"""Recovery contracts of the actual observer, with provider I/O isolated."""
import json
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import run_resume as resume
import resource_pool


class HttpReadFailure(ValueError):
    def __init__(self, status, retry_after=None):
        self.http_status = status
        self.retry_after = retry_after
        self.safe_error_kind = 'http'


class RunResumeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.patch(mock.patch.dict(os.environ, {'KAGGLE_AGENT_HOME': str(self.root / 'home')}))
        self.clock = self.patch(mock.patch.object(resume.time, 'time', return_value=1000.0))
        self.credential = self.patch(mock.patch.object(resume, '_credential', return_value=('secret', 'binding')))
        self.observe = self.patch(mock.patch.object(resume, '_observe', return_value={
            'status': 'running', 'kernel_id': 123, 'ref': 'owner/notebook/7'}))
        self.path = self.root / 'registered/receipt.json'
        self.save(self.path, {'competition': 'plugin-test', 'declaration': 'decl', 'account': 'alias',
            'ref': 'owner/notebook/7', 'kernelId': 123, 'acceptedAt': 900, 'deadline': 2000})
        self.save(self.path.with_name('progress.json'), {'phase': 'external_monitor', 'ref': 'owner/notebook/7'})

    def patch(self, patcher):
        result = patcher.start(); self.addCleanup(patcher.stop); return result

    def save(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding='utf-8')

    def state_path(self):
        return resume._directory(resume._receipt(self.path)) / 'state.json'

    def test_inspect_is_local_and_does_not_resolve_credentials(self):
        result = resume.inspect_run(self.path)
        self.assertEqual(result['provider_reads'], 0)
        self.assertEqual(result['model_calls'], 0)
        self.credential.assert_not_called(); self.observe.assert_not_called()

    def test_list_finds_known_local_and_branch_layouts_without_receipt_argument(self):
        home=resume.credentials.home_dir()
        value=json.loads(self.path.read_text())
        for relative in ('handoff/plugin-test/run-evidence/one/receipt.json',
                         'handoff/plugin-test/branches/candidate/run-evidence/two/receipt.json'):
            target=home/relative;self.save(target,value)
            self.save(target.with_name('progress.json'),{'phase':'watching'})
        with mock.patch.object(sys,'stdout',new_callable=io.StringIO) as output:
            code=resume.main(['list'])
        result=json.loads(output.getvalue())
        self.assertEqual(code,0);self.assertEqual(len(result['runs']),2)
        self.assertEqual(result['provider_reads'],0)
        self.assertEqual(result['runs'][0]['canonical_ref'],'owner/notebook/7')
        self.assertEqual(result['runs'][0]['saved_phase'],'watching')
        self.credential.assert_not_called();self.observe.assert_not_called()

    def test_one_malformed_discovery_receipt_does_not_hide_other_runs(self):
        home=resume.credentials.home_dir()
        valid=home/'handoff/plugin-test/run-evidence/good/receipt.json'
        self.save(valid,json.loads(self.path.read_text()))
        malformed=home/'handoff/plugin-test/run-evidence/bad/receipt.json'
        malformed.parent.mkdir(parents=True);malformed.write_text('{broken',encoding='utf-8')
        result=resume.list_runs()
        self.assertEqual(len(result['runs']),1)
        self.assertEqual(len(result['malformed_receipts']),1)
        self.assertEqual(result['runs'][0]['receipt_path'],str(valid.resolve()))
        self.observe.assert_not_called()

    def test_discovery_filter_limit_and_unknown_opt_in_are_local(self):
        home=resume.credentials.home_dir();value=json.loads(self.path.read_text())
        self.save(home/'handoff/plugin-test/run-evidence/one/receipt.json',value)
        self.save(home/'handoff/other/run-evidence/two/receipt.json',dict(value,competition='other',ref='owner/other/2'))
        self.save(home/'push-guards/unknown.json',{'ref':'owner/unknown','kernelId':124,
            'submissionStatus':'unknown','resourcePoolClaim':{'account_id':'alias'}})
        filtered=resume.list_runs(competition='plugin-test')
        self.assertEqual(len(filtered['runs']),1)
        self.assertEqual(filtered['runs'][0]['competition'],'plugin-test')
        self.assertEqual(len(resume.list_runs()['runs']),2)
        self.assertEqual(sum(row['submission_unknown'] for row in resume.list_runs(include_unknown=True)['runs']),1)
        limited=resume.list_runs(limit=1)
        self.assertEqual(limited['scanned'],1);self.assertTrue(limited['truncated'])
        self.credential.assert_not_called();self.observe.assert_not_called()

    def test_one_explicit_resume_observes_the_registered_exact_run(self):
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'monitoring')
        context = self.observe.call_args.args[0]
        self.assertEqual(context['ref'], 'owner/notebook/7')
        self.assertEqual(context['receipt']['declaration'], 'decl')
        self.assertNotIn('credential_sha256', result['state'])

    def test_offline_then_online_preserves_retry_budget_across_resume(self):
        self.observe.side_effect = TimeoutError()
        with mock.patch.object(resume.random, 'random', return_value=.5):
            first = resume.resume_run(self.path, background=False)
        self.assertEqual(first['phase'], 'waiting_network')
        next_read = first['state']['network']['next_retry_at']
        calls = self.observe.call_count
        self.clock.return_value = 1001
        second = resume.resume_run(self.path, background=False)
        self.assertEqual(second['state']['network']['next_retry_at'], next_read)
        self.assertEqual(self.observe.call_count, calls)
        self.clock.return_value = next_read + .1
        self.observe.side_effect = None
        third = resume.resume_run(self.path, background=False)
        self.assertEqual(third['phase'], 'monitoring')
        self.assertEqual(third['state']['network']['attempts'], 1)

    def test_429_waits_without_a_model_or_second_immediate_read(self):
        self.observe.side_effect = HttpReadFailure(429, '60')
        first = resume.resume_run(self.path, background=False)
        self.assertGreaterEqual(first['state']['network']['next_retry_at'], 1060)
        self.clock.return_value = 1010
        resume.resume_run(self.path, background=False)
        self.assertEqual(self.observe.call_count, 1)

    def test_retry_after_starts_when_the_slow_response_arrives(self):
        def delayed(*args):
            self.clock.return_value = 1045
            raise HttpReadFailure(429, '120')
        self.observe.side_effect = delayed
        result = resume.resume_run(self.path, background=False)
        self.assertGreaterEqual(result['state']['network']['next_retry_at'], 1165)

    def test_401_needs_auth_and_never_switches_the_saved_account(self):
        self.observe.side_effect = HttpReadFailure(401)
        first = resume.resume_run(self.path, background=False)
        self.assertEqual(first['phase'], 'needs_auth')
        resume.resume_run(self.path, background=False)
        self.assertEqual(self.observe.call_count, 1)
        self.assertEqual(first['account'], 'alias')

    def test_clock_rollback_pauses_without_another_read(self):
        resume.resume_run(self.path, background=False)
        self.clock.return_value = 990
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'quiet_paused')
        self.assertEqual(self.observe.call_count, 1)

    def test_missing_saved_credential_does_not_call_provider(self):
        self.credential.side_effect = ValueError('unavailable')
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'needs_auth')
        self.observe.assert_not_called()

    def test_credential_drift_refuses_a_new_read(self):
        resume.resume_run(self.path, background=False)
        self.credential.return_value = ('other-secret', 'other-binding')
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'needs_identity')
        self.assertEqual(self.observe.call_count, 1)

    def test_receipt_bytes_cannot_change_under_an_old_resume_state(self):
        resume.resume_run(self.path, background=False)
        value = json.loads(self.path.read_text()); value['ref'] = 'owner/notebook/8'
        self.save(self.path, value)
        with self.assertRaises(ValueError):resume.resume_run(self.path, background=False)
        self.assertEqual(self.observe.call_count, 1)

    def test_explicit_account_substitution_is_rejected_locally(self):
        with self.assertRaises(ValueError):resume.resume_run(self.path, account='different', background=False)
        self.observe.assert_not_called()

    def test_terminal_after_an_offline_period_is_only_archived(self):
        self.observe.return_value = {'status': 'error', 'kernel_id': 123, 'ref': 'owner/notebook/7'}
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'archived_terminal')
        self.assertEqual(result['state']['historical_events_replayed'], 0)
        self.assertEqual(result['state']['model_calls'], 0)

    def test_expired_deadline_allows_one_terminal_read_without_execution(self):
        self.clock.return_value = 3000
        result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'deadline')
        self.assertEqual(result['state']['original_receipt_deadline'], 2000)
        self.assertEqual(self.observe.call_count, 1)
        resume.resume_run(self.path, background=False)
        self.assertEqual(self.observe.call_count, 2)

    def test_explicit_resume_can_check_terminal_after_real_saved_backoff_expires(self):
        self.observe.side_effect = TimeoutError()
        resume.resume_run(self.path, background=False)
        before=json.loads(self.state_path().read_text())
        self.assertEqual(before['network']['attempts'],1)
        self.clock.return_value=3000
        self.observe.side_effect=None
        self.observe.return_value={'status':'complete'}
        with mock.patch.object(resume.subprocess,'Popen') as spawn:
            result=resume.resume_run(self.path,background=True)
        self.assertEqual(result['phase'],'archived_terminal')
        after=json.loads(self.state_path().read_text())
        self.assertEqual(after['network'],before['network'])
        self.assertEqual(after['monitor_deadline'],before['monitor_deadline'])
        self.assertEqual(self.observe.call_count,2)
        self.assertTrue(self.observe.call_args.args[0]['terminal_check_only'])
        spawn.assert_not_called()

    def exhausted(self):
        resume.resume_run(self.path,background=False)
        value=json.loads(self.state_path().read_text())
        value['network']={'schema':'resume-network-backoff/v1','status':'quiet_paused',
            'attempts':12,'max_attempts':12,'wall_deadline':2000.0,'high_water_at':1000.0,
            'next_retry_at':None,'reason':'attempt_budget_exhausted','http_status':None}
        self.save(self.state_path(),value)
        return value

    def test_exhausted_budget_manual_check_does_not_restart_running_work(self):
        before=self.exhausted();original=self.path.read_bytes()
        with mock.patch.object(resume.subprocess,'Popen') as spawn:
            result=resume.resume_run(self.path,background=True)
        self.assertEqual(result['phase'],'quiet_paused')
        after=json.loads(self.state_path().read_text())
        self.assertEqual(after['network'],before['network'])
        self.assertEqual(after['monitor_deadline'],2000)
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(self.observe.call_count,2)
        spawn.assert_not_called()

    def test_worker_does_not_use_the_manual_check_to_bypass_expired_budget(self):
        self.exhausted();calls=self.observe.call_count
        self.clock.return_value=3000
        resume.watch(str(self.path),resume._receipt(self.path)['receipt_sha256'],'alias')
        after=json.loads(self.state_path().read_text())
        self.assertIn(after['phase'],('deadline','quiet_paused'))
        self.assertEqual(after['network']['attempts'],12)
        self.assertEqual(after['monitor_deadline'],2000)
        self.assertEqual(self.observe.call_count,calls)

    def test_failed_manual_check_keeps_budget_and_has_no_automatic_retry(self):
        before=self.exhausted()
        self.observe.side_effect=TimeoutError()
        with mock.patch.object(resume.subprocess,'Popen') as spawn:
            result=resume.resume_run(self.path,background=True)
        self.assertEqual(result['phase'],'quiet_paused')
        after=json.loads(self.state_path().read_text())
        self.assertEqual(after['network'],before['network'])
        self.assertEqual(self.observe.call_count,2)
        spawn.assert_not_called()

    def test_expired_manual_check_cannot_bypass_saved_auth_failure(self):
        self.observe.side_effect=HttpReadFailure(401)
        first=resume.resume_run(self.path,background=False)
        self.assertEqual(first['phase'],'needs_auth')
        self.clock.return_value=3000;self.observe.side_effect=None
        result=resume.resume_run(self.path,background=False)
        self.assertEqual(result['phase'],'needs_auth')
        self.assertEqual(self.observe.call_count,1)

    def test_exhausted_manual_check_cannot_bypass_credential_drift(self):
        self.exhausted()
        self.credential.return_value=('different-token','different-binding')
        result=resume.resume_run(self.path,background=False)
        self.assertEqual(result['phase'],'needs_identity')
        self.assertEqual(self.observe.call_count,1)

    def test_manual_rate_limited_check_respects_retry_after_without_reset(self):
        before=self.exhausted();self.observe.side_effect=HttpReadFailure(429,'120')
        resume.resume_run(self.path,background=False)
        self.clock.return_value=1010
        with mock.patch.object(resume.subprocess,'Popen') as spawn:
            result=resume.resume_run(self.path,background=True)
        self.assertEqual(result['phase'],'quiet_paused')
        self.assertEqual(result['state']['network'],before['network'])
        self.assertEqual(self.observe.call_count,2)
        spawn.assert_not_called()

    def test_unknown_manual_terminal_check_stays_unbound_and_keeps_claims(self):
        self.save(self.path,{'ref':'owner/notebook','kernelId':123,'beforeVersion':7,
            'submissionStatus':'unknown','resourcePoolClaim':{'account_id':'alias','id':'old-claim'}})
        resume.resume_run(self.path,background=False)
        original=self.path.read_bytes();self.clock.return_value=3000
        self.observe.return_value={'status':'complete','observed_latest_version':8,'submission_unknown':True}
        with mock.patch.object(resource_pool,'release') as release, \
                mock.patch.object(resume.subprocess,'Popen') as spawn:
            result=resume.resume_run(self.path,background=True)
        self.assertEqual(result['phase'],'submission_unknown')
        self.assertEqual(self.path.read_bytes(),original)
        release.assert_not_called();spawn.assert_not_called()

    def test_explicit_monitor_window_never_edits_the_original_receipt(self):
        before = self.path.read_bytes()
        self.clock.return_value = 3000
        result = resume.resume_run(self.path, background=False, monitor_seconds=60)
        self.assertEqual(result['state']['monitor_deadline'], 3060)
        self.assertEqual(result['state']['original_receipt_deadline'], 2000)
        self.assertEqual(self.path.read_bytes(), before)

    def test_live_original_observer_is_not_replaced(self):
        self.save(self.path.with_name('observer-identity.json'), {'pid': 44, 'status': 'live', 'start_token': 'old'})
        with mock.patch.object(resume.stage_watch, 'process_identity', return_value={'pid': 44, 'status': 'live', 'start_token': 'old'}):
            with self.assertRaises(ValueError):resume.resume_run(self.path, background=False)
        self.observe.assert_not_called()

    def test_version_label_alias_still_finds_the_real_native_observer(self):
        import kernel_run_hook
        value=json.loads(self.path.read_text());value['ref']='owner/notebook/v7';self.save(self.path,value)
        native=self.root/'native'/resume._sha(b'owner/notebook/7')[:24]
        self.save(native/'receipt.json',dict(value,ref='owner/notebook/7'))
        self.save(native/'observer-identity.json',{'pid':44,'start_token':'live'})
        with mock.patch.object(kernel_run_hook,'_root',return_value=native.parent), \
                mock.patch.object(resume.stage_watch,'process_identity',return_value={'pid':44,'status':'live','start_token':'live'}):
            with self.assertRaises(ValueError):resume.resume_run(self.path,background=False)
        self.observe.assert_not_called()

    def test_reused_pid_does_not_impersonate_the_original_observer(self):
        self.save(self.path.with_name('observer-identity.json'), {'pid': 44, 'status': 'live', 'start_token': 'old'})
        with mock.patch.object(resume.stage_watch, 'process_identity', return_value={'pid': 44, 'status': 'live', 'start_token': 'new'}):
            result = resume.resume_run(self.path, background=False)
        self.assertEqual(result['phase'], 'monitoring')

    def test_unverifiable_process_state_refuses_takeover(self):
        self.save(self.path.with_name('observer-identity.json'), {'pid': 44, 'start_token': 'old'})
        with mock.patch.object(resume.stage_watch, 'process_identity', return_value={'pid': 44, 'status': 'unknown'}):
            with self.assertRaises(ValueError):resume.resume_run(self.path, background=False)

    def test_a_live_recovery_owner_prevents_duplicate_cloud_reads(self):
        directory = resume._directory(resume._receipt(self.path)); directory.mkdir(parents=True)
        self.save(directory/'owner.json', {'pid': 44, 'identity': {'pid': 44, 'start_token': 'owner'}})
        with mock.patch.object(resume.stage_watch, 'process_identity', return_value={'pid': 44, 'status': 'live', 'start_token': 'owner'}):
            result = resume.resume_run(self.path, background=True)
        self.assertEqual(result['phase'], 'already_monitoring')
        self.observe.assert_not_called()

    def test_live_real_lock_returns_already_monitoring_before_lock_acquisition(self):
        directory = resume._directory(resume._receipt(self.path)); directory.mkdir(parents=True)
        self.save(directory/'owner.json', {'pid': 44, 'identity': {'pid': 44, 'start_token': 'owner'}})
        with resume._lock(directory), mock.patch.object(resume.stage_watch, 'process_identity',
                return_value={'pid': 44, 'status': 'live', 'start_token': 'owner'}):
            result = resume.resume_run(self.path, background=True)
        self.assertEqual(result['phase'], 'already_monitoring'); self.observe.assert_not_called()

    def test_receipt_copies_share_the_same_observer_lock(self):
        copied = self.root/'copy/receipt.json'
        copied.parent.mkdir(); copied.write_bytes(self.path.read_bytes())
        left = resume._directory(resume._receipt(self.path))
        right = resume._directory(resume._receipt(copied))
        self.assertEqual(left, right)
        with resume._lock(left):
            with self.assertRaises(RuntimeError):
                with resume._lock(right):pass

    def test_background_takeover_starts_only_the_native_observer(self):
        self.save(self.path.with_name('progress.json'), {'phase': 'external_monitor',
            'ref': 'owner/notebook/7', 'commands': ['python', 'user-project.py']})
        with mock.patch.object(resume.subprocess, 'Popen', return_value=mock.Mock(pid=991)) as spawn, \
                mock.patch.object(resume.stage_watch, 'process_identity', return_value={
                    'pid': 991, 'status': 'live', 'start_token': 'fresh'}):
            result = resume.resume_run(self.path, background=True)
            again = resume.resume_run(self.path, background=True)
        self.assertEqual(result['phase'], 'monitoring')
        self.assertEqual(again['phase'], 'already_monitoring')
        self.assertEqual(spawn.call_count, 1)
        argv = spawn.call_args.args[0]
        self.assertEqual(Path(argv[2]).name, 'run_resume.py')
        self.assertEqual(argv[3], '_watch')
        self.assertNotIn('user-project.py', argv)
        self.assertEqual(self.observe.call_count, 1)

    def test_real_worker_recovers_network_then_archives_terminal_without_replay(self):
        self.observe.side_effect = [TimeoutError(), {'status': 'running'}, {'status': 'complete'}]
        with mock.patch.object(resume.random, 'random', return_value=.5):
            first = resume.resume_run(self.path, background=False)
        self.assertEqual(first['phase'], 'waiting_network')
        def sleep(seconds):self.clock.return_value += seconds
        with mock.patch.object(resume.time, 'sleep', side_effect=sleep):
            resume.watch(str(self.path), resume._receipt(self.path)['receipt_sha256'], 'alias')
        value = json.loads(self.state_path().read_text())
        self.assertEqual(value['phase'], 'archived_terminal')
        self.assertEqual(value['network']['attempts'], 1)
        self.assertEqual(value['historical_events_replayed'], 0)
        self.assertEqual(value['model_calls'], 0)
        self.assertEqual(self.observe.call_count, 3)

    def test_waiting_worker_pauses_immediately_on_clock_rollback(self):
        self.observe.side_effect = TimeoutError()
        resume.resume_run(self.path, background=False)
        self.clock.return_value = 990
        resume.watch(str(self.path), resume._receipt(self.path)['receipt_sha256'], 'alias')
        value = json.loads(self.state_path().read_text())
        self.assertEqual(value['phase'], 'quiet_paused')
        self.assertEqual(value['network']['reason'], 'clock_rollback')
        self.assertEqual(self.observe.call_count, 1)

    def admitted(self, state='queued'):
        claim = resource_pool.admit(provider='kaggle', account_id='owner',
            notebook_ref='owner/notebook', run_id='original-run', accelerator='cpu',
            thread_id='original-thread', run_ref='owner/notebook/v7')['claim']
        resource_pool.update(claim['id'], 'submitting', 'original-thread')
        resource_pool.update(claim['id'], state, 'original-thread')
        return claim

    def test_exact_terminal_releases_only_the_owned_registered_claim(self):
        claim = self.admitted()
        self.observe.return_value = {'status': 'complete', 'ref': 'owner/notebook/7', 'kernel_id': 123}
        result = resume.resume_run(self.path, background=False, thread_id='original-thread')
        self.assertEqual(result['state']['pool_reconciliation']['status'], 'released')
        saved = resource_pool.status(provider='kaggle', account_id='owner')['claims']
        self.assertEqual(saved[0]['id'], claim['id']); self.assertEqual(saved[0]['state'], 'completed')

    def test_unknown_occupancy_is_never_released_by_terminal_recovery(self):
        claim = self.admitted(state='unknown')
        self.observe.return_value = {'status': 'complete', 'ref': 'owner/notebook/7', 'kernel_id': 123}
        result = resume.resume_run(self.path, background=False, thread_id='original-thread')
        self.assertEqual(result['state']['pool_reconciliation']['status'], 'unknown_retained')
        self.assertEqual(resource_pool.status(provider='kaggle', account_id='owner')['claims'][0]['state'], 'unknown')

    def test_a_different_chat_cannot_release_terminal_occupancy(self):
        self.admitted()
        self.observe.return_value = {'status': 'complete'}
        result = resume.resume_run(self.path, background=False, thread_id='different-thread')
        self.assertEqual(result['state']['pool_reconciliation']['status'], 'needs_owner_context')
        self.assertEqual(resource_pool.status(provider='kaggle', account_id='owner')['claims'][0]['state'], 'queued')

    def test_native_owner_lock_rejects_a_concurrent_observer(self):
        directory = resume._directory(resume._receipt(self.path))
        with resume._lock(directory):
            with self.assertRaises(RuntimeError):
                with resume._lock(directory):pass

    def test_unknown_submission_stays_unbound_even_if_a_new_version_exists(self):
        value = {'ref': 'owner/notebook', 'kernelId': 123, 'beforeVersion': 7,
            'submissionStatus': 'unknown', 'resourcePoolClaim': {'account_id': 'alias', 'id': 'old-claim'}}
        self.save(self.path, value); before = self.path.read_bytes()
        self.observe.return_value = {'status': 'running', 'observed_latest_version': 8, 'submission_unknown': True}
        with mock.patch.object(resume.subprocess, 'Popen') as spawn:
            result = resume.resume_run(self.path)
        self.assertEqual(result['phase'], 'submission_unknown')
        self.assertEqual(self.path.read_bytes(), before)
        spawn.assert_not_called()

    def test_colab_without_real_session_never_allocates_one(self):
        manifest = self.root/'colab/manifest.json'
        self.save(manifest, {'run_id': 'colab-case', 'account': 'colab-alias'})
        result = resume.resume_run(manifest)
        self.assertEqual(result['phase'], 'needs_identity')
        self.assertFalse(result['resumable']); self.observe.assert_not_called()

    def colab(self):
        path = self.root/'colab-run/manifest.json'
        script = path.with_name('script.py'); script.parent.mkdir(parents=True)
        script.write_bytes(b'print("remote-only project")\n')
        value = {'run_id': 'colab-case', 'account': 'colab-alias', 'session': 'ka-existing',
            'profile_id': 'a'*32, 'profile_fingerprint': 'c'*64, 'verified_email': 'person@example.test',
            'event_nonce': 'b'*32, 'frozen_script': str(script),
            'script_sha256': hashlib.sha256(script.read_bytes()).hexdigest(), 'created_at': 900,
            'timeout_seconds': 1000, 'accelerator': 'none'}
        self.save(path, value)
        return path, value

    def test_colab_reads_only_the_existing_session_and_bound_invocation(self):
        import colab_jobs
        import colab_transport
        path, value = self.colab(); context = resume._receipt(path)
        remote = {'run_id': value['run_id'], 'event_nonce': value['event_nonce'], 'phase': 'running'}
        def transport(account, argv, **kwargs):
            self.assertEqual(account, value['account'])
            self.assertLessEqual(kwargs['timeout_seconds'], 15)
            if argv[0] == 'whoami':return {'exit_code': 0, 'stdout': 'Email: person@example.test\n', 'stderr': ''}
            if argv[0] == 'status':
                self.assertEqual(argv, ['status', '-s', 'ka-existing'])
                return {'exit_code': 0, 'stdout': 'Hardware: CPU\n', 'stderr': ''}
            self.assertEqual(argv[0], 'download')
            self.assertEqual(argv[1:3], ['-s', 'ka-existing'])
            self.assertEqual(argv[3], '/content/kaggle-agent-runs/colab-case/remote-state.json')
            self.save(Path(argv[4]), remote)
            return {'exit_code': 0, 'stdout': '', 'stderr': ''}
        with mock.patch.object(colab_jobs, 'status', return_value={'run_id': 'colab-case', 'session': 'ka-existing'}), \
                mock.patch.object(colab_transport, 'run_colab', side_effect=transport) as cli:
            observed = self.original_observe(context, '', resume.time.monotonic()+45)
        self.assertEqual(observed['status'], 'running')
        self.assertEqual(len(observed['remote_state_sha256']), 64)
        self.assertEqual([call.args[1][0] for call in cli.call_args_list], ['whoami','status','download'])

    def test_colab_rejects_another_invocation_nonce_without_reexecution(self):
        import colab_jobs
        import colab_transport
        path, value = self.colab(); context = resume._receipt(path)
        def transport(account, argv, **kwargs):
            if argv[0]=='whoami':return {'exit_code':0,'stdout':'Email: person@example.test\n'}
            if argv[0]=='status':return {'exit_code':0,'stdout':'Hardware: CPU\n'}
            self.assertEqual(argv[0],'download')
            self.save(Path(argv[4]), {'run_id':value['run_id'],'event_nonce':'different','phase':'running'})
            return {'exit_code':0,'stdout':''}
        with mock.patch.object(colab_jobs, 'status', return_value={'run_id':value['run_id'],'session':value['session']}), \
                mock.patch.object(colab_transport, 'run_colab', side_effect=transport):
            with self.assertRaises(resume.IdentityError):
                self.original_observe(context,'',resume.time.monotonic()+45)

    def test_colab_google_identity_mismatch_stops_before_session_access(self):
        import colab_jobs
        import colab_transport
        path,value=self.colab();context=resume._receipt(path)
        with mock.patch.object(colab_jobs,'status',return_value={'run_id':value['run_id'],'session':value['session']}), \
                mock.patch.object(colab_transport,'run_colab',return_value={'exit_code':0,'stdout':'Email: someone@example.test\n'}) as cli:
            with self.assertRaises(resume.IdentityError):
                self.original_observe(context,'',resume.time.monotonic()+45)
        self.assertEqual(cli.call_count,1)

    def test_colab_project_completion_does_not_free_a_still_active_runtime(self):
        path,value=self.colab()
        self.save(path.with_name('owner.json'),{'pid':55})
        self.observe.return_value={'status':'complete','project_status':'complete','runtime_active':True,
            'runtime_cleanup_required':True,'ref':value['session']}
        with mock.patch.object(resume.stage_watch,'process_identity',return_value=None), \
                mock.patch.object(resource_pool,'release') as release:
            result=resume.resume_run(path,background=False)
        self.assertEqual(result['phase'],'needs_cleanup')
        release.assert_not_called()

    def test_old_notification_states_are_collapsed_without_mutation(self):
        watch = 'existing-notifications'
        directory = resume.stage_watch._directory(watch); directory.mkdir(parents=True)
        old = {'events': {'one': {'status': 'accepted'}, 'two': {'status': 'dispatching'}, 'three': {'status': 'unknown'}}}
        self.save(directory/'state.json', old); before = (directory/'state.json').read_bytes()
        self.save(self.path.with_name('review-watch.json'), {'watch_id': watch})
        resume.resume_run(self.path, background=False)
        summary = json.loads(self.state_path().with_name('pending-summary.json').read_text())
        self.assertEqual(summary['collapsed_prior_event_count'], 3)
        self.assertEqual(summary['historical_events_replayed'], 0)
        self.assertEqual((directory/'state.json').read_bytes(), before)

    def test_log_restart_append_truncation_and_rotation_only_expose_new_tail(self):
        baseline, tail = resume.advance_log_watermark({}, 'old ERROR\n')
        self.assertEqual(tail, '')
        grown, tail = resume.advance_log_watermark(baseline, 'old ERROR\nnew stage\n')
        self.assertEqual(tail, 'new stage\n')
        short, tail = resume.advance_log_watermark(grown, 'short\n')
        self.assertEqual(tail, '')
        _, tail = resume.advance_log_watermark(short, 'other\n')
        self.assertEqual(tail, '')

    def test_real_wrapped_transport_failure_retains_typed_backoff(self):
        try:
            raise TimeoutError('must not be parsed as text')
        except TimeoutError:
            try:raise ValueError('redacted wrapper') from None
            except ValueError as error:self.observe.side_effect = error
        value = resume.resume_run(self.path, background=False)
        self.assertEqual(value['phase'], 'waiting_network')
        self.assertEqual(value['state']['model_calls'], 0)

    def test_integrated_log_offsets_ignore_old_errors_after_recovery(self):
        self.observe.side_effect = [
            {'status': 'running', 'logs': 'old ERROR\n'},
            {'status': 'running', 'logs': 'old ERROR\nnew progress\n'},
            {'status': 'running', 'logs': 'rotated ERROR\n'},
        ]
        first = resume.resume_run(self.path, background=False)
        self.assertEqual(first['state']['new_log_characters'], 0)
        second = resume.resume_run(self.path, background=False)
        # Every explicit takeover establishes a new baseline, including surviving logs.
        self.assertEqual(second['state']['new_log_characters'], 0)
        third = resume.resume_run(self.path, background=False)
        self.assertEqual(third['state']['new_log_characters'], 0)
        self.assertEqual(third['state']['model_calls'], 0)

    def test_real_observation_binds_exact_version_and_does_not_call_save(self):
        import kaggle_server as server
        # Bind the original function, not a reimplementation of provider contracts.
        context = resume._receipt(self.path)
        with mock.patch.object(server, '_verify_push_owner') as identity, \
                mock.patch.object(server, '_kernel_metadata', return_value={'id': 123, 'ref': 'owner/notebook'}), \
                mock.patch.object(server, '_ownership_rpc', return_value={'status': 'RUNNING'}) as rpc, \
                mock.patch.object(resume, '_logs', return_value='native exact log\n') as logs:
            original = self.original_observe
            value = original(context, 'secret', resume.time.monotonic() + 50)
        self.assertEqual(value['ref'], 'owner/notebook/7')
        rpc.assert_any_call('kernels.KernelsApiService/GetKernelSessionStatus',
            {'userName': 'owner', 'kernelSlug': 'notebook', 'versionLabel': 'v7'}, 'secret', rpc.call_args.args[3])
        self.assertEqual({call.args[0] for call in rpc.call_args_list}, {'kernels.KernelsApiService/GetKernelSessionStatus'})
        logs.assert_called_once()
        self.assertEqual(value['logs'], 'native exact log\n')
        identity.assert_called_once()

    def test_log_restore_uses_the_real_native_log_api_and_saved_file(self):
        import codex_event_process
        import kaggle_server as server
        context=resume._receipt(self.path)
        self.credential.return_value=('secret',resume._sha(b'secret'))
        class Owned:
            def __init__(inner,command,gate,**options):
                inner.command=command;inner.process=inner;inner.returncode=0
            def __enter__(inner):return inner
            def __exit__(inner,*args):pass
            def communicate(inner,timeout):
                argv=inner.command
                target=Path(argv[argv.index('--result-file')+1])
                resume._log_child(context,target,argv[argv.index('--expected-credential-sha256')+1])
        help_text='usage: kaggle kernels logs [KERNEL]\noptions:\n  --follow  Stream logs.\n'
        rows=json.dumps([{'data':'old exact-version line\n'}])
        with mock.patch.object(codex_event_process,'OwnedMcpProcess',Owned), \
                mock.patch.object(server,'run_kaggle',side_effect=[(0,help_text,''),(0,rows,'')]) as cli:
            text=resume._logs(context,'secret',resume.time.monotonic()+45)
        self.assertEqual(text,'old exact-version line\n')
        cli.assert_any_call(['kernels','logs','owner/notebook/7'],'alias')

    def test_ambiguous_registered_claims_are_not_guessed_or_released(self):
        context=resume._receipt(self.path);context['thread_id']='original-thread'
        claim={'id':'one','notebook_ref':'owner/notebook','run_ref':'owner/notebook/v7',
            'state':'queued','external':False,'thread_id':'original-thread'}
        with mock.patch.object(resource_pool,'status',return_value={'claims':[claim,dict(claim,id='two')]}), \
                mock.patch.object(resource_pool,'release') as release:
            result=resume._release_terminal_claim(context,{'status':'complete'})
        self.assertEqual(result['status'],'needs_reconciliation');release.assert_not_called()

    original_observe = staticmethod(resume._observe)


if __name__ == '__main__':unittest.main()
