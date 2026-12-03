import importlib.util
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from runner.store import read_json
from runner.verify import verifier_main


class AcceptanceReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workdir = Path(tmp.name).resolve()
        self.run = self.workdir / 'run'
        (self.run / 'artifacts').mkdir(parents=True)

    def verify(self, *, checks=(), required_files=(), schema=None, answer='Done'):
        verifier_main(self.run, {
            'request': {
                'workdir': str(self.workdir),
                'checks': list(checks),
                'required_files': list(required_files),
                'custom_schema': schema is not None,
                'gen_image': False,
            },
            'execution': {'final_message': answer},
            'deadline': time.monotonic() + 10,
            'schema': schema,
        })
        return read_json(self.run / 'verification-result.json')

    def test_no_checks_means_not_configured_not_passed(self):
        result = self.verify()
        self.assertEqual(result['status'], 'not_configured')
        self.assertEqual(result['checks'], [])
        self.assertEqual(result['required_files'], [])
        self.assertEqual(result['errors'], [])

    def test_exit_status_of_configured_acceptance_command_is_preserved(self):
        for exit_code, status in ((0, 'passed'), (3, 'failed')):
            with self.subTest(exit_code=exit_code):
                result = self.verify(checks=[[sys.executable, '-B', '-c', f'raise SystemExit({exit_code})']])
                self.assertEqual(result['status'], status)
                self.assertEqual(
                    [(record['status'], record['exit_code']) for record in result['checks']],
                    [(status, exit_code)],
                )

    def test_file_only_acceptance_is_configured(self):
        (self.workdir / 'expected.txt').write_text('output', encoding='utf-8')
        result = self.verify(required_files=['expected.txt'])
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['required_files'], [{'path': 'expected.txt', 'status': 'passed'}])

    @unittest.skipUnless(importlib.util.find_spec('jsonschema'), 'optional jsonschema is absent')
    def test_schema_only_acceptance_is_configured(self):
        for schema, status in ((True, 'passed'), (False, 'failed')):
            with self.subTest(schema=schema):
                result = self.verify(schema=schema, answer='{"summary":"Done"}')
                self.assertEqual(result['status'], status, result)
