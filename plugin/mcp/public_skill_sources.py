"""Read-only public skill discovery projected into the existing topic index.

Directory/witness metadata is unreviewed. Bodies are fetched only by exact user
selection, cached by immutable identity, and never installed or executed here.
"""
from __future__ import annotations

import base64
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.parse import quote

import github_sync
import sources
import topic_skills as topics
from team_tasks import canonical_repo, _branch

REPOSITORIES = frozenset({'timothy-kira/relax-agent'})
MAX_ENTRIES = 1000
WITNESSES_PER_REFRESH = 4
MAX_FILE = 64 * 1024
MAX_CACHED_SKILLS = 16
READ_SECONDS = 8
AUTO_REFRESH_SECONDS = 8


class PublicSourceReadError(ValueError):
    def __init__(self, status: int):
        super().__init__('Public skill read unavailable; HTTP ' + str(status))
        self.http_status = status


def register(name: str, repo: str, branch: str) -> dict:
    if not isinstance(name, str) or not topics.ID.fullmatch(name): raise ValueError('Use a local source slug')
    repo = canonical_repo(repo); branch = _branch(branch)
    if repo not in REPOSITORIES: raise ValueError('Public skill source is not explicitly supported')
    config = {'provider': 'github-public-native', 'repo': repo, 'branch': branch}
    with sources.store_lock():
        index = topics._index(); registry = index.setdefault('sources', {})
        if name in index.get('subscriptions', {}): raise ValueError('Source name collides with an existing private subscription')
        if name in registry and any(registry[name].get(key) != value for key, value in config.items()):
            raise ValueError('Source identity changed; do not overwrite its historical projection')
        if name not in registry and len(registry) >= 4: raise ValueError('At most four explicit public source projections are supported')
        if any(key != name and all(row.get(field) == config[field] for field in config) for key, row in registry.items()):
            raise ValueError('This public source already has an identity in the same topic index')
        registry.setdefault(name, config); topics._write(topics.store_root() / 'index.json', index)
    return {'source': name, **config, 'provider_calls': 0, 'installed': False, 'reviewed': False}


def _source(name: str) -> dict:
    value = topics._index().get('sources', {}).get(name)
    if not value or value.get('provider') != 'github-public-native' or value.get('repo') not in REPOSITORIES:
        raise ValueError('No registered supported public skill source')
    return value


def _get(path: str, deadline: float):
    remaining = deadline - time.monotonic()
    if remaining <= 0: raise TimeoutError('Public skill read budget exhausted')
    value, error, status = github_sync.api('GET', path, timeout=min(3, remaining), max_bytes=512 * 1024, allow_cli_auth=False)
    if status != 200: raise PublicSourceReadError(status)
    return value


def _sha40(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{40}', value): raise ValueError('Expected fixed Git commit/blob SHA')
    return value


def _blob(repo: str, commit: str, name: str, filename: str, deadline: float) -> tuple[bytes, str]:
    item = _get(f'/repos/{repo}/contents/skills/{name}/{filename}?ref={commit}', deadline)
    if (not isinstance(item, dict) or item.get('type') != 'file' or item.get('encoding') != 'base64'
            or type(item.get('size')) is not int or not 0 <= item['size'] <= MAX_FILE
            or not isinstance(item.get('content'), str) or len(item['content']) > MAX_FILE * 2):
        raise ValueError('Expected bounded regular public skill blob')
    raw = base64.b64decode(item['content']); blob = _sha40(item.get('sha'))
    if len(raw) != item['size'] or hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != blob:
        raise ValueError('Public skill blob differs from its fixed Git witness')
    return raw, blob


def _summary(value: dict) -> dict | None:
    summary = value.get('summary')
    if summary is None: return None
    fields = {'title', 'topic', 'tags', 'conditions', 'environment', 'hardware'}
    if not isinstance(summary, dict) or set(summary) != fields: raise ValueError('Unknown public summary contract')
    result = {'title': topics._text(summary['title'], 'public title', 1024), 'topic': summary['topic']}
    if not isinstance(result['topic'], str) or not topics.ID.fullmatch(result['topic']): raise ValueError('Invalid public topic')
    for key in ('tags', 'conditions', 'hardware'): result[key] = topics._strings(summary[key], key)
    if not isinstance(summary['environment'], dict) or len(summary['environment']) > 32: raise ValueError('Invalid public dependency context')
    result['environment'] = {topics._text(key, 'dependency', 80): topics._text(version, 'version', 120)
                             for key, version in summary['environment'].items()}
    return result


def _snapshot(name, config, repository_id, commit, selected, listing_count, entries_by_name, now, fetched, attempted, deferred_error):
    entries = [entries_by_name[directory['name']] for directory in selected]
    pending = [index for index, entry in enumerate(entries) if not entry.get('witness_sha256') and not entry.get('witness_error')]
    retry_due = [index for index, entry in enumerate(entries) if entry.get('witness_error')
                 and entry['witness_error']['attempts'] < 2 and now >= entry['witness_error']['retry_after']]
    actionable = pending + retry_due; failed = sum(bool(entry.get('witness_error')) for entry in entries)
    at_limit = listing_count >= MAX_ENTRIES
    return {'source': name, 'repo': config['repo'], 'branch': config['branch'], 'repository_id': repository_id, 'commit': commit,
            'entries': entries, 'directories_seen': len(selected), 'directory_limit_reached': at_limit,
            'witnesses_fetched': fetched, 'witness_read_attempts': attempted,
            'metadata_pending': len(actionable), 'metadata_failed': failed,
            'metadata_cursor': actionable[0] if actionable else len(entries),
            'partial': bool(pending) or bool(failed) or at_limit, 'catalogue_complete': not pending and not failed and not at_limit,
            'continuation_supported': bool(actionable),
            'read_outcome': 'partial_unavailable' if deferred_error else 'in_progress' if any(entry['metadata_status'] == 'witness_read_pending' for entry in entries) else 'ok',
            'read_error_type': deferred_error,
            'summary_unavailable': sum(entry['metadata_status'] == 'legacy_witness_without_summary' for entry in entries),
            'body_fetches': 0, 'automatically_installed': False, 'reviewed': False}


def _checkpoint(name: str, attempt_id: str | None, snapshot: dict, owner_nonce: str | None = None) -> None:
    if attempt_id is None: return
    with sources.store_lock(owner_nonce=owner_nonce, recover_stale=owner_nonce is None):
        index = topics._index(); state = index['sources'][name]['refresh']
        if state.get('attempt_id') != attempt_id or state['outcome'] != 'read_pending':
            raise ValueError('The metadata read attempt is no longer current')
        state['snapshot'] = snapshot; topics._write(topics.store_root() / 'index.json', index)


def check(name: str, *, attempt_id: str | None = None, owner_nonce: str | None = None) -> dict:
    config = _source(name); repo, branch = config['repo'], config['branch']; deadline = time.monotonic() + READ_SECONDS
    identity = _get('/repos/' + repo, deadline)
    if (not isinstance(identity, dict) or identity.get('private') is not False
            or str(identity.get('full_name', '')).lower() != repo or type(identity.get('id')) is not int):
        raise ValueError('Expected the exact public repository identity')
    previous = config.get('refresh', {}).get('snapshot', {})
    if previous.get('repository_id', identity['id']) != identity['id']: raise ValueError('Public source repository identity changed')
    ref = _get(f'/repos/{repo}/git/ref/heads/{quote(branch, safe="")}', deadline)
    if (not isinstance(ref, dict) or ref.get('ref') != 'refs/heads/' + branch
            or not isinstance(ref.get('object'), dict) or ref['object'].get('type') != 'commit'):
        raise ValueError('Public source branch has no exact commit identity')
    commit = _sha40(ref['object'].get('sha'))
    listing = _get(f'/repos/{repo}/contents/skills?ref={commit}', deadline)
    if not isinstance(listing, list) or len(listing) > 1000: raise ValueError('Public skill directory exceeds its discovery bound')
    directories = sorted((row for row in listing if isinstance(row, dict) and row.get('type') == 'dir'
                          and isinstance(row.get('name'), str) and topics.ID.fullmatch(row['name'])), key=lambda row: row['name'])
    entries_by_name = {}; fetched = 0; attempted = 0; deferred_error = None
    previous_entries = {entry['name']: entry for entry in previous.get('entries', [])}
    selected = directories[:MAX_ENTRIES]; now = time.time()
    cursor = previous.get('metadata_cursor', 0) if previous.get('commit') == commit else 0
    start = cursor % len(selected) if selected else 0
    order = list(range(start, len(selected))) + list(range(start))
    for directory in selected:
        skill = directory['name']; directory_sha = _sha40(directory.get('sha'))
        entry = {'name': skill, 'commit': commit, 'directory_sha': directory_sha, 'reviewed': False,
                 'metadata_status': 'discovered_name_only', 'title': skill, 'topic': 'public-experience',
                 'tags': [], 'conditions': [], 'environment': {}, 'hardware': []}
        old = previous_entries.get(skill)
        if old and old.get('directory_sha') == directory_sha:
            entry = {**old, 'commit': commit}
        entries_by_name[skill] = entry
    def snapshot():
        return _snapshot(name, config, identity['id'], commit, selected, len(listing), entries_by_name, now, fetched, attempted, deferred_error)
    _checkpoint(name, attempt_id, snapshot(), owner_nonce)
    for position in order:
        directory = selected[position]; skill = directory['name']; directory_sha = directory['sha']
        entry = entries_by_name[skill]; failure = entry.get('witness_error', {})
        eligible = not failure or (failure['attempts'] < 2 and now >= failure['retry_after'])
        if (not entry.get('witness_sha256') and eligible
                and attempted < WITNESSES_PER_REFRESH and deferred_error is None):
            attempted += 1; attempts = failure.get('attempts', 0) + 1
            entry.update(metadata_status='witness_read_pending', witness_error={'attempts': attempts,
                'last_attempt': now, 'retry_after': now + topics.REFRESH_TTL_SECONDS,
                'error_type': 'in_flight', 'http_status': None, 'commit': commit,
                'directory_sha': directory_sha, 'budget_exhausted': attempts >= 2})
            _checkpoint(name, attempt_id, snapshot(), owner_nonce)
            try:
                raw, blob = _blob(repo, commit, skill, 'relax-source.json', deadline); fetched += 1
                witness = json.loads(raw)
                if (not isinstance(witness, dict) or witness.get('schema') != 'relax-topic-public/v1'
                        or witness.get('native_name') != skill
                        or not re.fullmatch(r'[0-9a-f]{64}', str(witness.get('skill_sha256', '')))):
                    raise ValueError('Public skill native witness does not bind its regular directory name and body')
                summary = _summary(witness)
                entry.update(witness_sha256=hashlib.sha256(raw).hexdigest(), witness_git_blob=blob,
                             skill_sha256=witness['skill_sha256'], metadata_status='summary_available' if summary else 'legacy_witness_without_summary')
                if summary: entry.update(summary)
                entry.pop('witness_error', None)
            except (ValueError, OSError) as error:
                status = getattr(error, 'http_status', None)
                transient = isinstance(error, OSError) or status in {0, 401, 403, 408, 429, 500, 502, 503, 504}
                entry.update(metadata_status='witness_read_error', witness_error={'attempts': attempts,
                    'last_attempt': now, 'retry_after': now + topics.REFRESH_TTL_SECONDS,
                    'error_type': type(error).__name__, 'http_status': status,
                    'commit': commit, 'directory_sha': directory_sha, 'budget_exhausted': attempts >= 2})
                if transient: deferred_error = type(error).__name__
            _checkpoint(name, attempt_id, snapshot(), owner_nonce)
    result = snapshot(); _checkpoint(name, attempt_id, result, owner_nonce)
    return result


def summaries(query: str, *, environment=None, hardware=None) -> list[dict]:
    words = set(re.findall(r'[\w-]+', query.lower())); result = []
    for source, config in topics._index().get('sources', {}).items():
        if config.get('provider') != 'github-public-native': continue
        snapshot = config.get('refresh', {}).get('snapshot', {})
        for row in snapshot.get('entries', []):
            text = ' '.join([row['name'], row['title'], *row['tags'], *row['conditions']]).lower()
            overlap = words & (set(re.findall(r'[\w-]+', text)) | set(re.findall(r'\w+', text)))
            if words and not overlap: continue
            mismatch = any(key in (environment or {}) and environment[key] != version for key, version in row['environment'].items())
            mismatch = mismatch or bool(hardware and row['hardware'] and not set(hardware).intersection(row['hardware']))
            result.append({'name': row['name'], 'source_id': source, 'source': 'relax-public-directory',
                           'reference': config['repo'] + ':' + row['name'] + '@' + row['commit'],
                           'description': row['title'], 'score': round(len(overlap) / max(1, len(words)), 3),
                           'shared': len(overlap), 'matchedOn': sorted(overlap)[:6],
                           'applicability': 'condition_mismatch' if mismatch else 'requires_confirmation',
                           'evidence_scope': 'unreviewed_public_metadata', 'review_required': True,
                           'metadata_status': row['metadata_status'], 'commit': row['commit'],
                           'metadata_error': row.get('witness_error'),
                           'witness_sha256': row.get('witness_sha256'), 'conditions': row['conditions']})
    return result[:MAX_ENTRIES]


def _cache(repo: str, commit: str, name: str) -> Path:
    if not isinstance(repo, str) or repo not in REPOSITORIES or not isinstance(name, str) or not topics.ID.fullmatch(name):
        raise ValueError('Invalid fixed public cache identity')
    _sha40(commit)
    root = topics.store_root() / 'public-cache'
    if root.is_symlink(): raise ValueError('Public cache root links are not allowed')
    return root / hashlib.sha256((repo + ':' + commit + ':' + name).encode()).hexdigest()


def _cached_bytes(path: Path) -> bytes:
    with path.open('rb') as stream: raw = stream.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE: raise ValueError('Cached public skill file exceeds its bounded size')
    return raw


@contextmanager
def _cache_lock(root: Path):
    from stage_watch import _owner_lock
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        try: stack.enter_context(_owner_lock(root))
        except RuntimeError as error:
            raise ValueError('A public body cache download is already in progress') from error
        yield


def read(name: str, skill: str, *, offline=False) -> dict:
    config = _source(name); snapshot = config.get('refresh', {}).get('snapshot', {})
    entry = next((row for row in snapshot.get('entries', []) if row['name'] == skill), None)
    if entry is None: raise ValueError('The public skill was not discovered in this exact cached source snapshot')
    commit = entry['commit']; directory = _cache(config['repo'], commit, skill); fresh_witness = None
    if not directory.exists():
        if offline: return {'ok': False, 'phase': 'offline_cache_miss', 'provider_calls': 0}
        cache_root = directory.parent
        with _cache_lock(cache_root):
            if len([path for path in cache_root.glob('*') if path.is_dir()]) >= MAX_CACHED_SKILLS:
                return {'ok': False, 'phase': 'cache_full', 'max_cached_skills': MAX_CACHED_SKILLS}
            deadline = time.monotonic() + READ_SECONDS
            identity = _get('/repos/' + config['repo'], deadline)
            if (not isinstance(identity, dict) or identity.get('private') is not False
                    or identity.get('id') != snapshot['repository_id']): raise ValueError('Public source identity or visibility changed')
            files = {}
            for filename in ('relax-source.json', 'SKILL.md', 'audit.json'):
                raw, blob = _blob(config['repo'], commit, skill, filename, deadline); files[filename] = raw
                if filename == 'relax-source.json': fresh_witness = (raw, blob)
            if entry.get('witness_sha256') and hashlib.sha256(files['relax-source.json']).hexdigest() != entry['witness_sha256']:
                raise ValueError('Public skill witness changed under its pinned snapshot')
            witness = json.loads(files['relax-source.json'])
            if (not isinstance(witness, dict) or witness.get('native_name') != skill or witness.get('schema') != 'relax-topic-public/v1'
                    or hashlib.sha256(files['SKILL.md']).hexdigest() != witness.get('skill_sha256')
                    or hashlib.sha256(files['audit.json']).hexdigest() != witness.get('public_audit_sha256')):
                raise ValueError('Public skill body/audit differs from the fixed native witness')
            topics._parts(witness['reference'])
            directory.mkdir(parents=True, exist_ok=False)
            for filename, raw in files.items(): (directory / filename).write_bytes(raw)
    if directory.is_symlink() or any(path.is_symlink() for path in directory.iterdir()): raise ValueError('Public cache links are not allowed')
    witness_raw = _cached_bytes(directory / 'relax-source.json'); witness = json.loads(witness_raw)
    if not isinstance(witness, dict) or witness.get('schema') != 'relax-topic-public/v1' or witness.get('native_name') != skill:
        raise ValueError('Cached public witness has an invalid native identity')
    if not entry.get('witness_sha256'):
        if offline: return {'ok': False, 'phase': 'offline_unbound_cache', 'provider_calls': 0}
        raw, blob = fresh_witness or _blob(config['repo'], commit, skill, 'relax-source.json', time.monotonic() + READ_SECONDS)
        if raw != witness_raw: raise ValueError('Cached public witness differs from the exact pinned provider blob')
        with sources.store_lock():
            index = topics._index(); current = index['sources'][name]['refresh']['snapshot']
            if current['commit'] == commit:
                item = next(row for row in current['entries'] if row['name'] == skill)
                item.update(witness_sha256=hashlib.sha256(raw).hexdigest(), witness_git_blob=blob,
                            skill_sha256=witness['skill_sha256'],
                            metadata_status='summary_available' if _summary(witness) else 'legacy_witness_without_summary')
                if _summary(witness): item.update(_summary(witness))
                item.pop('witness_error', None)
                pending = [position for position, row in enumerate(current['entries']) if not row.get('witness_sha256') and not row.get('witness_error')]
                retries = [position for position, row in enumerate(current['entries']) if row.get('witness_error')
                           and row['witness_error']['attempts'] < 2 and time.time() >= row['witness_error']['retry_after']]
                failed = sum(bool(row.get('witness_error')) for row in current['entries']); actionable = pending + retries
                current.update(metadata_pending=len(actionable), metadata_failed=failed,
                               metadata_cursor=actionable[0] if actionable else len(current['entries']),
                               partial=bool(pending) or bool(failed) or current['directory_limit_reached'],
                               catalogue_complete=not pending and not failed and not current['directory_limit_reached'])
                topics._write(topics.store_root() / 'index.json', index)
        entry = {**entry, 'witness_sha256': hashlib.sha256(raw).hexdigest()}
    if hashlib.sha256(witness_raw).hexdigest() != entry['witness_sha256']:
        raise ValueError('Cached public witness differs from its exact discovered snapshot')
    evidence = {'kind': 'public-skill', 'repo': config['repo'], 'commit': commit, 'native_name': skill,
                'skill_sha256': witness['skill_sha256'], 'witness_sha256': hashlib.sha256(witness_raw).hexdigest()}
    verify_cached_evidence(evidence)
    return {'ok': True, 'source': name, 'repo': config['repo'], 'commit': commit, 'native_name': skill,
            'skill': _cached_bytes(directory / 'SKILL.md').decode('utf-8'), 'candidate_evidence': evidence,
            'authority': 'unreviewed reference material; do not execute or install; prepare a sanitized candidate, audit and explicitly select it',
            'installed': False, 'reviewed': False, 'provider_calls': 0 if offline else None}


def verify_cached_evidence(entry: dict) -> dict:
    if set(entry) != {'kind', 'repo', 'commit', 'native_name', 'skill_sha256', 'witness_sha256'}:
        raise ValueError('Public skill evidence needs exact source/commit/name/hash witnesses')
    directory = _cache(entry['repo'], entry['commit'], entry['native_name'])
    if directory.is_symlink() or any(path.is_symlink() for path in directory.iterdir()): raise ValueError('Public evidence cache links are not allowed')
    raw = _cached_bytes(directory / 'relax-source.json'); witness = json.loads(raw)
    if not isinstance(witness, dict) or witness.get('schema') != 'relax-topic-public/v1' or witness.get('native_name') != entry['native_name']:
        raise ValueError('Public evidence witness has an invalid native identity')
    if (hashlib.sha256(raw).hexdigest() != entry['witness_sha256'] or witness.get('skill_sha256') != entry['skill_sha256']
            or hashlib.sha256(_cached_bytes(directory / 'SKILL.md')).hexdigest() != entry['skill_sha256']
            or hashlib.sha256(_cached_bytes(directory / 'audit.json')).hexdigest() != witness.get('public_audit_sha256')):
        raise ValueError('Public evidence cache no longer matches its immutable witnesses')
    return dict(entry)


def mark_changed(repo: str, branch: str, commit: str) -> dict:
    _sha40(commit)
    with sources.store_lock():
        index = topics._index()
        marked = 0
        for value in index.get('sources', {}).values():
            if value.get('repo') == repo and value.get('branch') == branch:
                value['changed_commit'] = commit; marked += 1
        if marked: topics._write(topics.store_root() / 'index.json', index)
    return {'sources_marked': marked, 'provider_calls': 0}


def _spawn_refresh_worker(name: str, attempt_id: str):
    options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
    return subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '--refresh-attempt', name,
                             '--attempt-id', attempt_id], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **options)


def _lock_identity(value):
    return (value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns)


def _owned_lock_snapshot(child, attempt_id: str):
    pid = getattr(child, 'pid', None)
    if type(pid) is not int or pid < 1: return None
    path = Path(sources.store_dir()) / '.write.lock'
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        before = os.fstat(descriptor); linked = path.lstat()
        identity = _lock_identity(before)
        if not stat.S_ISREG(before.st_mode) or identity != _lock_identity(linked):
            return None
        raw = os.read(descriptor, 257)
        after = os.fstat(descriptor); relinked = path.lstat()
        # Windows can report different ctimes through a handle and a path for the same file.
        # Check each timestamp against subsequent observations from its own API.
        if (len(raw) > 256 or _lock_identity(after) != identity or _lock_identity(relinked) != identity
                or after.st_ctime_ns != before.st_ctime_ns or relinked.st_ctime_ns != linked.st_ctime_ns):
            return None
        owner = re.fullmatch(rb'([1-9][0-9]*) ([0-9]+\.[0-9]+) ([0-9a-f]{32})', raw)
        if owner is None or int(owner[1]) != pid or owner[3].decode() != attempt_id: return None
        return {'identity': identity, 'fd_ctime_ns': before.st_ctime_ns,
                'path_ctime_ns': linked.st_ctime_ns, 'raw': raw}
    except OSError: return None
    finally:
        if descriptor is not None: os.close(descriptor)


def _reclaim_terminated_lock(child, attempt_id: str, expected) -> dict:
    # This is only an internal cleanup after wait(), never a generic unlock operation.
    if expected is None or child.poll() is None:
        return {'cleared': False, 'reason': 'ownership_or_exit_unconfirmed'}
    current = _owned_lock_snapshot(child, attempt_id)
    if current != expected:
        return {'cleared': False, 'reason': 'lock_changed_or_absent'}
    path = Path(sources.store_dir()) / '.write.lock'
    try:
        latest = path.lstat()
        if _lock_identity(latest) != expected['identity'] or latest.st_ctime_ns != expected['path_ctime_ns']:
            return {'cleared': False, 'reason': 'lock_identity_changed'}
        path.unlink()
        return {'cleared': True, 'owner_pid': child.pid}
    except OSError:
        return {'cleared': False, 'reason': 'cleanup_unavailable'}


def automatic_refresh(name: str, event: str, *, offline=False) -> dict:
    started = time.monotonic()
    deadline = started + AUTO_REFRESH_SECONDS
    try:
        ticket = topics.begin_refresh(name, event, offline=offline, lock_timeout=min(.05, AUTO_REFRESH_SECONDS), lock_deadline=deadline, recover_stale=False)
    except TimeoutError:
        return {'subscription': name, 'outcome': 'lock_busy', 'worker_processes': 0, 'provider_calls': 0, 'model_calls': 0}
    if not ticket.get('started'):
        if not offline and ticket.get('outcome') == 'pending_finalize' and ticket.get('attempt_id'):
            try:
                result = topics.fail_refresh(name, ticket['attempt_id'], 'worker_deadline_expired', lock_timeout=0, lock_deadline=deadline)
                return {**result, 'worker_processes': 0, 'provider_calls': 0}
            except TimeoutError: pass
        return {**ticket, 'worker_processes': 0}
    attempt = ticket['attempt_id']; child = None; timed_out = False; cleanup = {'cleared': False, 'reason': 'no_child'}
    def finalize(error_type):
        if time.monotonic() >= deadline:
            return {'subscription': name, 'attempt_id': attempt, 'outcome': 'pending_finalize',
                    'error_type': error_type, 'read_pending_preserved': True, 'model_calls': 0, 'mutation_calls': 0}
        try: return topics.fail_refresh(name, attempt, error_type, lock_timeout=0, lock_deadline=deadline)
        except TimeoutError:
            return {'subscription': name, 'attempt_id': attempt, 'outcome': 'pending_finalize',
                    'error_type': error_type, 'read_pending_preserved': True, 'model_calls': 0, 'mutation_calls': 0}
    if time.monotonic() - started >= AUTO_REFRESH_SECONDS:
        return {**finalize('hard_deadline_before_spawn'), 'worker_processes': 0, 'worker_timed_out': True}
    try:
        child = _spawn_refresh_worker(name, attempt)
        child.wait(timeout=max(0.001, AUTO_REFRESH_SECONDS - (time.monotonic() - started)))
        cleanup = _reclaim_terminated_lock(child, attempt, _owned_lock_snapshot(child, attempt))
        result = finalize('worker_exited_without_terminal_state')
    except subprocess.TimeoutExpired:
        timed_out = True
        owned_lock = _owned_lock_snapshot(child, attempt)
        child.kill(); child.wait()
        cleanup = _reclaim_terminated_lock(child, attempt, owned_lock)
        result = finalize('hard_wallclock_timeout')
    except OSError as error:
        result = finalize(type(error).__name__)
    return {**result, 'worker_processes': int(child is not None), 'worker_timed_out': timed_out,
            'worker_exitcode': child.returncode if child is not None else None, 'worker_lock_cleanup': cleanup}


def workflow_event(event: str, *, offline=False) -> dict:
    if event not in {'workflow-start', 'task-resume', 'review-completed'}: raise ValueError('Unsupported actual workflow event')
    try: registry = topics._index().get('sources', {})
    except (ValueError, OSError) as error:
        return {'event': event, 'outcome': 'unavailable', 'error_type': type(error).__name__, 'model_calls': 0, 'provider_writes': 0}
    names = [key for key, value in registry.items() if value.get('provider') == 'github-public-native']
    names.sort(key=lambda key: registry[key].get('refresh', {}).get('last_attempt', 0))
    results = []
    for name in names[:1]:
        config = registry[name]; snapshot = config.get('refresh', {}).get('snapshot', {})
        changed = (config.get('changed_commit') and config['changed_commit'] != snapshot.get('commit')
                   and config['changed_commit'] != config.get('refresh', {}).get('attempted_changed_commit'))
        actual_event = 'source-changed' if changed else ('task-resume' if event == 'review-completed' else event)
        try: results.append(automatic_refresh(name, actual_event, offline=offline))
        except (ValueError, OSError) as error: results.append({'source': name, 'outcome': 'unavailable', 'error_type': type(error).__name__})
    return {'event': event, 'sources_considered': len(names), 'results': results, 'model_calls': 0, 'provider_writes': 0}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='One bounded, pre-reserved metadata read; no experiment execution or model calls.')
    parser.add_argument('--refresh-attempt', required=True)
    parser.add_argument('--attempt-id', required=True)
    args = parser.parse_args(argv)
    try:
        result = topics.perform_refresh(args.refresh_attempt, args.attempt_id, worker_pid=os.getpid())
        return 0 if result.get('outcome') == 'ok' else 2
    except Exception as error:
        topics.fail_refresh(args.refresh_attempt, args.attempt_id, type(error).__name__, owner_nonce=args.attempt_id)
        return 2


if __name__ == '__main__': raise SystemExit(main())
