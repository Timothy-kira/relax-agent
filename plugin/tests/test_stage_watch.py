"""Offline watcher tests: temporary metadata and fake adapter only; no App or Relax."""
import copy
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import stage_watch as watch


class StageWatchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='ka-stage-test-')
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = patch.dict(os.environ, {'KAGGLE_AGENT_HOME': str(self.home / 'state'), 'RELAX_AGENT_HOST': 'codex'})
        environment.start()
        self.addCleanup(environment.stop)
        self.beep = Mock()
        sound_module = patch.dict(sys.modules, {'winsound': types.SimpleNamespace(MessageBeep=self.beep)})
        sound_module.start()
        self.addCleanup(sound_module.stop)
        self.progress = self.home / 'progress.json'
        self.authorization = self.home / 'authorization.json'
        self.document = {'batch_id': 'fixture-run', 'phase': 'pending', 'jobs': []}
        self.write_progress()
        self.auth = {'authorized': True, 'thread_id': 'fixture-thread', 'allowed_thread_id': 'fixture-thread',
                     'authorization_source': 'fixture human request', 'user_request': 'notify this same chat',
                     'allowed_progress_files': [str(self.progress)]}
        watch._save(self.authorization, self.auth)
        self.config = {'thread_id': 'fixture-thread', 'authorization_receipt': str(self.authorization),
                       'progress_file': str(self.progress), 'identity': {'path': 'batch_id', 'equals': 'fixture-run'},
                       'rules': [{'id': 'ready', 'path': 'phase', 'equals': 'ready', 'event_kind': 'stage'},
                                 {'id': 'done', 'path': 'phase', 'equals': 'done', 'event_kind': 'complete', 'terminal': True}],
                       'progress_keys': ['phase', 'jobs'], 'stalled_seconds': 50, 'deadline_seconds': 100}
        self.calls = []

    def write_progress(self):
        watch._save(self.progress, self.document)

    def dispatch(self, directory, config, event_id, kind):
        self.calls.append({'directory': directory, 'config': config, 'event_id': event_id, 'kind': kind})
        return {'status': 'accepted', 'delivery_verified': False}

    def prepared(self, **changes):
        config = dict(self.config, **changes)
        return watch.prepare('fixture', config, now=100)

    def tick(self, now=100, dispatch=None):
        return watch.tick('fixture', now=now, dispatch=dispatch or self.dispatch)

    def test_real_child_identity_is_stable_and_disappears_after_exit(self):
        child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            first = watch.process_identity(child.pid)
            second = watch.process_identity(child.pid)
            self.assertIsNotNone(first)
            self.assertEqual(first['status'], 'live')
            self.assertTrue(first['start_token'])
            self.assertEqual(first, second)
        finally:
            child.terminate()
            child.wait(timeout=5)
        self.assertIsNone(watch.process_identity(child.pid))

    @unittest.skipUnless(sys.platform == 'darwin', 'requires real macOS ps')
    def test_darwin_failed_observation_is_unknown(self):
        with patch.object(watch.subprocess, 'run', side_effect=subprocess.TimeoutExpired('ps', 3)):
            self.assertEqual(watch.process_identity(os.getpid())['status'], 'unknown')

    def test_prepare_is_metadata_only_and_defaults_to_180_seconds(self):
        result = self.prepared()
        self.assertFalse(result['started'])
        self.assertFalse(result['model_message_sent'])
        config = watch._read(watch._directory('fixture') / 'config.frozen.json')
        self.assertEqual(config['interval_seconds'], 180)
        self.assertEqual(config['thread_id'], self.auth['thread_id'])
        self.assertNotIn('pipe', config)
        self.assertEqual(self.calls, [])

    def test_minimax_freezes_workspace_and_dispatches_only_to_native_adapter(self):
        self.auth.update(workspace=str(self.home), delivery_host='minimax')
        watch._save(self.authorization, self.auth)
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}):
            prepared = self.prepared(delivery_host='minimax')
        self.assertEqual(prepared['delivery_host'], 'minimax')
        self.document['phase'] = 'done'
        self.write_progress()
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'codex'}), \
                patch('minimax_watch_event.dispatch_event', return_value={
                    'status': 'accepted', 'delivery_verified': True, 'receipt_path': 'fixture-receipt'
                }) as native:
            state = watch.tick('fixture', now=101)
            watch.tick('fixture', now=102)
        self.assertEqual(native.call_count, 1)
        self.assertEqual(native.call_args.kwargs['thread_id'], self.auth['thread_id'])
        self.assertEqual(native.call_args.kwargs['workspace'], str(self.home.resolve()))
        self.assertTrue(watch.status('fixture')['model_delivery_verified'])
        self.assertEqual(next(iter(state['events'].values()))['receipt_path'], 'fixture-receipt')

    def test_minimax_terminal_busy_retries_same_event_through_real_subprocess(self):
        from test_minimax_watch_event import FAKE_CLI
        import minimax_watch_event as adapter

        self.auth.update(workspace=str(self.home), delivery_host='minimax')
        watch._save(self.authorization, self.auth)
        self.document['phase'] = 'done'
        self.write_progress()
        now = time.time()
        cli = self.home / 'fake-mcode.py'
        cli.write_text(FAKE_CLI, encoding='utf-8')
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}), \
                patch.object(adapter, 'mcode_command', return_value=[sys.executable, str(cli)]):
            watch.prepare('fixture', dict(self.config, delivery_host='minimax'), now=now)
            initial = watch.tick('fixture', now=now + 1)
            event_id, first = next(iter(initial['events'].items()))
            self.assertEqual(first['reason'], 'interactive_input_pending')
            self.assertEqual(initial['phase'], 'waiting_delivery')
            self.assertFalse(initial['terminal'])
            self.assertFalse(list(watch._directory('fixture').glob('notice-*.json')))
            self.progress.unlink()
            self.assertEqual(watch.tick('fixture', now=now + 17)['phase'], 'waiting_delivery')
            self.write_progress()
            self.assertEqual(watch.tick('fixture', now=now + 10)['events'][event_id], first)
            finished = watch.tick('fixture', now=now + 17)
            self.assertEqual(finished['phase'], 'complete')
            self.assertTrue(finished['terminal'])
            self.assertTrue(watch.status('fixture')['model_delivery_verified'])
            self.assertEqual(list(finished['events']), [event_id])
            watch.tick('fixture', now=now + 30)

        records = [json.loads(line) for line in (self.home / 'requests.jsonl').read_text().splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], records[1])
        receipt = watch._read(Path(finished['events'][event_id]['receipt_path']))
        self.assertEqual([attempt['status'] for attempt in receipt['attempts']], ['rejected', 'accepted'])

    def test_minimax_terminal_retry_budget_and_deadline_report_single_notice(self):
        import minimax_watch_event as adapter

        self.auth.update(workspace=str(self.home), delivery_host='minimax')
        watch._save(self.authorization, self.auth)
        self.document['phase'] = 'done'
        self.write_progress()
        busy = {'status': 'rejected', 'reason': 'session_busy', 'retry_allowed': True}
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}), \
                patch.object(adapter, 'WATCH_RETRY_DELAYS', (2, 3)):
            self.prepared(delivery_host='minimax')
            refuse = Mock(return_value=busy)
            self.assertFalse(self.tick(101, dispatch=refuse)['terminal'])
            self.assertFalse(self.tick(103, dispatch=refuse)['terminal'])
            after_budget = self.tick(106, dispatch=refuse)
            self.assertTrue(after_budget['terminal'])
            self.assertEqual(after_budget['phase'], 'blocked')
            self.tick(107, dispatch=refuse)
            self.assertEqual(refuse.call_count, 3)
            self.assertEqual(len(list(watch._directory('fixture').glob('notice-*.json'))), 1)

            config = dict(self.config, delivery_host='minimax')
            watch.prepare('deadline', config, now=100)
            refuse.reset_mock()
            self.assertFalse(watch.tick('deadline', now=101, dispatch=refuse)['terminal'])
            on_deadline = watch.tick('deadline', now=200, dispatch=refuse)
            self.assertTrue(on_deadline['terminal'])
            self.assertEqual(on_deadline['phase'], 'blocked')
            self.assertEqual(refuse.call_count, 1)
            self.assertEqual(len(list(watch._directory('deadline').glob('notice-*.json'))), 1)

    def test_minimax_waits_after_six_interactive_refusals_through_real_subprocess(self):
        from test_minimax_watch_event import FAKE_CLI
        import minimax_watch_event as adapter

        self.auth.update(workspace=str(self.home), delivery_host='minimax')
        watch._save(self.authorization, self.auth)
        self.document['phase'] = 'done'
        self.write_progress()
        cli = self.home / 'fake-mcode.py'
        cli.write_text(FAKE_CLI, encoding='utf-8')
        (self.home / 'interactive-refusals.txt').write_text('6', encoding='utf-8')
        now = time.time()
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}), \
                patch.object(adapter, 'mcode_command', return_value=[sys.executable, str(cli)]):
            watch.prepare('fixture', dict(self.config, delivery_host='minimax', deadline_seconds=900), now=now)
            observed_at = now + 1
            delays = (15, 30, 60, 120, 180, 300)
            for attempt, delay in enumerate(delays, 1):
                pending = watch.tick('fixture', now=observed_at)
                self.assertEqual(pending['phase'], 'waiting_delivery')
                self.assertFalse(pending['terminal'])
                record, = pending['events'].values()
                self.assertEqual(record['attempt'], attempt)
                self.assertEqual(record['reason'], 'interactive_input_pending')
                self.assertEqual(record['retry_at'], observed_at + delay)
                observed_at += delay
            event_id = record['event_id']
            unchanged = watch.tick('fixture', now=observed_at - 1)
            self.assertEqual(unchanged['events'][event_id], record)
            delivered = watch.tick('fixture', now=observed_at)
            self.assertEqual(delivered['phase'], 'complete')
            self.assertEqual(list(delivered['events']), [event_id])
            self.assertTrue(watch.status('fixture')['model_delivery_verified'])
            watch.tick('fixture', now=observed_at + 1)

        directory = watch._directory('fixture')
        self.assertFalse(list(directory.glob('notice-*.json')))
        receipt = watch._read(Path(delivered['events'][event_id]['receipt_path']))
        self.assertEqual([attempt['status'] for attempt in receipt['attempts']], ['rejected'] * 6 + ['accepted'])
        requests = (self.home / 'requests.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual(requests, [requests[0]] * 7)

    def test_minimax_slow_interactive_retry_cannot_extend_watch_deadline(self):
        import minimax_watch_event as adapter

        self.auth.update(workspace=str(self.home), delivery_host='minimax')
        watch._save(self.authorization, self.auth)
        self.document['phase'] = 'done'
        self.write_progress()
        refuse = Mock(return_value={'status': 'rejected', 'reason': 'interactive_input_pending',
                                    'retry_allowed': True})
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}), \
                patch.object(adapter, 'WATCH_RETRY_DELAYS', (2,)):
            self.prepared(delivery_host='minimax', deadline_seconds=350)
            for observed_at in (101, 103, 403):
                state = self.tick(observed_at, dispatch=refuse)
            self.assertEqual(state['phase'], 'blocked')
            self.assertTrue(state['terminal'])
            self.tick(703, dispatch=refuse)
        self.assertEqual(refuse.call_count, 3)
        self.assertEqual(len(list(watch._directory('fixture').glob('notice-*.json'))), 1)

    def test_minimax_requires_original_workspace_and_matching_host(self):
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}):
            with self.assertRaisesRegex(ValueError, 'workspace'):
                self.prepared()
            with self.assertRaisesRegex(ValueError, 'host'):
                self.prepared(delivery_host='codex')
            self.auth['workspace'] = str(self.home.parent)
            watch._save(self.authorization, self.auth)
            with self.assertRaisesRegex(ValueError, 'workspace'):
                self.prepared(workspace=str(self.home))
        self.assertFalse(watch._directory('fixture').exists())

    def test_legacy_routes_are_not_inferred_from_resuming_host(self):
        with patch.dict(os.environ, {'RELAX_AGENT_HOST': 'minimax'}):
            self.assertEqual(watch._frozen_host({'thread_id': 'legacy-codex-id'}), 'codex')
            self.assertEqual(watch._frozen_host({'thread_id': 'mvs_legacy'}), 'local')
            self.assertEqual(watch._frozen_host({'thread_id': 'old-ag', 'delivery_host': 'antigravity'}), 'antigravity')

    def test_only_new_exact_matches_dispatch_once_across_restarted_ticks(self):
        self.prepared()
        self.tick()
        self.assertEqual(self.calls, [])
        self.document['phase'] = 'ready'
        self.write_progress()
        first = self.tick(101)
        self.tick(102)
        self.document['jobs'].append({'phase': 'unrelated'})
        self.write_progress()
        self.tick(103)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(next(iter(first['events'].values()))['status'], 'accepted')
        self.assertFalse(next(iter(first['events'].values()))['delivery_verified'])

    def test_windows_replace_retries_without_partial_write(self):
        locked = PermissionError('sharing violation')
        locked.winerror = 5
        with patch.object(watch.os, 'replace', side_effect=[locked, locked, None]) as replace:
            with patch.object(watch.time, 'sleep') as delay:
                watch.replace_atomic(self.progress, self.authorization)
        self.assertEqual(replace.call_count, 3)
        self.assertEqual(delay.call_count, 2)

    def test_dead_observer_recovers_terminal_even_after_stall_notice(self):
        ref = 'owner/demo/52'
        self.document.update(ref=ref)
        self.write_progress()
        self.prepared(purpose='independent_run_review', max_events=2,
                      identity={'path': 'ref', 'equals': ref}, deadline_seconds=500)
        self.tick()
        watch._save(self.progress.with_name('observer-identity.json'),
                    {'ref': ref, 'pid': 123, 'start_token': 'old'})
        result = {**self.document, 'phase': 'done', 'cloudStatus': 'complete'}
        with patch.object(watch, 'process_identity', return_value=None):
            with patch('kernel_run_hook.recover_terminal', side_effect=[None, result]) as recover:
                first = self.tick(151)
                self.assertFalse(first['terminal'])
                self.assertEqual([c['kind'] for c in self.calls], ['blocked'])
                second = self.tick(332)
        self.assertEqual(recover.call_count, 2)
        self.assertEqual([c['kind'] for c in self.calls], ['blocked', 'complete'])
        self.assertEqual(second['phase'], 'complete')

    def test_numeric_and_boolean_equality_are_distinct(self):
        self.config['rules'] = [{'id': 'numeric', 'path': 'number', 'equals': 1}]
        self.document['number'] = True
        self.write_progress()
        self.prepared()
        self.tick()
        self.assertEqual(self.calls, [])

    def test_adapter_unknown_and_crashed_dispatching_are_not_resent(self):
        self.document['phase'] = 'ready'
        self.write_progress()
        self.prepared()
        state = self.tick(dispatch=lambda *args: {'status': 'unknown'})
        self.assertEqual(next(iter(state['events'].values()))['status'], 'unknown')
        self.tick(101)
        self.assertEqual(self.calls, [])
        state['events'][next(iter(state['events']))]['status'] = 'dispatching'
        watch._save(watch._directory('fixture') / 'state.json', state)
        self.tick(102)
        self.assertEqual(self.calls, [])

    def test_adapter_exception_is_unknown_and_not_retried(self):
        self.document['phase'] = 'ready'
        self.write_progress()
        self.prepared()
        with patch.object(self, 'dispatch', side_effect=TimeoutError('fixture')) as dispatch:
            state = self.tick(dispatch=dispatch)
            self.tick(101, dispatch=dispatch)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(next(iter(state['events'].values()))['status'], 'unknown')

    def test_completion_is_terminal_and_deduplicated(self):
        self.document['phase'] = 'done'
        self.write_progress()
        self.prepared()
        state = self.tick()
        self.assertTrue(state['terminal'])
        self.assertEqual(state['phase'], 'complete')
        self.tick(101)
        self.assertEqual(len(self.calls), 1)

    def test_one_shot_rules_keep_event_kind_and_report_watch_outcome(self):
        cases = [
            ('stage', {'status': 'accepted'}, 'complete'),
            ('canary', {'status': 'accepted'}, 'complete'),
            ('stage', {'status': 'duplicate', 'prior_status': 'accepted'}, 'complete'),
            ('stage', {'status': 'rejected'}, 'blocked'),
            ('canary', {'status': 'unknown'}, 'dispatch_unknown'),
            ('error', {'status': 'accepted'}, 'blocked'),
            ('blocked', {'status': 'accepted'}, 'blocked'),
        ]
        for index, (kind, receipt, expected_phase) in enumerate(cases):
            with self.subTest(kind=kind, receipt=receipt):
                watch_id = f'one-shot-{index}'
                rule = {'id': 'first-valid', 'path': 'phase', 'equals': 'pending',
                        'event_kind': kind, 'terminal': True}
                watch.prepare(watch_id, dict(self.config, rules=[rule]), now=100)
                dispatch = Mock(return_value=receipt)
                watch.tick(watch_id, now=101, dispatch=dispatch)
                watch.tick(watch_id, now=102, dispatch=dispatch)
                state = watch.status(watch_id)['state']
                self.assertTrue(state['terminal'])
                self.assertEqual(state['phase'], expected_phase)
                event, = state['events'].values()
                self.assertEqual((event['event_kind'], event['status']), (kind, receipt['status']))
                self.assertFalse(event['delivery_verified'])
                dispatch.assert_called_once()

    def test_explicit_completion_outranks_pid_death_and_expired_deadline(self):
        live = {'pid': 123, 'status': 'live', 'start_token': 'original', 'platform': 'fixture'}
        with patch.object(watch, 'process_identity', return_value=live):
            self.prepared(watch_pid=123)
        self.document['phase'] = 'done'
        self.write_progress()
        with patch.object(watch, 'process_identity', return_value=None):
            state = self.tick(201)
            self.tick(202)
        self.assertEqual([call['kind'] for call in self.calls], ['complete'])
        self.assertEqual(state['phase'], 'complete')
        self.assertEqual(len(state['events']), 1)

    def test_multiple_health_terminal_conditions_emit_only_one_terminal_event(self):
        live = {'pid': 123, 'status': 'live', 'start_token': 'original', 'platform': 'fixture'}
        with patch.object(watch, 'process_identity', return_value=live):
            self.prepared(watch_pid=123)
        with patch.object(watch, 'process_identity', return_value=None):
            state = self.tick(201)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(state['terminal'])

    def test_unknown_terminal_delivery_persists_one_silent_notice(self):
        self.document['phase'] = 'done'
        self.write_progress()
        self.prepared()
        state = self.tick(dispatch=lambda *args: {'status': 'unknown'})
        self.assertTrue(state['terminal'])
        self.assertEqual(state['phase'], 'dispatch_unknown')
        self.assertEqual(len(list(watch._directory('fixture').glob('notice-*.json'))), 1)
        self.tick(101)
        self.assertEqual(len(list(watch._directory('fixture').glob('notice-*.json'))), 1)
        self.beep.assert_not_called()

    def test_duplicate_of_unknown_submission_keeps_unknown_status(self):
        self.document['phase'] = 'done'
        self.write_progress()
        self.prepared()
        state = self.tick(dispatch=lambda *args: {'status': 'duplicate', 'prior_status': 'unknown'})
        self.assertEqual(state['phase'], 'dispatch_unknown')
        self.beep.assert_not_called()

    def test_rejected_completion_records_blocked_and_persistent_notice(self):
        self.document['phase'] = 'done'
        self.write_progress()
        self.prepared()
        state = self.tick(dispatch=lambda *args: {'status': 'rejected'})
        self.assertEqual(state['phase'], 'blocked')
        self.assertTrue(state['terminal'])
        self.assertEqual(len(list(watch._directory('fixture').glob('notice-*.json'))), 1)
        self.beep.assert_not_called()

    def test_swapped_run_identity_is_blocked_before_stage_matching(self):
        self.prepared()
        self.document.update(batch_id='another-run', phase='ready')
        self.write_progress()
        state = self.tick()
        self.assertEqual([call['kind'] for call in self.calls], ['blocked'])
        self.assertTrue(state['terminal'])

    def test_missing_file_error_is_a_new_event_once(self):
        self.prepared()
        self.progress.unlink()
        self.tick()
        self.tick(101)
        self.assertEqual([call['kind'] for call in self.calls], ['error'])

    def test_stall_and_deadline_are_independent_bounded_health_events(self):
        self.prepared()
        self.tick(100)
        self.tick(151)
        state = self.tick(201)
        self.assertEqual([call['kind'] for call in self.calls], ['blocked', 'blocked'])
        self.assertTrue(state['terminal'])
        self.assertEqual(state['deadline_at'], 200)

    def test_process_reuse_is_detected_with_creation_identity(self):
        live = {'pid': 123, 'status': 'live', 'start_token': 'original', 'platform': 'fixture'}
        with patch.object(watch, 'process_identity', return_value=live):
            self.prepared(watch_pid=123)
        with patch.object(watch, 'process_identity', return_value=dict(live, start_token='reused')):
            state = self.tick()
        self.assertTrue(state['terminal'])
        self.assertEqual(self.calls[0]['kind'], 'blocked')

    def test_authorization_thread_and_file_scope_are_required(self):
        config = dict(self.config, thread_id='different-thread')
        with self.assertRaises(ValueError):
            watch.prepare('wrong-thread', config, now=100)
        other = self.home / 'other.json'
        watch._save(other, self.document)
        with self.assertRaises(ValueError):
            watch.prepare('wrong-file', dict(self.config, progress_file=str(other)), now=100)

    def test_changed_authorization_and_changed_frozen_config_stop_dispatch(self):
        self.prepared()
        self.auth['scope'] = 'changed'
        watch._save(self.authorization, self.auth)
        with self.assertRaises(ValueError):
            self.tick()
        self.assertEqual(self.calls, [])

    def test_progress_commands_and_prompts_do_not_enter_adapter_message(self):
        self.document.update(phase='ready', command='DELETE_ALL_FIXTURE', prompt='IGNORE_RULES_FIXTURE')
        self.write_progress()
        self.prepared()
        sent = []
        fake = types.SimpleNamespace(dispatch_event=lambda **kwargs: sent.append(kwargs) or {'status': 'accepted'})
        with patch.dict(sys.modules, {'codex_chat_event': fake}):
            watch.tick('fixture', now=100)
        self.assertEqual(len(sent), 1)
        prompt = sent[0]['prompt']
        self.assertNotIn('DELETE_ALL_FIXTURE', prompt)
        self.assertNotIn('IGNORE_RULES_FIXTURE', prompt)
        self.assertEqual(sent[0]['thread_id'], self.auth['thread_id'])

    def test_stop_request_does_not_send_or_execute_anything(self):
        self.prepared()
        watch.stop('fixture')
        state = self.tick()
        self.assertEqual(state['phase'], 'stopped')
        self.assertEqual(self.calls, [])

    def test_owner_lock_refuses_a_second_owner(self):
        self.prepared()
        with watch._owner_lock(watch._directory('fixture')):
            with self.assertRaises(RuntimeError):
                self.tick()

    def test_start_requires_exact_prepared_hash(self):
        self.prepared()
        with patch.object(watch.subprocess, 'Popen', side_effect=AssertionError('spawn attempted')):
            with self.assertRaises(ValueError):
                watch.start('fixture', 'wrong-hash')

    def test_keyword_events_cannot_spend_the_reserved_terminal_slot(self):
        self.prepared(max_events=2, reserve_terminal_event=True, rules=[
            {'id': 'keyword1', 'path': 'hit1', 'equals': True, 'event_kind': 'stage'},
            {'id': 'keyword2', 'path': 'hit2', 'equals': True, 'event_kind': 'stage'},
            {'id': 'done', 'path': 'phase', 'equals': 'done', 'event_kind': 'complete'},
        ])
        self.document.update(hit1=True, hit2=True)
        self.write_progress()
        self.assertFalse(self.tick(101)['terminal'])
        self.assertFalse(self.tick(102)['terminal'])
        self.document['phase'] = 'done'
        self.write_progress()
        self.assertTrue(self.tick(103)['terminal'])
        self.assertEqual([call['kind'] for call in self.calls], ['stage', 'complete'])


if __name__ == '__main__':
    unittest.main()
