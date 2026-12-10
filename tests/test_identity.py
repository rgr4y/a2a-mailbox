from secrets import token_urlsafe
import sqlite3
import unittest
from a2a.identity import Identity, install_identity, register, issue, authenticate, revoke, allow_peer, approved_peer, create_invite, redeem_invite, is_admin, list_peers, self_register, Conflict

class Repeat:
    def __init__(self, word):
        self.word = word

    def choice(self, _):
        return self.word


class IdentityTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('PRAGMA foreign_keys=ON')
        install_identity(self.db)
        register(self.db, Identity('agent_a', 'session_a'))
        register(self.db, Identity('agent_a', 'session_b'))
        register(self.db, Identity('agent_b', 'session_c'))

    def test_credentials_define_exact_identity_and_can_rotate(self):
        a = issue(self.db, 'session_a')
        replacement = issue(self.db, 'session_a')
        b = issue(self.db, 'session_b')
        self.assertEqual(authenticate(self.db, f'Bearer {a}'), Identity('agent_a','session_a'))
        self.assertEqual(authenticate(self.db, f'Bearer {b}'), Identity('agent_a','session_b'))
        self.assertIsNone(authenticate(self.db, f'Bearer {a} session_b'))
        self.assertIsNone(authenticate(self.db, 'Bearer unknown'))
        self.assertNotIn(a, '\n'.join(self.db.iterdump()))
        revoke(self.db, a)
        self.assertIsNone(authenticate(self.db, f'Bearer {a}'))
        self.assertEqual(authenticate(self.db, f'Bearer {replacement}'), Identity('agent_a','session_a'))
        with self.assertRaises(sqlite3.IntegrityError):
            issue(self.db, 'unregistered')
        with self.assertRaises(sqlite3.IntegrityError):
            register(self.db, Identity('agent_b','session_a'))

    def test_invite_redeems_once(self):
        code = create_invite(self.db, 'session_a', 2000)
        session, token = redeem_invite(self.db, code, 1000)
        self.assertEqual(session, 'session_a')
        self.assertEqual(authenticate(self.db, f'Bearer {token}'), Identity('agent_a','session_a'))
        self.assertIsNone(redeem_invite(self.db, code, 1000))
        self.assertEqual(len(code), 43)
        self.assertEqual(self.db.execute('SELECT count(*) FROM invites WHERE digest=?', (code.encode(),)).fetchone()[0], 0)

    def test_invite_expires_and_unknown_codes_fail(self):
        self.assertIsNone(redeem_invite(self.db, create_invite(self.db, 'session_b', 1000), 1000))
        self.assertIsNone(redeem_invite(self.db, 'x'*43, 0))
        self.assertIsNone(redeem_invite(self.db, 'bad', 0))

    def test_peer_approval_is_explicit_directional_and_session_scoped(self):
        self.assertFalse(approved_peer(self.db, 'session_a', 'session_b'))
        allow_peer(self.db, 'session_a', 'session_c')
        self.assertTrue(approved_peer(self.db, 'session_a', 'session_c'))
        self.assertFalse(approved_peer(self.db, 'session_c', 'session_a'))
        self.assertFalse(approved_peer(self.db, 'session_b', 'session_c'))
        with self.assertRaises(sqlite3.IntegrityError):
            allow_peer(self.db, 'session_a', 'unregistered')

    def test_identity_admin_and_peers(self):
        register(self.db, Identity('agent_b', 'boss'), admin=True)
        self.assertTrue(is_admin(self.db, 'boss'))
        self.assertFalse(is_admin(self.db, 'session_a'))
        self.assertFalse(is_admin(self.db, 'unregistered'))
        self.assertEqual(list_peers(self.db, 'session_a'), [])
        issue(self.db, 'session_a'); issue(self.db, 'session_a')
        revoke(self.db, issue(self.db, 'session_b'))
        issue(self.db, 'session_c'); issue(self.db, 'boss')
        create_invite(self.db, 'session_b', 2000)
        self.assertEqual(list_peers(self.db, 'session_c'), [('boss','agent_b'),('session_a','agent_a')])
        self.assertEqual(list_peers(self.db, 'session_a'), [('boss','agent_b'),('session_c','agent_b')])

    def test_install_adds_admin_column_to_existing_database(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('CREATE TABLE logical_sessions (id TEXT PRIMARY KEY NOT NULL, agent TEXT NOT NULL)')
        db.execute("INSERT INTO logical_sessions VALUES ('old','agent')")
        db.commit()
        install_identity(db)
        install_identity(db)
        self.assertEqual(db.execute('SELECT id, agent, admin FROM logical_sessions').fetchall(), [('old','agent',0)])
        self.assertFalse(is_admin(db, 'old'))
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("INSERT INTO logical_sessions (id, agent, admin) VALUES ('x','y',NULL)")

    def test_self_register_finds_or_mints_and_never_reuses_a_digest(self):
        token = token_urlsafe(32)
        self.assertEqual(self_register(self.db, token, rand=Repeat('otter')), (True, 'claude-otter'))
        self.assertEqual(authenticate(self.db, f'Bearer {token}'), Identity('claude', 'claude-otter'))
        self.assertEqual(self_register(self.db, token, prefix='other'), (False, 'claude-otter'))
        with self.assertRaises(Conflict):
            self_register(self.db, token, nick='session_a')
        with self.assertRaises(Conflict):
            self_register(self.db, token_urlsafe(32), nick='session_a')
        revoke(self.db, token)
        with self.assertRaises(Conflict):
            self_register(self.db, token)
        code = create_invite(self.db, 'session_a', 2000)
        with self.assertRaises(Conflict):
            self_register(self.db, code, nick='fresh')
        with self.assertRaises(ValueError):
            self_register(self.db, 'short')
        self.assertNotIn(token, '\n'.join(self.db.iterdump()))

    def test_self_register_refuses_reserved_operator_names(self):
        with self.assertRaises(Conflict):
            self_register(self.db, token_urlsafe(32), nick='console')
        self.assertIsNone(self.db.execute("SELECT 1 FROM logical_sessions WHERE id='console'").fetchone())
        self.assertEqual(self_register(self.db, token_urlsafe(32), prefix='console', rand=Repeat('fox')),
                         (True, 'console-fox'))

    def test_self_register_conflicts_when_generated_names_run_out(self):
        register(self.db, Identity('w', 'w-otter'))
        for n in range(2, 100):
            register(self.db, Identity('w', f'w-otter-{n}'))
        with self.assertRaises(Conflict):
            self_register(self.db, token_urlsafe(32), prefix='w', rand=Repeat('otter'))
        self.assertEqual(self_register(self.db, token_urlsafe(32), prefix='w', rand=Repeat('fox')), (True, 'w-fox'))
