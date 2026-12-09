"""Mailbox registry. The HTTP layer must own the enclosing transaction."""
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe
from sqlite3 import Connection, connect as sqlite_connect
from typing import Literal

from .identity import approved_peer, install_identity

DAY_MS = 86_400_000
PAGE_SIZE = 50


class UnapprovedPeer(Exception):
    pass


class UnknownPeer(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Mailbox:
    seq: int
    id: str
    type: Literal['sticky', 'temporary']
    owner: str
    created_at: int
    expires_at: int | None


def connect(path: Path | str) -> Connection:
    db = sqlite_connect(path)
    db.execute('PRAGMA foreign_keys = ON')
    return db


def install(db: Connection) -> None:
    install_identity(db)
    db.executescript('''
        BEGIN;
        CREATE TABLE IF NOT EXISTS mailboxes (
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
        CREATE UNIQUE INDEX IF NOT EXISTS one_sticky_per_session
            ON mailboxes (owner) WHERE type = 'sticky';
        CREATE TABLE IF NOT EXISTS participants (
            mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
            session TEXT NOT NULL REFERENCES logical_sessions(id),
            PRIMARY KEY (mailbox, session)
        );
        COMMIT;
    ''')


FIELDS = 'm.seq, m.id, m.type, m.owner, m.created_at, m.expires_at'
ACCESS = '''(m.owner = :caller OR EXISTS (
    SELECT 1 FROM participants p WHERE p.mailbox = m.id AND p.session = :caller
)) AND m.closed_at IS NULL AND (m.expires_at IS NULL OR :now < m.expires_at)'''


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
        VALUES (?,'temporary',?,?,?) RETURNING seq,id,type,owner,created_at,expires_at''',
        (mailbox_id,caller,now,now + DAY_MS)).fetchone()
    db.executemany('INSERT INTO participants VALUES (?,?)', ((mailbox_id,p) for p in peers))
    return Mailbox(*row)


def participants(db: Connection, box: Mailbox) -> list[str]:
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
