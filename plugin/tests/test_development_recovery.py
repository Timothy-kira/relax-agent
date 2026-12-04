import contextlib
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import development_recovery as dr
import push_diagnostics as pd
import push_recovery as pr


class Fixture:
    def __init__(self, root):
        self.root = Path(root)
        self.ref, self.account, self.kid = 'owner/notebook', 'owner', 123
        self.config = {'execution_authorized': True, 'formal_eval': False,
            'planned_sessions': 1, 'optimizer_updates': 0,
            'automatic_episode_retries': 0, 'task_id': 'development_task'}
        self.failed = self.make_payload('failed', 'old.py.ipynb', large=True)
        self.new = self.make_payload('replacement', 'notebook.ipynb')
        self.old_meta = (self.root / 'failed/kernel-metadata.json').read_bytes()
        self.receipt = {'ref': self.ref, 'beforeVersion': 58, 'kernelId': self.kid,
            'receiptVersion': None, 'submissionStatus': 'unknown', 'retryAllowed': False,
            'exitCode': 1, 'guardState': 'complete', 'metadataSha256': pr._sha(self.old_meta),
            'submittedAt': time.time(), 'inputRef': self.ref}
        self.receipt_path = self.root / 'receipt.json'
        self.write(self.receipt_path, self.receipt)
        self.failure = self.root / 'failure'; self.failure.mkdir()
        raw = self.receipt_path.read_bytes()
        (self.failure / 'native-push-guard.original.json').write_bytes(raw)
        report = {'endpoint': pd.ENDPOINT, 'httpStatus': 400,
            'response': {'error': {'code': 400, 'status': 'INVALID_ARGUMENT', 'message': dr.MESSAGE}},
            'requestSummary': {'fields': {'text': {'utf8Bytes': 1200000}}}}
        log = (pd.PREFIX + json.dumps(report) + '\n').encode()
        (self.failure / 'launch-response.log').write_bytes(log)
        self.write(self.failure / 'launch-result.json', {'timed_out': False,
            'actual_exit_code': 3, 'stdout_stderr_sha256': pr._sha(log),
            'native_guard_sha256': pr._sha(raw)})
        self.write(self.failure / 'launch-attempted.json', {'force': False, 'automatic_retry': False,
            'prior_version': 58, 'prior_state': 'complete',
            'metadata_sha256': pr._sha(self.old_meta), 'not_before': self.receipt['submittedAt'] - 1})
        self.controller = self.root / 'controller'; self.controller.mkdir()
        self.controller_spec = self.root / 'failed-controller-spec.json'
        self.write(self.controller_spec, {'kind': 'development'})
        self.write(self.controller / 'status.json', {'terminal': True, 'status': 'failed',
            'worker_done': True, 'exit_code': 1, 'worker_process': {'pid': 1234}})
        self.write(self.controller / 'config.frozen.json', {'formal_eval': False, 'kind': 'local',
            'command': ['python', 'worker', '--spec', str(self.controller_spec)]})
        self.plan = {'schema': dr.SCHEMA, 'mode': 'development', 'ref': self.ref,
            'account': self.account, 'receiptSha256': pr._sha(raw),
            'failedSpec': str(self.failed), 'replacementSpec': str(self.new),
            'controller': str(self.controller), 'failedControllerSpec': str(self.controller_spec),
            'failureRun': str(self.failure)}
        self.observations = []
        self.ks = types.SimpleNamespace(_push_lock=self.lock, _push_token=lambda account: 'test-token',
            _verify_push_owner=lambda *args: None)

    @staticmethod
    def write(path, value):
        Path(path).write_text(json.dumps(value), encoding='utf8')

    @contextlib.contextmanager
    def lock(self, ref):
        yield str(self.receipt_path)

    def observe(self, ks, ref, token, kid, version, deadline):
        self.observations.append(version)
        return {'ref': ref, 'id': kid, 'version': version, 'versionState': 'complete', 'latestState': 'complete'}

    def make_payload(self, name, filename, large=False):
        folder = self.root / name; folder.mkdir()
        meta = {'id': self.ref, 'id_no': self.kid, 'title': 'same title', 'code_file': filename,
            'kernel_type': 'notebook', 'language': 'python', 'is_private': True, 'enable_gpu': True,
            'enable_tpu': False, 'enable_internet': False, 'machine_shape': 'NvidiaL4',
            'model_sources': ['model/1'], 'competition_sources': ['competition'],
            'dataset_sources': ['private/data/1'], 'docker_image': 'fixed'}
        code = 'import json\nCONFIG = json.loads(' + repr(json.dumps(self.config)) + ')\n'
        if large: code += '# ' + 'x' * 1100000 + '\n'
        notebook = {'cells': [{'cell_type': 'code', 'source': code}], 'metadata': {}, 'nbformat': 4, 'nbformat_minor': 5}
        self.write(folder / 'kernel-metadata.json', meta); self.write(folder / filename, notebook)
        spec = {'schema': 'kaggle-development-launch/v2', 'mode': 'development', 'formal_eval': False,
            'ref': self.ref, 'numericId': self.kid, 'folder': str(folder),
            'launchArguments': {'folder': str(folder), 'account': self.account, 'force': False,
                'accelerator': 'gpu', 'timeout_seconds': 9000, 'declares': name, 'competition': 'competition'},
            'limits': {'GPUSeconds': 9000, 'developmentTaskAttempts': 1, 'formalTaskAttempts': 0,
                'optimizerUpdates': 0, 'automaticRetries': 0, 'successorRuns': 0},
            'hashes': {n: pr._sha((folder / n).read_bytes()) for n in ['kernel-metadata.json', filename]},
            'typedPreflight': {'sourceSha256': pr._sha((folder / filename).read_bytes()),
                'textUtf8Bytes': 700, 'SaveCalls': 0}}
        path = self.root / (name + '-spec.json'); self.write(path, spec)
        return path


class DevelopmentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.f = Fixture(self.temp.name)
        # The real guarded push now records shared resource occupancy. Keep all
        # such metadata inside this fixture, never the user's live registry.
        environment = patch.dict(os.environ, {"KAGGLE_AGENT_HOME": str(self.f.root / "agent-home")})
        environment.start(); self.addCleanup(environment.stop)

    def prepare(self):
        with patch.object(pr, '_pid_alive', return_value=False), patch.object(pr, '_observe', self.f.observe), patch.object(pr, 'OBSERVATION_GAP', 0):
            return pr.prepare(self.f.ks, self.f.plan)

    def consume(self, observe=None, **overrides):
        args = dict(ks=self.f.ks, receipt_path=str(self.f.receipt_path),
            folder=str(self.f.root / 'replacement'), account=self.f.account, token='test-token',
            cmd=['kernels', 'push', '-p', str(self.f.root / 'replacement'), '--timeout', '9000', '--accelerator', 'NvidiaL4'])
        args.update(overrides)
        with patch.object(pr, '_pid_alive', return_value=False), patch.object(pr, '_observe', observe or self.f.observe):
            return pr.consume(**args)

    def test_prepare_and_consume_preserve_original_and_burn_once(self):
        original = self.f.receipt_path.read_bytes()
        out = self.prepare(); self.assertEqual(out['workloadsStarted'], 0)
        self.assertEqual(self.f.observations, [58, 58])
        self.assertEqual(self.f.receipt_path.read_bytes(), original)
        self.assertTrue(pr.available(self.f.receipt_path))
        audit, meta, source = self.consume()
        self.assertFalse(audit['force']); self.assertEqual(audit['attemptBudget'], 1)
        self.assertEqual(source, (self.f.root / 'replacement/notebook.ipynb').read_bytes())
        self.assertEqual(meta, (self.f.root / 'replacement/kernel-metadata.json').read_bytes())
        self.assertFalse(pr.available(self.f.receipt_path))
        with self.assertRaises(ValueError): self.consume()
        self.assertEqual(self.f.receipt_path.read_bytes(), original)

    def test_second_prepare_refused(self):
        self.prepare()
        with self.assertRaises(ValueError): self.prepare()

    def test_running_controller_refused(self):
        with patch.object(pr, '_pid_alive', return_value=True):
            with self.assertRaises(ValueError): pr.prepare(self.f.ks, self.f.plan)

    def test_unknown_or_advanced_remote_refused(self):
        with patch.object(pr, '_pid_alive', return_value=False), patch.object(pr, '_observe', side_effect=ValueError('changed')):
            with self.assertRaises(ValueError): pr.prepare(self.f.ks, self.f.plan)
        self.assertFalse(pr.available(self.f.receipt_path))

    def test_changed_receipt_refused(self):
        self.f.receipt_path.write_text('{}')
        with self.assertRaises(ValueError): self.prepare()

    def test_timeout_not_validation_recovery(self):
        path = self.f.failure / 'launch-result.json'; v = pr._json(path); v['timed_out'] = True; Fixture.write(path, v)
        with self.assertRaises(ValueError): self.prepare()

    def test_wrong_error_body_refused(self):
        path = self.f.failure / 'launch-response.log'; path.write_text('timeout')
        outcome_path = self.f.failure / 'launch-result.json'; outcome = pr._json(outcome_path)
        outcome['stdout_stderr_sha256'] = pr._sha(path.read_bytes()); Fixture.write(outcome_path, outcome)
        with self.assertRaises(ValueError): self.prepare()

    def test_budget_identity_and_formal_negative_cases(self):
        original = pr._json(self.f.new)
        mutations = [lambda v: v.update(formal_eval=True),
            lambda v: v['launchArguments'].update(force=True),
            lambda v: v['launchArguments'].update(timeout_seconds=9001),
            lambda v: v['limits'].update(formalTaskAttempts=1),
            lambda v: v['limits'].update(optimizerUpdates=1),
            lambda v: v['limits'].update(developmentTaskAttempts=2),
            lambda v: v['limits'].update(automaticRetries=1),
            lambda v: v['launchArguments'].update(account='foreign'),
            lambda v: v['typedPreflight'].update(textUtf8Bytes=1000000),
            lambda v: v['typedPreflight'].update(SaveCalls=1)]
        for mutation in mutations:
            value = copy.deepcopy(original); mutation(value); Fixture.write(self.f.new, value)
            with self.subTest(value=value):
                with self.assertRaises(ValueError): dr.payload(pr, self.f.new, self.f.ref, self.f.kid, self.f.account, replacement=True)
        Fixture.write(self.f.new, original)

    def test_payload_tamper_refused(self):
        p = self.f.root / 'replacement/notebook.ipynb'; p.write_text(p.read_text() + ' ')
        with self.assertRaises(ValueError): self.prepare()

    def test_expired_or_different_account_token_refused(self):
        self.prepare()
        with self.assertRaises(ValueError): self.consume(token='another-token')
        directory = pr._evidence_dir(self.f.receipt_path, pr._sha(self.f.receipt_path.read_bytes()))
        permit = pr._json(directory / 'permit.json'); permit['expiresAt'] = 0; Fixture.write(directory / 'permit.json', permit)
        with self.assertRaises(ValueError): self.consume()

    def test_changed_command_or_local_evidence_refused(self):
        self.prepare()
        with self.assertRaises(ValueError): self.consume(cmd=['kernels', 'push', '--force'])
        (self.f.root / 'replacement/notebook.ipynb').write_text('{}')
        with self.assertRaises(ValueError): self.consume()

    def test_final_remote_change_burns_no_permit(self):
        self.prepare()
        def changed(*args): raise ValueError('running')
        with self.assertRaises(ValueError): self.consume(observe=changed)
        self.assertTrue(pr.available(self.f.receipt_path))

    def test_original_guard_consumes_permit_and_runs_once_without_force(self):
        import kaggle_server as ks
        self.prepare()
        calls = []
        def gate(folder, account, label, *, context, token):
            context.update(version='58', state='complete', id=self.f.kid)
        def run(command, account, **kwargs):
            calls.append(command)
            staging = Path(command[command.index('-p') + 1])
            meta = pr._json(staging / 'kernel-metadata.json')
            self.assertEqual(meta['code_file'], 'notebook.ipynb')
            self.assertEqual((staging / 'notebook.ipynb').read_bytes(),
                (self.f.root / 'replacement/notebook.ipynb').read_bytes())
            return 0, 'Kernel version 59 successfully pushed. Please check progress at https://www.kaggle.com/code/owner/notebook\n', ''
        with patch.object(ks, '_push_lock', self.f.lock), patch.object(ks, '_push_ref', return_value=self.f.ref), \
             patch.object(ks, '_push_token', return_value='test-token'), patch.object(ks, '_push_gate', gate), \
             patch.object(ks, '_terminal_version', return_value={'version':'58','state':'complete','id':self.f.kid}), \
             patch.object(ks, '_verify_push_owner', return_value=None), patch.object(ks, 'run_kaggle', run), \
             patch.object(pr, '_pid_alive', return_value=False), patch.object(pr, '_observe', self.f.observe):
            folder = str(self.f.root / 'replacement')
            cmd = ['kernels','push','-p',folder,'--timeout','9000','--accelerator','NvidiaL4']
            result = ks._guarded_push(folder, self.f.account, 'test', cmd, False)
            self.assertEqual(result['structuredContent']['submissionStatus'], 'submitted')
            self.assertEqual(result['structuredContent']['version'], 59)
            again = ks._guarded_push(folder, self.f.account, 'test', cmd, False)
            self.assertTrue(again['isError'])
        self.assertEqual(len(calls), 1)
        native = pr._json(self.f.receipt_path)
        self.assertEqual(native['recovery']['kind'], dr.SCHEMA)
        self.assertEqual(native['beforeVersion'], 58)

    def test_existing_cpu_payload_contract_unchanged(self):
        folder = self.f.root / 'cpu'; folder.mkdir()
        meta = {'id':self.f.ref,'id_no':self.f.kid,'code_file':'notebook.ipynb',
            'language':'python','kernel_type':'notebook','is_private':True,
            'enable_gpu':False,'enable_tpu':False,'enable_internet':False}
        Fixture.write(folder/'kernel-metadata.json',meta)
        Fixture.write(folder/'notebook.ipynb',{'cells':[]})
        spec={'ref':self.f.ref,'numericId':self.f.kid,'folder':str(folder),
            'launchArguments':{'folder':str(folder),'account':self.f.account,'accelerator':'none',
                'force':False,'timeout_seconds':180,'declares':'cpu','competition':'competition'},
            'gpuQuotaHoursCap':0,'cpuSecondsHardCap':180,
            'hashes':{n:pr._sha((folder/n).read_bytes()) for n in ['kernel-metadata.json','notebook.ipynb']}}
        path=self.f.root/'cpu-spec.json';Fixture.write(path,spec)
        self.assertEqual(pr._payload(path,self.f.ref,self.f.kid,self.f.account)[0]['timeoutSeconds'],180)


class TypedSourcePreflightTests(unittest.TestCase):
    def check(self, text, allowed):
        calls = []
        class Client:
            def save_kernel(self, request=None): calls.append(request); return 'ok'
        class Error(Exception): pass
        request = types.SimpleNamespace(text=text, to_dict=lambda: {'text': text})
        original = Client.save_kernel
        with pd.capture_errors(Client, Error):
            if allowed: self.assertEqual(Client().save_kernel(request), 'ok')
            else:
                with self.assertRaises(Error) as raised: Client().save_kernel(request)
                report = json.loads(str(raised.exception)[len(pd.PREFIX):])
                self.assertTrue(report['preflightRejected']); self.assertEqual(report['submissionStatus'], 'not_sent')
                self.assertNotIn(text[:40], str(raised.exception))
        self.assertIs(Client.save_kernel, original); self.assertEqual(len(calls), int(allowed))

    def test_under_limit_calls_original_once(self): self.check('x' * 999999, True)
    def test_exact_limit_has_zero_Save_calls(self): self.check('x' * 1000000, False)
    def test_utf8_bytes_not_character_count(self): self.check('\u6c34' * 333334, False)


if __name__ == '__main__': unittest.main()
