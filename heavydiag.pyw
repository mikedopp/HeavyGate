"""HeavyGate: test a connection, in a window. The strip's "test" link, or "Test a connection" in the tray menu.

    pythonw heavydiag.pyw NAME          a pool worker, step by step: name, ping, SSH port, key, login, HeavyGate, ready
    pythonw heavydiag.pyw cache         the build cache: used here, its machine, this PC's link, the cache answering
    python heavydiag.pyw --selftest DIR draw it with sample steps, save window.png, test nothing

Steps show as each one finishes. The first failure is the thing to fix; its fix is written under it. It only looks:
nothing is changed on either machine.
"""
import os
import sys
import threading
import tkinter as tk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import heavydiag  # noqa: E402
import heavygate as hg  # noqa: E402
import heavypool as hpool  # noqa: E402

BG, PANEL, FG, DIM, ACCENT = '#15191f', '#1d232b', '#e6e9ee', '#8b95a3', '#5fb3f0'
COLOR = {'ok': '#30d158', 'warn': '#ffaa33', 'fail': '#ff5c5c', 'skip': '#5b6472', 'wait': '#8b95a3'}
ICON = {'ok': '✓', 'warn': '!', 'fail': '✕', 'skip': '–', 'wait': '…'}
FONT, SMALL, BOLD, BIG = ('Segoe UI', 10), ('Segoe UI', 9), ('Segoe UI Semibold', 10), ('Segoe UI Semibold', 12)
WIDTH = 560


class Window:
    def __init__(self, root, target, sample=None):
        self.root, self.target, self.sample = root, target, sample
        self.cache = target == 'cache'
        ws = {} if sample is not None else hpool.load(hg.home())['workers']
        self.worker = ws.get(target) if sample is None else {'host': 'you@laptop-x'}
        where = 'the build cache' if self.cache else f"{target} ({(self.worker or {}).get('host', '?')})"
        root.title(f'HeavyGate: test {target}')
        root.configure(bg=BG)
        root.minsize(WIDTH, 300)
        head = tk.Frame(root, bg=BG)
        head.pack(fill='x', padx=14, pady=(12, 4))
        tk.Label(head, text=f'Connection test: {where}', bg=BG, fg=FG, font=BIG, anchor='w').pack(fill='x')
        self.verdict = tk.Label(head, text='', bg=BG, fg=DIM, font=BOLD, anchor='w', justify='left',
                                wraplength=WIDTH - 30)
        self.verdict.pack(fill='x', pady=(4, 0))
        self.list = tk.Frame(root, bg=PANEL, padx=10, pady=8)
        self.list.pack(fill='both', expand=True, padx=14, pady=8)
        foot = tk.Frame(root, bg=BG)
        foot.pack(fill='x', padx=14, pady=(0, 12))
        tk.Label(foot, text='Only looks: nothing is changed on either machine.', bg=BG, fg=DIM, font=SMALL,
                 anchor='w').pack(fill='x', pady=(0, 6))
        row = tk.Frame(foot, bg=BG)
        row.pack(fill='x')
        self.again = self.button(row, 'Test again', self.run, primary=True)
        self.button(row, 'Copy report', self.copy)
        self.button(row, 'Done', root.destroy, side='right')
        root.bind('<Escape>', lambda e: root.destroy())
        self.steps, self.busy = [], False
        self.run()

    def button(self, parent, text, fn, primary=False, side='left'):
        b = tk.Button(parent, text=text, command=fn, font=FONT, relief='flat', bd=0, padx=12, pady=4,
                      bg=ACCENT if primary else PANEL, fg='#0b1220' if primary else FG, activebackground=FG,
                      activeforeground=BG, cursor='hand2', highlightthickness=1, highlightbackground='#2c3440')
        b.pack(side=side, padx=(0, 6) if side == 'left' else (6, 0))
        return b

    def names(self):
        return heavydiag.CACHE_STEPS if self.cache else heavydiag.WORKER_STEPS

    def draw(self):
        for c in self.list.winfo_children():
            c.destroy()
        done = {st['step']: st for st in self.steps}
        for name in self.names():
            st = done.get(name) or {'step': name, 'status': 'wait', 'detail': 'testing…' if self.busy else ''}
            line = tk.Frame(self.list, bg=PANEL)
            line.pack(fill='x', pady=3)
            tk.Label(line, text=ICON[st['status']], bg=PANEL, fg=COLOR[st['status']], font=BIG, width=2,
                     anchor='n').pack(side='left', anchor='n')
            body = tk.Frame(line, bg=PANEL)
            body.pack(side='left', fill='x', expand=True)
            tk.Label(body, text=name, bg=PANEL, fg=FG if st['status'] != 'skip' else DIM, font=BOLD,
                     anchor='w').pack(fill='x')
            if st.get('detail'):
                tk.Label(body, text=st['detail'], bg=PANEL, fg=DIM, font=SMALL, anchor='w', justify='left',
                         wraplength=WIDTH - 90).pack(fill='x')
            if st.get('fix') and st['status'] in ('fail', 'warn'):
                tk.Label(body, text='→ ' + st['fix'], bg=PANEL, fg=COLOR[st['status']], font=SMALL, anchor='w',
                         justify='left', wraplength=WIDTH - 90).pack(fill='x', pady=(2, 0))
        if self.busy:
            self.verdict.configure(text='Testing…', fg=DIM)
        elif self.steps:
            status, line = heavydiag.verdict(self.steps)
            self.verdict.configure(text=('All good: ' if status == 'ok' else 'Problem: ' if status == 'fail'
                                         else 'Works, with a warning: ') + line, fg=COLOR[status])

    def run(self):
        if self.busy:
            return
        if not self.cache and not self.worker:
            self.steps = [heavydiag.step(self.names()[0], 'fail', f'no pool worker named {self.target}',
                                         'heavy pool lists them; heavy pool add NAME USER@HOST adds one.')]
            self.draw()
            return
        self.busy, self.steps = True, []
        self.again.configure(state='disabled', text='Testing…')
        self.draw()

        def say(st):
            self.root.after(0, lambda: (self.steps.append(st), self.draw()))

        def work():
            try:
                if self.sample is not None:
                    for st in self.sample:
                        say(st)
                elif self.cache:
                    heavydiag.test_cache(hg.settings(), hg, say=say)
                else:
                    heavydiag.test_worker(self.target, self.worker, hg.settings(), hg.VERSION, say=say)
            except Exception as e:
                say(heavydiag.step('Test', 'fail', f'the test itself failed: {e!r}'))
            self.root.after(0, finish)

        def finish():
            self.busy = False
            self.again.configure(state='normal', text='Test again')
            self.draw()
        threading.Thread(target=work, daemon=True).start()

    def copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(heavydiag.report(f'HeavyGate {hg.VERSION}: test {self.target}', self.steps))
        self.verdict.configure(text='Report copied.', fg=DIM)
        self.root.after(1500, self.draw)


SAMPLE = [heavydiag.step('Name lookup', 'ok', 'laptop-x is 192.0.2.50, fe80::1'),
          heavydiag.step('Ping', 'ok', '192.0.2.50: 4 ms'),
          heavydiag.step('SSH port', 'warn', '192.0.2.50 answers: SSH-2.0-OpenSSH_for_Windows_9.5; fe80::1 does not',
                         'ssh may try fe80::1 first and wait out its timeout on every login. Allow SSH from it too.'),
          heavydiag.step('Key file', 'ok', r'C:\keys\worker_key'),
          heavydiag.step('SSH login', 'fail', 'it refused the key',
                         "Add the pool key's .pub line to the account there: ~/.ssh/authorized_keys."),
          heavydiag.step('HeavyGate there', 'skip', 'needs "SSH login" to pass first'),
          heavydiag.step('Ready for jobs', 'skip', 'needs "SSH login" to pass first')]


def selftest(out):
    os.makedirs(out, exist_ok=True)
    root = tk.Tk()
    Window(root, 'laptop', sample=SAMPLE)
    root.geometry(f'{WIDTH}x560+40+40')
    root.update()
    root.after(800, lambda: (save_png(root, os.path.join(out, 'window.png')), root.destroy()))
    root.mainloop()
    print(os.path.join(out, 'window.png'))
    return 0


def save_png(root, path):
    try:
        from PIL import ImageGrab
        x, y = root.winfo_rootx(), root.winfo_rooty()
        ImageGrab.grab((x, y, x + root.winfo_width(), y + root.winfo_height())).save(path)
    except Exception as e:
        print('no picture:', e)


def main():
    if '--selftest' in sys.argv:
        return selftest(sys.argv[sys.argv.index('--selftest') + 1])
    target = sys.argv[1] if len(sys.argv) > 1 else 'cache'
    if hg.WIN:
        try:   # one window per target: a second click doesn't open it twice
            import ctypes
            ctypes.windll.kernel32.CreateMutexW(None, False, 'Local\\HeavyGateTest-' + target)
            if ctypes.windll.kernel32.GetLastError() == 183:
                return 0
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    Window(root, target)
    root.update_idletasks()
    w, h = max(WIDTH, root.winfo_reqwidth()), max(420, root.winfo_reqheight())
    root.geometry(f'{w}x{h}+{root.winfo_screenwidth() - w - 40}+{root.winfo_screenheight() - h - 120}')
    root.attributes('-topmost', True)
    root.after(800, lambda: root.attributes('-topmost', False))
    root.mainloop()
    return 0


if __name__ == '__main__':
    sys.exit(main())
