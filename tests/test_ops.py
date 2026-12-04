from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from a2a import identity, ops, registry


class OpsTest(unittest.TestCase):
    def test_private_credential_issue_rotation_and_revocation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertTrue(hasattr(ops, 'bootstrap'), 'operator commands not implemented')
            store = ops.bootstrap(root)
            self.assertEqual(ops.bootstrap(root).cursor_key, store.cursor_key)
            old, new = root / 'old', root / 'new'
            ops.register(store, 'tester', 'session')
            ops.issue_file(store, 'session', old)
            self.assertEqual(old.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                ops.issue_file(store, 'session', old)
            ops.issue_file(store, 'session', new)
            ops.revoke_file(store, old)
            with closing(registry.connect(store.path)) as db:
                self.assertIsNone(identity.authenticate(db, 'Bearer '+old.read_text().strip()))
                self.assertEqual(identity.authenticate(db, 'Bearer '+new.read_text().strip()),
                                 identity.Identity('tester','session'))
