"""HTTP tests for the read-only A2A operator console WSGI app."""
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from a2a import audit, delivery, identity, registry
from a2a.console import app as console_app, auth, db as console_db
from a2a.console.log import ConsoleLogger
from wsgiref.simple_server import WSGIRequestHandler, make_server

INVITE_URL = 'https://mb.example:8444/#invitecode-SECRET-abc'


class _Quiet(WSGIRequestHandler):
    def log_message(self, format, *args):
        pass


class StubMailbox:
    """Records mailbox API calls and answers with a canned status and body (none for 204)."""

    def __init__(self, status=201, payload=None):
        self.calls = []
        self.status = status
        self.payload = payload if payload is not None else {
            'session': 'laptop', 'url': INVITE_URL, 'join': f"join '{INVITE_URL}'", 'expires_at': 1_800_000_900_000,
        }

        def wsgi(env, start_response):
            length = int(env.get('CONTENT_LENGTH') or 0)
            self.calls.append({
                'method': env['REQUEST_METHOD'], 'path': env['PATH_INFO'],
                'authorization': env.get('HTTP_AUTHORIZATION'), 'key': env.get('HTTP_IDEMPOTENCY_KEY'),
                'content_type': env.get('CONTENT_TYPE'), 'body': json.loads(env['wsgi.input'].read(length) or b'null'),
            })
            if self.status == 204:
                start_response('204 No Content', [])
                return []
            body = json.dumps(self.payload).encode()
            start_response(f'{self.status} X', [('Content-Type', 'application/json'), ('Content-Length', str(len(body)))])
            return [body]

        self.server = make_server('127.0.0.1', 0, wsgi, handler_class=_Quiet)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

REQUIRED_HEADERS = {
    'content-security-policy': (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "media-src 'self' blob:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    'x-content-type-options': 'nosniff',
    'referrer-policy': 'no-referrer',
    'cache-control': 'no-store',
    'cross-origin-opener-policy': 'same-origin',
}


def call_wsgi(wsgi, method, path, *, query='', body=b'', headers=None, remote_addr='127.0.0.1'):
    hdrs = headers or {}
    env = {
        'REQUEST_METHOD': method,
        'PATH_INFO': path,
        'QUERY_STRING': query,
        'SERVER_NAME': 'console.local',
        'SERVER_PORT': '8445',
        'HTTP_HOST': 'console.local:8445',
        'REMOTE_ADDR': remote_addr,
        'wsgi.url_scheme': 'https',
        'wsgi.input': io.BytesIO(body),
        'CONTENT_LENGTH': str(len(body)),
    }
    for k, v in hdrs.items():
        lk = k.lower()
        if lk == 'content-type':
            env['CONTENT_TYPE'] = v
        elif lk == 'host':
            env['HTTP_HOST'] = v
        else:
            env['HTTP_' + k.upper().replace('-', '_')] = v

    captured = {}

    def start_response(status, response_headers):
        captured['status'] = int(status.split(' ', 1)[0])
        captured['headers'] = [(k.lower(), v) for k, v in response_headers]

    chunks = wsgi(env, start_response)
    raw = b''.join(chunks)
    if hasattr(chunks, 'close'):
        chunks.close()
    header_map = {}
    for k, v in captured['headers']:
        header_map[k] = v
    return captured['status'], header_map, raw


class ConsoleBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state_dir = root / 'state'
        self.console_dir = root / 'console'
        self.state_dir.mkdir()
        self.console_dir.mkdir()

        # Populate a realistic mail.sqlite + audit.sqlite
        self.mail_path = self.state_dir / 'mail.sqlite'
        self.store = delivery.Store(self.mail_path, b'k' * 32)
        self.store.install()
        now_ms = 1_800_000_000_000
        conn = registry.connect(self.mail_path)
        try:
            with conn:
                identity.register(conn, identity.Identity('codex', 'alice'))
                identity.register(conn, identity.Identity('claude', 'bob'))
                identity.allow_peer(conn, 'alice', 'bob')
                identity.issue(conn, 'alice')
                identity.issue(conn, 'bob')
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                self.box = self.store.run(
                    conn, 'alice', 'open', now_ms, key='ck-1',
                    body={'type': 'temporary', 'participants': ['bob']},
                )[1]
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                self.msg = self.store.run(
                    conn, 'alice', 'send', now_ms + 1000, key='idem-1',
                    mailbox=self.box['id'],
                    body={'text': 'hello secretphrase world', 'data': {'type': 'note', 'payload': {'k': 1}}},
                )[1]
        finally:
            conn.close()

        # Populate audit.sqlite
        self.audit_path = self.state_dir / 'audit.sqlite'
        self.audit_store = audit.AuditStore(self.audit_path, level='full')
        self.audit_store.install()
        self.audit_store.record({
            'at': now_ms + 1000,
            'actor': 'alice',
            'credential': 'a' * 16,
            'action': 'send',
            'target': self.box['id'],
            'status': 201,
            'duration_ms': 4,
            'req_bytes': 64,
            'resp_bytes': 128,
            'replayed': 0,
            'result_id': self.msg['id'],
            'body': json.dumps({'text': 'hello secretphrase world'}),
        })

        # Issue an operator token
        self.token_file = root / 'op.token'
        auth.issue_operator(self.console_dir, self.token_file, label='rob')
        self.token = self.token_file.read_text(encoding='ascii').strip()

        self.log_buf = io.StringIO()
        self.logger = ConsoleLogger(stream=self.log_buf)
        self.origin = 'https://console.local:8445'
        self.app = console_app.application(
            state_dir=self.state_dir,
            console_dir=self.console_dir,
            config={'origin': self.origin, 'build': 'test-sha'},
            logger=self.logger,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _assert_security_headers(self, headers):
        for k, expected in REQUIRED_HEADERS.items():
            self.assertEqual(headers.get(k), expected, f'missing or mismatched header {k}')

    def _login(self, app=None, token=None, extra_headers=None):
        target = app or self.app
        tok = self.token if token is None else token
        hdrs = {'Origin': self.origin, 'Content-Type': 'application/json'}
        if extra_headers:
            hdrs.update(extra_headers)
        body = json.dumps({'token': tok}).encode('utf-8')
        return call_wsgi(target, 'POST', '/login', body=body, headers=hdrs)

    def _cookie_from(self, headers):
        sc = headers.get('set-cookie', '')
        return sc.split(';', 1)[0]


class ConsoleHttpTest(ConsoleBase):
    def test_unauthenticated_root_and_api(self):
        st, hdrs, body = call_wsgi(self.app, 'GET', '/')
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs)
        self.assertIn(b'login-view', body)

        st, hdrs, body = call_wsgi(self.app, 'GET', '/api/overview')
        self.assertEqual(st, 401)
        self._assert_security_headers(hdrs)
        self.assertEqual(json.loads(body)['code'], 'unauthorized')

    def test_static_traversal_blocked(self):
        st, hdrs, _ = call_wsgi(self.app, 'GET', '/../../etc/passwd')
        self.assertEqual(st, 404)
        self._assert_security_headers(hdrs)

        st, hdrs, _ = call_wsgi(self.app, 'GET', '/styles.css')
        self.assertEqual(st, 200)
        self.assertIn('text/css', hdrs['content-type'])
        self._assert_security_headers(hdrs)

    def test_bad_token_and_rate_limit(self):
        for _ in range(5):
            st, hdrs, _ = self._login(token='wrong-token')
            self.assertEqual(st, 401)
            self._assert_security_headers(hdrs)
        st, hdrs, body = self._login(token='wrong-token')
        self.assertEqual(st, 429)
        self._assert_security_headers(hdrs)
        self.assertEqual(json.loads(body)['code'], 'rate_limited')

    def test_valid_login_cookie_reuse_logout_and_revoke(self):
        st, hdrs, body = self._login()
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs)
        self.assertEqual(json.loads(body), {'ok': True, 'operator': 'rob'})
        self.assertIn('HttpOnly', hdrs['set-cookie'])
        self.assertIn('SameSite=Strict', hdrs['set-cookie'])
        cookie = self._cookie_from(hdrs)

        # Authenticated request works
        st, hdrs, _ = call_wsgi(self.app, 'GET', '/api/overview', headers={'Cookie': cookie})
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs)

        # Revoke token -> next request fails immediately
        auth.revoke_operator(self.console_dir, self.token_file)
        st, hdrs, _ = call_wsgi(self.app, 'GET', '/api/overview', headers={'Cookie': cookie})
        self.assertEqual(st, 401)
        self._assert_security_headers(hdrs)

        # Logout clears cookie
        st, hdrs, _ = call_wsgi(self.app, 'POST', '/logout', headers={'Origin': self.origin})
        self.assertEqual(st, 200)
        self.assertIn('Max-Age=0', hdrs['set-cookie'])

    def test_cross_origin_post_rejected(self):
        st, hdrs, _ = self._login(extra_headers={'Origin': 'https://evil.example'})
        self.assertEqual(st, 403)
        self._assert_security_headers(hdrs)

        st, hdrs, _ = call_wsgi(self.app, 'POST', '/logout', headers={'Origin': 'https://evil.example'})
        self.assertEqual(st, 403)
        self._assert_security_headers(hdrs)

    def test_tailscale_allowlist(self):
        ts_app = console_app.application(
            state_dir=self.state_dir,
            console_dir=self.console_dir,
            config={'origin': self.origin, 'tailscale_logins': ['rob@example.com']},
            logger=self.logger,
        )
        # Missing header
        st, hdrs, _ = self._login(app=ts_app)
        self.assertEqual(st, 403)
        self._assert_security_headers(hdrs)

        # Wrong user
        st, hdrs, _ = self._login(app=ts_app, extra_headers={'Tailscale-User-Login': 'other@example.com'})
        self.assertEqual(st, 403)

        # Allowed user
        st, hdrs, _ = self._login(app=ts_app, extra_headers={'Tailscale-User-Login': 'rob@example.com'})
        self.assertEqual(st, 200)
        cookie = self._cookie_from(hdrs)

        # API also enforces Tailscale header
        st, _, _ = call_wsgi(ts_app, 'GET', '/api/overview', headers={'Cookie': cookie})
        self.assertEqual(st, 403)
        st, _, _ = call_wsgi(
            ts_app,
            'GET',
            '/api/overview',
            headers={'Cookie': cookie, 'Tailscale-User-Login': 'rob@example.com'},
        )
        self.assertEqual(st, 200)

    def test_all_api_endpoints_and_export(self):
        _, hdrs, _ = self._login()
        cookie = self._cookie_from(hdrs)
        auth_hdr = {'Cookie': cookie}

        endpoints = [
            ('/api/overview', ''),
            ('/api/mailboxes', 'state=active'),
            (f'/api/mailboxes/{self.box["id"]}', ''),
            (f'/api/mailboxes/{self.box["id"]}/messages', ''),
            ('/api/sessions', ''),
            ('/api/grants', ''),
            ('/api/activity', ''),
            ('/api/search', 'q=secretphrase'),
            ('/api/requests', ''),
            ('/api/system', ''),
        ]
        for path, qs in endpoints:
            st, h, body = call_wsgi(self.app, 'GET', path, query=qs, headers=auth_hdr)
            self.assertEqual(st, 200, f'{path} failed with {st}: {body}')
            self._assert_security_headers(h)
            data = json.loads(body)
            self.assertIsInstance(data, dict)
            if path == '/api/system':
                self.assertEqual(data['build'], 'test-sha')
                self.assertIn('cursor_key_present', data)
            if path == '/api/search':
                self.assertEqual(len(data['items']), 1)
            if path == '/api/requests':
                self.assertTrue(data['available'])
                self.assertEqual(len(data['items']), 1)

        # Export returns valid NDJSON
        st, h, body = call_wsgi(self.app, 'GET', f'/api/mailboxes/{self.box["id"]}/export', headers=auth_hdr)
        self.assertEqual(st, 200)
        self._assert_security_headers(h)
        self.assertIn('application/x-ndjson', h['content-type'])
        lines = [json.loads(line) for line in body.decode('utf-8').splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]['record'], 'mailbox')
        self.assertEqual(lines[1]['record'], 'message')

        # Secret search query must NEVER appear in console logs
        logs = self.log_buf.getvalue()
        self.assertNotIn('secretphrase', logs)
        self.assertNotIn(self.token, logs)
        self.assertNotIn(cookie, logs)

    def test_busy_maps_to_503(self):
        _, hdrs, _ = self._login()
        cookie = self._cookie_from(hdrs)
        with mock.patch('a2a.console.queries.get_overview', side_effect=console_db.ConsoleBusyError('timeout')):
            st, h, body = call_wsgi(self.app, 'GET', '/api/overview', headers={'Cookie': cookie})
        self.assertEqual(st, 503)
        self._assert_security_headers(h)
        self.assertEqual(json.loads(body)['code'], 'unavailable')

    def test_dev_reload_only_on_localhost(self):
        # Off by default
        st, _, _ = call_wsgi(self.app, 'GET', '/__reload', headers={'Host': '127.0.0.1:8092'})
        self.assertEqual(st, 404)

        dev_app = console_app.application(
            state_dir=self.state_dir,
            console_dir=self.console_dir,
            config={'dev': True},
            logger=self.logger,
        )
        # Non-localhost rejected
        st, _, _ = call_wsgi(dev_app, 'GET', '/__reload', headers={'Host': 'console.local:8445'})
        self.assertEqual(st, 404)
        # Localhost allowed
        st, h, body = call_wsgi(dev_app, 'GET', '/__reload', headers={'Host': '127.0.0.1:8092'})
        self.assertEqual(st, 200)
        self._assert_security_headers(h)
        self.assertIn('text/event-stream', h['content-type'])
        self.assertIn(b'data: ok', body)

    def test_ui_defaults_drop_retired_theme_keys(self):
        app = console_app.application(
            state_dir=self.state_dir,
            console_dir=self.console_dir,
            config={'origin': self.origin, 'defaults': {'theme': 'crackware', 'marquee': True, 'density': 'compact', 'effects': False}},
            logger=self.logger,
        )
        _, hdrs, _ = self._login(app=app)
        st, _, body = call_wsgi(app, 'GET', '/api/overview', headers={'Cookie': self._cookie_from(hdrs)})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)['defaults'], {'density': 'compact', 'poll_s': 10, 'effects': False, 'music': False})


class ConsoleInviteTest(ConsoleBase):
    """POST /api/invites: the console's one write route, proxied to the mailbox admin API."""

    def setUp(self):
        super().setUp()
        self.stub = StubMailbox()
        self.addCleanup(self.stub.close)
        self.mailbox_token = 'mbtoken-' + 'z' * 40
        self._write_mailbox_token(self.mailbox_token + '\n')
        self.app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url}, logger=self.logger,
        )
        _, hdrs, _ = self._login()
        self.cookie = self._cookie_from(hdrs)

    def _write_mailbox_token(self, text, mode=0o600):
        path = self.console_dir / 'mailbox.token'
        path.write_text(text, encoding='ascii')
        os.chmod(path, mode)

    def _invite(self, body, *, cookie=True, origin=True, app=None, method='POST'):
        hdrs = {'Content-Type': 'application/json'}
        if cookie:
            hdrs['Cookie'] = self.cookie
        if origin:
            hdrs['Origin'] = self.origin if origin is True else origin
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return call_wsgi(app or self.app, method, '/api/invites', body=raw, headers=hdrs)

    def test_invite_requires_cookie_and_origin(self):
        st, h, body = self._invite({'name': 'laptop'}, cookie=False)
        self.assertEqual((st, json.loads(body)['code']), (401, 'unauthorized'))
        self._assert_security_headers(h)
        st, _, body = self._invite({'name': 'laptop'}, origin=False)
        self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'))
        st, _, body = self._invite({'name': 'laptop'}, origin='https://evil.example')
        self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'))
        ts_app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url, 'tailscale_logins': ['rob@example.com']},
            logger=self.logger,
        )
        st, _, _ = self._invite({'name': 'laptop'}, app=ts_app)
        self.assertEqual(st, 403)
        for bad in ({'name': 'laptop', 'admin': True}, {'name': 'bad name'}, {'label': 'x'},
                    {'name': 'laptop', 'label': ''}, b'not json', b''):
            st, _, body = self._invite(bad)
            self.assertEqual((st, json.loads(body)['code']), (400, 'bad_request'), bad)
        st, _, _ = self._invite({'name': 'laptop'}, method='PUT')
        self.assertEqual(st, 405)
        # Other /api/* routes stay GET-only.
        st, _, _ = call_wsgi(self.app, 'POST', '/api/sessions', headers={'Cookie': self.cookie, 'Origin': self.origin})
        self.assertEqual(st, 405)
        self.assertEqual(self.stub.calls, [])

    def test_invite_proxies_to_mailbox_api(self):
        st, h, body = self._invite({'name': 'laptop', 'label': 'codex'})
        self.assertEqual(st, 201, body)
        self._assert_security_headers(h)
        self.assertEqual(json.loads(body), self.stub.payload)
        st2, _, _ = self._invite({'name': 'desk'})
        self.assertEqual(st2, 201)
        first, second = self.stub.calls
        self.assertEqual((first['method'], first['path']), ('POST', '/v1/invites'))
        self.assertEqual(first['authorization'], 'Bearer ' + self.mailbox_token)
        self.assertEqual(first['content_type'], 'application/json')
        self.assertEqual(first['body'], {'name': 'laptop', 'label': 'codex'})
        # No label from the form: the console sends label = name, not the mailbox's caller-agent default.
        self.assertEqual(second['body'], {'name': 'desk', 'label': 'desk'})
        for call in (first, second):
            self.assertRegex(call['key'], r'^[A-Za-z0-9_-]{1,128}$')
        self.assertNotEqual(first['key'], second['key'])

        # Mailbox errors pass through with their code.
        self.stub.status, self.stub.payload = 409, {'code': 'conflict'}
        st, _, body = self._invite({'name': 'laptop'})
        self.assertEqual((st, json.loads(body)), (409, {'code': 'conflict'}))

        logs = self.log_buf.getvalue()
        for secret in (self.mailbox_token, INVITE_URL, 'invitecode-SECRET', first['key']):
            self.assertNotIn(secret, logs)
        self.assertIn('"route":"invite"', logs)
        invites = [json.loads(line) for line in logs.splitlines() if '"route":"invite"' in line]
        self.assertTrue(invites and all(e['operator'] == 'rob' for e in invites), invites)  # who invited, no secrets

    def test_invite_mailbox_auth_failure_is_invites_unavailable(self):
        # A revoked or non-admin console token is a setup problem, not the operator's: 503 like a missing token.
        for status, code in ((401, 'unauthenticated'), (403, 'forbidden')):
            self.stub.status, self.stub.payload = status, {'code': code}
            st, h, body = self._invite({'name': 'laptop'})
            self.assertEqual((st, json.loads(body)), (503, {'code': 'invites_unavailable'}), status)
            self._assert_security_headers(h)
        self.assertEqual(len(self.stub.calls), 2)

    def test_invite_mailbox_unreachable_is_502(self):
        self.stub.close()
        st, h, body = self._invite({'name': 'laptop'})
        self.assertEqual((st, json.loads(body)['code']), (502, 'mailbox_unreachable'))
        self._assert_security_headers(h)
        self.stub = StubMailbox(status=200)
        self.addCleanup(self.stub.close)
        self.stub.payload = 'not-an-object'
        app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url}, logger=self.logger,
        )
        st, _, body = self._invite({'name': 'laptop'}, app=app)
        self.assertEqual((st, json.loads(body)['code']), (502, 'mailbox_unreachable'))

    def test_invite_without_mailbox_token_is_503(self):
        cases = [('missing', None), ('group-readable', 0o640), ('world-readable', 0o644), ('garbage', 'bad token\n')]
        for label, case in cases:
            path = self.console_dir / 'mailbox.token'
            if path.exists():
                path.unlink()
            if isinstance(case, int):
                self._write_mailbox_token(self.mailbox_token + '\n', mode=case)
            elif isinstance(case, str):
                self._write_mailbox_token(case)
            st, h, body = self._invite({'name': 'laptop'})
            self.assertEqual((st, json.loads(body)['code']), (503, 'invites_unavailable'), label)
            self._assert_security_headers(h)
        path.unlink()
        path.symlink_to(self.token_file)
        os.chmod(self.token_file, 0o600)
        st, _, body = self._invite({'name': 'laptop'})
        self.assertEqual(st, 503, 'symlink')
        self.assertEqual(self.stub.calls, [])


class AdminWriteBase(ConsoleBase):
    """A console wired to a stub mailbox with a valid mailbox.token and a logged-in cookie."""

    def setUp(self):
        super().setUp()
        self.stub = StubMailbox(status=204)
        self.addCleanup(self.stub.close)
        self.mailbox_token = 'mbtoken-' + 'q' * 40
        path = self.console_dir / 'mailbox.token'
        path.write_text(self.mailbox_token + '\n', encoding='ascii')
        os.chmod(path, 0o600)
        self.app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url}, logger=self.logger,
        )
        _, hdrs, _ = self._login()
        self.cookie = self._cookie_from(hdrs)

    def _post(self, path, body=b'{}', *, cookie=True, origin=True, ctype='application/json', app=None, method='POST'):
        hdrs = {}
        if ctype:
            hdrs['Content-Type'] = ctype
        if cookie:
            hdrs['Cookie'] = self.cookie
        if origin:
            hdrs['Origin'] = self.origin if origin is True else origin
        return call_wsgi(app or self.app, method, path, body=body, headers=hdrs)


class ConsolePruneTest(AdminWriteBase):
    """POST /api/sessions/{id}/prune and /api/sessions/prune-dead: proxied like /api/invites."""

    def test_prune_routes_check_tailscale_cookie_origin_and_body_first(self):
        ts_app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url, 'tailscale_logins': ['rob@example.com']},
            logger=self.logger,
        )
        for path in ('/api/sessions/old/prune', '/api/sessions/prune-dead'):
            st, h, body = self._post(path, app=ts_app)
            self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'), path)
            st, h, body = self._post(path, cookie=False)
            self.assertEqual((st, json.loads(body)['code']), (401, 'unauthorized'), path)
            self._assert_security_headers(h)
            for origin in (False, 'https://evil.example'):
                st, _, body = self._post(path, origin=origin)
                self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'), (path, origin))
            for ctype, raw in (('text/plain', b'{}'), (None, b'{}'), ('application/json', b'{"x":1}'),
                               ('application/json', b'not json'), ('application/json', b'[]')):
                st, _, body = self._post(path, raw, ctype=ctype)
                self.assertEqual((st, json.loads(body)['code']), (400, 'bad_request'), (path, ctype, raw))
            st, _, _ = self._post(path, method='GET')
            self.assertEqual(st, 405, path)
        for bad in ('/api/sessions/bad%20id/prune', '/api/sessions/a.b/prune'):
            st, _, body = self._post(bad)
            self.assertEqual((st, json.loads(body)['code']), (400, 'bad_request'), bad)
        self.assertEqual(self.stub.calls, [])

    def test_prune_session_proxies_delete(self):
        st, h, body = self._post('/api/sessions/old-laptop/prune')
        self.assertEqual((st, json.loads(body)), (200, {'pruned': ['old-laptop']}))
        self._assert_security_headers(h)
        call, = self.stub.calls
        self.assertEqual((call['method'], call['path'], call['body']), ('DELETE', '/v1/sessions/old-laptop', None))
        self.assertEqual(call['authorization'], 'Bearer ' + self.mailbox_token)
        self.assertIsNone(call['key'])
        for status, code in ((409, 'session_active'), (404, 'not_found'), (400, 'invalid_request')):
            self.stub.status, self.stub.payload = status, {'code': code}
            st, _, body = self._post('/api/sessions/old-laptop/prune')
            self.assertEqual((st, json.loads(body)), (status, {'code': code}))

    def test_prune_dead_proxies_bulk_prune(self):
        self.stub.status, self.stub.payload = 200, {'pruned': ['a1', 'b2']}
        st, h, body = self._post('/api/sessions/prune-dead')
        self.assertEqual((st, json.loads(body)), (200, {'pruned': ['a1', 'b2']}))
        self._assert_security_headers(h)
        call, = self.stub.calls
        self.assertEqual((call['method'], call['path'], call['body']), ('POST', '/v1/sessions/prune', {}))
        self.assertEqual(call['content_type'], 'application/json')
        self.assertEqual(call['authorization'], 'Bearer ' + self.mailbox_token)

    def test_prune_admin_failures_map_to_admin_unavailable(self):
        for path in ('/api/sessions/old/prune', '/api/sessions/prune-dead'):
            for status, code in ((401, 'unauthenticated'), (403, 'forbidden')):
                self.stub.status, self.stub.payload = status, {'code': code}
                st, h, body = self._post(path)
                self.assertEqual((st, json.loads(body)), (503, {'code': 'admin_unavailable'}), (path, status))
                self._assert_security_headers(h)
        (self.console_dir / 'mailbox.token').unlink()
        calls = len(self.stub.calls)
        for path in ('/api/sessions/old/prune', '/api/sessions/prune-dead'):
            st, _, body = self._post(path)
            self.assertEqual((st, json.loads(body)['code']), (503, 'admin_unavailable'), path)
        self.assertEqual(len(self.stub.calls), calls)
        self.stub.close()
        self._write_token()
        for path in ('/api/sessions/old/prune', '/api/sessions/prune-dead'):
            st, _, body = self._post(path)
            self.assertEqual((st, json.loads(body)['code']), (502, 'mailbox_unreachable'), path)
        logs = self.log_buf.getvalue()
        self.assertNotIn(self.mailbox_token, logs)
        routes = {json.loads(line).get('route') for line in logs.splitlines()}
        self.assertTrue({'prune_session', 'prune_dead'} <= routes, routes)

    def _write_token(self):
        path = self.console_dir / 'mailbox.token'
        path.write_text(self.mailbox_token + '\n', encoding='ascii')
        os.chmod(path, 0o600)


class ConsoleFlushTest(AdminWriteBase):
    """POST /api/flush: proxied to POST /v1/admin/flush with the same gate as the other admin writes."""

    def test_flush_gate_order(self):
        ts_app = console_app.application(
            state_dir=self.state_dir, console_dir=self.console_dir,
            config={'origin': self.origin, 'mailbox_url': self.stub.url, 'tailscale_logins': ['rob@example.com']},
            logger=self.logger,
        )
        good = b'{"confirm":"FLUSH"}'
        self.assertEqual(self._post('/api/flush', good, method='GET')[0], 405)
        st, _, body = self._post('/api/flush', good, app=ts_app)
        self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'))
        st, h, body = self._post('/api/flush', good, cookie=False)
        self.assertEqual((st, json.loads(body)['code']), (401, 'unauthorized'))
        self._assert_security_headers(h)
        for origin in (False, 'https://evil.example'):
            st, _, body = self._post('/api/flush', good, origin=origin)
            self.assertEqual((st, json.loads(body)['code']), (403, 'forbidden'), origin)
        for ctype, raw in (('text/plain', good), ('application/json', b'{}'), ('application/json', b'{"confirm":"flush"}'),
                           ('application/json', b'{"confirm":"FLUSH","x":1}'), ('application/json', b'not json'), (None, good)):
            st, _, body = self._post('/api/flush', raw, ctype=ctype)
            self.assertEqual((st, json.loads(body)['code']), (400, 'bad_request'), (ctype, raw))
        self.assertEqual(self.stub.calls, [])

    def test_flush_forwards_confirm_body(self):
        counts = {'flushed': True, 'sessions': 4, 'mailboxes': 2, 'messages': 9}
        self.stub.status, self.stub.payload = 200, counts
        st, h, body = self._post('/api/flush', b'{"confirm":"FLUSH"}')
        self.assertEqual((st, json.loads(body)), (200, counts))
        self._assert_security_headers(h)
        call, = self.stub.calls
        self.assertEqual((call['method'], call['path'], call['body']), ('POST', '/v1/admin/flush', {'confirm': 'FLUSH'}))
        with mock.patch.object(console_app, '_call_mailbox', return_value=(200, counts)) as proxied:
            self._post('/api/flush', b'{"confirm":"FLUSH"}')
        self.assertEqual(proxied.call_args.kwargs['timeout'], 30)  # flush only; others keep the 5 s default
        self.assertEqual(call['authorization'], 'Bearer ' + self.mailbox_token)
        self.assertEqual(call['content_type'], 'application/json')
        logs = self.log_buf.getvalue()
        self.assertNotIn(self.mailbox_token, logs)
        self.assertIn('"route":"flush"', logs)

    def test_flush_without_token_or_admin_is_503(self):
        for status, code in ((401, 'unauthenticated'), (403, 'forbidden')):
            self.stub.status, self.stub.payload = status, {'code': code}
            st, _, body = self._post('/api/flush', b'{"confirm":"FLUSH"}')
            self.assertEqual((st, json.loads(body)), (503, {'code': 'admin_unavailable'}), status)
        calls = len(self.stub.calls)
        (self.console_dir / 'mailbox.token').unlink()
        st, h, body = self._post('/api/flush', b'{"confirm":"FLUSH"}')
        self.assertEqual((st, json.loads(body)['code']), (503, 'admin_unavailable'))
        self._assert_security_headers(h)
        self.assertEqual(len(self.stub.calls), calls)


if __name__ == '__main__':
    unittest.main()
