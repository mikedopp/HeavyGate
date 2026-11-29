"""HeavyGate: test a connection step by step, when a pool worker or the build cache link says it is down.

    heavy pool test [NAME ...]     each worker (all when none named): name, ping, SSH port, key, login, HeavyGate, ready
    heavy cache test               the build cache: used here, its machine, this PC's link, the cache answering

Each step is {'step', 'status': ok|warn|fail|skip, 'detail', 'fix'}. A step that fails stops the steps that need it
(they show as skipped), so the first failure is the thing to fix. Nothing here changes anything: it only looks.
"""
import ipaddress
import os
import re
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import heavypool as hpool  # noqa: E402
import heavycache as hcache  # noqa: E402

MARK = {'ok': 'OK  ', 'warn': 'WARN', 'fail': 'FAIL', 'skip': 'skip'}


def step(name, status, detail='', fix=''):
    return {'step': name, 'status': status, 'detail': detail, 'fix': fix}


def ssh_target(w):
    """(user, host, port) as ssh itself would use them: `ssh -G` reads the ssh config, so an alias works too."""
    host = w['host']
    user, _, name = host.rpartition('@')
    port = int(w.get('port') or 22)
    try:
        r = subprocess.run(hpool.ssh_exe() + ['-G'] + (['-p', str(w['port'])] if w.get('port') else []) + [host],
                           capture_output=True, text=True, timeout=10, creationflags=hpool.NO_WINDOW,
                           stdin=subprocess.DEVNULL)
        conf = dict(line.split(' ', 1) for line in r.stdout.splitlines() if ' ' in line)
        name = conf.get('hostname') or name
        port = int(conf.get('port') or port)
        user = conf.get('user') or user
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return user, name, port


def is_address(name):
    try:
        ipaddress.ip_address(name.split('%')[0])
        return True
    except ValueError:
        return False


def lookup(name, port):
    """[(family, address)] for the name, IPv4 first, or raises OSError."""
    seen, out = set(), []
    for fam, _, _, _, sa in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM):
        if sa[0] not in seen:
            seen.add(sa[0])
            out.append((fam, sa[0]))
    return sorted(out, key=lambda x: x[0] != socket.AF_INET)


def ping(address, timeout_ms=1500):
    """(answered, 'time' or why). Windows' ping exits 0 for "Destination host unreachable" too, so a reply needs TTL=."""
    win = os.name == 'nt'
    cmd = (['ping', '-n', '1', '-w', str(timeout_ms)] if win else ['ping', '-c', '1', '-W', str(max(1, timeout_ms // 1000))])
    if ':' in address:
        cmd.insert(1, '-6')
    try:
        r = subprocess.run(cmd + [address], capture_output=True, text=True, timeout=timeout_ms / 1000 + 5,
                           creationflags=hpool.NO_WINDOW, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    out = r.stdout + r.stderr
    m = re.search(r'time[=<]\s*([\d.]+)\s*ms', out)
    if (re.search(r'ttl=', out, re.I) or (not win and r.returncode == 0)) and m:
        return True, ('<1 ms' if 'time<' in out else f'{float(m.group(1)):.0f} ms')
    if 'unreachable' in out.lower():
        return False, 'unreachable'
    return False, 'no reply'


def port_open(addresses, port, timeout=4):
    """('open', address, banner) | ('refused', address, '') | ('timeout', None, '') trying each address in turn."""
    refused = None
    for _, addr in addresses:
        try:
            with socket.create_connection((addr, port), timeout=timeout) as c:
                c.settimeout(3)
                try:
                    banner = c.recv(256).decode('ascii', 'replace').strip().splitlines()[0]
                except (OSError, IndexError):
                    banner = ''
                return 'open', addr, banner
        except ConnectionRefusedError:
            refused = refused or addr
        except OSError:
            pass
    return ('refused', refused, '') if refused else ('timeout', None, '')


def login_fix(err, w, name):
    """(detail, fix) for an ssh login that failed, from ssh's own words."""
    e = err or ''
    low = e.lower()
    key = w.get('key') or 'the pool key'
    if 'remote host identification has changed' in low:
        return ('its host key is not the one saved for it',
                f'A reinstall, or a different machine now has this address. Check which machine is at {name} first; '
                f'when it is the right one: ssh-keygen -R {name}, then ssh -i "{key}" {w["host"]} once and accept it.')
    if 'host key verification failed' in low:
        return ('its host key is not saved here yet (first contact)',
                f'Run ssh -i "{key}" {w["host"]} once in a terminal, check the fingerprint and answer yes.')
    if 'unprotected private key' in low or 'bad permissions' in low:
        return ('ssh will not use the key: other accounts can read it',
                f'Let only your account and SYSTEM read {key} (icacls), then test again.')
    if 'permission denied' in low:
        return ('it refused the key',
                'Add the pool key\'s .pub line to the account there: ~/.ssh/authorized_keys, and on Windows for an '
                'admin account C:\\ProgramData\\ssh\\administrators_authorized_keys (only Administrators and SYSTEM '
                'may read it).')
    if 'no such file' in low and key in e:
        return ('the key file is missing here', f'Put the key back at {key} or add the worker again with --key.')
    if 'kex_exchange_identification' in low or 'connection closed' in low or 'connection reset' in low:
        return ('it closed the connection before the login',
                'Its SSH server is up but dropped us: too many logins at once, or a firewall/security tool cutting '
                'SSH. Test again in a minute; if it repeats, look at its SSH server log.')
    if 'timed out' in low:
        return ('the login timed out', 'It answered on the port but not in time: it may be busy or asleep. Test again.')
    return (hpool.last_line(e) or 'ssh failed', '')


def test_worker(name, w, s, local_version, say=None):
    """The steps for one pool worker. say(step) is called as each one finishes (the window shows them live)."""
    out = []

    def add(st):
        out.append(st)
        if say:
            say(st)
        return st

    def skip_rest(after):
        for n in [x for x in WORKER_STEPS if x not in [o['step'] for o in out]]:
            add(step(n, 'skip', f'needs "{after}" to pass first'))
        return out

    user, host, port = ssh_target(w)
    # 1. the name
    if is_address(host):
        addresses = [(socket.AF_INET6 if ':' in host else socket.AF_INET, host)]
        add(step('Name lookup', 'ok', f'{host} is an address (no lookup needed)'))
    else:
        try:
            addresses = lookup(host, port)
            add(step('Name lookup', 'ok', f"{host} is {', '.join(a for _, a in addresses[:3])}"))
        except OSError as e:
            add(step('Name lookup', 'fail', f'{host} is not known here ({e.strerror or e})',
                     'The machine is off, asleep or not on this network (names like this are answered by the machine '
                     'itself). Or put its address in the pool: heavy pool remove, then add USER@ADDRESS.'))
            return skip_rest('Name lookup')
    # 2. ping: a firewall may drop it, so no reply is only a warning
    v4 = [a for f, a in addresses if f == socket.AF_INET]
    target = v4[0] if v4 else addresses[0][1]
    answered, how = ping(target)
    pinged = answered
    add(step('Ping', 'ok' if answered else 'warn', f'{target}: {how}',
             '' if answered else 'No reply can be a firewall that drops ping; the next step says whether it is there.'))
    # 3. the SSH port
    state, addr, banner = port_open(addresses, port)
    if state == 'open':
        # ssh tries the name's addresses in its own order (IPv6 first on Windows); one that hangs costs a whole
        # ConnectTimeout on every login, and can make a busy moment fail outright
        silent = [a for _, a in addresses if a != addr and port_open([(0, a)], port, timeout=3)[0] == 'timeout']
        if silent:
            add(step('SSH port', 'warn', f'{addr} answers' + (f': {banner}' if banner else '') +
                     f"; {', '.join(silent)} does not",
                     f'ssh may try {silent[0]} first and wait out its timeout on every login. Allow SSH from it too '
                     '(Windows worker, elevated: Set-NetFirewallRule -Name HeavyGate-SSH-LAN -RemoteAddress '
                     "@('<your LAN, like 192.0.2.0/24>','fe80::/10')), or use the worker's IPv4 address in the pool."))
        else:
            add(step('SSH port', 'ok', f'{addr} answers' + (f': {banner}' if banner else '')))
    elif state == 'refused':
        add(step('SSH port', 'fail', f'{addr} is on but refused port {port}: no SSH server running',
                 'Start it there. Windows: Start-Service sshd (and Set-Service sshd -StartupType Automatic). '
                 'Linux: sudo systemctl enable --now ssh.'))
        return skip_rest('SSH port')
    else:
        add(step('SSH port', 'fail', f'no answer on port {port}',
                 ('It answers ping, so a firewall there is blocking SSH: allow TCP ' + str(port) + ' from this '
                  'network.') if pinged else
                 'The machine is off, asleep, on another network, or its address changed (check the router\'s '
                 'client list; a reserved address keeps it the same).'))
        return skip_rest('SSH port')
    # 4. the key file
    key = w.get('key')
    if key and not os.path.exists(key):
        add(step('Key file', 'fail', f'{key} is missing', f'Put the key back at {key}, or add the worker again with '
                 '--key.'))
        return skip_rest('Key file')
    add(step('Key file', 'ok', key or 'none set: ssh uses your default key and ssh config'))
    # 5. the login itself
    t0 = time.time()
    try:
        r = subprocess.run(hpool.ssh_base(w, s) + ['echo heavygate-ok'], capture_output=True, text=True,
                           timeout=int(s.get('pool_ssh_timeout_s', 8)) + 20, creationflags=hpool.NO_WINDOW,
                           stdin=subprocess.DEVNULL)
        code, text, err = r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        code, text, err = 124, '', 'timed out'
    except OSError as e:
        code, text, err = 255, '', f'could not start ssh: {e}'
    if code == 0 and 'heavygate-ok' in text:
        add(step('SSH login', 'ok', f'as {user or "you"}, in {time.time() - t0:.1f} s'))
    else:
        detail, fix = login_fix(err, w, host)
        add(step('SSH login', 'fail', detail, fix))
        return skip_rest('SSH login')
    # 6. HeavyGate there
    inf = hpool.info(w, s)
    if not inf.get('ok'):
        why = inf.get('why') or 'no answer'
        fix = (f'Copy it there: heavy pool install {name}.' if hpool.is_windows(w) else
               'Install it there (git checkout of HeavyGate, ./install.sh).') if 'no pool support' in why else ''
        add(step('HeavyGate there', 'fail', why, fix))
        return skip_rest('HeavyGate there')
    ver = inf.get('version') or '?'
    if ver != local_version:
        add(step('HeavyGate there', 'warn', f'{ver}, this PC has {local_version}',
                 f'Update it: heavy pool install {name}.' if hpool.is_windows(w) else
                 'Update it from this PC (its checkout follows this one).'))
    else:
        add(step('HeavyGate there', 'ok', f"{ver}, {inf.get('os', '?')}, {inf.get('cores', '?')} cores"))
    # 7. room for a job
    mine = {'reserve_mb': w['reserve_mb']} if w.get('reserve_mb') is not None else {}
    can, now, why = hpool.judge(mine, inf, s, None, False, int((s.get('pool_expect_mb') or {}).get('gradle', 2500)))
    kinds = ', '.join(inf.get('kinds') or []) or 'no build tools found'
    if now:
        add(step('Ready for jobs', 'ok', f"{inf.get('mem_free_mb', 0) / 1024:.1f} GB free; builds {kinds}"))
    else:
        add(step('Ready for jobs', 'warn' if can else 'fail', why, ''))
    return out


WORKER_STEPS = ['Name lookup', 'Ping', 'SSH port', 'Key file', 'SSH login', 'HeavyGate there', 'Ready for jobs']


def test_cache(s, hg, say=None, relay_running=None):
    """The build cache's steps: used here, its machine over SSH, this PC's link (the tray's), the cache answering.
    relay_running is the tray's own word for its link (None: not known, look at the port)."""
    out = []

    def add(st):
        out.append(st)
        if say:
            say(st)
        return st

    def skip_rest(after):
        for n in [x for x in CACHE_STEPS if x not in [o['step'] for o in out]]:
            add(step(n, 'skip', f'needs "{after}" to pass first'))
        return out

    if not s.get('cache_url'):
        add(step('Cache set up', 'fail', 'no build cache is set up', 'heavy cache setup NAME runs one on a pool worker.'))
        return skip_rest('Cache set up')
    state, url = hcache.client_state()
    if state != 'on':
        add(step('Cache set up', 'warn', f"on {s.get('cache_host')}, but this PC's builds don't use it",
                 'heavy cache on (every Gradle build here and on the pool workers uses it).'))
    else:
        add(step('Cache set up', 'ok', f"on {s.get('cache_host')}, used here"))
    n, w = hg.cache_worker(s)
    if not w:
        add(step('Cache machine', 'fail', f"{s.get('cache_host')} is not in the pool any more",
                 'heavy pool add it again, or heavy cache setup NAME on another worker.'))
        return skip_rest('Cache machine')
    try:
        r = subprocess.run(hpool.ssh_base(w, s) + ['echo heavygate-ok'], capture_output=True, text=True,
                           timeout=int(s.get('pool_ssh_timeout_s', 8)) + 20, creationflags=hpool.NO_WINDOW,
                           stdin=subprocess.DEVNULL)
        ok, err = r.returncode == 0 and 'heavygate-ok' in r.stdout, r.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        ok, err = False, str(e)
    if not ok:
        detail, fix = login_fix(err, w, w['host'])
        add(step('Cache machine', 'fail', f'{n}: ' + (hpool.reach_hint(err) or detail),
                 fix or f'Test the worker itself: heavy pool test {n}.'))
        return skip_rest('Cache machine')
    add(step('Cache machine', 'ok', f'{n} ({w["host"]}) takes SSH logins'))
    port = int(s.get('cache_port') or 8815)
    try:
        socket.create_connection(('127.0.0.1', port), timeout=2).close()
        listening = True
    except OSError:
        listening = False
    if relay_running is False or not listening:
        add(step('Link from this PC', 'fail', f'nothing on 127.0.0.1:{port}' +
                 (' (the tray says its link is not running)' if relay_running is False else ''),
                 'The tray keeps this link and starts it again every minute; start the tray (heavy tray) if it is '
                 'not running, or heavy cache tunnel to run the link in a window. If another program took port '
                 f'{port}, set cache_port to a free one.'))
        return skip_rest('Link from this PC')
    add(step('Link from this PC', 'ok', f'127.0.0.1:{port} -> ssh -> {n}'))
    st = hcache.stats(s['cache_url'], s.get('cache_token') or '', timeout=20)   # first request may wake it up
    if st.get('error'):
        e = st['error']
        add(step('Cache answers', 'fail', e,
                 'The password here and there differ: heavy cache setup ' + n + ' again.' if '401' in e else
                 f'The cache service on {n} did not answer: on {n}, systemctl --user status heavygate-cache.socket.'))
        return out
    add(step('Cache answers', 'ok', hcache.stats_line(st)))
    return out


CACHE_STEPS = ['Cache set up', 'Cache machine', 'Link from this PC', 'Cache answers']


def verdict(steps):
    """(status, one line): the first failure, else the first warning, else all good."""
    for want in ('fail', 'warn'):
        for st in steps:
            if st['status'] == want:
                return want, f"{st['step']}: {st['detail']}"
    return 'ok', 'all steps passed'


def report(title, steps):
    lines = [title]
    for st in steps:
        lines.append(f"  {MARK[st['status']]}  {st['step']:<18} {st['detail']}")
        if st.get('fix') and st['status'] in ('fail', 'warn'):
            lines.append(f"{'':26}-> {st['fix']}")
    status, line = verdict(steps)
    lines.append(f"  => {'OK' if status == 'ok' else status.upper()}: {line}")
    return '\n'.join(lines)
