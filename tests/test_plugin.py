from contextlib import closing, contextmanager
from pathlib import Path
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
from secrets import token_urlsafe
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import time
import unittest
from unittest import mock
from uuid import uuid4
from wsgiref.simple_server import make_server

from a2a import delivery, http, identity, registry
from test_http import Quiet

PLUGIN = Path(__file__).resolve().parents[1] / 'plugin/a2a-mailbox/bridge.py'


@contextmanager
def mailbox_server(admin=False, wrap=None):
    """Yield a temp root, a bearer token, the loopback origin and the server audit log."""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        store = delivery.Store(root / 'server.sqlite', b'K' * 32)
        store.install()
        with closing(registry.connect(store.path)) as db, db:
            identity.register(db,identity.Identity('tester','test'),admin=admin)
            token = identity.issue(db,'test')
        audit = []
        with make_server('127.0.0.1',0,None,handler_class=Quiet) as server:
            origin = f'http://127.0.0.1:{server.server_port}'
            app = http.application(store,audit=audit.append,public_origin=origin)
            server.set_app(wrap(app) if wrap else app)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                yield root, token, origin, audit
            finally:
                server.shutdown()
                thread.join()


def deliver(db_path, box, sender='peer', text='from peer'):
    """Store a message from another session directly: only the owner may post to a sticky mailbox."""
    with closing(registry.connect(db_path)) as db, db:
        if not db.execute('SELECT 1 FROM logical_sessions WHERE id=?',(sender,)).fetchone():
            identity.register(db,identity.Identity('tester',sender))
        db.execute('INSERT INTO messages (id,mailbox,sender,created_at,body) VALUES (?,?,?,?,?)',
                   (token_urlsafe(24),box,sender,int(time()*1000),json.dumps({'text':text})))


def write_profile(config, profile, origin, token):
    config.mkdir(exist_ok=True)
    (config / f'{profile}.json').write_text(json.dumps({'origin':origin}))
    credential = config / f'{profile}.token'
    credential.write_text(token)
    credential.chmod(0o600)


class VersionTest(unittest.TestCase):
    def test_plugin_versions_match(self):
        root = PLUGIN.parent
        versions = [json.loads((root / d / 'plugin.json').read_text())['version'] for d in ('.claude-plugin','.codex-plugin')]
        served = re.search(r"'serverInfo':\{[^}]*'version':'([^']+)'",PLUGIN.read_text()).group(1)
        self.assertEqual(versions + [served],['0.4.1'] * 3)

    def test_plugin_zip_is_current(self):
        # plugin/a2a-mailbox.zip must match the plugin folder; rebuild with `npm run build:zip`.
        import zipfile
        spec = importlib.util.spec_from_file_location(
            'build_plugin_zip', PLUGIN.parents[2] / 'scripts' / 'build_plugin_zip.py')
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        expected = {f'a2a-mailbox/{rel.as_posix()}': (build.PLUGIN / rel).read_bytes()
                    for rel in build.plugin_files()}
        self.assertTrue(build.OUTPUT.is_file(), 'plugin zip missing; run npm run build:zip')
        with zipfile.ZipFile(build.OUTPUT) as archive:
            actual = {name: archive.read(name) for name in archive.namelist()}
        self.assertEqual(sorted(actual), sorted(expected), 'plugin zip is stale; run npm run build:zip')
        for name, data in expected.items():
            self.assertEqual(actual[name], data, f'{name} is stale in the zip; run npm run build:zip')

    def test_skill_descriptions_have_no_angle_brackets(self):
        # Uploads to claude.ai reject a description that contains XML tags.
        for path in sorted((PLUGIN.parent / 'skills').glob('*/SKILL.md')):
            front = path.read_text().split('---')[1]
            description = re.search(r'^description:(.*)$', front, re.M).group(1)
            self.assertNotRegex(description, r'[<>]', path.parent.name)

    def test_setup_skill_present_and_user_only(self):
        text = (PLUGIN.parent / 'skills/setup/SKILL.md').read_text()
        front = text.split('---')[1]
        self.assertIn('disable-model-invocation: true', front)
        self.assertIn('description:', front)
        for word in ('init.sh', 'join', 'tailscale serve', 'doctor', 'invite'):
            self.assertIn(word, text)
        self.assertNotIn('http://localhost', text)
        self.assertIn('--ff-only', text)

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
                    self.assertEqual(run('hook',hook),'')  # its own message is not news
                    deliver(store.path,box,text='PRIVATE BODY')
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


    def enroll_env(self, root):
        return {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(root/'config'),
                'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}

    def enroll(self, root, url):
        return subprocess.run([sys.executable,str(PLUGIN),'enroll'],input=url,
                              capture_output=True,text=True,env=self.enroll_env(root))

    def invite(self, root):
        with closing(registry.connect(root / 'server.sqlite')) as db, db:
            identity.register(db,identity.Identity('tester','joiner'))
            return identity.create_invite(db,'joiner',4102444800000)

    def test_enroll_writes_profile_and_doctor_passes(self):
        with mailbox_server() as (root, token, origin, audit):
            done = self.enroll(root,f'{origin}/#{self.invite(root)}\n')
            self.assertEqual((done.returncode,json.loads(done.stdout)),(0,{'ok':True,'profile':'default'}))
            config = root / 'config'
            self.assertEqual((config / 'default.token').stat().st_mode & 0o777,0o600)
            self.assertEqual(json.loads((config / 'default.json').read_text()),{'origin':origin})
            self.assertNotIn((config / 'default.token').read_text(),done.stdout+done.stderr)
            env = self.enroll_env(root) | {'CLAUDE_CODE_SESSION_ID':str(uuid4())}
            req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'doctor','arguments':{}}}
            out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',
                                 capture_output=True,text=True,env=env,check=True).stdout
            self.assertTrue(json.loads(json.loads(out)['result']['content'][0]['text'])['ok'])

    def tool(self, root, tool, session=None, **arguments):
        env = self.enroll_env(root) | {'CLAUDE_CODE_SESSION_ID':session or str(uuid4())}
        req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':tool,'arguments':arguments}}
        out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',
                             capture_output=True,text=True,env=env,check=True).stdout
        return json.loads(json.loads(out)['result']['content'][0]['text']), out

    def test_join_tool_enrolls_and_reports_identity(self):
        with mailbox_server() as (root, token, origin, audit):
            result, raw = self.tool(root,'join',invite=f'{origin}/#{self.invite(root)}')
            self.assertEqual(result,{'ok':True,'profile':'default','session':'joiner','label':'tester'})
            self.assertNotIn((root / 'config' / 'default.token').read_text(),raw)
            self.assertEqual(self.tool(root,'doctor')[0]['session'],'joiner')

    def test_join_tool_succeeds_without_identity_when_session_lookup_fails(self):
        def no_session(app):
            def wrapped(env, start_response):
                if env['PATH_INFO'] == '/v1/session':
                    start_response('404 Not Found',[('Content-Type','application/json')])
                    return [b'{"error":"not_found"}']
                return app(env,start_response)
            return wrapped
        with mailbox_server(wrap=no_session) as (root, token, origin, audit):
            result, raw = self.tool(root,'join',invite=f'{origin}/#{self.invite(root)}')
            self.assertEqual(result,{'ok':True,'profile':'default','session':None,'label':None})
            credential = (root / 'config' / 'default.token').read_text()
            self.assertEqual(len(credential),43)
            self.assertNotIn(credential,raw)

    def test_join_tool_refuses_existing_profile(self):
        with mailbox_server() as (root, token, origin, audit):
            url = f'{origin}/#{self.invite(root)}'
            write_profile(root / 'config','default',origin,token)
            before = list(audit)
            self.assertEqual(self.tool(root,'join',invite=url)[0],{'ok':False,'code':'profile_exists'})
            self.assertEqual(audit,before)
            env = self.enroll_env(root)
            req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'join','arguments':{'invite':url}}}
            out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',
                                 capture_output=True,text=True,env=env,check=True).stdout
            self.assertEqual(json.loads(json.loads(out)['result']['content'][0]['text'])['code'],'session_not_opted_in')

    def test_invite_tool_returns_url_and_join_command(self):
        with mailbox_server(admin=True) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            result, _ = self.tool(root,'invite',name='newbie',key='k1',label='helper')
            self.assertEqual(result['session'],'newbie')
            self.assertTrue(result['url'].startswith(origin+'/#'))
            self.assertIn(result['url'],result['join'])
            self.assertIsInstance(result['expires_at'],int)
            self.assertEqual(self.tool(root,'invite',name='newbie',key='k2')[0],{'ok':False,'code':'conflict'})
            self.assertIs(self.tool(root,'doctor')[0]['admin'],True)
            self.assertEqual(self.tool(root,'invite',name='x',key='k3',admin='yes')[0]['code'],'invalid_arguments')

    def test_invite_tool_forbidden_for_non_admin(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.assertEqual(self.tool(root,'invite',name='newbie',key='k1')[0],{'ok':False,'code':'forbidden'})

    def add_peer(self, root, name='laptop2'):
        with closing(registry.connect(root / 'server.sqlite')) as db, db:
            identity.register(db,identity.Identity('tester',name))

    def test_peers_lists_others(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.assertEqual(self.tool(root,'peers')[0],{'items':[]})
            self.add_peer(root)
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                identity.issue(db,'laptop2')
            self.assertEqual(self.tool(root,'peers')[0],{'items':[{'session':'laptop2','agent':'tester'}]})

    def test_send_to_creates_then_reuses_conversation(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.add_peer(root)
            me = str(uuid4())
            first, _ = self.tool(root,'send_to',me,peer='laptop2',key='k1',text='hi')
            second, _ = self.tool(root,'send_to',me,peer='laptop2',key='k2',text='again',data={'type':'note','payload':{'n':1}})
            self.assertEqual(first['mailbox'],second['mailbox'])
            self.assertEqual((first['message']['text'],second['message']['text']),('hi','again'))
            self.assertEqual(self.tool(root,'bound',me)[0]['mailboxes'],[first['mailbox']])
            self.assertEqual([m['text'] for m in self.tool(root,'read',me,mailbox=first['mailbox'])[0]['items']],['hi','again'])
            retry, _ = self.tool(root,'send_to',me,peer='laptop2',key='k1',text='hi')
            self.assertEqual(retry,first)
            self.assertEqual(self.tool(root,'send_to',me,peer='nobody',key='k3',text='x')[0],{'ok':False,'code':'not_found'})
            self.assertEqual(self.tool(root,'send_to',me,peer='laptop2',key='k'*121,text='x')[0]['code'],'invalid_arguments')

    def test_send_to_skips_expired_conversation(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.add_peer(root)
            me = str(uuid4())
            first, _ = self.tool(root,'send_to',me,peer='laptop2',key='k1',text='hi')
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                db.execute('UPDATE mailboxes SET expires_at=1 WHERE id=?',(first['mailbox'],))
            second, _ = self.tool(root,'send_to',me,peer='laptop2',key='k2',text='again')
            self.assertNotEqual(first['mailbox'],second['mailbox'])

    @staticmethod
    def drop_first(suffix):
        """Run the first matching POST on the server, then answer 503, so the client cannot tell it committed."""
        def wrap(app):
            seen = []
            def wrapped(env, start_response):
                if env['REQUEST_METHOD'] == 'POST' and env['PATH_INFO'].endswith(suffix) and not seen:
                    seen.append(1)
                    app(env,lambda *a, **k: None)
                    start_response('503 Service Unavailable',[('Content-Type','application/json')])
                    return [b'{"error":"unavailable"}']
                return app(env,start_response)
            return wrapped
        return wrap

    def counts(self, root):
        with closing(registry.connect(root / 'server.sqlite')) as db:
            return tuple(db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ('mailboxes','messages'))

    def test_send_to_unconfirmed_open_retries_with_callers_key(self):
        with mailbox_server(wrap=self.drop_first('/v1/mailboxes')) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.add_peer(root)
            me = str(uuid4())
            lost, _ = self.tool(root,'send_to',me,peer='laptop2',key='k1',text='hi')
            self.assertEqual(lost,{'ok':False,'code':'unavailable','status':'not confirmed','idempotency_key':'k1'})
            done, _ = self.tool(root,'send_to',me,peer='laptop2',key='k1',text='hi')
            self.assertEqual(done['message']['text'],'hi')
            self.assertEqual(self.counts(root),(1,1))

    def test_send_to_unconfirmed_send_retries_with_callers_key(self):
        with mailbox_server(wrap=self.drop_first('/messages')) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            self.add_peer(root)
            me = str(uuid4())
            lost, _ = self.tool(root,'send_to',me,peer='laptop2',key='k'*120,text='hi')
            self.assertEqual(lost,{'ok':False,'code':'unavailable','status':'not confirmed','idempotency_key':'k'*120})
            done, _ = self.tool(root,'send_to',me,peer='laptop2',key='k'*120,text='hi')
            self.assertEqual(done['message']['text'],'hi')
            self.assertEqual(self.counts(root),(1,1))

    def test_send_to_finds_conversation_on_later_page(self):
        with mailbox_server() as (root, token, origin, audit), mock.patch.object(registry,'PAGE_SIZE',2):
            write_profile(root / 'config','default',origin,token)
            me = str(uuid4())
            for name in ('p1','p2','p3','laptop2'):
                self.add_peer(root,name)
            boxes = [self.tool(root,'send_to',me,peer=name,key='k-'+name,text='x')[0]['mailbox'] for name in ('p1','p2','p3','laptop2')]
            self.assertEqual(len(set(boxes)),4)
            again, _ = self.tool(root,'send_to',me,peer='laptop2',key='k-again',text='y')
            self.assertEqual(again['mailbox'],boxes[3])
            self.assertEqual(self.counts(root)[0],4)

    def test_enroll_refuses_existing_token_without_network(self):
        with mailbox_server() as (root, token, origin, audit):
            url = f'{origin}/#{self.invite(root)}'
            write_profile(root / 'config','default',origin,token)
            before = list(audit)
            done = self.enroll(root,url)
            self.assertEqual((done.returncode,json.loads(done.stdout)['code']),(1,'profile_exists'))
            self.assertEqual(audit,before)
            (root / 'config' / 'default.token').unlink()
            self.assertEqual(self.enroll(root,url).returncode,0)

    def test_enroll_rejects_malformed_invites(self):
        with mailbox_server() as (root, token, origin, audit):
            code = 'A' * 43
            for url in (f'http://example.com/#{code}',f'{origin}/v1/#{code}',f'{origin}/',f'{origin}/#short'):
                done = self.enroll(root,url)
                self.assertEqual((done.returncode,json.loads(done.stdout)['code']),(1,'invalid_invite'),url)
            self.assertEqual(audit,[])

    def test_enroll_unwritable_config_is_local_error_without_network(self):
        with mailbox_server() as (root, token, origin, audit):
            code = self.invite(root)
            config = root / 'config'
            config.mkdir()
            config.chmod(0o500)
            try:
                done = self.enroll(root,f'{origin}/#{code}')
                self.assertEqual((done.returncode,json.loads(done.stdout)['code']),(1,'local_error'))
                self.assertEqual(audit,[])
            finally:
                config.chmod(0o700)
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                self.assertIsNotNone(identity.redeem_invite(db,code,0))

    def test_enroll_burned_code_is_not_found_and_releases_claim(self):
        with mailbox_server() as (root, token, origin, audit):
            code = self.invite(root)
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                self.assertIsNotNone(identity.redeem_invite(db,code,0))
            done = self.enroll(root,f'{origin}/#{code}')
            self.assertEqual((done.returncode,json.loads(done.stdout)['code']),(1,'not_found'))
            self.assertFalse((root / 'config' / 'default.token').exists())
            self.assertFalse((root / 'config' / 'default.json').exists())

    def test_codex_profile_keys_state_by_session(self):
        with mailbox_server() as (root, token, origin, audit):
            config = root / 'config'
            write_profile(config,'work',origin,token)
            env = {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(config),
                   'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}
            hook_env = dict(env)
            env['A2A_PROFILE'] = 'work'
            first, second = str(uuid4()), str(uuid4())

            def run(mode, payload, environment=env):
                return subprocess.run([sys.executable,str(PLUGIN),mode],input=payload,
                                      capture_output=True,text=True,env=environment,check=True).stdout

            def call(name, session=None, **arguments):
                params = {'name':name,'arguments':arguments}
                if session is not None:
                    params['_meta'] = {'x-codex-turn-metadata':{'session_id':session,'turn_id':str(uuid4())}}
                req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':params}
                reply = json.loads(run('mcp',json.dumps(req)+'\n'))['result']
                return json.loads(reply['content'][0]['text'])

            def hook(session, name='UserPromptSubmit'):
                return run('hook',json.dumps({'session_id':session,'hook_event_name':name}),hook_env)

            self.assertEqual(call('doctor')['code'],'session_not_opted_in')
            self.assertEqual(call('doctor',session=first.upper())['code'],'session_not_opted_in')
            self.assertEqual(audit,[])
            self.assertTrue(call('doctor',session=first)['ok'])
            box = call('open_sticky',session=first,key='open')['id']
            self.assertEqual(call('bound',session=first)['mailboxes'],[box])
            self.assertEqual(call('bound',session=second)['mailboxes'],[])
            self.assertEqual(call('read',session=second,mailbox=box)['code'],'mailbox_not_bound')
            sent = call('send',session=first,mailbox=box,key='send',text='hello')
            self.assertEqual(hook(first),'')  # its own message is not news
            deliver(root / 'server.sqlite',box,text='PRIVATE BODY')

            bell = hook(first)
            self.assertIn('MCP',bell)
            self.assertNotIn('PRIVATE BODY',bell)
            self.assertIn('MCP',hook(first,'SessionStart'))
            self.assertEqual(hook(second),'')
            self.assertEqual(hook(first,'Stop'),'')

            batch = call('read',session=first,mailbox=box)
            self.assertEqual(batch['items'][0],sent)
            self.assertIn('MCP',hook(first))
            self.assertTrue(call('confirm_read',session=first,mailbox=box,batch=batch['batch'])['confirmed'])
            self.assertEqual(call('read',session=first,mailbox=box)['items'],[])
            self.assertEqual(hook(first),'')

            env['A2A_CLAUDE_SESSION'] = first
            self.assertEqual(call('bound',session=first)['code'],'session_not_opted_in')
            del env['A2A_CLAUDE_SESSION']
            env['A2A_PROFILE'] = '../work'
            self.assertEqual(call('bound',session=first)['code'],'session_not_opted_in')

    def test_claude_session_id_keys_state_with_default_profile(self):
        with mailbox_server() as (root, token, origin, audit):
            config = root / 'config'
            write_profile(config,'default',origin,token)
            base = {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(config),
                    'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}
            first, second = str(uuid4()), str(uuid4())

            def run(mode, payload, session=None):
                env = dict(base,CLAUDE_CODE_SESSION_ID=session) if session else base
                return subprocess.run([sys.executable,str(PLUGIN),mode],input=payload,
                                      capture_output=True,text=True,env=env,check=True).stdout

            def call(session, name, **arguments):
                req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}}
                return json.loads(json.loads(run('mcp',json.dumps(req)+'\n',session))['result']['content'][0]['text'])

            def hook(session):
                return run('hook',json.dumps({'session_id':session,'hook_event_name':'UserPromptSubmit'}))

            self.assertEqual(call(None,'doctor')['code'],'session_not_opted_in')
            self.assertEqual(call('not-a-uuid','doctor')['code'],'session_not_opted_in')
            self.assertEqual(hook(first),'')
            self.assertEqual([a['action'] for a in audit],['session','list'])  # default profile configured: discovery only
            self.assertEqual(call(first,'doctor'),{'ok':True,'configured':True,'authenticated':True,'reachable':True,
                                                   'session':'test','label':'tester','admin':False,'profile':'default','origin':origin})
            box = call(first,'open_sticky',key='open')['id']
            self.assertEqual(call(first,'bound')['mailboxes'],[box])
            self.assertEqual(call(second,'bound')['mailboxes'],[])
            call(first,'send',mailbox=box,key='send',text='hello')
            self.assertEqual(hook(first),'')  # its own message is not news
            deliver(root / 'server.sqlite',box)
            self.assertIn('MCP',hook(first))
            self.assertEqual(hook(second),'')


    def machine(self, root, name, origin, token, profile='default'):
        """A second machine: its own config and state dirs, holding one profile for session `name`."""
        (root / name).mkdir()
        write_profile(root / name / 'config',profile,origin,token)
        return {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(root/name/'config'),
                'A2A_STATE_DIR':str(root/name/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}

    def peer_token(self, root, name='laptop2'):
        self.add_peer(root,name)
        with closing(registry.connect(root / 'server.sqlite')) as db, db:
            return identity.issue(db,name)

    def mcp(self, env, session, tool, **arguments):
        req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':tool,'arguments':arguments}}
        out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',capture_output=True,
                             text=True,env=env|{'CLAUDE_CODE_SESSION_ID':session},check=True).stdout
        return json.loads(json.loads(out)['result']['content'][0]['text'])

    def ring(self, env, session, name='UserPromptSubmit'):
        done = subprocess.run([sys.executable,str(PLUGIN),'hook'],input=json.dumps({'session_id':session,'hook_event_name':name}),
                              capture_output=True,text=True,env=env,check=True)
        self.assertEqual(done.stderr,'')
        return done.stdout

    def test_hook_auto_binds_conversation_started_by_peer(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env = self.machine(root,'b',origin,self.peer_token(root),profile='work')
            mcp_env, b = env|{'A2A_PROFILE':'work'}, str(uuid4())
            sticky = self.mcp(mcp_env,b,'open_sticky',key='open')['id']  # B opted in under a non-default profile
            self.assertEqual(self.ring(env,b),'')
            sent, _ = self.tool(root,'send_to',peer='laptop2',key='k1',text='PRIVATE BODY')
            bell = self.ring(env,b)
            self.assertIn('A mailbox message is waiting',bell)
            self.assertNotIn('PRIVATE BODY',bell)
            self.assertNotIn(sent['mailbox'],bell)
            self.assertEqual(self.mcp(mcp_env,b,'bound')['mailboxes'],[sticky,sent['mailbox']])
            self.assertEqual([m['text'] for m in self.mcp(mcp_env,b,'read',mailbox=sent['mailbox'])['items']],['PRIVATE BODY'])
            self.assertEqual([a['action'] for a in audit].count('session'),2)  # A's send_to, then B's hook once, cached
            self.ring(env,b)
            self.assertEqual([a['action'] for a in audit].count('session'),2)

    def test_hook_never_binds_sticky_of_others(self):
        def extra(app):
            """Add listed items the server would never send this caller, to prove the hook filters them itself."""
            def wrapped(environ, start_response):
                if environ['REQUEST_METHOD'] != 'GET' or environ['PATH_INFO'] != '/v1/mailboxes' or environ.get('QUERY_STRING'):
                    return app(environ,start_response)
                page = json.loads(b''.join(app(environ,lambda *a, **k: None)))
                page['items'] += [{'id':'stranger','type':'temporary','owner':'test','participants':['x','y']},
                                  {'id':'stringy','type':'temporary','owner':'test','participants':'xtesty'},
                                  {'id':'oddsticky','type':'sticky','participants':['test']}]
                start_response('200 OK',[('Content-Type','application/json')])
                return [json.dumps(page).encode()]
            return wrapped
        with mailbox_server(wrap=extra) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            first, second = str(uuid4()), str(uuid4())
            box, _ = self.tool(root,'open_sticky',first,key='open')
            self.assertEqual(self.ring(self.enroll_env(root),first),'')
            deliver(root / 'server.sqlite',box['id'])
            self.assertIn('MCP',self.ring(self.enroll_env(root),first))
            self.assertEqual(self.ring(self.enroll_env(root),second),'')
            self.assertEqual(self.tool(root,'bound',first)[0]['mailboxes'],[box['id']])
            self.assertEqual(self.tool(root,'bound',second)[0]['mailboxes'],[])

    def test_hook_discovery_failure_is_silent(self):
        def no_list(app):
            def wrapped(environ, start_response):
                if environ['PATH_INFO'] in ('/v1/mailboxes','/v1/session') and environ['REQUEST_METHOD'] == 'GET':
                    start_response('503 Service Unavailable',[('Content-Type','application/json')])
                    return [b'{"code":"unavailable"}']
                return app(environ,start_response)
            return wrapped
        with mailbox_server(wrap=no_list) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            me, fresh = str(uuid4()), str(uuid4())
            box, _ = self.tool(root,'open_sticky',me,key='open')
            self.tool(root,'send',me,mailbox=box['id'],key='s',text='hello')
            self.assertIn('A mailbox message is waiting',self.ring(self.enroll_env(root),me))
            self.assertEqual(self.ring(self.enroll_env(root),fresh),'')
            with closing(sqlite3.connect(root / 'state/profiles/default' / f'{fresh}.sqlite')) as db:
                # discovery failed, yet the session's start is known, so mail after it will ring later
                self.assertEqual([k for k, in db.execute('SELECT key FROM meta')],['since'])
                self.assertEqual(db.execute('SELECT COUNT(*) FROM bindings').fetchone(),(0,))

    def test_hook_list_failure_still_rings_bound_mailbox(self):
        refused = []
        def no_list(app):
            def wrapped(environ, start_response):
                if environ['PATH_INFO'] == '/v1/mailboxes' and environ['REQUEST_METHOD'] == 'GET':
                    refused.append(1)
                    start_response('503 Service Unavailable',[('Content-Type','application/json')])
                    return [b'{"code":"unavailable"}']
                return app(environ,start_response)
            return wrapped
        with mailbox_server(wrap=no_list) as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            me = str(uuid4())
            box, _ = self.tool(root,'open_sticky',me,key='open')
            self.assertEqual(self.ring(self.enroll_env(root),me),'')  # identity and start time recorded
            deliver(root / 'server.sqlite',box['id'])
            self.assertIn('A mailbox message is waiting',self.ring(self.enroll_env(root),me))
            self.assertEqual((len(refused),[a['action'] for a in audit][-3:]),(2,['session','read','read']))

    def test_hook_default_fallback_only_without_other_state(self):
        with mailbox_server() as (root, token, origin, audit):
            config = root / 'config'
            write_profile(config,'default',origin,token)
            write_profile(config,'work',origin,token)
            me = str(uuid4())
            self.tool(root,'open_sticky',me,key='open')  # state under default
            env = self.enroll_env(root)
            work = env|{'A2A_PROFILE':'work','CLAUDE_CODE_SESSION_ID':(other := str(uuid4()))}
            req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'open_sticky','arguments':{'key':'o'}}}
            subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',capture_output=True,text=True,env=work,check=True)
            self.ring(env,other)
            self.assertTrue((root / 'state/profiles/work' / f'{other}.sqlite').exists())
            self.assertFalse((root / 'state/profiles/default' / f'{other}.sqlite').exists())
            claude = str(uuid4())
            self.ring(env|{'A2A_CLAUDE_SESSION':claude},claude)
            self.assertFalse((root / 'state/profiles/default' / f'{claude}.sqlite').exists())

    def test_hook_skips_history_before_fresh_session(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root)), str(uuid4())
            self.assertFalse((root / 'b/state').exists())
            sent, _ = self.tool(root,'send_to',peer='laptop2',key='k1',text='old news')
            self.assertEqual(self.ring(env,b,'SessionStart'),'')  # history from before this session started
            self.assertEqual(self.mcp(env,b,'bound')['mailboxes'],[sent['mailbox']])
            self.tool(root,'send_to',peer='laptop2',key='k2',text='PRIVATE BODY')
            bell = self.ring(env,b)
            self.assertIn('A mailbox message is waiting',bell)
            self.assertNotIn('PRIVATE BODY',bell)
            self.assertNotIn(sent['mailbox'],bell)
            self.assertEqual(self.ring(env,str(uuid4()).upper()),'')

    def test_hook_ignores_own_send_to(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root)), str(uuid4())
            a, mine = str(uuid4()), self.enroll_env(root)
            self.assertEqual(self.ring(mine,a),'')  # session start: records when this session began
            self.tool(root,'send_to',a,peer='laptop2',key='k1',text='hi')
            self.assertEqual(self.ring(mine,a),'')  # its own message is not news
            self.assertEqual(self.mcp(env,b,'send_to',peer='test',key='r1',text='reply')['message']['sender'],'laptop2')
            self.assertIn('A mailbox message is waiting',self.ring(mine,a))

    def test_hook_rings_after_join_in_session(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = {**self.enroll_env(root),'A2A_CONFIG_DIR':str(root/'b/config'),'A2A_STATE_DIR':str(root/'b/state')}, str(uuid4())
            self.assertEqual(self.ring(env,b),'')  # no profile yet: the hook has nothing to do
            self.assertEqual(self.mcp(env,b,'join',invite=f'{origin}/#{self.invite(root)}')['session'],'joiner')
            self.tool(root,'send_to',peer='joiner',key='k1',text='hi')  # before b's next prompt
            self.assertIn('A mailbox message is waiting',self.ring(env,b))

    def test_hook_rings_for_reply_to_first_send_to_under_profile(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root),profile='work'), str(uuid4())
            self.mcp(env|{'A2A_PROFILE':'work'},b,'send_to',peer='test',key='k1',text='hi')  # no hook has run yet
            self.tool(root,'send_to',peer='laptop2',key='r1',text='reply')
            self.assertIn('A mailbox message is waiting',self.ring(env,b))

    def test_hook_skips_own_sends_once_so_later_mailboxes_ring(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            a, env = str(uuid4()), self.enroll_env(root)
            self.assertEqual(self.ring(env,a),'')
            boxes = []
            for n in range(8):
                self.add_peer(root,f'p{n}')
                boxes.append(self.tool(root,'send_to',a,peer=f'p{n}',key=f'k{n}',text='mine')[0]['mailbox'])
            self.assertEqual(self.ring(env,a),'')  # own sends: looked at once, then skipped
            deliver(root / 'server.sqlite',boxes[-1],sender='p7')
            before = len(audit)
            self.assertIn('A mailbox message is waiting',self.ring(env,a))
            self.assertLessEqual([e['action'] for e in audit[before:]].count('read'),8)  # one page per mailbox
            self.assertEqual([m['text'] for m in self.tool(root,'read',a,mailbox=boxes[0])[0]['items']],['mine'])
            batch, _ = self.tool(root,'read',a,mailbox=boxes[-1])
            self.assertEqual([m['text'] for m in batch['items']],['mine','from peer'])
            self.assertTrue(self.tool(root,'confirm_read',a,mailbox=boxes[-1],batch=batch['batch'])[0]['confirmed'])
            self.assertEqual(self.ring(env,a),'')
            deliver(root / 'server.sqlite',boxes[-1],sender='p7',text='again')
            self.assertIn('A mailbox message is waiting',self.ring(env,a))
            with closing(sqlite3.connect(root / 'state/profiles/default' / f'{a}.sqlite')) as db, db:
                db.execute("UPDATE bindings SET seen='bogus' WHERE mailbox=?",(boxes[-1],))
            self.assertEqual(self.ring(env,a),'')  # a stale position is dropped...
            self.assertIn('A mailbox message is waiting',self.ring(env,a))  # ...and the read cursor used again

    def test_hook_pages_past_old_messages(self):
        with mailbox_server() as (root, token, origin, audit), mock.patch.object(registry,'PAGE_SIZE',2):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root)), str(uuid4())
            for n in range(3):
                self.tool(root,'send_to',peer='laptop2',key=f'k{n}',text='old')
            self.assertEqual(self.ring(env,b,'SessionStart'),'')
            self.tool(root,'send_to',peer='laptop2',key='k3',text='new')
            self.assertIn('A mailbox message is waiting',self.ring(env,b))

    def test_hook_no_default_fallback_when_other_profile_configured(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root)), str(uuid4())
            write_profile(root / 'b/config','work',origin,token)
            self.tool(root,'send_to',peer='laptop2',key='k1',text='hi')
            before = len(audit)
            self.assertEqual(self.ring(env,b),'')
            self.assertEqual(len(audit),before)
            self.assertFalse((root / 'b/state/profiles/default' / f'{b}.sqlite').exists())

    def test_hook_caps_discovery_at_one_second(self):
        spec = importlib.util.spec_from_file_location('bridge_cap',PLUGIN)
        bridge = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bridge)
        clock, calls = [100.0], []

        def call(self, method, suffix='', *, after=None, timeout=3, base='/v1/mailboxes', **_):
            calls.append((base+suffix,round(clock[0]-100,2),timeout))
            clock[0] += 0.3
            if base == '/v1/session':
                return {'session':'test'}
            if suffix:
                return {'items':[{'id':'m'}]}
            n = int(after or 0)+1  # endless pages, each naming one new conversation
            return {'items':[{'id':f'box{n}','type':'temporary','participants':['other','test']}],'next_cursor':str(n)}
        with TemporaryDirectory() as temp:
            root = Path(temp)
            write_profile(root / 'config','default','http://127.0.0.1:9','A'*43)
            env = {'A2A_CONFIG_DIR':str(root/'config'),'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1'}
            with mock.patch.dict(os.environ,env), mock.patch.object(bridge,'monotonic',lambda: clock[0]), \
                    mock.patch.object(bridge.Client,'call',call):
                self.assertIn('waiting',bridge.hook({'session_id':str(uuid4()),'hook_event_name':'UserPromptSubmit'})
                              ['hookSpecificOutput']['additionalContext'])
        discovery = [c for c in calls if not c[0].endswith('/messages')]
        self.assertTrue(all(at < 1 and timeout <= 0.65 for _, at, timeout in discovery),discovery)
        self.assertEqual(calls[len(discovery)][0],'/v1/mailboxes/box1/messages')

    def test_hook_rediscovers_identity_after_rejoin(self):
        with mailbox_server() as (root, token, origin, audit):
            write_profile(root / 'config','default',origin,token)
            env, b = self.machine(root,'b',origin,self.peer_token(root)), str(uuid4())
            self.assertEqual(self.ring(env,b),'')  # caches identity laptop2, nothing bound yet
            self.tool(root,'send_to',peer='laptop2',key='k1',text='hi')
            self.assertIn('waiting',self.ring(env,b))
            (root / 'b/config/default.token').write_text(self.peer_token(root,'laptop3'))  # re-joined as laptop3
            sent, _ = self.tool(root,'send_to',peer='laptop3',key='k2',text='hi again')
            bells = [self.ring(env,b) for _ in range(2)]  # one extra hook to notice the stale cache is fine
            self.assertIn('waiting',bells[1])
            self.assertIn(sent['mailbox'],self.mcp(env,b,'bound')['mailboxes'])
            with closing(sqlite3.connect(root / 'b/state/profiles/default' / f'{b}.sqlite')) as db:
                self.assertEqual(db.execute("SELECT value FROM meta WHERE key='session'").fetchone(),('laptop3',))
