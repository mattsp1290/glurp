"""Produce a closed-vocabulary evidence index. Never serialize input prose."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

REPOS = ('agent-run', 'beans', 'crew', 'glurp', 'latchlane', 'openpane', 'switchboard')
REPO = re.compile(r'(?<![\w])(' + '|'.join(REPOS) + r')(?![\w])', re.I)
PATTERNS = {
    'resume': r'\b(resum\w*|reattach\w*|reconnect\w*)\b',
    'session lookup': r'\b(session (list|id|discovery)|list sessions|find (a |the )?session)\b',
    'terminal resize': r'\b(resiz\w*|terminal dimensions|viewport)\b',
    'headless execution': r'\b(headless|noninteractive|non-interactive)\b',
    'install or upgrade': r'\b(install\w*|upgrad\w*)\b',
    'blocked dependencies': r'\b(blocked|blocker|dependency graph|depends on)\b',
    'status inspection': r'\b(status|health check|doctor)\b',
    'worktree selection': r'\bworktrees?\b',
    'log export': r'\b(transcripts?|export logs|chat archives?)\b',
    'keyboard input': r'\b(keyboard|keybindings?|send.keys|keystrokes?)\b',
    'timeouts': r'\b(timed? out|timeouts?)\b',
    'missing file': r'no such file or directory|file not found',
    'permission failure': r'permission denied|access denied',
    'git status': r'\bgit status\b',
    'git worktree': r'\bgit worktree\b',
    'pane capture': r'\b(capture-pane|capture pane)\b',
    'stale state': r'\bstale\b',
    'retry': r'\bretr(y|ies|ied)\b',
    'pane focus': r'\b(focus|focused pane|active pane)\b',
    'dependency cycle': r'\b(cycle detection|dependency cycle|circular dependenc\w*)\b',
    'blocked reason': r'\b(why blocked|blocked by|unblock\w*|blocking issue)\b',
    'session cleanup': r'\b(orphan\w*|stale sessions?|session cleanup)\b',
    'socket selection': r'\b(unix socket|socket path|socket discovery|tmux socket)\b',
    'attach': r'\b(attach|detached|reattach)\b',
    'handoff': r'\b(handoff|hand-off)\b',
    'preflight': r'\bpreflight\b',
    'cancellation': r'\b(cancel(lation|led|ing)?|uncertain outcome|still running)\b',
    'dependency direction': r'\b(dep add|parent.child|blocked by)\b',
    'run status': r'\b(run status|run ends|run state|terminal state)\b',
    'capture output': r'\b(capture output|capture-pane|output capture|pane contents)\b',
    'dry run': r'\bdry[ -]run\b',
}
PATTERNS = {name: re.compile(expr, re.I) for name, expr in PATTERNS.items()}
FAILED = re.compile(r'process exited with code [1-9]|exit code[: ]+[1-9]|permission denied|no such file or directory|timed out', re.I)


RECORD_LIMIT = 1024 * 1024
TRACKED_DOC_LIMIT = 1024 * 1024
DOCUMENT_LIMIT = 8 * RECORD_LIMIT


def run(cmd):
    env = None
    if cmd[0] == 'git':
        env = dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_OPTIONAL_LOCKS='0')
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=15, stdin=subprocess.DEVNULL, env=env)
        if p.returncode == 0:
            return p.stdout.decode(errors='replace')
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def short(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()[:12]


def labels(text):
    return [name for name, pattern in PATTERNS.items() if pattern.search(text)]


def as_dict(value):
    return value if isinstance(value, dict) else {}


def objects(value):
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def as_str(value):
    return value if isinstance(value, str) else ''


def blocks(value):
    if isinstance(value, str):
        return value
    return '\n'.join(b.get('text', '') for b in objects(value)
                     if b.get('type') in ('text', 'input_text') and isinstance(b.get('text'), str))


def shell_results(value):
    # Custom exec can return multiple structured results or a header and text blocks.
    plain = []
    parts = [value] if isinstance(value, str) else (blocks([b]) for b in objects(value))
    for part in parts:
        if part.startswith('{'):
            try:
                result = as_dict(json.loads(part))
            except (ValueError, RecursionError):
                result = {}
            if isinstance(result.get('output'), str) and ('exit_code' in result or 'session_id' in result):
                yield result, result['output']
                continue
        plain.append(part)
    if plain:
        yield {}, '\n'.join(plain)


def nested_poll_id(command):
    # Accept a single literal poll, optionally assigned or passed to an output helper.
    # Dynamic arguments and batches have no reliable owner for the combined output.
    match = re.fullmatch(
        r'\s*(?:(?:const|let|var)\s+\w+\s*=\s*)?(?:(?:text|notify)\(\s*)?(?:await\s+)?'
        r'(?:tools\.)?(write_stdin|wait)\s*\(\s*\{([^{}]*)\}\s*\)\s*\)?'
        r'\s*;?\s*(?:(?:text|notify)\(\w+(?:\.\w+)*\)\s*;?\s*)?', command)
    if not match:
        return None
    tool, fields = match.groups()
    key = 'session_id' if tool == 'write_stdin' else 'cell_id'
    # Decode only simple scalar fields, rejecting duplicate keys and expressions.
    args = {}
    for field in fields.rstrip().removesuffix(',').split(','):
        pair = re.fullmatch(r"""\s*(?:"(\w+)"|'(\w+)'|(\w+))\s*:\s*(?:"([\w:-]*)"|'([\w:-]*)'|(\d+))\s*""", field)
        if not pair:
            return None
        name = next(item for item in pair.groups()[:3] if item is not None)
        if name in args:
            return None
        args[name] = next(item for item in pair.groups()[3:] if item is not None)
    if args.get(key):
        return key, args[key]
    return None


def events(j):
    typ = j.get('type')
    p = as_dict(j.get('payload'))
    m = as_dict(j.get('message')) or j
    if j.get('messages') and isinstance(j.get('info'), dict):
        yield 'cwd', j['info'].get('directory', '')
    if typ == 'event_msg' and p.get('type') == 'user_message':
        yield 'prompt', p.get('message', '')
    if typ in ('session_meta', 'turn_context') and 'cwd' in p:
        yield 'cwd', p.get('cwd', '')
    if j.get('cwd'):
        yield 'cwd', j['cwd']
    if typ == 'response_item':
        m = p
    if m.get('role') == 'user' or typ == 'user':
        body = m.get('content', [])
        yield 'prompt', blocks(body)
        for b in objects(body):
            if b.get('type') == 'tool_result' and b.get('is_error'):
                yield 'failure', blocks(b.get('content'))
    if m.get('role') == 'toolResult' and m.get('isError'):
        yield 'failure', blocks(m.get('content'))
    for b in objects(m.get('content')):
        if b.get('type') in ('tool_use','toolCall') and as_str(b.get('name')).lower() == 'bash':
            yield 'command', (as_dict(b.get('input')) or as_dict(b.get('arguments'))).get('command', '')
    for msg in objects(j.get('messages')):
        if as_dict(msg.get('info')).get('role') == 'user':
            yield 'prompt', blocks(msg.get('parts'))
        for part in objects(msg.get('parts')):
            state = as_dict(part.get('state'))
            if state.get('status') == 'error':
                yield 'failure', state.get('error', '')
            if part.get('tool') == 'bash':
                yield 'command', as_dict(state.get('input')).get('command', '')


def walk(root):
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in
                         ('target', 'node_modules', '__pycache__'))
        for f in sorted(files):
            p = Path(base, f)
            if not p.is_symlink() and p.is_file():
                yield p


def sources(a):
    if a.archive:
        for host in sorted((a.archive / 'hosts').glob('*')):
            if host.is_symlink():
                continue
            for h in ('codex','claude','pi','opencode'):
                if not (host / h).is_symlink():
                    yield from transcripts(host / h, h, host.name)
    if a.native:
        home = Path.home()
        codex = Path(os.getenv('CODEX_HOME') or home / '.codex')
        for root in ('sessions','archived_sessions'):
            yield from transcripts(codex / root, 'codex', 'native/' + root)
        yield from transcripts(Path(os.getenv('CLAUDE_CONFIG_DIR') or home / '.claude') / 'projects', 'claude')
        pi = Path(os.getenv('PI_CODING_AGENT_DIR') or home / '.pi/agent')
        yield from transcripts(Path(os.getenv('PI_CODING_AGENT_SESSION_DIR') or pi / 'sessions'), 'pi')
    seen_extra = set()
    for root in a.extra:
        for path in ([root] if root.is_file() else walk(root)):
            if not path.is_symlink() and path.name.endswith(('.prompt.md', '.log', 'history.jsonl')):
                path = path.resolve()
                stat = path.stat()
                key = (stat.st_dev, stat.st_ino)
                if key not in seen_extra:
                    seen_extra.add(key)
                    yield path, 'extra', str(path)


def transcripts(root, harness, namespace='native'):
    for p in walk(root):
        if p.name != 'session_index.jsonl' and p.name.endswith(('.jsonl','.jsonl.zst') if harness != 'opencode' else ('.json',)):
            yield p, harness, namespace + '/' + str(p.relative_to(root))


def scan(path, harness, identity, counts):
    ref = harness + '-' + short(identity)
    cwd = str(path.parent) if harness == 'extra' and path.suffix != '.jsonl' else ''
    calls = {}
    sessions = {}
    agent = harness == 'claude' and 'subagents' in Path(identity).parts
    hits = set()

    def record(kind, text, context=None):
        nonlocal cwd
        if kind == 'cwd':
            cwd = as_str(text)
            return
        if not isinstance(text,str) or not text or text.lstrip().startswith(('<environment_context>', '# AGENTS.md')):
            return
        # Only attribute single-repo evidence. Large pasted context is ambiguous.
        if len(text) > 32000:
            return
        owners = set(REPO.findall((text if context is None else context).lower()))
        if context is None and not owners:
            owners = set(REPO.findall(cwd.lower()))
        if len(owners) == 1:
            for tag in labels(text):
                hits.add((next(iter(owners)), tag, kind))

    def consume(j):
        nonlocal agent
        payload = as_dict(j.get('payload'))
        sidechain = harness == 'claude' and j.get('isSidechain') is True
        if harness == 'codex' and j.get('type') == 'session_meta':
            agent |= 'subagent' in as_dict(payload.get('source'))
        for kind, text in events(j):
            record('agent prompt' if sidechain and kind == 'prompt' else kind, text)
        typ = payload.get('type')
        call_id = as_str(payload.get('call_id'))
        if typ in ('function_call', 'custom_tool_call'):
            name = as_str(payload.get('name')).split('.')[-1]
            directory = cwd
            ownership_text = None
            if typ == 'custom_tool_call' and name == 'exec':
                command = as_str(payload.get('input'))
                if re.search(r'\b(?:write_stdin|wait)\s*\(', command):
                    session = nested_poll_id(command)
                    if session in sessions and call_id:
                        calls[call_id] = (sessions[session], session)
                    return
            elif name in ('exec_command', 'bash', 'write_stdin'):
                args = as_dict(json.loads(as_str(payload.get('arguments'))))
                if name == 'write_stdin':
                    session = ('session_id', str(args.get('session_id')))
                    if session in sessions and call_id:
                        calls[call_id] = (sessions[session], session)
                    return
                command = as_str(args.get('cmd') or args.get('command'))
                directory = os.path.normpath(os.path.join(cwd, as_str(args.get('workdir'))))
            else:
                return
            target = re.match(r"""^\s*git\s+-C\s+(?:"([^"$`\\]+)"|'([^']+)'|([\w./-]+))(?=\s|$)""", command)
            if target:
                literal = next(part for part in target.groups() if part is not None)
                directory = os.path.normpath(os.path.join(directory, literal))
                # Replace the literal with the normalized target for repository matching.
                ownership_text = directory + ' ' + command[target.end():]
            context = ownership_text or command
            if not REPO.search(context):
                context = directory
            if call_id:
                calls[call_id] = (' '.join(REPO.findall(context.lower())), None)
            record('command', command, context)
        elif typ in ('function_call_output', 'custom_tool_call_output') and call_id in calls:
            directory, session = calls.pop(call_id)
            value = payload.get('output')
            for result, output in shell_results(value):
                status = result.get('exit_code')
                running = result.get('session_id')
                if not isinstance(running, int):
                    match = re.search(r'^Process running with session ID (\d+)', output[:2048], re.M)
                    running = match[1] if match else None
                if running is not None:
                    sessions['session_id', str(running)] = directory
                cell = re.match(r'^Script running with cell ID ([\w:-]+)(?:\s|$)', output)
                if cell:
                    sessions['cell_id', cell[1]] = directory
                if type(status) is not int:
                    match = re.search(r'^(?:Process exited with code|Script failed exit code) (-?\d+)',
                                      output[:2048], re.M | re.I)
                    status = int(match[1]) if match else None
                if session and (status is not None or output.startswith(('Script completed', 'Script terminated'))):
                    sessions.pop(session, None)
                if status or (status is None and FAILED.search(output[:2048])):
                    message = output[:4096]
                    record('failure', message, message if not session and REPO.search(message) else directory)

    read_errors = (MemoryError, ValueError, OSError, EOFError, RecursionError, AttributeError, TypeError)
    if path.suffix == '.zst':
        try:
            from compression import zstd
        except ImportError:
            counts['compressed_skipped'] += 1
            return None, hits
        opener = zstd.open
        read_errors += (zstd.ZstdError,)
    else:
        opener = open
    try:
        with opener(path, 'rb') as f:
            if harness == 'opencode':
                data = f.read(DOCUMENT_LIMIT + 1)
                if len(data) > DOCUMENT_LIMIT:
                    counts['skipped_oversized'] += 1
                    return None, hits
                for kind, text in events(json.loads(data)):
                    record(kind,text)
            elif path.name.endswith('.prompt.md'):
                record('extra prompt', f.read(32001).decode(errors='replace'))
            else:
                valid = malformed = False
                while line := f.readline(RECORD_LIMIT + 1):
                    if len(line) > RECORD_LIMIT:
                        counts['skipped_oversized'] += 1
                        while line and not line.endswith(b'\n'):
                            line = f.readline(65536)
                        continue
                    line = line.decode(errors='replace')
                    if path.suffix == '.log':
                        if FAILED.search(line[:2048]):
                            record('extra log failure', line[:4096])
                        continue
                    try:
                        j = json.loads(line)
                        if harness == 'extra':
                            record('cwd', j.get('workspace',''))
                            record('extra prompt', j.get('display',''))
                        else:
                            consume(j)
                        valid = True
                    except (ValueError, TypeError, AttributeError, RecursionError):
                        malformed = True
                        counts['unrecognized_records'] += 1
                if path.suffix != '.log' and not valid:
                    if malformed:
                        counts['malformed_files'] += 1
                    return None, hits
    except read_errors:
        counts['unreadable_files'] += 1
        return None, set()
    if agent:
        hits = {(owner, tag, 'agent prompt' if kind == 'prompt' else kind) for owner, tag, kind in hits}
    return ref, hits


def github_repo(remote):
    if '://' in remote:
        try:
            url = urlsplit(remote)
            if url.scheme not in ('https', 'ssh', 'git') or url.hostname != 'github.com':
                return None
        except ValueError:
            return None
        path = url.path.removeprefix('/')
    else:
        match = re.fullmatch(r'(?:[\w.-]+@)?github\.com:(.+)', remote, re.I | re.ASCII)
        if not match:
            return None
        path = match[1]
    owner, _, name = path.lower().partition('/')
    name = name.removesuffix('.git')
    return name if owner == 'operatorworks' and name in REPOS else None


def discover(root):
    candidates = defaultdict(list)
    for base, dirs, files in os.walk(root):
        if '.git' in dirs + files:
            dirs.clear()
            url = run(['git','-C',base,'remote','get-url','origin']) or ''
            name = github_repo(url.strip())
            if name:
                git = ['git','-C',base,'show','-s','--format=%ct']
                for revision in ('refs/remotes/origin/main','refs/heads/main','HEAD'):
                    stamp = run(git + [revision])
                    if stamp and stamp.strip().isdigit():
                        candidates[name].append((int(stamp), base, revision))
                        break
        else:
            dirs[:] = [d for d in dirs if not d.startswith('.') and d not in ('node_modules','target','scratch')]
    return {name: max(options)[1:] for name,options in candidates.items()}


def mine(name, checkout, gh, counts):
    references = defaultdict(lambda: defaultdict(list))

    def add(kind, ref, text):
        for tag in labels(text):
            refs = references[tag][kind]
            if len(refs) < 5 and ref not in refs:
                refs.append(ref)

    coverage = {'history': 'unavailable', 'commits': 0, 'docs': 'unavailable'}
    if checkout:
        path, rev = checkout
        git = ['git','-C',str(path)]
        history = run(git + ['log','-100','--format=%H%x09%s',rev])
        coverage['history'] = 'available' if history else 'unavailable'
        for line in (history or '').splitlines():
            sha, _, msg = line.partition('\t')
            if re.fullmatch('[a-f0-9]{40,64}',sha):
                counts['commits'] += 1
                coverage['commits'] += 1
                add('commit',sha[:12],msg)
        tree = run(git + ['ls-tree','-rz',rev])
        coverage['docs'] = 'available' if tree is not None else 'incomplete'
        for entry in (tree or '').split('\0'):
            meta, _, doc = entry.partition('\t')
            if not doc.lower().endswith(('.md','.rst','.txt')) or not meta.startswith('100'):
                continue
            blob = meta.split()[-1]
            size = run(git + ['cat-file', '-s', blob])
            if size is None or int(size) > TRACKED_DOC_LIMIT:
                coverage['docs'] = 'incomplete'
                continue
            body = run(git + ['cat-file','blob',blob])
            if body is None:
                coverage['docs'] = 'incomplete'
                continue
            known_file = bool(re.search(r'known[ _-]issues',doc,re.I))
            known_section = 0
            fence = ''
            for i, line in enumerate(body.split('\n'), 1):
                heading = None
                marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
                if fence:
                    if marker and marker[1].startswith(fence) and not marker[2].strip():
                        fence = ''
                elif marker and (marker[1][0] == '~' or '`' not in marker[2]):
                    fence = marker[1]
                else:
                    heading = re.match(r'^ {0,3}(#{1,6})(?:\s|$)', line)
                if heading and (not known_section or len(heading[1]) <= known_section):
                    known_section = len(heading[1]) if re.search(r'known[ _-]issues', line, re.I) else 0
                if known_file or known_section or doc.lower().startswith(('docs/','readme')):
                    add('known issue' if known_file or known_section else 'doc',
                        blob[:12] + ':L' + str(i), line)
    for kind in ('pr','issue'):
        items = None
        if gh:
            raw = run(['gh',kind,'list','--repo','operatorworks/'+name,'--state','all',
                       '--limit','60','--json','number,title,state'])
            if raw:
                try:
                    listing = json.loads(raw)
                except (ValueError, RecursionError):
                    listing = None
                if isinstance(listing, list) and all(
                    isinstance(item, dict) and type(item.get('number')) is int
                    and item.get('state') in ('OPEN', 'CLOSED', 'MERGED')
                    and isinstance(item.get('title'), str) for item in listing
                ):
                    items = listing
        coverage[kind] = 'available' if items is not None else 'unavailable'
        if items is not None:
            coverage[kind + '_scanned'] = len(items)
        for item in items or []:
            add(kind, '#' + str(item['number']) + ' ' + item['state'], item['title'])
    return references, coverage


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, 'Invalid arguments. See --help.\n')


def main():
    p = PrivateParser(prog='insights.py', description=__doc__)
    p.add_argument('--archive',type=Path)
    p.add_argument('--native',action='store_true')
    p.add_argument('--extra',action='append',type=Path,default=[])
    p.add_argument('--discover',type=Path)
    p.add_argument('--repo',action='append',default=[],metavar='NAME=PATH')
    p.add_argument('--offline',action='store_true')
    a = p.parse_args()
    if a.native and a.archive:
        p.exit(2, 'Choose either archive or native primary sources.\n')
    if not (a.native or a.extra or a.archive):
        data = Path(os.getenv('XDG_DATA_HOME') or '')
        a.archive = (data if data.is_absolute() else Path.home() / '.local/share') / 'glurp'
    repos = discover(a.discover) if a.discover else {}
    for spec in a.repo:
        name, sep, path = spec.partition('=')
        if name not in REPOS or not sep or not path:
            p.exit(2,'Expected a supported repository name and checkout.\n')
        root = run(['git', '-C', path, 'rev-parse', '--is-inside-work-tree', '--show-prefix'])
        repos[name] = (Path(path), 'HEAD') if root == 'true\n\n' else None

    counts = Counter(sessions=0, extra_files=0, commits=0, repositories=0)
    evidence = defaultdict(lambda: defaultdict(set))
    seen = set()
    for path,harness,identity in sources(a):
        if path in seen:
            continue
        seen.add(path)
        ref,hits = scan(path,harness,identity,counts)
        if ref:
            counts['extra_files' if harness == 'extra' else 'sessions'] += 1
            if harness != 'extra':
                counts[harness + '_files'] += 1
            for repo,tag,kind in hits:
                evidence[repo,tag][kind].add(ref)
    gh = not a.offline and shutil.which('gh') and run(['gh','auth','status']) is not None
    coverage = {}
    rows = []
    for repo in REPOS:
        refs, status = mine(repo, repos.get(repo), gh, counts)
        coverage[repo] = status
        if status.get('history') == 'available':
            counts['repositories'] += 1
        for (owner,tag), kinds in sorted(evidence.items()):
            if owner == repo:
                rows.append(dict(repo=repo, signal=tag, sources={
                    k: dict(count=len(v), examples=sorted(v)[:4]) for k,v in kinds.items()
                }, repository_refs=refs.get(tag,{})))
    report = dict(counts=counts, coverage=coverage, evidence=rows)
    print(json.dumps(report, sort_keys=True, indent=1))
    if not (counts['sessions'] or counts['extra_files']):
        raise SystemExit('No readable transcript or supplemental files found.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, AttributeError):
        raise SystemExit('Analysis failed while reading input.') from None
