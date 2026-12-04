"""Production topic store and CLI contracts with evidence I/O isolated."""
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import topic_skills as topics
import kaggle_cli


class TopicSkillsTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.env = mock.patch.dict(os.environ, {'KAGGLE_AGENT_HOME': self.folder.name});self.env.start();self.addCleanup(self.env.stop)
        self.source = {'id': 's-method', 'summary': 'Bounded package recovery', 'revision': 'abc123'}
        patch = mock.patch.object(topics.sources, 'get', return_value=self.source);patch.start();self.addCleanup(patch.stop)
        self.payload = {'id': 'bounded-transport', 'title': 'Bounded read recovery', 'topic': 'infra-environment',
            'method': 'Retry a typed transient read inside the original deadline.', 'root_cause': 'Transport interrupted before a read completed.',
            'conditions': ['Read-only RPC with an immutable identity'], 'counterexamples': ['Never replay an uncertain write'],
            'tags': ['transport', 'deadline'], 'environment': {'python': '3.13'}, 'hardware': ['cpu'],
            'evidence': [{'kind': 'source', 'id': 's-method', 'sha256': topics._hash(self.source)}], 'relations': []}

    def save(self):
        return topics.candidate(self.payload, 0)

    def accept(self):
        row = self.save();topics.audit(row['reference'], 'independent-reviewer', 'Checked source, limits and sanitized text.');return row

    def test_candidate_is_not_discovered_until_audited(self):
        row = self.save();self.assertEqual(topics.search('transport')['skills'], [])
        topics.audit(row['reference'], 'reviewer', 'Evidence and applicability checked.')
        result = topics.search('transport', environment={'python': '3.13'}, hardware=['cpu'])
        self.assertEqual(result['skills'][0]['applicability'], 'matching_declared_context');self.assertEqual(result['bodies_loaded'], 0)

    def test_unknown_and_mismatching_context_are_not_claimed_verified(self):
        self.accept()
        self.assertEqual(topics.search('transport')['skills'][0]['applicability'], 'requires_confirmation')
        self.assertEqual(topics.search('transport', environment={'python': '3.12'})['skills'][0]['applicability'], 'condition_mismatch')

    def test_partial_hardware_conditions_do_not_imply_a_context_match(self):
        self.payload['hardware']=['sm75','dual-t4'];self.accept()
        result=topics.search('transport',environment={'python':'3.13'},hardware=['sm75'])
        self.assertEqual(result['skills'][0]['applicability'],'requires_confirmation')

    def test_multiple_topic_skills_are_separate_and_filtered(self):
        self.accept()
        second=copy.deepcopy(self.payload);second.update(id='sm75-abi',topic='hardware-adaptation',title='SM75 ABI check',tags=['abi'],hardware=['sm75'])
        row=topics.candidate(second,0);topics.audit(row['reference'],'reviewer','Checked hardware boundary.')
        self.assertEqual(len(topics.search()['skills']),2)
        self.assertEqual(topics.search(topic='hardware-adaptation')['skills'][0]['id'],'sm75-abi')
        self.assertEqual(topics.search('unrelated_token_xyz')['skills'],[])

    def test_new_topic_uses_the_same_index_without_a_new_registry(self):
        self.payload['topic']='numerical-stability';self.accept()
        self.assertEqual(topics.search(topic='numerical-stability')['skills'][0]['topic'],'numerical-stability')

    def test_versions_deduplicate_without_overwriting_history(self):
        row=self.accept();first=topics.read(row['reference'])
        self.assertTrue(self.save()['deduplicated'])
        self.payload['method']='Use bounded transport recovery with a measured deadline.'
        with self.assertRaises(ValueError):topics.candidate(self.payload,0)
        second=topics.candidate(self.payload,1)
        self.assertEqual(second['revision'],2);self.assertEqual(topics.read(row['reference']),first)

    def test_evidence_drift_blocks_audit(self):
        row=self.save();self.source['summary']='Changed source'
        with self.assertRaises(ValueError):topics.audit(row['reference'],'reviewer','Checked.')
        self.assertEqual(topics.search()['skills'],[])

    def test_credentials_and_private_paths_are_rejected(self):
        for value in ('C:/private/log.txt','/' + 'home/private/log','Bearer secret-token','KAGGLE_API_TOKEN=secret','/kaggle/working/private.log','file:///private/log'):
            self.payload['method']=value
            with self.assertRaises(ValueError):self.save()

    def test_relationships_require_exact_audited_targets_and_conditions(self):
        first=self.accept();second=copy.deepcopy(self.payload);second['id']='new-recovery'
        second['relations']=[{'kind':'supersedes','target':first['reference'],'condition':'Only for the same read-only RPC contract'}]
        row=topics.candidate(second,0);self.assertEqual(topics.read(row['reference'])['experience']['relations'],second['relations'])
        second['id']='bad-recovery';second['relations'][0]['target']='bounded-transport'
        with self.assertRaises(ValueError):topics.candidate(second,0)

    def test_tampered_body_is_rejected(self):
        row=self.accept();(topics._directory(row['reference'])/'SKILL.md').write_text('changed')
        with self.assertRaises(ValueError):topics.read(row['reference'])

    def test_skill_digest_binds_actual_canonical_bytes(self):
        row=self.accept();path=topics._directory(row['reference'])/'SKILL.md';raw=path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),row['skill_sha256'])
        path.write_bytes(raw.replace(b'\n',b'\r\n'))
        with self.assertRaises(ValueError):topics.read(row['reference'])

    def test_audit_tampering_is_rejected(self):
        row=self.accept();path=topics._directory(row['reference'])/'audit.json'
        value=json.loads(path.read_text());value['findings']='Changed after review';path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):topics.read(row['reference'])

    def test_search_is_bounded_and_does_not_read_bodies(self):
        self.accept()
        with mock.patch.object(topics,'read',side_effect=AssertionError('body loaded')):
            self.assertEqual(len(topics.search(limit=1)['skills']),1)
        with self.assertRaises(ValueError):topics.search(limit=11)

    def test_cli_routes_to_real_topic_handler(self):
        self.accept()
        with mock.patch.object(sys,'stdout',new_callable=io.StringIO) as output:
            result=kaggle_cli.main(['topics','search','--json','{"query":"transport"}'])
        self.assertEqual(result,0);self.assertEqual(json.loads(output.getvalue())['skills'][0]['id'],'bounded-transport')

    def test_production_review_records_one_request_and_binds_real_run_evidence(self):
        import experiment_run_review as reviews
        competition='topic-hook'
        directory=reviews._root(competition)/'exact-run';directory.mkdir(parents=True)
        (directory/'receipt.json').write_text(json.dumps({'ref':'owner/notebook/7','competition':competition,
            'declaration':'candidate','acceptedAt':1000,'account':'alias'}))
        (directory/'progress.json').write_text(json.dumps({'outcome':'success','phase':'complete'}))
        args={'decision':'accepted','summary':'Verified bounded behavior','acceptance':'No uncertain write replay',
              'reviewer':'independent-reviewer'}
        first=reviews.review_workflow(competition,'owner/notebook/7','record',args)
        self.assertEqual(first['topicExperienceRequest']['status'],'awaiting_sanitized_candidate')
        original=(directory/'topic-experience-request.json').read_bytes()
        reviews.review_workflow(competition,'owner/notebook/7','record',args)
        self.assertEqual((directory/'topic-experience-request.json').read_bytes(),original)
        request=first['topicExperienceRequest']
        self.payload['evidence']=[{'kind':'run',**{key:request[key] for key in ('competition','ref','receipt_sha256','review_sha256')}}]
        row=self.save();topics.audit(row['reference'],'reviewer','Checked exact reviewed run and scope.')
        self.assertEqual(topics.search('transport')['skills'][0]['reference'],row['reference'])

    def test_run_review_hook_is_idempotent_without_model_calls(self):
        import experiment_run_review
        directory=Path(self.folder.name)/'run';directory.mkdir()
        (directory/'receipt.json').write_text('{"ref":"owner/notebook/7"}')
        (directory/'review-decision.json').write_text('{"decision":"needs_changes"}')
        run={'ref':'owner/notebook/7','progressPath':str(directory/'progress.json'),'reviewDecision':{'decision':'needs_changes'}}
        with mock.patch.object(experiment_run_review,'evidence',return_value=[run]):
            first=topics.review_request('test','owner/notebook/7');second=topics.review_request('test','owner/notebook/7')
        self.assertTrue(first['created']);self.assertFalse(second['created']);self.assertEqual(second['model_calls'],0)
        self.assertEqual(second['status'],'awaiting_sanitized_candidate')
        self.assertFalse((topics.store_root()/'index.json').exists())


if __name__=='__main__':unittest.main()
