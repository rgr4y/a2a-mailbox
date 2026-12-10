"""SQLite-backed caller identity. Only trusted operator code may provision it."""
from dataclasses import dataclass
from hashlib import sha256
import re
from secrets import token_urlsafe
from sqlite3 import Connection

IDENTIFIER = re.compile(r'[A-Za-z0-9_-]{1,128}', re.ASCII)
AUTHORIZATION = re.compile(r'(?i:Bearer) ([A-Za-z0-9_-]{43})', re.ASCII)
CODE = re.compile(r'[A-Za-z0-9_-]{43}', re.ASCII)
INVITE_TTL_MINUTES = 60
# Sessions only the operator provisions (init.sh); self-registration may never take these names.
RESERVED = frozenset({'console'})


class Conflict(Exception):
    pass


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
        CREATE TABLE IF NOT EXISTS invites (
            digest BLOB PRIMARY KEY NOT NULL,
            session_id TEXT NOT NULL REFERENCES logical_sessions(id),
            expires_at INTEGER NOT NULL,
            used_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS invite_keys (
            caller TEXT NOT NULL REFERENCES logical_sessions(id),
            key TEXT NOT NULL,
            PRIMARY KEY (caller, key)
        );
        COMMIT;
    ''')
    with db:
        db.execute('BEGIN IMMEDIATE')
        if 'admin' not in {row[1] for row in db.execute('PRAGMA table_info(logical_sessions)')}:
            db.execute('ALTER TABLE logical_sessions ADD COLUMN admin INTEGER NOT NULL DEFAULT 0')


def register(db: Connection, identity: Identity, admin: bool = False) -> None:
    if not all(IDENTIFIER.fullmatch(x) for x in (identity.agent, identity.session)):
        raise ValueError('Invalid registration identifier')
    db.execute('INSERT INTO logical_sessions (id, agent, admin) VALUES (?, ?, ?)',
               (identity.session, identity.agent, int(bool(admin))))


def is_admin(db: Connection, session: str) -> bool:
    return db.execute('SELECT 1 FROM logical_sessions WHERE id=? AND admin=1', (session,)).fetchone() is not None


def list_peers(db: Connection, session: str) -> list[tuple[str, str]]:
    return db.execute('''
        SELECT s.id, s.agent FROM logical_sessions s
        WHERE s.id <> ? AND EXISTS (SELECT 1 FROM credentials c WHERE c.session_id = s.id AND c.revoked = 0)
        ORDER BY s.id
    ''', (session,)).fetchall()


def join_command(url: str) -> str:
    return '/a2a-mailbox:join ' + url


def digest(token: str) -> bytes:
    return sha256(token.encode('ascii')).digest()


def issue(db: Connection, session: str) -> str:
    token = token_urlsafe(32)
    db.execute('INSERT INTO credentials (digest, session_id) VALUES (?, ?)',
               (digest(token), session))
    return token


def self_register(db: Connection, token: str, *, nick: str | None = None, prefix: str | None = None,
                  rand=None) -> tuple[bool, str]:
    """Find or mint the session for a client-generated token; the caller holds BEGIN IMMEDIATE.

    Returns (created, session). A retry with the same token finds its session again. Conflict
    covers a taken nick, a reserved operator name, a nick that differs from the token's session, a
    revoked token, a digest already used by an invite and generator exhaustion; none of them says which."""
    if CODE.fullmatch(token) is None:
        raise ValueError('Invalid token')
    key = digest(token)
    if (row := db.execute('SELECT session_id, revoked FROM credentials WHERE digest=?', (key,)).fetchone()):
        if row[1] or (nick is not None and nick != row[0]):
            raise Conflict()
        return False, row[0]
    if db.execute('SELECT 1 FROM invites WHERE digest=?', (key,)).fetchone():
        raise Conflict()

    def taken(name):
        return db.execute('SELECT 1 FROM logical_sessions WHERE id=?', (name,)).fetchone() is not None
    if nick is None:
        from .registry import NameTaken, generate_name  # registry imports this module
        agent = prefix or 'claude'
        try:
            nick = generate_name(agent, taken, rand)
        except NameTaken:
            raise Conflict() from None
    elif nick in RESERVED or taken(nick):
        raise Conflict()
    else:
        agent = 'claude'
    register(db, Identity(agent, nick))
    db.execute('INSERT INTO credentials (digest, session_id) VALUES (?, ?)', (key, nick))
    return True, nick


def create_invite(db: Connection, session: str, expires_at: int) -> str:
    code = token_urlsafe(32)
    db.execute('INSERT INTO invites (digest, session_id, expires_at) VALUES (?, ?, ?)',
               (digest(code), session, expires_at))
    return code


def redeem_invite(db: Connection, code: str, now: int) -> tuple[str, str] | None:
    if CODE.fullmatch(code) is None:
        return None
    key = digest(code)
    if db.execute('UPDATE invites SET used_at=? WHERE digest=? AND used_at IS NULL AND expires_at>?',
                  (now, key, now)).rowcount != 1:
        return None
    session = db.execute('SELECT session_id FROM invites WHERE digest=?', (key,)).fetchone()[0]
    return session, issue(db, session)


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
