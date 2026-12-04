"""Single-use recovery of a proven, unexecuted source-size rejection.

No force, formal evaluation, task replay, or network-ambiguous Save is accepted.
Remote checks are observations, not a transaction across other hosts.
"""
from __future__ import annotations
import ast
import json
import math
from pathlib import Path
import time

SCHEMA = 'bounded-development-recovery/v2'
MAX_GPU_SECONDS = 9000
SOURCE_LIMIT = 1000000
MESSAGE = 'The kernel source must be less than 1 megabytes in size.'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def config_from_source(source):
    notebook = json.loads(source)
    cells = notebook['cells']
    require(isinstance(cells, list) and len(cells) == 1 and cells[0]['cell_type'] == 'code',
            'recovery requires one inspectable development cell')
    code = cells[0]['source']
    code = ''.join(code) if isinstance(code, list) else code
    require(isinstance(code, str), 'notebook cell must contain source text')
    node = ast.parse(code)
    values = [item.value for item in node.body if isinstance(item, ast.Assign)
              and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name)
              and item.targets[0].id == 'CONFIG']
    require(len(values) == 1, 'one explicit CONFIG is required')
    value = values[0]
    require(isinstance(value, ast.Call) and ast.unparse(value.func) == 'json.loads'
            and len(value.args) == 1 and not value.keywords, 'CONFIG must be literal JSON')
    return json.loads(ast.literal_eval(value.args[0]))


def payload(pr, path, ref, kernel_id, account, *, replacement):
    spec_path = Path(path).resolve()
    spec = pr._json(spec_path)
    args = spec.get('launchArguments', {})
    folder = Path(spec['folder']).resolve()
    metadata = (folder / 'kernel-metadata.json').read_bytes()
    meta = json.loads(metadata)
    filename = meta.get('code_file')
    require(isinstance(filename, str) and Path(filename).name == filename and '\\' not in filename,
            'source filename must be a simple local name')
    source = (folder / filename).read_bytes()
    limits = spec.get('limits', {})
    seconds = args.get('timeout_seconds')
    require(spec.get('schema') == 'kaggle-development-launch/v2' and spec.get('mode') == 'development'
            and spec.get('formal_eval') is False and spec.get('ref') == ref
            and spec.get('numericId') == kernel_id and args.get('account') == account
            and pr._same_path(args.get('folder', ''), folder) and args.get('force') is False
            and args.get('accelerator') == 'gpu' and type(seconds) is int
            and 0 < seconds <= MAX_GPU_SECONDS and limits.get('GPUSeconds') == seconds
            and limits.get('developmentTaskAttempts') == 1
            and limits.get('formalTaskAttempts') == limits.get('optimizerUpdates') == 0
            and limits.get('automaticRetries') == limits.get('successorRuns') == 0
            and isinstance(args.get('declares'), str) and bool(args['declares'])
            and isinstance(args.get('competition'), str) and bool(args['competition']),
            'only one bounded GPU development diagnostic with force=false is supported')
    require(meta.get('id') == ref and meta.get('id_no') == kernel_id
            and meta.get('kernel_type') == 'notebook' and meta.get('language') == 'python'
            and meta.get('is_private') is True and meta.get('enable_gpu') is True
            and meta.get('enable_tpu') is False and meta.get('enable_internet') is False
            and meta.get('machine_shape') == 'NvidiaL4', 'private offline GPU identity is required')
    config = config_from_source(source)
    require(config.get('execution_authorized') is True and config.get('formal_eval') is False
            and config.get('planned_sessions') == 1 and config.get('optimizer_updates') == 0
            and config.get('automatic_episode_retries') == 0
            and isinstance(config.get('task_id'), str) and bool(config['task_id']),
            'actual Notebook CONFIG must agree with the development-only budget')
    hashes = {'kernel-metadata.json': pr._sha(metadata), filename: pr._sha(source)}
    require(spec.get('hashes') == hashes, 'frozen source or metadata changed')
    if replacement:
        require(filename == 'notebook.ipynb' and len(source) < SOURCE_LIMIT,
                'replacement must use a canonical Notebook filename and fit the source ceiling')
        typed = spec.get('typedPreflight', {})
        require(typed.get('sourceSha256') == pr._sha(source)
                and type(typed.get('textUtf8Bytes')) is int
                and 0 < typed['textUtf8Bytes'] < SOURCE_LIMIT
                and typed.get('SaveCalls') == 0, 'actual typed source-size preflight is required')
    return {'folder': str(folder), 'hashes': hashes, 'sourceFile': filename,
            'specPath': str(spec_path), 'specSha256': pr._sha(spec_path.read_bytes()),
            'timeoutSeconds': seconds, 'declares': args['declares'],
            'competition': args['competition'], 'title': meta.get('title'),
            'config': config, 'machineShape': meta['machine_shape']}, metadata, source


def stopped(pr, controller, failed_controller_spec):
    directory = Path(controller)
    state_path, cfg_path = directory / 'status.json', directory / 'config.frozen.json'
    state, config = pr._json(state_path), pr._json(cfg_path)
    require(state.get('terminal') is True and state.get('status') == 'failed'
            and state.get('worker_done') is True and type(state.get('exit_code')) is int
            and state['exit_code'] != 0 and config.get('formal_eval') is False
            and config.get('kind') == 'local', 'old local development launcher must be terminal failed')
    command = config.get('command', [])
    require('--spec' in command and pr._same_path(command[command.index('--spec') + 1], failed_controller_spec),
            'old controller is not linked to the failed frozen launch spec')
    for role in ['worker', 'runner', 'monitor', 'wake_dispatcher']:
        descriptor = state.get(role + '_process')
        if descriptor is not None:
            require(isinstance(descriptor, dict) and not pr._pid_alive(descriptor.get('pid')),
                    'old controller process is still alive or unknown')
    return [state_path, cfg_path, Path(failed_controller_spec)]


def rejection(pr, directory, prior, raw):
    directory = Path(directory)
    outcome = pr._json(directory / 'launch-result.json')
    log_path = directory / 'launch-response.log'
    require(outcome.get('timed_out') is False and outcome.get('actual_exit_code') == 3
            and outcome.get('stdout_stderr_sha256') == pr._sha(log_path.read_bytes())
            and outcome.get('native_guard_sha256') == pr._sha(raw)
            and (directory / 'native-push-guard.original.json').read_bytes() == raw,
            'actual failed Save logs and original receipt must match')
    log = log_path.read_text(encoding='utf-8')
    lines = [line[len('KAGGLE_SAVE_KERNEL_DIAGNOSTIC '):] for line in log.splitlines()
             if line.startswith('KAGGLE_SAVE_KERNEL_DIAGNOSTIC ')]
    require(len(lines) == 1 and 'successfully pushed' not in log
            and not any(term in log for term in ['TimeoutError', 'ConnectionError', 'ReadTimeout']),
            'ambiguous Save response is not eligible for development recovery')
    report = json.loads(lines[0])
    error = report.get('response', {}).get('error', {})
    size = report.get('requestSummary', {}).get('fields', {}).get('text', {}).get('utf8Bytes')
    require(report.get('endpoint') == 'kernels.KernelsApiService/SaveKernel'
            and report.get('httpStatus') == error.get('code') == 400
            and error.get('status') == 'INVALID_ARGUMENT' and error.get('message') == MESSAGE
            and type(size) is int and size >= SOURCE_LIMIT,
            'an exact source-size validation rejection is required')
    attempt = pr._json(directory / 'launch-attempted.json')
    require(attempt.get('force') is False and attempt.get('automatic_retry') is False
            and attempt.get('prior_version') == prior['beforeVersion']
            and attempt.get('prior_state') == 'complete'
            and attempt.get('metadata_sha256') == prior['metadataSha256']
            and type(attempt.get('not_before')) in (int, float)
            and math.isfinite(attempt['not_before']) and prior['submittedAt'] >= attempt['not_before'],
            'rejected Save is not bound to the original terminal pre-push identity')
    return size, [directory / name for name in ['launch-result.json', 'launch-response.log',
        'native-push-guard.original.json', 'launch-attempted.json']]


def prepare(pr, ks, plan):
    require(plan.get('schema') == SCHEMA and plan.get('mode') == 'development', 'development schema required')
    ref, account = plan['ref'], plan['account']
    require(pr.re.fullmatch(r'[\w.-]+/[\w.-]+', ref, pr.re.ASCII), 'invalid canonical ref')
    with ks._push_lock(ref) as receipt_path:
        raw = Path(receipt_path).read_bytes()
        receipt_sha, prior = pr._sha(raw), json.loads(raw)
        kernel_id, version = prior.get('kernelId'), prior.get('beforeVersion')
        require(receipt_sha == plan['receiptSha256'] and prior.get('ref') == ref
                and prior.get('receiptVersion') is None and prior.get('submissionStatus') == 'unknown'
                and prior.get('retryAllowed') is False and prior.get('exitCode') == 1
                and prior.get('guardState') == 'complete' and not prior.get('recovery')
                and type(kernel_id) is int and kernel_id > 0
                and type(version) is int and version >= 1, 'original unreconciled receipt is ineligible')
        directory = pr._evidence_dir(receipt_path, receipt_sha)
        require(not directory.exists(), 'a recovery permit for this receipt already exists')
        paths = stopped(pr, plan['controller'], plan['failedControllerSpec'])
        size, logs = rejection(pr, plan['failureRun'], prior, raw)
        failed, old_metadata, old_source = payload(pr, plan['failedSpec'], ref, kernel_id, account, replacement=False)
        replacement, metadata, source = payload(pr, plan['replacementSpec'], ref, kernel_id, account, replacement=True)
        require(pr._sha(old_metadata) == prior['metadataSha256'] and len(old_source) >= SOURCE_LIMIT and source != old_source
                and replacement['title'] == failed['title'] and replacement['declares'] != failed['declares']
                and replacement['competition'] == failed['competition']
                and replacement['timeoutSeconds'] <= failed['timeoutSeconds']
                and replacement['config'] == failed['config'],
                'replacement must preserve the exact development task/config and budget')
        old_meta, new_meta = json.loads(old_metadata), json.loads(metadata)
        for key in ['id', 'id_no', 'title', 'model_sources', 'competition_sources', 'docker_image',
                    'docker_image_pinning_type', 'machine_shape']:
            require(old_meta.get(key) == new_meta.get(key), 'replacement identity or execution image changed')
        require(set(old_meta.get('dataset_sources', [])) <= set(new_meta.get('dataset_sources', [])),
                'replacement cannot drop existing private inputs')
        paths += logs + [Path(plan['failedSpec']), Path(plan['replacementSpec'])]
        paths += [Path(item['folder']) / filename for item in [failed, replacement]
                  for filename in ['kernel-metadata.json', item['sourceFile']]]
        hashes = {str(p.resolve()): pr._sha(p.read_bytes()) for p in paths}
        token = ks._push_token(account)
        require(bool(token), 'saved account token unavailable')
        deadline = time.monotonic() + 55
        ks._verify_push_owner(ref, account, token, deadline)
        first = pr._observe(ks, ref, token, kernel_id, version, deadline)
        start = time.monotonic()
        time.sleep(pr.OBSERVATION_GAP)
        gap = time.monotonic() - start
        require(gap >= pr.OBSERVATION_GAP, 'stable observations require an elapsed gap')
        second = pr._observe(ks, ref, token, kernel_id, version, deadline)
        stopped(pr, plan['controller'], plan['failedControllerSpec'])
        require(Path(receipt_path).read_bytes() == raw and ks._push_token(account) == token,
                'receipt or credentials changed during recovery checks')
        for path, expected in hashes.items():
            require(pr._sha(Path(path).read_bytes()) == expected, 'recovery evidence changed')
        evidence = {'schema': 2, 'kind': SCHEMA, 'mode': 'development', 'createdAtUtc': pr._utc(),
            'ref': ref, 'account': account, 'kernelId': kernel_id, 'beforeVersion': version,
            'receiptSha256': receipt_sha, 'recordedHttpStatus': 400,
            'responseBodyAvailable': True, 'rejectedSourceUtf8Bytes': size,
            'controller': str(Path(plan['controller']).resolve()),
            'failedControllerSpec': str(Path(plan['failedControllerSpec']).resolve()),
            'failed': failed, 'replacement': replacement, 'localEvidenceSha256': hashes,
            'observations': [first, second], 'observationGapSeconds': gap,
            'automaticRecoveryLimit': 1, 'remoteAtomicGuarantee': False,
            'basis': 'Exact buffered Save400 source-size rejection, stopped local writer and two unchanged COMPLETE remote-version observations. No student or formal task ran.'}
        directory.mkdir(parents=True, exist_ok=False)
        with (directory / 'original-receipt.json').open('xb') as stream:
            stream.write(raw)
        pr._exclusive_json(directory / 'evidence.json', evidence)
        permit = {'evidenceSha256': pr._sha((directory / 'evidence.json').read_bytes()),
                  'credentialSha256': pr._sha(token.encode()), 'expiresAt': time.time() + pr.PERMIT_SECONDS}
        pr._exclusive_json(directory / 'permit.json', permit)
        return {'status': 'prepared', 'kind': SCHEMA, 'receiptUnchanged': True,
                'ref': ref, 'evidencePath': str(directory / 'evidence.json'),
                'expiresAt': permit['expiresAt'], 'workloadsStarted': 0,
                'maxRecoveryAttempts': 1, 'force': False, 'remoteAtomicGuarantee': False}


def consume(pr, ks, receipt_path, folder, account, token, cmd, evidence, permit, raw):
    replacement = evidence['replacement']
    require(evidence.get('kind') == SCHEMA and evidence.get('mode') == 'development'
            and evidence.get('automaticRecoveryLimit') == 1,
            'unsupported development recovery evidence')
    require(account == evidence['account'] and pr._same_path(folder, replacement['folder']),
            'recovery account or payload folder changed')
    require(cmd == ['kernels', 'push', '-p', folder, '--timeout', str(replacement['timeoutSeconds']),
                    '--accelerator', replacement['machineShape']], 'exact GPU launch command is required')
    stopped(pr, evidence['controller'], evidence['failedControllerSpec'])
    deadline = time.monotonic() + 35
    ks._verify_push_owner(evidence['ref'], account, token, deadline)
    observed = pr._observe(ks, evidence['ref'], token, evidence['kernelId'], evidence['beforeVersion'], deadline)
    for path, expected in evidence['localEvidenceSha256'].items():
        require(pr._sha(Path(path).read_bytes()) == expected, 'recovery evidence changed before Save')
    checked, metadata, source = payload(pr, replacement['specPath'], evidence['ref'],
        evidence['kernelId'], account, replacement=True)
    require(checked == replacement and ks._push_token(account) == token
            and Path(receipt_path).read_bytes() == raw, 'payload, credential or receipt changed before Save')
    stopped(pr, evidence['controller'], evidence['failedControllerSpec'])
    audit = {'consumedAtUtc': pr._utc(), 'kind': SCHEMA,
        'evidencePath': str(pr._evidence_dir(receipt_path, pr._sha(raw)) / 'evidence.json'),
        'evidenceSha256': permit['evidenceSha256'], 'originalReceiptSha256': pr._sha(raw),
        'finalObservation': observed, 'attemptBudget': 1, 'remoteAtomicGuarantee': False,
        'force': False, 'developmentTaskReplayed': False, 'formalTaskAttempts': 0}
    pr._exclusive_json(pr._evidence_dir(receipt_path, pr._sha(raw)) / 'consumed.json', audit)
    return audit, metadata, source
