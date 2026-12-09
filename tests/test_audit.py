from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock
from wsgiref.simple_server import make_server, WSGIRequestHandler

from a2a import audit, delivery, http, identity, registry

DAY = 86_400_000
NOW = 10 * DAY


class Quiet(WSGIRequestHandler):
    def log_message(self, *_):
        pass


def rows(path):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute('SELECT * FROM requests ORDER BY seq')]


def stored(path, **fields):
    base = dict(at=NOW, action='list', status=200, duration_ms=1, req_bytes=0, resp_bytes=0)
    store = audit.AuditStore(path)
    store.record({**base, **fields})


class AuditHttpTest(unittest.TestCase):
    level = 'full'

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.path = self.dir / 'audit.sqlite'
        self.store = delivery.Store(self.dir / 'mail.sqlite', b'Z' * 32)
        self.store.install()
        self.audit_store = audit.AuditStore(self.path, level=self.level)
        self.audit_store.install()
        self.events = []
        app = http.application(self.store, clock=lambda: NOW, audit=self.events.append, audit_store=self.audit_store)
        self.server = make_server('127.0.0.1', 0, app, handler_class=Quiet)
        with closing(registry.connect(self.store.path)) as db, db:
            for who in ('a', 'b'):
                identity.register(db, identity.Identity(who, who))
            identity.allow_peer(db, 'a', 'b')
            self.token = {who: identity.issue(db, who) for who in ('a', 'b')}
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop)

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, method, path, caller='a', *, key=None, body=None, headers=None, raw=None):
        sent = dict(headers or {})
        if caller is not None:
            sent['Authorization'] = 'Bearer ' + self.token[caller]
        if key is not None:
            sent['Idempotency-Key'] = key
        data = raw
        if body is not None:
            sent['Content-Type'] = 'application/json'
            data = json.dumps(body).encode()
        with closing(HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)) as client:
            client.request(method, '/v1' + path, data, sent)
            out = client.getresponse()
            return out.status, json.loads(out.read())

    def open_box(self):
        status, box = self.request('POST', '/mailboxes', key='open1', body={'type': 'temporary', 'participants': ['b']})
        self.assertEqual(status, 201)
        return box['id']

    def test_one_row_per_request_with_accurate_detail(self):
        self.assertEqual(self.request('GET', '/mailboxes', None)[0], 401)
        self.assertEqual(self.request('GET', '/mailboxes/nope/messages')[0], 404)
        self.assertEqual(self.request('GET', '/nowhere')[0], 404)
        box = self.open_box()
        conflict = self.request('POST', '/mailboxes', key='open1', body={'type': 'sticky'})
        self.assertEqual(conflict, (409, {'code': 'idempotency_conflict'}))
        self.assertEqual(self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'bogus': 1})[0], 400)
        with mock.patch.object(self.store, 'run', side_effect=RuntimeError('client secret')):
            with self.assertLogs('a2a.audit', 'ERROR') as logs:
                self.assertEqual(self.request('GET', '/mailboxes'), (500, {'code': 'internal_error'}))
        busy = sqlite3.OperationalError('locked')
        busy.sqlite_errorcode, busy.sqlite_errorname = sqlite3.SQLITE_BUSY, 'SQLITE_BUSY'
        with mock.patch.object(self.store, 'run', side_effect=busy):
            self.assertEqual(self.request('GET', '/mailboxes'), (503, {'code': 'unavailable'}))
        got = [(r['action'], r['status'], r['detail']) for r in rows(self.path)]
        self.assertEqual(len(got), 8)
        self.assertEqual(got[0], ('list', 401, 'unauthenticated'))
        self.assertEqual(got[1], ('read', 404, 'not_found'))
        self.assertEqual(got[2], ('unknown', 404, 'route'))
        self.assertEqual(got[3], ('open', 201, None))
        self.assertEqual(got[4], ('open', 409, 'idempotency_conflict'))
        self.assertEqual(got[5][:2], ('send', 400))
        self.assertTrue(got[5][2].startswith('Send/'))
        self.assertEqual(got[6], ('list', 500, 'RuntimeError'))
        self.assertEqual(got[7], ('list', 503, 'SQLITE_BUSY'))
        self.assertNotIn('client secret', '\n'.join(logs.output))
        self.assertIn('RuntimeError', '\n'.join(logs.output))

    def test_row_fields(self):
        box = self.open_box()
        self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'text': 'hi'}, headers={'User-Agent': 'u' * 300})
        self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'text': 'hi'})
        self.request('GET', f'/mailboxes/{box}/messages', 'b')
        opened, sent, replayed, read = rows(self.path)
        self.assertEqual(opened['participants'], '["b"]')
        self.assertEqual(opened['result_id'], box)
        self.assertEqual(opened['idempotency_key'], 'open1')
        self.assertEqual(opened['credential'], identity.digest(self.token['a']).hex())
        self.assertEqual(sent['user_agent'], 'u' * 200)
        self.assertEqual((sent['replayed'], replayed['replayed']), (0, 1))
        self.assertEqual(sent['result_id'], replayed['result_id'])
        self.assertEqual((read['items'], read['actor']), (1, 'b'))
        self.assertGreater(sent['resp_bytes'], 0)
        self.assertGreater(sent['req_bytes'], 0)

    def test_revoked_credential_is_still_attributed(self):
        with closing(registry.connect(self.store.path)) as db, db:
            identity.revoke(db, self.token['a'])
        self.assertEqual(self.request('GET', '/mailboxes')[0], 401)
        self.assertEqual(rows(self.path)[0]['credential'], identity.digest(self.token['a']).hex())

    def test_body_stored_only_for_validated_send_at_full(self):
        box = self.open_box()
        self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'text': 'hello'})
        self.request('POST', f'/mailboxes/{box}/messages', key='k2', body={'bogus': 'nope'})
        _, sent, invalid = rows(self.path)
        self.assertEqual(json.loads(sent['body']), {'text': 'hello'})
        self.assertIsNone(invalid['body'])

    def test_no_secrets_in_rows_or_logs(self):
        box = self.open_box()
        self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'text': 'hello'})
        with self.assertLogs('a2a', 'DEBUG') as logs:
            http.LOG.info('sentinel')
            _, page = self.request('GET', f'/mailboxes/{box}/messages', 'b',
                                   headers={'Cookie': 'session=cookiesecret'})
            cursor = page['next_cursor']
            self.assertEqual(self.request('GET', f'/mailboxes/{box}/messages?after={cursor}', 'b')[0], 200)
            self.assertEqual(self.request('GET', f'/mailboxes/{box}/messages?after={cursor}x', 'b')[0], 400)
        mine = rows(self.path)
        self.assertEqual([r['cursor_seq'] for r in mine[-3:]], [None, 1, None])
        dump = json.dumps(mine) + '\n'.join(logs.output) + json.dumps(self.events)
        for secret in (*self.token.values(), 'Bearer', 'Authorization', 'Cookie', 'cookiesecret', cursor,
                       cursor.partition('_')[2], 'cursor.key'):
            self.assertNotIn(secret, dump)

    def test_enroll_row_has_no_secrets(self):
        with closing(registry.connect(self.store.path)) as db, db:
            identity.register(db, identity.Identity('d', 'd'))
            code = identity.create_invite(db, 'd', NOW + DAY)
        with self.assertLogs('a2a', 'DEBUG') as logs:
            http.LOG.info('sentinel')
            status, out = self.request('POST', '/enroll', None, body={'code': code})
            self.assertEqual(status, 200)
            self.assertEqual(self.request('POST', '/enroll', None, body={'code': code}), (404, {'code': 'not_found'}))
        ok, again = rows(self.path)
        self.assertEqual((ok['actor'], ok['action'], ok['target'], ok['status'], ok['credential']),
                         (None, 'enroll', 'd', 200, None))
        self.assertEqual((ok['result_id'], ok['idempotency_key'], ok['body'], ok['detail']), (None, None, None, None))
        self.assertEqual((again['target'], again['status'], again['detail']), (None, 404, 'not_found'))
        dump = json.dumps(rows(self.path)) + '\n'.join(logs.output) + json.dumps(self.events)
        for secret in (code, out['token']):
            self.assertNotIn(secret, dump)

    def test_audit_failure_does_not_change_response(self):
        box = self.open_box()
        want = self.request('GET', '/mailboxes')
        self.assertEqual(want[0], 200)
        if os.geteuid() == 0:
            self.skipTest('root ignores file permissions')
        self.path.chmod(0o400)
        self.addCleanup(self.path.chmod, 0o600)
        with self.assertLogs('a2a.audit', 'ERROR') as logs:
            self.assertEqual(self.request('GET', '/mailboxes'), want)
        self.assertEqual(logs.output, ['ERROR:a2a.audit:audit write failed: OperationalError'])
        self.assertEqual(len(rows(self.path)), 2)
        self.assertTrue(box)


class StandardLevelTest(AuditHttpTest):
    level = 'standard'

    def test_body_omitted_at_standard(self):
        box = self.open_box()
        self.request('POST', f'/mailboxes/{box}/messages', key='k1', body={'text': 'hello'})
        self.assertEqual([r['body'] for r in rows(self.path)], [None, None])

    # Inherited tests that assert full-level behavior do not apply here.
    test_body_stored_only_for_validated_send_at_full = None


class CleanupTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'audit.sqlite'

    def store(self, **limits):
        store = audit.AuditStore(self.path, **limits)
        store.install()
        return store

    def test_install_enables_incremental_vacuum(self):
        self.store()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA auto_vacuum').fetchone(), (2,))

    def test_age(self):
        store = self.store(max_days=7)
        for at in (NOW - 8 * DAY, NOW - 6 * DAY, NOW):
            stored(self.path, at=at)
        store.cleanup(NOW)
        self.assertEqual([r['at'] for r in rows(self.path)], [NOW - 6 * DAY, NOW])

    def test_count_keeps_newest(self):
        store = self.store(max_rows=3)
        for n in range(10):
            stored(self.path, target=str(n))
        store.cleanup(NOW)
        self.assertEqual([r['target'] for r in rows(self.path)], ['7', '8', '9'])

    def test_bytes_cap_shrinks_file(self):
        store = self.store(max_bytes=200_000)
        for n in range(300):
            stored(self.path, target=str(n), body='x' * 2000)
        before = self.path.stat().st_size
        self.assertGreater(before, 200_000)
        store.cleanup(NOW)
        after = self.path.stat().st_size
        self.assertLess(after, 0.8 * 200_000 + 8192)
        self.assertLess(after, before)
        kept = rows(self.path)
        self.assertTrue(kept)
        self.assertEqual(kept[-1]['target'], '299')

    def test_write_failure_is_logged_not_raised(self):
        store = audit.AuditStore(self.path.parent / 'missing' / 'audit.sqlite')
        with self.assertLogs('a2a.audit', 'ERROR') as logs:
            store.record({'at': 1, 'action': 'list', 'status': 200, 'duration_ms': 0, 'req_bytes': 0, 'resp_bytes': 0})
        self.assertEqual(logs.output, ['ERROR:a2a.audit:audit write failed: OperationalError'])


if __name__ == '__main__':
    unittest.main()
