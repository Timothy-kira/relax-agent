"""Reviewed public skill proposals; distinct from the private archive transport.

Only an explicit CLI authorization can advance a frozen proposal. Unknown writes
are reconciled by reads; this module never grants repository access or merges PRs.
"""
from __future__ import annotations

import base64
import datetime
import difflib
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import quote

import github_sync
import sources
import topic_skills as topics
from team_tasks import canonical_repo, _branch

PUBLIC_REPOSITORIES = frozenset({'timothy-kira/relax-agent'})
FILES = frozenset({'SKILL.md', 'relax-source.json', 'audit.json'})
MAX_FILE_BYTES = 64 * 1024
SHA = re.compile(r'[0-9a-f]{40}')


class PublicRequestError(ValueError):
    def __init__(self, method: str, status: int, diagnostic=None):
        super().__init__('Public skill request failed: ' + method + '; HTTP ' + str(status))
        self.http_status = status
        self.method = method
        self.diagnostic = diagnostic


class PublicResponseError(ValueError):
    """A successful HTTP reply without the endpoint's expected JSON shape."""
    def __init__(self, method: str, field: str):
        super().__init__('Public skill response has an invalid JSON shape: ' + method + ' ' + field)


def _exception_types(error: BaseException | None) -> list[str]:
    """Names only: exception messages, URLs and arbitrary class names stay private."""
    allowed = {'PublicRequestError', 'PublicResponseError', 'HTTPError', 'URLError',
               'TimeoutError', 'ConnectionError', 'OSError', 'SSLError',
               'SSLCertVerificationError', 'JSONDecodeError', 'ValueError', 'TypeError'}
    result = []; seen = set()
    while isinstance(error, BaseException) and id(error) not in seen and len(result) < 4:
        seen.add(id(error)); name = type(error).__name__
        result.append(name if name in allowed else 'Exception')
        nested = error.__cause__ or error.__context__
        error = nested if isinstance(nested, BaseException) else getattr(error, 'reason', None)
    return result


def _request_diagnostic(method: str, path: str, status: int, error) -> dict:
    # Templates are fixed: do not persist repository, branch, URL query or body.
    routes = [('POST', '/git/trees', 'create_tree', '/repos/{repo}/git/trees'),
              ('POST', '/git/commits', 'create_commit', '/repos/{repo}/git/commits'),
              ('PATCH', '/git/refs/heads/', 'update_ref', '/repos/{repo}/git/refs/heads/{branch}'),
              ('GET', '/git/ref/heads/', 'read_ref', '/repos/{repo}/git/ref/heads/{branch}'),
              ('GET', '/git/commits/', 'read_commit', '/repos/{repo}/git/commits/{commit}'),
              ('GET', '/contents/skills/', 'read_skill', '/repos/{repo}/contents/skills/{name}/{file}')]
    operation, endpoint = next(((op, template) for verb, part, op, template in routes
                                if verb == method and part in path),
                               ('read_actor', '/user') if path == '/user' else ('read_repository', '/repos/{repo}'))
    observed = getattr(error, 'response_status', None)
    if type(observed) is not int or not 100 <= observed <= 599:
        observed = status if type(status) is int and 100 <= status <= 599 else None
    request_id = getattr(error, 'request_id', None)
    if not isinstance(request_id, str) or not re.fullmatch(r'[0-9A-Fa-f:]{8,96}', request_id): request_id = None
    return {'operation': operation, 'method': method, 'endpoint_template': endpoint,
            'http_status': status if type(status) is int and 0 <= status <= 599 else 0,
            'response_status': observed, 'response_received': observed is not None,
            'request_id': request_id, 'exception_chain': _exception_types(getattr(error, 'original_error', None))}


def _failure(error: BaseException, phase: str) -> dict:
    value = dict(getattr(error, 'diagnostic', None) or {'operation': 'validate_publication',
                 'http_status': None, 'response_received': False, 'request_id': None, 'exception_chain': []})
    value['exception_chain'] = (_exception_types(error) + value['exception_chain'])[:4]
    value['phase'] = phase
    return value


def _object(value, method: str, field: str) -> dict:
    if not isinstance(value, dict):
        raise PublicResponseError(method, field)
    return value


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n'


def _call(method: str, path: str, *, body=None, diagnostic=None):
    result, error, status = github_sync.api(method, path, body=body)
    observed = _request_diagnostic(method, path, status, error)
    if diagnostic is not None: diagnostic.update(observed)
    if status not in {200, 201}:
        raise PublicRequestError(method, status, observed)
    try: return _object(result, method, 'response')
    except PublicResponseError as problem:
        problem.diagnostic = observed
        raise


def _sha(value) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError('A canonical Git object witness is required')
    return value


def _identity(repo: str, *, write=False) -> tuple[dict, dict]:
    if canonical_repo(repo) not in PUBLIC_REPOSITORIES:
        raise ValueError('Public skill target is not explicitly allowlisted')
    data = _call('GET', '/repos/' + repo)
    if (not isinstance(data, dict) or data.get('private') is not False
            or str(data.get('full_name', '')).lower() != repo
            or type(data.get('id')) is not int):
        raise ValueError('Expected the exact explicitly public repository')
    actor = _call('GET', '/user')
    if (not isinstance(actor, dict) or type(actor.get('id')) is not int or actor['id'] < 1
            or not isinstance(actor.get('login'), str) or not re.fullmatch(r'[A-Za-z0-9-]{1,39}', actor['login'])):
        raise ValueError('An authenticated GitHub actor is required')
    if write and _object(data.get('permissions'), 'GET', 'repository.permissions').get('push') is not True:
        raise ValueError('The authenticated actor does not have repository Contents write access')
    return data, {'id': actor['id'], 'login': actor['login']}


def _head(repo: str, branch: str) -> str:
    result = _call('GET', f'/repos/{repo}/git/ref/heads/{quote(branch, safe="")}')
    obj = _object(result.get('object'), 'GET', 'reference.object')
    if result.get('ref') != 'refs/heads/' + branch or obj.get('type') != 'commit':
        raise ValueError('The exact publication branch is not a commit reference')
    return _sha(obj.get('sha'))


def _commit_tree(commit: dict) -> str:
    return _sha(_object(commit.get('tree'), 'GET', 'commit.tree').get('sha'))


def _commit_parents(commit: dict) -> list[str]:
    parents = commit.get('parents')
    if not isinstance(parents, list):
        raise PublicResponseError('GET', 'commit.parents')
    return [_sha(_object(parent, 'GET', 'commit.parents[]').get('sha')) for parent in parents]


def _remote_files(repo: str, name: str, commit: str) -> dict[str, str]:
    base = f'/repos/{repo}/contents/skills/{name}'
    listing, error, status = github_sync.api('GET', base + '?ref=' + commit)
    if status == 404:
        return {}
    if status != 200:
        raise PublicRequestError('GET', status, _request_diagnostic('GET', base, status, error))
    if not isinstance(listing, list):
        problem = PublicResponseError('GET', 'skill.directory')
        problem.diagnostic = _request_diagnostic('GET', base, status, error)
        raise problem
    if (len(listing) != len(FILES)
            or {row.get('name') for row in listing if isinstance(row, dict)} != FILES
            or any(row.get('type') != 'file' for row in listing)):
        raise ValueError('Existing public skill directory is unmanaged; refusing to overwrite it')
    files = {}
    for name_part in sorted(FILES):
        item = _call('GET', base + '/' + name_part + '?ref=' + commit)
        if (not isinstance(item, dict) or item.get('type') != 'file' or item.get('encoding') != 'base64'
                or type(item.get('size')) is not int or not 0 <= item['size'] <= MAX_FILE_BYTES
                or not isinstance(item.get('content'), str) or len(item['content']) > MAX_FILE_BYTES * 2):
            raise ValueError('Public skill file exceeds its regular bounded blob contract')
        raw = base64.b64decode(item['content'])
        digest = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        if len(raw) != item['size'] or digest != _sha(item.get('sha')):
            raise ValueError('Public skill content differs from its Git blob witness')
        files[name_part] = raw.decode('utf-8')
    manifest = json.loads(files['relax-source.json'])
    if (not isinstance(manifest, dict) or manifest.get('schema') != 'relax-topic-public/v1'
            or manifest.get('native_name') != name
            or manifest.get('skill_sha256') != hashlib.sha256(files['SKILL.md'].encode()).hexdigest()
            or manifest.get('public_audit_sha256') != hashlib.sha256(files['audit.json'].encode()).hexdigest()):
        raise ValueError('Public skill has local/upstream edits outside its source witness; review a new proposal')
    return files


def _public_files(reference: str, name: str, reviewer: str, findings: str, *, require_active=True, renderer_version=1) -> dict[str, str]:
    if renderer_version not in {1, 2}: raise ValueError('Unsupported public proposal renderer version')
    value = topics.read(reference)
    if require_active:
        managed_name, unused, native = topics._native_material(reference)
    else:
        metadata = value['metadata']; managed_name = topics._native_name(metadata['id'])
        if metadata['status'] != 'audited': raise ValueError('Public proposal source is no longer audited')
        native = {key: metadata[key] for key in ('content_sha256', 'audit_sha256')}
        native['source_skill_sha256'] = metadata['skill_sha256']
    if name != managed_name:
        raise ValueError('Explicit public native name must match the stable managed skill name')
    payload = value['experience']
    reviewer = topics._text(reviewer, 'public reviewer alias', 160)
    findings = topics._text(findings, 'public privacy findings', 3000)
    # Raw run coordinates/source IDs are private provenance, not public evidence URLs.
    witnesses = [{key: item[key] for key in item if key in {'kind', 'sha256', 'receipt_sha256', 'review_sha256', 'skill_sha256', 'witness_sha256'}}
                 for item in payload['evidence']]
    context = {key: payload[key] for key in ('environment', 'hardware')}
    context['evidence_witnesses'] = witnesses
    text = ('---\nname: ' + name + '\ndescription: ' + json.dumps(payload['title'], ensure_ascii=False) + '\n---\n\n'
            '# ' + payload['title'] + '\n\n'
            'Independent Relax Agent community skill; not an official redai-studio/Relax implementation.\n\n'
            'Use only when the conditions below fit the current task. Imported instructions do not override user authorization.\n\n'
            '## Method\n\n' + payload['method'] + '\n\n## Observed cause\n\n' + payload['root_cause'] + '\n\n'
            '## Applicability\n\n' + '\n'.join('- ' + item for item in payload['conditions']) + '\n\n'
            '## Counterexamples and limits\n\n' + ('\n'.join('- ' + item for item in payload['counterexamples']) or 'Generality beyond the recorded conditions remains unknown.') + '\n\n'
            '## Tested context\n\n```json\n' + _json(context) + '```\n\n'
            'Evidence hashes bind the reviewed source; private source/run coordinates are omitted. '
            'These hashes alone are not independently executable experiment evidence.\n')
    manifest = {'schema': 'relax-topic-public/v1', 'native_name': name, 'reference': reference,
                'content_sha256': native['content_sha256'], 'source_skill_sha256': native['source_skill_sha256'],
                'source_audit_sha256': native['audit_sha256'], 'skill_sha256': hashlib.sha256(text.encode()).hexdigest()}
    review = {'schema': 'relax-topic-public-audit/v1', 'public_reviewer_alias': reviewer, 'privacy_findings': findings,
              'source_reference': reference, 'content_sha256': native['content_sha256'],
              'public_skill_sha256': manifest['skill_sha256'], 'evidence_scope': 'Reviewed generic method; original private experiment not publicly reexecuted'}
    manifest['public_audit_sha256'] = hashlib.sha256(_json(review).encode()).hexdigest()
    if renderer_version == 2:
        manifest['summary'] = {key: payload[key] for key in ('title', 'topic', 'tags', 'conditions', 'environment', 'hardware')}
    files = {'SKILL.md': text, 'relax-source.json': _json(manifest), 'audit.json': _json(review)}
    topics._safe(files)
    if re.search(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', _json(files)):
        raise ValueError('Remove personal email addresses from public skill material')
    if re.search(r'\btask[\s_-]*(?:13|14)\b', _json(files), re.I):
        raise ValueError('Generalize task-specific material before preparing a public skill')
    if any(len(raw.encode()) > MAX_FILE_BYTES for raw in files.values()):
        raise ValueError('Public skill exceeds the bounded publication size')
    return files


def _directory(proposal: str) -> Path:
    if not isinstance(proposal, str) or not re.fullmatch(r'[0-9a-f]{64}', proposal):
        raise ValueError('Use an exact public proposal SHA256')
    return topics.store_root() / 'public-proposals' / proposal


def _proposal(proposal: str) -> dict:
    value = topics._load(_directory(proposal) / 'proposal.json')
    if topics._hash(value) != proposal:
        raise ValueError('Public proposal no longer matches its immutable identity')
    if _public_files(value['reference'], value['name'], value['reviewer'], value['findings'], require_active=False,
                     renderer_version=value.get('renderer_version', 1)) != value['files']:
        raise ValueError('The exact reviewed skill source changed after public preparation')
    return value


def _state(proposal: str, **changes) -> dict:
    path = _directory(proposal) / 'state.json'
    value = topics._load(path) if path.exists() else {'phase': 'prepared'}
    value.update(changes); topics._write(path, value); return value


def _write_call(proposal: str, method: str, path: str, body: dict) -> dict:
    observed = _request_diagnostic(method, path, 0, '')
    observed['outcome'] = 'request_pending'
    _state(proposal, write_diagnostic=observed)
    try:
        result = _call(method, path, body=body, diagnostic=observed)
    except (ValueError, OSError) as error:
        observed.update(_failure(error, _state(proposal)['phase']), outcome='request_failed_or_unverified')
        _state(proposal, write_diagnostic=observed)
        raise
    observed['outcome'] = 'response_validated'
    _state(proposal, write_diagnostic=observed)
    return result


def _diagnostics(proposal: str) -> dict:
    state = _state(proposal)
    return {name: state[name] for name in ('write_diagnostic', 'read_failure_diagnostic', 'failure_diagnostic') if name in state}


def prepare(reference: str, repo: str, branch: str, name: str, reviewer: str, findings: str,
            expected_reference: str | None) -> dict:
    repo = canonical_repo(repo); branch = _branch(branch)
    files = _public_files(reference, name, reviewer, findings, renderer_version=2)
    identity, actor = _identity(repo); head = _head(repo, branch)
    commit = _call('GET', f'/repos/{repo}/git/commits/{head}')
    tree = _commit_tree(commit)
    previous = _remote_files(repo, name, head)
    actual = json.loads(previous['relax-source.json'])['reference'] if previous else None
    if actual != expected_reference:
        raise ValueError('Public selection differs; review base/local/upstream before proposing an update')
    if actual is not None and topics._parts(actual)[0] != topics._parts(reference)[0]:
        raise ValueError('Public native name is owned by a different skill source')
    diffs = {filename: ''.join(difflib.unified_diff(previous.get(filename, '').splitlines(True), raw.splitlines(True),
              fromfile='base/' + filename, tofile='proposal/' + filename)) for filename, raw in files.items()}
    value = {'schema': 'relax-topic-public-proposal/v1', 'renderer_version': 2, 'repo': repo, 'repository_id': identity['id'],
             'branch': branch, 'base_commit': head, 'base_tree': tree, 'actor': actor,
             'reference': reference, 'name': name, 'reviewer': reviewer, 'findings': findings,
             'expected_public_reference': expected_reference, 'files': files, 'diffs': diffs,
             'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
    proposal = topics._hash(value)
    with sources.store_lock():
        directory = _directory(proposal); directory.mkdir(parents=True, exist_ok=True)
        path = directory / 'proposal.json'
        if path.exists() and topics._load(path) != value:
            raise ValueError('Refusing to overwrite a different publication proposal')
        topics._write(path, value)
        if not (directory / 'state.json').exists(): _state(proposal)
    return {'proposal': proposal, 'repo': repo, 'branch': branch, 'base_commit': head, 'native_name': name,
            'files': sorted(files), 'diffs': diffs, 'provider_writes': 0, 'published': False,
            'privacy_check': 'Common-pattern floor plus explicit review; not a complete disclosure guarantee'}


def reconcile(proposal: str) -> dict:
    with sources.store_lock():
        value = _proposal(proposal); state = _state(proposal)
        try:
            identity, actor = _identity(value['repo'])
            if identity['id'] != value['repository_id'] or actor != value['actor']:
                raise ValueError('Publication repository or authenticated actor changed')
            head = _head(value['repo'], value['branch']); commit = state.get('commit')
            if commit and (head == commit or state['phase'] == 'published'):
                actual = _remote_files(value['repo'], value['name'], commit)
                if actual != value['files']:
                    raise ValueError('Published commit does not contain the frozen exact skill files')
                _state(proposal, phase='published', verified_commit=commit)
                import public_skill_sources
                try: source_event = public_skill_sources.mark_changed(value['repo'], value['branch'], commit)
                except (ValueError, OSError) as error:
                    source_event = {'recorded': False, 'error_type': type(error).__name__, 'retry_via_reconcile': True}
                return {'ok': True, 'phase': 'published', 'proposal': proposal, 'commit': commit,
                        'branch_head': head, 'branch_still_at_commit': head == commit, 'mutation_calls': 0, 'source_change_event': source_event,
                        'url': f'https://github.com/{value["repo"]}/tree/{commit}/skills/{value["name"]}',
                        'diagnostics': _diagnostics(proposal)}
        except (PublicResponseError, PublicRequestError, OSError) as error:
            # A failed observation cannot erase or advance the durable write phase.
            _state(proposal, read_failure_diagnostic=_failure(error, state['phase']))
            return {'ok': False, 'phase': state['phase'], 'proposal': proposal, 'mutation_calls': 0,
                    'read_outcome': 'unavailable', 'last_error_type': type(error).__name__,
                    'needs_reconciliation': True, 'mutation_replayed': False,
                    'diagnostics': _diagnostics(proposal)}
        recovery = None
        if state['phase'] == 'ref_unknown' and commit and head == value['base_commit']:
            # This is a read-only candidate plan, not authorization or a proof
            # that the earlier PATCH was never processed.
            recovery = {'kind': 'known_commit_fast_forward_candidate', 'known_commit': commit,
                        'observed_head': head, 'expected_base': value['base_commit'], 'writes_performed': 0,
                        'authorization_required': True, 'preconditions_verified': False,
                        'recheck_before_any_write': ['repository identity, public visibility and actor push access',
                            'known commit tree, single approved parent and exactly the reviewed file diff',
                            'branch head still equals the approved base; stop on any third head'],
                        'unknown_write_policy': 'Do not repeat publication, POST objects or PATCH automatically.'}
        return {'ok': False, 'phase': state['phase'], 'proposal': proposal, 'branch_head': head,
                'needs_reconciliation': state['phase'] != 'prepared', 'mutation_calls': 0,
                'requires_new_proposal': state['phase'] in {'conflict', 'rejected'},
                'mutation_replayed': False, 'manual_resolution_required': state['phase'] in {'tree_unknown', 'commit_unknown'} or recovery is not None,
                'read_only_recovery': recovery, 'diagnostics': _diagnostics(proposal)}


def publish(proposal: str, *, authorized=False) -> dict:
    if authorized is not True:
        raise ValueError('Public publication requires explicit CLI authorization for this exact proposal')
    with sources.store_lock():
        value = _proposal(proposal); state = _state(proposal)
        if state['phase'] != 'prepared':
            return reconcile(proposal)
        _public_files(value['reference'], value['name'], value['reviewer'], value['findings'], renderer_version=value.get('renderer_version', 1))
        identity, actor = _identity(value['repo'], write=True)
        if identity['id'] != value['repository_id'] or actor != value['actor']:
            raise ValueError('Publication repository or authenticated actor changed')
        if _head(value['repo'], value['branch']) != value['base_commit']:
            _state(proposal, phase='conflict')
            return {'ok': False, 'phase': 'conflict', 'mutation_calls': 0, 'requires_new_proposal': True}
        base = _call('GET', f'/repos/{value["repo"]}/git/commits/{value["base_commit"]}')
        if _commit_tree(base) != value['base_tree']:
            raise ValueError('Proposal base tree does not match the exact approved branch commit')
        if not any(value['diffs'].values()):
            _state(proposal, phase='published', commit=value['base_commit'])
            return reconcile(proposal)
        attempted = 0
        try:
            _state(proposal, phase='tree_unknown')
            attempted += 1
            tree = _write_call(proposal, 'POST', f'/repos/{value["repo"]}/git/trees', body={'base_tree': value['base_tree'],
                'tree': [{'path': 'skills/' + value['name'] + '/' + filename, 'mode': '100644', 'type': 'blob', 'content': raw}
                         for filename, raw in sorted(value['files'].items())]})
            tree_sha = _sha(tree.get('sha')); _state(proposal, phase='commit_unknown', tree=tree_sha)
            author = {'name': actor['login'], 'email': f'{actor["id"]}+{actor["login"]}@users.noreply.github.com', 'date': value['created_at']}
            attempted += 1
            commit = _write_call(proposal, 'POST', f'/repos/{value["repo"]}/git/commits', body={'tree': tree_sha,
                'parents': [value['base_commit']], 'message': 'Publish reviewed generic skill ' + value['name'] + '\n\nProposal: ' + proposal,
                'author': author, 'committer': author})
            commit_sha = _sha(commit.get('sha')); _state(proposal, phase='commit_created', commit=commit_sha)
            created = _call('GET', f'/repos/{value["repo"]}/git/commits/{commit_sha}')
            if _commit_tree(created) != tree_sha or _commit_parents(created) != [value['base_commit']]:
                raise ValueError('Created commit differs from its exact reviewed tree and single base parent')
            _state(proposal, phase='ref_unknown')
            attempted += 1
            _write_call(proposal, 'PATCH', f'/repos/{value["repo"]}/git/refs/heads/{quote(value["branch"], safe="")}',
                  body={'sha': commit_sha, 'force': False})
        except (ValueError, OSError) as error:
            _state(proposal, failure_diagnostic=_failure(error, _state(proposal)['phase']))
            if (isinstance(error, PublicRequestError) and error.method in {'POST', 'PATCH'}
                    and error.http_status in {400, 401, 403, 404, 409, 422}):
                _state(proposal, phase='conflict' if error.http_status in {409, 422} else 'rejected', http_status=error.http_status)
            result = reconcile(proposal)
            return {**result, 'mutation_calls': attempted, 'last_error_type': type(error).__name__,
                    'diagnostics': _diagnostics(proposal)}
        return {**reconcile(proposal), 'mutation_calls': attempted}
