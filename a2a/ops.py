"""Local operator CLI; credentials never travel through arguments or stdout.

Invite URLs are one-time, expiring pairing codes, not credentials, and are printed."""
import argparse
from contextlib import closing
import os
from pathlib import Path
from secrets import token_bytes
import sqlite3
import sys
from tempfile import NamedTemporaryFile
from time import time_ns

from . import delivery, identity, registry


def load(root):
    return delivery.Store(root / 'mail.sqlite', (root / 'cursor.key').read_bytes(),
                          require_grants=os.environ.get('A2A_REQUIRE_GRANTS') == '1')


def bootstrap(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = root / 'cursor.key'
    if not key.exists():
        with NamedTemporaryFile(dir=root) as pending:
            pending.write(token_bytes(32))
            pending.flush()
            os.fsync(pending.fileno())
            try:
                os.link(pending.name, key)
            except FileExistsError:
                pass
    store = load(root)
    store.install()
    return store


def register(store, agent, session, admin=False):
    with closing(registry.connect(store.path)) as db, db:
        identity.register(db, identity.Identity(agent, session), admin=admin)


def invite(store, agent, session, origin, ttl_minutes=identity.INVITE_TTL_MINUTES, now_ms=None, admin=False):
    now_ms = time_ns()//1_000_000 if now_ms is None else now_ms
    with closing(registry.connect(store.path)) as db, db:
        identity.register(db, identity.Identity(agent, session), admin=admin)
        code = identity.create_invite(db, session, now_ms+ttl_minutes*60*1000)
    return f"{origin.rstrip('/')}/#{code}"


def promote(store, session, agent=None):
    """Make an existing session an admin: 'promoted', 'unknown', or 'agent_mismatch' when `agent` is
    given and the session carries another label (e.g. a self-registered nick squatting the name)."""
    with closing(registry.connect(store.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if (row := db.execute('SELECT agent FROM logical_sessions WHERE id=?', (session,)).fetchone()) is None:
            return 'unknown'
        if agent is not None and row[0] != agent:
            return 'agent_mismatch'
        db.execute('UPDATE logical_sessions SET admin=1 WHERE id=?', (session,))
        return 'promoted'


def allow(store, owner, peer):
    with closing(registry.connect(store.path)) as db, db:
        identity.allow_peer(db, owner, peer)


def issue_file(store, session, path):
    with closing(registry.connect(store.path)) as db, db:
        token = identity.issue(db, session)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='ascii') as stream:
                stream.write(token + '\n')
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            path.unlink()
            raise


def revoke_file(store, path):
    token = path.read_text(encoding='ascii').strip()
    if not identity.AUTHORIZATION.fullmatch('Bearer '+token):
        raise ValueError('invalid credential file')
    with closing(registry.connect(store.path)) as db, db:
        identity.revoke(db, token)


def prune_session(store, session, now_ms=None):
    """Delete a dead session and everything that references it: 'pruned', 'unknown' or 'active'
    (an unrevoked credential or a pending invite)."""
    now_ms = time_ns()//1_000_000 if now_ms is None else now_ms
    with closing(registry.connect(store.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM logical_sessions WHERE id=?', (session,)).fetchone() is None:
            return 'unknown'
        if not delivery.is_dead(db, session, now_ms):
            return 'active'
        delivery.delete_session(db, session)
        return 'pruned'


def prune_dead(store, now_ms=None):
    """Delete every session with no unrevoked credential and no pending invite; returns their IDs."""
    now_ms = time_ns()//1_000_000 if now_ms is None else now_ms
    with closing(registry.connect(store.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        pruned = delivery.dead_sessions(db, now_ms)
        for session in pruned:
            delivery.delete_session(db, session)
        return pruned


def session_exists(store, session, agent=None):
    """'exists', 'unknown', or 'agent_mismatch' when `agent` is given and the session carries another label."""
    with closing(registry.connect(store.path)) as db:
        row = db.execute('SELECT agent FROM logical_sessions WHERE id=?', (session,)).fetchone()
    if row is None:
        return 'unknown'
    return 'agent_mismatch' if agent is not None and row[0] != agent else 'exists'


def revoke_session(store, session):
    """Revoke every credential a session holds (so prune-session can then delete it): the number
    revoked, or None for an unknown session."""
    with closing(registry.connect(store.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM logical_sessions WHERE id=?', (session,)).fetchone() is None:
            return None
        return db.execute('UPDATE credentials SET revoked=1 WHERE session_id=? AND NOT revoked', (session,)).rowcount


def flush(store):
    """Wipe every row of mail.sqlite, schema kept; returns the counts from before."""
    with closing(registry.connect(store.path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        return delivery.flush(db)


def exists():
    print('exists',file=sys.stderr)
    return 3


def root_path():
    return Path(os.environ.get('A2A_STATE', '/state'))


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='action', required=True)
    commands.add_parser('init')
    for action, fields in (('register',('agent','session')),('allow',('owner','peer')),
                           ('issue',('session','file')),('revoke',('file',)),('admin',('session',)),
                           ('prune-session',('session',)),('prune-dead',()),('session-exists',('session',)),
                           ('revoke-session',('session',)),
                           ('flush',())):
        command = commands.add_parser(action)
        for field in fields:
            command.add_argument(field,type=Path if field=='file' else str)
    commands.choices['register'].add_argument('--admin',action='store_true')
    commands.choices['admin'].add_argument('--agent',help='promote only a session with this agent label')
    commands.choices['session-exists'].add_argument('--agent',help='exit 5 if the session carries another agent label')
    commands.choices['flush'].add_argument('--yes',action='store_true',help='required: deletes every session, mailbox and message')
    command = commands.add_parser('invite')
    for field in ('agent','session','origin'):
        command.add_argument(field)
    command.add_argument('--ttl-minutes',type=int,default=identity.INVITE_TTL_MINUTES)
    command.add_argument('--admin',action='store_true')
    cfg = parser.parse_args()
    root = root_path()
    os.umask(0o077)
    if cfg.action == 'init':
        bootstrap(root)
        return
    store = load(root)
    if cfg.action == 'register':
        try:
            register(store,cfg.agent,cfg.session,admin=cfg.admin)
        except sqlite3.IntegrityError:
            sys.exit(exists())
    elif cfg.action == 'invite':
        try:
            url = invite(store,cfg.agent,cfg.session,cfg.origin,cfg.ttl_minutes,admin=cfg.admin)
        except sqlite3.IntegrityError:
            sys.exit(exists())
        print(url)
        print(identity.join_command(url))
    elif cfg.action == 'admin':
        outcome = promote(store,cfg.session,cfg.agent)
        if outcome != 'promoted':
            print(outcome,file=sys.stderr)
            sys.exit(4 if outcome == 'unknown' else 5)
        print(f'admin {cfg.session}')
    elif cfg.action == 'prune-session':
        outcome = prune_session(store,cfg.session)
        if outcome != 'pruned':
            print(outcome,file=sys.stderr)
            sys.exit(4 if outcome == 'unknown' else 5)
        print(f'pruned {cfg.session}')
    elif cfg.action == 'prune-dead':
        pruned = prune_dead(store)
        for session in pruned:
            print(f'pruned {session}')
        print(f'{len(pruned)} pruned')
    elif cfg.action == 'session-exists':
        outcome = session_exists(store,cfg.session,cfg.agent)
        if outcome != 'exists':
            print(outcome,file=sys.stderr)
            sys.exit(4 if outcome == 'unknown' else 5)
    elif cfg.action == 'revoke-session':
        count = revoke_session(store,cfg.session)
        if count is None:
            print('unknown',file=sys.stderr)
            sys.exit(4)
        print(f'revoked {cfg.session} {count}')
    elif cfg.action == 'flush':
        if not cfg.yes:
            print('refusing to flush without --yes',file=sys.stderr)
            sys.exit(2)
        counts = flush(store)
        print('flushed ' + ' '.join(f'{k}={v}' for k, v in counts.items()))
    elif cfg.action == 'allow':
        allow(store,cfg.owner,cfg.peer)
    elif cfg.action == 'issue':
        issue_file(store,cfg.session,cfg.file)
    elif cfg.action == 'revoke':
        revoke_file(store,cfg.file)


if __name__ == '__main__':
    main()
