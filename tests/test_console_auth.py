import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from a2a.console import __main__ as cli
from a2a.console import auth
from a2a.console.log import ConsoleLogger


class ConsoleAuthCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / 'console'
        self.tokens = Path(tmp.name)

    def issue(self, name='op.token', label='rob'):
        path = self.tokens / name
        auth.issue_operator(self.dir, path, label)
        return path, path.read_text().strip()


class IssueRevokeTest(ConsoleAuthCase):
    def test_issue_writes_0600_token_digest_only_and_session_key(self):
        path, token = self.issue()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        raw = (self.dir / 'operators.json').read_text()
        self.assertNotIn(token, raw)
        [op] = json.loads(raw)
        self.assertEqual(op['digest'], auth._digest(token))
        self.assertEqual(op['label'], 'rob')
        self.assertIn('created', op)
        key = self.dir / 'session.key'
        self.assertEqual(len(key.read_bytes()), 32)
        self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)

    def test_issue_refuses_existing_file(self):
        path, _ = self.issue()
        with self.assertRaises(FileExistsError):
            auth.issue_operator(self.dir, path)

    def test_session_key_is_stable(self):
        self.issue('a')
        first = (self.dir / 'session.key').read_bytes()
        self.issue('b')
        self.assertEqual(first, (self.dir / 'session.key').read_bytes())

    def test_revoke_removes_only_matching_digest(self):
        a, _ = self.issue('a', 'a')
        b, tb = self.issue('b', 'b')
        auth.revoke_operator(self.dir, a)
        [op] = auth.load_operators(self.dir)
        self.assertEqual(op['label'], 'b')
        self.assertIsNotNone(auth.verify_token(self.dir, tb))

    def test_revoke_unknown_raises(self):
        a, _ = self.issue('a')
        auth.revoke_operator(self.dir, a)
        with self.assertRaises(ValueError):
            auth.revoke_operator(self.dir, a)

    def test_verify_token(self):
        _, token = self.issue()
        self.assertEqual(auth.verify_token(self.dir, token)['label'], 'rob')
        self.assertIsNone(auth.verify_token(self.dir, token + 'x'))

    def test_cli(self):
        path = self.tokens / 'cli.token'
        self.assertEqual(cli.main(['issue', str(path), '--label', 'x', '--dir', str(self.dir)]), 0)
        self.assertEqual(auth.load_operators(self.dir)[0]['label'], 'x')
        self.assertEqual(cli.main(['revoke', str(path), '--dir', str(self.dir)]), 0)
        self.assertEqual(auth.load_operators(self.dir), [])


class CookieTest(ConsoleAuthCase):
    def test_valid_cookie(self):
        _, token = self.issue()
        op = auth.verify_token(self.dir, token)
        value = auth.make_cookie(self.dir, op, now=1000)
        self.assertEqual(auth.verify_cookie(self.dir, value, now=1000 + 100)['label'], 'rob')

    def test_invalid_cookies(self):
        _, token = self.issue()
        value = auth.make_cookie(self.dir, auth.verify_token(self.dir, token), now=1000)
        payload, sig = value.split('.')
        for bad, reason in [('garbage', 'malformed'), (payload + '.' + '0' * 64, 'bad_signature'),
                            ('x' + payload + '.' + sig, 'bad_signature')]:
            with self.assertRaises(auth.CookieError) as ctx:
                auth.verify_cookie(self.dir, bad, now=1000)
            self.assertEqual(str(ctx.exception), reason)

    def test_expired_at_12h(self):
        _, token = self.issue()
        value = auth.make_cookie(self.dir, auth.verify_token(self.dir, token), now=1000)
        auth.verify_cookie(self.dir, value, now=1000 + 12 * 3600 - 1)
        with self.assertRaises(auth.CookieError) as ctx:
            auth.verify_cookie(self.dir, value, now=1000 + 12 * 3600)
        self.assertEqual(str(ctx.exception), 'expired')

    def test_revoked_operator_rejects_existing_cookie(self):
        path, token = self.issue()
        value = auth.make_cookie(self.dir, auth.verify_token(self.dir, token), now=1000)
        auth.revoke_operator(self.dir, path)
        with self.assertRaises(auth.CookieError) as ctx:
            auth.verify_cookie(self.dir, value, now=1001)
        self.assertEqual(str(ctx.exception), 'revoked')

    def test_cookie_attributes(self):
        for header in (auth.set_cookie_header('v'), auth.clear_cookie()):
            for attr in ('HttpOnly', 'Secure', 'SameSite=Strict', 'Path=/'):
                self.assertIn(attr, header)
        self.assertIn('Max-Age=0', auth.clear_cookie())


class RequestChecksTest(unittest.TestCase):
    def test_tailscale_logins(self):
        allowed = auth.parse_logins('rob@example.com, ann@example.com')
        self.assertTrue(auth.check_tailscale_login({'HTTP_TAILSCALE_USER_LOGIN': 'ann@example.com'}, allowed))
        self.assertFalse(auth.check_tailscale_login({'HTTP_TAILSCALE_USER_LOGIN': 'eve@example.com'}, allowed))
        self.assertFalse(auth.check_tailscale_login({}, allowed))
        self.assertTrue(auth.check_tailscale_login({}, auth.parse_logins('')))

    def test_origin(self):
        expected = 'https://console.example'
        self.assertTrue(auth.check_origin({'HTTP_ORIGIN': expected}, expected))
        self.assertFalse(auth.check_origin({'HTTP_ORIGIN': 'https://evil.example'}, expected))
        self.assertFalse(auth.check_origin({}, expected))


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class RateLimitTest(unittest.TestCase):
    def limiter(self, trust):
        self.clock = FakeClock()
        return auth.LoginRateLimiter(trust_tailscale_headers=trust, clock=self.clock)

    def test_per_client_limit_by_remote_addr(self):
        rl = self.limiter(False)
        env = {'REMOTE_ADDR': '1.1.1.1', 'HTTP_TAILSCALE_USER_LOGIN': 'a'}
        self.assertEqual([rl.allow(env) for _ in range(6)], [True] * 5 + [False])
        self.assertTrue(rl.allow({'REMOTE_ADDR': '2.2.2.2'}))
        self.clock.now = 61
        self.assertTrue(rl.allow(env))

    def test_header_ignored_without_trust(self):
        rl = self.limiter(False)
        for i in range(5):
            rl.allow({'REMOTE_ADDR': '1.1.1.1', 'HTTP_TAILSCALE_USER_LOGIN': f'u{i}'})
        self.assertFalse(rl.allow({'REMOTE_ADDR': '1.1.1.1', 'HTTP_TAILSCALE_USER_LOGIN': 'fresh'}))

    def test_per_client_limit_by_tailscale_login(self):
        rl = self.limiter(True)
        a = {'REMOTE_ADDR': '1.1.1.1', 'HTTP_TAILSCALE_USER_LOGIN': 'a'}
        self.assertEqual([rl.allow(a) for _ in range(6)], [True] * 5 + [False])
        self.assertTrue(rl.allow({'REMOTE_ADDR': '1.1.1.1', 'HTTP_TAILSCALE_USER_LOGIN': 'b'}))

    def test_global_cap(self):
        for trust in (False, True):
            rl = self.limiter(trust)
            results = [rl.allow({'REMOTE_ADDR': f'10.0.0.{i}', 'HTTP_TAILSCALE_USER_LOGIN': f'u{i}'})
                       for i in range(21)]
            self.assertEqual(results, [True] * 20 + [False])
            self.clock.now = 61
            self.assertTrue(rl.allow({'REMOTE_ADDR': '10.0.0.99', 'HTTP_TAILSCALE_USER_LOGIN': 'z'}))


class LoggerTest(ConsoleAuthCase):
    def test_never_emits_secrets_or_query_text(self):
        _, token = self.issue()
        cookie = auth.make_cookie(self.dir, auth.verify_token(self.dir, token), now=1)
        key = (self.dir / 'session.key').read_bytes().hex()
        out = io.StringIO()
        log = ConsoleLogger(stream=out)
        log.log('request', operator='rob', route='/api/messages', method='GET', status=200, rows=3,
                duration_ms=4.2, mailbox_id='m1', state='queued', has_query=True, limit=50,
                q='hunter2-secret', token=token, cookie=cookie, session_key=key, body='dear diary',
                query_string='q=hunter2-secret', slow_sql=[{'name': 'list', 'ms': 30}])
        log.log('cookie_rejected', reason='expired')
        try:
            raise RuntimeError('q=hunter2-secret ' + token)
        except RuntimeError as exc:
            log.exception(exc, route='/api/messages')
        text = out.getvalue()
        for secret in ('hunter2', token, cookie, key, 'diary', 'query_string'):
            self.assertNotIn(secret, text)
        lines = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]['mailbox_id'], 'm1')
        self.assertTrue(lines[0]['has_query'])
        self.assertEqual(lines[2]['exception'], 'RuntimeError')
        self.assertEqual(lines[1]['reason'], 'expired')


if __name__ == '__main__':
    unittest.main()
