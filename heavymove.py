"""HeavyGate's move: a job that would have to wait here goes to a pool worker that can start it now (pool_move).

"Would wait" means: its lane is taken or someone is ahead in line, this PC is short of RAM for it, or (gpu lane) the
graphics card is short of memory. The workers are asked again every pool_move_every_s while it waits. Anything that
goes through a lane can move, not only the build tools pool auto mode sends:

  - gradle, dotnet and cargo bring back their pool_outputs, as a pool trip does.
  - any other command in a git checkout (python, node, Blender, a project script) starts there from only what was
    sent, and brings back every file it made or changed (whatever times they carry), never over one edited here after
    it was sent. One that made an app package (.apk, .aab) runs here instead: it has to be signed here.

A moved job that fails on the worker (a missing tool or module, no window to open) is run here after all, and that
command is not sent to that worker again for pool_move_forget_days once it passes here. Jobs that must stay: a path
outside the project, shell operators, pool_move_skip words (publishing, installing, speed measurements) and --no-pool.
Standard library only."""
import hashlib
import json
import os
import posixpath
import shutil
import threading
import time

import heavypool
import heavysplit

OPERATORS = {'&&', '||', '|', '>', '>>', '<', ';', '&'}
# what a job that is not a build tool may be, and the tool a worker needs for it
PROGRAMS = {'python': 'python', 'python3': 'python', 'node': 'node', 'blender': 'blender', 'pwsh': 'pwsh'}
FAILED = 'pool-move-failed.json'


class Stay(Exception):
    """Why a job can't move."""


def spec(command, cwd, lane, s):
    """What moving this job takes: {'tokens', 'kind', 'need', 'script', 'key'}. Stay when it has to run here."""
    try:
        tokens = heavypool.strip_wrappers(heavypool.tokens_of(command))
    except ValueError as e:
        raise Stay(f'its command line could not be read ({e})')
    if not tokens:
        raise Stay('there is no command')
    if OPERATORS & set(tokens) or any(t.startswith(('2>', '1>')) for t in tokens):
        raise Stay('it uses shell operators')
    cwd = heavypool.real(cwd)
    root = heavypool.project_root(cwd)
    kind = heavypool.kind_of(tokens)
    if kind:
        word = heavypool.auto_skip(tokens, s, kind)
        if word:
            raise Stay(f'{word} needs this PC (pool_auto_skip)')
        outside = heavypool.out_patterns(tokens, kind, cwd, root)[1]
        if outside:
            raise Stay(f'it writes to {outside[0]}, outside the project')
        if kind == 'gradle':
            missing = heavypool.unsent_inputs(root, heavypool.gradle_dir(tokens, cwd))
            if missing:
                raise Stay(f'it reads {missing[0]}, which git ignores and a trip never sends')
    else:
        if not os.path.exists(os.path.join(root, '.git')):
            raise Stay('it does not run in a git checkout, so there is no project to send')
        skip = [w.lower() for w in s.get('pool_move_skip') or []]
        for t in tokens:
            hit = next((w for w in skip if w and w in os.path.basename(t.replace('\\', '/')).lower()), None)
            if hit:
                raise Stay(f'"{hit}" stays on this PC (pool_move_skip)')
    if kind != 'gradle':   # an ignored file under src (a local config) would be missing there, and the build differ
        missing = heavypool.unsent_inputs(root, root)
        if missing:
            raise Stay(f'it has {missing[0]}, which git ignores and a trip never sends')
    tokens = [_slashes(t, cwd) for t in tokens]
    for t in tokens[1:]:
        val = t.split('=', 1)[1] if t.startswith('-') and '=' in t else t
        if '..' in val.replace('\\', '/').split('/') and not _inside(os.path.join(cwd, val), root):
            raise Stay(f'it names {val}, outside the project')
    try:
        heavypool.localize(tokens, root, cwd)
    except heavypool.PoolError as e:
        raise Stay(str(e))
    head = posixpath.basename(tokens[0].replace('\\', '/')).lower()
    name, ext = os.path.splitext(head)
    need, script = None, False
    if not kind:
        if ext in ('', '.exe') and name in PROGRAMS:
            need = PROGRAMS[name]
        else:
            full = os.path.join(cwd, tokens[0])
            if not (os.path.isfile(full) and _inside(full, root)):
                raise Stay(f'{head} is not a program the pool knows')
            script = True
    if need:   # the worker's own copy of the tool, whatever path or .exe this PC called it by
        tokens[0] = need
    key = hashlib.sha1(('\0'.join(tokens) + '\0' + os.path.normcase(root) + '\0' + lane).encode('utf-8')).hexdigest()[:16]
    return {'tokens': tokens, 'kind': kind, 'need': need, 'script': script, 'key': key, 'root': root}


def _inside(path, root):
    try:
        rel = os.path.relpath(heavypool.real(path), root)
    except ValueError:   # another drive
        return False
    return rel != '..' and not rel.startswith('..' + os.sep)


def _slashes(token, cwd):
    """tools\\check.py -> tools/check.py, so a Linux worker finds it too. Only a relative path that starts at something
    that is really here; anything else (a regular expression, an escape) is left alone."""
    if '\\' not in token or heavypool.WIN_ABS.match(token):
        return token
    val = token.split('=', 1)[1] if token.startswith('-') and '=' in token else token
    first = val.split('\\', 1)[0]
    if first and os.path.exists(os.path.join(cwd, first)):
        return token.replace('\\', '/')
    return token


def fits(inf, w, s, spc, lane, expect, android):
    """(yes, why not): the worker can start this job now."""
    if not inf or not inf.get('ok'):
        return False, (inf or {}).get('why') or 'no answer'
    if not spc['kind'] and heavypool.version_of(inf) < heavypool.FRESH_SINCE:
        return False, f"HeavyGate {inf.get('version', '?')} there, it needs 1.40.1"
    if spc['kind']:
        can, _, why = heavypool.judge(w, inf, s, spc['kind'], android, 0)
        if not can:
            return False, why
    else:
        if spc['need']:
            if spc['need'] not in (inf.get('tools') or []):
                return False, f"no {spc['need']} there"
        elif not inf.get('windows') and not spc['tokens'][0].lower().endswith('.sh'):
            return False, 'a Windows script'
        if float(inf.get('disk_free_gb') or 0) < float(inf.get('disk_floor_gb') or 0):
            return False, 'its disk is too full'
    if lane == 'gpu':
        ok, why = heavysplit.can_take(inf, 'gpu', spc['tokens'], True)
        if not ok:
            return False, why
    if spc['tokens'][0].lower().endswith(('.cmd', '.bat', '.ps1')) and not inf.get('windows') and not spc['kind']:
        return False, 'a Windows script'
    busy = inf.get('gpu_lane' if lane == 'gpu' else 'cpu') or {}
    slots = 1 if lane == 'gpu' else busy.get('slots', 1)
    if busy.get('running', 0) >= slots or busy.get('queued', 0):
        return False, f'its {lane} lane is busy'
    room = heavypool.room_mb(w, inf, s)
    if room < expect:
        return False, f'only {max(room, 0) / 1024:.1f} GB to spare, the job needs {expect / 1024:.1f} GB'
    return True, ''


def expected_mb(s, spc, lane, asked):
    if asked:
        return int(asked)
    if spc['kind']:
        return int((s.get('pool_expect_mb') or {}).get(spc['kind'], s['expect_mb'][lane]))
    return int(s['expect_mb'][lane])


def find(home, s, spc, lane, expect):
    """(name, worker, info) of the worker with the most room that can start it now, else (None, why for each)."""
    d = heavypool.load(home)
    failed = _failed(home, s)
    names = [n for n in d['workers'] if f"{spc['key']}|{n}" not in failed]
    why = {n: 'this command failed there and passed here' for n in d['workers'] if n not in names}
    key = heavypool.project_key(spc['root'])
    for n in [n for n in names if heavypool.claimed(home, n, key)]:
        names.remove(n)
        why[n] = 'another job of this project is there'
    if not names:
        return None, why or {'pool': 'no workers'}
    infos = heavypool.check(home, s, names)
    android = spc['kind'] == 'gradle' and heavypool.is_android(heavypool.gradle_dir(spc['tokens'], os.getcwd()))
    best = None
    for n in names:
        w, inf = d['workers'][n], infos[n]
        ok, reason = fits(inf, w, s, spc, lane, expect, android)
        if not ok:
            why[n] = reason
            continue
        score = heavypool.room_mb(w, inf, s)
        if best is None or score > best[0]:
            best = (score, n, w, inf)
    if best is None:
        return None, why
    return best[1:], why


def run(home, s, spc, found, cwd, name, say, reason, lane, by=None, extra=None, back=None, desktop=False):
    """The trip. Returns (record, None) when the job passed or was stopped by you, else (record or None, why it should
    run here after all)."""
    wname, w, inf = found
    limit = float(s.get('pool_move_max_min') or 0) * 60
    timed_out = []

    def stop():
        timed_out.append(True)
        heavypool.run_ssh(w, ['pool-worker', 'stop', heavypool.project_key(spc['root'])], s, timeout=30)

    timer = threading.Timer(limit, stop) if limit else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        patterns = list(back or [])
        if not spc['kind']:
            patterns.append('**')
        rec = heavypool.trip(home, s, wname, w, inf, cwd, spc['tokens'], spc['kind'], name, say,
                             why=f'moved: {reason}; {wname} could start it now', lane=lane, extra=extra,
                             back=patterns or None, desktop=desktop, by=by,
                             on_success_only=True, made_only=not spc['kind'])
    except heavypool.PoolError as e:
        return None, f'{wname}: {e}'
    finally:
        if timer:
            timer.cancel()
    rec['moved'] = reason
    if rec['exit'] in (0, 130):
        return rec, None
    if timed_out:
        return rec, f'it ran over {s["pool_move_max_min"]} min on {wname} (pool_move_max_min) and was stopped'
    return rec, f"it failed on {wname} (exit {rec['exit']})"


def _failed(home, s):
    try:
        with open(os.path.join(home, FAILED), encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    oldest = time.time() - 86400 * float(s.get('pool_move_forget_days', 7))
    return {k: v for k, v in d.items() if isinstance(v, (int, float)) and v > oldest}


def remember_failed(home, s, spc, wname):
    """It failed on that worker and then passed here: the worker lacks something, so don't send it there again."""
    d = _failed(home, s)
    d[f"{spc['key']}|{wname}"] = time.time()
    try:
        with open(os.path.join(home, FAILED), 'w', encoding='utf-8') as f:
            json.dump(d, f)
    except OSError:
        pass


def worker_tools():
    """The programs this worker can run a moved job with."""
    found = ['python']   # HeavyGate itself runs on it
    found += [t for t in ('node', 'blender', 'pwsh') if shutil.which(t)]
    return found
