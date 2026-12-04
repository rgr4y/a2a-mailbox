import json
import unittest
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).parent

class ContractTest(unittest.TestCase):
    def test_workflows_and_error_fixtures(self):
        schema_path = ROOT / 'schema.json'
        self.assertTrue(schema_path.is_file(), 'v1 schema is not yet published')
        schema = json.loads(schema_path.read_text())
        Draft202012Validator.check_schema(schema)
        fixtures = json.loads((ROOT / 'fixtures.json').read_text())
        self.assertEqual(set(fixtures), {'handoff', 'review', 'errors', 'rejected'})
        for group, cases in fixtures.items():
            for case in cases:
                name, instance = case
                with self.subTest(group=group, definition=name, instance=instance):
                    self.assertIn(name, schema['$defs'])
                    validator = Draft202012Validator(
                        {**schema, '$ref': '#/$defs/' + name}, format_checker=FormatChecker())
                    self.assertEqual(validator.is_valid(instance), group != 'rejected')
        self.assertTrue(any(n == 'Send' and set(x) == {'text'} for n, x in fixtures['handoff']))
        self.assertTrue(any(n == 'Send' and 'data' in x for n, x in fixtures['review']))
        self.assertEqual({x['code'] for n, x in fixtures['errors']}, set(schema['$defs']['Error']['properties']['code']['enum']))
