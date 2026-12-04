"""Real temporary metadata files/process races; no provider, credential or network access."""
from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
import sys
import threading
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import resource_pool as pool


@pytest.fixture(autouse=True)
def isolated_pool(tmp_path, monkeypatch):
    monkeypatch.setenv('KAGGLE_AGENT_HOME', str(tmp_path))


def reserve(number, **changes):
    values = dict(provider='kaggle', account_id='demo_researcher', notebook_ref=f'demo_researcher/notebook-{number}',
                  run_id=f'run-{number}', accelerator='cpu', thread_id=f'chat-{number}')
    values.update(changes)
    return pool.admit(**values)


def observation(state, source='provider', **changes):
    result = {'confirmed': True, 'source': source, 'reference': 'metadata/provider-status.json',
              'observed_state': state}
    result.update(changes)
    return result


def test_two_cpu_tasks_admit_and_third_refuses_across_chats():
    first, second = reserve(1), reserve(2)
    assert first['usage']['total'] == 1
    assert second['usage']['cpu'] == second['usage']['total'] == 2
    with pytest.raises(pool.CapacityError) as failure:
        reserve(3)
    assert first['claim']['id'] + ':reserved' in str(failure.value)
    assert second['claim']['id'] + ':reserved' in str(failure.value)
    view = pool.status(provider='kaggle', account_id='DEMO_RESEARCHER', active_only=True)
    assert len(view['claims']) == 2 and view['usage'][0]['available_cpu_slots'] == 0


def test_manual_gpu_from_another_chat_consumes_total_capacity():
    external = pool.register_external(provider='kaggle', account_id='demo_researcher',
        notebook_ref='demo_researcher/manual-gpu', run_id='manual-gpu-001', run_ref='v7',
        accelerator='gpu', thread_id='other-chat', state='running')
    assert external['status'] == 'registered_external'
    assert reserve(1)['usage']['total'] == 2
    with pytest.raises(pool.CapacityError):
        reserve(2)


def test_external_observation_can_truthfully_record_overbooking_without_authorizing_more():
    reserve(1)
    reserve(2)
    value = pool.register_external(provider='kaggle', account_id='demo_researcher',
        notebook_ref='demo_researcher/already-existing', run_id='external-3', accelerator='gpu',
        thread_id='external-chat', state='unknown')
    assert value['usage']['over_capacity'] and value['usage']['total'] == 3
    assert value['remote_action_performed'] is False
    with pytest.raises(pool.CapacityError):
        reserve(4)


def test_unknown_never_expires_and_cannot_be_reset_for_resubmission(monkeypatch):
    claim = reserve(1)['claim']
    pool.update(claim['id'], 'submitting', 'chat-1')
    pool.update(claim['id'], 'unknown', 'chat-1')
    monkeypatch.setattr(pool.time, 'time', lambda: claim['created_at'] + 86400 * 365)
    assert pool.status(active_only=True)['claims'][0]['state'] == 'unknown'
    reserve(2)
    with pytest.raises(pool.CapacityError):
        reserve(3)
    with pytest.raises(pool.ConflictError):
        pool.update(claim['id'], 'submitting', 'chat-1')
    with pytest.raises(pool.ConflictError):
        pool.release(claim['id'], 'not_submitted', 'chat-1',
                     evidence=observation('not_submitted', 'owner', remote_request_issued=False))


def test_terminal_provider_observation_frees_slot_but_retains_history_and_tombstone():
    claim = reserve(1)['claim']
    pool.update(claim['id'], 'running', 'chat-1', run_ref='v46')
    result = pool.release(claim['id'], 'completed', 'chat-1', evidence=observation('completed'))
    assert result['usage']['total'] == 0 and result['claim_deleted'] is False
    saved = pool.status()['claims'][0]
    assert saved['state'] == 'completed' and saved['history'][-1]['evidence']['source'] == 'provider'
    with pytest.raises(pool.ConflictError):
        reserve(1)
    assert reserve(2, notebook_ref=claim['notebook_ref'])['usage']['total'] == 1


def test_reserved_abort_requires_explicit_proof_no_remote_request_was_issued():
    claim = reserve(1)['claim']
    with pytest.raises(pool.ResourcePoolError):
        pool.release(claim['id'], 'not_submitted', 'chat-1', evidence={'confirmed': True})
    result = pool.release(claim['id'], 'not_submitted', 'chat-1',
        evidence=observation('not_submitted', 'owner', remote_request_issued=False))
    assert result['claim']['state'] == 'not_submitted' and result['usage']['total'] == 0


def test_local_exit_and_unconfirmed_observation_never_release_cloud_slot():
    claim = reserve(1)['claim']
    pool.update(claim['id'], 'unknown', 'chat-1')
    with pytest.raises(pool.ResourcePoolError):
        pool.release(claim['id'], 'failed', 'chat-1', evidence=observation('failed', 'owner'))
    with pytest.raises(pool.ResourcePoolError):
        pool.release(claim['id'], 'completed', 'chat-1', evidence=observation('completed', confirmed=False))
    assert pool.status(active_only=True)['usage'][0]['total'] == 1


def test_external_release_is_explicit_and_never_deletes_external_task():
    claim = pool.register_external(provider='kaggle', account_id='demo_researcher',
        notebook_ref='demo_researcher/manual', run_id='external', accelerator='gpu', thread_id='other-chat')['claim']
    with pytest.raises(pool.OwnershipError):
        pool.release(claim['id'], 'completed', 'other-chat', evidence=observation('completed'))
    result = pool.release(claim['id'], 'completed', 'other-chat', evidence=observation('completed'), confirm_external=True)
    assert result['claim_deleted'] is False and result['remote_task_stopped'] is False
    assert pool.status()['claims'][0]['external'] is True


def test_foreign_chat_cannot_update_or_release_without_explicit_manual_override():
    claim = reserve(1)['claim']
    with pytest.raises(pool.OwnershipError):
        pool.update(claim['id'], 'running', 'other-chat')
    with pytest.raises(pool.OwnershipError):
        pool.release(claim['id'], 'completed', 'other-chat', evidence=observation('completed'))
    result = pool.release(claim['id'], 'cancelled', 'other-chat',
        evidence=observation('cancelled', 'manual'), manual_override=True)
    assert result['claim']['history'][-1]['thread_id'] == 'other-chat'


def test_duplicate_run_or_occupied_ref_cannot_silently_reuse_admission():
    claim = reserve(1)['claim']
    with pytest.raises(pool.ConflictError):
        reserve(1)
    with pytest.raises(pool.ConflictError):
        reserve(2, notebook_ref=claim['notebook_ref'])
    pool.update(claim['id'], 'running', 'chat-1', run_ref='v46')
    with pytest.raises(pool.ConflictError):
        pool.update(claim['id'], 'running', 'chat-1', run_ref='v47')
    assert pool.status()['claims'][0]['run_ref'] == 'v46'


def test_provider_and_stable_account_isolation_survives_alias_changes():
    reserve(1)
    reserve(2)
    assert reserve(3, account_id='anothercanonicaluser')['usage']['total'] == 1
    profile_id = 'a' * 32
    assert reserve(4, provider='colab', account_id=profile_id, notebook_ref='ka-session')['usage']['total'] == 1
    with pytest.raises(pool.ResourcePoolError):
        reserve(5, provider='colab', account_id='friendly-alias')


def test_existing_tpu_support_counts_the_real_category_against_total_limit():
    first = reserve(1, accelerator='tpu')
    assert first['claim']['accelerator'] == 'tpu'
    assert first['usage']['tpu'] == 1 and first['usage']['gpu'] == 0
    reserve(2)
    with pytest.raises(pool.CapacityError):
        reserve(3)


def test_corrupt_registry_is_preserved_without_automatic_repair():
    path = pool.store_path()
    path.parent.mkdir(parents=True)
    bad = b'{"schema":1,"claims":'
    path.write_bytes(bad)
    with pytest.raises(pool.ResourcePoolError):
        pool.status()
    assert path.read_bytes() == bad


def test_unknown_fields_are_not_returned_or_silently_rewritten():
    reserve(1)
    path = pool.store_path()
    value = json.loads(path.read_text(encoding='utf-8'))
    next(iter(value['claims'].values()))['access_token'] = 'not-a-real-secret'
    bad = json.dumps(value).encode()
    path.write_bytes(bad)
    with pytest.raises(pool.ResourcePoolError):
        pool.status()
    assert path.read_bytes() == bad


def test_stale_file_lock_times_out_without_stealing_it():
    lock = pool.home_dir() / 'claims.lock'
    lock.parent.mkdir(parents=True)
    body = '{"pid":999999,"nonce":"other-owner"}'
    lock.write_text(body, encoding='utf-8')
    before = time.monotonic()
    with pytest.raises(pool.PoolBusyError):
        pool.status(lock_timeout=.08)
    assert time.monotonic() - before < 1
    assert lock.read_text(encoding='utf-8') == body


def test_thread_lock_is_bounded_too():
    entered, leave = threading.Event(), threading.Event()

    def hold():
        with pool._locked(write=False):
            entered.set()
            leave.wait(2)

    holder = threading.Thread(target=hold)
    holder.start()
    assert entered.wait(1)
    try:
        with pytest.raises(pool.PoolBusyError):
            pool.status(lock_timeout=.06)
    finally:
        leave.set()
        holder.join(timeout=2)
    assert not holder.is_alive()


def _race_worker(home, number, start, outcomes):
    import os
    os.environ['KAGGLE_AGENT_HOME'] = home
    start.wait(5)
    try:
        reserve(number)
        outcomes.put('admitted')
    except pool.CapacityError:
        outcomes.put('capacity')
    except Exception as error:
        outcomes.put(type(error).__name__)


def test_multiprocess_simultaneous_admission_never_exceeds_two(tmp_path):
    context = multiprocessing.get_context('spawn')
    start, outcomes = context.Event(), context.Queue()
    workers = [context.Process(target=_race_worker, args=(str(tmp_path), index, start, outcomes)) for index in range(6)]
    for worker in workers:
        worker.start()
    start.set()
    try:
        results = [outcomes.get(timeout=15) for _ in workers]
        assert results.count('admitted') == 2 and results.count('capacity') == 4
        data = json.loads(pool.store_path().read_text(encoding='utf-8'))
        assert data['revision'] == 2 and len(data['claims']) == 2
    finally:
        for worker in workers:
            worker.join(timeout=5)
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=2)
        outcomes.close()


def test_metadata_adapter_rejects_secrets_and_unknown_parameters():
    with pytest.raises(pool.ResourcePoolError):
        reserve(1, notebook_ref='https://example.test/output?token=secret')
    with pytest.raises(TypeError):
        pool.handle({'action': 'admit', 'token': 'not-accepted'})
    assert pool.status()['claims'] == []
