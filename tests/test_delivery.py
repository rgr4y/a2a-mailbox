from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from a2a import delivery, registry
from a2a.identity import Identity, allow_peer, register


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'mail.sqlite'
        self.assertTrue(hasattr(delivery, 'Store'), 'delivery store is not implemented')
        self.store = delivery.Store(self.path, b'x' * 32)
        self.store.install()
        with registry.connect(self.path) as db:
            for caller in ['a', 'b', 'c']:
                register(db, Identity(caller, caller))
            allow_peer(db, 'a', 'b')
        db.close()
        self.box = self.call('a', 'open', key='create', body={'type':'temporary', 'participants':['b']})[1]['id']

    def call(self, caller, action, *, box=None, key=None, body=None, at=0, after=None, message=None):
        with closing(registry.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE' if key is not None else 'BEGIN')
            return self.store.run(db, caller, action, at, mailbox=box, key=key,
                                  body=body, after=after, message=message)

    def status(self, status, *args, **kwargs):
        with self.assertRaises(delivery.Error) as caught:
            self.call(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)

    def test_concurrent_retries_and_ordered_bidirectional_exchange(self):
        def retry(_):
            return self.call('a', 'send', box=self.box, key='one', body={'text':'hello'})
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(retry, range(24)))
        self.assertTrue(all(result == results[0] for result in results))
        first = self.call('b', 'read', box=self.box)[1]
        self.assertEqual([(m['sender'],m['text']) for m in first['items']], [('a','hello')])
        self.status(409, 'a', 'send', box=self.box, key='one', body={'text':'different'})
        self.call('b','send',box=self.box,key='one',body={'text':'reply'})
        rest = self.call('b','read',box=self.box,after=first['next_cursor'])[1]
        self.assertEqual([(m['sender'],m['text']) for m in rest['items']], [('b','reply')])
        self.assertEqual(self.call('b','read',box=self.box,after=rest['next_cursor'])[1],
                         {'items':[], 'next_cursor':rest['next_cursor']})
        self.status(400, 'a', 'read', box=self.box, after=first['next_cursor'])
        self.status(400, 'b', 'list', after=first['next_cursor'])
        other = self.call('a', 'open', key='create2', body={'type':'temporary', 'participants':['b']})[1]['id']
        self.status(400, 'b', 'read', box=other, after=first['next_cursor'])
        self.status(404, 'c', 'read', box=self.box, after=first['next_cursor'])
        self.status(404, 'c', 'send', box=self.box, key='one', body={'text':'hello'})

    def test_exact_expiry_receipt_and_retries_do_not_refresh(self):
        day = registry.DAY_MS
        self.call('b','read',box=self.box,at=day-1)
        accepted = self.call('a','send',box=self.box,key='one',body={'text':'hello'},at=day-1)
        message = accepted[1]['id']
        cutoff = 2*day-1
        self.assertEqual(self.call('a','send',box=self.box,key='one',body={'text':'hello'},at=cutoff-1),accepted)
        receipt = self.call('b','ack',box=self.box,key='ack',message=message,at=cutoff-2)
        self.assertEqual(self.call('b','ack',box=self.box,key='new',message=message,at=cutoff-1),receipt)
        self.assertNotEqual(self.call('a','ack',box=self.box,key='ack',message=message,at=cutoff-1),receipt)
        self.status(404,'a','ack',box=self.box,key='ack',message=message,at=cutoff)
        self.status(404,'a','send',box=self.box,key='one',body={'text':'hello'},at=cutoff)
        self.status(404,'a','send',box=self.box,key='late',body={'text':'late'},at=cutoff)
        self.assertEqual(self.call('b','list',at=cutoff)[1]['items'],[])
        self.assertEqual(self.store.prune(cutoff),1)
        self.status(404,'a','open',key='create',body={'type':'temporary','participants':['b']},at=cutoff)
        with registry.connect(self.path) as db:
            for table in ('messages','receipts','write_results','participants'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],0)
        db.close()

    def test_close_owner_only_and_immediately_inactive(self):
        self.status(403,'b','close',box=self.box,key='close')
        self.assertEqual(self.call('a','close',box=self.box,key='close')[0],200)
        self.status(404,'a','close',box=self.box,key='close')
        self.status(404,'b','read',box=self.box)
        sticky = self.call('a','open',key='sticky',body={'type':'sticky'})[1]['id']
        self.status(409,'a','close',box=sticky,key='close')


class ChannelDeliveryTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'mail.sqlite'
        self.store = delivery.Store(self.path, b'c' * 32)
        self.store.install()
        with closing(registry.connect(self.path)) as db, db:
            for caller in ['a', 'b', 'c']:
                register(db, Identity(caller, caller))
            self.box = registry.create_channel(db, 'a', 0, name='ops')
            registry.join_channel(db, 'b', 'ops', 0)

    call = DeliveryTest.call
    status = DeliveryTest.status

    def test_members_exchange_without_expiry_and_list_shows_channel(self):
        day = registry.DAY_MS
        sent = self.call('a', 'send', box=self.box.id, key='one', body={'text': 'hi'}, at=5 * day)[1]
        self.assertEqual([m['id'] for m in self.call('b', 'read', box=self.box.id, at=5 * day)[1]['items']], [sent['id']])
        self.status(404, 'c', 'read', box=self.box.id)
        self.status(404, 'c', 'send', box=self.box.id, key='x', body={'text': 'no'})
        with closing(registry.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT expires_at FROM mailboxes WHERE id=?', (self.box.id,)).fetchone(), (None,))
        items = self.call('b', 'list', at=6 * day)[1]['items']
        self.assertEqual(items, [{'id': self.box.id, 'type': 'channel', 'name': 'ops', 'owner': 'a',
                                  'members': ['a', 'b'], 'created_at': '1970-01-01T00:00:00.000Z'}])

    def test_mailbox_close_route_on_channel_is_owner_only_and_removes_members(self):
        self.status(403, 'b', 'close', box=self.box.id, key='close')
        self.assertEqual(self.call('a', 'close', box=self.box.id, key='close', at=3)[1], {'closed_at': delivery.timestamp(3)})
        with closing(registry.connect(self.path)) as db:
            self.assertEqual(registry.channel_members(db, self.box.id), [])
            self.assertIsNone(registry.resolve_channel(db, 'ops'))

    def test_prune_marks_empty_channels_and_keeps_history(self):
        day = registry.DAY_MS
        self.call('b', 'send', box=self.box.id, key='m', body={'text': 'kept'})
        with closing(registry.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            registry.leave_channel(db, 'a', 'ops', 10)
            registry.leave_channel(db, 'b', 'ops', 10)
        self.assertEqual(self.store.prune(10 + day - 1), 0)
        self.assertEqual(self.store.prune(10 + day), 1)
        with closing(registry.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT pruned_at FROM mailboxes WHERE id=?', (self.box.id,)).fetchone(), (10 + day,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages WHERE mailbox=?', (self.box.id,)).fetchone(), (1,))
        self.assertEqual(self.store.prune(10 + 3 * day), 0)
