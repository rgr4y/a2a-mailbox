import sqlite3
import unittest
from a2a.identity import Identity, install_identity, register, issue, authenticate, revoke, allow_peer, approved_peer, create_invite, redeem_invite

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
