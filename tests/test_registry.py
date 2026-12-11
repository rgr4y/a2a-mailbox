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

    def test_channels_survive_owner_deletion(self):
        from a2a import registry
        with self.db:
            for s in ('doomed', 'b'):
                register(self.db, Identity(s, s))
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            shared = registry.create_channel(self.db, 'doomed', 1000, name='shared')
            registry.join_channel(self.db, 'b', 'shared', 1000)
            alone = registry.create_channel(self.db, 'doomed', 1000, name='alone')
        by_doomed = self.run_op('doomed', 'send', mailbox=shared.id, key='m', body={'text': 'gone'})
        by_b = self.run_op('b', 'send', mailbox=shared.id, key='m', body={'text': 'kept'})
        self.run_op('doomed', 'send', mailbox=alone.id, key='m', body={'text': 'gone'})
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.delivery.delete_session(self.db, 'doomed'))
        self.assertEqual(self.references(['doomed', by_doomed['id']]), [])
        self.assertEqual(self.db.execute('PRAGMA foreign_key_check').fetchall(), [])
        rows = self.db.execute("SELECT name, owner FROM mailboxes WHERE type='channel' ORDER BY name").fetchall()
        self.assertEqual(rows, [('alone', None), ('shared', None)])
        self.assertEqual(registry.channel_members(self.db, shared.id), ['b'])
        self.assertEqual(registry.channel_members(self.db, alone.id), [])
        self.assertEqual([r[0] for r in self.db.execute('SELECT id FROM messages WHERE mailbox=?', (shared.id,))],
                         [by_b['id']])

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


# The mailboxes/participants schema before channels, copied literally from the pre-channel registry,
# plus the delivery tables, so the migration is exercised against a real legacy database.
LEGACY_SCHEMA = '''
    CREATE TABLE mailboxes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        type TEXT NOT NULL CHECK (type IN ('sticky', 'temporary')),
        owner TEXT NOT NULL REFERENCES logical_sessions(id),
        created_at INTEGER NOT NULL,
        expires_at INTEGER,
        closed_at INTEGER,
        CHECK ((type = 'sticky' AND expires_at IS NULL AND closed_at IS NULL)
            OR (type = 'temporary' AND expires_at IS NOT NULL))
    );
    CREATE UNIQUE INDEX one_sticky_per_session ON mailboxes (owner) WHERE type = 'sticky';
    CREATE TABLE participants (
        mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
        session TEXT NOT NULL REFERENCES logical_sessions(id),
        PRIMARY KEY (mailbox, session)
    );
    CREATE TABLE messages (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
        sender TEXT NOT NULL REFERENCES logical_sessions(id),
        created_at INTEGER NOT NULL,
        body TEXT NOT NULL
    );
    CREATE INDEX message_order ON messages(mailbox,seq);
    CREATE TABLE receipts (
        message TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
        caller TEXT NOT NULL REFERENCES logical_sessions(id),
        received_at INTEGER NOT NULL,
        PRIMARY KEY(message,caller)
    );
    CREATE TABLE create_keys (
        caller TEXT NOT NULL REFERENCES logical_sessions(id),
        key TEXT NOT NULL,
        mailbox TEXT REFERENCES mailboxes(id) ON DELETE SET NULL,
        request_hash BLOB NOT NULL,
        PRIMARY KEY(caller,key)
    );
    CREATE INDEX create_keys_mailbox ON create_keys(mailbox);
    CREATE TABLE write_results (
        mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
        caller TEXT NOT NULL REFERENCES logical_sessions(id),
        action TEXT NOT NULL,
        target TEXT NOT NULL,
        key TEXT NOT NULL,
        request_hash BLOB NOT NULL,
        result TEXT NOT NULL,
        PRIMARY KEY(mailbox,caller,action,target,key)
    );
'''


class MigrationTest(unittest.TestCase):
    def setUp(self):
        from a2a import delivery
        self.delivery = delivery
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'mail.sqlite'
        db = connect(self.path)
        from a2a.identity import install_identity
        install_identity(db)
        db.executescript(LEGACY_SCHEMA)
        db.close()
        self.store = delivery.Store(self.path, b'M' * 32)

    def legacy(self, sql, params=()):
        with connect(self.path) as db:
            db.execute(sql, params)
        db.close()

    def populate(self):
        from a2a.identity import issue
        db = connect(self.path)
        with db:
            for s in ('a', 'b'):
                register(db, Identity(s, s))
                issue(db, s)
            db.execute("INSERT INTO mailboxes (id,type,owner,created_at) VALUES ('st','sticky','a',1)")
            db.execute("INSERT INTO mailboxes (id,type,owner,created_at,expires_at) VALUES ('tm','temporary','a',2,99)")
            db.execute("INSERT INTO mailboxes (id,type,owner,created_at,expires_at,closed_at) VALUES ('cl','temporary','b',3,99,5)")
            db.execute("INSERT INTO mailboxes (id,type,owner,created_at,expires_at) VALUES ('gone','temporary','b',4,99)")
            db.execute("DELETE FROM mailboxes WHERE id='gone'")  # sqlite_sequence now exceeds max(seq)
            db.execute("INSERT INTO participants VALUES ('tm','b'), ('cl','a')")
            db.execute("""INSERT INTO messages (id,mailbox,sender,created_at,body)
                VALUES ('m1','tm','a',3,'{"text":"x"}'), ('m2','tm','b',4,'{"text":"y"}')""")
            db.execute("INSERT INTO receipts VALUES ('m1','b',5)")
            db.execute("INSERT INTO create_keys VALUES ('a','k','tm',x'00')")
            db.execute("INSERT INTO write_results VALUES ('tm','a','send','','k',x'00','{}')")
        db.close()

    def snapshot(self):
        db = connect(self.path)
        try:
            tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")]
            return ({t: db.execute(f'SELECT * FROM {t} ORDER BY 1, 2').fetchall() for t in tables},
                    db.execute("SELECT seq FROM sqlite_sequence WHERE name='mailboxes'").fetchone())
        finally:
            db.close()

    def schema(self):
        db = connect(self.path)
        try:
            return db.execute("SELECT sql FROM sqlite_master WHERE name='mailboxes'").fetchone()[0]
        finally:
            db.close()

    def test_populated_rebuild_keeps_every_row_and_sequence(self):
        self.populate()
        rows, seq = self.snapshot()
        self.assertEqual(seq, (4,))
        self.assertNotIn("'channel'", self.schema())
        self.store.install()
        self.assertIn("'channel'", self.schema())
        after_rows, after_seq = self.snapshot()
        mailboxes = after_rows.pop('mailboxes')
        self.assertEqual([r[:7] for r in mailboxes], rows.pop('mailboxes'))
        self.assertTrue(all(r[7:] == (None, None, None) for r in mailboxes))
        self.assertEqual(after_rows, rows)
        self.assertEqual(after_seq, seq)
        db = connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertEqual(db.execute('PRAGMA foreign_keys').fetchone(), (1,))
        index = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='mailboxes'")}
        self.assertTrue({'one_sticky_per_session', 'live_channel_name'} <= index)
        # Rerun is a no-op.
        self.store.install()
        self.assertEqual(self.snapshot(), (dict(after_rows, mailboxes=mailboxes), after_seq))
        # New mailboxes continue after the old high-water mark; FK cascades still work.
        with db:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(open_temporary(db, 'a', ['b'], 10).seq, 5)
        with db:
            db.execute("DELETE FROM mailboxes WHERE id='tm'")
        for table in ('participants', 'messages', 'receipts', 'write_results'):
            self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE {'message' if table == 'receipts' else 'mailbox'} IN ('tm','m1')").fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT mailbox FROM create_keys WHERE key='k'").fetchone(), (None,))
        # Existing behaviour on the migrated database.
        with db:
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.store.run(db, 'a', 'open', 20, key='s', body={'type': 'sticky'})[1]['id'], 'st')

    def test_flushed_table_keeps_sequence(self):
        self.populate()
        db = connect(self.path)
        with db:
            db.execute('BEGIN IMMEDIATE')
            self.delivery.flush(db)
        db.close()
        self.assertEqual(self.snapshot()[1], (4,))
        self.store.install()
        self.assertEqual(self.snapshot()[1], (4,))

    def test_fresh_database_needs_no_rebuild(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = self.delivery.Store(Path(directory.name) / 'fresh.sqlite', b'F' * 32)
        store.install()
        store.install()
        with connect(store.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mailboxes_new'").fetchone())
            self.assertIn("'channel'", db.execute("SELECT sql FROM sqlite_master WHERE name='mailboxes'").fetchone()[0])
        db.close()

    def test_broken_foreign_key_rolls_back(self):
        self.populate()
        db = connect(self.path)
        db.execute('PRAGMA foreign_keys = OFF')
        with db:
            db.execute("INSERT INTO participants VALUES ('missing','a')")
        db.close()
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            self.store.install()
        self.assertNotIn("'channel'", self.schema())
        self.assertEqual(self.snapshot(), before)
        with connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='mailboxes_new'").fetchone())
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='one_sticky_per_session'").fetchone())
        db.close()

    def test_migration_refuses_an_open_transaction(self):
        from a2a.registry import migrate
        db = connect(self.path)
        self.addCleanup(db.close)
        db.execute('BEGIN')
        with self.assertRaises(RuntimeError):
            migrate(db)


class WordsTest(unittest.TestCase):
    def test_words(self):
        import re
        from a2a.words import WORDS, pick
        self.assertGreaterEqual(len(WORDS), 190)
        self.assertEqual(len(set(WORDS)), len(WORDS))
        self.assertTrue(all(re.fullmatch('[a-z]{3,8}', w) for w in WORDS))
        self.assertIn(pick(), WORDS)


class ChannelRegistryTest(unittest.TestCase):
    def setUp(self):
        from a2a import registry
        self.r = registry
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = connect(Path(directory.name) / 'mail.sqlite')
        self.addCleanup(self.db.close)
        install(self.db)
        with self.db:
            for s in ('a', 'b', 'c'):
                register(self.db, Identity(s, s))
        self.db.execute('BEGIN IMMEDIATE')
        self.addCleanup(self.db.rollback)

    def test_create_names_and_conflicts(self):
        box = self.r.create_channel(self.db, 'a', 1, name='ops')
        self.assertEqual((box.type, box.name, box.owner, box.expires_at), ('channel', 'ops', 'a', None))
        self.assertEqual(self.r.channel_members(self.db, box.id), ['a'])
        self.assertEqual(self.r.participants(self.db, box), ['a'])
        with self.assertRaises(self.r.NameTaken):
            self.r.create_channel(self.db, 'b', 1, name='ops')
        for bad in ({'name': 'Ops'}, {'name': '-x'}, {'name': 'x' * 49}, {'name': '#ops'}, {},
                    {'name': 'x', 'project': 'y'}, {'project': 'p' * 25}, {'project': 'a_b'}):
            with self.assertRaises(ValueError):
                self.r.create_channel(self.db, 'a', 1, **bad)
        self.assertEqual(self.r.create_channel(self.db, 'a', 1, name='x' * 48).name, 'x' * 48)

    def test_generated_names_reroll_then_suffix(self):
        class Fixed:
            def __init__(self, *picks):
                self.picks = list(picks)

            def choice(self, seq):
                return self.picks.pop(0) if len(self.picks) > 1 else self.picks[0]
        self.r.create_channel(self.db, 'a', 1, name='proj-otter')
        self.assertEqual(self.r.create_channel(self.db, 'a', 1, project='proj', rand=Fixed('otter', 'otter', 'heron')).name,
                         'proj-heron')
        self.assertEqual(self.r.create_channel(self.db, 'a', 1, project='proj', rand=Fixed('otter')).name, 'proj-otter-2')
        self.assertEqual(self.r.create_channel(self.db, 'a', 1, project='proj', rand=Fixed('otter')).name, 'proj-otter-3')
        name = self.r.create_channel(self.db, 'a', 1, project='proj').name
        word = name.removeprefix('proj-')
        from a2a.words import WORDS
        self.assertTrue(word in WORDS or word.rsplit('-', 1)[0] in WORDS, name)
        with self.assertRaises(self.r.NameTaken):
            self.r.generate_name('x', lambda n: True)

    def test_membership_ownership_and_lifecycle(self):
        box = self.r.create_channel(self.db, 'a', 1, name='ops')
        self.assertIsNone(self.r.get_active(self.db, 'b', box.id, 2))
        self.assertIsNone(self.r.join_channel(self.db, 'b', 'nope', 2))
        self.assertEqual(self.r.join_channel(self.db, 'b', 'ops', 2).owner, 'a')
        self.assertEqual(self.r.join_channel(self.db, 'b', 'ops', 2).owner, 'a')  # already a member
        self.assertEqual(self.r.channel_members(self.db, box.id), ['a', 'b'])
        self.assertIsNotNone(self.r.get_active(self.db, 'b', box.id, 2))
        self.assertEqual([m.id for m in self.r.list_active(self.db, 'b', 2, 0)], [box.id])
        self.assertEqual([m.name for m in self.r.list_channels(self.db, 'b')], ['ops'])
        self.assertEqual(self.r.list_channels(self.db, 'c'), [])
        with self.assertRaises(self.r.OwnerRequired):
            self.r.close_channel(self.db, 'b', 'ops', 3)
        self.assertIsNone(self.r.close_channel(self.db, 'c', 'ops', 3))
        # Owner leaves while others stay: ownerless, nobody can close, owner column grants nothing.
        self.assertIsNotNone(self.r.leave_channel(self.db, 'a', 'ops', 3))
        self.assertIsNone(self.r.leave_channel(self.db, 'a', 'ops', 3))
        self.assertIsNone(self.r.resolve_channel(self.db, 'ops').owner)
        self.assertIsNone(self.r.get_active(self.db, 'a', box.id, 3))
        with self.assertRaises(self.r.OwnerRequired):
            self.r.close_channel(self.db, 'b', 'ops', 3)
        self.r.leave_channel(self.db, 'b', 'ops', 4)
        self.assertEqual(self.db.execute('SELECT emptied_at FROM mailboxes WHERE id=?', (box.id,)).fetchone(), (4,))
        # First joiner of an empty channel owns it; the prune clock stops.
        self.assertEqual(self.r.join_channel(self.db, 'c', 'ops', 5).owner, 'c')
        self.assertEqual(self.db.execute('SELECT emptied_at FROM mailboxes WHERE id=?', (box.id,)).fetchone(), (None,))
        self.r.join_channel(self.db, 'a', 'ops', 5)
        self.assertEqual(self.r.close_channel(self.db, 'c', 'ops', 6).id, box.id)
        self.assertEqual(self.r.channel_members(self.db, box.id), [])
        self.assertIsNone(self.r.resolve_channel(self.db, 'ops'))
        self.assertIsNone(self.r.get_active(self.db, 'c', box.id, 6))
        # The name is free again; the closed row stays.
        again = self.r.create_channel(self.db, 'b', 7, name='ops')
        self.assertNotEqual(again.id, box.id)
        self.assertEqual(self.db.execute('SELECT closed_at FROM mailboxes WHERE id=?', (box.id,)).fetchone(), (6,))

    def test_prune_after_a_day_empty(self):
        day = self.r.DAY_MS
        left = self.r.create_channel(self.db, 'a', 0, name='left')
        busy = self.r.create_channel(self.db, 'a', 0, name='busy')
        orphan = self.r.create_channel(self.db, 'b', 0, name='orphan')
        self.r.leave_channel(self.db, 'a', 'left', 10)
        self.db.execute('DELETE FROM participants WHERE mailbox=?', (orphan.id,))  # as delete_session leaves it
        self.assertEqual(self.r.prune_channels(self.db, 10 + day - 1), 0)
        self.assertEqual(self.r.prune_channels(self.db, 10 + day), 1)
        self.assertIsNone(self.r.resolve_channel(self.db, 'left'))
        self.assertIsNotNone(self.r.resolve_channel(self.db, 'busy'))
        self.assertIsNotNone(self.r.resolve_channel(self.db, 'orphan'))  # clock started at the first pass
        self.assertEqual(self.r.prune_channels(self.db, 10 + 2 * day - 2), 0)
        self.assertEqual(self.r.prune_channels(self.db, 10 + 2 * day - 1), 1)
        self.assertIsNone(self.r.resolve_channel(self.db, 'orphan'))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM mailboxes WHERE type='channel'").fetchone(), (3,))
        self.assertIsNone(self.r.join_channel(self.db, 'c', 'left', 10 + 2 * day))
        self.assertEqual(self.r.create_channel(self.db, 'c', 10 + 2 * day, name='left').owner, 'c')
        self.assertIsNotNone(busy)
