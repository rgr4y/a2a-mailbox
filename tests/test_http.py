from contextlib import closing
from http.client import HTTPConnection
import json
import logging
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from wsgiref.simple_server import make_server, WSGIRequestHandler

from a2a import audit, delivery, http, identity, registry

ORIGIN = 'https://mail.example:8444/'


class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


class HttpTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = delivery.Store(Path(temp.name) / 'mail.sqlite', b'Z' * 32)
        store.install()
        self.store = store
        self.assertTrue(hasattr(http, 'application'), 'HTTP application not implemented')
        self.audit = []
        self.serve(public_origin=ORIGIN)
        with closing(registry.connect(store.path)) as db, db:
            for who in ('a','b','c'):
                identity.register(db,identity.Identity(who,who))
            identity.allow_peer(db,'a','b')
            self.token = {who: identity.issue(db,who) for who in ('a','b','c')}

    def serve(self, **options):
        server = make_server('127.0.0.1', 0, http.application(self.store, clock=lambda: 1000, audit=self.audit.append, **options), handler_class=Quiet)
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

    def request(self, method, path, caller='a', *, key=None, body=None, media='application/json'):
        headers = {} if caller is None else {'Authorization': 'Bearer ' + self.token[caller]}
        if key is not None:
            headers['Idempotency-Key'] = key
        if body is not None:
            headers['Content-Type'] = media
            if not isinstance(body,bytes):
                body = json.dumps(body).encode()
        with closing(HTTPConnection('127.0.0.1',self.server.server_port,timeout=3)) as client:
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
