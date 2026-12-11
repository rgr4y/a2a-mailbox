from pathlib import Path
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

REPO = Path(__file__).resolve().parents[1]
ORIGIN = 'https://mb.example:8444'
# Stub docker: records argv (one line per call) and fakes ops/console behaviour.
DOCKER = '''#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$*" in
  *"a2a.console issue /console-init/operator.token"*) echo SECRET > console/operator.token; chmod 644 console/operator.token ;;
  *"a2a.ops session-exists"*) [ -z "${STUB_SESSION_GONE:-}" ] || { echo unknown >&2; exit 4; }
                              [ -z "${STUB_EXISTS_MISMATCH:-}" ] || { echo agent_mismatch >&2; exit 5; } ;;
  *"a2a.ops register"*) [ -z "${STUB_REGISTERED:-}" ] || { echo exists >&2; exit 3; } ;;
  *"a2a.ops admin"*) [ -z "${STUB_AGENT_MISMATCH:-}" ] || { echo agent_mismatch >&2; exit 5; }
                     for a in "$@"; do last=$a; done; echo "admin $last" ;;
  *"a2a.ops issue console /state/"*) all="$*"; f=state/${all##*/}; echo SECRET > "$f"; chmod 644 "$f" ;;
esac
exit 0
'''
# Stub curl: the loopback API answers STUB_HTTP, the public origin STUB_ORIGIN_HTTP.
CURL = '''#!/bin/sh
echo "$*" >> "$STUB_CURL_LOG"
case "$*" in
  *127.0.0.1:8091*) echo "${STUB_HTTP:-401}" ;;
  *) echo "${STUB_ORIGIN_HTTP:-401}" ;;
esac
'''


class HostScriptTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.work = self.root / 'work'
        self.work.mkdir()
        shutil.copy(REPO / 'init.sh', self.work / 'init.sh')
        (self.work / 'state').mkdir()
        for name, body in (('docker', DOCKER), ('curl', CURL)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.log = self.root / 'calls.log'
        self.env = {**os.environ, 'PATH': f'{self.bin}:{os.environ["PATH"]}', 'STUB_LOG': str(self.log),
                    'USER': 'rob', 'A2A_INIT_WAIT': '2', 'STUB_CURL_LOG': str(self.root / 'curl.log')}
        self.env.pop('A2A_PUBLIC_ORIGIN', None)

    def run_script(self, name, *args, env=None):
        return subprocess.run(['sh', str(self.work / name), *args], cwd=self.work, text=True,
                              capture_output=True, env={**self.env, **(env or {})}, timeout=30)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_init_first_run_writes_env_and_prints_block(self):
        res = self.run_script('init.sh', 'https://mb.example:8444')
        self.assertEqual(res.returncode, 0, res.stderr)
        env = (self.work / '.env').read_text()
        self.assertIn('A2A_PUBLIC_ORIGIN=https://mb.example:8444\n', env)
        self.assertIn('COMPOSE_PROFILES=console\n', env)
        self.assertEqual(oct((self.work / 'console').stat().st_mode & 0o777), '0o700')
        for name in ('operator.token', 'mailbox.token'):
            self.assertEqual(oct((self.work / 'console' / name).stat().st_mode & 0o777), '0o600')
        self.assertFalse((self.work / 'state' / 'console.mailbox.token').exists())
        calls = self.calls()
        self.assertIn('compose up -d --build', calls)
        self.assertIn('compose --profile console run --rm -v ./console:/console-init:rw console '
                      'python -m a2a.console issue /console-init/operator.token --dir /console-init --label operator', calls)
        self.assertIn('compose exec -T mailbox python -m a2a.ops register --admin console console', calls)
        self.assertIn('compose exec -T mailbox python -m a2a.ops issue console /state/console.mailbox.token', calls)
        self.assertFalse(any('a2a.ops invite' in c or 'a2a.ops admin' in c for c in calls), calls)
        self.assertEqual(res.stdout.splitlines(), [
            'Connect a Claude session (plugin a2a) to this mailbox:', f'  /a2a:join {ORIGIN}',
            'then in any session:', '  /a2a:channel',
            'No plugin yet? On that machine run:',
            f"  curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join '{ORIGIN}'",
            'Console: https://mb.example:8445/  (token: ./console/operator.token)'])
        self.assertEqual([line for line in res.stderr.splitlines() if line.startswith('init.sh: [')],
                         [f'init.sh: [{n}/5] ' + step for n, step in enumerate((
                             'configuring .env (origin https://mb.example:8444)', 'creating state/ and console/ (0700)',
                             'starting the stack (docker compose up -d --build)', 'console operator token',
                             'console mailbox token'), 1)])
        self.assertNotIn('SECRET', res.stdout + res.stderr)

    def test_init_requires_origin_first_time(self):
        res = self.run_script('init.sh')
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('origin', res.stderr.lower())
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.work / '.env').exists())

    def test_init_rejects_bad_origin(self):
        res = self.run_script('init.sh', 'mb.example:8444')
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('http', res.stderr)
        self.assertEqual(self.calls(), [])

    def test_init_rejects_http_origin(self):
        res = self.run_script('init.sh', 'http://mb.example:8444')
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('https://', res.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.work / '.env').exists())

    def test_init_fails_when_api_never_comes_up(self):
        res = self.run_script('init.sh', 'https://mb.example:8444', env={'STUB_HTTP': '000', 'A2A_INIT_WAIT': '1'})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('did not answer', res.stderr)

    def test_init_rerun_keeps_tokens(self):
        self.run_script('init.sh', 'https://mb.example:8444')
        token = (self.work / 'console' / 'operator.token').read_text()
        (self.work / 'console' / 'operator.token').write_text('KEEP\n')
        (self.work / 'console' / 'operator.token').chmod(0o600)
        self.log.write_text('')
        res = self.run_script('init.sh')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.work / 'console' / 'operator.token').read_text(), 'KEEP\n')
        self.assertNotEqual(token, 'KEEP\n')
        calls = self.calls()
        self.assertFalse(any('a2a.console issue' in c or 'a2a.ops issue' in c or 'a2a.ops register' in c for c in calls))
        self.assertIn('compose exec -T mailbox python -m a2a.ops session-exists --agent console console', calls)
        self.assertFalse(any('a2a.ops invite' in c for c in calls))
        self.assertIn(f'  /a2a:join {ORIGIN}', res.stdout.splitlines())  # origin from .env

    def test_init_defaults_uid_gid_to_state_owner(self):
        # GNU stat answers -c; BSD/macOS stat rejects it and answers -f.
        for flag in ('-c', '-f'):
            (self.bin / 'stat').write_text(f'#!/bin/sh\n[ "$1" = {flag} ] || exit 1\necho "1234 5678"\n')
            (self.bin / 'stat').chmod(0o755)
            (self.work / '.env').unlink(missing_ok=True)
            res = self.run_script('init.sh', 'https://mb.example:8444')
            self.assertEqual(res.returncode, 0, res.stderr)
            env = (self.work / '.env').read_text()
            self.assertIn('A2A_UID=1234\n', env, flag)
            self.assertIn('A2A_GID=5678\n', env, flag)
            self.assertEqual(res.stderr.count('owner of state/'), 1, res.stderr)
        res = self.run_script('init.sh')  # .env already has them: kept, no notice
        self.assertIn('A2A_UID=1234\n', (self.work / '.env').read_text())
        self.assertNotIn('owner of state/', res.stderr)

    def test_init_root_owned_state_keeps_own_uid_and_warns(self):
        (self.bin / 'stat').write_text('#!/bin/sh\necho "0 0"\n')
        (self.bin / 'stat').chmod(0o755)
        res = self.run_script('init.sh', 'https://mb.example:8444')
        self.assertEqual(res.returncode, 0, res.stderr)
        env = (self.work / '.env').read_text()
        self.assertIn(f'A2A_UID={os.getuid()}\n', env)
        self.assertIn(f'A2A_GID={os.getgid()}\n', env)
        self.assertIn('warning', res.stderr)
        self.assertIn('root', res.stderr)

    def test_init_chmod_failure_names_owner(self):
        (self.bin / 'stat').write_text('#!/bin/sh\necho "1234 5678"\n')
        (self.bin / 'chmod').write_text('#!/bin/sh\ncase "$*" in "700 state console") exit 1 ;; esac\nexec /bin/chmod "$@"\n')
        for name in ('stat', 'chmod'):
            (self.bin / name).chmod(0o755)
        res = self.run_script('init.sh', 'https://mb.example:8444')
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('state/', res.stderr)
        self.assertIn('1234', res.stderr)
        self.assertIn(f'uid {os.getuid()}', res.stderr)
        self.assertNotIn('compose up', ' '.join(self.calls()))

    def test_init_warns_when_origin_unreachable(self):
        res = self.run_script('init.sh', 'https://mb.example:8444')
        self.assertNotIn('warning', res.stderr)
        probes = (self.root / 'curl.log').read_text()
        self.assertIn('-s -m 3', probes)
        self.assertIn('https://mb.example:8444/v1/session', probes)
        res = self.run_script('init.sh', env={'STUB_ORIGIN_HTTP': '000'})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('warning', res.stderr)
        self.assertIn('https://mb.example:8444', res.stderr)
        self.assertIn('tailscale serve', res.stderr)
        self.assertIn(f'  /a2a:join {ORIGIN}', res.stdout.splitlines())

    def test_init_reissues_console_token_when_session_is_gone(self):
        self.run_script('init.sh', 'https://mb.example:8444')
        token = self.work / 'console' / 'mailbox.token'
        token.write_text('STALE\n')
        token.chmod(0o600)
        self.log.write_text('')
        res = self.run_script('init.sh', env={'STUB_SESSION_GONE': '1'})
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.calls()
        exists = 'compose exec -T mailbox python -m a2a.ops session-exists --agent console console'
        register = 'compose exec -T mailbox python -m a2a.ops register --admin console console'
        issue = 'compose exec -T mailbox python -m a2a.ops issue console /state/console.mailbox.token'
        self.assertIn(exists, calls)
        self.assertLess(calls.index(exists), calls.index(register))
        self.assertLess(calls.index(register), calls.index(issue))
        self.assertEqual(token.read_text(), 'SECRET\n')
        self.assertEqual(token.stat().st_mode & 0o777, 0o600)
        self.assertIn('console session is gone', res.stderr)

    def test_init_rejects_extra_arguments_and_admin_session(self):
        for args in (['https://a.example', 'master'], ['--admin-session', 'laptop'], ['--admin-session', 'x', 'https://a.example']):
            res = self.run_script('init.sh', *args)
            self.assertNotEqual(res.returncode, 0, args)
            self.assertIn('usage', res.stderr, args)
        self.assertIn('--admin-session is gone', res.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.work / '.env').exists())

    def test_init_promotes_console_registered_before(self):
        res = self.run_script('init.sh', 'https://mb.example:8444', env={'STUB_REGISTERED': '1'})
        self.assertEqual(res.returncode, 0, res.stderr)
        calls = self.calls()
        promote = 'compose exec -T mailbox python -m a2a.ops admin --agent console console'
        self.assertIn(promote, calls)
        self.assertLess(calls.index(promote),
                        calls.index('compose exec -T mailbox python -m a2a.ops issue console /state/console.mailbox.token'))

    def test_init_refuses_to_promote_a_console_it_did_not_create(self):
        res = self.run_script('init.sh', 'https://mb.example:8444', env={'STUB_REGISTERED': '1', 'STUB_AGENT_MISMATCH': '1'})
        self.assertEqual(res.returncode, 1)
        self.assertIn('init.sh did not create', res.stderr)
        calls = self.calls()
        self.assertIn('compose exec -T mailbox python -m a2a.ops admin --agent console console', calls)
        self.assertFalse(any('a2a.ops issue console' in c for c in calls), calls)
        self.assertFalse((self.work / 'console' / 'mailbox.token').exists())


    def test_init_refuses_a_kept_token_whose_console_it_did_not_create(self):
        self.run_script('init.sh', 'https://mb.example:8444')
        token = self.work / 'console' / 'mailbox.token'
        self.log.write_text('')
        res = self.run_script('init.sh', env={'STUB_EXISTS_MISMATCH': '1'})
        self.assertEqual(res.returncode, 1)
        self.assertIn('init.sh did not create', res.stderr)
        self.assertIn('ops revoke-session console', res.stderr)
        self.assertNotIn('kept existing console/mailbox.token', res.stderr + res.stdout)
        self.assertFalse(any('a2a.ops issue console' in c or 'a2a.ops register' in c for c in self.calls()), self.calls())
        self.assertTrue(token.exists())  # left alone: once the squatter is gone, a rerun replaces it

    def test_init_squatter_message_names_a_working_remedy(self):
        res = self.run_script('init.sh', 'https://mb.example:8444', env={'STUB_REGISTERED': '1', 'STUB_AGENT_MISMATCH': '1'})
        self.assertIn('ops revoke-session console', res.stderr)
        self.assertIn('ops prune-session console', res.stderr)

if __name__ == '__main__':
    unittest.main()
