"""Process-shared task admission metadata; never talks to a cloud or stores credentials.

Capacity is two CPU tasks and two total tasks per (provider, stable account ID).
Unknown submissions keep their slot indefinitely. Registering an already existing
external task records reality even when over capacity; it never grants a launch.

Use canonical lowercase Kaggle usernames or Colab saved profile IDs, consistently
resolved by the caller. An alias is not an account ID. Callers holding a provider
account lock must acquire that lock before entering this module, never after.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Iterator
import uuid


CPU_LIMIT = 2
TOTAL_LIMIT = 2
ACTIVE_STATES = frozenset({'reserved', 'submitting', 'queued', 'running', 'stopping', 'unknown'})
FINAL_STATES = frozenset({'completed', 'failed', 'cancelled', 'not_submitted'})
_THREAD_LOCK = threading.RLock()
_SENSITIVE = re.compile(r'(?i)(?:\b(?:access[_ ]?token|refresh[_ ]?token|authorization|password|private[_ ]?key)\s*[:=]|\bya29\.|\beyJ[\w-]+\.[\w-]+\.|-----BEGIN)')
_TRANSITIONS = {
    'reserved': ACTIVE_STATES,
    'submitting': frozenset({'submitting', 'queued', 'running', 'stopping', 'unknown'}),
    'queued': frozenset({'queued', 'running', 'stopping', 'unknown'}),
    'running': frozenset({'running', 'stopping', 'unknown'}),
    'stopping': frozenset({'stopping', 'unknown'}),
    'unknown': frozenset({'unknown', 'queued', 'running', 'stopping'}),
}


class ResourcePoolError(ValueError):
    """A safe metadata refusal; no cloud action has been performed."""


class PoolBusyError(ResourcePoolError):
    pass


class CapacityError(ResourcePoolError):
    pass


class ConflictError(ResourcePoolError):
    pass


class OwnershipError(ResourcePoolError):
    pass


def home_dir() -> Path:
    configured = os.environ.get('KAGGLE_AGENT_HOME', '').strip()
    return (Path(configured).expanduser() if configured else Path.home() / '.kaggle-agent') / 'resource-pool'


def store_path() -> Path:
    return home_dir() / 'claims.json'


def _text(value: object, label: str, *, maximum: int = 256, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ResourcePoolError(label + ' must be text')
    value = value.strip()
    if (not value and not empty) or len(value) > maximum or any(ord(char) < 32 for char in value):
        raise ResourcePoolError(label + ' is empty, too long or contains control characters')
    if '://' in value or '?' in value or _SENSITIVE.search(value):
        raise ResourcePoolError(label + ' must be nonsecret metadata, not a URL or credential')
    return value


def _identity(provider: str, account_id: str) -> tuple[str, str]:
    provider = _text(provider, 'provider').lower()
    if provider not in ('kaggle', 'colab'):
        raise ResourcePoolError('provider must be kaggle or colab')
    account_id = _text(account_id, 'stable account ID', maximum=128)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._@:+-]{0,127}', account_id):
        raise ResourcePoolError('stable account ID is not canonical metadata')
    if provider == 'colab' and not re.fullmatch(r'[0-9a-f]{32}', account_id):
        raise ResourcePoolError('Colab account ID must be the saved32hex profile ID, resolved before admission')
    if provider == 'kaggle' and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', account_id):
        raise ResourcePoolError('Kaggle account ID must be a canonical username, not an email or friendly alias')
    # Kaggle handles are case insensitive; Colab IDs are opaque, not aliases.
    return provider, account_id.lower() if provider == 'kaggle' else account_id


def _accelerator(value: str) -> str:
    value = _text(value, 'accelerator').lower()
    if value == 'none':
        value = 'cpu'
    if value not in ('cpu', 'gpu', 'tpu'):
        raise ResourcePoolError('accelerator must be cpu/none, gpu or tpu; no implicit hardware substitution')
    return value


def _read() -> dict:
    path = store_path()
    if not path.exists():
        return {'schema': 1, 'revision': 0, 'claims': {}}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise ResourcePoolError('Resource registry is unreadable; no overwrite or automatic repair attempted') from error
    if (type(data.get('schema')) is not int or data['schema'] != 1
            or type(data.get('revision')) is not int or data['revision'] < 0 or not isinstance(data.get('claims'), dict)):
        raise ResourcePoolError('Unsupported resource registry schema')
    required = {'id', 'provider', 'account_id', 'notebook_ref', 'run_id', 'run_ref', 'accelerator',
                'thread_id', 'state', 'external', 'created_at', 'updated_at', 'history'}
    event_keys = {'action', 'at', 'thread_id', 'from', 'to', 'evidence', 'confirm_external'}
    for claim_id, claim in data['claims'].items():
        if (not isinstance(claim, dict) or claim.get('id') != claim_id
                or not required.issubset(claim) or set(claim) - required - {'released_at'}
                or not re.fullmatch(r'[0-9a-f]{32}', str(claim_id))
                or claim.get('state') not in ACTIVE_STATES | FINAL_STATES
                or claim.get('provider') not in ('kaggle', 'colab')
                or claim.get('accelerator') not in ('cpu', 'gpu', 'tpu')
                or type(claim.get('external')) is not bool or not isinstance(claim.get('history'), list)):
            raise ResourcePoolError('Invalid resource claim; no overwrite attempted')
        if _identity(claim['provider'], claim['account_id']) != (claim['provider'], claim['account_id']):
            raise ResourcePoolError('Resource account identity is not canonical')
        for key in ('notebook_ref', 'run_id', 'thread_id', 'run_ref'):
            _text(claim[key], key, empty=key == 'run_ref')
        for event in claim['history']:
            if (not isinstance(event, dict) or set(event) - event_keys
                    or event.get('action') not in ('admit', 'register_external', 'update', 'release')):
                raise ResourcePoolError('Invalid resource history; no overwrite attempted')
            _text(event.get('thread_id'), 'history chat/session ID')
            if event.get('evidence') is not None:
                _evidence(event['evidence'])
    return data


@contextmanager
def _locked(*, write: bool, timeout: float = 5) -> Iterator[dict]:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 30:
        raise ResourcePoolError('lock timeout must be finite, positive and at most30seconds')
    deadline = time.monotonic() + timeout
    if not _THREAD_LOCK.acquire(timeout=timeout):
        raise PoolBusyError('Resource registry thread lock timed out; inspect before retrying')
    token = uuid.uuid4().hex
    owned = False
    lock = home_dir() / 'claims.lock'
    saw_exists = False
    try:
        root = home_dir()
        root.mkdir(parents=True, exist_ok=True)
        while True:
            created = False
            try:
                descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                created = True
                owned = True
                with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                    json.dump({'pid': os.getpid(), 'nonce': token}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                break
            except FileExistsError:
                saw_exists = True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PoolBusyError('Resource registry file lock timed out; stale locks require explicit inspection')
                time.sleep(min(.025, remaining))
            except PermissionError:
                if created:
                    raise
                # Windows reports an exclusive create against a lock file the previous holder has
                # only just removed as access denied rather than "already exists", so retry it
                # like any other contention; at the deadline a registry never seen as contended
                # surfaces the permission failure itself instead of a busy error.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if saw_exists:
                        raise PoolBusyError('Resource registry file lock timed out; stale locks require explicit inspection')
                    raise
                time.sleep(min(.025, remaining))
        data = _read()
        yield data
        if write:
            data['revision'] += 1
            descriptor, temporary = tempfile.mkstemp(prefix='.claims-', dir=root)
            try:
                with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
                    json.dump(data, stream, indent=2)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, store_path())
            finally:
                Path(temporary).unlink(missing_ok=True)
    finally:
        try:
            if owned and json.loads(lock.read_text(encoding='utf-8')).get('nonce') == token:
                lock.unlink()
        finally:
            _THREAD_LOCK.release()


def _usage(data: dict, provider: str, account_id: str) -> dict:
    active = [claim for claim in data['claims'].values() if claim['provider'] == provider
              and claim['account_id'] == account_id and claim['state'] in ACTIVE_STATES]
    cpu = sum(claim['accelerator'] == 'cpu' for claim in active)
    return {'provider': provider, 'account_id': account_id, 'cpu': cpu,
            'gpu': sum(claim['accelerator'] == 'gpu' for claim in active),
            'tpu': sum(claim['accelerator'] == 'tpu' for claim in active), 'accelerated': len(active) - cpu,
            'total': len(active), 'cpu_limit': CPU_LIMIT, 'total_limit': TOTAL_LIMIT,
            'available_cpu_slots': max(0, min(CPU_LIMIT - cpu, TOTAL_LIMIT - len(active))),
            'over_capacity': cpu > CPU_LIMIT or len(active) > TOTAL_LIMIT,
            'active_claim_ids': [claim['id'] for claim in active]}


def _new(*, provider: str, account_id: str, notebook_ref: str, run_id: str, accelerator: str,
         thread_id: str, run_ref: str = '', state: str = 'reserved', external: bool,
         lock_timeout: float = 5) -> dict:
    provider, account_id = _identity(provider, account_id)
    notebook_ref = _text(notebook_ref, 'canonical notebook/session ref')
    run_id = _text(run_id, 'unique run ID', maximum=192)
    run_ref = _text(run_ref, 'provider run ref', empty=True)
    thread_id = _text(thread_id, 'owning chat/session ID', maximum=128)
    accelerator = _accelerator(accelerator)
    if state not in ACTIVE_STATES or (not external and state != 'reserved'):
        raise ResourcePoolError('Admission starts reserved; external registration requires an explicit active state')
    with _locked(write=True, timeout=lock_timeout) as data:
        for claim in data['claims'].values():
            if (claim['provider'], claim['account_id']) != (provider, account_id):
                continue
            if claim['run_id'] == run_id:
                raise ConflictError('Run ID already has a persistent claim; inspect it, never replay admission')
            if claim['state'] in ACTIVE_STATES and claim['notebook_ref'] == notebook_ref:
                if not (external and run_ref and claim.get('run_ref') and claim['run_ref'] != run_ref):
                    raise ConflictError('Notebook/session already has an active or ambiguous claim; inspect/update it')
        usage = _usage(data, provider, account_id)
        if not external and (usage['total'] >= TOTAL_LIMIT or (accelerator == 'cpu' and usage['cpu'] >= CPU_LIMIT)):
            blockers = ', '.join(f"{claim_id}:{data['claims'][claim_id]['state']}"
                                 for claim_id in usage['active_claim_ids'])
            raise CapacityError(f"Resource capacity is occupied: cpu={usage['cpu']}/{CPU_LIMIT}, "
                                f"total={usage['total']}/{TOTAL_LIMIT}; active claims: {blockers}")
        now = time.time()
        claim = {'id': uuid.uuid4().hex, 'provider': provider, 'account_id': account_id,
                 'notebook_ref': notebook_ref, 'run_id': run_id, 'run_ref': run_ref,
                 'accelerator': accelerator, 'thread_id': thread_id, 'state': state, 'external': external,
                 'created_at': now, 'updated_at': now,
                 'history': [{'action': 'register_external' if external else 'admit', 'at': now,
                              'thread_id': thread_id, 'to': state}]}
        data['claims'][claim['id']] = claim
        return {'status': 'registered_external' if external else 'admitted', 'claim': copy.deepcopy(claim),
                'usage': _usage(data, provider, account_id), 'revision': data['revision'] + 1,
                'remote_action_performed': False}


def admit(*, provider: str, account_id: str, notebook_ref: str, run_id: str, accelerator: str,
          thread_id: str, run_ref: str = '', lock_timeout: float = 5) -> dict:
    return _new(provider=provider, account_id=account_id, notebook_ref=notebook_ref, run_id=run_id,
                accelerator=accelerator, thread_id=thread_id, run_ref=run_ref,
                state='reserved', external=False, lock_timeout=lock_timeout)


def admit_recovery(*, previous_claim_id: str, thread_id: str, consumption_path: str,
                   evidence_sha256: str, run_id: str, lock_timeout: float = 5) -> dict:
    """Admit one linked CPU continuation; the earlier ambiguous slot stays occupied.

    This is deliberately absent from the public generic adapter. A consumed,
    reviewed permit must already exist, and it never relaxes ordinary admission.
    """
    path = Path(consumption_path)
    consumed = json.loads(path.read_text(encoding='utf-8'))
    evidence_path = Path(consumed['evidencePath'])
    evidence_raw = evidence_path.read_bytes()
    evidence = json.loads(evidence_raw)
    plan = evidence.get('plan', {})
    now = time.time()
    if (consumed.get('schema') != 'reviewed-cpu-network-recovery-evidence/v1'
            or evidence.get('schema') != consumed['schema']
            or consumed.get('evidenceSha256') != evidence_sha256
            or hashlib.sha256(evidence_raw).hexdigest() != evidence_sha256
            or consumed.get('oldClaimId') != previous_claim_id or evidence.get('oldClaimId') != previous_claim_id
            or plan.get('threadId') != thread_id or consumed.get('attemptBudget') != 1
            or consumed.get('originalUnknownClaimRetained') is not True
            or type(consumed.get('expiresAt')) not in (int, float)
            or type(consumed.get('consumedAt')) not in (int, float)
            or not consumed['consumedAt'] <= now < consumed['expiresAt']
            or consumed['expiresAt'] - consumed['consumedAt'] > 600
            or plan.get('mode') not in ('correctness_validation', 'runtime_preparation')
            or plan.get('formalBenchmark') is not False
            or plan.get('review', {}).get('approved') is not True
            or plan.get('review', {}).get('acknowledgeUnknownSubmission') is not True):
        raise ResourcePoolError('Recovery admission requires its exact consumed, reviewed, unexpired permit')
    run_id = _text(run_id, 'unique recovery run ID', maximum=192)
    marker = 'network-recovery:' + previous_claim_id + ':'
    observation = _evidence({'confirmed': True, 'source': 'owner',
        'reference': marker + str(path), 'sha256': evidence_sha256, 'observed_state': 'reserved'})
    with _locked(write=True, timeout=lock_timeout) as data:
        old = _owned(data, previous_claim_id, thread_id, False, None)
        if (old['provider'] != 'kaggle' or old['state'] != 'unknown' or old['external']
                or old['accelerator'] != 'cpu' or old['run_ref']
                or old['notebook_ref'] != plan.get('ref', '').lower()):
            raise ConflictError('Linked recovery requires the same internal ambiguous CPU claim')
        for claim in data['claims'].values():
            if any(str(event.get('evidence', {}).get('reference', '')).startswith(marker)
                   for event in claim['history'] if isinstance(event.get('evidence'), dict)):
                raise ConflictError('This ambiguous claim already has its one recovery admission')
            if (claim['provider'], claim['account_id']) != (old['provider'], old['account_id']):
                continue
            if claim['run_id'] == run_id:
                raise ConflictError('Recovery run ID already has a persistent claim')
            if (claim['id'] != old['id'] and claim['state'] in ACTIVE_STATES
                    and claim['notebook_ref'] == old['notebook_ref']):
                raise ConflictError('Another active same-ref claim blocks the reviewed continuation')
        usage = _usage(data, old['provider'], old['account_id'])
        if usage['total'] >= TOTAL_LIMIT or usage['cpu'] >= CPU_LIMIT:
            raise CapacityError('Recovery must count the old unknown claim within the two-task limit')
        claim = {'id': uuid.uuid4().hex, 'provider': old['provider'], 'account_id': old['account_id'],
                 'notebook_ref': old['notebook_ref'], 'run_id': run_id, 'run_ref': '',
                 'accelerator': 'cpu', 'thread_id': thread_id, 'state': 'reserved', 'external': False,
                 'created_at': now, 'updated_at': now,
                 'history': [{'action': 'admit', 'at': now, 'thread_id': thread_id,
                              'to': 'reserved', 'evidence': observation}]}
        data['claims'][claim['id']] = claim
        return {'status': 'admitted_recovery', 'claim': copy.deepcopy(claim),
                'previous_claim_retained': old['id'], 'usage': _usage(data, old['provider'], old['account_id']),
                'revision': data['revision'] + 1, 'remote_action_performed': False}


def reconcile_not_sent(claim_id: str, thread_id: str, proof: dict, *, lock_timeout: float = 5) -> dict:
    """Retain a tombstone after an exact child witness proves Save was not entered."""
    import push_transport
    if (not isinstance(proof, dict) or not isinstance(proof.get('expected'), dict)
            or proof['expected'].get('claim_id') != claim_id
            or not push_transport.recorded_witness_is_not_sent(proof)):
        raise ResourcePoolError('Exact claim-bound verified pre-Save witness is required')
    evidence = _evidence({'confirmed': True, 'source': 'owner', 'reference': proof['witness_path'],
        'sha256': proof['witness_sha256'], 'observed_state': 'not_submitted', 'remote_request_issued': False},
        final_state='not_submitted')
    with _locked(write=True, timeout=lock_timeout) as data:
        claim = _owned(data, claim_id, thread_id, False, None)
        if claim['external'] or claim['state'] not in ('submitting', 'unknown') or claim['run_ref']:
            raise ConflictError('Only an unbound internal submission can reconcile a pre-Save witness')
        if not push_transport.recorded_witness_is_not_sent(proof):
            raise ResourcePoolError('Pre-Save witness changed before reconciliation')
        previous = claim['state']
        now = time.time()
        claim.update(state='not_submitted', updated_at=now, released_at=now)
        claim['history'].append({'action': 'release', 'at': now, 'thread_id': thread_id,
            'from': previous, 'to': 'not_submitted', 'evidence': evidence, 'confirm_external': False})
        return {'status': 'reconciled_not_sent', 'claim': copy.deepcopy(claim),
                'usage': _usage(data, claim['provider'], claim['account_id']),
                'revision': data['revision'] + 1, 'claim_deleted': False, 'remote_task_stopped': False}


def register_external(*, provider: str, account_id: str, notebook_ref: str, run_id: str,
                      accelerator: str, thread_id: str, run_ref: str = '', state: str = 'unknown',
                      lock_timeout: float = 5) -> dict:
    """Record an observed existing task, including overbooking; never grants launch permission."""
    return _new(provider=provider, account_id=account_id, notebook_ref=notebook_ref, run_id=run_id,
                accelerator=accelerator, thread_id=thread_id, run_ref=run_ref,
                state=state, external=True, lock_timeout=lock_timeout)


def _evidence(value: dict | None, *, final_state: str | None = None) -> dict:
    if not isinstance(value, dict) or value.get('confirmed') is not True:
        raise ResourcePoolError('Explicit confirmed observation evidence is required')
    allowed = {'confirmed', 'source', 'reference', 'observed_state', 'remote_request_issued', 'sha256'}
    if set(value) - allowed or value.get('source') not in ('provider', 'manual', 'owner'):
        raise ResourcePoolError('Evidence accepts only nonsecret provider/manual/owner observation metadata')
    result = {'confirmed': True, 'source': value['source'],
              'reference': _text(value.get('reference'), 'observation receipt/reference', maximum=512)}
    if final_state is not None:
        if value.get('observed_state') != final_state:
            raise ResourcePoolError('Observed terminal state must match the requested final state')
        result['observed_state'] = final_state
    elif value.get('observed_state') is not None:
        result['observed_state'] = _text(value['observed_state'], 'observed state', maximum=32)
    if 'remote_request_issued' in value:
        if type(value['remote_request_issued']) is not bool:
            raise ResourcePoolError('remote_request_issued must be boolean')
        result['remote_request_issued'] = value['remote_request_issued']
    if value.get('sha256') is not None:
        if not re.fullmatch(r'[0-9a-f]{64}', str(value['sha256'])):
            raise ResourcePoolError('Evidence SHA256 must be a lowercase64hex digest')
        result['sha256'] = value['sha256']
    return result


def _owned(data: dict, claim_id: str, thread_id: str, manual_override: bool, evidence: dict | None) -> dict:
    claim = data['claims'].get(_text(claim_id, 'claim ID'))
    if claim is None:
        raise ResourcePoolError('Unknown persistent claim ID')
    thread_id = _text(thread_id, 'acting chat/session ID', maximum=128)
    if thread_id != claim['thread_id']:
        if manual_override is not True or _evidence(evidence).get('source') != 'manual':
            raise OwnershipError('A different chat owns this claim; explicit manual override evidence is required')
    return claim


def update(claim_id: str, state: str, thread_id: str, *, run_ref: str | None = None,
           evidence: dict | None = None, manual_override: bool = False, lock_timeout: float = 5) -> dict:
    if state not in ACTIVE_STATES:
        raise ResourcePoolError('update accepts only active states; terminal release requires explicit evidence')
    observation = _evidence(evidence) if evidence is not None else None
    with _locked(write=True, timeout=lock_timeout) as data:
        claim = _owned(data, claim_id, thread_id, manual_override, observation)
        previous = claim['state']
        if previous not in ACTIVE_STATES or state not in _TRANSITIONS[previous]:
            raise ConflictError('Invalid state transition; ambiguous/terminal submissions cannot be replayed')
        if run_ref is not None:
            run_ref = _text(run_ref, 'provider run ref')
            if claim['run_ref'] and claim['run_ref'] != run_ref:
                raise ConflictError('Provider run identity is immutable once bound')
            claim['run_ref'] = run_ref
        claim.update(state=state, updated_at=time.time())
        claim['history'].append({'action': 'update', 'at': claim['updated_at'], 'thread_id': thread_id,
                                 'from': previous, 'to': state, 'evidence': observation})
        return {'status': 'updated', 'claim': copy.deepcopy(claim),
                'usage': _usage(data, claim['provider'], claim['account_id']), 'revision': data['revision'] + 1}


def release(claim_id: str, final_state: str, thread_id: str, *, evidence: dict,
            confirm_external: bool = False, manual_override: bool = False, lock_timeout: float = 5) -> dict:
    """Explicitly record a verified terminal observation; retain the entire claim/history."""
    if final_state not in FINAL_STATES:
        raise ResourcePoolError('Release requires completed/failed/cancelled/not_submitted, never an unknown state')
    observation = _evidence(evidence, final_state=final_state)
    with _locked(write=True, timeout=lock_timeout) as data:
        claim = _owned(data, claim_id, thread_id, manual_override, observation)
        previous = claim['state']
        if previous not in ACTIVE_STATES:
            raise ConflictError('Claim is already terminal; no implicit reuse or deletion')
        if claim['external'] and confirm_external is not True:
            raise OwnershipError('External claims require explicit confirm_external; they are never automatically removed')
        if final_state == 'not_submitted':
            if (claim['external'] or previous != 'reserved' or observation['source'] != 'owner'
                    or observation.get('remote_request_issued') is not False):
                raise ConflictError('Only an untouched internal reservation with proof of no remote request may abort admission')
        elif observation['source'] not in ('provider', 'manual'):
            raise ResourcePoolError('A local process exit is not proof of a terminal cloud task')
        claim.update(state=final_state, updated_at=time.time(), released_at=time.time())
        claim['history'].append({'action': 'release', 'at': claim['updated_at'], 'thread_id': thread_id,
                                 'from': previous, 'to': final_state, 'evidence': observation,
                                 'confirm_external': bool(confirm_external)})
        return {'status': 'released', 'claim': copy.deepcopy(claim),
                'usage': _usage(data, claim['provider'], claim['account_id']), 'revision': data['revision'] + 1,
                'claim_deleted': False, 'remote_task_stopped': False}


def status(*, provider: str = '', account_id: str = '', active_only: bool = False, lock_timeout: float = 5) -> dict:
    if bool(provider) != bool(account_id):
        raise ResourcePoolError('Filter requires both provider and stable account ID')
    selected = _identity(provider, account_id) if provider else None
    with _locked(write=False, timeout=lock_timeout) as data:
        claims = [claim for claim in data['claims'].values()
                  if (selected is None or (claim['provider'], claim['account_id']) == selected)
                  and (not active_only or claim['state'] in ACTIVE_STATES)]
        keys = sorted({(claim['provider'], claim['account_id']) for claim in claims} | ({selected} if selected else set()))
        return {'schema': 1, 'revision': data['revision'], 'claims': copy.deepcopy(claims),
                'usage': [_usage(data, *key) for key in keys], 'automatic_expiry': False,
                'cpu_limit': CPU_LIMIT, 'total_limit': TOTAL_LIMIT}


def handle(args: dict) -> dict:
    """Thin generic-tool adapter. Provider adapters must resolve aliases before calling."""
    arguments = dict(args)
    action = arguments.pop('action', 'list')
    functions = {'admit': admit, 'register': register_external, 'update': update, 'release': release,
                 'list': status, 'status': status}
    if action not in functions:
        raise ResourcePoolError('Unknown resource-pool action')
    return functions[action](**arguments)


manage = handle
