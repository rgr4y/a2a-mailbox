from contextlib import closing
from pathlib import Path
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from a2a import identity, registry
from test_plugin import mailbox_server

REPO = Path(__file__).resolve().parents[1]
STUB = '''#!/bin/sh
case "$1 $2" in
  "plugin update"|"marketplace update") ;;
  "plugin install")
    dest="$CLAUDE_CONFIG_DIR/plugins/cache/a2a-local/a2a-mailbox/0.3.0"
    mkdir -p "$dest" && cp -R "$STUB_PLUGIN/." "$dest/"
    printf '{"version":2,"plugins":{"a2a-mailbox@a2a-local":[{"scope":"user","installPath":"%s","version":"%s"}]}}' \\
      "$dest" "${STUB_VERSION:-0.3.0}" > "$CLAUDE_CONFIG_DIR/plugins/installed_plugins.json" ;;
esac
exit 0
'''


def invite(root, session):
    with closing(registry.connect(root / 'server.sqlite')) as db, db:
        identity.register(db,identity.Identity('tester',session))
        return identity.create_invite(db,session,4102444800000)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        stub = self.bin / 'claude'
        stub.write_text(STUB)
        stub.chmod(0o755)

    def run_install(self, url, path=None, **extra):
        env = {'PATH':path or f'{self.bin}:{os.environ["PATH"]}','HOME':str(self.home),
               'CLAUDE_CONFIG_DIR':str(self.home/'claude'),'A2A_CONFIG_DIR':str(self.home/'config'),
               'A2A_ALLOW_LOOPBACK_TEST':'1','STUB_PLUGIN':str(REPO/'plugin/a2a-mailbox'),**extra}
        return subprocess.run(['sh',str(REPO/'install.sh'),'--join',url],capture_output=True,text=True,env=env)

    def test_install_join_end_to_end(self):
        with mailbox_server() as (root, token, origin, audit):
            code = invite(root,'one')
            done = self.run_install(f'{origin}/#{code}')
            out = done.stdout+done.stderr
            self.assertEqual(done.returncode,0,out)
            self.assertIn('ready',done.stdout)
            token_file = self.home / 'config' / 'default.token'
            self.assertEqual(token_file.stat().st_mode & 0o777,0o600)
            self.assertNotIn(token_file.read_text(),out)
            self.assertNotIn(code,out)

    def test_install_ignores_stale_cache_bridge(self):
        stale = self.home / 'claude/plugins/cache/other/a2a-mailbox/0.10.0'
        stale.mkdir(parents=True)
        (stale / 'bridge.py').write_text('import sys\nsys.exit(1)\n')
        with mailbox_server() as (root, token, origin, audit):
            done = self.run_install(f'{origin}/#{invite(root,"one")}')
            self.assertEqual(done.returncode,0,done.stdout+done.stderr)

    def test_install_requires_claude(self):
        done = self.run_install('http://127.0.0.1:1/#x',path='/usr/bin:/bin')
        self.assertIsNone(shutil.which('claude',path='/usr/bin:/bin'))
        self.assertEqual(done.returncode,1)
        self.assertIn('install Claude Code first',done.stdout+done.stderr)

    def test_install_rerun_keeps_existing_profile(self):
        with mailbox_server() as (root, token, origin, audit):
            self.assertEqual(self.run_install(f'{origin}/#{invite(root,"one")}').returncode,0)
            second = invite(root,'two')
            done = self.run_install(f'{origin}/#{second}')
            self.assertEqual(done.returncode,1)
            self.assertIn('profile_exists',done.stdout+done.stderr)
            self.assertNotIn(second,done.stdout+done.stderr)
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                self.assertIsNotNone(identity.redeem_invite(db,second,0))

    def test_install_rejects_old_plugin_version(self):
        with mailbox_server() as (root, token, origin, audit):
            code = invite(root,'one')
            before = list(audit)
            done = self.run_install(f'{origin}/#{code}',STUB_VERSION='0.2.1')
            out = done.stdout+done.stderr
            self.assertEqual(done.returncode,1,out)
            self.assertIn('older than 0.3.0',out)
            self.assertIn('claude plugin update a2a-mailbox@a2a-local',out)
            self.assertNotIn(code,out)
            self.assertEqual(audit,before)
            with closing(registry.connect(root / 'server.sqlite')) as db, db:
                self.assertIsNotNone(identity.redeem_invite(db,code,0))


if __name__ == '__main__':
    unittest.main()
