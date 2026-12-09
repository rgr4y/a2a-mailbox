from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from wsgiref.simple_server import make_server, WSGIRequestHandler

from a2a import delivery, http, identity, registry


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
        self.server = make_server('127.0.0.1', 0, http.application(store, clock=lambda: 1000, audit=self.audit.append), handler_class=Quiet)
        with closing(registry.connect(store.path)) as db, db:
            for who in ('a','b','c'):
                identity.register(db,identity.Identity(who,who))
            identity.allow_peer(db,'a','b')
            self.token = {who: identity.issue(db,who) for who in ('a','b','c')}
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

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
        self.assertEqual(self.request('GET','/session','b'),(200,{'session':'b','agent':'b'}))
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
