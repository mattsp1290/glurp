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


def run(cmd):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=15, stdin=subprocess.DEVNULL)
        if p.returncode == 0:
            return p.stdout.decode(errors='replace')
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def short(value):
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def labels(text):
    return [name for name, pattern in PATTERNS.items() if pattern.search(text)]


def blocks(value):
    if isinstance(value, str):
        return value
    return '\n'.join(b.get('text', '') for b in value or [] if isinstance(b, dict)
                     and b.get('type') in ('text', 'input_text') and isinstance(b.get('text'), str))


def events(j):
    typ = j.get('type')
    p = j.get('payload') or {}
    m = j.get('message') or j
    if j.get('messages') and isinstance(j.get('info'), dict):
        yield 'cwd', j['info'].get('directory', '')
    if typ == 'event_msg' and p.get('type') == 'user_message':
        yield 'prompt', p.get('message', '')
    if typ == 'session_meta':
        yield 'cwd', p.get('cwd', '')
    if j.get('cwd'):
        yield 'cwd', j['cwd']
    if typ == 'response_item':
        m = p
    if m.get('role') == 'user' or typ == 'user':
        body = m.get('content', [])
        yield 'prompt', blocks(body)
        for b in body if isinstance(body, list) else []:
            if b.get('type') == 'tool_result' and b.get('is_error'):
                yield 'failure', blocks(b.get('content'))
    if m.get('role') == 'toolResult' and m.get('isError'):
        yield 'failure', blocks(m.get('content'))
    if p.get('type') in ('function_call', 'custom_tool_call') and p.get('name','').split('.')[-1] in ('exec_command','bash'):
        arg = p.get('arguments', '')
        if isinstance(arg, str):
            try:
                yield 'command', json.loads(arg).get('cmd', '')
            except ValueError:
                pass
    if p.get('type') == 'function_call_output':
        output = blocks(p.get('output'))
        status = re.search(r'Process exited with code (\d+)', output[:2048])
        if (status and int(status[1]) != 0) or (not status and FAILED.search(output[:2048])):
            yield 'failure', output[:4096]
    for b in m.get('content', []) if isinstance(m.get('content'), list) else []:
        if b.get('type') in ('tool_use','toolCall') and b.get('name','').lower() == 'bash':
            yield 'command', (b.get('input') or b.get('arguments') or {}).get('command', '')
    for msg in j.get('messages', []):
        if msg.get('info', {}).get('role') == 'user':
            yield 'prompt', blocks(msg.get('parts'))
        for part in msg.get('parts', []):
            state = part.get('state', {})
            if state.get('status') == 'error':
                yield 'failure', state.get('error', '')
            if part.get('tool') == 'bash':
                yield 'command', state.get('input', {}).get('command', '')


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
        codex = Path(os.getenv('CODEX_HOME', home / '.codex'))
        for root in ('sessions','archived_sessions'):
            yield from transcripts(codex / root, 'codex')
        yield from transcripts(Path(os.getenv('CLAUDE_CONFIG_DIR', home / '.claude')) / 'projects', 'claude')
        pi = Path(os.getenv('PI_CODING_AGENT_DIR', home / '.pi/agent'))
        yield from transcripts(Path(os.getenv('PI_CODING_AGENT_SESSION_DIR', pi / 'sessions')), 'pi')
    for root in a.extra:
        for path in ([root] if root.is_file() else walk(root)):
            if not path.is_symlink() and path.name.endswith(('.prompt.md', '.log', 'history.jsonl')):
                yield path, 'extra', str(path)


def transcripts(root, harness, namespace='native'):
    for p in walk(root):
        if p.name != 'session_index.jsonl' and p.name.endswith(('.jsonl','.jsonl.zst') if harness != 'opencode' else ('.json',)):
            yield p, harness, namespace + '/' + str(p.relative_to(root))


def scan(path, harness, identity, counts):
    ref = harness + '-' + short(identity)
    context = set(REPO.findall(str(path.parent).lower())) if harness == 'extra' else set()
    hits = set()

    def record(kind, text):
        nonlocal context
        if not isinstance(text,str) or not text or text.lstrip().startswith(('<environment_context>', '# AGENTS.md')):
            return
        if kind == 'cwd':
            context = set(REPO.findall(text.lower()))
            return
        # Only attribute single-repo evidence. Large pasted context is ambiguous.
        if len(text) > 32000:
            return
        named = set(REPO.findall(text.lower()))
        owners = named or context
        if len(owners) == 1:
            for tag in labels(text):
                hits.add((next(iter(owners)), tag, kind))

    if path.suffix == '.zst':
        try:
            from compression import zstd
        except ImportError:
            counts['compressed_skipped'] += 1
            return None, hits
        opener = zstd.open
    else:
        opener = open
    try:
        with opener(path, 'rt', errors='replace') as f:
            if harness == 'opencode':
                for kind, text in events(json.load(f)):
                    record(kind,text)
            elif path.name.endswith('.prompt.md'):
                record('extra prompt', f.read(32001))
            else:
                for line in f:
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
                            for kind, text in events(j):
                                record(kind, text)
                    except (ValueError, TypeError, AttributeError):
                        counts['unrecognized_records'] += 1
    except (ValueError, OSError, EOFError, AttributeError, TypeError):
        counts['unreadable_files'] += 1
        return None, set()
    return ref, hits


def discover(root):
    candidates = defaultdict(list)
    for base, dirs, files in os.walk(root):
        if '.git' in dirs + files:
            dirs.clear()
            url = run(['git','-C',base,'remote','get-url','origin']) or ''
            match = re.search(r'github\.com[:/]operatorworks/([^/]+?)(?:\.git)?$', url.strip(), re.I)
            if match and match[1].lower() in REPOS:
                git = ['git','-C',base,'show','-s','--format=%ct']
                for revision in ('refs/remotes/origin/main','refs/heads/main','HEAD'):
                    stamp = run(git + [revision])
                    if stamp and stamp.strip().isdigit():
                        candidates[match[1].lower()].append((int(stamp), base, revision))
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

    coverage = {'history': 'unavailable', 'commits': 0}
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
        for entry in (tree or '').split('\0'):
            meta, _, doc = entry.partition('\t')
            if not doc.lower().endswith(('.md','.rst','.txt')) or not meta.startswith('100'):
                continue
            blob = meta.split()[-1]
            body = run(git + ['cat-file','blob',blob])
            if body is None:
                continue
            known_file = bool(re.search(r'known[ _-]issues',doc,re.I))
            known_section = False
            for i, line in enumerate(body.splitlines(),1):
                if line.startswith('#'):
                    known_section = bool(re.search(r'known[ _-]issues',line,re.I))
                if known_file or known_section or doc.lower().startswith(('docs/','readme')):
                    add('known issue' if known_file or known_section else 'doc',
                        blob[:12] + ':L' + str(i), line)
    for kind in ('pr','issue'):
        items = None
        if gh:
            raw = run(['gh',kind,'list','--repo','operatorworks/'+name,'--state','all',
                       '--limit','60','--json','number,title,state'])
            if raw:
                items = json.loads(raw)
        coverage[kind] = 'available' if items is not None else 'unavailable'
        if items is not None:
            coverage[kind + '_scanned'] = len(items)
        for item in items or []:
            if type(item['number']) is int and item['state'] in ('OPEN','CLOSED','MERGED'):
                add(kind, '#' + str(item['number']) + ' ' + item['state'], item['title'])
    return references, coverage


def main():
    p = argparse.ArgumentParser(description=__doc__)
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
        a.archive = Path(os.getenv('XDG_DATA_HOME',Path.home()/'.local/share')) / 'glurp'
    repos = discover(a.discover) if a.discover else {}
    for spec in a.repo:
        name, sep, path = spec.partition('=')
        if name not in REPOS or not sep or not path:
            p.exit(2,'Expected a supported repository name and checkout.\n')
        repos[name] = (Path(path),'HEAD')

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
