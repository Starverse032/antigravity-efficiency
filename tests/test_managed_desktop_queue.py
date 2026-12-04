import copy
import json
import sys
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from runner.monitor import _desktop_sandbox
READ = {'type':'managed', 'file_system': {'type':'restricted', 'entries':[
    {'path':{'type':'special','value':{'kind':'root'}}, 'access':'read'}]}, 'network':'restricted'}
class ManagedDesktopPolicyTests(unittest.TestCase):
    def check(self, p):
        return _desktop_sandbox(json.dumps(p),str(ROOT))
    def test_current_desktop_managed_read_only(self):
        self.assertEqual(self.check(READ),'read-only')
    def test_rejects_broader_or_unknown_managed_permissions(self):
        for where,key,value in [
            ([], 'network','enabled'), ([], 'future',True),
            (['file_system'],'type','unrestricted'), (['file_system'],'future',True),
            (['file_system','entries',0],'access','write'), (['file_system','entries',0],'future',True),
            (['file_system','entries',0,'path','value'],'kind','workspace'),
        ]:
            p=copy.deepcopy(READ); o=p
            for part in where:o=o[part]
            o[key]=value
            with self.subTest(where=where,key=key):
                self.assertEqual(self.check(p),'')
        for entry in (
                {'path':{'type':'path','value':str(ROOT.parent)},'access':'write'},
                {'path':{'type':'special','value':{'kind':'tmpdir'}},'access':'write'}):
            p=copy.deepcopy(READ);p['file_system']['entries'].append(entry)
            self.assertEqual(self.check(p),'')
