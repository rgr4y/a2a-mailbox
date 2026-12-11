from contextlib import closing
from http.client import HTTPConnection
import json
import logging
from pathlib import Path
import secrets
from socketserver import ThreadingMixIn
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
import unittest
from wsgiref.simple_server import make_server, WSGIRequestHandler, WSGIServer

from jsonschema import Draft202012Validator

from a2a import audit, delivery, http, identity, registry

ORIGIN = 'https://mail.example:8444/'


class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True  # a long poll must not block the sends that would end it


class Picker:
    """Deterministic stand-in for the word picker: yields the given words in order."""
    def __init__(self, *words):
        self.words = list(words)

    def choice(self, _):
        return self.words.pop(0)


class HttpTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = delivery.Store(Path(temp.name) / 'mail.sqlite', b'Z' * 32)
        store.install()
        self.store = store
        self.assertTrue(hasattr(http, 'application'), 'HTTP application not implemented')
        self.audit = []
        self.now = 1000
        self.serve(public_origin=ORIGIN)
        with closing(registry.connect(store.path)) as db, db:
            for who in ('a','b','c'):
                identity.register(db,identity.Identity(who,who))
            identity.allow_peer(db,'a','b')
            self.token = {who: identity.issue(db,who) for who in ('a','b','c')}

    def serve(self, **options):
        server = make_server('127.0.0.1', 0, http.application(self.store, clock=lambda: self.now, audit=self.audit.append, **options),
                             server_class=ThreadedServer, handler_class=Quiet)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.server = server
        self.addCleanup(self.stop, server, thread)

    def stop(self, server, thread):
        server.shutdown()
        thread.join()
        server.server_close()

    def make_admin(self, who='a'):
        with closing(registry.connect(self.store.path)) as db, db:
            db.execute('UPDATE logical_sessions SET admin=1 WHERE id=?',(who,))

    def sessions(self):
        with closing(registry.connect(self.store.path)) as db:
            return [r[0] for r in db.execute('SELECT id FROM logical_sessions ORDER BY id')]

    def request(self, method, path, caller='a', *, key=None, body=None, media='application/json', timeout=3):
        headers = {} if caller is None else {'Authorization': 'Bearer ' + self.token[caller]}
        if key is not None:
            headers['Idempotency-Key'] = key
        if body is not None:
            headers['Content-Type'] = media
            if not isinstance(body,bytes):
                body = json.dumps(body).encode()
        with closing(HTTPConnection('127.0.0.1',self.server.server_port,timeout=timeout)) as client:
            client.request(method,'/v1'+path,body,headers)
            out = client.getresponse()
            self.assertEqual(out.getheader('Content-Type'),'application/json')
            return out.status, json.loads(out.read())

    def invite(self, expires_at=2000):
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db,identity.Identity('d','d'))
            return identity.create_invite(db,'d',expires_at)

    def enroll(self, body, media='application/json'):
        if not isinstance(body,bytes):
            body = json.dumps(body).encode()
        with closing(HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)) as client:
            client.request('POST','/v1/enroll',body,{'Content-Type':media})
            out = client.getresponse()
            self.assertEqual(out.getheader('Content-Type'),'application/json')
            return out.status, json.loads(out.read())

    def test_temporary_mailbox_lists_participants(self):
        status, box = self.request('POST','/mailboxes',key='k1',body={'type':'temporary','participants':['c']})
        self.assertEqual(status,201)
        self.assertEqual(box['participants'],['a','c'])
        status, out = self.request('GET','/mailboxes','c')
        self.assertEqual(status,200)
        self.assertEqual([m['participants'] for m in out['items']],[['a','c']])

    def test_open_temporary_unknown_peer_is_not_found(self):
        self.assertEqual(self.request('POST','/mailboxes',key='k1',body={'type':'temporary','participants':['nobody']}),
                         (404,{'code':'not_found'}))
        with closing(registry.connect(self.store.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mailboxes WHERE type='temporary'").fetchone()[0],0)

    def test_unapproved_peer_when_grants_required(self):
        self.store.require_grants = True
        self.assertEqual(self.request('POST','/mailboxes',key='k1',body={'type':'temporary','participants':['c']}),
                         (403,{'code':'unapproved_peer'}))
        self.assertEqual(self.request('POST','/mailboxes',key='k2',body={'type':'temporary','participants':['b']})[0],201)

    def test_session_reports_caller_identity(self):
        self.assertEqual(self.request('GET','/session','b'),(200,{'session':'b','agent':'b','admin':False}))
        self.make_admin('b')
        self.assertEqual(self.request('GET','/session','b'),(200,{'session':'b','agent':'b','admin':True}))
        self.assertEqual(self.request('GET','/session',None),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.audit[-2],{'actor':'b','action':'session','target':None,'outcome':'200'})

    def test_enroll_exchanges_code_for_token_once(self):
        code = self.invite()
        status, out = self.enroll({'code':code})
        self.assertEqual(status,200)
        self.assertEqual(set(out),{'token'})
        self.token['d'] = out['token']
        self.assertEqual(self.request('GET','/mailboxes','d')[0],200)
        self.assertEqual(self.enroll({'code':code}),(404,{'code':'not_found'}))

    def test_enroll_unknown_and_expired_codes_look_identical(self):
        expired = self.invite(expires_at=1000)
        self.assertEqual(self.enroll({'code':expired}),(404,{'code':'not_found'}))
        self.assertEqual(self.enroll({'code':'A'*43}),(404,{'code':'not_found'}))

    def test_enroll_rejects_bad_input(self):
        code = self.invite()
        self.assertEqual(self.enroll({'code':'short'}),(400,{'code':'invalid_request'}))
        self.assertEqual(self.enroll({'code':code,'x':1})[0],400)
        self.assertEqual(self.enroll({'code':code},media='text/plain')[0],415)
        self.assertEqual(self.enroll(b' '*32769)[0],413)
        self.assertEqual(self.enroll(b'{}')[0],400)
        self.assertEqual(self.enroll({'code':code})[0],200)

    def test_enroll_audit_has_no_secrets(self):
        code = self.invite()
        token = self.enroll({'code':code})[1]['token']
        self.assertEqual(self.audit[-1],{'actor':None,'action':'enroll','target':'d','outcome':'200'})
        self.assertNotIn(code,json.dumps(self.audit))
        self.assertNotIn(token,json.dumps(self.audit))

    def test_workflow_can_exchange_only_as_authenticated_caller(self):
        self.assertEqual(self.request('GET','/mailboxes',None),(401,{'code':'unauthenticated'}))
        status, box = self.request('POST','/mailboxes',key='create',body={'type':'temporary','participants':['b']})
        self.assertEqual(status,201)
        path = '/mailboxes/'+box['id']+'/messages'
        self.assertEqual(self.request('GET',path+'?after=!!!','c'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST',path,key='send',body={'text':'hello','sender':'b'}),(400,{'code':'invalid_request'}))
        sent = self.request('POST',path,key='send',body={'text':'private body'})
        self.assertEqual(sent[0],201)
        self.assertEqual(sent[1]['sender'],'a')
        self.assertEqual(self.request('GET',path,'b')[1]['items'],[sent[1]])
        self.assertEqual(self.request('POST',path+'/'+sent[1]['id']+'/ack','b',key='ack')[0],200)
        self.assertEqual(self.request('POST',path,key='send',body={'text':'private body'}),sent)
        self.assertEqual(self.request('POST',path,key='send',body={'text':'different'})[0],409)
        self.assertIn({'actor':'a','action':'send','target':box['id'],'outcome':'201'},self.audit)
        self.assertNotIn('private body',str(self.audit))
        self.assertNotIn(self.token['a'],str(self.audit))

    def test_wire_rejects_malformed_or_unbounded_inputs(self):
        path = '/mailboxes'
        self.assertEqual(self.request('POST',path,body={'type':'sticky'})[0],400)
        self.assertEqual(self.request('POST',path,key='a',body=b'{"type":"sticky","type":"sticky"}')[0],400)
        self.assertEqual(self.request('POST',path,key='a',body=b' '*32769)[0],413)
        self.assertEqual(self.request('POST',path,key='a',body=b'{}',media='text/plain')[0],415)
        self.assertEqual(self.request('GET',path+'?after=a&after=b'),(400,{'code':'invalid_cursor'}))

    def test_admin_can_invite_and_url_redeems(self):
        self.make_admin()
        status, out = self.request('POST','/invites',key='i1',body={'name':'laptop2'})
        self.assertEqual(status,201)
        self.assertEqual(set(out),{'session','url','join','expires_at'})
        self.assertEqual(out['session'],'laptop2')
        self.assertTrue(out['url'].startswith('https://mail.example:8444/#'))
        self.assertEqual(out['join'],'/a2a-mailbox:join '+out['url'])
        self.assertEqual(out['expires_at'],1000+60*60*1000)
        status, enrolled = self.enroll({'code':out['url'].split('#',1)[1]})
        self.assertEqual(status,200)
        self.token['laptop2'] = enrolled['token']
        self.assertEqual(self.request('GET','/session','laptop2'),(200,{'session':'laptop2','agent':'a','admin':False}))
        status, out = self.request('POST','/invites',key='i2',body={'name':'boss2','label':'rob','admin':True})
        self.assertEqual(status,201)
        with closing(registry.connect(self.store.path)) as db:
            self.assertTrue(identity.is_admin(db,'boss2'))
            self.assertFalse(identity.is_admin(db,'laptop2'))
            self.assertEqual(db.execute("SELECT agent FROM logical_sessions WHERE id='boss2'").fetchone()[0],'rob')

    def test_non_admin_invite_forbidden_and_creates_nothing(self):
        before = self.sessions()
        self.assertEqual(self.request('POST','/invites','b',key='i1',body={'name':'x'}),(403,{'code':'forbidden'}))
        self.assertEqual(self.request('POST','/invites','b',key='i2',body={'name':'x','admin':True}),(403,{'code':'forbidden'}))
        self.assertEqual(self.request('POST','/invites','b',key='i3',body={'bogus':1}),(403,{'code':'forbidden'}))
        self.assertEqual(self.request('POST','/invites',None,key='i4',body={'name':'x'}),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.sessions(),before)
        with closing(registry.connect(self.store.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM invites').fetchone()[0],0)

    def test_invite_rejects_bad_input(self):
        self.make_admin()
        for body in ({}, {'name':'x\n'}, {'name':'x','label':'a b'}, {'name':'x','admin':'yes'}, {'name':'x','extra':1}):
            self.assertEqual(self.request('POST','/invites',key='i1',body=body),(400,{'code':'invalid_request'}),body)
        self.assertEqual(self.request('POST','/invites',body={'name':'x'}),(400,{'code':'invalid_request'}))
        self.assertEqual(self.sessions(),['a','b','c'])

    def test_invite_conflict_on_existing_name(self):
        self.make_admin()
        self.assertEqual(self.request('POST','/invites',key='i1',body={'name':'b'}),(409,{'code':'conflict'}))
        self.assertEqual(self.request('POST','/invites',key='i2',body={'name':'new'})[0],201)
        self.assertEqual(self.request('POST','/invites',key='i2',body={'name':'new'}),(409,{'code':'conflict'}))
        self.assertEqual(self.request('POST','/invites',key='i2',body={'name':'other'}),(409,{'code':'conflict'}))
        self.assertEqual(self.request('POST','/invites',key='i3',body={'name':'new'}),(409,{'code':'conflict'}))
        self.assertEqual(self.sessions(),['a','b','c','new'])
        with closing(registry.connect(self.store.path)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM invites').fetchone()[0],1)
        self.assertEqual(self.request('POST','/mailboxes',key='i2',body={'type':'temporary','participants':['b']})[0],201)

    def test_invite_unavailable_without_public_origin(self):
        self.make_admin()
        for origin in (None, '', '/'):
            self.serve(public_origin=origin)
            self.assertEqual(self.request('POST','/invites',key='i1',body={'name':'x'}),(503,{'code':'unavailable'}))
        self.assertEqual(self.request('POST','/invites','b',key='i1',body={'name':'x'}),(403,{'code':'forbidden'}))
        self.assertEqual(self.sessions(),['a','b','c'])

    def test_peers_lists_other_sessions_with_credentials(self):
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db,identity.Identity('rob','e'))
            identity.issue(db,'e')
            self.token['e'] = identity.issue(db,'e')
            identity.register(db,identity.Identity('rob','f'))
            identity.revoke(db,identity.issue(db,'f'))
            identity.register(db,identity.Identity('rob','g'))
            identity.create_invite(db,'g',5000)
        self.assertEqual(self.request('GET','/peers'),(200,{'items':[
            {'session':'b','agent':'b'},{'session':'c','agent':'c'},{'session':'e','agent':'rob'}]}))
        self.assertEqual(self.request('GET','/peers','e')[1]['items'][0],{'session':'a','agent':'a'})
        self.assertEqual(self.request('GET','/peers',None),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.audit[-3],{'actor':'a','action':'peers','target':None,'outcome':'200'})

    def test_invite_audit_has_no_code(self):
        self.make_admin()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = audit.AuditStore(Path(temp.name)/'audit.sqlite',level='full')
        store.install()
        self.serve(public_origin=ORIGIN,audit_store=store)
        records = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = records.append
        logger = logging.getLogger('a2a')
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler,handler)
        status, out = self.request('POST','/invites',key='i1',body={'name':'laptop2'})
        self.assertEqual(status,201)
        self.request('POST','/invites',key='i1',body={'name':'laptop3'})
        code = out['url'].split('#',1)[1]
        self.assertEqual(self.audit[-2],{'actor':'a','action':'invite','target':'laptop2','outcome':'201'})
        with closing(sqlite3.connect(store.path)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(r) for r in db.execute('SELECT * FROM requests ORDER BY seq')]
        self.assertEqual([(r['action'],r['status'],r['result_id'],r['body']) for r in rows],
                         [('invite',201,None,None),('invite',409,None,None)])
        self.assertEqual(rows[0]['idempotency_key'],'i1')
        for where in (json.dumps(rows), json.dumps(self.audit), repr([r.getMessage() for r in records])):
            self.assertNotIn(code,where)
            self.assertNotIn('mail.example',where)

    def raw(self, method, path, caller='a', body=None, headers=None):
        """Like request(), but returns (status, headers, raw bytes) so a 204 can be checked."""
        hdrs = dict(headers or {})
        if caller is not None:
            hdrs['Authorization'] = 'Bearer ' + self.token[caller]
        if body is not None:
            hdrs.setdefault('Content-Type', 'application/json')
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
        with closing(HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)) as client:
            client.request(method,'/v1'+path,body,hdrs)
            out = client.getresponse()
            return out.status, dict(out.getheaders()), out.read()

    def add_session(self, name, *, credential='revoked', invite=None):
        """credential: 'active', 'revoked' or None; invite: its expires_at (the test clock is 1000)."""
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db,identity.Identity(name,name))
            if credential == 'active':
                self.token[name] = identity.issue(db,name)
            elif credential == 'revoked':
                identity.revoke(db,identity.issue(db,name))
            if invite is not None:
                identity.create_invite(db,name,invite)

    def test_prune_session_deletes_only_dead_sessions_and_is_admin_only(self):
        self.make_admin()
        self.add_session('dead')
        self.add_session('invited',credential=None,invite=2000)
        self.assertEqual(self.request('DELETE','/sessions/dead','b'),(403,{'code':'forbidden'}))
        # An unused, unexpired invite keeps a session alive.
        self.assertEqual(self.request('DELETE','/sessions/invited'),(409,{'code':'session_active'}))
        self.assertEqual(self.request('DELETE','/sessions/dead',None),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.request('DELETE','/sessions/a'),(400,{'code':'invalid_request'}))
        self.assertEqual(self.request('DELETE','/sessions/b'),(409,{'code':'session_active'}))
        self.assertEqual(self.request('DELETE','/sessions/ghost'),(404,{'code':'not_found'}))
        self.assertEqual(self.raw('DELETE','/sessions/dead?x=1')[0],400)
        self.assertIn('dead',self.sessions())
        status, headers, body = self.raw('DELETE','/sessions/dead')
        self.assertEqual((status, body),(204, b''))
        self.assertNotIn('Content-Type',headers)
        self.assertNotIn('dead',self.sessions())
        self.assertEqual(self.audit[-1],{'actor':'a','action':'prune_session','target':'dead','outcome':'204'})
        self.assertEqual(self.request('DELETE','/sessions/dead'),(404,{'code':'not_found'}))
        self.assertEqual(self.sessions(),['a','b','c','invited'])

    def mailbox_ids(self):
        with closing(registry.connect(self.store.path)) as db:
            return {r[0] for r in db.execute('SELECT id FROM mailboxes')}

    def test_delete_mailbox_removes_any_type_with_its_contents_and_is_admin_only(self):
        self.make_admin()
        _, box = self.request('POST','/mailboxes','b',key='k1',body={'type':'temporary','participants':['c']})
        self.request('POST',f'/mailboxes/{box["id"]}/messages','c',key='m1',body={'text':'hi'})
        _, sticky = self.request('POST','/mailboxes','c',key='k2',body={'type':'sticky'})
        chan = self.channel('ghost','b')
        self.assertEqual(self.request('DELETE',f'/mailboxes/{box["id"]}','b'),(403,{'code':'forbidden'}))
        self.assertEqual(self.request('DELETE',f'/mailboxes/{box["id"]}',None),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.raw('DELETE',f'/mailboxes/{box["id"]}?x=1')[0],400)
        for target in (box, sticky, chan):
            status, headers, body = self.raw('DELETE',f'/mailboxes/{target["id"]}')
            self.assertEqual((status, body),(204, b''))
            self.assertNotIn(target['id'],self.mailbox_ids())
        self.assertEqual(self.audit[-1],{'actor':'a','action':'delete_mailbox','target':chan['id'],'outcome':'204'})
        self.assertEqual(self.request('DELETE',f'/mailboxes/{box["id"]}'),(404,{'code':'not_found'}))
        with closing(registry.connect(self.store.path)) as db:
            for table in ('messages','participants','receipts','write_results'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],0,table)
        self.assertEqual(self.sessions(),['a','b','c'])  # sessions are untouched
        self.assertEqual(self.channel('ghost','b',key='c2')['name'],'ghost')  # the name is free again

    def test_bulk_prune_skips_active_sessions_and_caller(self):
        self.make_admin()
        self.add_session('dead1')
        self.add_session('dead2')
        self.add_session('pending',credential=None,invite=2000)  # unused, unexpired: kept
        self.add_session('stale',credential=None,invite=1000)  # expired at the clock's 1000: dead
        self.add_session('live',credential='active')
        self.assertEqual(self.request('POST','/sessions/prune','b',body={}),(403,{'code':'forbidden'}))
        self.assertEqual(self.request('POST','/sessions/prune',body={'x':1}),(400,{'code':'invalid_request'}))
        self.assertEqual(self.request('POST','/sessions/prune',body={}),
                         (200,{'pruned':['dead1','dead2','stale']}))
        self.assertEqual(self.sessions(),['a','b','c','live','pending'])
        self.assertEqual(self.audit[-1],{'actor':'a','action':'prune_sessions','target':None,'outcome':'200'})
        # No Idempotency-Key needed; a repeat prunes nothing more.
        self.assertEqual(self.request('POST','/sessions/prune'),(200,{'pruned':[]}))

    def test_prune_session_cascade_over_http(self):
        self.make_admin()
        self.add_session('doomed',credential='active')
        _, box = self.request('POST','/mailboxes','b',key='k1',body={'type':'temporary','participants':['doomed','c']})
        _, mine = self.request('POST','/mailboxes','doomed',key='k1',body={'type':'temporary','participants':['b']})
        _, sent = self.request('POST',f'/mailboxes/{box["id"]}/messages','doomed',key='m1',body={'text':'bye'})
        _, kept = self.request('POST',f'/mailboxes/{box["id"]}/messages','c',key='m1',body={'text':'stay'})
        self.assertEqual(self.request('POST',f'/mailboxes/{box["id"]}/messages/{sent["id"]}/ack','b',key='a1',body={})[0],200)
        self.assertEqual(self.request('POST',f'/mailboxes/{box["id"]}/messages/{kept["id"]}/ack','doomed',key='a1',body={})[0],200)
        with closing(registry.connect(self.store.path)) as db, db:
            identity.revoke(db,self.token['doomed'])
        self.assertEqual(self.raw('DELETE','/sessions/doomed')[0],204)
        status, out = self.request('GET',f'/mailboxes/{box["id"]}/messages','b')
        self.assertEqual((status,[m['id'] for m in out['items']]),(200,[kept['id']]))
        self.assertEqual(self.request('GET',f'/mailboxes/{mine["id"]}/messages','b'),(404,{'code':'not_found'}))
        _, boxes = self.request('GET','/mailboxes','b')
        self.assertEqual([m['participants'] for m in boxes['items']],[['b','c']])

    def test_admin_flush_wipes_mail_db_and_keeps_schema(self):
        self.make_admin()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = audit.AuditStore(Path(temp.name)/'audit.sqlite',level='full')
        store.install()
        self.serve(public_origin=ORIGIN,audit_store=store)
        _, box = self.request('POST','/mailboxes',key='k1',body={'type':'temporary','participants':['b']})
        _, msg = self.request('POST',f'/mailboxes/{box["id"]}/messages','b',key='m1',body={'text':'hi'})
        self.request('POST',f'/mailboxes/{box["id"]}/messages/{msg["id"]}/ack',key='a1',body={})
        self.request('POST','/invites',key='i1',body={'name':'laptop2'})
        self.assertEqual(self.request('POST','/admin/flush','b',body={'confirm':'FLUSH'}),(403,{'code':'forbidden'}))
        for bad in ({}, {'confirm':'flush'}, {'confirm':'FLUSH','x':1}, {'confirm':True}):
            self.assertEqual(self.request('POST','/admin/flush',body=bad),(400,{'code':'invalid_request'}),bad)
        self.assertEqual(self.raw('POST','/admin/flush')[0],400)
        self.assertEqual(self.raw('POST','/admin/flush?x=1',body={'confirm':'FLUSH'})[0],400)
        with closing(registry.connect(self.store.path)) as db:
            before_box_seq, = db.execute('SELECT MAX(seq) FROM mailboxes').fetchone()
            before_msg_seq, = db.execute('SELECT MAX(seq) FROM messages').fetchone()
            tables = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"))
        self.assertEqual(self.request('POST','/admin/flush',body={'confirm':'FLUSH'}),
                         (200,{'flushed':True,'sessions':4,'mailboxes':1,'messages':1}))
        with closing(registry.connect(self.store.path)) as db:
            self.assertEqual(sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'")),tables)
            self.assertEqual({t: db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in tables},{t: 0 for t in tables})
        # The caller's own credential went with everything else.
        self.assertEqual(self.request('GET','/session'),(401,{'code':'unauthenticated'}))
        # sqlite_sequence survives, so seqs (and the cursors built on them) are never reused.
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db,identity.Identity('z','z'))
        with closing(registry.connect(self.store.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            fresh = self.store.run(db,'z','open',2000,key='s',body={'type':'sticky'})[1]
            new_box = self.store.run(db,'z','open',2000,key='t',body={'type':'temporary','participants':[]})[1]
            self.store.run(db,'z','send',2000,mailbox=new_box['id'],key='m',body={'text':'after'})
            box_seq, = db.execute('SELECT seq FROM mailboxes WHERE id=?',(fresh['id'],)).fetchone()
            msg_seq, = db.execute('SELECT MAX(seq) FROM messages').fetchone()
        self.assertGreater(box_seq,before_box_seq)
        self.assertGreater(msg_seq,before_msg_seq)
        self.assertEqual(self.audit[-2],{'actor':'a','action':'flush','target':None,'outcome':'200'})
        with closing(sqlite3.connect(store.path)) as db:
            actions = [r[0] for r in db.execute('SELECT action FROM requests ORDER BY seq')]
        self.assertIn('flush',actions)
        self.assertIn('send',actions)  # audit history survives the flush

    # ---- Self-registration, channels and wait --------------------------------------------------

    def register(self, body, media='application/json'):
        with closing(HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)) as client:
            client.request('POST','/v1/register',json.dumps(body).encode(),{'Content-Type':media})
            out = client.getresponse()
            self.assertEqual(out.getheader('Content-Type'),'application/json')
            return out.status, json.loads(out.read())

    def test_register_mints_a_session_for_a_client_token_and_retries_are_idempotent(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = audit.AuditStore(Path(temp.name)/'audit.sqlite',level='full')
        store.install()
        self.serve(audit_store=store,rand=Picker('otter','fox'))
        token = secrets.token_urlsafe(32)
        self.assertEqual(self.register({'token':token}),(201,{'session':'claude-otter'}))
        self.token['claude-otter'] = token
        self.assertEqual(self.request('GET','/session','claude-otter'),
                         (200,{'session':'claude-otter','agent':'claude','admin':False}))
        self.assertEqual(self.register({'token':token}),(200,{'session':'claude-otter'}))
        self.assertEqual(self.register({'token':token,'nick':'claude-otter'}),(200,{'session':'claude-otter'}))
        self.assertEqual(self.register({'token':token,'nick':'someone'}),(409,{'code':'conflict'}))
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32),'nick':'claude-otter'}),(409,{'code':'conflict'}))
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32),'nick':'a'}),(409,{'code':'conflict'}))
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32),'nick':'worker'}),(201,{'session':'worker'}))
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32),'prefix':'codex'}),(201,{'session':'codex-fox'}))
        with closing(registry.connect(self.store.path)) as db:
            agents = dict(db.execute("SELECT id, agent FROM logical_sessions WHERE id IN ('worker','codex-fox')"))
        self.assertEqual(agents,{'worker':'claude','codex-fox':'codex'})
        self.assertEqual(self.audit[0],{'actor':None,'action':'register','target':'claude-otter','outcome':'201'})
        with closing(sqlite3.connect(store.path)) as db:
            rows = json.dumps(db.execute('SELECT * FROM requests').fetchall())
        self.assertNotIn(token,rows)
        self.assertNotIn(token,json.dumps(self.audit))

    def test_register_rejects_bad_input(self):
        token = secrets.token_urlsafe(32)
        for body in ({}, {'token':'short'}, {'token':token,'nick':'Bad'}, {'token':token,'nick':'x','prefix':'y'},
                     {'token':token,'prefix':'p'*25}, {'token':token,'extra':1}):
            self.assertEqual(self.register(body),(400,{'code':'invalid_request'}),body)
        self.assertEqual(self.register({'token':token},media='text/plain')[0],415)
        self.assertEqual(self.sessions(),['a','b','c'])

    def test_register_refuses_the_console_operator_name(self):
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32),'nick':'console'}),(409,{'code':'conflict'}))
        self.assertEqual(self.sessions(),['a','b','c'])

    def test_register_rerolls_a_taken_generated_nick(self):
        self.serve(rand=Picker('otter','otter','fox'))
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db,identity.Identity('claude','claude-otter'))
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32)}),(201,{'session':'claude-fox'}))

    def test_register_revoked_token_conflicts_and_disabled_server_forbids(self):
        with closing(registry.connect(self.store.path)) as db, db:
            identity.revoke(db,self.token['c'])
        self.assertEqual(self.register({'token':self.token['c']}),(409,{'code':'conflict'}))
        self.serve(self_register=False)
        self.assertEqual(self.register({'token':secrets.token_urlsafe(32)}),(403,{'code':'forbidden'}))
        self.assertEqual(self.register({'bogus':1}),(403,{'code':'forbidden'}))
        self.assertEqual(self.sessions(),['a','b','c'])

    def channel(self, name, caller='a', key='c1'):
        status, box = self.request('POST','/channels',caller,key=key,body={'name':name})
        self.assertEqual(status,201)
        return box

    def test_create_channel_is_idempotent_with_generated_names(self):
        self.serve(rand=Picker('otter','fox'))
        status, box = self.request('POST','/channels',key='k1',body={'project':'proj'})
        self.assertEqual(status,201)
        self.assertEqual({k:box[k] for k in ('type','name','owner','members','created_at')},
                         {'type':'channel','name':'proj-otter','owner':'a','members':['a'],'created_at':'1970-01-01T00:00:01.000Z'})
        self.assertEqual(self.request('POST','/channels',key='k1',body={'project':'proj'}),(201,box))
        self.assertEqual(self.request('POST','/channels',key='k1',body={'project':'other'}),(409,{'code':'idempotency_conflict'}))
        self.assertEqual(self.request('POST','/channels',key='k1',body={'type':'sticky'}),(400,{'code':'invalid_request'}))
        self.assertEqual(self.request('POST','/mailboxes',key='k1',body={'type':'sticky'}),(409,{'code':'idempotency_conflict'}))
        self.assertEqual(self.request('POST','/channels','b',key='k1',body={'name':'proj-otter'}),(409,{'code':'conflict'}))
        self.assertEqual(self.request('POST','/channels',key='k2',body={'name':'x','project':'y'}),(400,{'code':'invalid_request'}))
        self.assertEqual(self.request('POST','/channels',body={'name':'x'}),(400,{'code':'invalid_request'}))
        named = self.channel('lobby',key='k3')
        self.assertEqual(self.request('POST','/channels',key='k3',body={'name':'lobby'}),(201,named))
        self.assertEqual(self.request('GET','/channels'),(200,{'items':[box,named]}))
        self.assertEqual(self.request('GET','/channels','b'),(200,{'items':[]}))
        _, boxes = self.request('GET','/mailboxes')
        self.assertEqual(boxes['items'],[box,named])
        self.assertIn({'actor':'a','action':'create_channel','target':box['id'],'outcome':'201'},self.audit)

    def test_join_leave_close_follow_the_ownership_rules(self):
        box = self.channel('lobby')
        path = f'/mailboxes/{box["id"]}/messages'
        _, sent = self.request('POST',path,key='m1',body={'text':'earlier'})
        status, joined = self.request('POST','/channels/lobby/join','b',key='j1')
        self.assertEqual(status,200)
        self.assertEqual(joined['channel'],{**box,'members':['a','b']})
        self.assertEqual(joined['recent'],[sent])
        self.assertEqual(self.request('GET',path+'?after='+joined['cursor'],'b'),(200,{'items':[],'next_cursor':joined['cursor']}))
        self.assertEqual(self.request('POST','/channels/lobby/join','b',key='j2'),(200,joined))
        self.assertIn({'actor':'b','action':'join','target':box['id'],'outcome':'200'},self.audit)
        self.assertEqual(self.request('POST','/channels/nowhere/join','b',key='j3'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST','/channels/lobby/join','b'),(400,{'code':'invalid_request'}))
        self.assertEqual(self.request('POST','/channels/lobby/close','c',key='x1'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST','/channels/lobby/leave','c',key='x1'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST','/channels/lobby/close','b',key='x1'),(403,{'code':'owner_required'}))
        # The owner leaves: nobody owns it, so nobody can close it.
        self.assertEqual(self.request('POST','/channels/lobby/leave',key='l1'),(200,{'left':True}))
        self.assertEqual(self.request('POST','/channels/lobby/leave',key='l1'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('GET','/channels','b')[1]['items'],[{**box,'owner':None,'members':['b']}])
        self.assertEqual(self.request('POST','/channels/lobby/close','b',key='x2'),(403,{'code':'owner_required'}))
        self.assertEqual(self.request('GET',path)[0],404)
        # Emptied: the first to join afterwards owns it and can close it.
        self.assertEqual(self.request('POST','/channels/lobby/leave','b',key='l1'),(200,{'left':True}))
        status, joined = self.request('POST','/channels/lobby/join','c',key='j1')
        self.assertEqual(joined['channel'],{**box,'owner':'c','members':['c']})
        status, closed = self.request('POST','/channels/lobby/close','c',key='x1')
        self.assertEqual((status,closed),(200,{'closed_at':'1970-01-01T00:00:01.000Z'}))
        self.assertIn({'actor':'c','action':'close','target':box['id'],'outcome':'200'},self.audit)
        self.assertEqual(self.request('POST','/channels/lobby/close','c',key='x1'),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST','/channels/lobby/join','b',key='j9'),(404,{'code':'not_found'}))
        self.assertEqual(self.audit[-1],{'actor':'b','action':'join','target':None,'outcome':'404'})
        self.assertEqual(self.request('POST','/channels/lobby/close','c',key='x3'),(404,{'code':'not_found'}))
        self.assertEqual(self.audit[-1],{'actor':'c','action':'close','target':None,'outcome':'404'})
        self.assertNotEqual(self.channel('lobby',key='c2')['id'],box['id'])

    def test_empty_channel_prunes_after_a_day(self):
        box = self.channel('lobby')
        self.assertEqual(self.request('POST','/channels/lobby/leave',key='l1'),(200,{'left':True}))
        self.store.prune(1000 + registry.DAY_MS - 1)
        self.now = 2000
        self.assertEqual(self.request('POST','/channels/lobby/join','b',key='j1')[1]['channel']['owner'],'b')
        self.assertEqual(self.request('POST','/channels/lobby/leave','b',key='l1'),(200,{'left':True}))
        self.store.prune(2000 + registry.DAY_MS)
        self.assertEqual(self.request('POST','/channels/lobby/join','b',key='j2'),(404,{'code':'not_found'}))
        self.assertNotEqual(self.channel('lobby',key='c2')['id'],box['id'])
        with closing(registry.connect(self.store.path)) as db:
            self.assertIsNotNone(db.execute('SELECT pruned_at FROM mailboxes WHERE id=?',(box['id'],)).fetchone()[0])

    def wait(self, caller, cursors, timeout, out):
        started = monotonic()
        out.append(self.request('POST','/wait',caller,body={'cursors':cursors,'timeout':timeout},timeout=timeout+5))
        out.append(monotonic() - started)

    def waiting(self, caller, cursors, timeout):
        out = []
        thread = Thread(target=self.wait,args=(caller,cursors,timeout,out))
        thread.start()
        self.addCleanup(thread.join)
        return thread, out

    def test_wait_returns_when_another_member_sends(self):
        box = self.channel('lobby')
        _, joined = self.request('POST','/channels/lobby/join','b',key='j1')
        thread, out = self.waiting('b',{box['id']:joined['cursor']},10)
        thread.join(0.7)
        self.assertTrue(thread.is_alive())
        self.request('POST',f'/mailboxes/{box["id"]}/messages',key='m1',body={'text':'hi'})
        thread.join(5)
        self.assertEqual(out[0],(200,{'ready':{box['id']:1}}))
        self.assertLess(out[1],5)
        self.assertIn({'actor':'b','action':'wait','target':None,'outcome':'200'},self.audit)
        # Already pending at the cursor: returns at once.
        self.assertEqual(self.request('POST','/wait','b',body={'cursors':{box['id']:None},'timeout':25}),
                         (200,{'ready':{box['id']:1}}))

    def test_wait_ignores_own_sends_holds_no_lock_and_times_out_quietly(self):
        box = self.channel('lobby')
        before = len(self.audit)
        thread, out = self.waiting('a',{box['id']:None},2)
        thread.join(0.7)
        started = monotonic()
        self.assertEqual(self.request('POST',f'/mailboxes/{box["id"]}/messages',key='m1',body={'text':'mine'})[0],201)
        self.assertLess(monotonic() - started,1.0)
        with closing(sqlite3.connect(self.store.path,timeout=0)) as db:
            db.execute('BEGIN IMMEDIATE')  # no write lock is held across the wait
            db.rollback()
        self.assertTrue(thread.is_alive())
        thread.join(5)
        self.assertEqual(out[0],(200,{'ready':{}}))
        self.assertGreaterEqual(out[1],2)
        self.assertEqual([e['action'] for e in self.audit[before:]],['send'])

    def test_wait_rejects_inaccessible_mailboxes_and_bad_input(self):
        box = self.channel('lobby')
        body = {'cursors':{box['id']:None},'timeout':1}
        self.assertEqual(self.request('POST','/wait','c',body=body),(404,{'code':'not_found'}))
        self.assertEqual(self.request('POST','/wait',None,body=body),(401,{'code':'unauthenticated'}))
        self.assertEqual(self.request('POST','/wait',body={'cursors':{box['id']:'AAAA'},'timeout':1}),(400,{'code':'invalid_cursor'}))
        for bad in ({'cursors':{},'timeout':1}, {'cursors':{box['id']:None},'timeout':0},
                    {'cursors':{box['id']:None},'timeout':26}, {'cursors':{box['id']:None}}):
            self.assertEqual(self.request('POST','/wait',body=bad),(400,{'code':'invalid_request'}),bad)
        self.assertEqual(self.audit[-1],{'actor':'a','action':'wait','target':None,'outcome':'400'})

    def test_channel_responses_match_the_contract(self):
        def valid(name, value):
            errors = list(Draft202012Validator({**http.SCHEMA,'$ref':f'#/$defs/{name}'}).iter_errors(value))
            self.assertEqual(errors,[],name)
        valid('Registered',self.register({'token':secrets.token_urlsafe(32)})[1])
        valid('Channel',self.channel('lobby'))
        box = self.request('GET','/channels')[1]
        valid('ChannelList',box)
        box = box['items'][0]
        self.request('POST',f'/mailboxes/{box["id"]}/messages',key='m1',body={'text':'hi','data':{'type':'t','payload':{}}})
        valid('JoinResult',self.request('POST','/channels/lobby/join','b',key='j1')[1])
        valid('MailboxPage',self.request('GET','/mailboxes','b')[1])
        valid('WaitResult',self.request('POST','/wait','b',body={'cursors':{box['id']:None},'timeout':1})[1])
        valid('Left',self.request('POST','/channels/lobby/leave','b',key='l1')[1])
