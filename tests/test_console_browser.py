"""Headless Chromium E2E test for hostile-content safety and UI rendering."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from a2a import audit, delivery, identity, registry
from a2a.console import app as console_app, auth
from test_console_http import INVITE_URL, StubMailbox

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
            page.wait_for_selector('#overview-mailboxes tr')

            # Single Phosphor theme: JetBrains Mono is the body font and is self-hosted
            body_font = page.evaluate('getComputedStyle(document.body).fontFamily')
            self.assertTrue(body_font.startswith('"JetBrains Mono"'), body_font)
            loaded = page.evaluate(
                "async () => { await document.fonts.ready; return [...document.fonts]"
                ".filter(f => f.family.replace(/\"/g, '') === 'JetBrains Mono' && f.status === 'loaded')"
                ".map(f => f.weight); }"
            )
            self.assertIn('400', loaded)
            self.assertFalse(page.evaluate("document.documentElement.hasAttribute('data-theme')"))
            state_cell = page.locator('#overview-mailboxes .mailbox-state').first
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
            page.goto(f'{self.base_url}/#/overview', wait_until='domcontentloaded')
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

    def test_invite_form_shows_url_and_command(self):
        launch_kwargs = {'headless': True}
        if CHROME_PATH.exists():
            launch_kwargs['executable_path'] = str(CHROME_PATH)
        page_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(viewport={'width': 1280, 'height': 800})
            context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=self.base_url)
            page = context.new_page()
            page.on('pageerror', lambda e: page_errors.append(str(e)))
            page.goto(self.base_url + '/', wait_until='domcontentloaded')
            page.fill('#login-token', self.token)
            page.click('#login-form button[type="submit"]')
            page.wait_for_selector('#app-view:not([hidden])')
            page.goto(f'{self.base_url}/#/sessions', wait_until='domcontentloaded')
            page.wait_for_selector('#invite-form')

            page.fill('#invite-name', 'laptop')
            page.fill('#invite-label', 'codex')
            page.click('#invite-form button[type="submit"]')
            page.wait_for_selector('#invite-result .invite-url')
            self.assertEqual(page.input_value('#invite-result .invite-url'), INVITE_URL)
            self.assertEqual(page.input_value('#invite-result .invite-join'), f"join '{INVITE_URL}'")
            self.assertEqual(self.stub.calls[0]['body'], {'name': 'laptop', 'label': 'codex'})

            page.click('#invite-result .invite-copy-join')
            self.assertEqual(page.evaluate('navigator.clipboard.readText()'), f"join '{INVITE_URL}'")
            page.click('#invite-result .invite-copy-url')
            self.assertEqual(page.evaluate('navigator.clipboard.readText()'), INVITE_URL)

            # A poll re-render of the Sessions tab must not wipe the one-time URL.
            page.click('#invite-title')
            with page.expect_response(lambda r: r.url.endswith('/api/sessions')):
                page.keyboard.press('r')
            self.assertEqual(page.input_value('#invite-result .invite-url'), INVITE_URL)

            # Errors show the mailbox code and clear the previous result.
            self.stub.status, self.stub.payload = 409, {'code': 'conflict'}
            self.assertEqual(page.input_value('#invite-name'), '')
            page.fill('#invite-name', 'laptop')
            page.click('#invite-form button[type="submit"]')
            page.wait_for_selector('#invite-error:not([hidden])')
            self.assertIn('conflict', page.text_content('#invite-error'))
            self.assertEqual(page.locator('#invite-result .invite-url').count(), 0)
            browser.close()
        self.assertEqual(page_errors, [], f'Page errors: {page_errors}')


if __name__ == '__main__':
    unittest.main()
