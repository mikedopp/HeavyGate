"""HeavyGate: which coding agent started a job, on which model, at what effort and speed.

who() is asked once per job, in the job's own process (the agent's shell), and returns
{'agent', 'model', 'effort', 'speed', 'how'} with '' for what can't be known, or None when no agent is behind it.
'how' says where the answer came from, so a guess never passes for a fact.

  Claude Code   AI_AGENT / CLAUDECODE in the shell; effort from CLAUDE_EFFORT; model and speed (standard or fast)
                from the last answer in its session file (CLAUDE_CODE_SESSION_ID under CLAUDE_CONFIG_DIR/projects)
  Codex         a codex process above the job, or CODEX_HOME with no other agent; model and effort from the newest
                session file under CODEX_HOME/sessions (its last turn), else config.toml; speed from service_tier
  Copilot CLI   COPILOT_CLI / a copilot process above the job; model from ~/.copilot/config.json      (untested here)
  Gemini CLI    GEMINI_CLI / a gemini process above the job; model from ~/.gemini/settings.json       (untested here)

Nothing is sent anywhere; only local files and this process's environment are read.
"""
import glob
import json
import os
import re

AGENTS = {'claude': 'Claude Code', 'codex': 'Codex', 'copilot': 'Copilot', 'gemini': 'Gemini'}
TAIL = 400_000   # bytes read from the end of a session file: the last answers are there


def _tail(path, n=TAIL):
    try:
        with open(path, 'rb') as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n))
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def _last(pattern, text):
    m = re.findall(pattern, text)
    return m[-1] if m else ''


def _toml_value(path, key):
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                if line.lstrip().startswith('['):
                    break   # only the top-level keys: the ones that apply when no profile is chosen
                m = re.match(rf'\s*{key}\s*=\s*"([^"]*)"', line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return ''


def from_ancestors(names):
    """The first agent named among the process names above the job (closest first), or ''."""
    for n in names:
        n = re.sub(r'\.exe$', '', (n or '').lower())
        base = re.split(r'[-_.]', n)[0]   # codex-command-runner and the like count as Codex
        if base in AGENTS:
            return base
    return ''


def claude(env):
    r = {'agent': AGENTS['claude'], 'model': '', 'effort': env.get('CLAUDE_EFFORT', ''), 'speed': '', 'how': 'env'}
    sid = env.get('CLAUDE_CODE_SESSION_ID')
    home = env.get('CLAUDE_CONFIG_DIR') or os.path.join(os.path.expanduser('~'), '.claude')
    if sid and re.fullmatch(r'[\w-]+', sid):
        files = glob.glob(os.path.join(home, 'projects', '*', sid + '.jsonl'))
        if files:
            text = _tail(max(files, key=os.path.getmtime))
            r['model'] = _last(r'"model":"(claude-[^"]+)"', text)
            r['speed'] = _last(r'"speed":"(\w+)"', text)
            r['how'] = 'env + session file'
    return r


def codex(env, cwd):
    home = env.get('CODEX_HOME') or os.path.join(os.path.expanduser('~'), '.codex')
    cfg = os.path.join(home, 'config.toml')
    r = {'agent': AGENTS['codex'], 'model': _toml_value(cfg, 'model'),
         'effort': _toml_value(cfg, 'model_reasoning_effort'), 'speed': _toml_value(cfg, 'service_tier'),
         'how': 'config.toml'}
    files = sorted(glob.glob(os.path.join(home, 'sessions', '*', '*', '*', 'rollout-*.jsonl')), key=os.path.getmtime,
                   reverse=True)[:8]
    want = os.path.normcase(os.path.abspath(cwd or os.getcwd()))
    for f in files:   # the newest session working in (or above) this folder
        text = _tail(f)
        dirs = [os.path.normcase(d.replace('\\\\', '\\')) for d in re.findall(r'"cwd":"([^"]+)"', text)]
        if dirs and not any(want == d or want.startswith(d.rstrip('\\/') + os.sep) for d in dirs[-3:]):
            continue
        model = _last(r'"type":"turn_context".*?"model":"([^"]+)"', text)
        if model:
            r['model'] = model
            r['effort'] = _last(r'"type":"turn_context".*?"(?:reasoning_)?effort":"([^"]+)"', text) or r['effort']
            r['how'] = 'session file'
            break
    return r


def copilot(env):
    r = {'agent': AGENTS['copilot'], 'model': env.get('COPILOT_MODEL', ''), 'effort': '', 'speed': '', 'how': 'env'}
    try:
        with open(os.path.join(os.path.expanduser('~'), '.copilot', 'config.json'), encoding='utf-8') as f:
            r['model'] = r['model'] or str(json.load(f).get('model') or '')
            r['how'] = 'config.json'
    except (OSError, ValueError, AttributeError):
        pass
    return r


def gemini(env):
    r = {'agent': AGENTS['gemini'], 'model': env.get('GEMINI_MODEL', ''), 'effort': '', 'speed': '', 'how': 'env'}
    try:
        with open(os.path.join(os.path.expanduser('~'), '.gemini', 'settings.json'), encoding='utf-8') as f:
            m = json.load(f).get('model')
        r['model'] = r['model'] or str((m.get('name') if isinstance(m, dict) else m) or '')
        r['how'] = 'settings.json'
    except (OSError, ValueError, AttributeError):
        pass
    return r


def who(env=None, ancestors=None, cwd=None):
    """The agent behind this process, or None. ancestors: process names above it, closest first (None: not known)."""
    env = os.environ if env is None else env
    try:
        # the closest agent process above the job wins: an agent started from another one (Codex run from a Claude
        # Code shell, say) inherits that one's environment, so the environment is only a fallback
        kind = from_ancestors(ancestors or [])
        ai = env.get('AI_AGENT', '').lower()
        if kind:
            pass
        elif env.get('CLAUDECODE') == '1' or ai.startswith('claude'):
            kind = 'claude'
        elif env.get('GEMINI_CLI') == '1' or ai.startswith('gemini'):
            kind = 'gemini'
        elif env.get('COPILOT_CLI') == '1' or ai.startswith('copilot'):
            kind = 'copilot'
        elif ai.startswith('codex'):
            kind = 'codex'
        if not kind:
            return None
        if kind == 'claude':
            return claude(env)
        if kind == 'codex':
            return codex(env, cwd)
        return copilot(env) if kind == 'copilot' else gemini(env)
    except Exception as e:   # never stop a build over this
        return {'agent': '', 'model': '', 'effort': '', 'speed': '', 'how': f'error: {e!r}'[:120]}


def label(by, long=False):
    """'Claude Code · claude-opus-5-5 · medium · fast' (short: 'Claude · opus-5-5 · med'), or ''."""
    if not by or not by.get('agent'):
        return ''
    model = by.get('model') or 'model ?'
    if not long:
        model = re.sub(r'^(claude-|gpt-|gemini-)', '', model)
    speed = by.get('speed') or ''
    speed = {'priority': 'fast', 'default': 'standard', 'auto': 'standard', 'flex': 'slow'}.get(speed, speed)
    effort = by.get('effort') or ''
    parts = [by['agent'] if long else by['agent'].replace(' Code', ''), model, effort, speed]
    return ' · '.join(p for p in parts if p)
