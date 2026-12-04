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
