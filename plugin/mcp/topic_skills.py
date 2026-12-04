"""Versioned, evidence-bound topic skills. Text is reference material, never executable authority."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import uuid
from urllib.parse import quote

import credentials
import sources

ID = re.compile(r'^[a-z][a-z0-9-]{0,63}$')
RELATIONS = {'requires', 'supports', 'conflicts', 'supersedes'}
TOPICS = {'infra-environment', 'operator-optimization', 'hardware-adaptation'}
TOOL_NAME = 'kaggle_topic_skills'
TOOL_SCHEMA = {'name': TOOL_NAME, 'description': 'Manage bounded versioned topic experience, discover unreviewed public skill metadata, and explicitly review/select imports; never execute downloaded text.',
 'inputSchema': {'type': 'object', 'required': ['action'], 'additionalProperties': False, 'properties': {
 'action': {'type': 'string', 'enum': ['search', 'recommend', 'read', 'candidate', 'audit', 'review-request', 'share', 'subscribe', 'updates', 'refresh', 'pull', 'select', 'deprecate', 'native-export', 'native-status', 'public-prepare', 'public-publish', 'public-reconcile', 'public-source-add', 'public-source-read']},
 'query': {'type': 'string'}, 'topic': {'type': 'string', 'pattern': r'^[a-z][a-z0-9-]{0,63}$'},
 'tags': {'type': 'array', 'items': {'type': 'string'}}, 'environment': {'type': 'object'},
 'hardware': {'type': 'array', 'items': {'type': 'string'}}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10},
 'reference': {'type': 'string'}, 'candidate': {'type': 'object'}, 'expected_revision': {'type': 'integer', 'minimum': 0},
 'reviewer': {'type': 'string'}, 'findings': {'type': 'string'}, 'competition': {'type': 'string'}, 'ref': {'type': 'string'},
 'repo': {'type': 'string'}, 'branch': {'type': 'string'}, 'subscription': {'type': 'string'},
 'expected_reference': {'type': ['string', 'null']}, 'reason': {'type': 'string'},
 'replacement': {'type': 'string'}, 'offline': {'type': 'boolean'}, 'destination': {'type': 'string'},
 'proposal': {'type': 'string'}, 'public_name': {'type': 'string'},
 'source': {'type': 'string'},
 'event': {'type': 'string', 'enum': ['workflow-start', 'task-resume', 'daily-check', 'source-changed']}}}}


def store_root() -> Path:
    return credentials.home_dir() / 'topic-skills'


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _load(path: Path):
    return json.loads(path.read_text(encoding='utf-8'))


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    temporary = path.with_suffix('.tmp')
    temporary.write_text(raw, encoding='utf-8', newline='\n'); temporary.replace(path)


def _index() -> dict:
    path = store_root() / 'index.json'
    return _load(path) if path.exists() else {'schema': 'topic-skills/v1', 'entries': []}


def _parts(reference: str):
    match = re.fullmatch(r'([a-z][a-z0-9-]{0,63})@([1-9][0-9]{0,8})', reference) if isinstance(reference, str) else None
    if not match:
        raise ValueError('Use an exact topic skill id@revision')
    return match[1], int(match[2])


def _directory(reference: str) -> Path:
    name, revision = _parts(reference)
    return store_root() / name / ('v' + str(revision))


def _safe(value) -> None:
    text = json.dumps(value, ensure_ascii=False)
    # This floor catches common accidental exports; the audit still reviews the full text.
    if re.search(r'(?:file://|[A-Za-z]:[\\/]|/Users/|/home/|\\\\Users\\|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{15,}|Bearer\s+\S+|KAGGLE_(?:KEY|API_TOKEN)\s*[=:])', text, re.I):
        raise ValueError('Remove private paths and credential material before saving a shareable topic skill')
    if re.search(r'(?:"|\s)/(?!/)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+', text):
        raise ValueError('Remove private absolute filesystem paths before saving a shareable topic skill')


def _text(value, field: str, bound: int = 5000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > bound:
        raise ValueError('Nonempty bounded text required: ' + field)
    return value.strip()


def _strings(value, field: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError('Use a bounded list: ' + field)
    return sorted(set(_text(item, field, 240) for item in value))


def _evidence(entry: dict) -> dict:
    if not isinstance(entry, dict):
        raise ValueError('Evidence must be an object')
    kind = entry.get('kind')
    if kind == 'public-skill':
        import public_skill_sources
        return public_skill_sources.verify_cached_evidence(entry)
    if kind == 'source':
        source = sources.get(entry.get('id', ''))
        if not source or _hash(source) != entry.get('sha256'):
            raise ValueError('Source evidence does not match the existing versioned evidence store')
        return {'kind': kind, 'id': entry['id'], 'sha256': entry['sha256']}
    if kind == 'run':
        import experiment_run_review
        competition, ref = entry.get('competition'), entry.get('ref')
        run = next((row for row in experiment_run_review.evidence(competition) if row['ref'] == ref), None)
        if not run or not run.get('reviewDecision'):
            raise ValueError('Run experience requires a completed real review, including failed results')
        path = Path(run['progressPath']).parent
        actual = {'kind': kind, 'competition': competition, 'ref': ref,
                  'receipt_sha256': hashlib.sha256((path / 'receipt.json').read_bytes()).hexdigest(),
                  'review_sha256': hashlib.sha256((path / 'review-decision.json').read_bytes()).hexdigest()}
        if entry != actual:
            raise ValueError('Run evidence must bind the exact receipt and review bytes')
        return actual
    raise ValueError('Reference an existing source or independently reviewed exact run')


def _normalize(value: dict) -> dict:
    fields = {'id', 'title', 'topic', 'method', 'root_cause', 'conditions', 'counterexamples', 'tags', 'environment', 'hardware', 'evidence', 'relations'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError('Candidate must contain exactly the documented topic experience fields')
    _safe(value)
    result = {key: _text(value[key], key) for key in ('id', 'title', 'topic', 'method', 'root_cause')}
    if not ID.fullmatch(result['id']) or not ID.fullmatch(result['topic']):
        raise ValueError('Unknown topic or invalid skill id')
    for key in ('conditions', 'counterexamples', 'tags', 'hardware'):
        result[key] = _strings(value[key], key)
    if not result['conditions']:
        raise ValueError('Experience requires explicit applicability conditions')
    env = value['environment']
    if not isinstance(env, dict) or len(env) > 32:
        raise ValueError('Environment maps dependency names to exact tested versions')
    result['environment'] = {_text(key, 'dependency', 80): _text(ver, 'version', 120) for key, ver in sorted(env.items())}
    if not isinstance(value['evidence'], list) or not 1 <= len(value['evidence']) <= 16:
        raise ValueError('At least one bounded evidence reference is required')
    result['evidence'] = [_evidence(row) for row in value['evidence']]
    if not isinstance(value['relations'], list) or len(value['relations']) > 16:
        raise ValueError('Use a bounded relationship list')
    result['relations'] = []
    for row in value['relations']:
        if not isinstance(row, dict) or set(row) != {'kind', 'target', 'condition'} or row['kind'] not in RELATIONS:
            raise ValueError('Relations require kind, exact target and applicability condition')
        _parts(row['target'])
        target = read(row['target'])
        if target['metadata']['status'] != 'audited':
            raise ValueError('Relations must target an audited immutable skill revision')
        result['relations'].append({'kind': row['kind'], 'target': row['target'], 'condition': _text(row['condition'], 'relation condition', 500)})
    return result


def candidate(value: dict, expected_revision: int) -> dict:
    with sources.store_lock():
        payload = _normalize(value)
        index = _index(); rows = [row for row in index['entries'] if row['id'] == payload['id']]
        latest = max((row['revision'] for row in rows), default=0)
        digest = _hash(payload)
        duplicate = next((row for row in rows if row['content_sha256'] == digest), None)
        if duplicate:
            return {**duplicate, 'deduplicated': True}
        if type(expected_revision) is not int or latest != expected_revision:
            raise ValueError('Topic skill revision changed; reread before saving')
        reference = payload['id'] + '@' + str(latest + 1)
        directory = _directory(reference);directory.mkdir(parents=True, exist_ok=False)
        _write(directory / 'skill.json', payload)
        text = ('---\nname: ' + payload['id'] + '\ndescription: ' + json.dumps(payload['title'], ensure_ascii=False) + '\n---\n\n'
                '# ' + payload['title'] + '\n\nLocal reference experience; audit and applicability must be checked before reuse.\n\n'
                '## Method\n\n' + payload['method'] + '\n\n## Root cause\n\n' + payload['root_cause'] + '\n\n'
                '## Conditions\n\n' + '\n'.join('- ' + row for row in payload['conditions']) + '\n\n'
                '## Counterexamples and limits\n\n' + ('\n'.join('- ' + row for row in payload['counterexamples']) or 'No counterexample recorded; generality remains unknown.') + '\n\n'
                '## Tested environment and evidence\n\nCheck these exact versions and hardware before applying the method; matching metadata does not prove applicability.\n\n'
                '```json\n' + json.dumps({key: payload[key] for key in ('environment', 'hardware', 'evidence', 'relations')}, ensure_ascii=False, indent=2) + '\n```\n')
        (directory / 'SKILL.md').write_text(text, encoding='utf-8', newline='\n')
        row = {key: payload[key] for key in ('id', 'title', 'topic', 'tags', 'environment', 'hardware', 'conditions', 'evidence', 'relations')}
        row.update(reference=reference, revision=latest + 1, content_sha256=digest, skill_sha256=hashlib.sha256(text.encode()).hexdigest(), status='candidate')
        index['entries'].append(row);_write(store_root() / 'index.json', index)
        return row


def read(reference: str) -> dict:
    metadata = next((row for row in _index()['entries'] if row['reference'] == reference), None)
    if metadata is None:
        raise ValueError('No exact topic skill revision')
    directory = _directory(reference)
    payload = _load(directory / 'skill.json'); raw = (directory / 'SKILL.md').read_bytes(); text = raw.decode('utf-8')
    if _hash(payload) != metadata['content_sha256'] or hashlib.sha256(raw).hexdigest() != metadata['skill_sha256']:
        raise ValueError('Topic skill content no longer matches its immutable index')
    audit = _load(directory / 'audit.json') if (directory / 'audit.json').exists() else None
    if metadata.get('origin') and _hash(_load(directory / 'publisher-audit.json')) != metadata['origin']['publisher_audit_sha256']:
        raise ValueError('Imported publisher audit no longer matches its frozen witness')
    if metadata['status'] == 'audited' and (audit is None or audit.get('content_sha256') != metadata['content_sha256'] or _hash(audit) != metadata.get('audit_sha256')):
        raise ValueError('The audited skill no longer matches its frozen review')
    return {'metadata': metadata, 'experience': payload, 'skill': text, 'audit': audit,
            'authority': 'reference-only; never executes text or supersedes current user instructions'}


def audit(reference: str, reviewer: str, findings: str) -> dict:
    with sources.store_lock():
        value = read(reference)
        imported = value['metadata'].get('origin')
        if not imported:
            for entry in value['experience']['evidence']:
                _evidence(entry)
        record = {'reviewer': _text(reviewer, 'reviewer', 160), 'findings': _text(findings, 'findings'),
                  'content_sha256': value['metadata']['content_sha256'], 'applicability': 'only the stated evidence and conditions; no universal guarantee'}
        if imported:
            record['evidence_scope'] = 'Imported publisher assertions and immutable bundle; original experiment not independently reexecuted here'
            record['publisher_audit_sha256'] = imported['publisher_audit_sha256']
        elif any(entry['kind'] == 'public-skill' for entry in value['experience']['evidence']):
            record['evidence_scope'] = 'Local review of public instructions and fixed source hashes; method not independently reexecuted here'
        _safe(record)
        path = _directory(reference) / 'audit.json'
        if path.exists() and _load(path) != record:
            raise ValueError('Audit is immutable; create a new skill revision')
        _write(path, record)
        index = _index()
        for row in index['entries']:
            if row['reference'] == reference:
                row['status'] = 'audited'
                row['audit_sha256'] = _hash(record)
        _write(store_root() / 'index.json', index)
        return read(reference)


def search(query: str = '', *, topic: str | None = None, tags: list | None = None,
           environment: dict | None = None, hardware: list | None = None, limit: int = 5) -> dict:
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Read between 1 and 10 relevant skill summaries')
    if topic is not None and (not isinstance(topic, str) or not ID.fullmatch(topic)):
        raise ValueError('Unknown topic')
    if not isinstance(query, str) or environment is not None and not isinstance(environment, dict):
        raise ValueError('Query is text and environment is a version mapping')
    if tags is not None: _strings(tags, 'tags')
    if hardware is not None: _strings(hardware, 'hardware')
    words = set(re.findall(r'[\w-]+', query.lower()));results = []
    env = environment or {}; hw = set(hardware or [])
    index = _index()
    active_refs = {entry['reference'] for entry in index['entries'] if entry['status'] == 'audited'
                   and index.get('lifecycle', {}).get(entry['reference'], {}).get('status') != 'deprecated'}
    for row in index['entries']:
        if row['status'] != 'audited' or topic and row['topic'] != topic or tags and not set(tags).issubset(row['tags']):
            continue
        if index.get('lifecycle', {}).get(row['reference'], {}).get('status') == 'deprecated':
            continue
        selection = index.get('selections', {}).get(row['id'])
        if (row.get('origin') or any(entry['kind'] == 'public-skill' for entry in row['evidence'])) and selection != row['reference']:
            continue
        if selection and selection != row['reference']:
            continue
        haystack = set(re.findall(r'[\w-]+', json.dumps({k: row[k] for k in ('title', 'topic', 'tags', 'conditions')}, ensure_ascii=False).lower()))
        overlap = len(words & haystack)
        if words and not overlap:
            continue
        mismatch = any(key in env and env[key] != version for key, version in row['environment'].items()) or bool(hw and row['hardware'] and not hw.intersection(row['hardware']))
        exact = bool(row['environment'] or row['hardware']) and all(env.get(key) == version for key, version in row['environment'].items()) and set(row['hardware']).issubset(hw)
        relation_checks = []
        for relation in row['relations']:
            relation_checks.append({**relation, 'locally_audited_target': relation['target'] in active_refs})
        results.append({**row, 'rank': overlap, 'relation_checks': relation_checks,
                        'applicability': 'condition_mismatch' if mismatch else 'matching_declared_context' if exact else 'requires_confirmation'})
    results.sort(key=lambda row: (-row['rank'], row['id'], -row['revision']))
    # Return only the newest matching revision per topic skill, not every historic body.
    unique = {}; [unique.setdefault(row['id'], row) for row in results]
    return {'skills': list(unique.values())[:limit], 'bodies_loaded': 0, 'reference_only': True}


CATALOG_PATH = '.relax-agent/topic-skills/catalog.json'
CATALOG_LIMIT = 512 * 1024
REFRESH_TTL_SECONDS = 24 * 60 * 60
REFRESH_EVENTS = {'workflow-start', 'task-resume', 'daily-check', 'source-changed'}


def _archive(repo=None, branch=None):
    from github_artifact_store import GitHubArchive, configured_archives
    mappings = configured_archives()
    selected = (next((row for row in mappings['profiles'] if row['repo'] == repo.lower()), None)
                if isinstance(repo, str) else mappings['selected'])
    if selected is None or branch is not None and selected['branch'] != branch:
        raise ValueError('Configure one explicit private archive mapping for this repository and branch first')
    return GitHubArchive(selected['repo'], selected['branch'])


def _catalog(archive):
    """Read the remote projection of this same topic index, never execute its text."""
    archive._private()
    data, error, status = archive.api('GET', f'/repos/{archive.repo}/contents/{CATALOG_PATH}?ref={quote(archive.branch, safe="")}')
    if status == 404:
        return {'schema': 'topic-skill-catalog/v1', 'revision': 0, 'entries': []}, None
    if status != 200:
        raise ValueError('Topic catalogue is unavailable; HTTP status ' + str(status))
    if (not isinstance(data, dict) or not re.fullmatch(r'[0-9a-f]{40}', str(data.get('sha', '')))
            or data.get('encoding') != 'base64' or type(data.get('size')) is not int
            or not 0 <= data['size'] <= CATALOG_LIMIT or not isinstance(data.get('content'), str)
            or len(data['content']) > CATALOG_LIMIT * 2):
        raise ValueError('Remote catalogue exceeds its bounded Git object contract')
    raw = base64.b64decode(data['content'], validate=False)
    blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    if len(raw) != data['size'] or blob != data['sha']:
        raise ValueError('Remote catalogue bytes do not match the Git blob witness')
    catalog = json.loads(raw)
    if (not isinstance(catalog, dict) or set(catalog) != {'schema', 'revision', 'entries'}
            or catalog['schema'] != 'topic-skill-catalog/v1' or type(catalog['revision']) is not int
            or catalog['revision'] < 1 or not isinstance(catalog['entries'], list)
            or len(catalog['entries']) > 1000):
        raise ValueError('Unknown or oversized shared topic catalogue')
    seen = set()
    for row in catalog['entries']:
        if not isinstance(row, dict) or set(row) != {'reference', 'content_sha256', 'archive'}:
            raise ValueError('Invalid shared catalogue entry')
        _parts(row['reference'])
        if row['reference'] in seen or not re.fullmatch(r'[0-9a-f]{64}', str(row['content_sha256'])):
            raise ValueError('Conflicting or invalid shared topic reference')
        archive._validate_reference(row['archive'])
        if row['archive']['revision'] != row['reference'] or row['archive']['kind'] != 'topic_skill':
            raise ValueError('Shared topic archive identity differs')
        seen.add(row['reference'])
    return catalog, data['sha']


def _publication(reference, value):
    with sources.store_lock():
        index = _index(); index.setdefault('publications', {})[reference] = value
        _write(store_root() / 'index.json', index)


def share(reference: str, *, repo=None, branch=None, authorized=False) -> dict:
    """Publish reviewed bytes only to an already configured private repository."""
    if authorized is not True:
        raise ValueError('Sharing requires explicit remote-write authorization')
    value = read(reference)
    if value['metadata']['status'] != 'audited':
        raise ValueError('Audit the sanitized topic before sharing it')
    bundle = {'schema': 'topic-skill-bundle/v1', 'reference': reference,
              'experience': value['experience'], 'skill': value['skill'], 'audit': value['audit']}
    _safe(bundle)
    bundle_path = _directory(reference) / 'share-bundle.json'
    with sources.store_lock():
        if bundle_path.exists() and _load(bundle_path) != bundle:
            raise ValueError('Previously frozen share bundle changed')
        _write(bundle_path, bundle)
    archive = _archive(repo, branch)
    stored = archive.archive_file(bundle_path, kind='topic_skill', revision=reference,
        source_version=value['metadata']['content_sha256'], authorized=True, content_reviewed=True)
    if not stored.get('ok'):
        return dict(stored, reference=reference)
    entry = {'reference': reference, 'content_sha256': value['metadata']['content_sha256'],
             'archive': stored['reference']}
    catalog, remote_sha = _catalog(archive)
    previous = _index().get('publications', {}).get(reference, {})
    if previous.get('entry', {}).get('archive', {}).get('repo', archive.repo) != archive.repo:
        raise ValueError('Inspect the previous publication before changing its repository')
    existing = next((row for row in catalog['entries'] if row['reference'] == reference), None)
    if existing is not None:
        if existing != entry:
            raise ValueError('The shared id@revision already has different content; do not overwrite it')
        _publication(reference, {'phase': 'published', 'entry': entry, 'catalog_blob_sha': remote_sha})
        return {'ok': True, 'entry': entry, 'catalog_blob_sha': remote_sha, 'idempotent': True}
    if previous.get('phase') == 'write_unknown':
        return {'ok': False, 'phase': 'write_unknown', 'needs_reconciliation': True,
                'mutation_replayed': False}
    updated = dict(catalog, revision=catalog['revision'] + 1, entries=catalog['entries'] + [entry])
    raw = (json.dumps(updated, sort_keys=True, separators=(',', ':')) + '\n').encode()
    if len(raw) > CATALOG_LIMIT:
        raise ValueError('Shared catalogue capacity reached; no write attempted')
    archive._private(write=True)
    _publication(reference, {'phase': 'write_unknown', 'entry': entry,
                            'expected_blob_sha': remote_sha, 'snapshot_sha256': hashlib.sha256(raw).hexdigest()})
    body = {'message': 'Publish reviewed topic ' + reference, 'branch': archive.branch,
            'content': base64.b64encode(raw).decode()}
    if remote_sha is not None:
        body['sha'] = remote_sha
    response, error, status = archive.api('PUT', f'/repos/{archive.repo}/contents/{CATALOG_PATH}', body=body)
    if status not in {200, 201}:
        if status in {409, 422}:
            _publication(reference, {'phase': 'conflict', 'entry': entry, 'http_status': status})
        return {'ok': False, 'phase': 'conflict' if status in {409, 422} else 'write_unknown',
                'http_status': status, 'needs_reconciliation': True, 'mutation_replayed': False}
    actual, actual_sha = _catalog(archive)
    if entry not in actual['entries']:
        raise ValueError('Publication reply could not be confirmed by exact readback')
    _publication(reference, {'phase': 'published', 'entry': entry, 'catalog_blob_sha': actual_sha})
    return {'ok': True, 'entry': entry, 'catalog_blob_sha': actual_sha, 'visibility': 'private',
            'access_granted': False, 'credentials_shared': False}


def subscribe(name: str, reference: str, *, repo=None, branch=None) -> dict:
    if not isinstance(name, str) or not ID.fullmatch(name):
        raise ValueError('Subscription requires a local slug')
    _parts(reference)
    if name in _index().get('sources', {}):
        raise ValueError('Private subscription name collides with a registered public source')
    archive = _archive(repo, branch)
    catalog, digest = _catalog(archive)
    selected = next((row for row in catalog['entries'] if row['reference'] == reference), None)
    if selected is None:
        raise ValueError('The exact shared skill revision is not published in this catalogue')
    item = {'repo': archive.repo, 'branch': archive.branch, 'reference': reference,
            'catalog_blob_sha': digest, 'entry': selected}
    with sources.store_lock():
        index = _index(); subscriptions = index.setdefault('subscriptions', {})
        if name in subscriptions and any(subscriptions[name].get(key) != value for key, value in item.items()):
            raise ValueError('Subscription already pins another source; inspect updates rather than replacing it')
        subscriptions[name] = item; _write(store_root() / 'index.json', index)
    return {'subscription': name, **item, 'installed': False, 'remote_write_calls': 0}


def updates(name: str, *, attempt_id: str | None = None, owner_nonce: str | None = None) -> dict:
    if name in _index().get('sources', {}):
        import public_skill_sources
        return public_skill_sources.check(name, attempt_id=attempt_id, owner_nonce=owner_nonce)
    saved = _index().get('subscriptions', {}).get(name)
    if saved is None:
        raise ValueError('No selected topic subscription')
    archive = _archive(saved['repo'], saved['branch'])
    catalog, digest = _catalog(archive)
    identifier, current = _parts(saved['reference'])
    choices = [entry for entry in catalog['entries'] if _parts(entry['reference'])[0] == identifier]
    return {'subscription': name, 'pinned_reference': saved['reference'],
            'updates': [entry for entry in choices if _parts(entry['reference'])[1] > current],
            'available_references': [entry['reference'] for entry in choices],
            'catalog_blob_sha': digest, 'automatically_installed': False}


def begin_refresh(name: str, event: str, *, offline=False, lock_timeout=None, lock_deadline=None, recover_stale=True) -> dict:
    """Reserve a bounded read before any worker or network request can start."""
    if event not in REFRESH_EVENTS:
        raise ValueError('Use a documented workflow event for source freshness')
    now = time.time()
    with sources.store_lock(timeout=lock_timeout, deadline=lock_deadline, recover_stale=recover_stale):
        index = _index(); section = 'sources' if name in index.get('sources', {}) else 'subscriptions'
        saved = index.get(section, {}).get(name)
        if saved is None:
            raise ValueError('No selected topic subscription')
        previous = saved.get('refresh', {})
        elapsed = now - previous.get('last_attempt', 0)
        if previous.get('outcome') == 'read_pending' and 0 <= elapsed < REFRESH_TTL_SECONDS:
            return {'subscription': name, 'refresh_due': True, 'read_pending': True, 'cached': previous.get('snapshot'),
                    'provider_calls': 0, 'model_calls': 0, 'offline': offline, 'last_outcome': 'read_pending',
                    'attempt_id': previous.get('attempt_id'),
                    'outcome': 'pending_finalize' if previous.get('worker_deadline_at', float('inf')) <= now else 'read_pending'}
        # Persist attempts, including failures, so repeated resumes in weak networks stay cheap.
        partial = (section == 'sources' and previous.get('outcome') == 'ok'
                   and previous.get('snapshot', {}).get('metadata_pending', 0) > 0)
        changed = event == 'source-changed' and (section != 'sources' or not saved.get('changed_commit')
                  or saved['changed_commit'] != previous.get('attempted_changed_commit'))
        due = changed or partial or not previous or elapsed < 0 or elapsed >= REFRESH_TTL_SECONDS
        if offline or not due:
            return {'subscription': name, 'refresh_due': due, 'cached': previous.get('snapshot'),
                    'provider_calls': 0, 'model_calls': 0, 'offline': offline,
                    'last_outcome': previous.get('outcome', 'not_checked')}
        attempt = uuid.uuid4().hex
        saved['refresh'] = {**previous, 'last_attempt': now, 'event': event, 'outcome': 'read_pending', 'attempt_id': attempt}
        if lock_deadline is not None:
            saved['refresh']['worker_deadline_at'] = time.time() + max(0, lock_deadline - time.monotonic())
        else:
            saved['refresh'].pop('worker_deadline_at', None)
        if event == 'source-changed' and saved.get('changed_commit'):
            saved['refresh']['attempted_changed_commit'] = saved['changed_commit']
        _write(store_root() / 'index.json', index)
    return {'subscription': name, 'started': True, 'attempt_id': attempt, 'model_calls': 0}


def fail_refresh(name: str, attempt_id: str, error_type: str, *, lock_timeout=None, lock_deadline=None, owner_nonce=None) -> dict:
    with sources.store_lock(timeout=lock_timeout, deadline=lock_deadline, owner_nonce=owner_nonce, recover_stale=owner_nonce is None):
        index = _index(); section = 'sources' if name in index.get('sources', {}) else 'subscriptions'
        state = index[section][name]['refresh']
        if state.get('attempt_id') != attempt_id:
            return {'subscription': name, 'outcome': 'stale_attempt', 'model_calls': 0}
        if state['outcome'] == 'read_pending':
            state.update(outcome='unavailable', error_type=error_type)
            _write(store_root() / 'index.json', index)
        return {'subscription': name, 'refreshed': state['outcome'] == 'ok', 'outcome': state['outcome'],
                'cached': state.get('snapshot'), 'snapshot': state.get('snapshot'), 'retry_after_seconds': REFRESH_TTL_SECONDS,
                'error_type': state.get('error_type'), 'model_calls': 0, 'mutation_calls': 0}


def perform_refresh(name: str, attempt_id: str, *, worker_pid: int | None = None) -> dict:
    if worker_pid is not None and worker_pid != os.getpid(): raise ValueError('Refresh worker PID differs from this process')
    owner_nonce = attempt_id if worker_pid is not None else None
    index = _index(); section = 'sources' if name in index.get('sources', {}) else 'subscriptions'
    state = index[section][name]['refresh']
    if state.get('attempt_id') != attempt_id or state.get('outcome') != 'read_pending':
        return {'subscription': name, 'outcome': 'stale_attempt', 'model_calls': 0}
    try:
        snapshot = updates(name, attempt_id=attempt_id, owner_nonce=owner_nonce)
    except (ValueError, OSError) as error:
        return fail_refresh(name, attempt_id, type(error).__name__, owner_nonce=owner_nonce)
    with sources.store_lock(owner_nonce=owner_nonce, recover_stale=owner_nonce is None):
        index = _index(); state = index[section][name]['refresh']
        if state.get('attempt_id') != attempt_id or state.get('outcome') != 'read_pending':
            return {'subscription': name, 'outcome': 'stale_attempt', 'model_calls': 0}
        incomplete_read = snapshot.get('read_outcome') == 'partial_unavailable'
        state.update(outcome='unavailable' if incomplete_read else 'ok', snapshot=snapshot)
        if not incomplete_read: state['last_success'] = time.time()
        state.pop('error_type', None); _write(store_root() / 'index.json', index)
    return {'subscription': name, 'refreshed': not incomplete_read, 'outcome': 'unavailable' if incomplete_read else 'ok', 'snapshot': snapshot,
            'model_calls': 0, 'mutation_calls': 0, 'automatically_installed': False}


def refresh(name: str, event: str, *, offline=False) -> dict:
    ticket = begin_refresh(name, event, offline=offline)
    return perform_refresh(name, ticket['attempt_id']) if ticket.get('started') else ticket


def recommend(query: str = '', *, environment=None, hardware=None, limit=5) -> dict:
    """Compose existing local topic and K-Dense projections without a second index."""
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError('Read between 1 and 10 relevant skill summaries')
    local = search(query, environment=environment, hardware=hardware, limit=10)
    import kdense_index
    external = kdense_index.recommend(query, limit=10)
    matches = []
    for row in local['skills']:
        words = set(re.findall(r'[\w-]+', query.lower()))
        overlap = words & set(re.findall(r'[\w-]+', ' '.join([row['title'], row['topic'], *row['tags'], *row['conditions']]).lower()))
        matches.append({'name': row['id'], 'reference': row['reference'], 'description': row['title'],
                        'score': round(len(overlap) / max(1, len(words)), 3), 'shared': len(overlap),
                        'matchedOn': sorted(overlap)[:6], 'source': 'relax-topic-skills',
                        'applicability': row['applicability'],
                        'evidence_scope': 'reviewed_publisher_assertions' if row.get('origin') or any(item['kind'] == 'public-skill' for item in row['evidence']) else 'locally_bound_reviewed_evidence',
                        'conditions': row['conditions'], 'relations': row['relation_checks']})
    for row in external.get('matches', []):
        matches.append({**row, 'source': 'kdense-cache', 'applicability': 'requires_confirmation',
                        'evidence_scope': 'external_method_not_locally_validated'})
    import public_skill_sources
    matches.extend(public_skill_sources.summaries(query, environment=environment, hardware=hardware))
    context_order = {'matching_declared_context': 0, 'requires_confirmation': 1, 'condition_mismatch': 2}
    evidence_order = {'locally_bound_reviewed_evidence': 0, 'reviewed_publisher_assertions': 1,
                      'unreviewed_public_metadata': 2, 'external_method_not_locally_validated': 3}
    matches.sort(key=lambda row: (context_order[row['applicability']], evidence_order[row['evidence_scope']],
                                 -row['score'], row['source'] != 'relax-topic-skills', row['name']))
    index = _index(); now = time.time()
    due = [name for name, value in {**index.get('subscriptions', {}), **index.get('sources', {})}.items()
           if not 0 <= now - value.get('refresh', {}).get('last_attempt', 0) < REFRESH_TTL_SECONDS]
    public_count = sum(len(value.get('refresh', {}).get('snapshot', {}).get('entries', [])) for value in index.get('sources', {}).values())
    return {'available': bool(matches), 'source': 'relax-topic-skills+relax-public-directory+kdense-cache' if index.get('sources') else 'relax-topic-skills+kdense-cache', 'network': 'not used',
            'indexSize': len(index['entries']) + public_count + external.get('indexSize', 0), 'matches': matches[:limit],
            'closest': external.get('closest', [])[:3] if not matches else [],
            'upstreamCommit': external.get('upstreamCommit'), 'indexMayBeStale': external.get('indexMayBeStale'),
            'whyNoMatch': external.get('whyNoMatch') if not matches else None,
            'ranking_order': ['declared_applicability', 'evidence_scope', 'lexical_relevance', 'source_tiebreak'],
            'refresh_due': due[:10], 'note': 'Source preference cannot override context mismatch or evidence limits.'}


def _import_payload(bundle):
    if (not isinstance(bundle, dict) or set(bundle) != {'schema', 'reference', 'experience', 'skill', 'audit'}
            or bundle['schema'] != 'topic-skill-bundle/v1'):
        raise ValueError('Unknown topic bundle schema')
    _safe(bundle)
    identifier, revision = _parts(bundle['reference'])
    payload = bundle['experience']; audit_record = bundle['audit']
    fields = {'id', 'title', 'topic', 'method', 'root_cause', 'conditions', 'counterexamples', 'tags', 'environment', 'hardware', 'evidence', 'relations'}
    if (not isinstance(payload, dict) or set(payload) != fields or payload['id'] != identifier
            or not isinstance(audit_record, dict) or audit_record.get('content_sha256') != _hash(payload)):
        raise ValueError('Publisher audit does not bind the shared skill payload')
    for key in ('id', 'title', 'topic', 'method', 'root_cause'):
        _text(payload[key], key)
    if not ID.fullmatch(payload['topic']):
        raise ValueError('Invalid imported topic slug')
    for key in ('conditions', 'counterexamples', 'tags', 'hardware'):
        _strings(payload[key], key)
    if not payload['conditions'] or not isinstance(payload['environment'], dict) or len(payload['environment']) > 32:
        raise ValueError('Imported applicability conditions are missing')
    for key, version in payload['environment'].items():
        _text(key, 'dependency', 80); _text(version, 'version', 120)
    if not isinstance(payload['evidence'], list) or not 1 <= len(payload['evidence']) <= 16:
        raise ValueError('Imported evidence references are required')
    for entry in payload['evidence']:
        if not isinstance(entry, dict):
            raise ValueError('Imported evidence must be an object')
        expected = ({'kind', 'id', 'sha256'} if entry.get('kind') == 'source' else
                    {'kind', 'competition', 'ref', 'receipt_sha256', 'review_sha256'} if entry.get('kind') == 'run' else
                    {'kind', 'repo', 'commit', 'native_name', 'skill_sha256', 'witness_sha256'} if entry.get('kind') == 'public-skill' else set())
        if set(entry) != expected or not expected:
            raise ValueError('Malformed imported evidence reference')
        for key in expected - {'kind'}:
            _text(entry[key], 'evidence reference', 500)
            if key.endswith('sha256') and not re.fullmatch(r'[0-9a-f]{64}', entry[key]):
                raise ValueError('Imported evidence must pin canonical SHA256 witnesses')
    if not isinstance(payload['relations'], list) or len(payload['relations']) > 16:
        raise ValueError('Imported relations exceed their bounded schema')
    for relation in payload['relations']:
        if not isinstance(relation, dict) or set(relation) != {'kind', 'target', 'condition'} or relation['kind'] not in RELATIONS:
            raise ValueError('Malformed imported relation')
        _parts(relation['target']); _text(relation['condition'], 'relation condition', 500)
    if not isinstance(bundle['skill'], str) or len(bundle['skill'].encode()) > 65536:
        raise ValueError('Imported skill body exceeds its bound')
    for key in ('reviewer', 'findings', 'applicability'):
        _text(audit_record.get(key), 'publisher audit ' + key)
    return identifier, revision, payload


def pull(name: str, reference: str, expected_revision: int, *, offline=False) -> dict:
    """Import exact bytes into quarantine; review and selection remain separate."""
    saved = _index().get('subscriptions', {}).get(name)
    if saved is None:
        raise ValueError('Subscribe to an exact private catalogue source first')
    identifier, revision = _parts(reference)
    if identifier != _parts(saved['reference'])[0]:
        raise ValueError('Requested skill differs from the selected subscription')
    archive = _archive(saved['repo'], saved['branch'])
    if offline:
        if reference != saved['reference']:
            raise ValueError('Offline import is limited to the already pinned archive reference')
        entry = saved['entry']
    else:
        catalog, unused = _catalog(archive)
        entry = next((row for row in catalog['entries'] if row['reference'] == reference), None)
        if entry is None:
            raise ValueError('Requested exact shared revision is not in the catalogue')
    result = archive.hydrate(entry['archive'], offline=offline)
    if not result.get('ok'):
        return result
    raw = Path(result['cache_path']).read_bytes()
    if len(raw) > 128 * 1024 or hashlib.sha256(raw).hexdigest() != entry['archive']['sha256']:
        raise ValueError('Shared topic bytes exceed or differ from their exact archive witness')
    bundle = json.loads(raw); actual_id, actual_revision, payload = _import_payload(bundle)
    if (actual_id != identifier or actual_revision != revision or _hash(payload) != entry['content_sha256']):
        raise ValueError('Shared catalogue does not bind this exact topic revision')
    origin = {'repo': archive.repo, 'branch': archive.branch, 'archive': entry['archive'],
              'publisher_audit_sha256': _hash(bundle['audit'])}
    with sources.store_lock():
        index = _index(); existing = next((row for row in index['entries'] if row['reference'] == reference), None)
        if existing:
            if existing['content_sha256'] != entry['content_sha256'] or existing.get('origin') != origin:
                raise ValueError('Local id@revision collision; do not overwrite another source')
            return {'imported': False, 'deduplicated': True, 'reference': reference}
        latest = max((row['revision'] for row in index['entries'] if row['id'] == identifier), default=0)
        if type(expected_revision) is not int or expected_revision != latest:
            raise ValueError('Local skill history changed; reread before importing')
        directory = _directory(reference); directory.mkdir(parents=True, exist_ok=False)
        _write(directory / 'skill.json', payload)
        (directory / 'SKILL.md').write_bytes(bundle['skill'].encode('utf-8'))
        _write(directory / 'publisher-audit.json', bundle['audit'])
        row = {key: payload[key] for key in ('id', 'title', 'topic', 'tags', 'environment', 'hardware', 'conditions', 'evidence', 'relations')}
        row.update(reference=reference, revision=revision, content_sha256=_hash(payload),
                   skill_sha256=hashlib.sha256(bundle['skill'].encode()).hexdigest(), status='candidate', origin=origin)
        index['entries'].append(row); _write(store_root() / 'index.json', index)
    return {'imported': True, 'reference': reference, 'status': 'candidate', 'executable': False,
            'original_evidence_reexecuted': False}


def select(reference: str, expected_reference: str | None) -> dict:
    with sources.store_lock():
        value = read(reference); index = _index(); identifier = value['metadata']['id']
        if value['metadata']['status'] != 'audited' or index.get('lifecycle', {}).get(reference, {}).get('status') == 'deprecated':
            raise ValueError('Only a locally reviewed, nondeprecated revision may be selected')
        selections = index.setdefault('selections', {})
        if selections.get(identifier) != expected_reference:
            raise ValueError('The selected revision changed; reread before upgrading or rolling back')
        selections[identifier] = reference; _write(store_root() / 'index.json', index)
    return {'selected': reference, 'previous': expected_reference, 'historical_evidence_rebound': False}


def deprecate(reference: str, reason: str, replacement: str | None = None) -> dict:
    with sources.store_lock():
        read(reference)
        if replacement is not None:
            if replacement == reference or read(replacement)['metadata']['status'] != 'audited':
                raise ValueError('Replacement must be another exact audited skill revision')
        entry = {'status': 'deprecated', 'reason': _text(reason, 'deprecation reason'), 'replacement': replacement}
        _safe(entry); index = _index(); lifecycle = index.setdefault('lifecycle', {})
        if reference in lifecycle and lifecycle[reference] != entry:
            raise ValueError('Deprecation history is immutable')
        lifecycle[reference] = entry; _write(store_root() / 'index.json', index)
    return {'reference': reference, **entry, 'history_deleted': False}


def _native_material(reference: str) -> tuple[str, bytes, dict]:
    value = read(reference); metadata = value['metadata']; index = _index()
    if (metadata['status'] != 'audited'
            or index.get('lifecycle', {}).get(reference, {}).get('status') == 'deprecated'
            or (metadata.get('origin') or any(entry['kind'] == 'public-skill' for entry in metadata['evidence']))
            and index.get('selections', {}).get(metadata['id']) != reference):
        raise ValueError('Export requires a locally reviewed, selected import and nondeprecated skill')
    name = _native_name(metadata['id'])
    # Host discovery sees one stable managed name, while immutable history stays in the topic store.
    text = value['skill']
    expected = '---\nname: ' + metadata['id'] + '\n'
    if (not text.startswith(expected) or '\ndescription: ' not in text.split('---\n', 2)[1]
            or len(value['experience']['title']) > 1024):
        raise ValueError('Native skill requires standard name and description frontmatter')
    body = text.replace(expected, '---\nname: ' + name + '\n', 1).encode()
    manifest = {'schema': 'relax-topic-native/v1', 'managed_name': name, 'reference': reference,
                'content_sha256': metadata['content_sha256'], 'skill_sha256': hashlib.sha256(body).hexdigest(),
                'source_skill_sha256': metadata['skill_sha256'], 'audit_sha256': metadata['audit_sha256']}
    return name, body, manifest


def _native_name(identifier: str) -> str:
    suffix = identifier if len(identifier) <= 52 else identifier[:43] + '-' + hashlib.sha256(identifier.encode()).hexdigest()[:8]
    return 'relax-topic-' + suffix


def native_status(reference: str, destination: str | None = None) -> dict:
    identifier, unused = _parts(reference); name = _native_name(identifier)
    root = Path(destination).expanduser() if destination else Path.home() / '.agents' / 'skills'
    directory = root / name
    result = {'host': 'codex', 'discovery_directory': str(root), 'managed_name': name,
              'installed': False, 'provider_calls': 0, 'model_calls': 0,
              'capabilities': {'standard_skill_md': True, 'host_load_verified': False,
                               'claude_or_minimax_execution_equivalence': False}}
    if not directory.exists():
        return result
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Managed native destination is not a normal directory')
    children = {path.name for path in directory.iterdir()}
    if children != {'SKILL.md', 'relax-source.json'} or any(path.is_symlink() for path in directory.iterdir()):
        raise ValueError('Do not overwrite an unmanaged or user-modified skill directory')
    manifest = _load(directory / 'relax-source.json'); raw = (directory / 'SKILL.md').read_bytes()
    if (not isinstance(manifest, dict) or manifest.get('schema') != 'relax-topic-native/v1' or manifest.get('managed_name') != name
            or manifest.get('skill_sha256') != hashlib.sha256(raw).hexdigest()):
        raise ValueError('Native skill no longer matches its managed source witness')
    source = read(manifest['reference'])
    canonical_body = source['skill'].replace('---\nname: ' + identifier + '\n', '---\nname: ' + name + '\n', 1).encode()
    if (source['metadata']['content_sha256'] != manifest.get('content_sha256')
            or source['metadata']['audit_sha256'] != manifest.get('audit_sha256')
            or source['metadata']['skill_sha256'] != manifest.get('source_skill_sha256')
            or raw != canonical_body):
        raise ValueError('Native manifest differs from its immutable local source')
    return {**result, 'installed': True, 'manifest': manifest}


def native_export(reference: str, destination: str, *, expected_reference: str | None = None) -> dict:
    """Export a real SKILL.md; external commands are never run during installation."""
    name, body, manifest = _native_material(reference)
    root = Path(destination).expanduser()
    # Refuse link-based redirection of a managed install, including linked parent paths.
    if any(path.is_symlink() for path in (root, *root.parents)):
        raise ValueError('Native destination must not traverse a symlink')
    root.mkdir(parents=True, exist_ok=True)
    with sources.store_lock():
        state = native_status(reference, str(root))
        current = state.get('manifest', {}).get('reference')
        if current != expected_reference:
            raise ValueError('Native selection changed; reread before installing or rolling back')
        if state.get('manifest') == manifest:
            return {**state, 'unchanged': True, 'commands_executed': 0}
        temporary = Path(tempfile.mkdtemp(prefix='.' + name + '-', dir=root))
        target = root / name; backup = temporary / 'previous'; completed = False
        try:
            (temporary / 'SKILL.md').write_bytes(body); _write(temporary / 'relax-source.json', manifest)
            if target.exists():
                target.rename(backup)
            # Stage files rather than staging arbitrary publisher-provided paths or scripts.
            try:
                target.mkdir()
                (temporary / 'SKILL.md').rename(target / 'SKILL.md')
                (temporary / 'relax-source.json').rename(target / 'relax-source.json')
                verified = native_status(reference, str(root))
                completed = True
            except Exception:
                if target.exists(): shutil.rmtree(target)
                if backup.exists(): backup.rename(target)
                raise
        finally:
            # If rollback itself fails, preserve the old files for manual recovery.
            if completed or not backup.exists(): shutil.rmtree(temporary)
    return {**verified, 'commands_executed': 0, 'historical_evidence_rebound': False}


def review_request(competition: str, ref: str) -> dict:
    import experiment_run_review
    run = next((row for row in experiment_run_review.evidence(competition) if row['ref'] == ref), None)
    if not run or not run.get('reviewDecision'):
        raise ValueError('A real terminal review must exist before experience extraction')
    directory = Path(run['progressPath']).parent
    request = {'schema': 'topic-experience-request/v1', 'competition': competition, 'ref': ref,
               'receipt_sha256': hashlib.sha256((directory / 'receipt.json').read_bytes()).hexdigest(),
               'review_sha256': hashlib.sha256((directory / 'review-decision.json').read_bytes()).hexdigest(),
               'topics': sorted(TOPICS), 'status': 'awaiting_sanitized_candidate', 'model_calls': 0}
    path = directory / 'topic-experience-request.json'
    with sources.store_lock():
        if path.exists() and _load(path) != request:
            raise ValueError('Experience request conflicts with the frozen reviewed run')
        created = not path.exists()
        if created: _write(path, request)
    return {**request, 'created': created}


def dispatch(args: dict, *, authorized_remote_write=False, authorized_local_install=False, authorized_public_publish=False) -> dict:
    action = args['action']
    if action == 'search':
        return search(args.get('query', ''), **{key: args[key] for key in ('topic', 'tags', 'environment', 'hardware', 'limit') if key in args})
    if action == 'read': return read(args['reference'])
    if action == 'recommend': return recommend(args.get('query', ''), **{key: args[key] for key in ('environment', 'hardware', 'limit') if key in args})
    if action == 'candidate': return candidate(args['candidate'], args['expected_revision'])
    if action == 'audit': return audit(args['reference'], args['reviewer'], args['findings'])
    if action == 'review-request': return review_request(args['competition'], args['ref'])
    if action == 'share': return share(args['reference'], repo=args.get('repo'), branch=args.get('branch'), authorized=authorized_remote_write)
    if action == 'subscribe': return subscribe(args['subscription'], args['reference'], repo=args.get('repo'), branch=args.get('branch'))
    if action == 'updates': return updates(args['subscription'])
    if action == 'refresh': return refresh(args['subscription'], args['event'], offline=args.get('offline', False))
    if action == 'pull': return pull(args['subscription'], args['reference'], args['expected_revision'], offline=args.get('offline', False))
    if action == 'select': return select(args['reference'], args['expected_reference'])
    if action == 'deprecate': return deprecate(args['reference'], args['reason'], args.get('replacement'))
    if action == 'native-status': return native_status(args['reference'], args.get('destination'))
    if action == 'native-export': return native_export(args['reference'], args['destination'], expected_reference=args.get('expected_reference'))
    if action == 'native-install':
        if authorized_local_install is not True:
            raise ValueError('Installing a discoverable native skill requires explicit local-install authorization')
        return native_export(args['reference'], str(Path.home() / '.agents' / 'skills'), expected_reference=args.get('expected_reference'))
    if action in {'public-prepare', 'public-publish', 'public-reconcile'}:
        import topic_skill_publication as public
        if action == 'public-prepare':
            return public.prepare(args['reference'], args['repo'], args['branch'], args['public_name'],
                                  args['reviewer'], args['findings'], args['expected_reference'])
        if action == 'public-publish': return public.publish(args['proposal'], authorized=authorized_public_publish)
        return public.reconcile(args['proposal'])
    if action in {'public-source-add', 'public-source-read'}:
        import public_skill_sources as public_sources
        if action == 'public-source-add': return public_sources.register(args['source'], args['repo'], args['branch'])
        return public_sources.read(args['source'], args['public_name'], offline=args.get('offline', False))
    raise ValueError('Unknown topic skill action')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Version, review, privately share and explicitly install bounded topic experience.')
    parser.add_argument('action', choices=('search', 'recommend', 'read', 'candidate', 'audit', 'review-request', 'share', 'subscribe', 'updates', 'refresh', 'pull', 'select', 'deprecate', 'native-export', 'native-install', 'native-status', 'public-prepare', 'public-publish', 'public-reconcile', 'public-source-add', 'public-source-read'))
    parser.add_argument('--json', required=True, help='JSON object or @path; search can use {}')
    parser.add_argument('--authorize-remote-write', action='store_true', help='Explicitly authorize a share to the already configured private repository; never grants another user access')
    parser.add_argument('--authorize-local-install', action='store_true', help='Explicitly authorize writing the managed Codex user skill directory')
    parser.add_argument('--authorize-public-publish', action='store_true', help='Explicitly authorize the exact reviewed public proposal; never changes repository access or merges a PR')
    args = parser.parse_args(argv)
    try:
        if args.json.startswith('@'):
            with Path(args.json[1:]).open('rb') as stream:
                raw = stream.read(65537)
            if len(raw) > 65536: raise ValueError('Topic request exceeds the bounded 64 KiB input')
            raw = raw.decode('utf-8-sig')
        else:
            raw = args.json
            if len(raw.encode()) > 65536: raise ValueError('Topic request exceeds the bounded 64 KiB input')
        value = json.loads(raw)
        if not isinstance(value, dict): raise ValueError('Topic arguments must be an object')
        print(json.dumps(dispatch({**value, 'action': args.action}, authorized_remote_write=args.authorize_remote_write,
                                  authorized_local_install=args.authorize_local_install,
                                  authorized_public_publish=args.authorize_public_publish), ensure_ascii=False, indent=2));return 0
    except (ValueError, OSError, KeyError) as error:
        print(str(error), file=sys.stderr);return 2


if __name__ == '__main__':
    raise SystemExit(main())
