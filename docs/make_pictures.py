"""Make the README pictures of the strip: still PNGs (busy, short of RAM, all lanes, shutdown countdown) and animated
GIFs of the lane gates' moving dots.

    python docs/make_pictures.py [OUT_DIR]      (Windows; needs Pillow for the GIF; default OUT_DIR is docs/)

The strip is drawn with made-up jobs (the selftest's sample lanes), never the real ones, and only ever 1% opaque on
screen. The moving dots are drawn with the same code the tray uses and laid over a capture of the strip, frame by frame.
"""
import os
import runpy
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault('HEAVYGATE_GUARD', 'off')

from PIL import Image, ImageChops  # noqa: E402

tray = runpy.run_path(os.path.join(ROOT, 'heavytray.pyw'), run_name='heavytray_pictures')
hfx = tray['hfx']

STILLS = {'busy': 'strip-busy.png', 'ram': 'strip.png'}   # the README's pictures, now with their gates
HOLD_MS = 700   # the still picture between two animations
SCENES = [   # (state, which row's job, animation, caption)
    ('busy', 0, 'start', 'a job starts: dots stream out of the gate'),
    ('ram', 0, 'wait', 'it waits for RAM: dots pile up against the shut gate'),
    ('pool', 0, 'move', 'it moves to a pool worker: dots speed off to the right'),
    ('done-pass', 0, 'pass', 'it passed: dots bloom back along a full rail'),
    ('done-fail', 0, 'fail', 'it failed: dots fall off the broken rail'),
]


def bgra_image(w, h, data):
    return Image.frombuffer('RGBA', (w, h), bytes(data), 'raw', 'BGRA', 0, 1).convert('RGB')


def settled_bits(s):
    """What the strip draws once it has finished repainting: right after it changes size, part of the window is not
    painted yet, so wait for two identical, non-black grabs in a row (as Strip.capture does)."""
    last = None
    for _ in range(40):
        s.win.update()
        time.sleep(0.05)
        s.win.update()
        got = s.grab_bits()
        if last == got[1:] and any(got[3][i] for i in range(0, len(got[3]), 4)):
            break
        last = got[1:]
    return got


def main(out):
    os.makedirs(out, exist_ok=True)
    app = tray['App']()
    s = app.strip
    app.prefs = {}
    s.prefs = app.prefs
    s.alpha_override = 0.01
    s.animate = False
    s.anchor = s.saved_anchor()
    states, biggest, hist = tray['sample_states'](), [('chrome', 4100), ('Spotify', 1020)], tray['demo_history']()
    b = states['busy']   # past runs, so the time rails are lit
    b['lanes'][0]['job'].update(usual_s=4226, runs=4, left_s=3974)
    for q in b['lanes'][0]['queue']:
        q.update(usual_s=220, runs=5)
    b['lanes'][1]['job'].update(usual_s=367, runs=4, left_s=302)
    b['eta'] = {'done_in_s': 4414, 'done_at': '23:41', 'unknown': []}

    def ended(how, secs):
        return {'key': ('lane', 'cpu', 1, 'x'), 'lane': 'cpu', 'pool': None, 'how': how,
                'job': {'name': 'AppDemo build', 'for_s': secs}, 'until': time.time() + 600}
    states['done-pass'] = dict(states['idle'], done=[ended('pass', 124)])
    states['done-fail'] = dict(states['idle'], done=[ended('fail', 48)])

    frames, durations, size = [], [], None

    def save_gif(path, frs, durs):
        W, H = max(f.width for f in frs), max(f.height for f in frs)
        bg = frs[0].getpixel((1, 1))
        out_frames = []
        for f in frs:   # one size for every frame: the strip's height changes with its rows
            c = Image.new('RGB', (W, H), bg)
            c.paste(f, (0, H - f.height))   # the strip grows upward from the clock
            out_frames.append(c.convert('P', palette=Image.Palette.ADAPTIVE, colors=128))
        out_frames[0].save(path, save_all=True, append_images=out_frames[1:], duration=durs, loop=0, optimize=True,
                           disposal=1)
        print(f'{len(out_frames)} frames, {W}x{H} -> {path} ({os.path.getsize(path) // 1024} KB)')

    for name, row, kind, caption in SCENES:
        start = len(frames)
        s.show(states[name], biggest, hist=hist)
        if name in STILLS:
            s.capture(os.path.join(out, STILLS[name]))
        ok, w, h, data = settled_bits(s)
        base = bgra_image(w, h, data)
        size = size or (w, h)
        keys = list(s.lines)
        key = keys[min(row, len(keys) - 1)]
        info = s.text.dlineinfo(f'{s.lines[key]}.0')
        box = hfx.Box(s.fx, s.rail_w)
        ox = s.text.winfo_rootx() + info[0] - s.win.winfo_rootx()
        oy = s.text.winfo_rooty() + info[1] - box.top - s.win.winfo_rooty()
        frac = (s.marks.get(key) or {}).get('frac')
        frames.append(base)
        durations.append(HOLD_MS)
        n = hfx.DURATION_MS[kind] // hfx.FRAME_MS
        for i in range(n):
            px = hfx.pixels(hfx.wash_dots(kind, i / n, box, frac), box.width, box.height, s.fx.dot)
            dots = Image.frombuffer('RGBA', (box.width, box.height), px, 'raw', 'BGRA', 0, 1)
            # the pixels are premultiplied: out = dots + base * (1 - alpha)
            under = base.crop((ox, oy, ox + box.width, oy + box.height)).convert('RGBA')
            r1, g1, b1, a1 = dots.split()
            r0, g0, b0, _ = under.split()
            inv = a1.point(lambda v: 255 - v)
            chans = [ImageChops.add(c1, ImageChops.multiply(c0, inv)) for c1, c0 in ((r1, r0), (g1, g0), (b1, b0))]
            mixed = Image.merge('RGB', chans)
            frame = base.copy()
            frame.paste(mixed, (ox, oy))
            frames.append(frame)
            durations.append(hfx.FRAME_MS)
        frames.append(base)   # it ends back on the still picture
        durations.append(HOLD_MS)
        print(f'{name}: {kind}, {n} frames ({caption})')
        save_gif(os.path.join(out, f'gates-{kind}.gif'), frames[start:], durations[start:])
    s.show(states['all'], biggest, hist=hist)
    s.capture(os.path.join(out, 'strip-all.png'))
    # the shutdown countdown: lanes idle, three seconds left (made up here; nothing is armed)
    s.show(dict(states['idle'], power={'phase': 'countdown', 'secs': 3.0}), biggest, hist=hist)
    s.capture(os.path.join(out, 'strip-shutdown.png'))
    s.hide()
    save_gif(os.path.join(out, 'gates.gif'), frames, durations)


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else HERE)
