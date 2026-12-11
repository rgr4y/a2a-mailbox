"""Headless Chromium E2E test for hostile-content safety and UI rendering."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from contextlib import closing

from a2a import audit, delivery, http as mailbox_http, identity, registry
from a2a.console import app as console_app, auth
from test_console_http import StubMailbox

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

CHROME_PATH = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


def _nested_payload(depth):
    cur = {'leaf': 'end'}
    for i in range(depth):
        cur = {f'lvl_{i}': cur}
    return cur


@unittest.skipUnless(sync_playwright is not None, 'playwright not installed')
class ConsoleBrowserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state_dir = root / 'state'
        self.console_dir = root / 'console'
        self.state_dir.mkdir()
        self.console_dir.mkdir()

        mail_path = self.state_dir / 'mail.sqlite'
        store = delivery.Store(mail_path, b'k' * 32)
        store.install()
        now_ms = 1_800_000_000_000

        conn = registry.connect(mail_path)
        try:
            with conn:
                identity.register(conn, identity.Identity('codex', 'alice'))
                identity.register(conn, identity.Identity('claude', 'bob'))
                identity.allow_peer(conn, 'alice', 'bob')
                identity.issue(conn, 'alice')
                identity.issue(conn, 'bob')
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                self.box = store.run(
                    conn, 'alice', 'open', now_ms, key='ck-1',
                    body={'type': 'temporary', 'participants': ['bob']},
                )[1]
            hostile_text = (
                '<script>window.__xss=1</script> '
                '<img src=x onerror="window.__xss=2"> '
                'javascript:alert(1) '
                'bidi:\u202e zwj:\u200d bell:\x07 '
                'emoji:\U0001f9ea\U0001f510 '
                + ('A' * 4000)
            )
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                self.msg = store.run(
                    conn, 'alice', 'send', now_ms + 1000, key='idem-1',
                    mailbox=self.box['id'],
                    body={'text': hostile_text, 'data': {'type': 'hostile', 'payload': _nested_payload(12)}},
                )[1]
        finally:
            conn.close()

        audit_store = audit.AuditStore(self.state_dir / 'audit.sqlite', level='full')
        audit_store.install()
        audit_store.record({
            'at': now_ms + 1000,
            'actor': 'alice',
            'credential': 'a' * 16,
            'action': 'send',
            'target': self.box['id'],
            'status': 201,
            'duration_ms': 5,
            'req_bytes': 128,
            'resp_bytes': 256,
            'replayed': 0,
            'result_id': self.msg['id'],
            'body': json.dumps({'text': 'audit entry'}),
        })
        audit_store.record({
            'at': now_ms + 2000,
            'actor': 'bob',
            'credential': 'b' * 16,
            'action': 'read',
            'target': self.box['id'],
            'status': 403,
            'duration_ms': 2,
            'req_bytes': 64,
            'resp_bytes': 96,
            'replayed': 0,
            'body': json.dumps({'text': 'denied'}),
        })

        self.token_file = root / 'op.token'
        auth.issue_operator(self.console_dir, self.token_file, label='rob')
        self.token = self.token_file.read_text(encoding='ascii').strip()

        self.stub = StubMailbox()
        self.addCleanup(self.stub.close)
        mailbox_token = self.console_dir / 'mailbox.token'
        mailbox_token.write_text('mbtoken-' + 'z' * 40 + '\n', encoding='ascii')
        os.chmod(mailbox_token, 0o600)

        wsgi = console_app.application(
            state_dir=self.state_dir,
            console_dir=self.console_dir,
            config={'build': 'e2e-test', 'mailbox_url': self.stub.url},
        )
        self.server = make_server('127.0.0.1', 0, wsgi, server_class=_ThreadingWSGIServer, handler_class=_QuietHandler)
        self.port = self.server.server_port
        self.base_url = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _serve(self, wsgi):
        server = make_server('127.0.0.1', 0, wsgi, server_class=_ThreadingWSGIServer, handler_class=_QuietHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.addCleanup(stop)
        return f'http://127.0.0.1:{server.server_port}'

    def _browser(self, p):
        launch_kwargs = {'headless': True}
        if CHROME_PATH.exists():
            launch_kwargs['executable_path'] = str(CHROME_PATH)
        browser = p.chromium.launch(**launch_kwargs)
        page = browser.new_context(viewport={'width': 1280, 'height': 800}).new_page()
        return browser, page

    def _login(self, page, base_url):
        page.goto(base_url + '/', wait_until='domcontentloaded')
        page.fill('#login-token', self.token)
        page.click('#login-form button[type="submit"]')
        page.wait_for_selector('#app-view:not([hidden])')

    def _db(self):
        return closing(registry.connect(self.state_dir / 'mail.sqlite'))

    def test_hostile_content_zero_xss_and_screenshots(self):
        launch_kwargs = {'headless': True}
        if CHROME_PATH.exists():
            launch_kwargs['executable_path'] = str(CHROME_PATH)

        external_requests = []
        console_errors = []
        page_errors = []

        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={'width': 1280, 'height': 800})
            page = context.new_page()

            def on_request(req):
                if not req.url.startswith(self.base_url) and not req.url.startswith('data:'):
                    external_requests.append(req.url)

            page.on('request', on_request)
            def on_console(m):
                if m.type == 'error' and 'Failed to load resource: the server responded with a status of' not in m.text:
                    console_errors.append(m.text)
            page.on('console', on_console)
            page.on('pageerror', lambda e: page_errors.append(str(e)))

            # Load and login
            page.goto(self.base_url + '/', wait_until='domcontentloaded')
            page.wait_for_selector('#login-view:not([hidden])')
            page.fill('#login-token', self.token)
            page.click('#login-form button[type="submit"]')
            page.wait_for_selector('#app-view:not([hidden])')
            page.wait_for_selector('#mailbox-list tr')

            # Default theme is timerd (system monospace first, like tool-timerd)
            self.assertEqual(page.evaluate("document.documentElement.getAttribute('data-theme')"), 'timerd')
            body_font = page.evaluate('getComputedStyle(document.body).fontFamily')
            self.assertTrue(body_font.startswith('ui-monospace'), body_font)

            # Classic (Phosphor) is chosen in Settings, persists in localStorage and
            # uses the self-hosted JetBrains Mono
            page.click('#open-settings')
            page.select_option('#set-theme', 'classic')
            self.assertEqual(page.evaluate("document.documentElement.getAttribute('data-theme')"), 'classic')
            self.assertEqual(
                page.evaluate("JSON.parse(localStorage.getItem('a2a_console_prefs_v1')).theme"), 'classic')
            body_font = page.evaluate('getComputedStyle(document.body).fontFamily')
            self.assertTrue(body_font.startswith('"JetBrains Mono"'), body_font)
            loaded = page.evaluate(
                "async () => { await document.fonts.ready; return [...document.fonts]"
                ".filter(f => f.family.replace(/\"/g, '') === 'JetBrains Mono' && f.status === 'loaded')"
                ".map(f => f.weight); }"
            )
            self.assertIn('400', loaded)
            page.select_option('#set-theme', 'timerd')
            page.click('#close-settings')
            self.assertEqual(page.evaluate("document.documentElement.getAttribute('data-theme')"), 'timerd')
            state_cell = page.locator('#mailbox-list .mailbox-state').first
            self.assertEqual(state_cell.get_attribute('data-state'), state_cell.text_content())

            # Optionally save canonical overview screenshot for docs/
            save_overview = os.environ.get('A2A_SAVE_OVERVIEW_PNG')
            if save_overview:
                page.screenshot(path=save_overview, full_page=True)

            # Visit hostile mailbox detail
            page.goto(f'{self.base_url}/#/mailbox/{self.box["id"]}', wait_until='domcontentloaded')
            page.wait_for_selector('.message-card')

            # Assert zero XSS execution and zero injected tags
            self.assertIsNone(page.evaluate('window.__xss'))
            self.assertEqual(page.locator('#mailbox-messages script, #mailbox-messages img').count(), 0)

            body_text = page.locator('.message-body').first.text_content()
            self.assertIn('\u27e8U+202E\u27e9', body_text)
            self.assertIn('\u27e8U+200D\u27e9', body_text)
            self.assertIn('\u27e8U+0007\u27e9', body_text)
            self.assertIn('<script>window.__xss=1</script>', body_text)
            self.assertGreaterEqual(page.locator('.hostile-badge').count(), 3)

            payload_text = page.locator('.message-payload-body').first.text_content()
            self.assertIn('[max depth]', payload_text)

            # Visit remaining pages
            for route, sel in [
                ('#/sessions', '#sessions-list tr'),
                ('#/activity', '#activity-list tr'),
                ('#/requests', '#requests-list tr'),
                ('#/system', '#system-stats tr'),
            ]:
                page.goto(f'{self.base_url}/{route}', wait_until='domcontentloaded')
                page.wait_for_selector(sel)
                if route == '#/requests':
                    denied = page.locator('#requests-list .request-status[data-code="4"]')
                    self.assertEqual(denied.count(), 1)
                    self.assertEqual(denied.text_content(), '403')

            # Search page
            page.goto(f'{self.base_url}/#/search', wait_until='domcontentloaded')
            page.fill('#search-q', 'javascript:alert')
            page.click('#search-form button[type="submit"]')
            page.wait_for_selector('.search-hit')

            # Screenshot matrix: 3 densities x 2 reduced-motion modes
            shot_dir = Path(self.tmp.name) / 'shots'
            shot_dir.mkdir()
            page.goto(f'{self.base_url}/#/mailbox', wait_until='domcontentloaded')
            for motion in ('no-preference', 'reduce'):
                page.emulate_media(reduced_motion=motion)
                for density in ('compact', 'comfortable', 'spacious'):
                    page.evaluate("d => document.documentElement.setAttribute('data-density', d)", density)
                    out = shot_dir / f'overview-{density}-{motion}.png'
                    page.screenshot(path=str(out))
                    self.assertGreater(out.stat().st_size, 1000)

            browser.close()

        self.assertEqual(external_requests, [], f'Unexpected external requests: {external_requests}')
        self.assertEqual(console_errors, [], f'Console errors: {console_errors}')
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_channels_view_names_owner_members_and_pruned_history(self):
        now = 1_800_000_000_000
        store = delivery.Store(self.state_dir / 'mail.sqlite', b'k' * 32)
        with self._db() as db, db:
            for name in ('chanowner', 'chanmate'):
                identity.register(db, identity.Identity('claude', name))
            live = registry.create_channel(db, 'chanowner', now, name='proj-otter')
            registry.join_channel(db, 'chanmate', 'proj-otter', now)
            registry.leave_channel(db, 'chanowner', 'proj-otter', now)
            pruned = registry.create_channel(db, 'chanmate', now, name='proj-moth')
        with self._db() as db, db:
            db.execute('BEGIN IMMEDIATE')
            store.run(db, 'chanmate', 'send', now, key='chan-1', mailbox=pruned.id, body={'text': 'old news'})
        with self._db() as db, db:
            registry.leave_channel(db, 'chanmate', 'proj-moth', now)
            db.execute('UPDATE mailboxes SET pruned_at=? WHERE id=?', (now, pruned.id))
        page_errors = []
        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, self.base_url)
            self.assertEqual(page.text_content('.tab[data-page="mailbox"]'), 'Channels')
            page.wait_for_selector('#mailbox-list a.mailbox-link[title="%s"]' % live.id)

            def row(box):
                return page.locator('#mailbox-list tr', has=page.locator('a.mailbox-link[title="%s"]' % box))
            self.assertEqual(row(live.id).locator('.mailbox-link').text_content(), '#proj-otter')
            self.assertEqual(row(live.id).locator('.mailbox-type').text_content(), 'channel')
            self.assertEqual(row(live.id).locator('.mailbox-owner').text_content(), 'none')
            self.assertEqual(row(live.id).locator('.mailbox-participants').text_content(), 'chanmate')
            self.assertEqual(row(pruned.id).locator('.mailbox-link').text_content(), '#proj-moth')
            self.assertEqual(row(pruned.id).locator('.mailbox-state').text_content(), 'pruned')
            self.assertEqual(row(self.box['id']).locator('.mailbox-type').text_content(), self.box['type'])

            page.goto(f'{self.base_url}/#/mailbox/{pruned.id}', wait_until='domcontentloaded')
            page.wait_for_selector('.message-card')
            self.assertEqual(page.text_content('#mailbox-title'), '#proj-moth [pruned]')
            self.assertIn('old news', page.text_content('#mailbox-messages'))
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_prune_flow_with_confirm_against_real_mailbox_api(self):
        # The console talks to the real mailbox app on the same mail.sqlite, as an admin session.
        with self._db() as db, db:
            identity.register(db, identity.Identity('console', 'console'), admin=True)
            console_token = identity.issue(db, 'console')
            identity.register(db, identity.Identity('codex', 'olddead'))
            identity.revoke(db, identity.issue(db, 'olddead'))
            identity.register(db, identity.Identity('codex', 'neverjoined'))
            identity.register(db, identity.Identity('codex', 'invited'))
            identity.create_invite(db, 'invited', 10**15)
        store = delivery.Store(self.state_dir / 'mail.sqlite', b'k' * 32)
        mailbox_url = self._serve(mailbox_http.application(store, audit=lambda event: None))
        (self.console_dir / 'mailbox.token').write_text(console_token + '\n', encoding='ascii')
        os.chmod(self.console_dir / 'mailbox.token', 0o600)
        base = self._serve(console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir, config={'mailbox_url': mailbox_url}))
        page_errors = []

        def row(session):
            return page.locator('#sessions-list tr.session-row', has=page.locator(f'.session-name[title="{session}"]'))

        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, base)
            page.goto(f'{base}/#/sessions', wait_until='domcontentloaded')
            row('olddead').wait_for()
            # PRUNE only on dead rows.
            self.assertTrue(row('alice').locator('.session-prune').is_hidden())
            self.assertTrue(row('console').locator('.session-prune').is_hidden())
            self.assertTrue(row('invited').locator('.session-prune').is_hidden())  # pending invite
            self.assertTrue(row('olddead').locator('.session-prune').is_visible())

            # Cancel keeps the session.
            row('olddead').locator('.session-prune').click()
            dialog = page.locator('#prune-dialog')
            self.assertTrue(dialog.is_visible())
            text = page.text_content('#prune-text')
            self.assertIn('olddead', text)
            self.assertIn('permanent', page.text_content('#prune-dialog').lower())
            page.click('#prune-cancel')
            self.assertFalse(dialog.is_visible())
            self.assertEqual(row('olddead').count(), 1)

            # Confirm deletes it and the table refreshes.
            row('olddead').locator('.session-prune').click()
            page.click('#prune-confirm')
            row('olddead').wait_for(state='detached')
            with self._db() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM logical_sessions WHERE id='olddead'").fetchone())

            # A session that comes alive before the confirm: the mailbox refuses, the code is shown.
            row('neverjoined').locator('.session-prune').click()
            with self._db() as db, db:
                token = identity.issue(db, 'neverjoined')
            page.click('#prune-confirm')
            page.wait_for_selector('#prune-error:not([hidden])')
            self.assertIn('session_active', page.text_content('#prune-error'))
            self.assertEqual(row('neverjoined').count(), 1)

            # PRUNE ALL DEAD names the count and the sessions.
            with self._db() as db, db:
                identity.revoke(db, token)
            with page.expect_response(lambda r: '/api/sessions' in r.url):
                page.keyboard.press('r')
            page.wait_for_selector('#prune-dead:not([disabled])')
            page.click('#prune-dead')
            text = page.text_content('#prune-text')
            self.assertIn('1', text)
            self.assertIn('neverjoined', text)
            page.click('#prune-confirm')
            row('neverjoined').wait_for(state='detached')
            self.assertTrue(page.locator('#prune-error').is_hidden())
            self.assertTrue(page.locator('#prune-dead').is_disabled())
            names = page.eval_on_selector_all('#sessions-list .session-name', 'els => els.map(e => e.title)')
            self.assertEqual(sorted(names), ['alice', 'bob', 'console', 'invited'])
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_delete_mailbox_from_thread_against_real_mailbox_api(self):
        with self._db() as db, db:
            identity.register(db, identity.Identity('console', 'console'), admin=True)
            console_token = identity.issue(db, 'console')
        store = delivery.Store(self.state_dir / 'mail.sqlite', b'k' * 32)
        mailbox_url = self._serve(mailbox_http.application(store, audit=lambda event: None))
        (self.console_dir / 'mailbox.token').write_text(console_token + '\n', encoding='ascii')
        os.chmod(self.console_dir / 'mailbox.token', 0o600)
        base = self._serve(console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir, config={'mailbox_url': mailbox_url}))
        page_errors = []
        box_id = self.box['id']
        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, base)
            page.goto(f'{base}/#/mailbox/{box_id}', wait_until='domcontentloaded')
            page.wait_for_selector('.message-card')
            # Cancel keeps it.
            page.click('#mailbox-delete')
            self.assertIn(box_id, page.text_content('#delete-text'))
            page.click('#delete-cancel')
            self.assertFalse(page.locator('#delete-dialog').is_visible())
            # Confirm deletes it and goes back to the list, which no longer shows it.
            page.click('#mailbox-delete')
            page.click('#delete-confirm')
            page.wait_for_url(f'{base}/#/mailbox')
            page.wait_for_selector('#mailbox-list-view:not([hidden])')
            self.assertEqual(page.locator(f'#mailbox-list a[href*="{box_id}"]').count(), 0)
            browser.close()
        with self._db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM mailboxes WHERE id=?', (box_id,)).fetchone())
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0], 0)
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_session_and_mailbox_ids_are_links(self):
        store = delivery.Store(self.state_dir / 'mail.sqlite', b'k' * 32)
        with self._db() as db, db:
            db.execute('BEGIN IMMEDIATE')
            sticky = store.run(db, 'bob', 'open', 1_800_000_000_000, key='s1', body={'type': 'sticky'})[1]['id']
        box = self.box['id']
        alice, bob = '#/activity?session=alice', '#/activity?session=bob'
        page_errors = []

        def hrefs(selector):
            return page.eval_on_selector_all(selector, 'els => els.map(e => e.getAttribute("href"))')

        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, self.base_url)

            page.goto(f'{self.base_url}/#/sessions', wait_until='domcontentloaded')
            page.wait_for_selector('#grants-list a')
            self.assertEqual(hrefs('#sessions-list .session-name a'), [alice, bob])
            self.assertEqual(hrefs('#sessions-list .session-created a'), ['#/mailbox/' + sticky])
            self.assertEqual(hrefs('#grants-head a'), [alice, bob])
            self.assertEqual(hrefs('#grants-list a'), [alice, bob])

            page.goto(f'{self.base_url}/#/mailbox', wait_until='domcontentloaded')
            page.wait_for_selector('#mailbox-list .mailbox-participants a')
            self.assertIn(alice, hrefs('#mailbox-list .mailbox-participants a'))
            self.assertIn(bob, hrefs('#mailbox-list .mailbox-participants a'))

            page.goto(f'{self.base_url}/#/mailbox/{box}', wait_until='domcontentloaded')
            page.wait_for_selector('.message-card')
            self.assertEqual(hrefs('#mailbox-header a'), [alice])
            self.assertEqual(sorted(hrefs('#mailbox-participants a')), [alice, bob])
            self.assertEqual(hrefs('.message-sender a'), [alice])

            # A session link opens Activity filtered to that session.
            page.goto(f'{self.base_url}/#/sessions', wait_until='domcontentloaded')
            page.click('#sessions-list .session-name a[href="#/activity?session=bob"]')
            page.wait_for_url('**/#/activity?session=bob')
            page.wait_for_selector('#activity-list tr')
            self.assertEqual(page.input_value('#activity-session'), 'bob')
            sessions = page.eval_on_selector_all('#activity-list .activity-session', 'els => els.map(e => e.textContent)')
            self.assertTrue(sessions and set(sessions) == {'bob'}, sessions)
            self.assertEqual(set(hrefs('#activity-list .activity-session a')), {bob})
            # ...and its box= detail opens the mailbox.
            self.assertEqual(set(hrefs('#activity-list .activity-detail a')), {'#/mailbox/' + sticky})
            page.click('#activity-list .activity-detail a >> nth=0')
            page.wait_for_url(f'**/#/mailbox/{sticky}')
            page.wait_for_function('id => document.getElementById("mailbox-title").title === id', arg=sticky)

            page.goto(f'{self.base_url}/#/requests', wait_until='domcontentloaded')
            page.wait_for_selector('#requests-list a')
            self.assertEqual(sorted(set(hrefs('#requests-list .request-session a'))), [alice, bob])
            self.assertEqual(set(hrefs('#requests-list .request-route a')), {'#/mailbox/' + box})

            page.goto(f'{self.base_url}/#/search', wait_until='domcontentloaded')
            page.fill('#search-q', 'javascript:alert')
            page.click('#search-form button[type="submit"]')
            page.wait_for_selector('.search-hit')
            self.assertEqual(hrefs('.search-hit a.hit-mailbox'), ['#/mailbox/' + box])
            self.assertEqual(hrefs('.search-hit a.session-link'), [alice])
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_overview_merged_into_mailboxes(self):
        with self._db() as db, db:
            identity.register(db, identity.Identity('codex', 'carol'))
            db.execute('INSERT INTO participants VALUES (?, ?)', (self.box['id'], 'carol'))
        page_errors = []
        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, self.base_url)
            # No Overview tab or page; the default route is Mailboxes.
            self.assertEqual(page.locator('.tab[data-page="overview"], #page-overview').count(), 0)
            self.assertEqual(page.eval_on_selector_all('#nav-tabs .tab', 'els => els.map(e => e.dataset.page)'),
                             ['mailbox', 'sessions', 'activity', 'search', 'requests', 'system'])
            page.wait_for_selector('#page-mailbox:not([hidden]) #mailbox-list tr')
            self.assertEqual(page.get_attribute('.tab.is-active', 'data-page'), 'mailbox')
            # The alerts strip sits at the top of the Mailboxes list.
            page.wait_for_selector('#mailbox-alerts .alert-row')
            self.assertTrue(page.evaluate(
                "document.getElementById('mailbox-list-view').firstElementChild.nextElementSibling.id === 'mailbox-alerts'"))
            self.assertIn('#/activity?session=carol', page.eval_on_selector_all(
                '#mailbox-alerts a', 'els => els.map(e => e.getAttribute("href"))'))
            # Number keys follow the new tab order.
            page.click('h2')
            for key, page_name in (('2', 'sessions'), ('6', 'system'), ('1', 'mailbox')):
                page.keyboard.press(key)
                page.wait_for_function('p => document.querySelector(".tab.is-active").dataset.page === p', arg=page_name)
            page.keyboard.press('7')
            page.wait_for_timeout(100)
            self.assertEqual(page.get_attribute('.tab.is-active', 'data-page'), 'mailbox')
            self.assertEqual(page.evaluate('window.location.hash'), '#/mailbox')
            page.keyboard.press('?')
            self.assertIn('1-6', page.text_content('#shortcuts-dialog').replace(' ', ''))
            page.keyboard.press('Escape')
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')

    def test_flush_requires_typed_confirm(self):
        self.stub.status, self.stub.payload = 200, {'flushed': True, 'sessions': 3, 'mailboxes': 2, 'messages': 7}
        page_errors = []
        with sync_playwright() as p:
            browser, page = self._browser(p)
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            self._login(page, self.base_url)
            page.click('#open-settings')
            page.click('#open-flush')
            self.assertTrue(page.locator('#flush-dialog').is_visible())
            text = page.text_content('#flush-dialog')
            for phrase in ('every session, mailbox and message', 'rejoin', './init.sh', 'audit log is kept'):
                self.assertIn(phrase, text)
            # Cancel sends nothing.
            page.click('#flush-cancel')
            self.assertFalse(page.locator('#flush-dialog').is_visible())
            page.click('#open-flush')
            self.assertTrue(page.locator('#flush-confirm').is_disabled())
            page.fill('#flush-typed', 'flush')
            self.assertTrue(page.locator('#flush-confirm').is_disabled())
            page.fill('#flush-typed', 'FLUSH')
            self.assertTrue(page.locator('#flush-confirm').is_enabled())
            self.assertEqual(self.stub.calls, [])
            page.click('#flush-confirm')
            page.wait_for_selector('#flush-result:not([hidden])')
            result = page.text_content('#flush-result')
            for phrase in ('3 sessions', '2 mailboxes', '7 messages', './init.sh'):
                self.assertIn(phrase, result)
            call, = self.stub.calls
            self.assertEqual((call['path'], call['body']), ('/v1/admin/flush', {'confirm': 'FLUSH'}))
            # Reopening starts clean.
            page.click('#flush-close')
            page.click('#open-flush')
            self.assertEqual(page.input_value('#flush-typed'), '')
            self.assertTrue(page.locator('#flush-result').is_hidden())
            # The mailbox's 401 reaches the browser as the console's 503 admin_unavailable, shown as the code.
            page.click('#flush-cancel')
            self.stub.status, self.stub.payload = 401, {'code': 'unauthenticated'}
            page.click('#open-flush')
            page.fill('#flush-typed', 'FLUSH')
            page.click('#flush-confirm')
            page.wait_for_selector('#flush-error:not([hidden])')
            self.assertIn('admin_unavailable', page.text_content('#flush-error'))
            # A 502 (mailbox unreachable, e.g. timed out mid-commit) is not called a failure.
            self.stub.status, self.stub.payload = 200, 'not-an-object'
            page.fill('#flush-typed', 'FLUSH')
            page.click('#flush-confirm')
            page.wait_for_selector('#flush-error:has-text("not confirmed")')
            self.assertIn('reload Sessions to check', page.text_content('#flush-error'))
            self.assertNotIn('failed', page.text_content('#flush-error').lower())
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')


if __name__ == '__main__':
    unittest.main()
