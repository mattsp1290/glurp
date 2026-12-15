"""Exercise the public CLI against disposable archive and repository fixtures."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / 'scripts' / 'insights.py'


class InsightsTest(unittest.TestCase):
    def test_collection_requires_ssh(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = dict(os.environ, PATH=temp + os.pathsep + os.defpath,
                       XDG_CONFIG_HOME=temp, XDG_DATA_HOME=temp,
                       GLURP_BIN=str(root / 'glurp'), CALLS=str(root / 'calls'))
            for name, body in [('ssh', 'exit "$PROBE"'),
                               ('glurp', 'echo "$*" >> "$CALLS"')]:
                exe = root / name
                exe.write_text('#!/bin/sh\n' + body + '\n')
                exe.chmod(0o700)
            cmd = ['sh', HERE.parent / 'scripts' / 'collect.sh']
            failed = subprocess.run(cmd, env=dict(env, PROBE='1'), capture_output=True)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse((root / 'calls').exists())
            subprocess.run(cmd, env=dict(env, PROBE='0'), check=True)
            self.assertEqual((root / 'calls').read_text().splitlines(),
                             ['host add source localhost',
                              'glurp source --harness codex --harness claude --harness pi'])

    def test_join_and_privacy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'hosts' / 'PRIVATE_CANARY' / 'codex' / 'sessions'
            source.mkdir(parents=True)
            for name in ('one', 'two'):
                shutil.copyfile(HERE / 'fixtures/chat.jsonl', source / (name + '.jsonl'))
            for harness, filename in [('claude','claude.jsonl'), ('pi','pi.jsonl'),
                                      ('opencode','opencode.json')]:
                directory = source.parent.parent / harness
                directory.mkdir()
                shutil.copyfile(HERE / 'fixtures' / filename, directory / filename)
            repo = root / 'repo'
            subprocess.run(['git', 'init', '-q', repo], check=True)
            git = ['git', '-C', repo]
            doc = repo / 'KNOWN_ISSUES.md'
            doc.write_text('Cannot resume after a permission denied error. PRIVATE_CANARY')
            subprocess.run(git + ['add', '.'], check=True)
            for msg in (HERE / 'fixtures/history.txt').read_text().splitlines():
                subprocess.run(git + ['-c', 'user.name=Fixture', '-c', 'user.email=fixture.invalid',
                                      'commit', '-q', '--allow-empty', '-m', msg], check=True)
            cmd = [sys.executable, '-IS', SCRIPT, '--offline', '--archive', root, '--repo', 'crew=' + str(repo)]
            output = subprocess.check_output(cmd, text=True)
            self.assertEqual(output, subprocess.check_output(cmd, text=True))
            self.assertNotIn(str(root), output)
            self.assertNotIn('PRIVATE_CANARY', output)
            result = json.loads(output)
            self.assertEqual(result['counts']['sessions'], 5)
            self.assertEqual(result['counts']['commits'], 2)
            pairs = {(r['repo'], r['signal']) for r in result['evidence']}
            self.assertTrue({('beans', 'permission failure'), ('beans', 'git worktree'),
                             ('glurp', 'log export'), ('switchboard', 'session lookup')} <= pairs)
            rows = {r['signal']: r for r in result['evidence'] if r['repo'] == 'crew'}
            self.assertEqual(rows['resume']['sources']['prompt']['count'], 2)
            self.assertIn('known issue', rows['resume']['repository_refs'])
            self.assertIn('commit', rows['resume']['repository_refs'])
            self.assertEqual(rows['permission failure']['sources']['failure']['count'], 2)
            self.assertIn('command', rows['git status']['sources'])
            self.assertNotIn('terminal resize', rows)


if __name__ == '__main__':
    unittest.main()
