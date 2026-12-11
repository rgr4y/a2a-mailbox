from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
import unittest

from a2a import audit as audit_module, delivery, identity, registry
from a2a.console import queries
from a2a.console.db import ConsoleBusyError, open_audit_readonly, open_readonly
from a2a.console.queries import Settings

NOW = 1_800_000_000_000
MIN = 60_000
HOUR = 60 * MIN
DAY = registry.DAY_MS
SETTINGS = Settings()


class Mail:
    """Builds a mail.sqlite through the real delivery.Store."""

    def __init__(self, directory):
        self.root = Path(directory)
        self.path = self.root / 'mail.sqlite'
        self.store = delivery.Store(self.path, b'k' * 32)
        self.store.install()
        self.tokens = {}
        self.keys = 0

    def db(self):
        return registry.connect(self.path)

    def setup(self, sessions, grants, credentials):
        with closing(self.db()) as db, db:
            for agent, session in sessions:
                identity.register(db, identity.Identity(agent, session))
            for owner, peer in grants:
                identity.allow_peer(db, owner, peer)
            for session in credentials:
                self.tokens.setdefault(session, []).append(identity.issue(db, session))

    def revoke(self, session, index):
        with closing(self.db()) as db, db:
            identity.revoke(db, self.tokens[session][index])

    def call(self, caller, action, at, **kwargs):
        self.keys += 1
        key = kwargs.pop('key', f'k{self.keys}') if action in ('open', 'send', 'ack', 'close') else None
        with closing(self.db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self.store.run(db, caller, action, at, key=key, **kwargs)[1]

    def open(self, owner, peers, at):
        body = {'type': 'temporary', 'participants': peers} if peers is not None else {'type': 'sticky'}
        return self.call(owner, 'open', at, body=body)['id']

    def send(self, caller, box, at, text, data=None):
        body = {'text': text, **({'data': data} if data else {})}
        return self.call(caller, 'send', at, mailbox=box, body=body)['id']

    def ack(self, caller, box, message, at):
        self.call(caller, 'ack', at, mailbox=box, message=message)

    def sql(self, statement, *params):
        with closing(self.db()) as db, db:
            db.execute(statement, params)


class ConsoleFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.mail = Mail(directory.name)
        m = self.mail
        m.setup([('claude', 'a'), ('codex', 'b'), ('idle', 'c'), ('spare', 'd')],
                [('a', 'b'), ('a', 'c'), ('a', 'd'), ('b', 'a')], ['a', 'b', 'b'])
        m.revoke('b', 1)
        self.t1 = m.open('a', ['b'], NOW - 2 * HOUR)
        self.hello = m.send('a', self.t1, NOW - 30 * MIN, 'hello')
        m.ack('b', self.t1, self.hello, NOW - 25 * MIN)
        self.reply = m.send('b', self.t1, NOW - 20 * MIN, 'h\u00e9llo \u00fcn\u00ef \u2603 <world>',
                            {'type': 'note', 'payload': {'n': 1}})
        self.t2 = m.open('a', ['c'], NOW - 3 * HOUR)
        self.t4 = m.open('a', ['d'], NOW - 4 * HOUR)
        m.call('a', 'close', NOW - MIN, mailbox=self.t4)
        self.t5 = m.open('a', ['b', 'c'], NOW - 2 * HOUR)
        self.fan = m.send('a', self.t5, NOW - 10 * MIN, 'fanout')
        m.ack('b', self.t5, self.fan, NOW - 9 * MIN)
        m.ack('c', self.t5, self.fan, NOW - 9 * MIN)
        self.sticky = m.open('b', None, NOW - 5 * HOUR)
        m.send('b', self.sticky, NOW - 4 * HOUR, 'sticky one')
        # expiry boundaries (warning window is one hour)
        self.edge = {}
        for name, offset in (('expired', 0), ('expiring_last_ms', HOUR - 1), ('active_first_ms', HOUR),
                             ('expiring_next_ms', 1)):
            box = self.edge[name] = m.open('a', ['b'], NOW - 5 * MIN)
            m.sql('UPDATE mailboxes SET expires_at=? WHERE id=?', NOW + offset, box)

    def read(self):
        return open_readonly(self.mail.path)


class DerivedFiguresTest(ConsoleFixture):
    def test_states_at_their_boundaries(self):
        with self.read() as db:
            states = {b['id']: b['state'] for b in queries.list_mailboxes(db, NOW, SETTINGS)['items']}
        self.assertEqual(states[self.edge['expired']], 'expired')
        self.assertEqual(states[self.edge['expiring_next_ms']], 'expiring')
        self.assertEqual(states[self.edge['expiring_last_ms']], 'expiring')
        self.assertEqual(states[self.edge['active_first_ms']], 'active')
        self.assertEqual(states[self.t4], 'closed')
        self.assertEqual(states[self.sticky], 'active')
        self.assertEqual(states[self.t1], 'active')

    def test_state_filter_and_pagination(self):
        with self.read() as db:
            closed = queries.list_mailboxes(db, NOW, SETTINGS, states=['closed'])['items']
            first = queries.list_mailboxes(db, NOW, SETTINGS, limit=4)
            second = queries.list_mailboxes(db, NOW, SETTINGS, after=first['next_cursor'], limit=100)
        self.assertEqual([b['id'] for b in closed], [self.t4])
        ids = [b['id'] for b in first['items'] + second['items']]
        self.assertEqual(len(ids), 9)
        self.assertEqual(len(set(ids)), 9)
        self.assertIsNone(second['next_cursor'])

    def test_thread_tail_pages_backward_in_seq_order(self):
        with self.read() as db:
            forward = queries.list_messages(db, NOW, SETTINGS, self.t1)['items']
            newest = queries.list_messages(db, NOW, SETTINGS, self.t1, tail=True, limit=1)
            older = queries.list_messages(db, NOW, SETTINGS, self.t1, before=newest['older_cursor'], limit=1)
            whole = queries.list_messages(db, NOW, SETTINGS, self.t1, tail=True)
        self.assertEqual(len(forward), 2)
        self.assertEqual([m['seq'] for m in newest['items']], [forward[1]['seq']])
        self.assertEqual([m['seq'] for m in older['items']], [forward[0]['seq']])
        self.assertIsNone(older['older_cursor'])
        self.assertEqual([m['seq'] for m in whole['items']], [m['seq'] for m in forward])
        self.assertIsNone(whole['older_cursor'])
        self.assertIsNone(whole['next_cursor'])

    def test_unacked_participants_and_message_delivery(self):
        with self.read() as db:
            t1 = queries.get_mailbox(db, NOW, SETTINGS, self.t1)
            t5 = queries.get_mailbox(db, NOW, SETTINGS, self.t5)
            thread = queries.list_messages(db, NOW, SETTINGS, self.t1)
        self.assertEqual((t1['unacked'], t1['overdue'], t1['oldest_unacked_at']), (1, 1, NOW - 20 * MIN))
        self.assertEqual(t1['messages'], 2)
        self.assertEqual(t1['last_activity_at'], NOW - 20 * MIN)
        self.assertEqual(t5['unacked'], 0)
        self.assertEqual([(p['session'], p['role']) for p in t1['participants']], [('a', 'owner'), ('b', 'participant')])
        self.assertEqual([(p['session'], p['active_credentials'], p['revoked_credentials']) for p in t1['participants']],
                         [('a', 1, 0), ('b', 1, 1)])
        hello, reply = thread['items']
        self.assertEqual(hello['receipts'], [{'session': 'b', 'received_at': NOW - 25 * MIN}])
        self.assertEqual(reply['receipts'], [{'session': 'a', 'received_at': None}])
        self.assertEqual(reply['data'], {'type': 'note', 'payload': {'n': 1}})
        self.assertEqual(hello['idempotency_key'], 'k2')
        self.assertEqual(len(hello['request_hash']), 64)

    def test_unacked_overdue_boundary(self):
        with self.read() as db:
            exactly = queries.get_mailbox(db, NOW - 20 * MIN + 10 * MIN, SETTINGS, self.t1)
            past = queries.get_mailbox(db, NOW - 20 * MIN + 10 * MIN + 1, SETTINGS, self.t1)
        self.assertEqual((exactly['unacked'], exactly['overdue']), (1, 0))
        self.assertEqual(past['overdue'], 1)

    def test_overview_alerts_and_counts(self):
        with self.read() as db:
            overview = queries.get_overview(db, NOW, SETTINGS)
        live = {b['id'] for b in overview['mailboxes']}
        self.assertEqual(live, {self.t1, self.t2, self.t5, self.sticky, self.edge['expiring_last_ms'],
                                self.edge['active_first_ms'], self.edge['expiring_next_ms']})
        self.assertEqual(overview['live_count'], 7)
        self.assertEqual(overview['unacked_total'], 1)
        activity = [b['last_activity_at'] for b in overview['mailboxes']]
        self.assertEqual(activity, sorted(activity, reverse=True))
        kinds = sorted((a['kind'], a['mailbox'], a.get('session')) for a in overview['alerts'])
        self.assertEqual(kinds, sorted([
            ('unacked', self.t1, None), ('expiring', self.edge['expiring_last_ms'], None),
            ('expiring', self.edge['expiring_next_ms'], None), ('no_active_credential', self.t2, 'c'),
            ('no_active_credential', self.t5, 'c'), ('empty', self.t2, None)]))
        self.assertFalse(overview['audit_available'])

    def test_empty_alert_boundary(self):
        with self.read() as db:
            at = queries.get_overview(db, NOW - 3 * HOUR + HOUR, SETTINGS)
            after = queries.get_overview(db, NOW - 3 * HOUR + HOUR + 1, SETTINGS)
        self.assertNotIn(('empty', self.t2), [(a['kind'], a['mailbox']) for a in at['alerts']])
        self.assertIn(('empty', self.t2), [(a['kind'], a['mailbox']) for a in after['alerts']])

    def test_sessions(self):
        with self.read() as db:
            result = queries.list_sessions(db, NOW, SETTINGS)
            first_page = queries.list_sessions(db, NOW, SETTINGS, limit=1)
        items = {s['id']: s for s in result['items']}
        # Dead (no unrevoked credential) counts every session, not just the page shown.
        self.assertEqual(result['dead'], {'count': 2, 'ids': ['c', 'd']})
        self.assertEqual(first_page['dead'], result['dead'])
        self.assertFalse(items['c']['pending_invite'])
        # An unused, unexpired invite keeps a session out of the dead list; an expired one does not.
        with closing(self.mail.db()) as w, w:
            identity.create_invite(w, 'c', NOW + 1)
            identity.create_invite(w, 'd', NOW)
        with self.read() as db:
            again = queries.list_sessions(db, NOW, SETTINGS)
        self.assertEqual(again['dead'], {'count': 1, 'ids': ['d']})
        self.assertEqual({s['id']: s['pending_invite'] for s in again['items']}['c'], True)
        a, b, c = items['a'], items['b'], items['c']
        self.assertEqual((a['active_credentials'], a['revoked_credentials']), (1, 0))
        self.assertEqual((b['active_credentials'], b['revoked_credentials']), (1, 1))
        self.assertEqual(c['active_credentials'], 0)
        self.assertEqual(a['messages_sent'], 2)
        self.assertEqual(a['last_activity_at'], NOW - 10 * MIN)
        self.assertEqual(b['last_activity_at'], NOW - 9 * MIN)  # newest of sends and receipts
        self.assertEqual(c['last_activity_at'], NOW - 9 * MIN)
        self.assertIsNone(items['d']['last_activity_at'])
        self.assertEqual(c['last_seen_at'], c['last_activity_at'])  # without audit, mail activity only
        self.assertEqual(b['sticky_mailbox'], self.sticky)
        self.assertEqual(sorted(a['grants_out']), ['b', 'c', 'd'])
        self.assertEqual(b['grants_in'], ['a'])
        self.assertEqual(a['live_mailboxes'], 6)
        self.assertEqual(b['live_mailboxes'], 6)  # t1, t5, sticky, and the three live edge boxes
        self.assertIsNone(a['requests'])

    def test_grant_use_requires_a_live_temporary_mailbox(self):
        with self.read() as db:
            grants = {(g['owner'], g['peer']): g['used'] for g in queries.get_grants(db, NOW)['grants']}
        self.assertEqual(grants, {('a', 'b'): True, ('a', 'c'): True, ('a', 'd'): False, ('b', 'a'): False})

    def test_system(self):
        with self.read() as db:
            before = queries.get_system(db, now=NOW)
        self.assertFalse(before['cursor_key_present'])
        (self.mail.root / 'cursor.key').write_bytes(b'x' * 32)
        with self.read() as db:
            system = queries.get_system(db, now=NOW)
        self.assertTrue(system['cursor_key_present'])
        self.assertEqual(system['journal_mode'], 'delete')
        self.assertEqual(system['rows']['messages'], 4)
        self.assertEqual(system['rows']['receipts'], 3)
        self.assertEqual(system['rows']['logical_sessions'], 4)
        self.assertEqual((system['oldest_message_at'], system['newest_message_at']), (NOW - 4 * HOUR, NOW - 10 * MIN))
        self.assertEqual(system['size_bytes'], system['page_size'] * system['page_count'])
        self.assertEqual(system['prune']['awaiting_prune'], 2)  # closed t4 + expired edge box
        self.assertEqual(system['prune']['next_expiry_at'], NOW + 1)
        self.assertIsNone(system['audit'])


class ChannelTest(unittest.TestCase):
    """Channels: name, nullable owner, one entry per member, closed and pruned states, history kept."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        m = self.mail = Mail(directory.name)
        m.setup([('claude', 'a'), ('claude', 'b'), ('claude', 'c')], [], ['a', 'b', 'c'])
        with closing(m.db()) as db, db:
            self.live = registry.create_channel(db, 'a', NOW - 3 * HOUR, name='proj-otter').id
            registry.join_channel(db, 'b', 'proj-otter', NOW - 3 * HOUR)
            self.ownerless = registry.create_channel(db, 'a', NOW - 3 * HOUR, name='proj-heron').id
            registry.join_channel(db, 'c', 'proj-heron', NOW - 3 * HOUR)
            registry.leave_channel(db, 'a', 'proj-heron', NOW - 2 * HOUR)
            self.closed = registry.create_channel(db, 'b', NOW - 3 * HOUR, name='proj-lynx').id
            registry.close_channel(db, 'b', 'proj-lynx', NOW - 2 * HOUR)
            self.pruned = registry.create_channel(db, 'c', NOW - 3 * DAY, name='proj-moth').id
        self.hello = m.send('a', self.live, NOW - 30 * MIN, 'hello')
        m.send('c', self.pruned, NOW - 3 * DAY + MIN, 'old news')
        with closing(m.db()) as db, db:
            registry.leave_channel(db, 'c', 'proj-moth', NOW - 2 * DAY)
            self.assertEqual(registry.prune_channels(db, NOW - HOUR), 1)

    def read(self):
        return open_readonly(self.mail.path)

    def test_channel_rows(self):
        with self.read() as db:
            boxes = {b['id']: b for b in queries.list_mailboxes(db, NOW, SETTINGS)['items']}
        live, ownerless, closed, pruned = (boxes[i] for i in (self.live, self.ownerless, self.closed, self.pruned))
        self.assertEqual({b['type'] for b in boxes.values()}, {'channel'})
        self.assertEqual([(b['name'], b['state']) for b in (live, ownerless, closed, pruned)],
                         [('proj-otter', 'active'), ('proj-heron', 'active'), ('proj-lynx', 'closed'),
                          ('proj-moth', 'pruned')])
        self.assertEqual((live['owner'], ownerless['owner']), ('a', None))
        self.assertEqual(pruned['pruned_at'], NOW - HOUR)
        # One entry per member; the owner is marked, not listed twice.
        self.assertEqual([(p['session'], p['role']) for p in live['participants']], [('a', 'owner'), ('b', 'member')])
        self.assertEqual([(p['session'], p['role']) for p in ownerless['participants']], [('c', 'member')])
        self.assertEqual((closed['participants'], pruned['participants']), ([], []))
        self.assertEqual(live['unacked'], 1)
        with self.read() as db:
            pruned_only = queries.list_mailboxes(db, NOW, SETTINGS, states=['pruned'])['items']
        self.assertEqual([b['id'] for b in pruned_only], [self.pruned])

    def test_receipts_list_each_member_once(self):
        with self.read() as db:
            (hello,) = queries.list_messages(db, NOW, SETTINGS, self.live)['items']
        self.assertEqual(hello['receipts'], [{'session': 'b', 'received_at': None}])

    def test_pruned_history_stays_browsable(self):
        with self.read() as db:
            box = queries.get_mailbox(db, NOW, SETTINGS, self.pruned)
            thread = queries.list_messages(db, NOW, SETTINGS, self.pruned, tail=True)
        self.assertEqual((box['name'], box['state']), ('proj-moth', 'pruned'))
        self.assertEqual([m['text'] for m in thread['items']], ['old news'])

    def test_pruned_and_closed_channels_are_not_live(self):
        with self.read() as db:
            overview = queries.get_overview(db, NOW, SETTINGS)
            sessions = {s['id']: s for s in queries.list_sessions(db, NOW, SETTINGS)['items']}
        self.assertEqual({b['id'] for b in overview['mailboxes']}, {self.live, self.ownerless})
        self.assertEqual(overview['live_count'], 2)
        self.assertEqual({k: s['live_mailboxes'] for k, s in sessions.items()}, {'a': 1, 'b': 1, 'c': 1})


class WindowTest(ConsoleFixture):
    def test_unacked_looks_only_at_the_newest_messages_of_a_mailbox(self):
        self.mail.send('a', self.t1, NOW - 5 * MIN, 'newer')  # b has not acked; the two older ones drop out of a 1-wide window
        with self.read() as db:
            full = queries.get_mailbox(db, NOW, SETTINGS, self.t1)
            narrow = queries.get_mailbox(db, NOW, Settings(unacked_window=1), self.t1)
        self.assertEqual((full['unacked'], full['unacked_capped']), (2, False))
        self.assertEqual((narrow['unacked'], narrow['unacked_capped']), (1, True))

    def test_activity_and_sessions_read_only_the_newest_rows(self):
        with self.read() as db:
            activity = queries.list_activity(db, Settings(activity_window=1), limit=50)
            sessions = queries.list_sessions(db, NOW, Settings(activity_window=1))
        counts = {k: len([e for e in activity['items'] if e['kind'] == k]) for k in queries.KINDS}
        self.assertEqual(counts, {'opened': 1, 'sent': 1, 'received': 1, 'closed': 0})  # closed t4 is outside the window
        self.assertEqual(sum(s['messages_sent'] for s in sessions['items']), 1)
        self.assertEqual(sessions['window'], 1)


class ActivityTest(ConsoleFixture):
    def all_events(self, **filters):
        with self.read() as db:
            return queries.list_activity(db, SETTINGS, limit=500, **filters)['items']

    def test_same_millisecond_receipts_across_a_page_boundary(self):
        everything = self.all_events()
        same = [e for e in everything if e['kind'] == 'received' and e['ts'] == NOW - 9 * MIN]
        self.assertEqual(len(same), 2)
        index = everything.index(same[0])
        self.assertEqual(everything[index + 1], same[1])
        for size in (1, 2, 3, 5):
            seen, after = [], None
            with self.read() as db:
                while True:
                    result = queries.list_activity(db, SETTINGS, after=after, limit=size)
                    seen += result['items']
                    after = result['next_cursor']
                    if after is None:
                        break
            self.assertEqual(seen, everything, f'page size {size}')
        self.assertEqual(len({(e['kind'], e['key']) for e in everything}), len(everything))

    def test_order_and_filters(self):
        everything = self.all_events()
        order = [(e['ts'], e['rank'], e['key']) for e in everything]
        self.assertEqual(order, sorted(order, reverse=True))
        self.assertEqual(everything[0]['ts'], NOW - MIN)
        self.assertEqual(everything[0]['kind'], 'closed')
        self.assertEqual({e['kind'] for e in everything}, set(queries.KINDS))
        self.assertEqual({e['mailbox'] for e in self.all_events(mailbox=self.t1)}, {self.t1})
        self.assertEqual({e['kind'] for e in self.all_events(kinds=['sent'])}, {'sent'})
        self.assertEqual({e['session'] for e in self.all_events(session='c')}, {'c'})
        window = self.all_events(since=NOW - 30 * MIN, until=NOW - 20 * MIN)
        self.assertEqual([e['ts'] for e in window], [NOW - 25 * MIN, NOW - 30 * MIN])

    def test_invalid_cursor(self):
        with self.read() as db:
            for token in ('!!!', queries.encode_cursor(ts='x', rank=0, key='k'), queries.encode_cursor(ts=1)):
                with self.assertRaises(queries.InvalidCursor):
                    queries.list_activity(db, SETTINGS, after=token)


class SearchTest(ConsoleFixture):
    def test_non_ascii_substring_matches_decoded_text_not_raw_body(self):
        with self.read() as db:
            hit = queries.search_messages(db, SETTINGS, '\u00fcn\u00ef \u2603')
            raw = queries.search_messages(db, SETTINGS, '\\u00fc')
            none = queries.search_messages(db, SETTINGS, 'absent')
            typed = queries.search_messages(db, SETTINGS, 'o', data_type='note')
            mine = queries.search_messages(db, SETTINGS, 'o', sender='a', mailbox=self.t5)
        self.assertEqual([m['id'] for m in hit['items']], [self.reply])
        self.assertEqual(hit['items'][0]['data_type'], 'note')
        self.assertEqual(raw['items'], [])
        self.assertEqual(none['items'], [])
        self.assertEqual([m['id'] for m in typed['items']], [self.reply])
        self.assertEqual([m['id'] for m in mine['items']], [self.fan])
        self.assertEqual((hit['scanned'], hit['window']), (4, 5000))

    def test_window_bounds_the_scan(self):
        with self.read() as db:
            newest_two = queries.search_messages(db, Settings(search_window=2), 'llo')
            all_four = queries.search_messages(db, Settings(search_window=4), 'llo')
        self.assertEqual(newest_two['scanned'], 2)
        self.assertEqual([m['text'] for m in newest_two['items']], [])  # hello is outside the newest two
        self.assertEqual(len(all_four['items']), 2)
        self.assertEqual(all_four['items'][0]['seq'] > all_four['items'][1]['seq'], True)

    def test_first_page_of_matches(self):
        with self.read() as db:
            result = queries.search_messages(db, SETTINGS, '', limit=3)
        self.assertEqual(len(result['items']), 3)


class AuditTest(ConsoleFixture):
    def make_audit(self, rows):
        path = self.mail.root / 'audit.sqlite'
        audit_module.AuditStore(path, level='full').install()
        with closing(sqlite3.connect(path)) as db, db:
            for at, actor, credential, action, status in rows:
                db.execute('INSERT INTO requests (at, actor, credential, action, status, duration_ms, req_bytes, resp_bytes)'
                           ' VALUES (?,?,?,?,?,1,1,1)', (at, actor, credential, action, status))
        return path

    def test_missing_audit_database_is_none_and_everything_else_works(self):
        with open_audit_readonly(self.mail.root / 'audit.sqlite') as audit, self.read() as db:
            self.assertIsNone(audit)
            self.assertFalse(queries.list_requests(audit, NOW)['available'])
            self.assertFalse(queries.get_overview(db, NOW, SETTINGS, audit)['audit_available'])
            self.assertIsNone(queries.get_system(db, audit, now=NOW)['audit'])
            self.assertIsNone(queries.list_sessions(db, NOW, SETTINGS, audit)['items'][0]['requests'])

    def test_audit_alerts_rates_and_requests(self):
        revoked = identity.digest(self.mail.tokens['b'][1]).hex()
        active = identity.digest(self.mail.tokens['a'][0]).hex()
        rows = [(NOW - 10 * MIN + i, None, None, 'unknown', 401) for i in range(5)]
        rows += [(NOW - 5 * MIN, 'b', revoked, 'read', 200), (NOW - 20 * MIN, 'b', revoked, 'read', 200)]
        rows += [(NOW - 4 * MIN + i, 'a', active, 'send', 503) for i in range(3)]
        rows += [(NOW - 3 * MIN, 'a', active, 'list', 500), (NOW - 30 * MIN, 'a', active, 'list', 401),
                 (NOW - 30 * SECOND, 'a', active, 'list', 200)]
        path = self.make_audit(rows)
        with open_audit_readonly(path) as audit, self.read() as db:
            overview = queries.get_overview(db, NOW, SETTINGS, audit)
            requests = queries.list_requests(audit, NOW, limit=4)
            only_5xx = queries.list_requests(audit, NOW, status_class=5)
            by_credential = queries.list_requests(audit, NOW, credential=revoked[:8])
            sessions = {s['id']: s for s in queries.list_sessions(db, NOW, SETTINGS, audit)['items']}
            system = queries.get_system(db, audit, now=NOW)
            with self.assertRaises(ValueError):
                queries.list_requests(audit, NOW, credential="x' OR 1=1 --")
        alerts = {(a['kind'], a.get('credential'), a['count'] if 'count' in a else None) for a in overview['alerts']
                  if a['kind'] in ('auth_failures', 'server_errors', 'unavailable_burst', 'revoked_credential_presented')}
        self.assertEqual(alerts, {('auth_failures', None, 5), ('server_errors', None, 4),
                                  ('unavailable_burst', None, 3), ('revoked_credential_presented', revoked[:8], None)})
        self.assertEqual(overview['requests_per_minute'], 1)
        self.assertAlmostEqual(overview['error_rate'], 9 / 11)  # 15 min window: 11 rows, 5 + 3 + 1 of them errors
        self.assertEqual(len(requests['items']), 4)
        self.assertIsNotNone(requests['next_cursor'])
        self.assertTrue(all(r['status'] >= 500 for r in only_5xx['items']))
        self.assertEqual(len(only_5xx['items']), 4)
        self.assertEqual(len(by_credential['items']), 2)
        self.assertNotIn('body', requests['items'][0])
        self.assertEqual(sum(b['total'] for b in requests['buckets']), len(rows))
        self.assertEqual(len(requests['buckets']), 60)  # dense: one bar per minute, empty minutes included
        self.assertEqual(sessions['b']['requests'], {'requests': 2, 'last_seen': NOW - 5 * MIN})
        self.assertEqual(sessions['a']['last_seen_at'], NOW - 30 * SECOND)  # a request counts as being seen
        self.assertEqual(next(c for c in sessions['b']['credentials'] if c['revoked'])['usage'], {'requests': 2, 'last_seen': NOW - 5 * MIN})
        self.assertEqual(system['audit']['rows'], len(rows))


SECOND = 1000


class ReadOnlyTest(ConsoleFixture):
    def test_writes_and_wal_are_refused(self):
        with self.read() as db:
            for statement in ("INSERT INTO logical_sessions VALUES ('x','x')", "UPDATE mailboxes SET closed_at=1",
                              "DELETE FROM messages", "PRAGMA journal_mode=wal", "CREATE TABLE t (x)"):
                with self.assertRaises(sqlite3.OperationalError, msg=statement):
                    db.conn.execute(statement)
            self.assertEqual(db.scalar('mode', 'PRAGMA journal_mode'), 'delete')
        with closing(self.mail.db()) as raw:
            self.assertEqual(raw.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 4)

    def test_progress_handler_deadline_aborts_a_slow_query(self):
        with open_readonly(self.mail.path, timeout_ms=60) as db:
            start = monotonic()
            with self.assertRaises(ConsoleBusyError):
                db.query('slow', 'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x < 1000000000)'
                                 ' SELECT COUNT(*) FROM c')
            self.assertLess(monotonic() - start, 1)
            self.assertEqual(db.scalar('after', 'SELECT COUNT(*) FROM messages'), 4)  # connection still usable
            self.assertEqual([label for label, _ in db.slow], ['slow'])

    def test_locked_database_raises_console_busy(self):
        blocker = sqlite3.connect(self.mail.path, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute('BEGIN EXCLUSIVE')
        with self.read() as db:
            with self.assertRaises(ConsoleBusyError):
                db.query('locked', 'SELECT COUNT(*) FROM messages')


class ExportTest(ConsoleFixture):
    def test_export_holds_no_lock_between_batches(self):
        export = queries.iter_mailbox_export(self.mail.path, self.t1, NOW, SETTINGS, timeout_ms=150, batch=1)
        self.assertEqual(next(export)['record'], 'mailbox')
        self.assertEqual(next(export)['id'], self.hello)
        # Suspended mid-export: a writer with no busy timeout must still commit immediately.
        with closing(sqlite3.connect(self.mail.path, timeout=0, isolation_level=None)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('UPDATE mailboxes SET closed_at=closed_at WHERE id=?', (self.t1,))
            writer.execute('COMMIT')
        rest = list(export)
        self.assertEqual([r['id'] for r in rest], [self.reply])
        self.assertEqual(rest[0]['receipts'], [{'session': 'a', 'received_at': None}])
        self.assertNotIn('raw', rest[0])

    def test_export_batches_and_missing_mailbox(self):
        slow = []
        records = list(queries.iter_mailbox_export(self.mail.path, self.t1, NOW, SETTINGS, timeout_ms=150, batch=2, slow=slow))
        self.assertEqual([r['record'] for r in records], ['mailbox', 'message', 'message'])
        with self.assertRaises(queries.NotFound):
            list(queries.iter_mailbox_export(self.mail.path, 'nope', NOW, SETTINGS, timeout_ms=150))

    def test_unknown_mailbox(self):
        with self.read() as db:
            with self.assertRaises(queries.NotFound):
                queries.get_mailbox(db, NOW, SETTINGS, 'nope')
            with self.assertRaises(queries.NotFound):
                queries.list_messages(db, NOW, SETTINGS, 'nope')


class ContentionTest(unittest.TestCase):
    """One shared 100k-message rollback-journal database; API writers and prune run alongside the console."""

    BIG, EXPORT = 96_000, 3_000
    SECONDS = 4

    @classmethod
    def setUpClass(cls):
        cls.directory = TemporaryDirectory()
        cls.now = int(time() * 1000)
        cls.mail = mail = Mail(cls.directory.name)
        sessions = [('big', 'big'), ('peer', 'peer'), ('w0', 'w0'), ('w1', 'w1')]
        mail.setup(sessions, [('w0', 'w1'), ('big', 'peer')], ['big', 'peer', 'w0', 'w1'])
        cls.big = mail.open('big', ['peer'], cls.now)
        cls.export = mail.open('big', ['peer'], cls.now)
        cls.shared = mail.open('w0', ['w1'], cls.now)
        far = cls.now + 365 * DAY
        with closing(mail.db()) as db, db:
            db.execute('UPDATE mailboxes SET expires_at=?', (far,))
            for box, count in ((cls.big, cls.BIG), (cls.export, cls.EXPORT), (cls.shared, 1_000)):
                db.executemany('INSERT INTO messages (id,mailbox,sender,created_at,body) VALUES (?,?,?,?,?)',
                               ((f'{box}-{i}', box, 'big' if i % 2 else 'peer', cls.now - i,
                                 delivery.canonical({'text': f'message {i} \u00fc'})) for i in range(count)))
            db.execute("INSERT INTO receipts SELECT id, CASE sender WHEN 'big' THEN 'peer' ELSE 'big' END, created_at + 1"
                       " FROM messages WHERE mailbox != ? AND seq % 3 != 0", (cls.shared,))
        cls.total = 1_000 + cls.BIG + cls.EXPORT

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_api_writes_prune_polling_and_slow_export_do_not_conflict(self):
        mail, stop = self.mail, Event()
        failures, busy, polls, writes, exported, timings = [], [], [0], [0], [0], {}

        def writer(name, peer):
            while not stop.is_set():
                try:
                    with closing(registry.connect(mail.path)) as db, db:
                        db.execute('BEGIN IMMEDIATE')
                        mail.store.run(db, name, 'send', int(time() * 1000), mailbox=self.shared, key=f'{name}{writes[0]}',
                                       body={'text': 'x'})
                    writes[0] += 1
                except sqlite3.OperationalError as error:  # the API would answer 503 unavailable
                    failures.append(('write', str(error)))
                sleep(0.003)

        def churn():
            n = 0
            while not stop.is_set():
                try:
                    box = mail.call('w0', 'open', int(time() * 1000), body={'type': 'temporary', 'participants': ['w1']})['id']
                    mail.call('w0', 'close', int(time() * 1000), mailbox=box)
                    mail.store.prune(int(time() * 1000))
                except sqlite3.OperationalError as error:
                    failures.append(('churn', str(error)))
                n += 1
                sleep(0.05)

        def consumer():
            while not stop.is_set():
                try:
                    for n, _ in enumerate(queries.iter_mailbox_export(mail.path, self.export, self.now, SETTINGS, timeout_ms=150)):
                        exported[0] += 1
                        if n % 200 == 0:
                            sleep(0.05)  # a slow client
                        if stop.is_set():
                            return
                except ConsoleBusyError as error:
                    failures.append(('export', str(error)))

        def poller():
            endpoints = {
                'overview': lambda db: queries.get_overview(db, int(time() * 1000), SETTINGS),
                'mailboxes': lambda db: queries.list_mailboxes(db, int(time() * 1000), SETTINGS),
                'messages': lambda db: queries.list_messages(db, int(time() * 1000), SETTINGS, self.big),
                'sessions': lambda db: queries.list_sessions(db, int(time() * 1000), SETTINGS),
                'grants': lambda db: queries.get_grants(db, int(time() * 1000)),
                'activity': lambda db: queries.list_activity(db, SETTINGS),
                'search': lambda db: queries.search_messages(db, SETTINGS, 'message 4'),
                'system': lambda db: queries.get_system(db, now=int(time() * 1000)),
            }
            deadline = monotonic() + self.SECONDS
            while monotonic() < deadline:
                for name, run in endpoints.items():
                    start = monotonic()
                    try:
                        with open_readonly(mail.path) as db:
                            run(db)
                    except ConsoleBusyError:
                        busy.append(name)  # the console would answer 503; never the API
                    polls[0] += 1
                    timings.setdefault(name, []).append((monotonic() - start) * 1000)

        threads = [Thread(target=writer, args=('w0', 'w1')), Thread(target=writer, args=('w1', 'w0')),
                   Thread(target=churn), Thread(target=consumer)]
        for t in threads:
            t.start()
        poller()
        stop.set()
        for t in threads:
            t.join(10)
        self.assertEqual(failures, [])  # no API write or prune hit a lock, and the export finished its batches
        self.assertLessEqual(len(busy), polls[0] // 50, f'console 503s: {busy}')
        self.assertGreater(writes[0], 50)
        self.assertGreater(exported[0], 400)
        medians = {name: sorted(v)[len(v) // 2] for name, v in timings.items()}
        print('\nconsole query median ms:', {k: round(v, 1) for k, v in medians.items()})
        self.assertEqual({k: v for k, v in medians.items() if v >= 50}, {})
        with closing(mail.db()) as db:
            self.assertGreaterEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], self.total)


if __name__ == '__main__':
    unittest.main()
