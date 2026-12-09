import tempfile
import unittest
from pathlib import Path
from a2a.identity import Identity, allow_peer, register
from a2a.registry import connect, install, open_sticky, open_temporary, list_active, get_active, UnapprovedPeer, UnknownPeer

class RegistryTest(unittest.TestCase):
    def test_open_temporary_without_grant_when_not_required(self):
        with tempfile.TemporaryDirectory() as directory:
            with connect(Path(directory) / 'mail.sqlite') as db:
                install(db)
                for s in ('owner','other'):
                    register(db, Identity(s,s))
                box = open_temporary(db,'owner',['other'],0)
                self.assertEqual([m.id for m in list_active(db,'other',1,0)],[box.id])
            db.close()

    def test_open_temporary_unknown_peer_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            with connect(Path(directory) / 'mail.sqlite') as db:
                install(db)
                register(db, Identity('owner','owner'))
                for grants in (False, True):
                    with self.assertRaises(UnknownPeer):
                        open_temporary(db,'owner',['nobody'],0,require_grants=grants)
            db.close()

    def test_restart_and_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'mail.sqlite'
            with connect(path) as db:
                install(db)
                for s in ('owner','peer','other'):
                    register(db, Identity(s,s))
                allow_peer(db,'owner','peer')
                sticky = open_sticky(db,'owner',0)
                temp = open_temporary(db,'owner',['peer'],0,require_grants=True)
                with self.assertRaises(UnapprovedPeer):
                    open_temporary(db,'owner',['other'],0,require_grants=True)
            db.close()
            with connect(path) as db:
                self.assertEqual(open_sticky(db,'owner',1).id,sticky.id)
                self.assertEqual([m.id for m in list_active(db,'peer',1,0)],[temp.id])
                self.assertEqual(list_active(db,'other',1,0),[])
                self.assertIsNone(get_active(db,'other',temp.id,1))
                self.assertIsNone(get_active(db,'peer',sticky.id,1))
                self.assertIsNotNone(get_active(db,'peer',temp.id,86_400_000-1))
                self.assertIsNone(get_active(db,'peer',temp.id,86_400_000))
            db.close()


class PruneSessionTest(unittest.TestCase):
    """delivery.delete_session removes every row that references a session."""

    def setUp(self):
        from a2a import delivery
        self.delivery = delivery
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = delivery.Store(Path(directory.name) / 'mail.sqlite', b'Z' * 32)
        self.store.install()
        self.db = connect(self.store.path)
        self.addCleanup(self.db.close)

    def run_op(self, caller, action, **kwargs):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            return self.store.run(self.db, caller, action, 1000, **kwargs)[1]

    def references(self, values):
        """Every (table, column, value) cell in the database that equals one of values."""
        found = []
        tables = [r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            for column in [r[1] for r in self.db.execute(f'PRAGMA table_info({table})')]:
                for value in values:
                    if self.db.execute(f'SELECT 1 FROM {table} WHERE "{column}"=?', (value,)).fetchone():
                        found.append((table, column, value))
        return found

    def test_cascade_leaves_no_orphans_and_keeps_others_conversation(self):
        from a2a.identity import create_invite, issue, revoke
        with self.db:
            for s in ('doomed', 'b', 'c', 'minted'):
                register(self.db, Identity(s + '_agent', s))
            revoke(self.db, issue(self.db, 'doomed'))
            issue(self.db, 'b')
            allow_peer(self.db, 'doomed', 'b')
            allow_peer(self.db, 'b', 'doomed')
            create_invite(self.db, 'doomed', 10**12)
            create_invite(self.db, 'minted', 10**12)
            self.db.execute("INSERT INTO invite_keys VALUES ('doomed','ik')")
        sticky = self.run_op('doomed', 'open', key='s', body={'type': 'sticky'})
        mine = self.run_op('doomed', 'open', key='t', body={'type': 'temporary', 'participants': ['b']})
        theirs = self.run_op('b', 'open', key='t', body={'type': 'temporary', 'participants': ['doomed', 'c']})
        in_mine = self.run_op('b', 'send', mailbox=mine['id'], key='m', body={'text': 'x'})
        self.run_op('doomed', 'ack', mailbox=mine['id'], message=in_mine['id'], key='a', body={})
        by_doomed = self.run_op('doomed', 'send', mailbox=theirs['id'], key='m', body={'text': 'gone'})
        by_c = self.run_op('c', 'send', mailbox=theirs['id'], key='m', body={'text': 'kept'})
        self.run_op('b', 'ack', mailbox=theirs['id'], message=by_doomed['id'], key='a', body={})
        self.run_op('c', 'ack', mailbox=theirs['id'], message=by_doomed['id'], key='a', body={})
        self.run_op('doomed', 'ack', mailbox=theirs['id'], message=by_c['id'], key='a', body={})
        self.run_op('b', 'ack', mailbox=theirs['id'], message=by_c['id'], key='a', body={})
        gone = ['doomed', sticky['id'], mine['id'], in_mine['id'], by_doomed['id']]
        self.assertTrue(self.references(gone))

        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.delivery.delete_session(self.db, 'doomed')

        self.assertEqual(self.references(gone), [])
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])
        # The other conversation survives without the pruned session's messages.
        self.assertEqual([r[0] for r in self.db.execute('SELECT id FROM messages WHERE mailbox=?', (theirs['id'],))],
                         [by_c['id']])
        self.assertEqual(self.db.execute('SELECT caller FROM receipts WHERE message=?', (by_c['id'],)).fetchall(), [('b',)])
        self.assertEqual(sorted(r[0] for r in self.db.execute('SELECT session FROM participants WHERE mailbox=?',
                                                               (theirs['id'],))), ['c'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM write_results WHERE mailbox=?', (theirs['id'],)).fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM invites').fetchone()[0], 1)
        self.assertEqual(sorted(r[0] for r in self.db.execute('SELECT id FROM logical_sessions')), ['b', 'c', 'minted'])

    def test_dead_sessions(self):
        from a2a.identity import create_invite, issue, revoke
        with self.db:
            for s in ('live', 'revoked', 'never', 'pending', 'expired', 'redeemed', 'mixed'):
                register(self.db, Identity(s, s))
            issue(self.db, 'live')
            revoke(self.db, issue(self.db, 'revoked'))
            create_invite(self.db, 'pending', 2000)  # unused and unexpired at now=1000: not dead
            create_invite(self.db, 'expired', 1000)  # expires_at <= now: dead
            create_invite(self.db, 'redeemed', 2000)
            self.db.execute("UPDATE invites SET used_at=500 WHERE session_id='redeemed'")
            issue(self.db, 'mixed')
            revoke(self.db, issue(self.db, 'mixed'))
        self.assertEqual(self.delivery.dead_sessions(self.db, 1000), ['expired', 'never', 'redeemed', 'revoked'])
        self.assertEqual(self.delivery.dead_sessions(self.db, 1000, exclude='never'), ['expired', 'redeemed', 'revoked'])
        self.assertEqual(self.delivery.dead_sessions(self.db, 2000), ['expired', 'never', 'pending', 'redeemed', 'revoked'])
        self.assertTrue(self.delivery.is_dead(self.db, 'revoked', 1000))
        self.assertFalse(self.delivery.is_dead(self.db, 'pending', 1000))
        self.assertFalse(self.delivery.is_dead(self.db, 'mixed', 1000))
