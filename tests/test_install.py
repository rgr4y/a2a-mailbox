from pathlib import Path
import json
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from test_plugin import mailbox_server

REPO = Path(__file__).resolve().parents[1]
STUB = '''#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$1 $2" in
  "plugin update"|"marketplace update") ;;
  "plugin install")
    dest="$CLAUDE_CONFIG_DIR/plugins/cache/a2a-local/a2a/0.5.0"
    mkdir -p "$dest" && cp -R "$STUB_PLUGIN/." "$dest/"
    old=""
    [ -z "${STUB_OLD:-}" ] || old=',"a2a-mailbox@a2a-local":[{"scope":"user","installPath":"/nowhere","version":"0.4.1"}]'
    printf '{"version":2,"plugins":{"a2a@a2a-local":[{"scope":"user","installPath":"%s","version":"%s"}]%s}}' \\
      "$dest" "${STUB_VERSION:-0.5.0}" "$old" > "$CLAUDE_CONFIG_DIR/plugins/installed_plugins.json" ;;
esac
exit 0
'''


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
        self.config = self.home / 'config' / 'config.json'

    def run_install(self, *args, path=None, **extra):
        env = {'PATH':path or f'{self.bin}:{os.environ["PATH"]}','HOME':str(self.home),
               'CLAUDE_CONFIG_DIR':str(self.home/'claude'),'A2A_CONFIG_DIR':str(self.home/'config'),
               'A2A_STATE_DIR':str(self.home/'state'),'A2A_ALLOW_LOOPBACK_TEST':'1',
               'STUB_PLUGIN':str(REPO/'plugin/a2a'),'STUB_LOG':str(self.home/'claude.log'),**extra}
        return subprocess.run(['sh',str(REPO/'install.sh'),*args],capture_output=True,text=True,env=env,timeout=60)

    def test_install_join_link_saves_origin_only(self):
        with mailbox_server() as (root, token, origin, audit):
            done = self.run_install('--join',f'{origin}/c/room')
            out = done.stdout+done.stderr
            self.assertEqual(done.returncode,0,out)
            self.assertEqual(json.loads(self.config.read_text()),{'origin':origin})
            self.assertEqual(self.config.stat().st_mode & 0o777,0o600)
            self.assertEqual(sorted(p.name for p in self.config.parent.iterdir()),['config.json'])  # no token file
            self.assertFalse((self.home/'state').exists())  # no session registered
            self.assertNotIn('register',[entry.get('action') for entry in audit])
            self.assertIn(f'ready. In a new Claude Code session run: /a2a:join {origin}/c/room',done.stdout)
            self.assertNotIn('a2a-mailbox@a2a-local',out)
            calls = (self.home/'claude.log').read_text()
            self.assertIn('plugin install a2a@a2a-local -y',calls)
            self.assertIn('plugin update a2a@a2a-local -y',calls)

    def test_install_rerun_and_other_origin(self):
        with mailbox_server() as (root, token, origin, audit):
            self.assertEqual(self.run_install('--join',origin).returncode,0)
            self.assertEqual(self.run_install('--join',origin+'/').returncode,0)  # same origin: fine
            done = self.run_install('--join','https://other.example:8444')
            self.assertEqual(done.returncode,1)
            self.assertIn('origin_mismatch',done.stderr)
            self.assertIn('config.json',done.stderr)
            self.assertEqual(json.loads(self.config.read_text()),{'origin':origin})  # never replaced

    def test_install_unreachable_writes_nothing(self):
        done = self.run_install('--join','http://127.0.0.1:1')
        self.assertEqual(done.returncode,1,done.stdout+done.stderr)
        self.assertIn('unavailable',done.stderr)
        self.assertFalse(self.config.exists())

    def test_install_rejects_bad_arguments(self):
        for args in ((),('--join',),('--join','#room'),('--join','x','y'),('--other','https://a.example')):
            done = self.run_install(*args)
            self.assertEqual(done.returncode,1,args)
            self.assertIn('--join',done.stderr,args)
        done = self.run_install('--join','https://user@a.example/c/Room')
        self.assertEqual(done.returncode,1)
        self.assertIn('invalid_link',done.stderr)
        self.assertFalse(self.config.exists())

    def test_install_ignores_stale_cache_bridge(self):
        stale = self.home / 'claude/plugins/cache/other/a2a/0.10.0'
        stale.mkdir(parents=True)
        (stale / 'bridge.py').write_text('import sys\nsys.exit(1)\n')
        with mailbox_server() as (root, token, origin, audit):
            done = self.run_install('--join',origin)
            self.assertEqual(done.returncode,0,done.stdout+done.stderr)

    def test_install_requires_claude(self):
        done = self.run_install('--join','http://127.0.0.1:1',path='/usr/bin:/bin')
        self.assertIsNone(shutil.which('claude',path='/usr/bin:/bin'))
        self.assertEqual(done.returncode,1)
        self.assertIn('install Claude Code first',done.stdout+done.stderr)

    def test_install_rejects_old_plugin_version(self):
        with mailbox_server() as (root, token, origin, audit):
            before = list(audit)
            done = self.run_install('--join',origin,STUB_VERSION='0.4.1')
            out = done.stdout+done.stderr
            self.assertEqual(done.returncode,1,out)
            self.assertIn('older than 0.5.0',out)
            self.assertIn('claude plugin update a2a@a2a-local',out)
            self.assertEqual(audit,before)
            self.assertFalse(self.config.exists())

    def test_install_names_the_old_plugin(self):
        with mailbox_server() as (root, token, origin, audit):
            done = self.run_install('--join',origin,STUB_OLD='1')
            self.assertEqual(done.returncode,0,done.stdout+done.stderr)
            self.assertIn('claude plugin uninstall a2a-mailbox@a2a-local',done.stdout)


if __name__ == '__main__':
    unittest.main()
