import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mcp'))
import experiment_tree as tree


class MissingMeasurementTests(unittest.TestCase):
    def test_absent_or_nonfinite_delta_is_unreadable(self):
        for delta in (None, 'not measured', float('nan'), float('inf'), -float('inf')):
            with self.subTest(delta=delta):
                metric={'parent':0, 'result':None, 'delta':delta}
                result=tree.judge_expectation({'direction':'up','atLeast':1}, metric)
                self.assertEqual(result['verdict'], 'unreadable')
                self.assertIsNone(metric['result'])
                self.assertEqual(metric['parent'], 0)
        self.assertEqual(tree.judge_expectation({'direction':'up','atLeast':1}, {})['verdict'], 'unreadable')

    def test_measured_zero_remains_refuted(self):
        result=tree.judge_expectation({'direction':'up','atLeast':1}, {'delta':0,'result':0})
        self.assertEqual(result['verdict'], 'refuted')
        self.assertEqual(result['delta'], 0)

    def test_finite_expectation_floors_are_preserved(self):
        expect={'direction':'up','atLeast':1}
        self.assertEqual(tree.judge_expectation(expect, {'delta':1})['verdict'], 'confirmed')
        self.assertEqual(tree.judge_expectation(expect, {'delta':0.5})['verdict'], 'partial')
        self.assertEqual(tree.judge_expectation(expect, {'delta':-1})['verdict'], 'refuted')
        result=tree.judge_expectation(expect, {'delta':1.5}, {'noise':2})
        self.assertEqual(result['verdict'], 'partial')
        self.assertEqual(result['floorFrom'], 'ruler')

    def test_lower_is_better_is_preserved(self):
        result=tree.judge_expectation({'direction':'down','atLeast':1}, {'delta':-1,'direction':'lower'})
        self.assertEqual(result['verdict'], 'confirmed')

    def test_settle_preserves_null_result_and_prediction(self):
        declaration={'id':'pending','kind':'experiment','status':'planned',
                     'expect':{'direction':'up','atLeast':1}}
        document={'revision':7,'tree':{'nodes':{'pending':declaration}}}
        node={'id':'result','kind':'experiment','parent':'pending','verdict':'inconclusive',
              'metric':{'parent':0,'result':None,'delta':None}}
        before=copy.deepcopy(node)
        captured=[]
        def record(competition, prepared, revision, *, settled_declaration):
            self.assertEqual(settled_declaration, 'pending')
            captured.append(copy.deepcopy(prepared))
            return {'ok':True}
        with patch.object(tree,'load',return_value=document),patch.object(tree,'record',side_effect=record):
            result=tree.settle('fixture','pending',node,7)
        self.assertTrue(result['ok'])
        self.assertEqual(result['expectation']['verdict'],'unreadable')
        self.assertEqual(captured[0]['metric'],before['metric'])
        self.assertEqual(captured[0]['expect'],declaration['expect'])
        self.assertEqual(node,before)


if __name__=='__main__':unittest.main()
