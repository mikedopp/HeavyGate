"""HeavyGate lane gates: what the strip draws beside and under each job, and what moves when a job changes.

Every job row gets a small gate of dots and, under it, a rail of dots:

    running           gate open,   green rail: time used against the job's usual time (unlit with no past runs)
    waiting for RAM   gate shut,   amber rail: free RAM against what the job needs
    stalled           gate open,   red rail
    on a pool worker  gate open,   dim blue dashes (it is building elsewhere; how far it got is not known here)
    passed            gate open,   full green rail
    failed            gate shut,   broken red rail

When a job changes, dots move across that job's rows only, for about a second: they stream out of the gate as it
starts, pile up against it when it waits for RAM, speed off to the right when the job moves to a worker, bloom back
from the right when it passes and fall off the rail when it fails. Nothing moves on an ordinary refresh.

This module holds the dots (plain numbers, so any machine can test them), the watcher that spots the changes, and on
Windows a click-through window with per-pixel alpha that the moving dots are drawn in. Standard library only.
"""
import math
import sys
import time

COLOR = {'run': (48, 209, 88), 'wait': (255, 170, 51), 'stall': (255, 92, 92), 'move': (77, 163, 255),
         'pass': (48, 209, 88), 'fail': (255, 92, 92), 'free': (74, 82, 100)}
TRACK = (44, 52, 66)   # an unlit rail dot
DURATION_MS = {'start': 1200, 'wait': 1600, 'move': 1300, 'pass': 1300, 'fail': 1400}
FRAME_MS = 33
DONE_HOLD_S = 6.0      # a finished job's row stays this long, so you see how it ended
FIND_TRIES = 3         # reads of the run log before a job that vanished is left without a verdict
BAYER = (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5)   # 4x4 ordered dither


def lit(value, i, j):
    """Ordered dithering: does the dot in column i, row j light up at brightness value (0..1)?"""
    return value * 16 > BAYER[(j & 3) * 4 + (i & 3)] + 0.5


def hexcolor(rgb):
    return '#%02x%02x%02x' % rgb


def mix(rgb, under, a):
    return tuple(round(f * a + b * (1 - a)) for f, b in zip(rgb, under))


# sizes -----------------------------------------------------------------------------------------------------------------
class Metrics:
    """Dot sizes from the strip's line height, so they follow the screen's scaling."""
    def __init__(self, line):
        self.line = max(12, int(line))
        k = max(1.0, self.line / 14)
        self.gate_pitch = max(3, self.line // 4)
        self.gate_dot = self.gate_pitch - 1
        self.gate_w = 4 * self.gate_pitch              # two columns of dots and a gap to the text
        self.pitch = max(4, round(4 * k))              # rail and moving dots
        self.dot = self.pitch - 1


# the still picture -----------------------------------------------------------------------------------------------------
def gate_open(state):
    return state in ('run', 'stall', 'move', 'pass')


def gate_dots(state, m, half):
    """[(x, y, rgb, alpha)] for one line of a gate. half 'top' or 'bottom' of a gate that spans the job's line and its
    rail; an open gate leaves out the two dot rows either side of the seam."""
    c, out = COLOR[state], []
    a = 0.7 if state == 'free' else 1.0
    for r in range(4):
        if gate_open(state) and r == (3 if half == 'top' else 0):
            continue
        y = r * m.gate_pitch
        out.append((0, y, c, a))
        out.append((m.gate_pitch, y, c, a * 0.6))
    return out


def rail_dots(width, state, frac, m):
    """[(x, y, rgb, alpha)] for a rail `width` px wide, two dots high. frac None means the amount isn't known."""
    n, out = max(1, width // m.pitch), []
    for i in range(n):
        for j in range(2):
            u = i / n
            on = False
            if state == 'move':
                on = (i >> 2) % 2 == 0
            elif state != 'free' and frac is not None and u < frac:
                edge = (frac - u) * n
                on = edge > 8 or frac >= 1 or lit(edge / 8, i, j)
            if on and state == 'fail' and u > (frac or 0) - 0.12 and (i * 7 + j * 3) % 5 < 2:
                on = False   # the broken end of a failed job's rail
            rgb = COLOR[state] if on else TRACK
            if on and state == 'move':
                rgb = mix(rgb, TRACK, 0.5)   # dim: this is no progress reading
            out.append((i * m.pitch, j * m.pitch, rgb, 1.0))
    return out


def rail_step(width, frac, m):
    """The rail's fraction in whole dot columns, so the picture is only redrawn when a column changes."""
    return None if frac is None else round(frac * max(1, width // m.pitch))


def fraction(state, job):
    """How much of the rail a job lights, from what is really known about it; None when it isn't."""
    if state == 'wait':
        need = job.get('need_mb')
        return min(max(job.get('free_mb', 0) / need, 0.03), 0.97) if need else None
    if state in ('run', 'stall'):
        usual, took = job.get('usual_s'), job.get('for_s')
        return min(max(took / usual, 0.03), 1.0) if usual and took is not None else None
    if state == 'pass':
        return 1.0
    if state == 'fail':
        usual, took = job.get('usual_s'), job.get('for_s')
        return min(max(took / usual, 0.08), 1.0) if usual and took is not None else 1.0
    return None


def job_state(j):
    if j.get('stalled_s') is not None:
        return 'stall'
    return 'run' if j.get('state') == 'running' else 'wait'


# what moves ------------------------------------------------------------------------------------------------------------
class Box:
    """Where the moving dots of one job go, in pixels inside the overlay: the rows start at `left` (right of the gate),
    the job's line at `top`, and the rail at `rail_y`, `rail_w` wide."""
    def __init__(self, m, rail_w):
        self.m, self.rail_w = m, rail_w
        self.top = round(m.line * 0.45)
        self.left = m.gate_w
        self.rail_y = self.top + m.line + 1
        self.width = m.gate_w + rail_w
        self.height = self.top + 2 * m.line + round(m.line * 1.4)


def wash_dots(kind, p, box, frac=None):
    """[(x, y, rgb, alpha)] of the moving dots at p (0..1) through the animation `kind`; a fifth value is a dot's own
    size."""
    m = box.m
    rgb = COLOR[{'start': 'run'}.get(kind, kind)]
    out = []
    fade = (1 - p) / 0.15 if p > 0.85 else 1.0
    cols, rows = max(1, box.rail_w // m.pitch), 9
    y0 = box.top - round(m.pitch * 1.5)
    for i in range(cols):
        u = i / cols
        for j in range(rows):
            h = abs(j - 4) / 5
            v = 0.0
            if kind == 'start':
                head = p * 1.5 - h * 0.12
                if u < head:
                    v = 1 - (head - u) / 0.4
            elif kind == 'move':
                head = p * p * 1.9 + h * 0.1
                if u < head:
                    v = 1 - (head - u) / 0.3
            elif kind == 'pass':
                v = 1 - abs(math.hypot(1 - u, h * 0.25) - p * 1.5) / 0.28
            elif kind == 'wait':
                pile = min(0.34, p * 0.45)
                if u < pile:
                    v = (1 - u / pile) * 0.9 * (1 - max(0, p - 0.7) / 0.3)
                if u >= pile and 3 <= j <= 5 and (u + p * 1.8) % 0.25 < 0.05 and p < 0.8:
                    v = 0.45
            if v > 0 and lit(v, i, j):
                out.append((box.left + i * m.pitch, y0 + j * m.pitch, rgb, max(0.0, min(1.0, (0.2 + v * 0.5) * fade))))
    if kind == 'start' and p < 0.4:   # the gate's middle dots fade away as it opens
        a = 1 - p / 0.4
        for y in (box.top + m.line - m.gate_pitch, box.top + m.line):
            out.append((0, y, rgb, a, m.gate_dot))
            out.append((m.gate_pitch, y, rgb, a * 0.6, m.gate_dot))
    if kind == 'fail':
        spread = max(m.pitch * 20, box.rail_w * min(frac if frac is not None else 0.4, 1.0))
        spread = min(spread, box.rail_w - m.pitch)
        for k in range(90):
            s = (k * 0.618) % 1
            t = max(0.0, p - (k % 9) * 0.03)
            y = box.rail_y - math.sin(min(1.0, t * 3) * math.pi) * m.pitch * 1.5 + t * t * m.line * 2.2
            if y < box.height - m.dot:
                out.append((box.left + int(s * spread), int(y), rgb, max(0.0, min(1.0, 1 - t))))
    return out


def pixels(dots, w, h, size, strength=1.0):
    """The dots as top-down premultiplied BGRA bytes, w x h: what a per-pixel-alpha window is given."""
    buf = bytearray(w * h * 4)
    for dot in dots:
        x, y, (r, g, b), a = dot[:4]
        s = dot[4] if len(dot) > 4 else size
        a *= strength
        if a <= 0 or x >= w or y >= h or x + s <= 0 or y + s <= 0:
            continue
        x0, x1 = max(0, int(x)), min(w, int(x) + s)
        run = bytes((round(b * a), round(g * a), round(r * a), round(255 * a))) * (x1 - x0)
        for yy in range(max(0, int(y)), min(h, int(y) + s)):
            at = (yy * w + x0) * 4
            buf[at:at + len(run)] = run
    return bytes(buf)


# spotting changes ------------------------------------------------------------------------------------------------------
def lane_key(lane, j):
    return ('lane', lane, j.get('pid'), j.get('queued') or j.get('name'))


def trip_key(r):
    return ('pool', r.get('pool'), r.get('pid'), r.get('queued') or r.get('name'))


def verdict(rec):
    """'pass', 'fail' or None from a run-log record. No exit code, or a worker job that is being run here after all,
    is no verdict."""
    if not rec or rec.get('exit') is None or 'run here instead' in (rec.get('warning') or ''):
        return None
    return 'pass' if rec['exit'] == 0 else 'fail'


def find_run(rows, seen):
    """The newest run-log record of the job `seen` (what Watch remembered about it), or None."""
    queued = seen['job'].get('queued')
    if not queued:
        return None
    for r in reversed(rows):
        if (r.get('queued') == queued and r.get('name') == seen['job'].get('name') and r.get('pool') == seen['pool']
                and (seen['pool'] or r.get('lane') == seen['lane'])):
            return r
    return None


class Watch:
    """Remembers what the last look at the lanes showed. step() returns what happened since, as [(key, kind)] with kind
    start, wait, move, pass or fail, and keeps finished jobs in `done` for DONE_HOLD_S."""
    def __init__(self):
        self.seen, self.gone, self.done, self.primed = {}, {}, [], False

    def current(self, st):
        now = {}
        for L in st['lanes']:
            j = L['job']
            if j:
                state = job_state(j)
                if state == 'wait' and 'need_mb' not in j:
                    state = 'pending'   # has the lane, RAM not checked yet: not news
                now[lane_key(L['lane'], j)] = {'job': dict(j), 'lane': L['lane'], 'pool': None, 'state': state}
        for r in ((st.get('pool') or {}).get('running')) or []:
            now[trip_key(r)] = {'job': dict(r), 'lane': r.get('lane') or 'cpu', 'pool': r.get('pool'), 'state': 'move'}
        return now

    def step(self, st, rows, clock=None):
        """rows() gives the run log, oldest first; it is only read when a job has gone."""
        clock = time.time() if clock is None else clock
        now, events = self.current(st), []
        self.done = [d for d in self.done if d['until'] > clock]
        for key, seen in now.items():
            before = self.seen.get(key) or self.gone.pop(key, None)
            was = before['state'] if before else None
            if not self.primed or was == seen['state']:
                continue
            if seen['state'] == 'move' and not before:
                events.append((key, 'move'))
            elif seen['state'] == 'wait':
                events.append((key, 'wait'))
            elif seen['state'] == 'run' and was in (None, 'wait', 'pending'):
                events.append((key, 'start'))
        away = {s['job'].get('name') for s in now.values() if s['pool']}
        for key, seen in self.seen.items():
            if key not in now and not (not seen['pool'] and seen['job'].get('name') in away):   # moved, not finished
                self.gone[key] = dict(seen, tries=0)
        if self.gone:
            log = rows()
            for key, seen in list(self.gone.items()):
                rec = find_run(log, seen)
                seen['tries'] = seen.get('tries', 0) + 1
                if rec is None and seen['tries'] < FIND_TRIES:
                    continue
                del self.gone[key]
                how = verdict(rec)
                if not how:
                    continue
                job = dict(seen['job'], for_s=round(rec.get('ran_s') or 0))
                self.done.append({'key': key, 'lane': seen['lane'], 'pool': seen['pool'], 'job': job, 'how': how,
                                  'until': clock + DONE_HOLD_S})
                events.append((key, how))
        self.seen, self.primed = now, True
        return events


# the window the moving dots are drawn in (Windows) ---------------------------------------------------------------------
class Overlay:
    """A click-through window with per-pixel alpha, owned by the strip so it stays just above it. It never takes focus
    and never takes a click: the strip underneath gets both."""
    def __init__(self, owner):
        import ctypes
        from ctypes import wintypes

        import heavybar
        self.u32, self.push = heavybar.u32, heavybar.Readout.push
        # WS_EX_LAYERED | TRANSPARENT (clicks fall through) | TOOLWINDOW | NOACTIVATE, on a plain WS_POPUP
        self.hwnd = self.u32.CreateWindowExW(0x80000 | 0x20 | 0x80 | 0x08000000, 'STATIC', None, 0x80000000, 0, 0, 1, 1,
                                             wintypes.HWND(owner), None, None, None)
        if not self.hwnd:
            raise OSError(f'no overlay window (error {ctypes.get_last_error()})')
        self.shown = False

    def draw(self, x, y, w, h, px):
        """Show w x h pixels at screen position x, y. False when Windows refused the pixels."""
        self.u32.SetWindowPos(self.hwnd, None, x, y, w, h, 0x4 | 0x10)   # NOZORDER | NOACTIVATE
        ok = self.push(self.hwnd, w, h, px)
        if not self.shown:
            self.u32.ShowWindow(self.hwnd, 4)   # SW_SHOWNOACTIVATE
            self.shown = True
        return ok

    def close(self):
        if self.hwnd:
            self.u32.DestroyWindow(self.hwnd)
            self.hwnd = None


if __name__ == '__main__':
    sys.exit('heavyfx is part of the HeavyGate tray (heavytray.pyw)')
