import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import experiment_tree as tree


class ResearchChildSettlementTests(unittest.TestCase):
    def document(self, child=None):
        nodes = {'declared': {'id': 'declared', 'kind': 'experiment',
                             'status': 'planned', 'expect': {'direction': 'up', 'atLeast': 1}},
                 'other': {'id': 'other', 'kind': 'experiment', 'status': 'planned'}}
        if child:
            nodes['child'] = child
        return {'revision': 7, 'tree': {'nodes': nodes}}

    def settle(self, document):
        result = {'id': 'new-result', 'kind': 'experiment', 'parent': 'declared',
                  'verdict': 'inconclusive', 'metric': {'result': None, 'delta': None}}
        before = copy.deepcopy(document)
        with patch.object(tree, 'load', return_value=document), \
                patch.object(tree, 'record', return_value={'ok': True}) as record:
            answer = tree.settle('fixture', 'declared', result, 7)
        self.assertEqual(document, before)
        return answer, record

    def test_research_child_does_not_settle_declaration(self):
        document = self.document({'kind': 'research', 'parent': 'declared', 'verdict': 'keep'})
        answer, record = self.settle(document)
        self.assertTrue(answer['ok'])
        record.assert_called_once()
        self.assertEqual(record.call_args.args[1]['parent'], 'declared')
        self.assertEqual({n['id'] for n in tree.pending_declarations(document)}, {'declared', 'other'})

    def test_planned_experiment_child_is_not_a_result(self):
        document = self.document({'kind': 'experiment', 'parent': 'declared', 'status': 'planned'})
        answer, record = self.settle(document)
        self.assertTrue(answer['ok'])
        record.assert_called_once()
        self.assertIn('declared', {n['id'] for n in tree.pending_declarations(document)})

    def test_existing_results_still_block_duplicate_settlement(self):
        for verdict in ('keep', 'revert', 'inconclusive', 'superseded'):
            with self.subTest(verdict=verdict):
                document = self.document({'kind': 'experiment', 'parent': 'declared', 'verdict': verdict})
                answer, record = self.settle(document)
                self.assertEqual(answer['code'], 'already_settled')
                record.assert_not_called()
                self.assertNotIn('declared', {n['id'] for n in tree.pending_declarations(document)})

    def test_other_declarations_result_does_not_settle_this_one(self):
        document = self.document({'kind': 'experiment', 'parent': 'other', 'verdict': 'keep'})
        answer, record = self.settle(document)
        self.assertTrue(answer['ok'])
        record.assert_called_once()
        self.assertEqual({n['id'] for n in tree.pending_declarations(document)}, {'declared'})

    def test_settled_status_result_blocks_duplicate(self):
        document = self.document({'kind': 'experiment', 'parent': 'declared', 'status': 'settled', 'verdict': 'keep'})
        answer, record = self.settle(document)
        self.assertEqual(answer['code'], 'already_settled')
        record.assert_not_called()


if __name__ == '__main__':
    unittest.main()
