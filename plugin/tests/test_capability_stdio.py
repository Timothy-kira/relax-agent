"""Real stdio tools/list and safe isolated write/read through production handlers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class CapabilityStdioTests(unittest.TestCase):
    def test_actual_stdio_discovery_write_and_bounded_read(self):
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as home:
            env=dict(os.environ,KAGGLE_AGENT_HOME=home,PYTHONIOENCODING='utf-8',KAGGLE_OWNERSHIP_RPC_SOURCE='')
            for name in ('KAGGLE_API_TOKEN','KAGGLE_KEY','KAGGLE_USERNAME'):env.pop(name,None)
            requests=[
                {'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2024-11-05','capabilities':{},'clientInfo':{'name':'cloud-capability-contract','version':'1'}}},
                {'jsonrpc':'2.0','id':2,'method':'tools/list','params':{}},
                {'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'kaggle_task_checklist','arguments':{
                    'action':'save','competition':'capability-check','task_id':'task','expected_revision':0,'checklist':{
                    'title':'Isolated task contract','sources':[{'id':'user','locator':'local-contract','revision':'v1'}],
                    'items':[{'id':'cpu-only','requirement':'Keep CPU verification on CPU','source':'user','role':'constraint','applies_to':['validation']}]}}}},
                {'jsonrpc':'2.0','id':4,'method':'tools/call','params':{'name':'kaggle_task_checklist','arguments':{'action':'read','competition':'capability-check','task_id':'task','revision':1}}},
                {'jsonrpc':'2.0','id':5,'method':'tools/call','params':{'name':'kaggle_topic_skills','arguments':{'action':'search','query':'unknown topic','limit':3}}},
                {'jsonrpc':'2.0','id':6,'method':'tools/call','params':{'name':'kaggle_methods','arguments':{
                    'action':'search','change':'unknown topic transport','environment':{'python':'3.12'},'hardware':['cpu']}}}]
            done=subprocess.run([sys.executable,'-B',str(root/'mcp/kaggle_server.py')],input=''.join(json.dumps(row)+'\n' for row in requests),capture_output=True,text=True,env=env,timeout=60,cwd=root)
            self.assertEqual(done.returncode,0,done.stderr)
            replies={row['id']:row for line in done.stdout.splitlines() if (row:=json.loads(line)).get('id')}
            names={row['name'] for row in replies[2]['result']['tools']}
            self.assertIn('kaggle_topic_skills',names);self.assertIn('kaggle_stage_watch',names)
            self.assertFalse(names.intersection({'handoff_status','handoff_read','handoff_write','handoff_sync'}))
            for key in (3,4,5,6):self.assertFalse(replies[key]['result'].get('isError',False),replies[key])
            read=replies[4]['result']['structuredContent']
            self.assertEqual(read['revision'],1)
            self.assertEqual(read['items'][0]['role'],'constraint')
            self.assertEqual(replies[5]['result']['structuredContent']['skills'],[])
            method_text='\n'.join(item.get('text','') for item in replies[6]['result']['content'])
            self.assertIn('ranking: declared_applicability',method_text)
            self.assertIn('not used',method_text)
            self.assertTrue(any(Path(home).rglob('*.json')))


if __name__=='__main__':unittest.main()
