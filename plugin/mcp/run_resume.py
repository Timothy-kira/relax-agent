"""Explicit recovery of registered observations, never of experiment execution.

Import and inspect are local only. No provider scan, model invocation, reservation,
submission, allocation or project command is performed by this module.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import random
import subprocess
import sys
import time
import uuid

import credentials
import resume_backoff
import resource_pool
import stage_watch

EXACT = re.compile(r'([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:v)?([1-9][0-9]*)\Z')
TERMINAL = frozenset({'complete', 'error', 'cancelled', 'canceled'})
ACTIVE = frozenset({'queued', 'running', 'starting', 'initializing'})
MAX_FILE = 2 * 1024 * 1024


class IdentityError(ValueError):
    """A frozen local or remote identity no longer matches."""


class AuthenticationRequired(ValueError):
    """The existing saved provider profile needs explicit authentication."""


def _read_bytes(path: Path) -> bytes:
    with path.open('rb') as stream:
        raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ValueError('Recovery metadata exceeds its size bound')
    return raw


def _read(path: Path) -> dict:
    value = json.loads(_read_bytes(path).decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Recovery metadata must be an object')
    return value


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _save(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stage_watch._save(path, value)


def _receipt(path: str | Path, account: str | None = None) -> dict:
    path = Path(path).resolve(strict=True)
    raw = _read_bytes(path)
    value = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Recovery receipt must be an object')
    if value.get('submissionStatus') == 'unknown':
        ref = value.get('ref') or value.get('inputRef')
        if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', ref):
            raise ValueError('Unknown submission has no exact canonical notebook identity')
        selected = account or (value.get('resourcePoolClaim') or {}).get('account_id')
        kind = 'kaggle_unknown'
    elif path.name == 'manifest.json' and value.get('run_id'):
        # Existing Colab manifests are recognized; no session is created to fill gaps.
        ref, selected, kind = value.get('session'), value.get('account'), 'colab'
        if not isinstance(ref, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', ref):
            return {'kind': kind, 'phase': 'needs_identity', 'receipt_path': str(path),
                    'receipt_sha256': _sha(raw), 'reason': 'No frozen real Colab session'}
        if account is not None and account != selected:
            raise ValueError('Selected Colab account differs from its original manifest')
        required = ('profile_id', 'profile_fingerprint', 'verified_email', 'event_nonce',
                    'frozen_script', 'script_sha256', 'created_at', 'timeout_seconds')
        if any(key not in value for key in required):
            return {'kind': kind, 'phase': 'needs_identity', 'ref': ref, 'account': selected,
                    'receipt_path': str(path), 'receipt_sha256': _sha(raw),
                    'reason': 'No frozen invocation identity for the existing Colab session'}
    else:
        ref, selected, kind = value.get('ref'), value.get('account'), 'kaggle'
        if not isinstance(ref, str) or not EXACT.fullmatch(ref):
            raise ValueError('Registered Kaggle receipt needs an exact saved version')
        if account is not None and account != selected:
            raise ValueError('The selected account differs from the registered receipt')
        if type(value.get('kernelId')) is not int or value['kernelId'] <= 0:
            raise ValueError('Registered Kaggle receipt lacks its stable kernel ID')
        if not value.get('competition') or not value.get('declaration'):
            raise ValueError('A run must retain its original declaration identity')
    if not isinstance(selected, str) or not selected:
        raise ValueError('Use an existing saved account explicitly; never infer a new account')
    deadline = value.get('deadline')
    if kind == 'colab':
        created, seconds = value['created_at'], value['timeout_seconds']
        if (type(created) not in (int, float) or not math.isfinite(created)
                or type(seconds) is not int or not 1 <= seconds <= 43200):
            raise ValueError('Invalid original Colab observation budget')
        deadline = created + seconds + 900
    if kind == 'kaggle' and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise ValueError('The original registered deadline is missing')
    return {'kind': kind, 'ref': ref, 'account': selected, 'receipt': value,
            'receipt_path': str(path), 'receipt_sha256': _sha(raw), 'deadline': deadline}


def _directory(context: dict) -> Path:
    exact = EXACT.fullmatch(context.get('ref', ''))
    identity = ((exact[1].lower() + '/' + str(int(exact[2]))) if exact
                else str(context.get('ref') or context['receipt_path']).lower())
    key = _sha((context['kind'] + ':' + identity).encode())[:32]
    return credentials.home_dir() / 'run-resume' / key


def inspect_run(receipt: str | Path, *, account: str | None = None) -> dict:
    """Inspect a specific local receipt. Does not resolve credentials or query a provider."""
    context = _receipt(receipt, account)
    directory = _directory(context)
    state = _read(directory / 'state.json') if (directory / 'state.json').exists() else {}
    visible = {key: value for key, value in state.items() if key != 'credential_sha256'}
    return {'provider': 'colab' if context['kind'] == 'colab' else 'kaggle',
            'ref': context.get('ref'), 'account': context.get('account'),
            'phase': state.get('phase', context.get('phase', 'not_resumed')),
            'receipt_sha256': context['receipt_sha256'], 'state': visible,
            'state_path': str(directory / 'state.json'), 'provider_reads': 0,
            'model_calls': 0, 'project_commands': 0}


def list_runs(*, competition: str | None = None, include_unknown: bool = False,
              limit: int = 1000) -> dict:
    """Discover only known local registry layouts, without provider or credential reads."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('Local discovery limit must be 1..1000')
    if type(include_unknown) is not bool:
        raise ValueError('include_unknown must be a boolean')
    home = credentials.home_dir().resolve()
    patterns = ['handoff/*/run-evidence/*/receipt.json',
                'handoff/*/branches/*/run-evidence/*/receipt.json',
                'handoff/*/quarantine/*/run-evidence/*/receipt.json',
                'colab/experiments/*/manifest.json']
    if include_unknown:
        patterns.append('push-guards/*.json')
    candidates = itertools.chain.from_iterable(home.glob(pattern) for pattern in patterns)
    rows, errors, seen = [], [], set()
    scanned, truncated = 0, False
    for candidate in candidates:
        if scanned >= limit:
            truncated = True
            break
        scanned += 1
        try:
            path = candidate.resolve(strict=True)
            if not path.is_relative_to(home) or path in seen:
                continue
            seen.add(path)
            context = _receipt(path)
            raw = context.get('receipt') or _read(path)
            if context['kind'] == 'kaggle_unknown' and not include_unknown:
                continue
            if candidate.parent.name == 'push-guards' and context['kind'] != 'kaggle_unknown':
                continue
            task = raw.get('competition')
            if competition is not None and task != competition:
                continue
            state_file = _directory(context)/'state.json'
            original_state = candidate.with_name('status.json' if context['kind']=='colab' else 'progress.json')
            phase = context.get('phase', 'unknown')
            if state_file.exists():
                phase = _read(state_file).get('phase', phase)
            elif original_state.exists():
                phase = _read(original_state).get('phase', phase)
            exact = EXACT.fullmatch(context.get('ref', ''))
            canonical = exact[1].lower()+'/'+str(int(exact[2])) if exact else context.get('ref')
            rows.append({'provider': 'colab' if context['kind']=='colab' else 'kaggle',
                'canonical_ref': canonical, 'account': context.get('account'),
                'competition': task, 'declaration': raw.get('declaration') or raw.get('declares'),
                'receipt_path': str(path), 'saved_phase': phase,
                'submission_unknown': context['kind']=='kaggle_unknown'})
        except (OSError, ValueError) as error:
            errors.append({'receipt_path': str(candidate), 'error_type': type(error).__name__})
    return {'runs': rows, 'malformed_receipts': errors, 'scanned': scanned,
            'truncated': truncated, 'provider_reads': 0, 'model_calls': 0,
            'credentials_resolved': False}


def _credential(context: dict) -> tuple[str, str]:
    if context['kind'] == 'colab':
        import colab_accounts
        import colab_jobs
        manifest = context['receipt']
        profile = colab_accounts.resolve(context['account'])
        digest = colab_jobs._profile_fingerprint(profile)
        if (profile['id'] != manifest['profile_id'] or digest != manifest['profile_fingerprint']
                or profile.get('verified_email') != manifest['verified_email']):
            raise IdentityError('Colab profile changed after its frozen launch')
        source = Path(manifest['frozen_script'])
        if not source.is_file() or _sha(source.read_bytes()) != manifest['script_sha256']:
            raise IdentityError('The frozen Colab project source no longer matches')
        return '', digest
    import kaggle_server as server
    token = server._push_token(context['account'])
    if not token:
        raise ValueError('The saved credential is unavailable; explicit authentication is needed')
    return token, _sha(token.encode())


def _original_owner_stopped(context: dict) -> None:
    if context['kind'] == 'colab':
        path = Path(context['receipt_path']).with_name('owner.json')
        if not path.exists():
            raise ValueError('The original Colab owner receipt is missing')
        owner = _read(path)
        current = stage_watch.process_identity(owner.get('pid'))
        if current:
            identity = owner.get('identity') or {}
            if (current.get('status') != 'live' or not identity.get('start_token')
                    or current.get('start_token') == identity['start_token']):
                raise ValueError('Original Colab owner is alive or its death is unverified')
        return
    path = Path(context['receipt_path']).with_name('observer-identity.json')
    if context['kind'] == 'kaggle':
        import kernel_run_hook
        exact = EXACT.fullmatch(context['ref'])
        normalized = exact[1].lower() + '/' + str(int(exact[2]))
        native = kernel_run_hook._root(context['receipt']['competition']) / _sha(normalized.encode())[:24]
        if (native / 'receipt.json').exists():
            path = native / 'observer-identity.json'
    if not path.exists():
        progress = path.with_name('progress.json')
        if progress.exists() and _read(progress).get('phase') in ('starting', 'watching'):
            raise ValueError('Legacy observer has no creation identity; inspect it explicitly')
        return
    identity = _read(path)
    if type(identity.get('pid')) is not int or not identity.get('start_token'):
        raise ValueError('Original observer identity is incomplete')
    current = stage_watch.process_identity(identity['pid'])
    if current and (current.get('status') != 'live' or current.get('start_token') == identity['start_token']):
        raise ValueError('The original observer is alive or its death is unverified')


@contextmanager
def _lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    # OS advisory ownership is released on death; no stale PID or lock-file deletion.
    with stage_watch._owner_lock(directory):
        yield


def advance_log_watermark(previous: dict, text: str) -> tuple[dict, str]:
    """Append detection only. A resumed, truncated or rotated log creates a baseline."""
    length = previous.get('length')
    appended = (type(length) is int and length >= 0 and len(text) >= length
                and previous.get('sha256') == _sha(text[:length].encode()))
    tail = text[length:] if appended and previous.get('established') else ''
    return {'length': len(text), 'sha256': _sha(text.encode()), 'established': True}, tail


def _log_child(context: dict, result_file: Path, expected_credential: str) -> None:
    """Call the real log API in an owned, deadline-bounded metadata process tree."""
    import kaggle_server as server
    if _credential(context)[1] != expected_credential:
        raise ValueError('Credential changed before the exact log read')
    directory = result_file.parent / 'snapshot'
    directory.mkdir(parents=True, exist_ok=True)
    result = server._kernel_logs(context['ref'], str(directory), context['account'])
    _save(result_file, {'isError': result.get('isError', True),
                        'structuredContent': result.get('structuredContent', {})})


def _logs(context: dict, token: str, deadline: float) -> str | None:
    from codex_event_process import OwnedMcpProcess
    import kernel_run_hook
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    directory = _directory(context) / 'log-read'
    directory.mkdir(parents=True, exist_ok=True)
    identity = uuid.uuid4().hex
    result_file = directory / (identity + '.json')
    gate = directory / (identity + '.gate')
    started = time.time_ns()
    command = [sys.executable, '-B', str(Path(__file__).resolve()), '_logs',
               '--receipt', context['receipt_path'], '--expected-sha256', context['receipt_sha256'],
               '--account', context['account'], '--result-file', str(result_file),
               '--expected-credential-sha256', _sha(token.encode())]
    try:
        with (directory/(identity + '.stderr.log')).open('wb') as error:
            with OwnedMcpProcess(command, gate, stdout=subprocess.DEVNULL, stderr=error) as owned:
                owned.process.communicate(timeout=remaining)
                if owned.process.returncode:
                    return None
        result = _read(result_file)
        data = result.get('structuredContent', {})
        if result.get('isError') or data.get('ref') != context['ref'] or data.get('logTransport') == 'unavailable':
            return None
        snapshot_dir = (directory/'snapshot').resolve()
        selected = data.get('logPath')
        files = [Path(selected)] if selected else [p for p in snapshot_dir.rglob('*.log')
                                                   if p.stat().st_mtime_ns >= started]
        if len(files) != 1:
            return None
        path = files[0].resolve(strict=True)
        if not path.is_relative_to(snapshot_dir) or path.stat().st_size > 8 * 1024 * 1024:
            return None
        return kernel_run_hook._plain_log(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    finally:
        result_file.unlink(missing_ok=True)
        gate.unlink(missing_ok=True)


def _observe(context: dict, token: str, deadline: float) -> dict:
    """Reuse production identity/size/typed-RPC handling; only exact status is read."""
    if context['kind'] == 'colab':
        return _observe_colab(context, deadline)
    import kaggle_server as server
    unknown = context['kind'] == 'kaggle_unknown'
    match = EXACT.fullmatch(context['ref']) if not unknown else None
    ref = context['ref'] if unknown else match[1]
    owner, slug = ref.split('/')
    server._verify_push_owner(ref, context['account'], token, deadline)
    metadata = server._kernel_metadata(ref, token, deadline)
    expected = context['receipt'].get('kernelId')
    if type(expected) is not int or metadata.get('id') != expected or metadata.get('ref') != ref:
        raise IdentityError('Remote stable notebook identity differs from the frozen receipt')
    request = {'userName': owner, 'kernelSlug': slug}
    if match:
        request['versionLabel'] = 'v' + match[2]
    row = server._ownership_rpc('kernels.KernelsApiService/GetKernelSessionStatus', request, token, deadline)
    status = str(row.get('status', '')).lower()
    if not row and match and metadata.get("currentVersionNumber") == int(match[2]):
        # A kernel the platform is still holding has no session yet, so this endpoint has no
        # status to report and answers with an empty object. Measured on live runs: a COMPLETE
        # kernel answered with a status field while every queued kernel answered with an empty
        # object. That is a live run, not an identity failure, so it must not be classified as
        # a permanent read error that closes recovery for good.
        status = 'queued'
    if status not in ACTIVE | TERMINAL:
        raise ValueError('Exact provider status is unrecognized')
    result = {'status': status, 'kernel_id': expected, 'ref': context['ref'],
            'observed_latest_version': metadata.get('currentVersionNumber'),
            'submission_unknown': unknown, 'checked_at': time.time()}
    if not unknown and not context.get('terminal_check_only'):
        logs = _logs(context, token, deadline)
        if logs is not None:
            result['logs'] = logs
        else:
            result['logs_unavailable'] = True
    return result


def _observe_colab(context: dict, deadline: float) -> dict:
    """Read the existing CLI session and nonce-bound remote invocation file."""
    import colab_accounts
    import colab_jobs
    import colab_transport
    manifest = context['receipt']
    local = colab_jobs.status(manifest['run_id'])
    if local.get('run_id') != manifest['run_id'] or local.get('session') != context['ref']:
        raise IdentityError('Local Colab state does not bind the real frozen session')

    def invoke(argv):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Colab read budget expired')
        result = colab_transport.run_colab(context['account'], argv, timeout_seconds=max(1, min(15, remaining)))
        _save(_directory(context) / 'colab-reads' / (uuid.uuid4().hex + '.json'),
              {'command': argv[0], 'session': context['ref'], 'result': result})
        if result['exit_code'] == 124:
            raise TimeoutError('Existing Colab read timed out')
        if result['exit_code'] == 78:
            raise AuthenticationRequired('Existing Colab profile needs explicit setup')
        if result['exit_code']:
            raise IdentityError('The existing Colab session or invocation could not be verified')
        return result

    identity = invoke(['whoami'])
    if colab_accounts.parse_whoami(identity['stdout'])['email'] != manifest['verified_email']:
        raise IdentityError('Google identity differs from the frozen run')
    status = invoke(['status', '-s', context['ref']])
    expected = 'CPU' if manifest.get('accelerator') == 'none' else str(manifest.get('accelerator') or '')
    if not expected or re.search(r'Hardware:\s*' + re.escape(expected) + r'\b', status['stdout']) is None:
        raise IdentityError('Existing Colab runtime does not match its frozen hardware')
    directory = _directory(context) / 'remote-observation'
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / 'remote-state.json'
    target.unlink(missing_ok=True)
    invoke(['download', '-s', context['ref'],
            '/content/kaggle-agent-runs/' + manifest['run_id'] + '/remote-state.json', str(target)])
    remote = _read(target)
    if remote.get('run_id') != manifest['run_id'] or remote.get('event_nonce') != manifest['event_nonce']:
        raise IdentityError('Remote state belongs to another Colab invocation')
    phase = remote.get('phase')
    if (phase not in ('running', 'complete', 'error', 'timeout')
            or (phase == 'complete' and (type(remote.get('exit_code')) is not int or remote['exit_code'] != 0))
            or (phase == 'error' and (type(remote.get('exit_code')) is not int or remote['exit_code'] == 0))
            or (phase == 'timeout' and remote.get('timed_out') is not True)):
        raise IdentityError('Remote invocation result is incomplete or inconsistent')
    return {'status': 'error' if phase == 'timeout' else phase, 'project_status': phase,
            'ref': context['ref'], 'run_id': manifest['run_id'], 'runtime_active': True,
            'runtime_cleanup_required': phase != 'running',
            'remote_state_path': str(target), 'remote_state_sha256': _sha(target.read_bytes()),
            'checked_at': time.time()}


def _pending(context: dict, state: dict) -> None:
    # One current summary per exact registered run, rather than replaying old events.
    path = _directory(context) / 'pending-summary.json'
    notifications = {}
    review_path = Path(context['receipt_path']).with_name('review-watch.json')
    if review_path.exists():
        watch_id = _read(review_path).get('watch_id')
        if isinstance(watch_id, str):
            previous_path = stage_watch._directory(watch_id) / 'state.json'
            if previous_path.exists():
                events = _read(previous_path).get('events', {})
                notifications = {key: item.get('status') for key, item in list(events.items())[:64]
                                 if isinstance(item, dict)}
    _save(path, {'schema': 'run-resume-pending/v1', 'ref': context.get('ref'),
                'phase': state['phase'], 'observation': state.get('observation'),
                'network': state.get('network', {}), 'historical_events_replayed': 0,
                'model_calls': 0, 'original_claims_unchanged': state.get('original_claims_unchanged', True),
                'prior_notification_states': notifications,
                'collapsed_prior_event_count': len(notifications),
                'workflow_checkpoint': {'schema': 'run-observation-checkpoint/v1',
                    'receipt_sha256': context['receipt_sha256'],
                    'phase': state['phase'], 'project_execution_authorized': False,
                    'continuation': 'read-evidence-and-review' if state['phase'] == 'archived_terminal'
                                    else 'inspect-only'}})


def _release_terminal_claim(context: dict, observation: dict) -> dict:
    """Release one verified exact-version occupancy, never an ambiguous submission."""
    if context['kind'] != 'kaggle' or observation['status'] not in TERMINAL:
        return {'status': 'unchanged'}
    exact = EXACT.fullmatch(context['ref'])
    view = resource_pool.status(provider='kaggle', account_id=exact[1].split('/')[0].lower(), active_only=True)
    matches = []
    for claim in view['claims']:
        bound = EXACT.fullmatch(claim.get('run_ref', ''))
        if (bound and bound[1].lower() == exact[1].lower() and int(bound[2]) == int(exact[2])
                and claim.get('notebook_ref', '').lower() == exact[1].lower()):
            matches.append(claim)
    if not matches:
        return {'status': 'not_tracked'}
    if len(matches) != 1:
        return {'status': 'needs_reconciliation', 'reason': 'More than one claim matches the exact run'}
    claim = matches[0]
    if claim['state'] == 'unknown':
        return {'status': 'unknown_retained', 'claim_id': claim['id']}
    if claim.get('external'):
        return {'status': 'external_confirmation_required', 'claim_id': claim['id']}
    thread = context.get('thread_id')
    if not thread or thread != claim['thread_id']:
        return {'status': 'needs_owner_context', 'claim_id': claim['id']}
    final = {'complete': 'completed', 'error': 'failed', 'cancelled': 'cancelled', 'canceled': 'cancelled'}[observation['status']]
    proof = _directory(context) / 'exact-terminal-observation.json'
    _save(proof, {'receipt_sha256': context['receipt_sha256'], 'observation': observation})
    released = resource_pool.release(claim['id'], final, thread, evidence={
        'confirmed': True, 'source': 'provider', 'reference': str(proof),
        'observed_state': final, 'sha256': _sha(proof.read_bytes())})
    return {'status': released['status'], 'claim_id': claim['id'], 'final_state': final}


def _step(context: dict, state: dict, *, now: float | None = None,
          explicit_resume: bool = False) -> dict:
    observed_at = time.time() if now is None else now
    if _sha(Path(context['receipt_path']).read_bytes()) != context['receipt_sha256']:
        state.update(phase='needs_identity', reason='Frozen receipt bytes changed')
        return state
    try:
        token, fingerprint = _credential(context)
    except IdentityError as error:
        state.update(phase='needs_identity', reason=str(error))
        return state
    except ValueError:
        state.update(phase='needs_auth', reason='The saved credential requires explicit authentication')
        return state
    if state.get('credential_sha256') != fingerprint:
        state['phase'] = 'needs_identity'
        state['reason'] = 'Saved credential changed; no silent account or credential substitution'
        return state
    network = state.get('network', {})
    original_network = network
    remaining = state['monitor_deadline'] - observed_at
    if network.get('status') in ('needs_auth', 'permanent_error'):
        state['phase'] = network['status']
        return state
    if observed_at < network.get('high_water_at', observed_at):
        state['network'] = resume_backoff.advance(network, {'kind': 'resume'}, now=observed_at,
            wall_deadline=state['monitor_deadline'])
        state['phase'] = 'quiet_paused'
        return state
    if (explicit_resume and state.get('last_explicit_terminal_check', {}).get('retry_after_until', 0) > observed_at):
        state['phase'] = 'quiet_paused'
        return state
    if (explicit_resume and (network.get('next_retry_at') or 0) > observed_at
            and observed_at >= network.get('high_water_at', observed_at)):
        # A human check does not discard a still-active server/backoff wait.
        state['phase'] = 'waiting_network'
        return state
    if network:
        network = resume_backoff.advance(network, {'kind': 'resume'}, now=observed_at,
            wall_deadline=state['monitor_deadline'])
        state['network'] = network
    terminal_check = (explicit_resume
        and (remaining <= 0 or (network.get('status') == 'quiet_paused'
                               and network.get('reason') == 'attempt_budget_exhausted'))
        and network.get('status') not in ('needs_auth', 'permanent_error')
        and network.get('reason') != 'clock_rollback')
    if terminal_check:
        # One foreground reconciliation is separate from the exhausted background
        # budget. Preserve that budget byte-for-byte and never restart a watcher.
        state['network'] = original_network
        state['explicit_terminal_checks'] = state.get('explicit_terminal_checks', 0) + 1
        state['last_explicit_terminal_check'] = {'started_at': observed_at}
    elif (network.get('next_retry_at') or 0) > observed_at:
        state['phase'] = 'waiting_network'
        return state
    elif network.get('status') in ('quiet_paused', 'needs_auth', 'permanent_error'):
        state['phase'] = network['status']
        return state
    if remaining <= 0 and not terminal_check:
        state['phase'] = 'deadline'
        return state
    try:
        observed_context = dict(context, terminal_check_only=True) if terminal_check else context
        result = _observe(observed_context, token,
                          time.monotonic() + (45 if terminal_check else min(45, remaining)))
    except AuthenticationRequired:
        state.update(phase='needs_auth', reason='The existing provider CLI requires explicit authentication')
        return state
    except IdentityError as error:
        state.update(phase='needs_identity', reason=str(error))
        return state
    except ValueError as error:
        # Production RPC errors remain typed through __context__, even with
        # ``raise ... from None``. Never classify serialized exception text.
        failed_at = time.time()
        event = resume_backoff.classify_error(error, http_status=getattr(error, 'http_status', None),
            retry_after=getattr(error, 'retry_after', None), now=failed_at)
        if event['kind'] == 'permanent_error':
            state.update(phase='needs_identity', reason='Read or frozen identity could not be verified',
                         error_kind=event['reason'])
            return state
        if terminal_check:
            state['last_explicit_terminal_check'].update(failed_at=failed_at, error_kind=event['reason'])
            if event['kind'] == 'rate_limited' and event.get('retry_after_seconds') is not None:
                state['last_explicit_terminal_check']['retry_after_until'] = failed_at + event['retry_after_seconds']
            state['phase'] = 'needs_auth' if event['kind'] == 'needs_auth' else 'quiet_paused'
            return state
        state['network'] = resume_backoff.advance(network, event, now=failed_at,
            wall_deadline=state['monitor_deadline'], jitter=random.random())
        state['phase'] = state['network']['status']
        state['baseline_established'] = False
        return state
    except OSError as error:
        failed_at = time.time()
        if terminal_check:
            event = resume_backoff.classify_error(error, now=failed_at)
            state['last_explicit_terminal_check'].update(failed_at=failed_at, error_kind=event['reason'])
            state['phase'] = 'quiet_paused'
            return state
        state['network'] = resume_backoff.advance(network, resume_backoff.classify_error(error, now=failed_at),
            now=failed_at, wall_deadline=state['monitor_deadline'], jitter=random.random())
        state['phase'] = state['network']['status']
        state['baseline_established'] = False
        return state
    logs = result.pop('logs', None)
    if isinstance(logs, str):
        previous = state.get('log_watermark', {}) if state.get('baseline_established') else {}
        watermark, appended = advance_log_watermark(previous, logs)
        state['log_watermark'] = watermark
        state['new_log_characters'] = len(appended)
        log_path = _directory(context) / 'kernel.log'
        log_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = log_path.with_suffix('.new')
        temporary.write_text(logs, encoding='utf-8')
        stage_watch.replace_atomic(temporary, log_path)
        state['log_path'] = str(log_path)
    else:
        state['log_watermark'] = {}
        state['new_log_characters'] = 0
    if not terminal_check:
        state['network'] = resume_backoff.advance(network, {'kind': 'online'}, now=observed_at,
            wall_deadline=state['monitor_deadline'])
    else:
        state['last_explicit_terminal_check'].update(checked_at=time.time(), status=result['status'])
    # A successful read supersedes whatever the last failed step recorded; leaving the old
    # reason behind would tell a later reader the identity is unverified while this step
    # proved it.
    state.pop('reason', None)
    state.pop('error_kind', None)
    state['observation'] = result
    state['baseline_established'] = True
    state['next_observation_at'] = time.time() + 180
    if context['kind'] == 'kaggle_unknown':
        state['phase'] = 'submission_unknown'
    elif result['status'] in TERMINAL:
        state['phase'] = 'needs_cleanup' if result.get('runtime_cleanup_required') else 'archived_terminal'
        try:
            state['pool_reconciliation'] = _release_terminal_claim(context, result)
            if state['pool_reconciliation']['status'] == 'released':
                state['original_claims_unchanged'] = False
        except (OSError, ValueError):
            state['pool_reconciliation'] = {'status': 'needs_reconciliation'}
    elif remaining <= 0:
        state['phase'] = 'deadline'
    elif terminal_check:
        state['phase'] = 'quiet_paused'
    else:
        state['phase'] = 'monitoring'
    return state


def _existing_owner(directory: Path) -> dict | None:
    path = directory / 'owner.json'
    if not path.exists():
        return None
    recorded = _read(path)
    identity = recorded.get('identity') or {}
    current = stage_watch.process_identity(recorded.get('pid'))
    if not current:
        return None
    if current.get('status') != 'live' or not identity.get('start_token'):
        raise ValueError('Recovery owner identity cannot be verified')
    return current if current.get('start_token') == identity['start_token'] else None


def _queue_hold_deadline(context: dict, original: float) -> float:
    """Honour the queue hold kernel_run_hook persisted while the platform held the submission.

    The observer extends its own deadline only while the run is queued and records every
    extension in queue-hold.json next to the receipt. Recovery must not abandon a run the
    platform is still holding merely because the original receipt deadline has passed, so the
    persisted hold wins - bounded by the same allowance the observer itself uses.
    """
    if context.get('kind') != 'kaggle':
        return original
    try:
        hold = _read(Path(context['receipt_path']).with_name('queue-hold.json'))
    except (OSError, ValueError):
        return original
    if not isinstance(hold, dict) or hold.get('ref') != context.get('ref'):
        return original
    try:
        deadline = float(hold['deadline'])
    except (KeyError, TypeError, ValueError):
        return original
    if not math.isfinite(deadline):
        return original
    accepted = (context.get('receipt') or {}).get('acceptedAt')
    if type(accepted) not in (int, float) or not math.isfinite(accepted):
        return original
    return max(original, min(deadline, accepted + 43200))


def resume_run(receipt: str | Path, *, account: str | None = None,
               background: bool = True, monitor_seconds: int | None = None,
               thread_id: str | None = None) -> dict:
    """Explicit bounded reconciliation. Never executes or allocates a cloud job."""
    context = _receipt(receipt, account)
    context['thread_id'] = thread_id or os.environ.get('CODEX_THREAD_ID')
    directory = _directory(context)
    # A changed ref selects a different run lock; retain the receipt-path binding too.
    for previous in directory.parent.glob('*/state.json'):
        saved = _read(previous)
        if (saved.get('receipt_path') == context['receipt_path']
                and saved.get('receipt_sha256') != context['receipt_sha256']):
            raise ValueError('A changed receipt cannot inherit an old recovery state')
    if context.get('phase') == 'needs_identity':
        return {**inspect_run(receipt), 'phase': 'needs_identity', 'resumable': False,
                'reason': context.get('reason', 'The original invocation identity is missing; no new/exec/allocation is permitted.')}
    if directory.exists():
        persisted = directory / 'state.json'
        if persisted.exists() and _read(persisted).get('receipt_sha256') != context['receipt_sha256']:
            raise ValueError('A changed receipt cannot inherit a running recovery owner')
        if _existing_owner(directory):
            return {**inspect_run(receipt, account=account), 'phase': 'already_monitoring'}
    with _lock(directory):
        if _existing_owner(directory):
            return {**inspect_run(receipt, account=account), 'phase': 'already_monitoring'}
        _original_owner_stopped(context)
        path = directory / 'state.json'
        old = _read(path) if path.exists() else {}
        if old and old.get('receipt_sha256') != context['receipt_sha256']:
            raise ValueError('A changed receipt cannot inherit an old recovery state')
        if monitor_seconds is not None and (type(monitor_seconds) is not int or not 1 <= monitor_seconds <= 43200):
            raise ValueError('Explicit monitoring budget must be 1..43200 seconds')
        try:
            token, fingerprint = _credential(context)
        except IdentityError as error:
            state = {**old, 'phase': 'needs_identity', 'receipt_sha256': context['receipt_sha256'],
                     'ref': context['ref'], 'model_calls': 0, 'original_claims_unchanged': True,
                     'reason': str(error)}
            _save(path, state); _pending(context, state)
            return inspect_run(receipt, account=account)
        except ValueError:
            state = {**old, 'schema': 'run-resume/v1', 'phase': 'needs_auth',
                     'receipt_path': context['receipt_path'], 'receipt_sha256': context['receipt_sha256'],
                     'ref': context['ref'], 'original_claims_unchanged': True, 'model_calls': 0}
            _save(path, state); _pending(context, state)
            return inspect_run(receipt, account=account)
        del token
        now = time.time()
        original = context.get('deadline') or now + 45
        original = _queue_hold_deadline(context, original)
        deadline = now + monitor_seconds if monitor_seconds is not None else old.get('monitor_deadline', original)
        if monitor_seconds is not None and old.get('network'):
            # Renew only an explicitly requested monitoring window, never cloud execution,
            # failed-read counters or the next permitted read time.
            old['network'] = dict(old['network'], wall_deadline=deadline)
            if (old['network'].get('status') == 'quiet_paused'
                    and old['network'].get('reason') == 'deadline_expired'):
                old['network']['status'] = 'ready'
        state = {**old, 'schema': 'run-resume/v1', 'receipt_path': context['receipt_path'],
                 'receipt_sha256': context['receipt_sha256'], 'ref': context['ref'],
                 'account': context['account'], 'kind': context['kind'],
                 'thread_id': context['thread_id'],
                 'credential_sha256': old.get('credential_sha256', fingerprint),
                 'monitor_deadline': deadline, 'original_receipt_deadline': context.get('deadline'),
                 'baseline_established': False, 'historical_events_replayed': 0, 'model_calls': 0,
                 'notifications': 'pending-summary-only; existing stage-watch events are never replayed',
                 'project_commands': 0, 'original_claims_unchanged': True}
        state = _step(context, state, explicit_resume=True)
        _save(path, state)
        _pending(context, state)
        if background and state['phase'] in ('monitoring', 'waiting_network') and deadline > now:
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
            with (directory / 'observer.log').open('ab') as stream:
                child = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '_watch',
                    '--receipt', context['receipt_path'], '--expected-sha256', context['receipt_sha256'],
                    '--account', context['account'], '--thread-id', context['thread_id'] or ''], stdin=subprocess.DEVNULL, stdout=stream,
                    stderr=subprocess.STDOUT, **options)
            _save(directory / 'owner.json', {'pid': child.pid, 'identity': stage_watch.process_identity(child.pid)})
        return inspect_run(receipt, account=account)


def watch(receipt: str, expected_sha256: str, account: str, thread_id: str | None = None) -> None:
    context = _receipt(receipt, account)
    context['thread_id'] = thread_id or os.environ.get('CODEX_THREAD_ID')
    if context['receipt_sha256'] != expected_sha256:
        raise ValueError('Worker receipt differs from its explicit recovery request')
    directory = _directory(context)
    # The parent holds the same OS lock while persisting the child's identity.
    end = time.monotonic() + 5
    while True:
        try:
            with _lock(directory):
                state = _read(directory / 'state.json')
                import public_skill_sources
                public_skill_sources.workflow_event('task-resume')
                while True:
                    now = time.time()
                    if now < state.get('network', {}).get('high_water_at', now):
                        state = _step(context, state, now=now)
                        _save(directory / 'state.json', state); _pending(context, state)
                        return
                    due = ((state.get('network', {}).get('next_retry_at') or now)
                           if state.get('phase') == 'waiting_network'
                           else state.get('next_observation_at', now))
                    if due > now:
                        time.sleep(min(5, due - now))
                        if time.time() >= state['monitor_deadline']:
                            state['phase'] = 'deadline'
                            _save(directory / 'state.json', state); _pending(context, state)
                            return
                        continue
                    state = _step(context, state)
                    _save(directory / 'state.json', state); _pending(context, state)
                    if state['phase'] not in ('monitoring', 'waiting_network'):
                        return
                    time.sleep(min(5 if state['phase'] == 'waiting_network' else 180,
                                   max(.05, state['monitor_deadline'] - time.time())))
                return
        except RuntimeError:
            if time.monotonic() >= end:
                raise
            time.sleep(.05)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('list', 'inspect', 'resume', '_watch', '_logs'))
    parser.add_argument('--receipt')
    parser.add_argument('--competition')
    parser.add_argument('--include-unknown', action='store_true')
    parser.add_argument('--account')
    parser.add_argument('--thread-id')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--monitor-seconds', type=int)
    parser.add_argument('--expected-sha256')
    parser.add_argument('--expected-credential-sha256')
    parser.add_argument('--result-file', type=Path)
    args = parser.parse_args(argv)
    if args.action != 'list' and not args.receipt:
        parser.error('--receipt is required for this action')
    try:
        if args.action == 'list':
            print(json.dumps(list_runs(competition=args.competition, include_unknown=args.include_unknown),
                             ensure_ascii=True, indent=2))
            return 0
        if args.action == '_logs':
            context = _receipt(args.receipt, args.account)
            if context['kind'] != 'kaggle' or context['receipt_sha256'] != args.expected_sha256:
                raise ValueError('Log request differs from the registered exact receipt')
            _log_child(context, args.result_file, args.expected_credential_sha256)
            return 0
        if args.action == '_watch':
            watch(args.receipt, args.expected_sha256, args.account, args.thread_id)
            return 0
        value = inspect_run(args.receipt, account=args.account) if args.action == 'inspect' else resume_run(
            args.receipt, account=args.account, background=not args.once, monitor_seconds=args.monitor_seconds,
            thread_id=args.thread_id)
        print(json.dumps(value, ensure_ascii=True, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({'phase': 'refused', 'error_type': type(error).__name__,
                          'model_calls': 0, 'project_commands': 0}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
