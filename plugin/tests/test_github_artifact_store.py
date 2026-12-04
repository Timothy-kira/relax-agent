"""Private archive behavior with real store code and isolated GitHub I/O."""
from contextlib import redirect_stdout
import base64
import copy
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlparse
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import github_artifact_store as archive

REPO = 'example/private-store'
SOURCE_VERSION = 'a' * 40


def blob_sha(raw):
    return hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()


class FakeGitHub:
    def __init__(self):
        self.private = True
        self.offline = False
        self.calls = []
        self.objects = {}
        self.blobs = {}
        self.release = None
        self.assets = {}
        self.lose_git_reply = False
        self.drop_git_write = False
        self.lose_release_reply = False

    def __call__(self, method, path, *, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if self.offline:
            return None, 'offline', 0
        if path == f'/repos/{REPO}':
            return {'id': 42, 'full_name': REPO, 'private': self.private}, '', 200
        if path == '/user':
            return {'login': 'alice'}, '', 200
        if '/contents/' in path:
            relative = path.split('/contents/', 1)[1].split('?', 1)[0]
            if method == 'GET':
                item = self.objects.get(relative)
                return (copy.deepcopy(item), '', 200) if item else (None, 'absent', 404)
            if method == 'PUT':
                raw = base64.b64decode(body['content'])
                sha = blob_sha(raw)
                item = {'sha': sha, 'size': len(raw)}
                if not self.drop_git_write:
                    self.objects[relative] = item
                    self.blobs[sha] = raw
                if self.lose_git_reply:
                    return None, 'reply lost', 0
                return {'content': item, 'commit': {'sha': 'b' * 40}}, '', 201
        if path == f'/repos/{REPO}/releases/tags/{archive.RELEASE_TAG}':
            return (copy.deepcopy(self.release), '', 200) if self.release else (None, 'absent', 404)
        if path == f'/repos/{REPO}/releases' and method == 'POST':
            self.release = {'id': 7, 'tag_name': body['tag_name']}
            if self.lose_release_reply:
                return None, 'reply lost', 0
            return copy.deepcopy(self.release), '', 201
        if path.startswith(f'/repos/{REPO}/releases/7/assets?'):
            return [copy.deepcopy(item['meta']) for item in self.assets.values()], '', 200
        raise AssertionError('Unexpected fake API route: ' + method + ' ' + path)

    def writes(self):
        return [row for row in self.calls if row[0] in {'POST', 'PUT', 'PATCH', 'DELETE'}]


class FakeTransfer:
    def __init__(self, api):
        self.api = api
        self.uploads = 0
        self.downloads = 0
        self.lose_reply = False
        self.corrupt = False

    def upload(self, repo, release_id, path, name):
        self.uploads += 1
        raw = path.read_bytes()
        identifier = len(self.api.assets) + 100
        metadata = {'id': identifier, 'state': 'uploaded', 'name': name, 'size': len(raw),
                    'digest': 'sha256:' + hashlib.sha256(raw).hexdigest()}
        self.api.assets[identifier] = {'meta': metadata, 'data': raw}
        return (None, 'reply lost', 0) if self.lose_reply else (copy.deepcopy(metadata), '', 201)

    def download(self, repo, asset_id, destination, expected_size):
        self.downloads += 1
        raw = self.api.assets[asset_id]['data']
        destination.write(b'x' * len(raw) if self.corrupt else raw)

    def download_blob(self, repo, sha, destination, expected_size):
        self.downloads += 1
        raw = self.api.blobs[sha]
        destination.write(b'x' * len(raw) if self.corrupt else raw)


class GitHubArchiveTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.api = FakeGitHub()
        self.transfer = FakeTransfer(self.api)
        self.store = archive.GitHubArchive(REPO, root=self.home, api=self.api, transfer=self.transfer)
        self.store.configure(actor='alice', authorized=True)
        self.source = self.home / 'reviewed-method.txt'
        self.source.write_bytes(b'verified local method\n')

    def put(self, **options):
        values = {'kind': 'topic_skill', 'revision': 'environment@1', 'source_version': SOURCE_VERSION,
                  'authorized': True, 'content_reviewed': True}
        values.update(options)
        return self.store.archive_file(self.source, **values)

    def test_status_and_import_are_local_only(self):
        self.api.calls.clear()
        state = self.store.status()
        self.assertEqual(state['provider_calls'], 0)
        self.assertEqual(state['model_calls'], 0)
        self.assertEqual(self.api.calls, [])

    def test_native_archive_cli_routes_to_real_local_status(self):
        import kaggle_cli
        stream = io.StringIO()
        with mock.patch.object(archive.github_sync, 'api', side_effect=AssertionError('status must stay offline')):
            with redirect_stdout(stream):
                code = kaggle_cli.main(['archive', 'status', '--repo', REPO, '--root', str(self.home)])
        result = json.loads(stream.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(result['configured'])
        self.assertEqual(result['provider_calls'], 0)

    def test_saved_archive_discovery_is_local_and_does_not_export_unknown_fields(self):
        self.api.calls.clear()
        result = archive.configured_archives(self.home)
        self.assertEqual(result['selected']['repo'], REPO)
        self.assertFalse(result['needs_setup'])
        path = self.store.directory / 'config.json'
        config = json.loads(path.read_text())
        config['local_only_extra'] = 'not shared'
        archive._save(path, config)
        rejected = archive.configured_archives(self.home)
        self.assertIsNone(rejected['selected'])
        self.assertEqual(rejected['invalid_profiles'], 1)
        self.assertNotIn('not shared', json.dumps(rejected))
        self.assertEqual(self.api.calls, [])

    def test_private_repository_and_explicit_write_authority_are_required(self):
        with self.assertRaises(archive.ArchiveError):
            self.put(authorized=False)
        with self.assertRaises(archive.ArchiveError):
            self.put(content_reviewed=False)
        self.api.private = False
        with self.assertRaisesRegex(archive.ArchiveError, 'privacy changed'):
            self.put()
        self.assertEqual(self.api.writes(), [])

    def test_small_skill_content_is_immutable_deduplicated_and_path_private(self):
        result = self.put()
        reference = result['reference']
        self.assertEqual(reference['storage'], 'git')
        self.assertEqual(reference['blob_sha'], blob_sha(self.source.read_bytes()))
        self.assertTrue(result['restoration_verified'])
        self.assertNotIn(str(self.home), json.dumps(reference))
        self.assertNotIn('source_path', reference)
        count = len(self.api.calls)
        second = self.put()
        self.assertTrue(second['already_archived'])
        self.assertEqual(len(self.api.calls), count)
        self.assertEqual(len(self.api.writes()), 1)
        self.assertTrue(self.source.exists())

    def test_offline_first_archive_retains_outbox_without_any_write(self):
        self.api.offline = True
        result = self.put()
        self.assertTrue(result['needs_online'])
        self.assertEqual(self.store.status()['pending_archives'], 1)
        self.assertEqual(self.api.writes(), [])
        self.api.offline = False
        self.assertTrue(self.put()['ok'])

    def test_unknown_git_write_is_read_back_without_replaying_put(self):
        self.api.lose_git_reply = True
        first = self.put()
        self.assertFalse(first['ok'])
        self.assertEqual(first['phase'], 'object_write_unknown')
        self.api.lose_git_reply = False
        second = self.put()
        self.assertTrue(second['ok'])
        self.assertEqual(len([x for x in self.api.writes() if x[0] == 'PUT']), 1)

    def test_unknown_absent_write_never_assumes_unsent(self):
        self.api.lose_git_reply = self.api.drop_git_write = True
        self.put()
        result = self.put()
        self.assertTrue(result['needs_reconciliation'])
        self.assertFalse(result['mutation_replayed'])
        self.assertEqual(len([x for x in self.api.writes() if x[0] == 'PUT']), 1)

    def test_logs_use_release_assets_even_when_small(self):
        result = self.put(kind='log', revision='readiness@1')
        self.assertEqual(result['reference']['storage'], 'release')
        self.assertEqual(self.transfer.uploads, 1)
        self.assertFalse(any(x[0] == 'PUT' for x in self.api.writes()))
        self.assertEqual(list(self.store.cache.glob('*')), [])

    def test_lost_asset_upload_reply_only_reconciles_existing_asset(self):
        self.transfer.lose_reply = True
        first = self.put(kind='evidence')
        self.assertFalse(first['ok'])
        self.transfer.lose_reply = False
        second = self.put(kind='evidence')
        self.assertTrue(second['ok'])
        self.assertEqual(self.transfer.uploads, 1)

    def test_unknown_container_creation_is_reconciled_without_a_second_post(self):
        self.api.lose_release_reply = True
        first = self.put(kind='evidence')
        self.assertEqual(first['phase'], 'container_write_unknown')
        self.assertEqual(self.transfer.uploads, 0)
        second = self.put(kind='evidence')
        self.assertTrue(second['ok'])
        self.assertEqual(self.transfer.uploads, 1)
        creates = [row for row in self.api.writes() if row[1] == f'/repos/{REPO}/releases']
        self.assertEqual(len(creates), 1)

    def test_offline_verified_cache_uses_no_provider(self):
        reference = self.put()['reference']
        result = self.store.hydrate(reference)
        self.assertEqual(Path(result['cache_path']).read_bytes(), self.source.read_bytes())
        before = len(self.api.calls)
        self.api.offline = True
        cached = self.store.hydrate(reference, offline=True)
        self.assertTrue(cached['ok'])
        self.assertEqual(len(self.api.calls), before)

    def test_cache_limit_refuses_download_instead_of_accumulating_files(self):
        home = self.home / 'tiny'
        store = archive.GitHubArchive(REPO, root=home, api=self.api, transfer=self.transfer, cache_max_bytes=2)
        store.configure(actor='alice', authorized=True)
        result = store.archive_file(self.source, kind='topic_skill', revision='tiny@1',
            source_version=SOURCE_VERSION, authorized=True, content_reviewed=True)
        before = self.transfer.downloads
        limited = store.hydrate(result['reference'])
        self.assertEqual(limited['phase'], 'cache_full')
        self.assertEqual(self.transfer.downloads, before)
        self.assertEqual(store.status()['cache_bytes'], 0)

    def test_cache_object_count_also_bounds_zero_length_partial_files(self):
        reference = self.put()['reference']
        for number in range(archive.MAX_CACHE_OBJECTS):
            (self.store.cache / f'{number:064x}').write_bytes(b'')
        before = self.transfer.downloads
        limited = self.store.hydrate(reference)
        self.assertEqual(limited['phase'], 'cache_full')
        self.assertEqual(limited['max_objects'], archive.MAX_CACHE_OBJECTS)
        self.assertEqual(self.transfer.downloads, before)

    def test_cleanup_requires_plan_restores_remote_and_never_deletes_original(self):
        reference = self.put()['reference']
        cache = Path(self.store.hydrate(reference)['cache_path'])
        plan = self.store.eviction_plan()
        with self.assertRaises(archive.ArchiveError):
            self.store.evict(plan['plan_sha256'])
        before = self.transfer.downloads
        result = self.store.evict(plan['plan_sha256'], authorized=True)
        self.assertEqual(self.transfer.downloads, before + 1)
        self.assertFalse(cache.exists())
        self.assertTrue(self.source.exists())
        self.assertFalse(result['source_files_deleted'])

    def test_corrupt_remote_cannot_destroy_last_verified_cache(self):
        reference = self.put()['reference']
        cache = Path(self.store.hydrate(reference)['cache_path'])
        plan = self.store.eviction_plan()
        self.transfer.corrupt = True
        with self.assertRaisesRegex(archive.ArchiveError, 'hash or size'):
            self.store.evict(plan['plan_sha256'], authorized=True)
        self.assertTrue(cache.exists())
        self.assertTrue(self.source.exists())

    def test_pins_pending_outbox_and_changed_plan_prevent_eviction(self):
        reference = self.put()['reference']
        self.store.hydrate(reference)
        self.store.pin(reference['sha256'])
        self.assertEqual(self.store.eviction_plan()['files'], [])
        self.store.pin(reference['sha256'], pinned=False)
        plan = self.store.eviction_plan()
        self.store.pin(reference['sha256'])
        with self.assertRaisesRegex(archive.ArchiveError, 'stale'):
            self.store.evict(plan['plan_sha256'], authorized=True)
        self.store.pin(reference['sha256'], pinned=False)
        pending = next((self.store.directory / 'outbox').glob('*.json'))
        data = json.loads(pending.read_text())
        data['phase'] = 'object_write_unknown'
        archive._save(pending, data)
        self.assertEqual(self.store.eviction_plan()['files'], [])

    def test_cross_repository_or_tampered_reference_is_rejected_before_download(self):
        reference = self.put()['reference']
        reference['repo'] = 'other/private-store'
        before = self.transfer.downloads
        with self.assertRaises(archive.ArchiveError):
            self.store.hydrate(reference)
        self.assertEqual(self.transfer.downloads, before)

    def test_cache_directory_symlink_cannot_make_cleanup_touch_foreign_files(self):
        reference = self.put()['reference']
        self.store.cache.rmdir()
        foreign = self.home / 'outside-cache'
        foreign.mkdir()
        payload = foreign / reference['sha256']
        payload.write_bytes(self.source.read_bytes())
        self.store.cache.symlink_to(foreign, target_is_directory=True)
        with self.assertRaisesRegex(archive.ArchiveError, 'symbolic link'):
            self.store.hydrate(reference)
        with self.assertRaisesRegex(archive.ArchiveError, 'symbolic link'):
            self.store.eviction_plan()
        self.assertTrue(payload.exists())

    def test_redirects_strip_authentication_and_reject_unknown_hosts(self):
        original = urllib.request.Request('https://api.github.com/repos/x/y/releases/assets/1',
                                          headers={'Authorization': 'Bearer fixture-token'})
        handler = archive._PrivateAssetRedirect()
        redirected = handler.redirect_request(original, None, 302, '', {},
            'https://release-assets.githubusercontent.com/fixture')
        self.assertIsNone(redirected.get_header('Authorization'))
        with self.assertRaises(archive.ArchiveError):
            handler.redirect_request(original, None, 302, '', {}, 'https://untrusted.invalid/fixture')

    def test_default_json_transport_receives_body_keyword_and_correct_token(self):
        class Response(io.BytesIO):
            def __init__(self, data, code):
                super().__init__(data)
                self.code = code
            def getcode(self):
                return self.code
        def urlopen(request, timeout):
            self.assertEqual(request.get_header('Authorization'), 'Bearer fixture-token')
            body = json.loads(request.data) if request.data is not None else None
            data, error, code = self.api(request.get_method(), urlparse(request.full_url).path +
                ('?' + urlparse(request.full_url).query if urlparse(request.full_url).query else ''), body=body)
            payload = json.dumps(data).encode()
            if code >= 400:
                raise urllib.error.HTTPError(request.full_url, code, 'fixture', {}, io.BytesIO(payload))
            return Response(payload, code)
        self.store.api = archive.github_sync.api
        with (mock.patch.object(archive.github_sync, 'resolve_token', return_value=('fixture-token', 'test')),
              mock.patch.object(archive.github_sync.urllib.request, 'urlopen', side_effect=urlopen)):
            result = self.put()
        self.assertTrue(result['ok'])
        self.assertEqual(len([row for row in self.api.writes() if row[0] == 'PUT']), 1)


if __name__ == '__main__':
    unittest.main()
