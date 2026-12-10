"""Derived, read-only console queries over mail.sqlite and the optional audit.sqlite.

Every function takes a ReadDb from a2a.console.db and returns plain dicts. Times are epoch
milliseconds; ``now`` is always passed in. Slow queries (>25 ms) accumulate on ``db.slow``.
Cursors are opaque base64url JSON: the operator may read everything, so no MAC is needed.
"""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import dataclass
import json
import os
import re
from time import sleep

from ..delivery import DEAD as DEAD_SQL  # one definition of a dead session
from .db import ConsoleBusyError, open_readonly

PAGE = 50
EXPORT_BATCH = 200
EXPORT_ATTEMPTS = 3
EXPORT_RETRY_S = 0.05
STATES = ('active', 'expiring', 'expired', 'closed', 'pruned')
LIVE_STATES = ('active', 'expiring')
KINDS = ('opened', 'sent', 'received', 'closed')  # index == kind_rank
MINUTE_MS = 60_000
MAX_SEQ = 2**63 - 1
HEX_PREFIX = re.compile(r'[0-9a-f]{1,64}')

# One definition of mailbox state, shared by every query. Closed wins over pruned and expired.
STATE_SQL = '''CASE
    WHEN m.closed_at IS NOT NULL THEN 'closed'
    WHEN m.pruned_at IS NOT NULL THEN 'pruned'
    WHEN m.expires_at IS NOT NULL AND m.expires_at <= :now THEN 'expired'
    WHEN m.expires_at IS NOT NULL AND m.expires_at - :now < :expiring THEN 'expiring'
    ELSE 'active' END'''
LIVE_SQL = 'm.closed_at IS NULL AND m.pruned_at IS NULL AND (m.expires_at IS NULL OR m.expires_at > :now)'


class NotFound(LookupError):
    pass


class InvalidCursor(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    unacked_ms: int = 10 * MINUTE_MS
    expiring_ms: int = 60 * MINUTE_MS
    empty_ms: int = 60 * MINUTE_MS
    auth_failures: int = 5
    unavailable_burst: int = 3
    alert_window_ms: int = 15 * MINUTE_MS
    search_window: int = 5_000
    activity_window: int = 5_000  # newest rows per source table scanned by Activity and Sessions
    unacked_window: int = 500  # newest messages per mailbox checked for missing receipts
    overview_limit: int = 200


def encode_cursor(**fields):
    raw = json.dumps(fields, separators=(',', ':')).encode()
    return urlsafe_b64encode(raw).decode().rstrip('=')


def decode_cursor(token, **types):
    """Return the cursor's fields, which must be exactly `types` with matching value types."""
    try:
        data = json.loads(urlsafe_b64decode(token + '=' * (-len(token) % 4)))
    except ValueError:
        raise InvalidCursor(token[:16]) from None
    if (not isinstance(data, dict) or data.keys() != types.keys()
            or any(isinstance(data[k], bool) or not isinstance(data[k], t) for k, t in types.items())):
        raise InvalidCursor(token[:16])
    return data


def placeholders(prefix, values):
    names = {f'{prefix}{i}': v for i, v in enumerate(values)}
    return ','.join(f':{n}' for n in names), names


def page(rows, limit):
    return rows[:limit], len(rows) > limit


# ---- mailboxes -------------------------------------------------------------------------------

def mailbox_rows(db, now, settings, *, states=STATES, owner=None, after=None, mailbox=None, limit=PAGE):
    marks, names = placeholders('s', states)
    rows = db.query('mailboxes', f'''
        SELECT * FROM (
            SELECT m.seq, m.id, m.type, m.name, m.owner, m.created_at, m.expires_at, m.closed_at,
                   m.emptied_at, m.pruned_at,
                   {STATE_SQL} AS state,
                   (SELECT COUNT(*) FROM messages g WHERE g.mailbox = m.id) AS messages,
                   (SELECT created_at FROM messages g WHERE g.mailbox = m.id
                        ORDER BY g.seq DESC LIMIT 1) AS last_message_at
            FROM mailboxes m
            WHERE (:owner IS NULL OR m.owner = :owner) AND (:after IS NULL OR m.seq < :after)
              AND (:mailbox IS NULL OR m.id = :mailbox))
        WHERE state IN ({marks}) ORDER BY seq DESC LIMIT :limit''',
        {'now': now, 'expiring': settings.expiring_ms, 'owner': owner, 'after': after,
         'mailbox': mailbox, 'limit': limit, **names})
    return [dict(r) for r in rows]


def people(db, ids):
    """Owner first, then participants, per mailbox, with credential counts.

    A channel's participants are its members, owner included, so each member is listed once:
    role 'owner' for the current owner, else 'member'. A channel may have no owner."""
    marks, names = placeholders('b', ids)
    rows = db.query('people', f'''
        SELECT x.mailbox, x.session, x.role, s.agent,
               (SELECT COUNT(*) FROM credentials c WHERE c.session_id = x.session AND c.revoked = 0)
                   AS active_credentials,
               (SELECT COUNT(*) FROM credentials c WHERE c.session_id = x.session AND c.revoked = 1)
                   AS revoked_credentials
        FROM (SELECT id AS mailbox, owner AS session, 'owner' AS role FROM mailboxes
                  WHERE id IN ({marks}) AND type <> 'channel'
              UNION ALL
              SELECT p.mailbox, p.session, CASE WHEN m.type <> 'channel' THEN 'participant'
                         WHEN p.session = m.owner THEN 'owner' ELSE 'member' END
              FROM participants p JOIN mailboxes m ON m.id = p.mailbox WHERE p.mailbox IN ({marks})) x
        JOIN logical_sessions s ON s.id = x.session
        ORDER BY x.mailbox, x.role <> 'owner', x.session''', names)
    result = {i: [] for i in ids}
    for row in rows:
        result[row['mailbox']].append({k: row[k] for k in
            ('session', 'role', 'agent', 'active_credentials', 'revoked_credentials')})
    return result


def pending(db, ids, now, settings):
    """Per mailbox: recent messages with at least one recipient lacking a receipt, and how many are overdue.

    Only the newest `unacked_window` messages of each mailbox are checked (index scan), so cost does
    not grow with mailbox size; `decorate` flags mailboxes where that window was exceeded.
    """
    result = {}
    for box in ids:
        row = db.one('unacked', '''
            WITH recent AS (SELECT id, sender, created_at FROM messages WHERE mailbox = :box
                            ORDER BY seq DESC LIMIT :window),
                 members AS (SELECT owner AS session FROM mailboxes WHERE id = :box
                             UNION SELECT session FROM participants WHERE mailbox = :box)
            SELECT COUNT(DISTINCT m.id) AS unacked, MIN(m.created_at) AS oldest_unacked_at,
                   COUNT(DISTINCT CASE WHEN m.created_at < :cutoff THEN m.id END) AS overdue
            FROM recent m JOIN members x ON x.session <> m.sender
            LEFT JOIN receipts r ON r.message = m.id AND r.caller = x.session
            WHERE r.message IS NULL''',
            {'box': box, 'window': settings.unacked_window, 'cutoff': now - settings.unacked_ms})
        result[box] = dict(row)
    return result


def decorate(db, now, settings, boxes):
    if not boxes:
        return boxes
    ids = [b['id'] for b in boxes]
    who = people(db, ids)
    owed = pending(db, ids, now, settings)
    for box in boxes:
        box['participants'] = who[box['id']]
        due = owed[box['id']]
        box['unacked'] = due['unacked']
        box['overdue'] = due['overdue']
        box['oldest_unacked_at'] = due['oldest_unacked_at']
        box['unacked_capped'] = box['messages'] > settings.unacked_window
        box['expires_in_ms'] = None if box['expires_at'] is None else box['expires_at'] - now
        box['last_activity_at'] = max(box['created_at'], box['last_message_at'] or 0)
    return boxes


def list_mailboxes(db, now, settings, *, states=STATES, owner=None, after=None, limit=PAGE):
    cursor = None if after is None else decode_cursor(after, seq=int)['seq']
    boxes, more = page(mailbox_rows(db, now, settings, states=states, owner=owner, after=cursor,
                                    limit=limit + 1), limit)
    decorate(db, now, settings, boxes)
    return {'items': boxes, 'next_cursor': encode_cursor(seq=boxes[-1]['seq']) if more else None}


def get_mailbox(db, now, settings, mailbox_id):
    boxes = decorate(db, now, settings, mailbox_rows(db, now, settings, mailbox=mailbox_id, limit=1))
    if not boxes:
        raise NotFound(mailbox_id)
    return boxes[0]


# ---- messages --------------------------------------------------------------------------------

def message_rows(db, box, after_seq, limit, *, meta, before_seq=None):
    """Messages in seq order: the first `limit` after `after_seq`, or the last `limit` before `before_seq`."""
    if before_seq is None:
        rows = db.query('messages', '''
            SELECT seq, id, sender, created_at, body, length(body) AS bytes FROM messages
            WHERE mailbox = ? AND seq > ? ORDER BY seq LIMIT ?''', (box['id'], after_seq, limit))
    else:
        rows = db.query('messages', '''
            SELECT seq, id, sender, created_at, body, length(body) AS bytes FROM messages
            WHERE mailbox = ? AND seq < ? ORDER BY seq DESC LIMIT ?''', (box['id'], before_seq, limit))[::-1]
    items = []
    for row in rows:
        body = json.loads(row['body'])
        items.append({'seq': row['seq'], 'id': row['id'], 'sender': row['sender'],
                      'created_at': row['created_at'], 'bytes': row['bytes'], 'text': body['text'],
                      'data': body.get('data'), 'raw': row['body'], 'receipts': []})
    if not items:
        return items
    ids = {m['id']: m for m in items}
    marks, names = placeholders('m', ids)
    acked = {}
    for r in db.query('receipts', f'SELECT message, caller, received_at FROM receipts WHERE message IN ({marks})', names):
        acked[(r['message'], r['caller'])] = r['received_at']
    for item in items:
        item['receipts'] = [{'session': p['session'], 'received_at': acked.get((item['id'], p['session']))}
                            for p in box['participants'] if p['session'] != item['sender']]
    if meta:
        # write_results.target is '' for sends, so the message is matched through its stored result.
        for r in db.query('write_meta', f'''
                SELECT json_extract(result, '$.id') AS message, key, hex(request_hash) AS request_hash
                FROM write_results WHERE mailbox = :box AND action = 'send'
                  AND json_extract(result, '$.id') IN ({marks})''', {'box': box['id'], **names}):
            ids[r['message']]['idempotency_key'] = r['key']
            ids[r['message']]['request_hash'] = r['request_hash'].lower()
    return items


def list_messages(db, now, settings, mailbox_id, *, after=None, before=None, tail=False, limit=PAGE):
    """One page of a thread, oldest first.

    Default and `after` page forward from the start (`next_cursor`). `tail` returns the newest page and
    `before` the page preceding a cursor; both page backward through `older_cursor`.
    """
    box = get_mailbox(db, now, settings, mailbox_id)
    if not tail and before is None:
        cursor = 0 if after is None else decode_cursor(after, seq=int)['seq']
        items, more = page(message_rows(db, box, cursor, limit + 1, meta=True), limit)
        return {'mailbox': box, 'items': items, 'older_cursor': None,
                'next_cursor': encode_cursor(seq=items[-1]['seq']) if more else None}
    bound = MAX_SEQ if before is None else decode_cursor(before, seq=int)['seq']
    rows = message_rows(db, box, None, limit + 1, meta=True, before_seq=bound)
    more = len(rows) > limit
    items = rows[1:] if more else rows
    return {'mailbox': box, 'items': items, 'next_cursor': None,
            'older_cursor': encode_cursor(seq=items[0]['seq']) if more else None}


def iter_mailbox_export(path, mailbox_id, now, settings, *, timeout_ms, batch=EXPORT_BATCH, slow=None):
    """Yield the mailbox record, then its messages with receipts, one short read transaction per batch.

    Nothing is held between yields, so a slow consumer never blocks writers. Each batch is
    consistent; the export as a whole is not a point-in-time snapshot.
    """
    last, first = 0, True
    while True:
        for attempt in range(EXPORT_ATTEMPTS):  # a busy batch is retried; the stream is already under way
            try:
                with open_readonly(path, timeout_ms=timeout_ms) as db:
                    box = get_mailbox(db, now, settings, mailbox_id)  # NotFound if pruned mid-export
                    items = message_rows(db, box, last, batch, meta=False)
                    if slow is not None:
                        slow.extend(db.slow)
                break
            except ConsoleBusyError:
                if attempt == EXPORT_ATTEMPTS - 1:
                    raise
                sleep(EXPORT_RETRY_S)
        if first:
            yield {'record': 'mailbox', **{k: v for k, v in box.items() if k != 'last_message_at'}}
            first = False
        for item in items:
            yield {'record': 'message', **{k: v for k, v in item.items() if k != 'raw'}}
        if len(items) < batch:
            return
        last = items[-1]['seq']


# ---- sessions and grants ---------------------------------------------------------------------

def audit_usage(audit, column):
    if audit is None:
        return {}
    rows = audit.query('audit_usage', f'''SELECT {column} AS who, COUNT(*) AS requests, MAX(at) AS last_seen
        FROM requests WHERE {column} IS NOT NULL GROUP BY {column}''')
    return {r['who']: {'requests': r['requests'], 'last_seen': r['last_seen']} for r in rows}


DEAD_SHOWN = 20  # dead session IDs listed by name in the prune confirm


def list_sessions(db, now, settings, audit=None, *, after=None, limit=PAGE):
    cursor = None if after is None else decode_cursor(after, id=str)['id']
    sessions, more = page([dict(r) for r in db.query('sessions', '''
        SELECT id, agent FROM logical_sessions WHERE (:after IS NULL OR id > :after)
        ORDER BY id LIMIT :limit''', {'after': cursor, 'limit': limit + 1})], limit)
    # No index on messages.sender or receipts.caller: aggregate only the newest rows of each table.
    window = {'window': settings.activity_window}
    sent = {r[0]: (r[1], r[2]) for r in db.query('sent', '''SELECT sender, COUNT(*), MAX(created_at) FROM
        (SELECT sender, created_at FROM messages ORDER BY seq DESC LIMIT :window) GROUP BY sender''', window)}
    acked = {r[0]: r[1] for r in db.query('acked', '''SELECT caller, MAX(received_at) FROM
        (SELECT caller, received_at FROM receipts ORDER BY rowid DESC LIMIT :window) GROUP BY caller''', window)}
    sticky = {r[0]: r[1] for r in db.query('sticky', "SELECT owner, id FROM mailboxes WHERE type = 'sticky'")}
    live = {r[0]: r[1] for r in db.query('live', f'''
        SELECT s, COUNT(*) FROM (SELECT m.owner AS s, m.id FROM mailboxes m WHERE {LIVE_SQL}
            UNION SELECT p.session, p.mailbox FROM participants p JOIN mailboxes m ON m.id = p.mailbox
            WHERE {LIVE_SQL}) GROUP BY s''', {'now': now})}
    creds, grants_out, grants_in = {}, {}, {}
    for r in db.query('credentials', 'SELECT digest, session_id, revoked FROM credentials ORDER BY digest'):
        creds.setdefault(r['session_id'], []).append({'digest': r['digest'].hex(), 'revoked': bool(r['revoked'])})
    for r in db.query('grants', 'SELECT owner_id, peer_id FROM approved_peers ORDER BY owner_id, peer_id'):
        grants_out.setdefault(r['owner_id'], []).append(r['peer_id'])
        grants_in.setdefault(r['peer_id'], []).append(r['owner_id'])
    by_session, by_digest = audit_usage(audit, 'actor'), audit_usage(audit, 'credential')
    for s in sessions:
        mine = creds.get(s['id'], [])
        for c in mine:
            c['usage'] = by_digest.get(c['digest']) if audit is not None else None
        s['credentials'] = mine
        s['active_credentials'] = sum(not c['revoked'] for c in mine)
        s['revoked_credentials'] = sum(c['revoked'] for c in mine)
        s['sticky_mailbox'] = sticky.get(s['id'])
        s['live_mailboxes'] = live.get(s['id'], 0)
        s['messages_sent'], newest_sent = sent.get(s['id'], (0, None))
        newest = [t for t in (newest_sent, acked.get(s['id'])) if t is not None]
        s['last_activity_at'] = max(newest) if newest else None
        s['grants_out'], s['grants_in'] = grants_out.get(s['id'], []), grants_in.get(s['id'], [])
        s['requests'] = by_session.get(s['id']) if audit is not None else None
        seen = [t for t in (s['last_activity_at'], (s['requests'] or {}).get('last_seen')) if t is not None]
        s['last_seen_at'] = max(seen) if seen else None
    # Across every page, so the UI's PRUNE ALL DEAD confirm names what the mailbox will delete.
    # Same rule as delivery.DEAD: no unrevoked credential and no unused, unexpired invite.
    dead = [r[0] for r in db.query('dead_sessions', f'SELECT s.id FROM logical_sessions s WHERE {DEAD_SQL} ORDER BY s.id',
                                   {'now': now})]
    invited = {r[0] for r in db.query('pending_invites', '''SELECT DISTINCT session_id FROM invites
        WHERE used_at IS NULL AND expires_at > :now''', {'now': now})}
    for s in sessions:
        s['pending_invite'] = s['id'] in invited
    return {'items': sessions, 'next_cursor': encode_cursor(id=sessions[-1]['id']) if more else None,
            'audit_available': audit is not None, 'window': settings.activity_window,
            'dead': {'count': len(dead), 'ids': dead[:DEAD_SHOWN]}}


def get_grants(db, now):
    sessions = [dict(r) for r in db.query('grant_sessions', 'SELECT id, agent FROM logical_sessions ORDER BY id')]
    grants = [dict(r, used=bool(r['used'])) for r in db.query('grants', f'''
        SELECT g.owner_id AS owner, g.peer_id AS peer,
               EXISTS (SELECT 1 FROM mailboxes m JOIN participants p ON p.mailbox = m.id
                       WHERE m.type = 'temporary' AND m.owner = g.owner_id AND p.session = g.peer_id
                         AND {LIVE_SQL}) AS used
        FROM approved_peers g ORDER BY g.owner_id, g.peer_id''', {'now': now})]
    return {'sessions': sessions, 'grants': grants}


# ---- activity and search ---------------------------------------------------------------------

# Each branch reads only the newest `activity_window` rows of its table (no index on the timestamps).
# Every branch yields (ts, kind_rank, native_key, mailbox, session, message). native_key is unique
# within a kind and fixed-width/text so one text comparison orders every kind correctly.
ACTIVITY = (
    "SELECT created_at AS ts, 0 AS kind_rank, printf('%020d', seq) AS native_key, id AS mailbox,"
    " owner AS session, NULL AS message FROM (SELECT * FROM mailboxes ORDER BY seq DESC LIMIT :window)",
    "SELECT created_at AS ts, 1 AS kind_rank, printf('%020d', seq) AS native_key, mailbox,"
    " sender AS session, id AS message FROM (SELECT * FROM messages ORDER BY seq DESC LIMIT :window)",
    "SELECT r.received_at AS ts, 2 AS kind_rank, r.message || ':' || r.caller AS native_key,"
    " g.mailbox, r.caller AS session, r.message"
    " FROM (SELECT * FROM receipts ORDER BY rowid DESC LIMIT :window) r JOIN messages g ON g.id = r.message",
    "SELECT closed_at AS ts, 3 AS kind_rank, printf('%020d', seq) AS native_key, id AS mailbox,"
    " owner AS session, NULL AS message"
    " FROM (SELECT * FROM mailboxes ORDER BY seq DESC LIMIT :window) WHERE closed_at IS NOT NULL",
)


def list_activity(db, settings, *, session=None, mailbox=None, kinds=KINDS, since=None, until=None,
                  after=None, limit=PAGE):
    c = {'ts': None, 'rank': None, 'key': None} if after is None else decode_cursor(after, ts=int, rank=int, key=str)
    branches = ' UNION ALL '.join(f'''SELECT * FROM ({ACTIVITY[KINDS.index(k)]})
        WHERE (:mailbox IS NULL OR mailbox = :mailbox) AND (:session IS NULL OR session = :session)
          AND (:since IS NULL OR ts >= :since) AND (:until IS NULL OR ts < :until)
          AND (:c_ts IS NULL OR (ts, kind_rank, native_key) < (:c_ts, :c_rank, :c_key))''' for k in kinds)
    rows = db.query('activity', f'SELECT * FROM ({branches}) ORDER BY ts DESC, kind_rank DESC, native_key DESC LIMIT :limit',
                    {'mailbox': mailbox, 'session': session, 'since': since, 'until': until,
                     'c_ts': c['ts'], 'c_rank': c['rank'], 'c_key': c['key'], 'limit': limit + 1,
                     'window': settings.activity_window})
    items, more = page([{'ts': r['ts'], 'kind': KINDS[r['kind_rank']], 'key': r['native_key'],
                         'mailbox': r['mailbox'], 'session': r['session'], 'message': r['message'],
                         'rank': r['kind_rank']} for r in rows], limit)
    return {'items': items, 'next_cursor': encode_cursor(
        ts=items[-1]['ts'], rank=items[-1]['rank'], key=items[-1]['key']) if more else None,
            'window': settings.activity_window}


def search_messages(db, settings, query, *, sender=None, mailbox=None, data_type=None,
                    since=None, until=None, limit=PAGE):
    """Case-sensitive substring over the decoded text, within the newest `search_window` messages."""
    window = {'window': settings.search_window}
    scanned = db.scalar('search_scanned', 'SELECT COUNT(*) FROM (SELECT 1 FROM messages ORDER BY seq DESC LIMIT :window)', window)
    rows = db.query('search', '''
        WITH recent AS (SELECT seq, id, mailbox, sender, created_at, body FROM messages
                        ORDER BY seq DESC LIMIT :window)
        SELECT seq, id, mailbox, sender, created_at, json_extract(body, '$.text') AS text,
               json_extract(body, '$.data.type') AS data_type
        FROM recent
        WHERE instr(json_extract(body, '$.text'), :q) > 0
          AND (:sender IS NULL OR sender = :sender) AND (:mailbox IS NULL OR mailbox = :mailbox)
          AND (:data_type IS NULL OR json_extract(body, '$.data.type') = :data_type)
          AND (:since IS NULL OR created_at >= :since) AND (:until IS NULL OR created_at < :until)
        ORDER BY seq DESC LIMIT :limit''',
        {**window, 'q': query, 'sender': sender, 'mailbox': mailbox, 'data_type': data_type,
         'since': since, 'until': until, 'limit': limit})
    return {'items': [dict(r) for r in rows], 'scanned': scanned, 'window': settings.search_window}


# ---- request history (audit.sqlite) ----------------------------------------------------------

def list_requests(audit, now, *, session=None, credential=None, action=None, status_class=None,
                  since=None, until=None, after=None, limit=PAGE, bucket_minutes=60, include_body=False):
    if audit is None:
        return {'available': False, 'items': [], 'next_cursor': None, 'buckets': []}
    if credential is not None and not HEX_PREFIX.fullmatch(credential):
        raise ValueError('credential filter must be a lowercase hex prefix')
    cursor = None if after is None else decode_cursor(after, seq=int)['seq']
    columns = ('seq, at, actor, credential, action, target, status, code, duration_ms, req_bytes, resp_bytes,'
               ' user_agent, idempotency_key, replayed, cursor_seq, result_id, participants, items, detail'
               + (', body' if include_body else ''))
    rows = audit.query('requests', f'''SELECT {columns} FROM requests
        WHERE (:session IS NULL OR actor = :session)
          AND (:credential IS NULL OR credential LIKE :credential || '%')
          AND (:action IS NULL OR action = :action)
          AND (:class IS NULL OR status BETWEEN :class * 100 AND :class * 100 + 99)
          AND (:since IS NULL OR at >= :since) AND (:until IS NULL OR at < :until)
          AND (:after IS NULL OR seq < :after)
        ORDER BY seq DESC LIMIT :limit''',
        {'session': session, 'credential': credential, 'action': action, 'class': status_class,
         'since': since, 'until': until, 'after': cursor, 'limit': limit + 1})
    items, more = page([dict(r) for r in rows], limit)
    first = (now // MINUTE_MS - bucket_minutes + 1) * MINUTE_MS
    counts = {b['minute']: b for b in audit.query('request_buckets', '''
        SELECT at / 60000 * 60000 AS minute, COUNT(*) AS total, SUM(status >= 400) AS errors
        FROM requests WHERE at >= ? GROUP BY minute''', (first,))}
    buckets = [dict(counts[m]) if m in counts else {'minute': m, 'total': 0, 'errors': 0}
               for m in range(first, first + bucket_minutes * MINUTE_MS, MINUTE_MS)]
    return {'available': True, 'items': items,
            'next_cursor': encode_cursor(seq=items[-1]['seq']) if more else None,
            'buckets': buckets}


def audit_alerts(db, audit, now, settings):
    since = now - settings.alert_window_ms
    row = audit.one('audit_alerts', '''
        SELECT SUM(status = 401) AS auth_failures, SUM(status >= 500) AS server_errors,
               SUM(status = 503) AS unavailable FROM requests WHERE at >= ?''', (since,))
    alerts = []
    if (row['auth_failures'] or 0) >= settings.auth_failures:
        alerts.append({'kind': 'auth_failures', 'count': row['auth_failures']})
    if (row['server_errors'] or 0) > 0:
        alerts.append({'kind': 'server_errors', 'count': row['server_errors']})
    if (row['unavailable'] or 0) >= settings.unavailable_burst:
        alerts.append({'kind': 'unavailable_burst', 'count': row['unavailable']})
    revoked = {r[0].hex() for r in db.query('revoked', 'SELECT digest FROM credentials WHERE revoked = 1')}
    presented = {r[0] for r in audit.query('presented', 'SELECT DISTINCT credential FROM requests WHERE at >= ? AND credential IS NOT NULL', (since,))}
    for digest in sorted(revoked & presented):
        alerts.append({'kind': 'revoked_credential_presented', 'credential': digest[:8]})
    return alerts


def audit_rates(audit, now, settings):
    row = audit.one('audit_rates', '''
        SELECT SUM(at >= :minute) AS per_minute, COUNT(*) AS total, SUM(status >= 400) AS errors
        FROM requests WHERE at >= :since''', {'minute': now - MINUTE_MS, 'since': now - settings.alert_window_ms})
    total = row['total'] or 0
    return {'requests_per_minute': row['per_minute'] or 0,
            'error_rate': (row['errors'] or 0) / total if total else 0.0}


# ---- overview and system ---------------------------------------------------------------------

def get_overview(db, now, settings, audit=None):
    boxes = decorate(db, now, settings, mailbox_rows(db, now, settings, states=LIVE_STATES,
                                                     limit=settings.overview_limit))
    boxes.sort(key=lambda b: b['last_activity_at'], reverse=True)
    live_count = db.scalar('live_count', f'SELECT COUNT(*) FROM mailboxes m WHERE {LIVE_SQL}', {'now': now})
    alerts = []
    for b in boxes:
        if b['overdue']:
            alerts.append({'kind': 'unacked', 'mailbox': b['id'], 'count': b['overdue'], 'oldest_at': b['oldest_unacked_at']})
        if b['state'] == 'expiring':
            alerts.append({'kind': 'expiring', 'mailbox': b['id'], 'expires_in_ms': b['expires_in_ms']})
        for p in b['participants']:
            if p['active_credentials'] == 0:
                alerts.append({'kind': 'no_active_credential', 'mailbox': b['id'], 'session': p['session']})
        if b['messages'] == 0 and now - b['created_at'] > settings.empty_ms:
            alerts.append({'kind': 'empty', 'mailbox': b['id'], 'age_ms': now - b['created_at']})
    result = {'mailboxes': boxes, 'live_count': live_count, 'truncated': live_count > len(boxes),
              'unacked_total': sum(b['unacked'] for b in boxes), 'audit_available': audit is not None}
    if audit is not None:
        alerts += audit_alerts(db, audit, now, settings)
        result.update(audit_rates(audit, now, settings))
    return {**result, 'alerts': alerts}


def get_system(db, audit=None, *, now):
    tables = ('logical_sessions', 'credentials', 'approved_peers', 'mailboxes', 'participants',
              'messages', 'receipts', 'create_keys', 'write_results')
    first, last = db.one('message_span', 'SELECT MIN(created_at), MAX(created_at) FROM messages')
    awaiting, next_expiry = db.one('prune', '''
        SELECT COALESCE(SUM(closed_at IS NOT NULL OR expires_at <= :now), 0),
               MIN(CASE WHEN closed_at IS NULL AND expires_at > :now THEN expires_at END)
        FROM mailboxes WHERE type = 'temporary' ''', {'now': now})
    system = {
        'database': str(db.path), 'size_bytes': db.path.stat().st_size,
        'page_size': db.scalar('page_size', 'PRAGMA page_size'),
        'page_count': db.scalar('page_count', 'PRAGMA page_count'),
        'freelist_count': db.scalar('freelist_count', 'PRAGMA freelist_count'),
        'journal_mode': db.scalar('journal_mode', 'PRAGMA journal_mode'),
        'rows': {t: db.scalar(f'count_{t}', f'SELECT COUNT(*) FROM {t}') for t in tables},
        'oldest_message_at': first, 'newest_message_at': last,
        'prune': {'rule': "temporary mailboxes are deleted once closed or past expires_at; channels with no"
                          " members for 24 h are marked pruned (history kept); checked every 60 s",
                  'awaiting_prune': awaiting, 'next_expiry_at': next_expiry},
        'cursor_key_present': os.path.exists(db.path.parent / 'cursor.key'),  # existence only, never read
        'audit': None}
    if audit is not None:
        oldest, newest = audit.one('audit_span', 'SELECT MIN(at), MAX(at) FROM requests')
        system['audit'] = {'database': str(audit.path), 'size_bytes': audit.path.stat().st_size,
                           'rows': audit.scalar('audit_rows', 'SELECT COUNT(*) FROM requests'),
                           'oldest_at': oldest, 'newest_at': newest}
    return system
