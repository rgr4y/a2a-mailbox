from pathlib import Path
from tempfile import TemporaryDirectory
import os
import subprocess
import unittest
from uuid import uuid4

LAUNCHER = Path(__file__).resolve().parents[1] / 'review/launch-in-worktree.sh'


class LauncherTest(unittest.TestCase):
    def test_launch_passes_full_prompt_and_refuses_wrong_head(self):
        self.assertTrue(LAUNCHER.exists(),'pinned launcher not implemented')
        with TemporaryDirectory() as directory:
            root = Path(directory)
            repo, worktree = root/'repo', root/'review workspace'
            subprocess.run(['git','init','-q',repo],check=True)
            subprocess.run(['git','-C',repo,'-c','user.name=A','-c','user.email=a@example.invalid',
                            'commit','--allow-empty','-qm','fixture'],check=True)
            sha = subprocess.check_output(['git','-C',repo,'rev-parse','HEAD'],text=True).strip()
            subprocess.run(['git','-C',repo,'worktree','add','--detach','-q',worktree,sha],check=True)
            prompt = root/'prompt.txt'
            prompt.write_text('Full review prompt\nWith lines.\n')
            claude = root/'claude'
            claude.write_text('#!/bin/sh\nprintf "%s\\n" "$A2A_CLAUDE_SESSION" "$@"\n')
            claude.chmod(0o700)
            session = str(uuid4())
            env = {**os.environ,'CLAUDE_BIN':str(claude)}
            for expected in ('0'*40,sha):
                result = subprocess.run([LAUNCHER,worktree,expected,session,prompt],env=env,
                                        capture_output=True,text=True)
                if expected != sha:
                    self.assertNotEqual(result.returncode,0)
                    self.assertEqual(result.stdout,'')
                else:
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertEqual(result.stdout, f'{session}\n--session-id\n{session}\n--\nFull review prompt\nWith lines.\n\n')
