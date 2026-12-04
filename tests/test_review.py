from contextlib import closing
from pathlib import Path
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
