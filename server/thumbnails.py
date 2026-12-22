"""Thumbnail toggle for the selection dialog: rows, tooltip and animation."""
import io
import re
import time
import tkinter as tk
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, parse_qs

import customtkinter as ctk

try:
    from PIL import Image, ImageOps, ImageTk
except ImportError:
    Image = None

BG = "#0b0f14"
WIDTH, HEIGHT, GAP = 112, 63, 8  # size at the default window width
SOURCE = (320, 180)
SKELETON = "#2a323c"
DURATION = 0.25  # seconds


def _video_id(url):
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    parts = parsed.path.strip('/').split('/')
    vid = ""
    if host == "youtu.be":
        vid = parts[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        if parsed.path == "/watch":
            vid = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
            vid = parts[1]
    return vid if re.fullmatch(r'[\w-]{11}', vid) else None


def _download(url):
    """Runs in a worker thread, so it must not touch Tk."""
    vid = _video_id(url)
    if not vid:
        return None
    try:
        src = f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"
        with urllib.request.urlopen(src, timeout=10) as resp:
            img = Image.open(io.BytesIO(resp.read())).convert("RGB")
        return ImageOps.fit(img, SOURCE)
    except Exception:
        return None


class ThumbnailRows:
    def __init__(self, root, scrollable):
        self.root = root
        self.canvas = scrollable._parent_canvas
        scale = ctk.ScalingTracker.get_widget_scaling(root)
        self.size = (round(WIDTH * scale), round(HEIGHT * scale))
        self.gap = round(GAP * scale)
        self.rows = []  # (row frame, holder, image label, url, title label)
        self.originals = {}
        self.skeleton = self.resize_job = None
        self.wrap = 460
        self.canvas.bind("<Configure>", self._on_resize, add="+")
        self.enabled = tk.BooleanVar(master=root, value=False)
        self.progress = 0.0
        self.job = None
        self.tip = self.tip_job = None
        self.pool = None

    def add(self, row, title, url, var):
        cb = ctk.CTkCheckBox(row, text="", width=24, variable=var)
        cb.grid(row=0, column=0, padx=(0, 4))

        holder = tk.Frame(row, bg=BG, width=1, height=1, bd=0, highlightthickness=0)
        holder.grid(row=0, column=1)
        holder.pack_propagate(False)
        image = tk.Label(holder, bg=BG, fg="#aab4bf", bd=0, compound="center")
        image.place(relx=0.5, rely=0.5, anchor='center')

        text = ctk.CTkFrame(row, fg_color="transparent")
        text.grid(row=0, column=2, sticky='w')
        name = ctk.CTkLabel(text, text=title, height=24, wraplength=460, justify='left')
        name.pack(anchor='w')
        small = ctk.CTkLabel(text, text=url, height=18, font=ctk.CTkFont(size=11), text_color="#9fbfe6")
        small.pack(anchor='w')

        # The title is no longer part of the checkbox, so keep it clickable.
        for widget in (name, small, image):
            widget.bind("<Button-1>", lambda e, c=cb: c.toggle())

        self.rows.append((row, holder, image, url, name))

    def make_toggle(self, parent):
        cb = ctk.CTkCheckBox(parent, text="", width=24, variable=self.enabled, command=self._toggle)
        tip_text = "Toggle thumbnails"
        if Image is None:
            cb.configure(state="disabled")
            tip_text = "Install pillow to show thumbnails"
        cb.bind("<Enter>", lambda e: self._schedule_tip(cb, tip_text))
        cb.bind("<Leave>", lambda e: self._hide_tip())
        return cb

    def close(self):
        if self.pool:
            self.pool.shutdown(wait=False, cancel_futures=True)

    # Tooltip
    def _schedule_tip(self, widget, text):
        self._hide_tip()
        self.tip_job = self.root.after(350, self._show_tip, widget, text)

    def _show_tip(self, widget, text):
        self.tip_job = None
        self.tip = tk.Toplevel(self.root)
        self.tip.wm_overrideredirect(True)
        self.tip.attributes("-topmost", True)
        tk.Label(self.tip, text=text, bg="#1f2933", fg="white", padx=8, pady=4).pack()
        self.tip.wm_geometry(f"+{widget.winfo_rootx()}+{widget.winfo_rooty() - 32}")

    def _hide_tip(self):
        if self.tip_job:
            self.root.after_cancel(self.tip_job)
            self.tip_job = None
        if self.tip:
            self.tip.destroy()
            self.tip = None

    # Loading starts when the window opens, even while thumbnails are hidden
    def start(self):
        if Image is None:
            return
        self._make_skeleton()
        self.pool = ThreadPoolExecutor(max_workers=6)
        pending = {}
        for i, (_, _, image, url, _) in enumerate(self.rows):
            image.configure(image=self.skeleton)
            pending[i] = self.pool.submit(_download, url)
        self._poll(pending)

    def _poll(self, pending):
        for i, future in list(pending.items()):
            if not future.done():
                continue
            del pending[i]
            picture = future.result()
            if picture is None:
                self.rows[i][2].configure(text="No preview")
            else:
                self.originals[i] = picture
                self._render(i)
        if pending:
            self.root.after(100, self._poll, pending)

    def _make_skeleton(self):
        gray = Image.new("RGB", self.size, SKELETON)
        self.skeleton = ImageTk.PhotoImage(gray, master=self.root)

    def _render(self, i):
        image = self.rows[i][2]
        picture = self.originals[i].resize(self.size, Image.BILINEAR)
        image.photo = ImageTk.PhotoImage(picture, master=self.root)
        image.configure(image=image.photo)

    # Resizing (throttled, so it keeps updating while the window is dragged)
    def _on_resize(self, event):
        if self.resize_job is None:
            self.resize_job = self.root.after(50, self._resize)

    def _resize(self):
        self.resize_job = None
        factor = self.root.winfo_width() / (720 * ctk.ScalingTracker.get_window_scaling(self.root))
        scale = ctk.ScalingTracker.get_widget_scaling(self.root)
        width = min(SOURCE[0], max(64, round(WIDTH * scale * factor)))
        size = (width, round(width * 9 / 16))
        wrap = max(150, round((self.canvas.winfo_width() - width) / scale) - 70)
        if size == self.size and wrap == self.wrap:
            return

        anchor = self._anchor()
        if wrap != self.wrap:
            self.wrap = wrap
            for *_, name in self.rows:
                name.configure(wraplength=wrap)
        if size != self.size:
            self.size = size
            if Image is not None:
                self._make_skeleton()
                for i, (_, _, image, _, _) in enumerate(self.rows):
                    if i in self.originals:
                        self._render(i)
                    else:
                        image.configure(image=self.skeleton)
        self._apply(anchor)

    # Scroll position
    def _anchor(self):
        """The video at the top of the view and its distance from the top edge."""
        top = self.canvas.canvasy(0)
        if top > 0:
            for row, *_ in self.rows:
                if row.winfo_y() + row.winfo_height() / 2 >= top:
                    return row, row.winfo_y() - top
        return None

    def _apply(self, anchor):
        width = max(1, round((self.size[0] + self.gap) * self.progress))
        height = max(1, round(self.size[1] * self.progress))
        for _, holder, *_ in self.rows:
            holder.configure(width=width, height=height)

        self.root.update_idletasks()
        region = self.canvas.bbox("all")
        self.canvas.configure(scrollregion=region)
        if anchor:
            row, offset = anchor
            step = self.canvas.cget("yscrollincrement")
            self.canvas.configure(yscrollincrement=1)  # pixel-exact
            self.canvas.yview_moveto(max(0, row.winfo_y() - offset) / region[3])
            self.canvas.configure(yscrollincrement=step)

    # Animation
    def _toggle(self):
        if self.job:
            self.root.after_cancel(self.job)
        target = 1.0 if self.enabled.get() else 0.0
        self._step(self.progress, target, time.perf_counter(), self._anchor())

    def _step(self, start, target, began, anchor):
        t = min(1.0, (time.perf_counter() - began) / DURATION)
        self.progress = start + (target - start) * t * t * (3 - 2 * t)
        self._apply(anchor)
        self.job = self.root.after(15, self._step, start, target, began, anchor) if t < 1.0 else None
