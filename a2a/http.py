"""WSGI transport for the v1 HTTP JSON contract."""
from contextlib import closing
from http import HTTPStatus
import json
import logging
from pathlib import Path
import re
import sqlite3
from time import time_ns
from urllib.parse import parse_qs

from jsonschema import Draft202012Validator

from . import delivery, identity, registry

MAX_BODY = 32768
ID = r'([A-Za-z0-9_-]{1,128})'
ROUTES = [(method, re.compile(path), action, schema) for method,path,action,schema in (
    ('GET',r'/v1/mailboxes','list',None),
    ('POST',r'/v1/mailboxes','open','Open'),
    ('GET',rf'/v1/mailboxes/{ID}/messages','read',None),
    ('POST',rf'/v1/mailboxes/{ID}/messages','send','Send'),
    ('POST',rf'/v1/mailboxes/{ID}/messages/{ID}/ack','ack','Empty'),
    ('POST',rf'/v1/mailboxes/{ID}/close','close','Empty'),
)]
SCHEMA = json.loads((Path(__file__).resolve().parent.parent / 'contract/v1/schema.json').read_bytes())
VALIDATORS = {name: Draft202012Validator({**SCHEMA, '$ref': f'#/$defs/{name}'})
              for name in ('PageQuery','Open','Send','Empty')}
LOG = logging.getLogger('a2a.audit')


def invalid():
    return delivery.Error(400, 'invalid_request')


def pairs(values):
    result = dict(values)
    if len(result) != len(values):
        raise ValueError('duplicate key')
    return result


def constant(_):
    raise ValueError('non-JSON number')


def inputs(env, schema):
    query = env.get('QUERY_STRING','')
    if schema is None:
        code = delivery.Error(400,'invalid_cursor')
        if len(query) > 3078:
            raise code
        try:
            fields = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
        except ValueError:
            raise code from None
        data = {k:v[0] for k,v in fields.items()}
        if not VALIDATORS['PageQuery'].is_valid(data):
            raise code
        return {'after':data.get('after')}
    if query:
        raise invalid()
    key = env.get('HTTP_IDEMPOTENCY_KEY','')
    if not identity.IDENTIFIER.fullmatch(key):
        raise invalid()
    length = env.get('CONTENT_LENGTH') or '0'
    if re.fullmatch(r'[0-9]{1,10}',length) is None:
        raise invalid()
    length = int(length)
    if length > MAX_BODY:
        raise delivery.Error(413,'payload_too_large')
    if length:
        if env.get('CONTENT_TYPE','').partition(';')[0].strip().lower() != 'application/json':
            raise delivery.Error(415,'unsupported_media_type')
        raw = env['wsgi.input'].read(length)
        if len(raw) != length:
            raise invalid()
        try:
            data = json.loads(raw.decode('utf-8'),object_pairs_hook=pairs,parse_constant=constant)
            json.dumps(data,ensure_ascii=False,allow_nan=False).encode('utf-8')
        except (ValueError, UnicodeError, RecursionError):
            raise invalid() from None
    elif schema == 'Empty':
        data = {}
    else:
        raise invalid()
    if not VALIDATORS[schema].is_valid(data):
        raise invalid()
    return {'key':key,'body':data}


def clock_ms():
    return time_ns() // 1_000_000


def log_event(event):
    LOG.info('%s',json.dumps(event,separators=(',',':')))


def application(store, *, clock=clock_ms, audit=log_event):
    def handle(env, start_response):
        actor = target = None
        action = 'unknown'
        try:
            for method,pattern,mapped,schema in ROUTES:
                if method == env['REQUEST_METHOD'] and (match := pattern.fullmatch(env['PATH_INFO'])):
                    action = mapped
                    ids = match.groups()
                    target = ids[0] if ids else None
                    message = ids[1] if len(ids) == 2 else None
                    break
            else:
                raise delivery.missing()
            with closing(registry.connect(store.path)) as db:
                auth = env.get('HTTP_AUTHORIZATION')
                caller = identity.authenticate(db,auth)
                if caller is None:
                    raise delivery.Error(401,'unauthenticated')
                actor = caller.session
                try:
                    args = inputs(env,schema)
                    parse_error = None
                except delivery.Error as e:
                    parse_error = e
                with db:
                    db.execute('BEGIN IMMEDIATE' if schema is not None else 'BEGIN')
                    caller = identity.authenticate(db,auth)
                    if caller is None:
                        raise delivery.Error(401,'unauthenticated')
                    now = clock()
                    if parse_error:
                        if target is not None and registry.get_active(db,actor,target,now) is None:
                            raise delivery.missing()
                        raise parse_error
                    status, result = store.run(db,actor,action,now,mailbox=target,message=message,**args)
                    if action == 'open':
                        target = result['id']
        except delivery.Error as e:
            status, result = e.status, {'code':e.code}
        except sqlite3.OperationalError as e:
            busy = (e.sqlite_errorcode & 0xff) in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED)
            status, result = (503,{'code':'unavailable'}) if busy else (500,{'code':'internal_error'})
        except Exception:
            # Never log client input, database errors, or exception data here.
            status, result = 500, {'code':'internal_error'}
        audit({'actor':actor,'action':action,'target':target,'outcome':str(status)})
        payload = delivery.canonical(result).encode('ascii')
        start_response(f'{status} {HTTPStatus(status).phrase}',[
            ('Content-Type','application/json'),('Content-Length',str(len(payload))),
            ('Cache-Control','no-store')])
        return [payload]
    return handle
