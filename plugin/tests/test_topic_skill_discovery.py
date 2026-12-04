"""Unified offline lookup and event-driven freshness without background model calls."""
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_topic_skill_sharing as sharing_tests
import test_topic_skills as local_tests
import topic_skills as topics
import kdense_index
import experiment_tree
import kaggle_cli


class TopicDiscoveryTests(unittest.TestCase):
    setUp = local_tests.TopicSkillsTests.setUp
    save = local_tests.TopicSkillsTests.save
    accept = local_tests.TopicSkillsTests.accept

    def external(self):
        return {'source': 'cache', 'indexSize': 1, 'upstreamCommit': 'a' * 40, 'indexMayBeStale': False,
                'matches': [{'name': 'external-transport', 'description': 'transport deadline recovery',
                             'score': 1.0, 'shared': 3, 'matchedOn': ['transport', 'deadline', 'recovery']}], 'closest': []}

    def test_context_and_evidence_precede_source_preference(self):
        self.accept()
        with mock.patch.object(kdense_index, 'recommend', return_value=self.external()):
            matching = topics.recommend('transport deadline', environment={'python': '3.13'}, hardware=['cpu'])
            mismatch = topics.recommend('transport deadline', environment={'python': '3.12'}, hardware=['cpu'])
        self.assertEqual(matching['matches'][0]['source'], 'relax-topic-skills')
        self.assertEqual(mismatch['matches'][0]['source'], 'kdense-cache')
        self.assertEqual(matching['ranking_order'][0], 'declared_applicability')
        self.assertEqual(matching['network'], 'not used')

    def test_candidates_and_rejected_context_are_not_promoted_by_brand(self):
        self.save()
        with mock.patch.object(kdense_index, 'recommend', return_value=self.external()):
            result = topics.recommend('transport')
        self.assertEqual([row['source'] for row in result['matches']], ['kdense-cache'])
        with self.assertRaises(ValueError): topics.recommend('transport', limit=11)

    def test_tree_consider_lookup_uses_same_local_router(self):
        self.accept()
        with mock.patch.object(kdense_index, 'recommend', return_value=self.external()):
            result = experiment_tree._published_method('transport timeout', 'bounded deadline recovery')
        self.assertEqual(result['matches'][0]['source'], 'relax-topic-skills')
        self.assertEqual(result['network'], 'not used')

    def test_native_mcp_method_lookup_exposes_reason_and_context(self):
        import kaggle_server
        self.accept()
        with mock.patch.object(kdense_index, 'recommend', return_value=self.external()):
            result = kaggle_server.tool_call('kaggle_methods', {'action': 'search', 'change': 'transport deadline',
                'environment': {'python': '3.12'}, 'hardware': ['cpu']})
        text = '\n'.join(item.get('text', '') for item in result['content'])
        self.assertIn('declared_applicability', text)
        self.assertLess(text.index('external-transport'), text.index('bounded-transport'))
        self.assertIn('condition_mismatch', text)

    def test_cli_recommend_uses_same_bounded_projection(self):
        self.accept()
        with mock.patch.object(kdense_index, 'recommend', return_value=self.external()):
            with mock.patch.object(sys, 'stdout', new_callable=io.StringIO) as output:
                code = kaggle_cli.main(['topics', 'recommend', '--json', '{"query":"transport","limit":1}'])
        self.assertEqual(code, 0); self.assertEqual(len(json.loads(output.getvalue())['matches']), 1)


class TopicFreshnessTests(unittest.TestCase):
    setUp = local_tests.TopicSkillsTests.setUp
    save = local_tests.TopicSkillsTests.save
    accept = local_tests.TopicSkillsTests.accept
    backend = sharing_tests.TopicSharingTests.backend
    publish = sharing_tests.TopicSharingTests.publish

    def prepare(self):
        self.backend(); reference = self.publish(); topics.subscribe('infra', reference); return reference

    def test_daily_ttl_and_change_events_read_without_selecting_or_installing(self):
        reference = self.prepare()
        with mock.patch.object(topics.time, 'time', return_value=100000):
            first = topics.refresh('infra', 'workflow-start')
            before = len(self.api.calls); writes = len(self.api.writes())
            cached = topics.refresh('infra', 'task-resume')
        self.assertTrue(first['refreshed']); self.assertEqual(cached['provider_calls'], 0)
        self.assertEqual(len(self.api.calls), before)
        with mock.patch.object(topics.time, 'time', return_value=100001):
            changed = topics.refresh('infra', 'source-changed')
        self.assertTrue(changed['refreshed']); self.assertEqual(len(self.api.writes()), writes)
        self.assertNotIn('selections', topics._index())
        with mock.patch.object(topics.time, 'time', return_value=200000):
            self.assertTrue(topics.refresh('infra', 'daily-check')['refreshed'])
        self.assertEqual(topics.read(reference)['metadata']['status'], 'audited')

    def test_network_failure_is_recorded_and_does_not_cause_resume_retry_storm(self):
        self.prepare(); self.api.offline = True
        with mock.patch.object(topics.time, 'time', return_value=100000):
            failure = topics.refresh('infra', 'workflow-start'); before = len(self.api.calls)
            cached = topics.refresh('infra', 'task-resume')
        self.assertEqual(failure['outcome'], 'unavailable'); self.assertEqual(len(self.api.calls), before)
        self.assertEqual(cached['last_outcome'], 'unavailable'); self.assertEqual(cached['model_calls'], 0)

    def test_offline_event_and_unknown_hook_do_not_open_provider(self):
        self.prepare(); before = len(self.api.calls)
        result = topics.refresh('infra', 'task-resume', offline=True)
        self.assertTrue(result['refresh_due']); self.assertEqual(len(self.api.calls), before)
        with self.assertRaises(ValueError): topics.refresh('infra', 'CodexMagicFileWatcher')
        self.assertEqual(len(self.api.calls), before)


if __name__ == '__main__': unittest.main()
