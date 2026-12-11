"""Transactional mailbox operations over validated requests."""
from base64 import urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest, digest
import json
from secrets import token_urlsafe

from . import registry


class Error(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def missing():
    return Error(404, 'not_found')


def canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def timestamp(ms):
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (epoch + timedelta(milliseconds=ms)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def mailbox_json(box, *, original=False, participants=None):
    if box.type == 'channel':
        return {'id':box.id,'type':'channel','name':box.name,'owner':box.owner,
                'members':participants,'created_at':timestamp(box.created_at)}
    result = {'id':box.id,'type':box.type,'owner':box.owner,'created_at':timestamp(box.created_at)}
    if box.expires_at is not None:
        expiry = box.created_at + registry.DAY_MS if original else box.expires_at
        result['expires_at'] = timestamp(expiry)
    if box.type == 'temporary':
        result['participants'] = participants
    return result


class Store:
    def __init__(self, path, cursor_key, *, require_grants=False):
        if len(cursor_key) < 32:
            raise ValueError('cursor key must have at least 32 bytes')
        self.path = path
        self.cursor_key = cursor_key
        self.require_grants = require_grants

    def install(self):
        db = registry.connect(self.path)
        try:
            registry.install(db)
            db.executescript('''
                BEGIN;
                CREATE TABLE IF NOT EXISTS messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    id TEXT NOT NULL UNIQUE,
                    mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
                    sender TEXT NOT NULL REFERENCES logical_sessions(id),
                    created_at INTEGER NOT NULL,
                    body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS message_order ON messages(mailbox,seq);
                CREATE TABLE IF NOT EXISTS receipts (
                    message TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                    caller TEXT NOT NULL REFERENCES logical_sessions(id),
                    received_at INTEGER NOT NULL,
                    PRIMARY KEY(message,caller)
                );
                CREATE TABLE IF NOT EXISTS create_keys (
                    caller TEXT NOT NULL REFERENCES logical_sessions(id),
                    key TEXT NOT NULL,
                    mailbox TEXT REFERENCES mailboxes(id) ON DELETE SET NULL,
                    request_hash BLOB NOT NULL,
                    PRIMARY KEY(caller,key)
                );
                CREATE INDEX IF NOT EXISTS create_keys_mailbox ON create_keys(mailbox);
                CREATE TABLE IF NOT EXISTS write_results (
                    mailbox TEXT NOT NULL REFERENCES mailboxes(id) ON DELETE CASCADE,
                    caller TEXT NOT NULL REFERENCES logical_sessions(id),
                    action TEXT NOT NULL,
                    target TEXT NOT NULL,
                    key TEXT NOT NULL,
                    request_hash BLOB NOT NULL,
                    result TEXT NOT NULL,
                    PRIMARY KEY(mailbox,caller,action,target,key)
                );
                COMMIT;
            ''')
        finally:
            db.close()

    def cursor(self, caller, action, mailbox, seq):
        scope = canonical([caller,action,mailbox,seq]).encode('ascii')
        mac = urlsafe_b64encode(digest(self.cursor_key, scope, 'sha256')).decode('ascii').rstrip('=')
        return f'{seq:016x}_{mac}'

    def position(self, caller, action, mailbox, after):
        if after is None:
            return 0
        try:
            seq = int(after[:16], 16)
            if 0 < seq < 2**63 and compare_digest(after, self.cursor(caller, action, mailbox, seq)):
                return seq
        except (ValueError, TypeError):
            pass
        raise Error(400, 'invalid_cursor')

    def run(self, db, caller, action, now, *, mailbox=None, key=None, body=None, after=None, message=None):
        """Caller must hold a read transaction, or BEGIN IMMEDIATE for writes."""
        if not db.in_transaction:
            raise RuntimeError('mailbox operations require a transaction')
        if action == 'open':
            return self.open(db, caller, now, key, body)
        box = None if action == 'list' else registry.get_active(db, caller, mailbox, now)
        if box is None and action != 'list':
            raise missing()
        if action in ('list','read'):
            seq = self.position(caller, action, mailbox, after)
            if action == 'list':
                pairs = [(box.seq,mailbox_json(box,participants=registry.participants(db,box) if box.type != 'sticky' else None)) for box in registry.list_active(db,caller,now,seq)]
            else:
                pairs = [(n, {'id':i,'sender':s,'created_at':timestamp(t), **json.loads(b)})
                         for n,i,s,t,b in db.execute('''SELECT seq,id,sender,created_at,body FROM messages
                         WHERE mailbox=? AND seq>? ORDER BY seq LIMIT ?''', (mailbox,seq,registry.PAGE_SIZE))]
            return 200, {'items':[item for _,item in pairs], 'next_cursor':
                         self.cursor(caller, action, mailbox, pairs[-1][0]) if pairs else after}
        if action == 'close':
            if box.owner != caller:
                raise Error(403, 'owner_required')
            if box.type == 'sticky':
                raise Error(409, 'sticky_not_closable')
        if action == 'ack' and not db.execute('SELECT 1 FROM messages WHERE id=? AND mailbox=?',
                                             (message,mailbox)).fetchone():
            raise missing()
        params = (mailbox,caller,action,message or '',key)
        encoded = canonical(body or {})
        fingerprint = sha256(encoded.encode('ascii')).digest()
        previous = db.execute('''SELECT request_hash,result FROM write_results
            WHERE mailbox=? AND caller=? AND action=? AND target=? AND key=?''',params).fetchone()
        status = 201 if action == 'send' else 200
        if previous:
            if not compare_digest(previous[0],fingerprint):
                raise Error(409, 'idempotency_conflict')
            return status, json.loads(previous[1])
        if action == 'send':
            msg_id = token_urlsafe(24)
            db.execute('INSERT INTO messages (id,mailbox,sender,created_at,body) VALUES (?,?,?,?,?)',
                       (msg_id,mailbox,caller,now,encoded))
            if box.type == 'temporary':
                db.execute('UPDATE mailboxes SET expires_at=? WHERE id=?',(now+registry.DAY_MS,mailbox))
            result = {'id':msg_id,'sender':caller,'created_at':timestamp(now),**body}
        elif action == 'ack':
            db.execute('INSERT INTO receipts VALUES (?,?,?) ON CONFLICT(message,caller) DO NOTHING',
                       (message,caller,now))
            received, = db.execute('SELECT received_at FROM receipts WHERE message=? AND caller=?',
                                   (message,caller)).fetchone()
            result = {'message_id':message,'received_at':timestamp(received)}
        elif action == 'close':
            if box.type == 'channel':
                registry.close_mailbox_channel(db,mailbox,now)
            else:
                db.execute('UPDATE mailboxes SET closed_at=? WHERE id=?',(now,mailbox))
            result = {'closed_at':timestamp(now)}
        else:
            raise ValueError('unknown mailbox operation')
        db.execute('INSERT INTO write_results VALUES (?,?,?,?,?,?,?)',(*params,fingerprint,canonical(result)))
        return status, result

    def open(self, db, caller, now, key, body):
        peers = sorted(body.get('participants',[]))
        fingerprint = sha256(canonical([body['type'],peers]).encode('ascii')).digest()
        previous = db.execute('SELECT mailbox,request_hash FROM create_keys WHERE caller=? AND key=?',
                              (caller,key)).fetchone()
        if previous:
            box = registry.get_active(db,caller,previous[0],now)
            if box is None:
                raise missing()
            if not compare_digest(previous[1],fingerprint):
                raise Error(409, 'idempotency_conflict')
        else:
            try:
                box = (registry.open_sticky(db,caller,now) if body['type'] == 'sticky' else
                       registry.open_temporary(db,caller,peers,now,require_grants=self.require_grants))
            except registry.UnknownPeer:
                raise missing() from None
            except registry.UnapprovedPeer:
                raise Error(403, 'unapproved_peer') from None
            except ValueError:
                raise Error(400, 'invalid_request') from None
            db.execute('INSERT INTO create_keys VALUES (?,?,?,?)',(caller,key,box.id,fingerprint))
        return (201 if box.type == 'temporary' else 200), mailbox_json(box,original=True,participants=registry.participants(db,box) if box.type == 'temporary' else None)

    def prune(self, now):
        db = registry.connect(self.path)
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                return db.execute('''DELETE FROM mailboxes WHERE type='temporary'
                    AND (closed_at IS NOT NULL OR expires_at<=?)''', (now,)).rowcount + registry.prune_channels(db,now)
        finally:
            db.close()


# ---- Session pruning (admin) -------------------------------------------------------------------
# A session is dead once it holds no unrevoked credential and no pending invite (unused and
# unexpired at :now). A just-invited session is alive; one whose invite lapsed unused is dead.

DEAD = '''NOT EXISTS (SELECT 1 FROM credentials c WHERE c.session_id = s.id AND c.revoked = 0)
    AND NOT EXISTS (SELECT 1 FROM invites i WHERE i.session_id = s.id AND i.used_at IS NULL AND i.expires_at > :now)'''


def is_dead(db, session, now):
    return db.execute(f'SELECT 1 FROM logical_sessions s WHERE s.id=:id AND {DEAD}',
                      {'id': session, 'now': now}).fetchone() is not None


def dead_sessions(db, now, exclude=None):
    return [r[0] for r in db.execute(f'SELECT s.id FROM logical_sessions s WHERE {DEAD} AND s.id IS NOT :ex ORDER BY s.id',
                                     {'now': now, 'ex': exclude})]


def delete_session(db, session):
    """Delete a session and every row that references it. The caller holds BEGIN IMMEDIATE.

    messages.sender and receipts.caller are foreign keys, so the session's messages in other
    sessions' mailboxes go too, with their receipts and the ack results that point at them.
    Sticky and temporary mailboxes it owns go with everything in them, other participants'
    messages included. Channels are never deleted: one it owns loses its owner, its memberships
    go, and a channel left empty starts its 24 h prune clock at the next prune pass."""
    if not db.in_transaction:
        raise RuntimeError('session deletion requires a transaction')
    sent = 'SELECT id FROM messages WHERE sender=:s'
    for statement in (
        "UPDATE mailboxes SET owner=NULL WHERE type='channel' AND owner=:s",
        "DELETE FROM mailboxes WHERE owner=:s AND type<>'channel'",  # cascades messages, receipts, participants, write_results
        f"DELETE FROM write_results WHERE action='ack' AND target IN ({sent})",  # no FK on target
        "DELETE FROM write_results WHERE caller=:s",
        "DELETE FROM receipts WHERE caller=:s",
        "DELETE FROM messages WHERE sender=:s",  # cascades others' receipts on them
        "DELETE FROM participants WHERE session=:s",
        "DELETE FROM create_keys WHERE caller=:s",
        "DELETE FROM invite_keys WHERE caller=:s",
        "DELETE FROM invites WHERE session_id=:s",
        "DELETE FROM approved_peers WHERE owner_id=:s OR peer_id=:s",
        "DELETE FROM credentials WHERE session_id=:s",
    ):
        db.execute(statement, {'s': session})
    return db.execute('DELETE FROM logical_sessions WHERE id=:s', {'s': session}).rowcount == 1


def delete_mailbox(db, mailbox):
    """Delete one mailbox of any type, channels included, with everything in it: messages, their
    receipts, participant/member rows and idempotency results (all ON DELETE CASCADE); create keys
    that pointed at it are set NULL. A deleted channel's name is free again. The caller holds
    BEGIN IMMEDIATE. Returns whether a mailbox was deleted."""
    if not db.in_transaction:
        raise RuntimeError('mailbox deletion requires a transaction')
    return db.execute('DELETE FROM mailboxes WHERE id=?', (mailbox,)).rowcount == 1


def flush(db):
    """Delete every row of every table in the mail DB, schema kept. The caller holds BEGIN IMMEDIATE.
    Tables come from sqlite_master so future ones are covered. Foreign keys are checked at commit,
    when every table is empty, so the delete order does not matter. Returns the counts before.
    SQLite's own sqlite_* tables are kept on purpose: sqlite_sequence keeps the AUTOINCREMENT
    high-water marks, so a seq is never reused under the same cursor key."""
    if not db.in_transaction:
        raise RuntimeError('flush requires a transaction')
    counts = {name: db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
              for name, table in (('sessions', 'logical_sessions'), ('mailboxes', 'mailboxes'), ('messages', 'messages'))}
    db.execute('PRAGMA defer_foreign_keys = ON')
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")]
    for table in tables:
        db.execute(f'DELETE FROM "{table}"')
    return counts
