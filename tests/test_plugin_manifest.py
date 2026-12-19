import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from validate_plugin import inspect, jsonc, manifest


class PluginManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        (ROOT/'tests/.work').mkdir(exist_ok=True)

    def test_release_layout_and_real_mcp_handshake(self):
        result = inspect(ROOT)
        self.assertTrue(all(row['status'] == 'PASS' for row in result), result)
        self.assertTrue(any('14 tools' in row['name'] for row in result))
        self.assertFalse((ROOT/'rules/AGENTS.md').exists())
        self.assertFalse((ROOT/'skills').exists())
        self.assertFalse((ROOT/'references/agent-collaboration-guide.md').exists())
        self.assertTrue((ROOT/'sidecars/bridge/sidecar.json').is_file())

    def test_jsonc_comments_and_trailing_commas(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'tests/.work') as path:
            file = Path(path)/'plugin.json'
            file.write_text('{"url":"https://example.com", /*comment*/"values":[1,],}', encoding='utf-8')
            self.assertEqual(jsonc(file), {'url':'https://example.com','values':[1]})
            file.write_text('{"name":1,"name":2}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'duplicate'):
                jsonc(file)

    def test_repository_shape_and_logo_traversal(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'tests/.work') as path:
            base = Path(path)
            data = jsonc(ROOT/'plugin.json')
            data['repository'] = {'type':'git','url':'https://example.com'}
            (base/'plugin.json').write_text(json.dumps(data), encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'URL string'):
                manifest(base)
            data['repository'] = 'https://example.com'
            data['logo'] = '../logo.svg'
            (base/'plugin.json').write_text(json.dumps(data), encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'relative'):
                manifest(base)
