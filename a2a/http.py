"""WSGI transport for the v1 HTTP JSON contract."""
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
from http import HTTPStatus
import json
import logging
from pathlib import Path
import re
import sqlite3
from time import monotonic, sleep, time_ns
import traceback
from urllib.parse import parse_qs

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from . import delivery, identity, registry

MAX_BODY = 32768
ID = r'([A-Za-z0-9_-]{1,128})'
NAME = r'([a-z0-9][a-z0-9-]{0,47})'
ROUTES = [(method, re.compile(path), action, schema) for method,path,action,schema in (
    ('GET',r'/v1/session','session',None),
    ('GET',r'/v1/peers','peers',None),
    ('POST',r'/v1/invites','invite','InviteRequest'),
    ('GET',r'/v1/mailboxes','list',None),
    ('POST',r'/v1/mailboxes','open','Open'),
    ('GET',rf'/v1/mailboxes/{ID}/messages','read',None),
    ('POST',rf'/v1/mailboxes/{ID}/messages','send','Send'),
    ('POST',rf'/v1/mailboxes/{ID}/messages/{ID}/ack','ack','Empty'),
    ('POST',rf'/v1/mailboxes/{ID}/close','close','Empty'),
    ('DELETE',rf'/v1/sessions/{ID}','prune_session',None),
    ('DELETE',rf'/v1/mailboxes/{ID}','delete_mailbox',None),
    ('POST',r'/v1/sessions/prune','prune_sessions','Empty'),
    ('POST',r'/v1/admin/flush','flush','FlushRequest'),
    ('GET',r'/v1/channels','channels',None),
    ('POST',r'/v1/channels','create_channel','ChannelCreate'),
    ('POST',rf'/v1/channels/{NAME}/join','join','Empty'),
    ('POST',rf'/v1/channels/{NAME}/leave','leave','Empty'),
    ('POST',rf'/v1/channels/{NAME}/close','close_channel','Empty'),
)]
ADMIN = {'invite','prune_session','prune_sessions','delete_mailbox','flush'}
# Deletes are idempotent by nature (and a flush wipes the key table): no Idempotency-Key, no query string.
KEYLESS = {'prune_session','prune_sessions','delete_mailbox','flush'}
# Addressed by channel name: resolved to the live channel's mailbox id before replay checks and audit.
NAMED = {'join','leave','close_channel'}
WAIT_POLL = 0.5
SCHEMA = json.loads((Path(__file__).resolve().parent.parent / 'contract/v1/schema.json').read_bytes())
VALIDATORS = {name: Draft202012Validator({**SCHEMA, '$ref': f'#/$defs/{name}'})
              for name in ('PageQuery','Open','Send','Empty','Enroll','InviteRequest','FlushRequest',
                           'Register','ChannelCreate','WaitRequest')}
LOG = logging.getLogger('a2a.audit')


class Rejected(delivery.Error):
    """A delivery.Error that also says which validation step refused the request."""
    def __init__(self, status, code, detail):
        super().__init__(status, code)
        self.detail = detail


def invalid(detail):
    return Rejected(400, 'invalid_request', detail)


def check(name, data, fail):
    bad = best_match(VALIDATORS[name].iter_errors(data))
    if bad is not None:
        # Schema path only: it comes from the contract, never from client input.
        raise fail(name + '/' + '/'.join(str(part) for part in bad.absolute_schema_path))


def pairs(values):
    result = dict(values)
    if len(result) != len(values):
        raise ValueError('duplicate key')
    return result


def constant(_):
    raise ValueError('non-JSON number')


def inputs(env, schema, action=None):
    query = env.get('QUERY_STRING','')
    if action in KEYLESS:
        if query:
            raise invalid('query_not_allowed')
        return {'body':json_body(env,schema)} if schema is not None else {}
    if schema is None:
        def code(detail):
            return Rejected(400,'invalid_cursor',detail)
        if len(query) > 3078:
            raise code('query_length')
        try:
            fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
        except ValueError:
            raise code('query_syntax') from None
        data = {k:v[0] for k,v in fields.items()}
        check('PageQuery',data,code)
        return {'after':data.get('after')}
    if query:
        raise invalid('query_not_allowed')
    key = env.get('HTTP_IDEMPOTENCY_KEY','')
    if not identity.IDENTIFIER.fullmatch(key):
        raise invalid('idempotency_key')
    return {'key':key,'body':json_body(env,schema)}


def json_body(env, schema):
    length = env.get('CONTENT_LENGTH') or '0'
    if re.fullmatch(r'[0-9]{1,10}',length) is None:
        raise invalid('content_length')
    length = int(length)
    if length > MAX_BODY:
        raise delivery.Error(413,'payload_too_large')
    if length:
        if env.get('CONTENT_TYPE','').partition(';')[0].strip().lower() != 'application/json':
            raise delivery.Error(415,'unsupported_media_type')
        raw = env['wsgi.input'].read(length)
        if len(raw) != length:
            raise invalid('body_truncated')
        try:
            data = json.loads(raw.decode('utf-8'),object_pairs_hook=pairs,parse_constant=constant)
            json.dumps(data,ensure_ascii=False,allow_nan=False).encode('utf-8')
        except (ValueError, UnicodeError, RecursionError):
            raise invalid('body_json') from None
    elif schema == 'Empty':
        data = {}
    else:
        raise invalid('body_required')
    check(schema,data,invalid)
    return data


def clock_ms():
    return time_ns() // 1_000_000


def log_event(event):
    LOG.info('%s',json.dumps(event,separators=(',',':')))


def request_bytes(env):
    length = env.get('CONTENT_LENGTH') or ''
    return int(length) if re.fullmatch(r'[0-9]{1,10}',length) else 0


def replay_exists(db, actor, action, target, message, key):
    if action in ('open','create_channel'):
        return db.execute('SELECT 1 FROM create_keys WHERE caller=? AND key=?',(actor,key)).fetchone() is not None
    return db.execute('SELECT 1 FROM write_results WHERE mailbox=? AND caller=? AND action=? AND target=? AND key=?',
                      (target,actor,action,message or '',key)).fetchone() is not None


def log_failure(e):
    # Class and frames only: exception messages may echo client input.
    LOG.error('internal error %s\n%s',type(e).__name__,''.join(traceback.format_tb(e.__traceback__)))


def mint_invite(db, caller, key, body, now, origin):
    """Admin-only. The 201 body holds the plaintext code, so it is never stored for replay:
    a reused Idempotency-Key, like a taken name, is a 409 conflict."""
    if not origin:
        raise delivery.Error(503,'unavailable')
    name, label = body['name'], body.get('label',caller.agent)
    if not all(identity.IDENTIFIER.fullmatch(x) for x in (name,label)):
        raise invalid('identifier')
    if (db.execute('SELECT 1 FROM invite_keys WHERE caller=? AND key=?',(caller.session,key)).fetchone()
            or db.execute('SELECT 1 FROM logical_sessions WHERE id=?',(name,)).fetchone()):
        raise delivery.Error(409,'conflict')
    identity.register(db,identity.Identity(label,name),admin=body.get('admin',False))
    db.execute('INSERT INTO invite_keys (caller, key) VALUES (?, ?)',(caller.session,key))
    expires_at = now + identity.INVITE_TTL_MINUTES*60*1000
    url = f'{origin}/#{identity.create_invite(db,name,expires_at)}'
    return 201, {'session':name,'url':url,'join':identity.join_command(url),'expires_at':expires_at}


def known_credential(db, auth):
    """Hex digest of a presented credential that exists (revoked or not), for audit; never the token."""
    if token := identity.AUTHORIZATION.fullmatch(auth or ''):
        digest = identity.digest(token[1])
        if db.execute('SELECT 1 FROM credentials WHERE digest=?',(digest,)).fetchone():
            return digest.hex()
    return None


def register(db, body, rand):
    """Unauthenticated self-registration. The token stays in `body`, never in args or audit."""
    try:
        created, session = identity.self_register(db,body['token'],nick=body.get('nick'),
                                                  prefix=body.get('prefix'),rand=rand)
    except identity.Conflict:
        raise delivery.Error(409,'conflict') from None
    return (201 if created else 200), {'session':session}


def channel_json(db, box):
    return delivery.mailbox_json(box,participants=registry.channel_members(db,box.id))


def create_channel(db, caller, key, body, now, rand):
    """Idempotent through create_keys, like open; the fingerprint keeps the two apart."""
    fingerprint = sha256(delivery.canonical(['channel',body]).encode('ascii')).digest()
    previous = db.execute('SELECT mailbox,request_hash FROM create_keys WHERE caller=? AND key=?',
                          (caller,key)).fetchone()
    if previous:
        box = registry.get_active(db,caller,previous[0],now)
        if box is None:
            raise delivery.missing()
        if not compare_digest(previous[1],fingerprint):
            raise delivery.Error(409,'idempotency_conflict')
    else:
        try:
            box = registry.create_channel(db,caller,now,name=body.get('name'),project=body.get('project'),rand=rand)
        except registry.NameTaken:
            raise delivery.Error(409,'conflict') from None
        except ValueError:
            raise invalid('channel') from None
        db.execute('INSERT INTO create_keys VALUES (?,?,?,?)',(caller,key,box.id,fingerprint))
    return 201, channel_json(db,box)


def join_channel(store, db, caller, name, now):
    """Membership is a set, so a join is naturally idempotent: no stored result, and the response
    (never untrusted message bodies in write_results) is rebuilt on every call."""
    box = registry.join_channel(db,caller,name,now)
    if box is None:
        raise delivery.missing()
    rows = db.execute('SELECT seq,id,sender,created_at,body FROM messages WHERE mailbox=? ORDER BY seq DESC LIMIT ?',
                      (box.id,registry.PAGE_SIZE)).fetchall()[::-1]
    recent = [{'id':i,'sender':s,'created_at':delivery.timestamp(t),**json.loads(b)} for _,i,s,t,b in rows]
    cursor = store.cursor(caller,'read',box.id,rows[-1][0]) if rows else None
    return 200, {'channel':channel_json(db,box),'recent':recent,'cursor':cursor}


def leave_channel(db, caller, name, now):
    """A retry after a successful leave is a 404, like a close retry."""
    if registry.leave_channel(db,caller,name,now) is None:
        raise delivery.missing()
    return 200, {'left':True}


def ready_counts(db, caller, positions, now):
    """Messages from other senders after each cursor, in mailboxes the caller can still access."""
    ready = {}
    for mailbox, seq in positions.items():
        if registry.get_active(db,caller,mailbox,now) is None:
            continue
        count, = db.execute('SELECT COUNT(*) FROM messages WHERE mailbox=? AND seq>? AND sender<>?',
                            (mailbox,seq,caller)).fetchone()
        if count:
            ready[mailbox] = count
    return ready


def prune_session(db, caller, session, now):
    if session == caller:
        raise invalid('self')
    if db.execute('SELECT 1 FROM logical_sessions WHERE id=?',(session,)).fetchone() is None:
        raise delivery.missing()
    if not delivery.is_dead(db,session,now):  # live credential or pending invite
        raise delivery.Error(409,'session_active')
    delivery.delete_session(db,session)
    return 204, {}


def prune_dead(db, caller, now):
    pruned = delivery.dead_sessions(db,now,exclude=caller)
    for session in pruned:
        delivery.delete_session(db,session)
    return 200, {'pruned':pruned}


def application(store, *, clock=clock_ms, audit=log_event, audit_store=None, public_origin=None,
                self_register=True, rand=None):
    """`rand` (anything with .choice) picks words for generated nicks and channel names; tests inject it."""
    origin = (public_origin or '').rstrip('/')

    def handle(env, start_response):
        started = monotonic()
        at = clock()
        actor = target = message = credential = detail = None
        args = parse_error = None
        cursor_seq = None
        existed = False
        action = 'unknown'
        try:
            if env['REQUEST_METHOD'] == 'POST' and env['PATH_INFO'] == '/v1/enroll':
                # Unauthenticated, like register. The code and token stay out of audit and logs.
                action = 'enroll'
                if env.get('QUERY_STRING'):
                    raise invalid('query_not_allowed')
                # Kept out of args so no audit field can pick it up.
                code = json_body(env,'Enroll')['code']
                with closing(registry.connect(store.path)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    enrolled = identity.redeem_invite(db,code,clock())
                if enrolled is None:
                    raise delivery.missing()
                target, token = enrolled
                status, result = 200, {'token':token}
            elif env['REQUEST_METHOD'] == 'POST' and env['PATH_INFO'] == '/v1/register':
                # Unauthenticated; the client-generated token stays out of audit and logs.
                action = 'register'
                if not self_register:
                    raise delivery.Error(403,'forbidden')
                if env.get('QUERY_STRING'):
                    raise invalid('query_not_allowed')
                body = json_body(env,'Register')
                with closing(registry.connect(store.path)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    status, result = register(db,body,rand)
                target = result['session']
            elif env['REQUEST_METHOD'] == 'POST' and env['PATH_INFO'] == '/v1/wait':
                # Long poll: short read transactions only, never one held across a sleep.
                action = 'wait'
                auth = env.get('HTTP_AUTHORIZATION')
                with closing(registry.connect(store.path)) as db:
                    credential = known_credential(db,auth)
                    with db:
                        db.execute('BEGIN')
                        caller = identity.authenticate(db,auth)
                    if caller is None:
                        raise delivery.Error(401,'unauthenticated')
                    actor = caller.session
                    if env.get('QUERY_STRING'):
                        raise invalid('query_not_allowed')
                    body = json_body(env,'WaitRequest')
                    positions = {}
                    with db:
                        db.execute('BEGIN')
                        now = clock()
                        for mailbox, after in body['cursors'].items():  # access before cursor
                            if registry.get_active(db,actor,mailbox,now) is None:
                                raise delivery.missing()
                            positions[mailbox] = store.position(actor,'read',mailbox,after)
                    deadline = monotonic() + body['timeout']
                    while True:
                        with db:
                            db.execute('BEGIN')
                            if identity.authenticate(db,auth) is None:
                                raise delivery.Error(401,'unauthenticated')
                            ready = ready_counts(db,actor,positions,clock())
                        left = deadline - monotonic()
                        if ready or left <= 0:
                            break
                        sleep(min(WAIT_POLL,left))
                status, result = 200, {'ready':ready}
            else:
                for method,pattern,mapped,schema in ROUTES:
                    if method == env['REQUEST_METHOD'] and (match := pattern.fullmatch(env['PATH_INFO'])):
                        action = mapped
                        ids = match.groups()
                        target = ids[0] if ids else None
                        message = ids[1] if len(ids) == 2 else None
                        break
                else:
                    detail = 'route'
                    raise delivery.missing()
                with closing(registry.connect(store.path)) as db:
                    auth = env.get('HTTP_AUTHORIZATION')
                    credential = known_credential(db,auth)
                    caller = identity.authenticate(db,auth)
                    if caller is None:
                        raise delivery.Error(401,'unauthenticated')
                    actor = caller.session
                    try:
                        args = inputs(env,schema,action)
                        parse_error = None
                    except delivery.Error as e:
                        parse_error = e
                    with db:
                        db.execute('BEGIN IMMEDIATE' if schema is not None or action in KEYLESS else 'BEGIN')
                        caller = identity.authenticate(db,auth)
                        if caller is None:
                            raise delivery.Error(401,'unauthenticated')
                        now = clock()
                        if action in ADMIN and not identity.is_admin(db,actor):
                            raise delivery.Error(403,'forbidden')
                        channel = None
                        if action in NAMED:
                            name = target
                            channel = registry.resolve_channel(db,name)
                            target = channel.id if channel is not None else None
                            if action == 'close_channel':
                                action = 'close'  # the mailbox close, keyed by mailbox id in write_results
                            if channel is None:
                                raise delivery.missing()
                        if parse_error:
                            if (action not in ADMIN and action != 'join' and target is not None
                                    and registry.get_active(db,actor,target,now) is None):
                                raise delivery.missing()
                            raise parse_error
                        if action in ADMIN:
                            pass
                        elif schema is None and args['after'] is not None:
                            try:
                                cursor_seq = store.position(actor,action,target,args['after'])
                            except delivery.Error:
                                pass
                        elif schema is not None:
                            existed = replay_exists(db,actor,action,target,message,args['key'])
                        if action == 'session':
                            status, result = 200, {'session':caller.session,'agent':caller.agent,'admin':identity.is_admin(db,actor)}
                        elif action == 'peers':
                            status, result = 200, {'items':[{'session':s,'agent':a} for s,a in identity.list_peers(db,actor)]}
                        elif action == 'invite':
                            status, result = mint_invite(db,caller,args['key'],args['body'],now,origin)
                            target = result['session']
                        elif action == 'prune_session':
                            status, result = prune_session(db,actor,target,now)
                        elif action == 'prune_sessions':
                            status, result = prune_dead(db,actor,now)
                        elif action == 'delete_mailbox':
                            if not delivery.delete_mailbox(db,target):
                                raise delivery.missing()
                            status, result = 204, {}
                        elif action == 'flush':
                            status, result = 200, {'flushed':True,**delivery.flush(db)}
                        elif action == 'channels':
                            status, result = 200, {'items':[channel_json(db,box) for box in registry.list_channels(db,actor)]}
                        elif action == 'create_channel':
                            status, result = create_channel(db,actor,args['key'],args['body'],now,rand)
                        elif action == 'join':
                            status, result = join_channel(store,db,actor,name,now)
                        elif action == 'leave':
                            status, result = leave_channel(db,actor,name,now)
                        else:
                            status, result = store.run(db,actor,action,now,mailbox=target,message=message,**args)
                        if action in ('open','create_channel'):
                            target = result['id']
        except delivery.Error as e:
            status, result = e.status, {'code':e.code}
            detail = getattr(e,'detail',None) or detail or e.code
        except sqlite3.OperationalError as e:
            busy = (e.sqlite_errorcode & 0xff) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)
            status, result = (503,{'code':'unavailable'}) if busy else (500,{'code':'internal_error'})
            detail = e.sqlite_errorname
            if not busy:
                log_failure(e)
        except Exception as e:
            # Never log client input, database errors, or exception data here.
            status, result = 500, {'code':'internal_error'}
            detail = type(e).__name__
            log_failure(e)
        # A wait that timed out empty is routine polling: only results and errors are audited.
        quiet = action == 'wait' and status == 200 and not result['ready']
        if not quiet:
            audit({'actor':actor,'action':action,'target':target,'outcome':str(status)})
        payload = b'' if status == 204 else delivery.canonical(result).encode('ascii')
        if audit_store is not None and not quiet:
            ok = status < 400
            validated = args is not None and parse_error is None
            audit_store.record({
                'at':at,'actor':actor,'credential':credential,'action':action,'target':target,
                'status':status,'code':result.get('code'),
                'duration_ms':round((monotonic() - started) * 1000),
                'req_bytes':request_bytes(env),'resp_bytes':len(payload),
                'user_agent':env.get('HTTP_USER_AGENT','')[:200] or None,
                'idempotency_key':args['key'] if validated and 'key' in args else None,
                'replayed':int(existed and ok),'cursor_seq':cursor_seq,
                'result_id':(result.get('id') or result.get('message_id')) if ok and action != 'enroll' else None,
                'participants':json.dumps(args['body'].get('participants',[])) if validated and action == 'open' else None,
                'items':len(result.get('items',result.get('pruned',[]))) if ok and ('items' in result or 'pruned' in result) else None,
                'detail':detail,
                'body':delivery.canonical(args['body']) if validated and action == 'send' and audit_store.level == 'full' else None,
            })
        if status == 204:  # no body, so no Content-Type or Content-Length (RFC 9110 8.6)
            start_response(f'{status} {HTTPStatus(status).phrase}',[('Cache-Control','no-store')])
            return []
        start_response(f'{status} {HTTPStatus(status).phrase}',[
            ('Content-Type','application/json'),('Content-Length',str(len(payload))),
            ('Cache-Control','no-store')])
        return [payload]
    return handle
