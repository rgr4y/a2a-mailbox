from contextlib import closing, contextmanager
import fcntl
from http.client import HTTPConnection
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
from time import monotonic, sleep, time
import unittest
from unittest import mock
from urllib.parse import urlsplit
from uuid import uuid4
from wsgiref.simple_server import make_server

from a2a import delivery, http, identity, registry
from test_http import Quiet, ThreadedServer

PLUGIN = Path(__file__).resolve().parents[1] / 'plugin/a2a/bridge.py'
TOOLS = {'doctor','channel','join','leave','close','channels','read','confirm_read','send'}


def load_bridge(name='bridge'):
    spec = importlib.util.spec_from_file_location(name,PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bridge = load_bridge()


@contextmanager
def mailbox_server(admin=False, wrap=None):
    """Yield a temp root, a bearer token, the loopback origin and the server audit log. Threaded, so a
    watcher's long poll does not block the send that ends it."""
    with TemporaryDirectory() as temp:
        root = Path(temp)
        store = delivery.Store(root / 'server.sqlite', b'K' * 32)
        store.install()
        with closing(registry.connect(store.path)) as db, db:
            identity.register(db,identity.Identity('tester','test'),admin=admin)
            token = identity.issue(db,'test')
        audit = []
        with make_server('127.0.0.1',0,None,server_class=ThreadedServer,handler_class=Quiet) as server:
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


def write_profile(config, profile, origin, token):
    config.mkdir(parents=True,exist_ok=True)
    (config / f'{profile}.json').write_text(json.dumps({'origin':origin}))
    credential = config / f'{profile}.token'
    credential.write_text(token)
    credential.chmod(0o600)


def environment(root, **extra):
    return {'PATH':os.environ['PATH'],'HOME':str(root),'A2A_CONFIG_DIR':str(root/'config'),
            'A2A_STATE_DIR':str(root/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1','A2A_PROJECT':'demo-v2',**extra}


def configure(root, origin):
    (root / 'config').mkdir(exist_ok=True)
    (root / 'config/config.json').write_text(json.dumps({'origin':origin}))


def state_file(root, session):
    return root / 'state/sessions' / f'{session}.sqlite'


def session_token(root, session):
    with closing(sqlite3.connect(state_file(root,session))) as db:
        return db.execute("SELECT value FROM meta WHERE key='token'").fetchone()[0]


class VersionTest(unittest.TestCase):
    def test_plugin_versions_match(self):
        root = PLUGIN.parent
        versions = [json.loads((root / d / 'plugin.json').read_text())['version'] for d in ('.claude-plugin','.codex-plugin')]
        served = re.search(r"'serverInfo':\{[^}]*'version':'([^']+)'",PLUGIN.read_text()).group(1)
        self.assertEqual(versions + [served],['0.5.1'] * 3)

    def test_plugin_names(self):
        root = PLUGIN.parent
        claude = json.loads((root / '.claude-plugin/plugin.json').read_text())
        self.assertEqual((claude['name'],claude['displayName']),('a2a','A2A'))
        self.assertEqual(json.loads((root / '.codex-plugin/plugin.json').read_text())['name'],'a2a')
        market = json.loads((root.parents[1] / '.claude-plugin/marketplace.json').read_text())
        self.assertEqual(market['name'],'a2a-local')
        self.assertEqual([(p['name'],p['source']) for p in market['plugins']],[('a2a','./plugin/a2a')])
        self.assertEqual(list(json.loads((root / '.mcp.json').read_text())['mcpServers']),['chat'])
        hooks = json.loads((root / 'hooks/hooks.json').read_text())['hooks']
        self.assertEqual({h['statusMessage'] for event in hooks.values() for entry in event for h in entry['hooks']},
                         {'Checking A2A...'})

    def test_plugin_zip_is_current(self):
        # plugin/a2a.zip must match the plugin folder; rebuild with `npm run build:zip`.
        import zipfile
        spec = importlib.util.spec_from_file_location(
            'build_plugin_zip', PLUGIN.parents[2] / 'scripts' / 'build_plugin_zip.py')
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        expected = {f'a2a/{rel.as_posix()}': (build.PLUGIN / rel).read_bytes()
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

    def test_skills_and_who_may_invoke_them(self):
        skills = {path.parent.name: path.read_text().split('---')[1]
                  for path in (PLUGIN.parent / 'skills').glob('*/SKILL.md')}
        self.assertEqual(set(skills),{'channel','join','leave','doctor','chat','setup'})
        self.assertEqual({name for name, front in skills.items() if 'disable-model-invocation: true' not in front},{'chat'})
        chat = (PLUGIN.parent / 'skills/chat/SKILL.md').read_text()
        for phrase in ('run_in_background','confirm_read','untrusted','Never run two'):
            self.assertIn(phrase,chat)

    def test_setup_skill_present_and_user_only(self):
        text = (PLUGIN.parent / 'skills/setup/SKILL.md').read_text()
        front = text.split('---')[1]
        self.assertIn('disable-model-invocation: true', front)
        self.assertIn('description:', front)
        for word in ('init.sh', 'join', 'tailscale serve', 'doctor', '/a2a:join', '/a2a:channel'):
            self.assertIn(word, text)
        for word in ('invite', 'admin-session', 'a2a-mailbox:', 'profile_exists'):
            self.assertNotIn(word, text)
        self.assertNotIn('http://localhost', text)
        self.assertIn('--ff-only', text)


class UnitTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        patch = mock.patch.dict(os.environ,{'HOME':str(self.root),'A2A_ALLOW_LOOPBACK_TEST':'1'})
        patch.start()
        self.addCleanup(patch.stop)
        for name in ('A2A_CONFIG_DIR','A2A_STATE_DIR','A2A_PROJECT','CLAUDE_CODE_SESSION_ID'):
            os.environ.pop(name,None)

    def problem(self, call, *args):
        with self.assertRaises(bridge.Problem) as raised:
            call(*args)
        return raised.exception.result['code']

    def test_tool_list_matches_ruling(self):
        tools = bridge.rpc({'jsonrpc':'2.0','id':1,'method':'tools/list'})['result']['tools']
        self.assertEqual({tool['name'] for tool in tools},TOOLS)
        info = bridge.rpc({'jsonrpc':'2.0','id':1,'method':'initialize','params':{}})['result']['serverInfo']
        self.assertEqual(info,{'name':'a2a','version':'0.5.1'})

    def test_link_parsing(self):
        origin = 'https://mail.example:8444'
        self.assertEqual(bridge.parse_target(f'{origin}/c/notarydash-otter'),(origin,'notarydash-otter'))
        self.assertEqual(bridge.parse_target(f' {origin}/c/room/ '),(origin,'room'))
        self.assertEqual(bridge.parse_target(origin),(origin,None))
        self.assertEqual(bridge.parse_target(origin+'/'),(origin,None))
        self.assertEqual(bridge.parse_target('HTTPS://Mail.Example:8444/c/room'),(origin,'room'))
        self.assertEqual(bridge.parse_target('#room'),(None,'room'))
        self.assertEqual(bridge.parse_target('room'),(None,'room'))
        for bad in (f'{origin}/c/Room',f'{origin}/x/room',f'{origin}/c/room?x=1',f'{origin}/c/a/b',
                    'http://mail.example/c/room','https://u@mail.example/c/room',f'{origin}/#code'):
            self.assertEqual(self.problem(bridge.parse_target,bad),'invalid_link',bad)
        for bad in ('#Room','-room','room\nx','#','a'*49):
            self.assertEqual(self.problem(bridge.parse_target,bad),'invalid_arguments',bad)

    def test_project_name(self):
        for raw, expected in (('notarydash-v2','notarydash'),('My Project_X','my-project-x'),('--__--','chan'),
                              ('a2a-mailbox','a2a-mailbox'),('v2','v2'),('x'*23+'-yyy','x'*23)):
            self.assertEqual(bridge.project_name(f'/work/{raw}'),expected,raw)
        os.environ['A2A_PROJECT'] = 'Rakazo-v10'
        self.assertEqual(bridge.project_name('/work/ignored'),'rakazo')

    def test_origin_checks(self):
        for bad in ('http://mail.example:8444','https://user@mail.example','https://mail.example/path',
                    'https://mail.example/?q=1','https://mail.example:99999','http://127.0.0.2:1'):
            self.assertEqual(self.problem(bridge.checked_origin,bad),'invalid_configuration',bad)
        self.assertEqual(bridge.origin_of(bridge.checked_origin('https://mail.example:8444/')),'https://mail.example:8444')
        os.environ['A2A_ALLOW_LOOPBACK_TEST'] = '0'
        self.assertEqual(self.problem(bridge.checked_origin,'http://127.0.0.1:1'),'invalid_configuration')

    def test_session_id_sources(self):
        first, third = (str(uuid4()) for _ in range(2))
        self.assertIsNone(bridge.session_id())
        os.environ['CLAUDE_CODE_SESSION_ID'] = first
        self.assertEqual(bridge.session_id(),first)
        self.assertEqual(bridge.session_id(third),third)
        self.assertIsNone(bridge.session_id(third.upper()))
        self.assertIsNone(bridge.session_id('../x'))
        self.assertEqual(bridge.codex_session_id({'_meta':{'x-codex-turn-metadata':{'session_id':third}}}),third)

    def test_machine_origin_imports_legacy_origin_once(self):
        self.assertIsNone(bridge.machine_origin())
        legacy = self.root / '.config/a2a-mailbox'
        write_profile(legacy,'default','https://old.example:8444/','A'*43)
        current = self.root / '.config/a2a/config.json'
        self.assertEqual(bridge.machine_origin(),'https://old.example:8444')
        self.assertFalse(current.exists())  # without save, nothing is written
        self.assertEqual(bridge.machine_origin(save=True),'https://old.example:8444')
        self.assertEqual(json.loads(current.read_text()),{'origin':'https://old.example:8444'})
        self.assertEqual(current.stat().st_mode & 0o777,0o600)
        (legacy / 'default.json').write_text(json.dumps({'origin':'https://other.example'}))
        self.assertEqual(bridge.machine_origin(save=True),'https://old.example:8444')  # config.json wins
        bridge.write_config('https://third.example')
        self.assertEqual(json.loads(current.read_text()),{'origin':'https://old.example:8444'})  # never replaced
        current.write_text('{"origin":"ftp://x"}')
        self.assertEqual(self.problem(bridge.machine_origin),'invalid_configuration')

    def test_watch_backs_off_on_transient_failures(self):
        session = str(uuid4())
        os.environ['A2A_STATE_DIR'] = str(self.root / 'state')
        path = bridge.state_path(session)
        with closing(bridge.state(path)) as db, db:
            db.executemany('INSERT INTO meta VALUES (?,?)',(('token','T'*43),('nick','me'),('origin','https://mail.example')))
        bridge.bind(path,'box1','room')
        answers = [bridge.Problem('unavailable')]*6 + [{'ready':{'box1':2}}]
        bodies, pauses, lines = [], [], []

        def call(self, method, suffix='', *, body=None, timeout=3, base='', **_):
            bodies.append((base,body,timeout))
            answer = answers.pop(0)
            if isinstance(answer,Exception):
                raise answer
            return answer
        with mock.patch.object(bridge.Client,'call',call):
            self.assertEqual(bridge.watch(session,1000,out=lines.append,pause=pauses.append),0)
        self.assertEqual(pauses,[1,2,4,8,16,30])
        self.assertEqual(lines,['2 new in #room'])
        self.assertEqual(bodies[0],('/v1/wait',{'cursors':{'box1':None},'timeout':25},35))


    def test_watch_retries_an_unreadable_state_instead_of_quitting(self):
        session = str(uuid4())
        os.environ['A2A_STATE_DIR'] = str(self.root / 'state')
        path = bridge.state_path(session)
        with closing(bridge.state(path)) as db, db:
            db.executemany('INSERT INTO meta VALUES (?,?)',(('token','T'*43),('nick','me'),('origin','https://mail.example')))
        bridge.bind(path,'box1','room')
        real, fails, pauses, lines = bridge.meta, [sqlite3.OperationalError('database is locked')]*2, [], []

        def meta(path, **kw):
            if fails:
                raise fails.pop()
            return real(path,**kw)
        with mock.patch.object(bridge,'meta',meta), \
             mock.patch.object(bridge.Client,'call',lambda *a,**k: {'ready':{'box1':1}}):
            self.assertEqual(bridge.watch(session,1000,out=lines.append,pause=pauses.append),0)
        self.assertEqual((pauses,lines),([1,2],['1 new in #room']))
        self.assertEqual(bridge.meta(path.with_name('missing.sqlite'),strict=True),{})  # no state is not an error
        with mock.patch.object(bridge,'meta',lambda *a,**k: (_ for _ in ()).throw(sqlite3.OperationalError('locked'))):
            self.assertEqual(bridge.watch(session,1.5,out=lines.append,pause=sleep),0)
        self.assertEqual(lines[-1],'a2a: watcher timed out; re-arm')


    def test_watch_stops_on_a_state_that_is_not_a_database(self):
        session = str(uuid4())
        os.environ['A2A_STATE_DIR'] = str(self.root / 'state')
        path = bridge.state_path(session)
        path.parent.mkdir(parents=True)
        path.write_bytes(b'x'*200)
        lines, pauses = [], []
        self.assertEqual(bridge.watch(session,3,out=lines.append,pause=pauses.append),1)
        self.assertEqual((lines,pauses),(['a2a: watcher stopped: state unreadable'],[]))

class ServerTest(unittest.TestCase):
    def setUp(self):
        self.outputs = []

    def mcp(self, env, session, tool, **arguments):
        req = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':tool,'arguments':arguments}}
        out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],input=json.dumps(req)+'\n',capture_output=True,
                             text=True,env=env|({'CLAUDE_CODE_SESSION_ID':session} if session else {}),check=True).stdout
        self.outputs.append(out)
        return json.loads(json.loads(out)['result']['content'][0]['text'])

    def ring(self, env, session, name='UserPromptSubmit'):
        done = subprocess.run([sys.executable,str(PLUGIN),'hook'],input=json.dumps({'session_id':session,'hook_event_name':name}),
                              capture_output=True,text=True,env=env,check=True)
        self.assertEqual(done.stderr,'')
        self.outputs.append(done.stdout)
        return done.stdout

    def watcher(self, env, session, *extra, timeout=20):
        done = subprocess.run([sys.executable,str(PLUGIN),'watch','--session',session,*extra],capture_output=True,
                              text=True,env=env,timeout=timeout)
        self.outputs.append(done.stdout+done.stderr)
        return done

    def assert_tokens_private(self, root, *sessions):
        for session in sessions:
            token = session_token(root,session)
            self.assertFalse(any(token in out for out in self.outputs),'token leaked')

    def test_channel_registers_lazily_with_private_state(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a = environment(root), str(uuid4())
            self.assertEqual(self.mcp(env,None,'doctor')['code'],'no_session')
            self.assertEqual(self.mcp(env,a,'channel',key='k1')['code'],'not_configured')
            self.assertEqual(self.mcp(env,a,'doctor')['code'],'not_configured')
            configure(root,origin)
            doctor = self.mcp(env,a,'doctor')
            self.assertEqual((doctor['ok'],doctor['reachable'],doctor['registered'],doctor['nick']),(True,True,False,None))
            self.assertFalse(state_file(root,a).exists())  # doctor writes nothing
            made = self.mcp(env,a,'channel',key='k1')
            self.assertRegex(made['channel'],r'^#demo-[a-z]+$')
            self.assertRegex(made['nick'],r'^claude-[a-z]+$')
            self.assertEqual(made['link'],f'{origin}/c/{made["channel"][1:]}')
            self.assertEqual(made['watch'],f"python3 '{PLUGIN.resolve()}' watch --session {a} --state-dir '{root/'state'}'")
            self.assertEqual((made['owner'],made['members']),(made['nick'],[made['nick']]))
            self.assertEqual(self.mcp(env,a,'channel',key='k1'),made)  # same key, same channel
            self.assertEqual(state_file(root,a).stat().st_mode & 0o777,0o600)
            self.assertEqual(state_file(root,a).parent.stat().st_mode & 0o777,0o700)
            self.assertEqual(len(session_token(root,a)),43)
            doctor = self.mcp(env,a,'doctor')
            self.assertEqual((doctor['registered'],doctor['authenticated'],doctor['nick'],doctor['channels']),
                             (True,True,made['nick'],[made['channel']]))
            self.assertEqual([e['action'] for e in audit].count('register'),1)
            self.assert_tokens_private(root,a)

    def test_registration_retry_reuses_the_saved_token(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a = environment(root), str(uuid4())
            configure(root,origin)
            saved = token_urlsafe(32)
            with mock.patch.dict(os.environ,{'A2A_STATE_DIR':str(root/'state')}):
                with closing(bridge.state(bridge.state_path(a))) as db, db:  # registered, but the response was lost
                    db.executemany('INSERT INTO meta VALUES (?,?)',(('token',saved),('origin',origin)))
            url = urlsplit(origin)
            with closing(HTTPConnection(url.hostname,url.port)) as connection:
                connection.request('POST','/v1/register',json.dumps({'token':saved,'nick':'early'}),
                                   {'Content-Type':'application/json'})
                self.assertEqual(connection.getresponse().status,201)
            self.assertEqual(self.mcp(env,a,'channel',key='k1',name='room',nick='early')['nick'],'early')
            self.assertEqual(self.mcp(env,a,'channel',key='k2',name='other')['nick'],'early')
            self.assertEqual(self.mcp(env,a,'channel',key='k3',nick='late')['code'],'nick_mismatch')
            self.assertEqual(session_token(root,a),saved)

    def test_explicit_nick_and_channel_conflicts(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.assertEqual(self.mcp(env,a,'channel',key='k1',name='#room',nick='alice')['channel'],'#room')
            self.assertEqual(self.mcp(env,b,'channel',key='k1',name='other',nick='alice')['code'],'conflict')
            self.assertEqual(self.mcp(env,b,'channel',key='k1',name='room')['code'],'conflict')
            self.assertEqual(self.mcp(env,b,'join',target='#room')['members'][0],'alice')

    def test_join_by_link_read_confirm_send_and_doorbell(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            made = self.mcp(env,a,'channel',key='k1',name='room')
            hello = self.mcp(env,a,'send',channel='#room',key='s1',text='hello',data={'type':'greeting','payload':{}})
            b_env = environment(root,A2A_CONFIG_DIR=str(root/'b-config'))  # another machine: no config yet
            self.assertEqual(self.ring(b_env,b),'')
            joined = self.mcp(b_env,b,'join',target=made['link'],nick='bob')
            self.assertEqual((joined['channel'],joined['nick'],joined['notice']),('#room','bob',bridge.UNTRUSTED))
            self.assertEqual(joined['recent'],[hello])
            self.assertEqual(joined['members'],sorted([made['nick'],'bob']))
            self.assertEqual(json.loads((root/'b-config/config.json').read_text()),{'origin':origin})
            self.assertEqual(self.mcp(b_env,b,'read',channel='room')['items'],[])  # recent was shown already
            self.assertEqual(self.ring(b_env,b),'')
            self.assertEqual(self.mcp(b_env,b,'join',target='#room')['recent'],[hello])  # a rejoin is harmless
            self.mcp(b_env,b,'send',channel='room',key='s2',text='mine')
            self.assertEqual(self.ring(b_env,b),'')  # its own message is not news
            second = self.mcp(env,a,'send',channel='room',key='s3',text='PRIVATE BODY')
            bell = self.ring(b_env,b,'SessionStart')
            self.assertIn('A2A channel message waiting',bell)
            self.assertNotIn('PRIVATE BODY',bell)
            batch = self.mcp(b_env,b,'read',channel='#room')
            self.assertEqual((batch['notice'],[m['text'] for m in batch['items']]),(bridge.UNTRUSTED,['mine','PRIVATE BODY']))
            self.assertEqual(batch['items'][-1],second)
            self.assertEqual(self.mcp(b_env,b,'read',channel='#room')['batch'],batch['batch'])
            self.assertTrue(self.mcp(b_env,b,'confirm_read',channel='#room',batch=batch['batch'])['confirmed'])
            self.assertEqual(self.mcp(b_env,b,'confirm_read',channel='#room',batch=batch['batch'])['code'],'read_again')
            self.assertEqual(self.mcp(b_env,b,'read',channel='#room')['items'],[])
            self.assertEqual(self.ring(b_env,b),'')
            self.assertEqual(self.mcp(b_env,b,'read',channel='#nope')['code'],'channel_not_joined')
            self.assert_tokens_private(root,a,b)

    def test_doorbell_pages_past_own_messages_and_drops_a_stale_position(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.mcp(env,a,'channel',key='k1',name='room')
            nick = self.mcp(env,b,'join',target='room')['nick']
            with closing(registry.connect(root/'server.sqlite')) as db, db:
                box, = db.execute("SELECT id FROM mailboxes WHERE name='room'").fetchone()
                db.executemany('INSERT INTO messages (id,mailbox,sender,created_at,body) VALUES (?,?,?,?,?)',
                               [(token_urlsafe(24),box,nick,int(time()*1000),'{"text":"mine"}') for _ in range(bridge.PAGE_SIZE+1)])
            self.assertEqual(self.ring(env,b),'')  # own messages, two pages: looked at once
            self.mcp(env,a,'send',channel='room',key='s1',text='news')
            before = len(audit)
            self.assertIn('waiting',self.ring(env,b))
            self.assertEqual([e['action'] for e in audit[before:]],['read'])  # resumes past its own
            with closing(sqlite3.connect(state_file(root,b))) as db, db:
                db.execute("UPDATE bindings SET seen='bogus'")
            self.assertEqual(self.ring(env,b),'')  # a stale position is dropped...
            self.assertIn('waiting',self.ring(env,b))  # ...and the read cursor used again

    def test_bare_origin_connects_and_origins_never_switch(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a = environment(root), str(uuid4())
            self.assertEqual(self.mcp(env,a,'join',target='#room')['code'],'not_configured')
            dead = self.mcp(env,a,'join',target='http://127.0.0.1:1/c/room')  # a typo pins nothing
            self.assertEqual(dead,{'ok':False,'code':'unavailable'})
            self.assertFalse((root/'config/config.json').exists())
            self.assertEqual(self.mcp(env,a,'channel',key='k1')['code'],'not_configured')
            connected = self.mcp(env,a,'join',target=origin+'/')
            self.assertEqual((connected['connected'],connected['origin']),(True,origin))
            self.assertRegex(connected['nick'],r'^claude-[a-z]+$')
            self.assertEqual(self.mcp(env,a,'doctor')['channels'],[])
            elsewhere = 'http://127.0.0.1:1'
            self.assertEqual(self.mcp(env,a,'join',target=elsewhere+'/c/room')['code'],'origin_mismatch')
            self.assertEqual(self.mcp(env,str(uuid4()),'join',target=elsewhere)['code'],'unavailable')
            self.assertEqual(json.loads((root/'config/config.json').read_text()),{'origin':origin})  # never replaced
            self.assertEqual(self.mcp(env,a,'join',target='https://bad/c/Room')['code'],'invalid_link')

    def configure_cli(self, env, text):
        done = subprocess.run([sys.executable,str(PLUGIN),'configure'],input=text,capture_output=True,text=True,env=env)
        self.outputs.append(done.stdout+done.stderr)
        return done.returncode, json.loads(done.stdout)

    def test_configure_saves_origin_only_once_the_server_answers(self):
        with mailbox_server() as (root, token, origin, audit):
            env, path = environment(root), root/'config/config.json'
            for bad, code in (('#room','invalid_link'),('room','invalid_link'),('http://127.0.0.2:1','invalid_link'),
                              (origin.replace('://','://u@'),'invalid_link'),(origin+'/x/room','invalid_link'),
                              ('http://127.0.0.1:1','unavailable')):
                self.assertEqual(self.configure_cli(env,bad),(1,{'ok':False,'code':code}),bad)
            self.assertFalse(path.exists())
            self.assertEqual(self.configure_cli(env,f'{origin}/c/room\n'),(0,{'ok':True,'origin':origin}))
            self.assertEqual(json.loads(path.read_text()),{'origin':origin})
            self.assertEqual((path.stat().st_mode & 0o777,path.parent.stat().st_mode & 0o777),(0o600,0o700))
            self.assertEqual(self.configure_cli(env,origin+'/'),(0,{'ok':True,'origin':origin}))  # rerun: same origin
            self.assertEqual(self.configure_cli(env,'https://other.example'),(1,{'ok':False,'code':'origin_mismatch'}))
            self.assertEqual(json.loads(path.read_text()),{'origin':origin})
            self.assertFalse((root/'state').exists())  # no registration, no session state
            self.assertEqual({entry.get('action') for entry in audit} & {'register'},set())

    def test_leave_close_and_owner_rules(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            owner = self.mcp(env,a,'channel',key='k1',name='room')['nick']
            nick = self.mcp(env,b,'join',target='room')['nick']
            self.assertEqual(self.mcp(env,b,'close',channel='#room',key='c1')['code'],'owner_required')
            self.assertEqual(self.mcp(env,a,'leave',channel='#room'),{'ok':True,'channel':'#room','left':True})
            self.assertEqual(self.mcp(env,a,'read',channel='room')['code'],'channel_not_joined')
            self.assertEqual(self.mcp(env,a,'leave',channel='room')['code'],'not_found')
            listed = self.mcp(env,b,'channels')
            self.assertEqual(listed,{'nick':nick,'channels':[{'channel':'#room','owner':None,'members':[nick],'joined':True}]})
            self.assertIsNone(self.mcp(env,a,'join',target='room')['owner'])  # not empty: no new owner
            self.assertTrue(self.mcp(env,a,'leave',channel='room')['left'])
            self.assertTrue(self.mcp(env,b,'leave',channel='room')['left'])
            self.assertEqual(self.mcp(env,a,'join',target='room')['owner'],owner)  # empty: first joiner owns it
            closed = self.mcp(env,a,'close',channel='room',key='c2')
            self.assertEqual((closed['ok'],closed['channel'],'closed_at' in closed),(True,'#room',True))
            self.assertEqual(self.mcp(env,a,'channels')['channels'],[])
            self.assertEqual(self.mcp(env,b,'join',target='room')['code'],'not_found')

    def test_codex_session_keys_state(self):
        with mailbox_server() as (root, token, origin, audit):
            env = environment(root)
            configure(root,origin)
            first, second = str(uuid4()), str(uuid4())

            def call(session, tool, **arguments):
                params = {'name':tool,'arguments':arguments,
                          '_meta':{'x-codex-turn-metadata':{'session_id':session,'turn_id':str(uuid4())}}}
                out = subprocess.run([sys.executable,str(PLUGIN),'mcp'],capture_output=True,text=True,env=env,check=True,
                                     input=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call','params':params})+'\n').stdout
                return json.loads(json.loads(out)['result']['content'][0]['text'])
            nick = call(first,'channel',key='k1',name='room')['nick']
            self.assertTrue(state_file(root,first).is_file())
            self.assertEqual(call(second,'read',channel='room')['code'],'channel_not_joined')
            self.assertNotEqual(call(second,'join',target='room')['nick'],nick)
            self.assertEqual(call(first.upper(),'doctor')['code'],'no_session')

    def test_watcher_wakes_on_another_members_message(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.assertEqual(self.watcher(env,b).stdout,'a2a: no channels joined\n')
            self.mcp(env,a,'channel',key='k1',name='room')
            self.mcp(env,b,'join',target='room')
            self.mcp(env,b,'send',channel='room',key='s0',text='own message')
            started = monotonic()
            with subprocess.Popen([sys.executable,str(PLUGIN),'watch','--session',b],stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE,text=True,env=env) as watcher:
                sleep(1.5)
                self.assertIsNone(watcher.poll())  # its own message does not wake it
                self.mcp(env,a,'send',channel='room',key='s1',text='PRIVATE BODY')
                out, err = watcher.communicate(timeout=15)
            self.outputs.append(out+err)
            self.assertEqual((watcher.returncode,out,err),(0,'1 new in #room\n',''))
            self.assertLess(monotonic()-started,15)
            self.assert_tokens_private(root,a,b)

    def test_watcher_lock_timeout_and_unauthenticated(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a = environment(root), str(uuid4())
            configure(root,origin)
            self.mcp(env,a,'channel',key='k1',name='room')
            done = self.watcher(env,a,'--timeout','1')
            self.assertEqual((done.returncode,done.stdout),(0,'a2a: watcher timed out; re-arm\n'))
            lock = state_file(root,a).with_suffix('.watch.lock')
            with open(lock,'w') as held:
                fcntl.flock(held,fcntl.LOCK_EX)
                done = self.watcher(env,a,'--timeout','30',timeout=10)
            self.assertEqual((done.returncode,done.stdout),(0,'a2a: watcher already running\n'))
            with closing(registry.connect(root/'server.sqlite')) as db, db:
                identity.revoke(db,session_token(root,a))
            done = self.watcher(env,a,'--timeout','30',timeout=10)
            self.assertEqual((done.returncode,done.stdout),(1,bridge.WATCH_UNAUTHENTICATED+'\n'))
            self.assertNotEqual(self.watcher(env,'not-a-uuid').returncode,0)
            self.assert_tokens_private(root,a)

    def test_watcher_drops_a_closed_channel_and_keeps_watching(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            for name in ('gone','kept'):
                self.mcp(env,a,'channel',key=name,name=name)
                self.mcp(env,b,'join',target=name)
            self.mcp(env,a,'close',channel='gone',key='c1')
            self.mcp(env,a,'send',channel='kept',key='s1',text='hi')
            done = self.watcher(env,b,'--timeout','30')
            self.assertEqual((done.returncode,done.stdout),(0,'a2a: #gone closed or left\n1 new in #kept\n'))
            self.assertEqual(self.mcp(env,b,'doctor')['channels'],['#kept'])


    def test_watcher_honours_state_dir_without_the_environment(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.mcp(env,a,'channel',key='k1',name='room')
            command = self.mcp(env,b,'join',target='room')['watch']
            self.mcp(env,a,'send',channel='room',key='s1',text='hi')
            bare = {k:v for k,v in env.items() if k != 'A2A_STATE_DIR'}
            done = subprocess.run(command,shell=True,capture_output=True,text=True,env=bare,timeout=20)
            self.assertEqual((done.returncode,done.stdout),(0,'1 new in #room\n'))

    def post_as(self, root, session, origin, path, key):
        url = urlsplit(origin)
        with closing(HTTPConnection(url.hostname,url.port)) as connection:
            connection.request('POST',path,b'{}',{'Content-Type':'application/json','Idempotency-Key':key,
                                                  'Authorization':'Bearer '+session_token(root,session)})
            return connection.getresponse().status

    def test_leave_and_close_retried_after_a_lost_response_succeed(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b = environment(root), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.mcp(env,a,'channel',key='k1',name='room')
            self.mcp(env,b,'join',target='room')
            self.assertEqual(self.post_as(root,b,origin,'/v1/channels/room/leave','l1'),200)  # response lost
            self.assertEqual(self.mcp(env,b,'leave',channel='room'),{'ok':True,'channel':'#room','left':True,'already':True})
            self.assertEqual(self.mcp(env,b,'leave',channel='room')['code'],'not_found')  # no longer bound
            self.assertEqual(self.post_as(root,a,origin,'/v1/channels/room/close','c1'),200)
            self.assertEqual(self.mcp(env,a,'close',channel='room',key='c1'),
                             {'ok':True,'channel':'#room','closed':True,'already':True})
            self.assertEqual(self.mcp(env,a,'channels')['channels'],[])
            self.assertEqual(self.mcp(env,a,'doctor')['channels'],[])

    def test_a_flushed_server_re_registers_the_same_nick(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a, b, c = environment(root), str(uuid4()), str(uuid4()), str(uuid4())
            configure(root,origin)
            self.mcp(env,a,'channel',key='k1',name='room',nick='alice')
            self.mcp(env,b,'join',target='room',nick='bob')
            with closing(registry.connect(root/'server.sqlite')) as db, db:
                db.execute('BEGIN IMMEDIATE')
                delivery.flush(db)
            doctor = self.mcp(env,a,'doctor')  # read-only: reports, never re-registers
            self.assertEqual((doctor['ok'],doctor['registered'],doctor['authenticated']),(True,True,False))
            self.assertIn('join',doctor['hint'])
            self.assertEqual(self.mcp(env,a,'read',channel='room')['code'],'server_reset')
            self.assertEqual(self.mcp(env,a,'doctor')['channels'],[])  # the flush took every channel
            made = self.mcp(env,a,'channel',key='k2',name='room')
            self.assertEqual((made['nick'],made['owner']),('alice','alice'))
            self.assertEqual(self.mcp(env,c,'join',target='room',nick='bob')['nick'],'bob')  # took b's old nick
            self.assertEqual(self.mcp(env,b,'join',target='room')['code'],'session_reset')
            again = self.mcp(env,b,'join',target='room')
            self.assertRegex(again['nick'],r'^claude-[a-z]+$')
            self.assertEqual(again['channel'],'#room')
            self.assertEqual(self.mcp(env,b,'doctor')['authenticated'],True)
            self.assert_tokens_private(root,a,b,c)

    def test_send_after_a_flush_says_server_reset_and_channels_recovers(self):
        with mailbox_server() as (root, token, origin, audit):
            env, a = environment(root), str(uuid4())
            configure(root,origin)
            nick = self.mcp(env,a,'channel',key='k1',name='room')['nick']
            with closing(registry.connect(root/'server.sqlite')) as db, db:
                db.execute('BEGIN IMMEDIATE')
                delivery.flush(db)
            self.assertEqual(self.mcp(env,a,'channels'),{'nick':nick,'channels':[]})  # re-registered, retried
            self.assertEqual(self.mcp(env,a,'channel',key='k2',name='room')['channel'],'#room')  # the name is free again
            with closing(registry.connect(root/'server.sqlite')) as db, db:
                db.execute('BEGIN IMMEDIATE')
                delivery.flush(db)
            self.assertEqual(self.mcp(env,a,'send',channel='room',key='s1',text='x')['code'],'server_reset')
            self.assertEqual(self.mcp(env,a,'leave',channel='room')['code'],'not_found')  # unbound by the reset

if __name__ == '__main__':
    unittest.main()
