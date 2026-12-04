"""SQLite-backed caller identity. Only trusted operator code may provision it."""
from dataclasses import dataclass
from hashlib import sha256
import re
from secrets import token_urlsafe
from sqlite3 import Connection

IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}', re.ASCII)
AUTHORIZATION = re.compile(r'(?i:Bearer) ([A-Za-z0-9_-]{43})', re.ASCII)


@dataclass(frozen=True, slots=True)
class Identity:
    agent: str
    session: str


def install_identity(db: Connection) -> None:
    if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
        raise RuntimeError('SQLite foreign keys must be enabled')
    db.executescript('''
        BEGIN;
        CREATE TABLE IF NOT EXISTS logical_sessions (
            id TEXT PRIMARY KEY NOT NULL,
            agent TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS credentials (
            digest BLOB PRIMARY KEY NOT NULL,
            session_id TEXT NOT NULL REFERENCES logical_sessions(id),
            revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1))
        );
        CREATE TABLE IF NOT EXISTS approved_peers (
            owner_id TEXT NOT NULL REFERENCES logical_sessions(id),
            peer_id TEXT NOT NULL REFERENCES logical_sessions(id),
            PRIMARY KEY (owner_id, peer_id),
            CHECK (owner_id <> peer_id)
        );
        COMMIT;
    ''')


def register(db: Connection, identity: Identity) -> None:
    if not all(IDENTIFIER.fullmatch(x) for x in (identity.agent, identity.session)):
        raise ValueError('Invalid registration identifier')
    db.execute('INSERT INTO logical_sessions (id, agent) VALUES (?, ?)',
               (identity.session, identity.agent))


def digest(token: str) -> bytes:
    return sha256(token.encode('ascii')).digest()


def issue(db: Connection, session: str) -> str:
    token = token_urlsafe(32)
    db.execute('INSERT INTO credentials (digest, session_id) VALUES (?, ?)',
               (digest(token), session))
    return token


def authenticate(db: Connection, authorization: str | None) -> Identity | None:
    match = AUTHORIZATION.fullmatch(authorization or '')
    if match is None:
        return None
    record = db.execute('''
        SELECT s.agent, s.id FROM credentials c
        JOIN logical_sessions s ON s.id = c.session_id
        WHERE c.digest = ? AND c.revoked = 0
    ''', (digest(match[1]),)).fetchone()
    return Identity(*record) if record is not None else None


def revoke(db: Connection, token: str) -> None:
    db.execute('UPDATE credentials SET revoked = 1 WHERE digest = ?', (digest(token),))


def allow_peer(db: Connection, owner: str, peer: str) -> None:
    db.execute('''
        INSERT INTO approved_peers VALUES (?, ?)
        ON CONFLICT (owner_id, peer_id) DO NOTHING
    ''', (owner, peer))


def approved_peer(db: Connection, owner: str, peer: str) -> bool:
    return db.execute('SELECT 1 FROM approved_peers WHERE owner_id=? AND peer_id=?',
                      (owner, peer)).fetchone() is not None
