from contextlib import closing
from importlib import import_module
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from a2a import delivery, identity, registry
from review import coordinator


class LocalAPI:
    def __init__(self, store, caller):
        self.store = store
        self.caller = caller
        self.before_ack = lambda: None

    def open(self, key, peers):
        return self.run('open',key=key,body={'type':'temporary','participants':peers})

    def read(self, box, after):
        return self.run('read',mailbox=box,after=after)

    def ack(self, box, message, key):
        self.before_ack()
        return self.run('ack',mailbox=box,message=message,key=key)

    def close(self, box, key):
        return self.run('close',mailbox=box,key=key)

    def send(self, box, key, kind, head):
        return self.run('send',mailbox=box,key=key,body={'text':'Reviewed changes',
                        'data':{'type':kind,'payload':{'head':head}}})

    def run(self, action, **kwargs):
        with closing(registry.connect(self.store.path)) as db, db:
            db.execute('BEGIN IMMEDIATE' if 'key' in kwargs else 'BEGIN')
            return self.store.run(db,self.caller,action,0,**kwargs)[1]


class ReviewTest(unittest.TestCase):
    def test_start_required_wrong_sha_rejected_and_acceptance_precedes_ack(self):
        self.assertTrue(hasattr(coordinator,'Review'), 'review coordinator not implemented')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            service = delivery.Store(root/'mail.sqlite', b'N'*32)
            service.install()
            with closing(registry.connect(service.path)) as db, db:
                identity.register(db,identity.Identity('coordinator','c'))
                identity.register(db,identity.Identity('reviewer','r'))
                identity.allow_peer(db,'c','r')
            control, reviewer = LocalAPI(service,'c'), LocalAPI(service,'r')
            record = root/'reviews.sqlite'
            review = coordinator.Review(record,control)
            head = 'a'*40
            box = review.prepare('attempt-one','r',head,'Review the diff against main.').mailbox
            plan = review.prepare('attempt-one','r',head,'Review the diff against main.')
            self.assertEqual(plan.mailbox,box)
            self.assertIn('Review the diff against main.',plan.prompt)
            self.assertIn(head,plan.prompt)
            self.assertIn(box,plan.prompt)
            self.assertEqual(review.poll('attempt-one'),'launch unconfirmed')
            reviewer.send(box,'early','review.findings',head)
            reviewer.send(box,'wrong-start','review.started','b'*40)
            self.assertEqual(review.poll('attempt-one'),'launch unconfirmed')
            reviewer.send(box,'started','review.started',head)
            reviewer.send(box,'wrong-final','review.findings','b'*40)
            self.assertEqual(review.poll('attempt-one'),'started')
            accepted = reviewer.send(box,'correct','review.findings',head)
            control.before_ack = lambda: self.assertEqual(coordinator.Review(record,control).findings('attempt-one'),accepted)
            self.assertEqual(review.poll('attempt-one'),'acknowledged')
            self.assertEqual(service.prune(0),1)
            self.assertEqual(coordinator.Review(record,control).findings('attempt-one'),accepted)
            self.assertEqual(review.poll('attempt-one'),'acknowledged')


ROOT = Path(__file__).resolve().parents[1]


class ReviewTransportTest(unittest.TestCase):
    """Plugin a2a 0.5.0 has no reviewer-side tool for a temporary mailbox: the flow says so, loudly."""

    def test_launch_prompt_names_only_tools_the_plugin_has(self):
        bridge = import_module('plugin.a2a.bridge')
        prompt = coordinator.launch_prompt('Review it.','a'*40,'box-1')
        for name in re.findall(r'\b(\w+) tool\b',prompt):
            self.assertIn(name,bridge.TOOL_SPECS,f'prompt names a tool the plugin lacks: {name}')
        self.assertNotRegex(prompt,r'\bbind\b')
        if not coordinator.REVIEWER_TRANSPORT:
            self.assertNotIn('bind',bridge.TOOL_SPECS)
            self.assertIn('cannot reach a temporary mailbox',prompt)

    def test_smoke_scripts_refuse_without_side_effects(self):
        self.assertFalse(coordinator.REVIEWER_TRANSPORT)
        with TemporaryDirectory() as directory:
            home = Path(directory)
            env = {**os.environ,'HOME':str(home),'PYTHONPATH':str(ROOT),'A2A_CONFIG_DIR':str(home/'cfg'),
                   'A2A_STATE_DIR':str(home/'st'),'TERM_PROGRAM':'iTerm.app'}
            for argv in ([sys.executable,'scripts/smoke_review_https.py','https://example.invalid'],
                         ['bash','scripts/smoke_review_iterm.sh']):
                result = subprocess.run(argv,cwd=ROOT,env=env,capture_output=True,text=True,timeout=30)
                self.assertNotEqual(result.returncode,0,argv)
                self.assertIn('review flow unsupported',result.stderr,argv)
                self.assertEqual(list(home.iterdir()),[],argv)
