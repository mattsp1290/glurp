"""Exercise the public CLI against disposable archive and repository fixtures."""
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / 'scripts' / 'insights.py'


def fixture_env(**kwargs):
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    return dict(env, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.hooksPath',
                GIT_CONFIG_VALUE_0=os.devnull, **kwargs)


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
            env = fixture_env()
            subprocess.run(['git', 'init', '-q', repo], check=True, env=env)
            git = ['git', '-C', repo]
            doc = repo / 'KNOWN_ISSUES.md'
            doc.write_text('Cannot resume after a permission denied error. PRIVATE_CANARY')
            subprocess.run(git + ['add', '.'], check=True, env=env)
            for msg in (HERE / 'fixtures/history.txt').read_text().splitlines():
                subprocess.run(git + ['-c', 'user.name=Fixture', '-c', 'user.email=fixture.invalid',
                                      'commit', '-q', '--allow-empty', '-m', msg], check=True, env=env)
            cmd = [sys.executable, '-IS', SCRIPT, '--offline', '--archive', root, '--repo', 'crew=' + str(repo)]
            output = subprocess.check_output(cmd, text=True, env=env)
            self.assertEqual(output, subprocess.check_output(cmd, text=True, env=env))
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



class RegressionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = fixture_env(HOME=tmp.name, PATH=tmp.name + os.pathsep + os.defpath)

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target

    def rows(self, path, *records):
        return self.write(path, ''.join(json.dumps(record) + '\n' for record in records))

    def cli(self, *args):
        return subprocess.run([sys.executable, '-IS', SCRIPT, *args], env=self.env,
                              cwd=self.root, capture_output=True, text=True)

    def report(self, *args):
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        return json.loads(result.stdout)

    def archive(self, *args):
        return self.report('--offline', '--archive', self.root, *args)

    def signal(self, report, repo, tag):
        return next(row for row in report['evidence'] if (row['repo'], row['signal']) == (repo, tag))

    def test_fixture_ignores_inherited_git_dir(self):
        decoy = self.root / 'decoy'
        checkout = self.root / 'checkout'
        for path in (decoy, checkout):
            subprocess.run(['git', 'init', '-q', path], check=True, env=self.env)
        with patch.dict(os.environ, GIT_DIR=str(decoy / '.git')):
            actual = subprocess.check_output(
                ['git', '-C', checkout, 'rev-parse', '--absolute-git-dir'],
                text=True, env=fixture_env()).strip()
        self.assertEqual(Path(actual), checkout / '.git')

    def test_recursive_json(self):
        nested = '[' * 200000 + ']' * 200000
        valid = '{"role":"user","content":"crew resume"}'
        self.write('hosts/source/codex/one.jsonl', nested + '\n' + valid)
        self.write('hosts/source/opencode/one.json', nested)
        report = self.archive()
        self.signal(report, 'crew', 'resume')
        self.assertEqual(report['counts']['unrecognized_records'], 1)
        self.assertEqual(report['counts']['unreadable_files'], 1)

    def test_compressed(self):
        try:
            from compression import zstd
        except ImportError:
            self.skipTest('stdlib compression.zstd unavailable')
        path = self.write('hosts/source/codex/one.jsonl.zst', 'broken frame')
        path.with_name('two.jsonl.zst').write_bytes(zstd.compress(b'{"role":"user","content":"crew resume"}'))
        oversized = b'x' * (3 * 1024 * 1024) + b'\n{"role":"user","content":"beans retry"}'
        path.with_name('large.jsonl.zst').write_bytes(zstd.compress(oversized))
        report = self.archive()
        self.signal(report, 'crew', 'resume')
        self.signal(report, 'beans', 'retry')
        self.assertEqual(report['counts']['unreadable_files'], 1)
        self.assertEqual(report['counts']['skipped_oversized'], 1)

    def test_field_types(self):
        parts = [None, {'tool':'bash','state':None}, {'tool':'bash','state':{'input':4}},
                 {'type':'text','text':'crew resume'}]
        self.rows('hosts/source/opencode/one.json', {'messages': [
            None, {'info':None,'parts':False}, {'info':{'role':'user'},'parts':parts}]})
        self.rows('hosts/source/claude/one.jsonl', {'message': {'role':'user','content': [
            None, {'type':'tool_use','name':None}, {'type':'tool_result','is_error':True,'content':5},
            {'type':'tool_result','is_error':True,'content':'beans timeout'}]}})
        report = self.archive()
        self.signal(report, 'crew', 'resume')
        self.signal(report, 'beans', 'timeouts')
        self.assertEqual(report['counts']['sessions'], 2)

    def test_raw_filename(self):
        try:
            self.rows('hosts/source/codex/' + os.fsdecode(b'\xff') + '.jsonl',
                      {'role':'user','content':'crew resume'})
        except OSError as exc:
            if exc.errno in (errno.EILSEQ, errno.EINVAL):
                self.skipTest('filesystem rejects non-UTF-8 filenames')
            raise
        self.signal(self.archive(), 'crew', 'resume')

    def test_raw_filename_rejected(self):
        with patch.object(self, 'rows', side_effect=OSError(errno.EILSEQ, 'invalid filename')):
            with self.assertRaises(unittest.SkipTest):
                self.test_raw_filename()

    def test_private_diagnostic(self):
        for options in [('--archve', 'PRIVATE_CANARY'), ('--native=PRIVATE_CANARY',)]:
            result = self.cli(*options)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn('PRIVATE_CANARY', result.stderr)
            self.assertIn('Invalid arguments', result.stderr)

    def test_command_context(self):
        def call(id_, directory):
            return {'payload':{'type':'function_call', 'name':'exec_command', 'call_id':id_,
                               'arguments':json.dumps({'cmd':'git status','workdir':directory})}}

        def failure(id_, message):
            return {'payload':{'type':'function_call_output','call_id':id_, 'output':message}}

        self.rows('hosts/source/codex/one.jsonl', {'type':'session_meta','payload':{'cwd':'crew'}},
                  call('first','/projects/beans'), {'type':'turn_context','payload':{'cwd':'openpane'}},
                  call('next','/projects/glurp'), {'role':'user','content':'resize'},
                  failure('next','permission denied'), failure('first','timed out'))
        pairs = {(r['repo'],r['signal']) for r in self.archive()['evidence']}
        self.assertEqual(pairs, {('openpane','terminal resize'), ('beans','git status'),
                                 ('glurp','git status'), ('beans','status inspection'), ('glurp','status inspection'),
                                 ('beans','timeouts'), ('glurp','permission failure')})

    def test_shell_outputs(self):
        def call(name, key, **args):
            return {'type':'response_item', 'payload':{'type':'function_call', 'call_id':key,
                    'name':name, 'arguments':json.dumps(args)}}

        def output(key, text):
            return {'payload':{'type':'function_call_output','call_id':key,'output':text}}

        self.rows('hosts/source/codex/one.jsonl',
                  {'type':'session_meta','payload':{'cwd':'/work/crew'}},
                  {'payload':{'type':'custom_tool_call','name':'exec','call_id':'a',
                              'input':"await run('git worktree list')"}},
                  {'payload':{'type':'custom_tool_call_output','call_id':'a',
                              'output':[{'type':'text','text':'Script failed exit code 1 permission denied'}]}},
                  {'payload':{'type':'custom_tool_call','name':'exec','call_id':'ok','input':'run()'}},
                  {'payload':{'type':'custom_tool_call_output','call_id':'ok','output':[
                      {'type':'text','text':'Process exited with code 0'}, {'type':'text','text':'timed out'},
                      {'type':'text','text':json.dumps({'exit_code':0,'output':'timed out'})}]}},
                  call('wait_agent','b'), output('b','timed out'),
                  output('unknown','file not found: timed out'),
                  call('exec_command','c',cmd='git status',workdir='../beans'),
                  output('c','Process running with session ID 42'),
                  call('write_stdin','d',session_id=42,chars=''),
                  output('d','Process exited with code 1\ntimed out'),
                  call('write_stdin','e',session_id=43,chars=''), output('e','timed out'),
                  call('bash','f',command='git status'), output('f','Process exited with code 0\ntimed out'))
        pairs = {(r['repo'],r['signal']) for r in self.archive()['evidence']}
        self.assertEqual(pairs,{('crew','git worktree'),('crew','worktree selection'),
                                ('crew','git status'),('crew','status inspection'),('crew','permission failure'),
                                ('beans','git status'),('beans','status inspection'),('beans','timeouts')})

    def test_nested_poll_owner(self):
        records = [{'type':'session_meta', 'payload':{'cwd':'/work/crew'}}]
        def exchange(key, script, output):
            records.extend([
                {'payload':{'type':'custom_tool_call', 'call_id':key, 'name':'exec', 'input':script}},
                {'payload':{'type':'custom_tool_call_output', 'call_id':key, 'output':output}}])
        launch = 'text(await tools.exec_command({cmd:"git status",workdir:"../beans"}))'
        exchange('launch', launch, json.dumps({'session_id':42, 'output':''}))
        poll = 'text(await tools.write_stdin({session_id:42,chars:""}))'
        exchange('dynamic', poll.replace('42', 'selected'), 'timed out')
        exchange('unknown', poll.replace('42', '7'), 'timed out')
        exchange('multiple', poll + ';' + poll.replace('42', '7'), 'timed out')
        exchange('continued', poll, json.dumps({'session_id':42, 'output':''}))
        exchange('end', poll, json.dumps({'exit_code':1, 'output':'permission denied'}))
        exchange('finished', poll, 'timed out')
        exchange('cell', launch, 'Script running with cell ID g1:2')
        exchange('pollcell', 'text(await tools.wait({cell_id:"g1:2"}))', 'Script failed exit code 1: file not found')
        self.rows('hosts/source/codex/one.jsonl', *records)
        failures = {(r['repo'], r['signal']) for r in self.archive()['evidence']
                    if 'failure' in r['sources']}
        self.assertEqual(failures, {('beans', 'permission failure'), ('beans', 'missing file')})

    def test_explicit_attribution(self):
        records = []
        for key, (cmd, directory, error) in enumerate([
                ('crew resume','/work','crew: permission denied'),
                ('beans doctor','/work/crew','beans: timed out'),
                ('crew status && beans status','/work/glurp','crew beans: permission denied'),
                ('git -C "../beans" status','/work/crew','no such file or directory'),
                ('git -C .. status','/work/beans/subdir','')]):
            records.extend([{'payload':{'type':'function_call','name':'exec_command','call_id':str(key),
                            'arguments':json.dumps(dict(cmd=cmd, workdir=directory))}},
                            {'payload':{'type':'function_call_output','call_id':str(key),'output':error}}])
        self.rows('hosts/source/codex/one.jsonl', *records)
        pairs = {(r['repo'],r['signal']) for r in self.archive()['evidence']}
        self.assertEqual(pairs,{('crew','resume'),('crew','permission failure'),('beans','status inspection'),
                                ('beans','timeouts'),('beans','missing file')})

    def test_agent_prompts(self):
        prompt = {'role':'user','content':'crew resume'}
        self.rows('hosts/source/claude/one.jsonl',dict(prompt,isSidechain=True))
        self.rows('hosts/source/claude/subagents/two.jsonl',prompt)
        self.rows('hosts/source/codex/one.jsonl',
                  {'type':'session_meta','payload':{'source':{'subagent':{}}}},prompt)
        self.rows('hosts/source/codex/two.jsonl',prompt)
        sources = self.signal(self.archive(),'crew','resume')['sources']
        self.assertEqual(sources['prompt']['count'],1)
        self.assertEqual(sources['agent prompt']['count'],3)

    def test_mixed_claude_sidechain(self):
        prompt = {'role':'user', 'content':'crew resume'}
        self.rows('hosts/source/claude/mixed.jsonl', dict(prompt, isSidechain=False),
                  {'role':'assistant', 'isSidechain':True}, dict(prompt, isSidechain=True),
                  {'role':'user', 'content':'crew retry'})
        report = self.archive()
        self.assertEqual(set(self.signal(report, 'crew', 'resume')['sources']), {'prompt', 'agent prompt'})
        self.assertEqual(set(self.signal(report, 'crew', 'retry')['sources']), {'prompt'})

    def test_bounded_inputs(self):
        large = 'x' * (1024 * 1024 + 1)
        self.write('hosts/source/claude/one.jsonl',large + '\n{"role":"user","content":"crew resume"}')
        self.write('hosts/source/opencode/one.json',large * 9)
        report = self.archive()
        self.signal(report,'crew','resume')
        self.assertEqual(report['counts']['skipped_oversized'],2)
        self.assertEqual(report['counts']['sessions'],1)

    def test_malformed_only(self):
        self.write('hosts/source/codex/one.jsonl','invalid\n{\n')
        result = self.cli('--offline','--archive',self.root)
        counts = json.loads(result.stdout)['counts']
        self.assertEqual(counts['sessions'],0)
        self.assertEqual(counts['malformed_files'],1)
        self.assertEqual(counts['unrecognized_records'],2)
        self.assertNotEqual(result.returncode,0)

    def test_extra_alias(self):
        path = self.write('crew/one.prompt.md','resume')
        report = self.report('--offline','--extra',path.parent,'--extra','crew/one.prompt.md')
        self.assertEqual(report['counts']['extra_files'],1)
        self.assertEqual(self.signal(report,'crew','resume')['sources']['extra prompt']['count'],1)

    def commit_docs(self, docs):
        repo = self.root / 'repo'
        subprocess.run(['git', 'init', '-q', repo], env=self.env, check=True)
        for path, body in docs.items():
            self.write('repo/' + path, body)
        git = ['git', '-C', repo]
        subprocess.run(git + ['add', '.'], check=True, env=self.env)
        subprocess.run(git + ['-c', 'user.name=Fixture', '-c', 'user.email=fixture.invalid',
                              'commit', '-qm', 'initial'], check=True, env=self.env)
        self.rows('hosts/source/pi/one.jsonl', {'role':'user', 'content':'crew resume retry'})
        return repo

    def test_oversized_tracked_doc(self):
        repo = self.commit_docs({'docs/a.md':'retry' + ' ' * (1024 * 1024),
                                 'docs/b.md':'resume'})
        report = self.archive('--repo', 'crew=' + str(repo))
        self.assertEqual(report['coverage']['crew']['docs'], 'incomplete')
        self.assertEqual(self.signal(report, 'crew', 'retry')['repository_refs'], {})
        self.assertIn('doc', self.signal(report, 'crew', 'resume')['repository_refs'])

    def test_explicit_checkout_roots(self):
        repo = self.commit_docs({'docs/guide.md':'resume'})
        linked = self.root / 'linked'
        subprocess.run(['git', '-C', repo, 'worktree', 'add', '-q', '--detach', linked],
                       check=True, env=self.env)
        for path, expected in [(repo / 'docs', 'unavailable'), (linked, 'available')]:
            with self.subTest(path=path):
                report = self.archive('--repo', 'crew=' + str(path))
                coverage = report['coverage']['crew']
                self.assertEqual(coverage['history'], expected)
                self.assertEqual(coverage['docs'], expected)
                self.assertEqual(coverage['commits'], int(path == linked))

    def test_partial_clone(self):
        repo = self.root / 'origin'
        clone = self.root / 'copy'
        def git(*args):
            return subprocess.check_output(['git',*args],env=self.env,stderr=subprocess.PIPE)
        git('init','-q',repo)
        self.write('origin/README.md','crew resume')
        git('-C',repo,'add','.')
        git('-C',repo,'-c','user.name=Fixture','-c','user.email=fixture.invalid','commit','-qm','initial')
        git('-C',repo,'config','uploadpack.allowFilter','true')
        git('clone','--filter=blob:none','--no-checkout',repo.as_uri(),clone)
        packs = clone / '.git/objects/pack'
        before = set(packs.iterdir())
        self.rows('hosts/source/pi/one.jsonl',{'role':'user','content':'crew resume'})
        report = self.archive('--repo','crew=' + str(clone))
        self.assertEqual(set(packs.iterdir()),before)
        self.assertEqual(report['coverage']['crew']['docs'],'incomplete')
        self.assertEqual(self.signal(report,'crew','resume')['repository_refs'],{})

    def test_history_reset(self):
        path = self.rows('crew/history.jsonl', {'display':'timeout'},
                         {'workspace':'beans','display':'resume'},
                         *[{'workspace':v,'display':'permission denied'} for v in (None, '', 12)],
                         {'display':'timeout'})
        report = self.report('--offline','--extra',path)
        self.assertEqual([(r['repo'], r['signal']) for r in report['evidence']], [('beans','resume')])

    def test_native_roots(self):
        for key in ('CODEX_HOME','CLAUDE_CONFIG_DIR','PI_CODING_AGENT_DIR','PI_CODING_AGENT_SESSION_DIR'):
            self.env[key] = ''
        for path in ('.codex/sessions', '.codex/archived_sessions', '.claude/projects', '.pi/agent/sessions'):
            self.rows(path + '/shared.jsonl', {'role':'user','content':'crew resume'})
        self.rows('sessions/decoy.jsonl', {'role':'user','content':'beans timeout'})
        report = self.report('--native','--offline')
        self.assertEqual(report['counts']['sessions'], 4)
        self.assertEqual(self.signal(report,'crew','resume')['sources']['prompt']['count'], 4)

    def test_default_archive(self):
        self.rows('.local/share/glurp/hosts/source/pi/one.jsonl', {'role':'user','content':'crew resume'})
        for value in ('', 'relative'):
            with self.subTest(xdg=value):
                self.env['XDG_DATA_HOME'] = value
                self.signal(self.report('--offline'), 'crew', 'resume')

    def test_github_listings(self):
        self.write('gh', """#!/bin/sh
case "$1" in
auth) exit 0 ;;
issue) echo '[{"number":2,"state":"OPEN","title":"resume"}]' ;;
pr) printf '%s' "$PAYLOAD" ;;
esac
""").chmod(0o700)
        self.rows('hosts/source/pi/one.jsonl', {'role':'user','content':'crew resume'})
        valid = {'number':1,'state':'OPEN','title':'resume'}
        for raw in ('bad', '{}', 'null', '[false]', '[{}]', '[' * 2000 + ']' * 2000,
                    json.dumps([valid, dict(valid, title=None)])):
            with self.subTest(payload=raw[:16]):
                self.env['PAYLOAD'] = raw
                report = self.report('--archive', self.root)
                coverage = report['coverage']['crew']
                self.assertEqual(coverage['pr'], 'unavailable')
                self.assertEqual(coverage['issue_scanned'], 1)
                self.assertEqual(self.signal(report,'crew','resume')['repository_refs'], {'issue':['#2 OPEN']})

    def test_discovery_and_doc_lines(self):
        repo = self.root / 'repo'
        subprocess.run(['git','init','-q',repo], check=True, env=self.env)
        def git(*args):
            return subprocess.check_output(['git','-C',repo,*args], env=self.env, text=True).strip()

        self.write('repo/README.md', '# Intro\f\u2028\rtext\n## Known issues\n~~~sh\n# comment\n~~~\nresume\n## Other\n````md\n```\n## Known issues\n````\nretry\n')
        git('add','.')
        git('-c','user.name=Fixture','-c','user.email=fixture.invalid','commit','-qm','initial')
        blob = git('rev-parse','HEAD:README.md')[:12]
        git('remote','add','origin','placeholder')
        self.rows('hosts/source/pi/one.jsonl', {'role':'user','content':'crew resume retry'})
        for remote, expected in [('https://notgithub.com/operatorworks/crew.git',0),
                                 ('https://example.invalid/github.com/operatorworks/crew',0),
                                 ('git@github.com:other/crew.git',0),
                                 ('https://github.com/operatorworks/crew.git',1),
                                 ('git@github.com:operatorworks/crew.git',1)]:
            with self.subTest(remote=remote):
                git('remote','set-url','origin',remote)
                report = self.archive('--discover',self.root)
                self.assertEqual(report['counts']['repositories'],expected)
                if expected:
                    self.assertEqual(self.signal(report,'crew','resume')['repository_refs'],
                                     {'known issue':[blob + ':L6']})
                    self.assertEqual(self.signal(report,'crew','retry')['repository_refs'], {'doc':[blob + ':L12']})


    def test_collector_opencode_opt_in(self):
        self.write('ssh', '#!/bin/sh\necho "$*" >> "$CALLS"\n').chmod(0o700)
        self.write('glurp', """#!/bin/sh
if [ "$1" = glurp ]; then
    echo "$*" >> "$CALLS"
    ssh transfer
fi
""").chmod(0o700)
        log = self.root / 'calls'
        self.env.update(XDG_DATA_HOME=str(self.root), XDG_CONFIG_HOME=str(self.root),
                        GLURP_BIN='glurp', CALLS=str(log))
        subprocess.run(['sh', HERE.parent / 'scripts' / 'collect.sh', '--opencode', 'destination'],
                       env=self.env, check=True)
        probe, selection, transfer = log.read_text().splitlines()
        self.assertIn('--harness opencode', selection)
        for line in (probe, transfer):
            for option in ('StrictHostKeyChecking=yes', 'UpdateHostKeys=no', 'CheckHostIP=no'):
                self.assertIn('-o ' + option, line)

    def test_collector_boundaries(self):
        cmd = ['sh', HERE.parent / 'scripts' / 'collect.sh']
        self.write('ssh', '#!/bin/sh\necho "$*" >> "$HOME/connections"\n').chmod(0o700)
        self.write('glurp', '#!/bin/sh\nif [ "$1" = glurp ]; then ssh remote "sh -s"; fi\n').chmod(0o700)
        self.env.update(XDG_DATA_HOME=str(self.root), XDG_CONFIG_HOME=str(self.root), GLURP_BIN='glurp')
        log = self.root / 'connections'
        for var, args in [('XDG_DATA_HOME',[]), ('XDG_CONFIG_HOME',[]), (None,['']),
                          (None,['remote','extra']), (None,['PRIVATE_CANARY!'])]:
            with self.subTest(var=var,args=args):
                env = dict(self.env)
                if var:
                    env[var] = 'relative'
                result = subprocess.run(cmd + args, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertTrue(result.stderr.strip())
                self.assertNotIn('PRIVATE_CANARY', result.stderr)
                self.assertFalse(log.exists())
        log.unlink(missing_ok=True)
        subprocess.run(cmd,env=self.env,check=True)
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn('-o StrictHostKeyChecking=yes', line)
            self.assertIn('-o UpdateHostKeys=no', line)
            self.assertIn('-o CheckHostIP=no', line)


if __name__ == '__main__':
    unittest.main()
