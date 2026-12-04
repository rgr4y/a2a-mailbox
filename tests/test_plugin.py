from contextlib import closing
from pathlib import Path
import importlib.util
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4
from wsgiref.simple_server import make_server

from a2a import delivery, http, identity, registry
from test_http import Quiet

PLUGIN = Path(__file__).resolve().parents[1] / 'plugin/a2a-mailbox/bridge.py'


class PluginTest(unittest.TestCase):
    def test_hook_doorbell_and_mcp_confirmation(self):
        self.assertTrue(PLUGIN.is_file(), 'plugin bridge not implemented')
        spec = importlib.util.spec_from_file_location('bridge',PLUGIN)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        with TemporaryDirectory() as temp:
            root = Path(temp)
            store = delivery.Store(root / 'server.sqlite', b'K' * 32)
            store.install()
            with closing(registry.connect(store.path)) as db, db:
                identity.register(db,identity.Identity('tester','test'))
                token = identity.issue(db,'test')
            audit = []
            with make_server('127.0.0.1',0,http.application(store,audit=audit.append),handler_class=Quiet) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    session = str(uuid4())
                    config = root / 'config'
                    config.mkdir()
                    path = config / f'{session}.json'
                    path.write_text(json.dumps({'origin':f'http://127.0.0.1:{server.server_port}'}))
                    credential = config / f'{session}.token'
                    credential.write_text(token)
                    credential.chmod(0o600)
                    env = {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(config),
                           'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}

                    def run(mode,payload):
                        return subprocess.run([sys.executable,str(PLUGIN),mode],input=payload,
                                              capture_output=True,text=True,env=env,check=True).stdout

                    def call(name, **arguments):
                        req = {'jsonrpc':'2.0','id':1,'method':'tools/call',
                               'params':{'name':name,'arguments':arguments}}
                        reply = json.loads(run('mcp',json.dumps(req)+'\n'))['result']
                        return json.loads(reply['content'][0]['text'])

                    hook = json.dumps({'session_id':session,'hook_event_name':'UserPromptSubmit'})
                    self.assertEqual(run('hook',hook),'')
                    self.assertEqual(audit,[])
                    env['A2A_CLAUDE_SESSION'] = session
                    self.assertEqual(run('hook',hook),'')
                    self.assertEqual(audit,[])
                    box = call('open_sticky',key='open')['id']
                    self.assertTrue(call('doctor')['ok'])
                    sent = call('send',mailbox=box,key='send',text='PRIVATE BODY')
                    env['A2A_CLAUDE_SESSION'] = str(uuid4())
                    self.assertEqual(run('hook',hook),'')
                    env['A2A_CLAUDE_SESSION'] = session
                    bell = run('hook',hook)
                    self.assertIn('MCP',bell)
                    self.assertNotIn('PRIVATE BODY',bell)
                    self.assertEqual(audit[-1]['action'],'read')
                    path.write_text(json.dumps({'origin':'http://127.0.0.1:1'}))
                    self.assertEqual(run('hook',hook),'')
                    self.assertEqual(call('read',mailbox=box)['code'],'unavailable')
                    path.write_text(json.dumps({'origin':f'http://127.0.0.1:{server.server_port}'}))
                    startup = json.dumps({'session_id':session,'hook_event_name':'SessionStart'})
                    self.assertIn('MCP',run('hook',startup))
                    batch = call('read',mailbox=box)
                    self.assertEqual(batch['items'][0],sent)
                    self.assertEqual(call('read',mailbox=box)['items'],batch['items'])
                    self.assertTrue(call('confirm_read',mailbox=box,batch=batch['batch'])['confirmed'])
                    self.assertEqual(call('read',mailbox=box)['items'],[])
                    self.assertEqual(run('hook',hook),'')
                    self.assertEqual(call('ack',mailbox=box,key='receipt',message=sent['id'])['message_id'],sent['id'])
                finally:
                    server.shutdown()
                    thread.join()
