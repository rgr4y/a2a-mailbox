from contextlib import closing
from pathlib import Path
import io
import os
import sqlite3
from contextlib import redirect_stdout
from unittest import mock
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

    def test_invite_registers_session_and_returns_redeemable_url(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            url = ops.invite(store, 'tester', 'laptop', 'https://lenny.example:8444/', now_ms=1000)
            self.assertTrue(url.startswith('https://lenny.example:8444/#'))
            code = url.split('#', 1)[1]
            with closing(registry.connect(store.path)) as db:
                self.assertEqual(identity.redeem_invite(db, code, 1000+60*60*1000-1)[0], 'laptop')
            with self.assertRaises(sqlite3.IntegrityError):
                ops.invite(store, 'tester', 'laptop', 'https://x', now_ms=1000)

    def test_invite_admin_flag_and_join_line(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = ops.bootstrap(root)
            out = io.StringIO()
            with mock.patch.dict(os.environ, {'A2A_STATE': directory}), \
                 mock.patch('sys.argv', ['ops', 'invite', 'rob', 'master', 'https://x.example/', '--admin']), redirect_stdout(out):
                ops.main()
            url, join = out.getvalue().splitlines()
            self.assertTrue(url.startswith('https://x.example/#'))
            self.assertEqual(join, '/a2a-mailbox:join ' + url)
            ops.invite(store, 'rob', 'plain', 'https://x.example', now_ms=1000)
            with closing(registry.connect(store.path)) as db:
                self.assertTrue(identity.is_admin(db, 'master'))
                self.assertFalse(identity.is_admin(db, 'plain'))
    def test_register_admin_flag_stored(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            with mock.patch.dict(os.environ, {'A2A_STATE': directory}):
                for argv in (['register', '--admin', 'svc', 'console'], ['register', 'svc', 'plain']):
                    with mock.patch('sys.argv', ['ops'] + argv):
                        ops.main()
            with closing(registry.connect(store.path)) as db:
                self.assertTrue(identity.is_admin(db, 'console'))
                self.assertFalse(identity.is_admin(db, 'plain'))

    def test_register_and_invite_conflict_exit_3_with_exists(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'rob', 'dup')
            for argv in (['register', 'rob', 'dup'], ['invite', 'rob', 'dup', 'https://x.example']):
                err = io.StringIO()
                with mock.patch.dict(os.environ, {'A2A_STATE': directory}), \
                     mock.patch('sys.argv', ['ops'] + argv), mock.patch('sys.stderr', err), \
                     self.assertRaises(SystemExit) as raised:
                    ops.main()
                self.assertEqual(raised.exception.code, 3)
                self.assertEqual(err.getvalue().strip(), 'exists')

    def test_admin_promotes_existing_session_and_exit_4_when_unknown(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'rob', 'laptop')
            out = io.StringIO()
            with mock.patch.dict(os.environ, {'A2A_STATE': directory}), \
                 mock.patch('sys.argv', ['ops', 'admin', 'laptop']), redirect_stdout(out):
                ops.main()
            self.assertEqual(out.getvalue(), 'admin laptop\n')
            with closing(registry.connect(store.path)) as db:
                self.assertTrue(identity.is_admin(db, 'laptop'))
            err = io.StringIO()
            with mock.patch.dict(os.environ, {'A2A_STATE': directory}), \
                 mock.patch('sys.argv', ['ops', 'admin', 'ghost']), mock.patch('sys.stderr', err), \
                 self.assertRaises(SystemExit) as raised:
                ops.main()
            self.assertEqual((raised.exception.code, err.getvalue().strip()), (4, 'unknown'))
            with closing(registry.connect(store.path)) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM logical_sessions WHERE id='ghost'").fetchone())

    def test_admin_with_agent_refuses_a_session_with_another_label(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'claude', 'console')  # what a self-registered squatter would look like
            self.assertEqual(self.run_ops(directory, 'admin', '--agent', 'console', 'console'),
                             (5, '', 'agent_mismatch'))
            with closing(registry.connect(store.path)) as db:
                self.assertFalse(identity.is_admin(db, 'console'))
            ops.register(store, 'console', 'real')
            self.assertEqual(self.run_ops(directory, 'admin', '--agent', 'console', 'real'), (0, 'admin real\n', ''))
            self.assertEqual(self.run_ops(directory, 'admin', '--agent', 'console', 'ghost'), (4, '', 'unknown'))

    def test_session_exists_with_agent_reports_a_squatter(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'claude', 'console')
            self.assertEqual(self.run_ops(directory, 'session-exists', '--agent', 'console', 'console'),
                             (5, '', 'agent_mismatch'))
            self.assertEqual(self.run_ops(directory, 'session-exists', 'console'), (0, '', ''))
            self.assertEqual(self.run_ops(directory, 'session-exists', '--agent', 'console', 'ghost'), (4, '', 'unknown'))
            ops.register(store, 'console', 'real')
            self.assertEqual(self.run_ops(directory, 'session-exists', '--agent', 'console', 'real'), (0, '', ''))

    def test_revoke_session_lets_an_active_squatter_be_pruned(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'claude', 'console')
            with closing(registry.connect(store.path)) as db, db:
                identity.issue(db, 'console')
                identity.issue(db, 'console')
            self.assertEqual(self.run_ops(directory, 'prune-session', 'console'), (5, '', 'active'))
            self.assertEqual(self.run_ops(directory, 'revoke-session', 'console'), (0, 'revoked console 2\n', ''))
            self.assertEqual(self.run_ops(directory, 'revoke-session', 'ghost'), (4, '', 'unknown'))
            self.assertEqual(self.run_ops(directory, 'prune-session', 'console'), (0, 'pruned console\n', ''))

    def run_ops(self, directory, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.dict(os.environ, {'A2A_STATE': directory}), mock.patch('sys.argv', ['ops', *argv]), \
             redirect_stdout(out), mock.patch('sys.stderr', err):
            try:
                ops.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue().strip()

    def test_prune_session_only_deletes_dead_sessions(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            for s in ('dead', 'live'):
                ops.register(store, 'rob', s)
            ops.invite(store, 'rob', 'invited', 'https://x.example')
            with closing(registry.connect(store.path)) as db, db:
                identity.revoke(db, identity.issue(db, 'dead'))
                identity.issue(db, 'live')
            self.assertEqual(self.run_ops(directory, 'prune-session', 'live'), (5, '', 'active'))
            self.assertEqual(self.run_ops(directory, 'prune-session', 'invited'), (5, '', 'active'))
            self.assertEqual(self.run_ops(directory, 'prune-session', 'ghost'), (4, '', 'unknown'))
            self.assertEqual(self.run_ops(directory, 'prune-session', 'dead'), (0, 'pruned dead\n', ''))
            self.assertEqual(self.run_ops(directory, 'prune-session', 'dead'), (4, '', 'unknown'))
            with closing(registry.connect(store.path)) as db:
                self.assertEqual([r[0] for r in db.execute('SELECT id FROM logical_sessions ORDER BY id')], ['invited', 'live'])

    def test_prune_dead_deletes_every_dead_session(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            for s in ('a', 'b', 'live'):
                ops.register(store, 'rob', s)
            ops.invite(store, 'rob', 'invited', 'https://x.example')
            ops.invite(store, 'rob', 'lapsed', 'https://x.example', now_ms=1000)
            with closing(registry.connect(store.path)) as db, db:
                identity.issue(db, 'live')
            self.assertEqual(self.run_ops(directory, 'prune-dead'), (0, 'pruned a\npruned b\npruned lapsed\n3 pruned\n', ''))
            self.assertEqual(self.run_ops(directory, 'prune-dead'), (0, '0 pruned\n', ''))
            with closing(registry.connect(store.path)) as db:
                self.assertEqual([r[0] for r in db.execute('SELECT id FROM logical_sessions ORDER BY id')], ['invited', 'live'])

    def test_flush_requires_yes_and_wipes_everything(self):
        with TemporaryDirectory() as directory:
            store = ops.bootstrap(Path(directory))
            ops.register(store, 'rob', 'console', admin=True)
            ops.invite(store, 'rob', 'laptop', 'https://x.example')
            self.assertEqual(self.run_ops(directory, 'flush'), (2, '', 'refusing to flush without --yes'))
            self.assertEqual(self.run_ops(directory, 'session-exists', 'console'), (0, '', ''))
            self.assertEqual(self.run_ops(directory, 'flush', '--yes'),
                             (0, 'flushed sessions=2 mailboxes=0 messages=0\n', ''))
            self.assertEqual(self.run_ops(directory, 'session-exists', 'console'), (4, '', 'unknown'))
            with closing(registry.connect(store.path)) as db:
                for table in ('logical_sessions', 'invites', 'credentials'):
                    self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)
            ops.register(store, 'rob', 'console', admin=True)  # schema kept
