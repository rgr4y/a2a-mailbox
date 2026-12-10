"""Mailbox registry. The HTTP layer must own the enclosing transaction."""
from dataclasses import dataclass
from pathlib import Path
import re
from secrets import token_urlsafe
from sqlite3 import Connection, connect as sqlite_connect
from typing import Literal

from . import words
from .identity import approved_peer, install_identity

DAY_MS = 86_400_000
PAGE_SIZE = 50


class UnapprovedPeer(Exception):
    pass


class UnknownPeer(Exception):
    pass


class NameTaken(Exception):
    pass


class OwnerRequired(Exception):
    pass


NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,47}', re.ASCII)
PROJECT_MAX = 24


@dataclass(frozen=True, slots=True)
class Mailbox:
    seq: int
    id: str
    type: Literal['sticky', 'temporary', 'channel']
    owner: str | None
    created_at: int
    expires_at: int | None
    name: str | None = None


def connect(path: Path | str) -> Connection:
    db = sqlite_connect(path)
    db.execute('PRAGMA foreign_keys = ON')
    return db


MAILBOXES = '''CREATE TABLE {table} (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL CHECK (type IN ('sticky', 'temporary', 'channel')),
    owner TEXT REFERENCES logical_sessions(id),
    created_at INTEGER NOT NULL,
    expires_at INTEGER,
    closed_at INTEGER,
    name TEXT,
    emptied_at INTEGER,
    pruned_at INTEGER,
    CHECK ((type = 'sticky' AND owner IS NOT NULL AND expires_at IS NULL AND closed_at IS NULL AND name IS NULL)
        OR (type = 'temporary' AND owner IS NOT NULL AND expires_at IS NOT NULL AND name IS NULL)
        OR (type = 'channel' AND expires_at IS NULL AND name IS NOT NULL))
)'''
INDEXES = '''CREATE UNIQUE INDEX IF NOT EXISTS one_sticky_per_session
    ON mailboxes (owner) WHERE type = 'sticky';
CREATE UNIQUE INDEX IF NOT EXISTS live_channel_name
    ON mailboxes (name) WHERE type = 'channel' AND closed_at IS NULL AND pruned_at IS NULL'''
LEGACY_COLUMNS = 'seq, id, type, owner, created_at, expires_at, closed_at'


def install(db: Connection) -> None:
    install_identity(db)
    db.executescript(f'''
        BEGIN;
        {MAILBOXES.format(table='IF NOT EXISTS mailboxes')};
        CREATE TABLE IF NOT EXISTS participants (
            mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
            session TEXT NOT NULL REFERENCES logical_sessions(id),
            PRIMARY KEY (mailbox, session)
        );
        COMMIT;
    ''')
    if not migrated(db):
        migrate(db)
    db.executescript(f'BEGIN; {INDEXES}; COMMIT;')


def migrated(db: Connection) -> bool:
    sql, = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='mailboxes'").fetchone()
    return "'channel'" in sql


def migrate(db: Connection) -> None:
    """Rebuild a pre-channel mailboxes table in place, keeping every row and its AUTOINCREMENT mark.

    SQLite cannot alter a CHECK, so this is the documented table rebuild. Foreign keys must be off
    (DROP TABLE would otherwise cascade into messages and participants); that pragma only works
    outside a transaction, so the rebuild owns this connection's transaction state."""
    if db.in_transaction:
        raise RuntimeError('mailbox migration must start outside a transaction')
    db.execute('PRAGMA foreign_keys = OFF')
    try:
        if db.execute('PRAGMA foreign_keys').fetchone()[0]:
            raise RuntimeError('could not disable foreign keys for the mailbox migration')
        db.execute('PRAGMA legacy_alter_table = OFF')
        db.execute('BEGIN IMMEDIATE')
        try:
            if not migrated(db):  # another process may have migrated while we waited for the lock
                row = db.execute("SELECT seq FROM sqlite_sequence WHERE name='mailboxes'").fetchone()
                db.execute(MAILBOXES.format(table='mailboxes_new'))
                db.execute(f'INSERT INTO mailboxes_new ({LEGACY_COLUMNS}) SELECT {LEGACY_COLUMNS} FROM mailboxes')
                db.execute('DROP TABLE mailboxes')
                db.execute('ALTER TABLE mailboxes_new RENAME TO mailboxes')
                for statement in INDEXES.split(';'):
                    db.execute(statement)
                db.execute("DELETE FROM sqlite_sequence WHERE name='mailboxes'")
                if row is not None:
                    db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('mailboxes', ?)", row)
                if db.execute('PRAGMA foreign_key_check').fetchall():
                    raise RuntimeError('mailbox migration broke a foreign key')
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
    finally:
        db.execute('PRAGMA foreign_keys = ON')


FIELDS = 'm.seq, m.id, m.type, m.owner, m.created_at, m.expires_at, m.name'
# Channel access is membership only: a channel's owner is always also a participant.
ACCESS = '''((m.type <> 'channel' AND m.owner = :caller) OR EXISTS (
    SELECT 1 FROM participants p WHERE p.mailbox = m.id AND p.session = :caller
)) AND m.closed_at IS NULL AND m.pruned_at IS NULL AND (m.expires_at IS NULL OR :now < m.expires_at)'''
LIVE_CHANNEL = "m.type = 'channel' AND m.closed_at IS NULL AND m.pruned_at IS NULL"


def open_sticky(db: Connection, caller: str, now: int) -> Mailbox:
    db.execute('''INSERT INTO mailboxes (id,type,owner,created_at) VALUES (?,'sticky',?,?)
        ON CONFLICT (owner) WHERE type = 'sticky' DO NOTHING''', (token_urlsafe(24),caller,now))
    return Mailbox(*db.execute(f"SELECT {FIELDS} FROM mailboxes m WHERE owner=? AND type='sticky'", (caller,)).fetchone())


def open_temporary(db: Connection, caller: str, peers: list[str], now: int, *, require_grants: bool = False) -> Mailbox:
    if len(peers) > 32 or len(set(peers)) != len(peers) or caller in peers:
        raise ValueError('Invalid participant list')
    # Acquire the write transaction before checking grants when using a default connection.
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    if any(db.execute('SELECT 1 FROM logical_sessions WHERE id=?', (peer,)).fetchone() is None for peer in peers):
        raise UnknownPeer()
    if require_grants and any(not approved_peer(db,caller,peer) for peer in peers):
        raise UnapprovedPeer()
    mailbox_id = token_urlsafe(24)
    row = db.execute('''INSERT INTO mailboxes (id,type,owner,created_at,expires_at)
        VALUES (?,'temporary',?,?,?) RETURNING seq,id,type,owner,created_at,expires_at,name''',
        (mailbox_id,caller,now,now + DAY_MS)).fetchone()
    db.executemany('INSERT INTO participants VALUES (?,?)', ((mailbox_id,p) for p in peers))
    return Mailbox(*row)


def participants(db: Connection, box: Mailbox) -> list[str]:
    if box.type == 'channel':
        return channel_members(db, box.id)
    return [box.owner, *sorted(r[0] for r in db.execute('SELECT session FROM participants WHERE mailbox=?', (box.id,)))]


def get_active(db: Connection, caller: str, mailbox_id: str, now: int) -> Mailbox | None:
    row = db.execute(f'SELECT {FIELDS} FROM mailboxes m WHERE m.id=:id AND {ACCESS}',
                     {'id':mailbox_id,'caller':caller,'now':now}).fetchone()
    return Mailbox(*row) if row is not None else None


def list_active(db: Connection, caller: str, now: int, after_seq: int) -> list[Mailbox]:
    rows = db.execute(f'''SELECT {FIELDS} FROM mailboxes m
        WHERE m.seq>:after AND {ACCESS} ORDER BY m.seq LIMIT :limit''',
        {'after':after_seq,'caller':caller,'now':now,'limit':PAGE_SIZE})
    return [Mailbox(*r) for r in rows]


# ---- Channels ------------------------------------------------------------------------------------
# A channel is a mailboxes row with type='channel'; participants rows are its membership, owner
# included. The owner goes NULL when it leaves; the first to join an empty channel owns it.


def generate_name(prefix: str, taken, rand=None) -> str:
    """`<prefix>-<word>`, re-rolled up to 20 times on a clash, then suffixed -2..-99."""
    candidate = None
    for _ in range(20):
        candidate = f'{prefix}-{words.pick(rand)}'
        if not taken(candidate):
            return candidate
    for n in range(2, 100):
        if not taken(suffixed := f'{candidate}-{n}'):
            return suffixed
    raise NameTaken()


def resolve_channel(db: Connection, name: str) -> Mailbox | None:
    row = db.execute(f'SELECT {FIELDS} FROM mailboxes m WHERE m.name=? AND {LIVE_CHANNEL}', (name,)).fetchone()
    return Mailbox(*row) if row is not None else None


def channel_members(db: Connection, mailbox_id: str) -> list[str]:
    return sorted(r[0] for r in db.execute('SELECT session FROM participants WHERE mailbox=?', (mailbox_id,)))


def create_channel(db: Connection, caller: str, now: int, name: str | None = None,
                   project: str | None = None, *, rand=None) -> Mailbox:
    if (name is None) == (project is None):
        raise ValueError('Give exactly one of name or project')
    if name is not None:
        if NAME.fullmatch(name) is None:
            raise ValueError('Invalid channel name')
        if resolve_channel(db, name) is not None:
            raise NameTaken()
    else:
        if NAME.fullmatch(project) is None or len(project) > PROJECT_MAX:
            raise ValueError('Invalid project')
        name = generate_name(project, lambda n: resolve_channel(db, n) is not None, rand)
    mailbox_id = token_urlsafe(24)
    row = db.execute(f'''INSERT INTO mailboxes (id,type,owner,created_at,name) VALUES (?,'channel',?,?,?)
        RETURNING seq,id,type,owner,created_at,expires_at,name''', (mailbox_id,caller,now,name)).fetchone()
    db.execute('INSERT INTO participants VALUES (?,?)', (mailbox_id,caller))
    return Mailbox(*row)


def join_channel(db: Connection, caller: str, name: str, now: int) -> Mailbox | None:
    box = resolve_channel(db, name)
    if box is None:
        return None
    if not channel_members(db, box.id):
        db.execute('UPDATE mailboxes SET owner=?, emptied_at=NULL WHERE id=?', (caller,box.id))
    db.execute('INSERT INTO participants VALUES (?,?) ON CONFLICT (mailbox, session) DO NOTHING', (box.id,caller))
    return resolve_channel(db, name)


def leave_channel(db: Connection, caller: str, name: str, now: int) -> Mailbox | None:
    """Returns the channel left, or None when the caller was not a member of a live channel."""
    box = resolve_channel(db, name)
    if box is None or not db.execute('DELETE FROM participants WHERE mailbox=? AND session=?',
                                     (box.id,caller)).rowcount:
        return None
    if box.owner == caller:
        db.execute('UPDATE mailboxes SET owner=NULL WHERE id=?', (box.id,))
    if not channel_members(db, box.id):
        db.execute('UPDATE mailboxes SET emptied_at=? WHERE id=?', (now,box.id))
    return box


def close_mailbox_channel(db: Connection, mailbox_id: str, now: int) -> None:
    """Close a channel by id: every member is removed, the name frees up, history stays."""
    db.execute('DELETE FROM participants WHERE mailbox=?', (mailbox_id,))
    db.execute('UPDATE mailboxes SET closed_at=? WHERE id=?', (now,mailbox_id))


def close_channel(db: Connection, caller: str, name: str, now: int) -> Mailbox | None:
    """Owner only (OwnerRequired). None when the name is not a live channel the caller is in."""
    box = resolve_channel(db, name)
    if box is None or caller not in channel_members(db, box.id):
        return None
    if box.owner != caller:
        raise OwnerRequired()
    close_mailbox_channel(db, box.id, now)
    return box


def list_channels(db: Connection, caller: str) -> list[Mailbox]:
    rows = db.execute(f'''SELECT {FIELDS} FROM mailboxes m WHERE {LIVE_CHANNEL} AND EXISTS (
        SELECT 1 FROM participants p WHERE p.mailbox = m.id AND p.session = ?) ORDER BY m.seq''', (caller,))
    return [Mailbox(*r) for r in rows]


def prune_channels(db: Connection, now: int) -> int:
    """Mark channels with no members for 24 h as pruned (row and history kept, name freed).
    A live memberless channel without emptied_at (emptied by session deletion) starts its clock now."""
    empty = f'''id IN (SELECT m.id FROM mailboxes m WHERE {LIVE_CHANNEL}
        AND NOT EXISTS (SELECT 1 FROM participants p WHERE p.mailbox = m.id))'''
    db.execute(f'UPDATE mailboxes SET emptied_at=? WHERE {empty} AND emptied_at IS NULL', (now,))
    return db.execute(f'UPDATE mailboxes SET pruned_at=? WHERE {empty} AND emptied_at<=?',
                      (now,now - DAY_MS)).rowcount
