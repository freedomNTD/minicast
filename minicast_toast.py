# Slide-in "Now playing" card. Runs in its own process so Tk never competes
# with the tray icon's main loop.  Usage: minicast_toast.py TITLE [IMAGE]
import colorsys
import re
import subprocess
import sys

from PIL import Image, ImageDraw


def _lum(c):
    v = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
         for x in (i / 255 for i in c)]
    return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]


def contrast(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def palette(img):
    """Return (background, text, accent) taken from the artwork."""
    small = img.convert('RGB').resize((64, 64))
    q = small.quantize(colors=8)
    raw = q.getpalette()
    found = [(n, tuple(raw[i * 3:i * 3 + 3])) for n, i in q.getcolors()]
    bg = max(found)[1]
    text = max([(255, 255, 255), (0, 0, 0)], key=lambda c: contrast(bg, c))

    def vivid(entry):
        n, c = entry
        _, s, v = colorsys.rgb_to_hsv(*(x / 255 for x in c))
        return s * v * n ** 0.3 * min(contrast(bg, c), 4)

    accent = max(found, key=vivid)[1]
    # Nudge the accent towards the text colour until it is visible.
    for _ in range(10):
        if contrast(bg, accent) >= 3:
            break
        accent = tuple(int(a * .75 + t * .25) for a, t in zip(accent, text))
    return bg, text, accent


def placeholder():
    img = Image.new('RGB', (256, 256), (40, 42, 54))
    d = ImageDraw.Draw(img)
    d.ellipse((60, 150, 120, 200), fill=(139, 233, 253))
    d.rectangle((108, 60, 120, 175), fill=(139, 233, 253))
    d.polygon([(120, 60), (185, 85), (185, 115), (120, 90)], fill=(139, 233, 253))
    return img


def screen_area(root):
    """(right, top) of the usable area on the primary monitor."""
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)
        return r.right, r.top
    if sys.platform == 'darwin':
        return root.winfo_screenwidth(), 28  # below the menu bar
    try:  # X11 reports all monitors as one screen, so ask for the primary
        out = subprocess.check_output(['xrandr', '--query'], text=True, timeout=2)
        m = re.search(r' primary (\d+)x\d+\+(\d+)\+(\d+)', out)
        if m:
            w, x, y = map(int, m.groups())
            return x + w, y
    except (OSError, subprocess.SubprocessError):
        pass
    return root.winfo_screenwidth(), 0


def fit(text, font, width, lines):
    """Word-wrap (also splitting long/CJK words) and ellipsise."""
    out, cur = [], ''
    for token in re.findall(r'\S+\s*', ' '.join(text.split())):
        if font.measure((cur + token).rstrip()) <= width:
            cur += token
            continue
        if cur:
            out.append(cur.rstrip())
            cur = ''
        for ch in token:
            if font.measure(cur + ch) > width:
                out.append(cur)
                cur = ''
            cur += ch
    out.append(cur.rstrip())
    if len(out) > lines:
        out = out[:lines]
        while out[-1] and font.measure(out[-1] + '…') > width:
            out[-1] = out[-1][:-1]
        out[-1] += '…'
    return '\n'.join(out)


def main(argv):
    title = argv[0] if argv else 'Unknown track'
    try:
        img = Image.open(argv[1]).convert('RGB')
    except Exception:
        img = placeholder()

    win32 = sys.platform == 'win32'
    if win32:
        import ctypes
        user32 = ctypes.windll.user32
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        previous = user32.GetForegroundWindow()

    import tkinter as tk
    from tkinter import font as tkfont
    from PIL import ImageTk, ImageOps

    root = tk.Tk()
    root.withdraw()
    root.overrideredirect(True)
    root.attributes('-topmost', True)
    scale = max(1.0, root.winfo_fpixels('1i') / 96) if win32 else 1.0

    def px(v):
        return int(v * scale)

    w, h, pad, art, margin = px(380), px(112), px(12), px(88), px(16)
    bg, fg, accent = ('#%02x%02x%02x' % c for c in palette(img))
    canvas = tk.Canvas(root, width=w, height=h, bg=bg, highlightthickness=0)
    canvas.place(x=0, y=0)
    photo = ImageTk.PhotoImage(ImageOps.fit(img, (art, art), Image.LANCZOS))
    canvas.create_image(pad, pad, image=photo, anchor='nw')
    font = tkfont.Font(family='Segoe UI' if win32 else 'Helvetica',
                       size=-px(16), weight='bold')
    x = pad * 2 + art
    canvas.create_text(x, h // 2, anchor='w', fill=fg, font=font,
                       text=fit('Now playing: ' + title, font, w - x - pad, 3))
    canvas.create_rectangle(0, h - px(4), w, h, fill=accent, width=0)

    right, top = screen_area(root)
    right, top = right - margin, top + margin

    # The right edge stays put while the window widens, which looks like a
    # slide but never spills onto a monitor to the right of the main one.
    def place(visible):
        visible = max(1, int(visible))
        root.geometry('%dx%d+%d+%d' % (visible, h, right - visible, top))

    place(1)
    if win32:
        root.update_idletasks()
        hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
        # NOACTIVATE | TOOLWINDOW: no focus stealing, no taskbar button
        style = user32.GetWindowLongW(hwnd, -20)
        user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x80)
        try:  # rounded corners on Windows 11
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(ctypes.c_int(2)), 4)
        except Exception:
            pass
    root.deiconify()
    if win32 and previous:
        user32.SetForegroundWindow(previous)

    steps = 20
    closing = []

    def slide(i, out=False):
        t = i / steps
        place(w * ((1 - t ** 3) if out else (1 - (1 - t) ** 3)))
        if i < steps:
            root.after(14, slide, i + 1, out)
        elif out:
            root.destroy()

    def dismiss(*_):
        if not closing:
            closing.append(True)
            slide(1, out=True)

    canvas.bind('<Button-1>', dismiss)
    slide(1)
    root.after(5000, dismiss)
    root.mainloop()


if __name__ == '__main__':
    main(sys.argv[1:])
