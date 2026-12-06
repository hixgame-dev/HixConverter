"""Hix Converter desktop UI. Conversion logic lives in engine.py."""

from __future__ import annotations

import faulthandler
import os
import platform
import queue
import threading
import sys
import time
import tempfile
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

_STARTUP_LOG = None
if log_name := os.getenv("HIX_STARTUP_LOG"):
    try:
        _STARTUP_LOG = open(log_name, "x", encoding="utf-8", buffering=1)
    except OSError:
        pass
    else:
        faulthandler.enable(_STARTUP_LOG)


def log_startup(message):
    if _STARTUP_LOG:
        print(message, file=_STARTUP_LOG, flush=True)


log_startup("Loading conversion engine")
import engine as E
log_startup("Conversion engine imported")

UI_FONT = {"darwin": "Helvetica Neue", "win32": "Segoe UI"}.get(sys.platform, "Sans")

try:
    # Native tkdnd is optional; use Tk's file picker on Intel Macs.
    if sys.platform == "darwin" and platform.machine().lower() == "x86_64":
        raise ImportError("Using standard Tk on Intel macOS")
    from tkinterdnd2 import DND_FILES, TkinterDnD
    HAS_DND = True
except ImportError:
    HAS_DND = False


BG, PANEL, PANEL_HI, LINE = "#12101c", "#1b1729", "#241f36", "#332c4a"
INK, MUT, ACCENT = "#f2eefc", "#9a92b8", "#8b5cff"
OK, ERR, WARN = "#3ee08a", "#ff6a7a", "#f0b84b"

# Common formats appear first in the target list.
COMMON = ["pdf", "png", "jpg", "webp", "gif", "tiff",
          "mp4", "mkv", "webm", "mp3", "wav", "flac", "m4a",
          "docx", "odt", "txt", "md", "html", "epub", "rtf",
          "xlsx", "ods", "csv", "json", "yaml", "xml", "zip", "heic", "heif",
          "avif", "srt", "vtt", "ass", "stl", "3mf", "obj", "glb", "parquet", "feather", "jsonl"]


def human_size(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} GB"


def sort_targets(targets) -> list[str]:
    """Common formats first, then alphabetical order."""
    common = [t for t in COMMON if t in targets]
    rest = sorted(t for t in targets if t not in common)
    return common + rest


class Job:
    def __init__(self, path: Path):
        self.path = path
        fe = E.full_ext(path)
        self.ext = fe if fe in E.ARCHIVE_COMPOUND else E.normalize(path.suffix)
        self.targets = E.targets_for(self.ext)
        self.status = "Ready" if self.targets else "Unsupported"


class App:
    def __init__(self, root):
        self.root = root
        self.jobs: dict[str, Job] = {}
        self.outdir: Path | None = None
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.ready = False
        self._target_map: dict[str, str] = {}

        root.title("Hix Converter")
        root.geometry("920x640")
        root.minsize(760, 540)
        root.configure(bg=BG)

        self._style()
        self._ui()
        self._poll()

        # Probe backends in the background so the interface stays responsive.
        threading.Thread(target=self._warm_up, daemon=True).start()

        if HAS_DND:
            root.drop_target_register(DND_FILES)
            root.dnd_bind("<<Drop>>", lambda e: self._add(root.tk.splitlist(e.data)))

    # ------------------------------------------------------------ appearance
    def _style(self):
        s = ttk.Style()
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=BG, foreground=INK, fieldbackground=PANEL,
                    bordercolor=LINE, lightcolor=PANEL, darkcolor=PANEL)
        s.configure("TFrame", background=BG)
        s.configure("TLabel", background=BG, foreground=INK)
        s.configure("Muted.TLabel", background=BG, foreground=MUT, font=(UI_FONT, 9))
        s.configure("Title.TLabel", background=BG, foreground=INK, font=(UI_FONT, 17, "bold"))
        s.configure("TButton", background=PANEL_HI, foreground=INK, borderwidth=0,
                    padding=(14, 8), font=(UI_FONT, 9))
        s.map("TButton", background=[("active", LINE), ("disabled", PANEL)],
              foreground=[("disabled", MUT)])
        s.configure("Accent.TButton", background=ACCENT, foreground="#0f0b1a",
                    font=(UI_FONT, 9, "bold"), padding=(18, 9))
        s.map("Accent.TButton", background=[("active", "#9d76ff"), ("disabled", PANEL)],
              foreground=[("disabled", MUT)])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK,
                    rowheight=30, borderwidth=0)
        s.configure("Treeview.Heading", background=PANEL_HI, foreground=MUT,
                    font=(UI_FONT, 9, "bold"), borderwidth=0, padding=(8, 7))
        s.map("Treeview", background=[("selected", ACCENT)], foreground=[("selected", "#0f0b1a")])
        s.configure("TCombobox", fieldbackground=PANEL_HI, background=PANEL_HI,
                    foreground=INK, arrowcolor=MUT, padding=6)
        s.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=PANEL,
                    borderwidth=0, thickness=6)

    def _ui(self):
        pad = dict(padx=18)

        head = ttk.Frame(self.root)
        head.pack(fill="x", pady=(16, 4), **pad)
        ttk.Label(head, text="Hix Converter", style="Title.TLabel").pack(side="left")
        hint = "Drag and drop files" if HAS_DND else "Add files to get started"
        ttk.Label(head, text=hint, style="Muted.TLabel").pack(side="left", padx=12, pady=(6, 0))
        ttk.Button(head, text="Supported formats", command=self.show_formats).pack(side="right")

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", pady=8, **pad)
        self.add_btn = ttk.Button(bar, text="Add files", command=self.add_files, state="disabled")
        self.add_btn.pack(side="left")
        ttk.Button(bar, text="Remove", command=self.remove_selected).pack(side="left", padx=6)
        ttk.Button(bar, text="Clear all", command=self.clear_all).pack(side="left")
        self.outbtn = ttk.Button(bar, text="Output folder…", command=self.pick_outdir)
        self.outbtn.pack(side="right")

        wrap = ttk.Frame(self.root)
        wrap.pack(fill="both", expand=True, pady=4, **pad)
        self.tree = ttk.Treeview(wrap, columns=("type", "size", "status"),
                                 show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="File")
        self.tree.heading("type", text="Type")
        self.tree.heading("size", text="Size")
        self.tree.heading("status", text="Status")
        self.tree.column("#0", width=310, minwidth=180)
        self.tree.column("type", width=80, anchor="center", stretch=False)
        self.tree.column("size", width=90, anchor="e", stretch=False)
        self.tree.column("status", width=300)
        for tag, col in (("ok", OK), ("bad", ERR), ("skip", WARN), ("ready", MUT)):
            self.tree.tag_configure(tag, foreground=col)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Delete>", lambda e: self.remove_selected())

        search = ttk.Frame(self.root)
        search.pack(fill="x", pady=(3, 0), **pad)
        ttk.Label(search, text="Find format:", style="Muted.TLabel").pack(side="left")
        self.format_query = tk.StringVar(value="")
        ttk.Entry(search, textvariable=self.format_query, width=20).pack(side="left", padx=8)
        ttk.Label(search, text="e.g. WEBP, VTT, STL, JSONL", style="Muted.TLabel").pack(side="left")

        act = ttk.Frame(self.root)
        act.pack(fill="x", pady=(10, 4), **pad)
        ttk.Label(act, text="Output format:", style="Muted.TLabel").pack(side="left")
        self.target = ttk.Combobox(act, state="disabled", width=28, values=[])
        self.target.pack(side="left", padx=8)
        self.convert_btn = ttk.Button(act, text="Convert", style="Accent.TButton",
                                      command=self.start_convert, state="disabled")
        self.convert_btn.pack(side="left", padx=4)
        self.merge_btn = ttk.Button(act, text="Combine images into a PDF",
                                    command=self.merge, state="disabled")
        self.merge_btn.pack(side="left", padx=4)
        self.format_query.trace_add("write", lambda *_: self._refresh())

        self.progress = ttk.Progressbar(self.root, mode="indeterminate", maximum=100)
        self.progress.pack(fill="x", pady=(6, 2), **pad)
        self.progress.start(12)

        foot = ttk.Frame(self.root)
        foot.pack(fill="x", pady=(2, 14), **pad)
        self.status = ttk.Label(foot, text="Checking installed tools…", style="Muted.TLabel")
        self.status.pack(side="left")
        self.caps = ttk.Label(foot, text="", style="Muted.TLabel")
        self.caps.pack(side="right")

    # ------------------------------------------------------------- startup
    def _warm_up(self):
        """The first capability probe can be slow, so it runs in the background."""
        try:
            bs = E.backends()
            n_in = len({e for b in bs for e in b.reads()})
            n_out = len({e for b in bs for e in b.writes()})
            self.events.put(("ready", n_in, n_out))
        except Exception as exc:
            self.events.put(("ready_error", str(exc)))

    def _on_ready(self, n_in, n_out):
        self.ready = True
        self.add_btn.configure(state="normal")
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.caps.configure(text=f"{n_in} input types · {n_out} output types")
        self._refresh()

    def _hints(self):
        messagebox.showinfo(
            "More formats",
            "Install optional tools to enable more formats:\n\n" + "\n".join(E.missing_hints()),
        )

    def show_formats(self):
        win = tk.Toplevel(self.root)
        win.title("Supported formats")
        win.geometry("760x560")
        win.configure(bg=BG)
        note = ("This list reflects the tools installed on your computer.\n"
                "The app checks their capabilities at startup.\n"
                "Some conversions depend on the contents and features of the source file.")
        ttk.Label(win, text=note, style="Muted.TLabel", justify="left").pack(
            anchor="w", padx=14, pady=(12, 6))
        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        txt = tk.Text(frame, bg=PANEL, fg=INK, insertbackground=INK, relief="flat",
                      wrap="word", font="TkFixedFont", padx=12, pady=10)
        sb = ttk.Scrollbar(frame, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        txt.insert("1.0", E.report() if self.ready else "Still checking installed tools…")
        txt.configure(state="disabled")

    # -------------------------------------------------------- file management
    def add_files(self):
        self._add(filedialog.askopenfilenames(title="Choose files to convert"))

    def _add(self, paths):
        if not self.ready or not paths:
            return
        existing = {str(j.path) for j in self.jobs.values()}
        added = 0
        for p in paths:
            path = Path(p)
            if not path.is_file() or str(path) in existing:
                continue
            job = Job(path)
            iid = self.tree.insert("", "end", text=path.name,
                                   values=(job.ext.upper() or "?",
                                           human_size(path.stat().st_size), job.status),
                                   tags=("ready" if job.targets else "bad",))
            self.jobs[iid] = job
            added += 1
        if added:
            if self.outdir is None:
                self.outdir = Path(paths[0]).parent
            self._refresh()

    def remove_selected(self):
        if self.busy:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.jobs.pop(iid, None)
        self._refresh()

    def clear_all(self):
        if self.busy:
            return
        self.tree.delete(*self.tree.get_children())
        self.jobs.clear()
        self._refresh()

    def pick_outdir(self):
        d = filedialog.askdirectory(title="Choose an output folder")
        if d:
            self.outdir = Path(d)
            self._refresh()

    # -------------------------------------------------------------- state
    def _refresh(self):
        if not self.ready:
            return
        tally: dict[str, int] = {}
        for job in self.jobs.values():
            for t in job.targets:
                tally[t] = tally.get(t, 0) + 1

        query = self.format_query.get().strip().lstrip(".").lower()
        ordered = sort_targets([target for target in tally if not query or query in target])
        labels = [f"{t.upper()}  ({tally[t]} file{"s" if tally[t] != 1 else ""})" for t in ordered]
        self._target_map = dict(zip(labels, ordered))

        prev = self.target.get()
        self.target["values"] = labels
        if prev in labels:
            self.target.set(prev)
        elif labels:
            self.target.current(0)
        else:
            self.target.set("")

        self.target.configure(state="readonly" if labels else "disabled")
        self.convert_btn.configure(state="normal" if (labels and not self.busy) else "disabled")

        imgs = sum(1 for j in self.jobs.values() if j.ext in _image_exts())
        pdfs = sum(1 for j in self.jobs.values() if j.ext == "pdf")
        self.merge_btn.configure(
            text="Merge PDFs" if pdfs >= 2 else "Combine images into a PDF",
            state="normal" if (not self.busy and (imgs >= 2 or pdfs >= 2)) else "disabled")

        n = len(self.jobs)
        usable = sum(1 for j in self.jobs.values() if j.targets)
        where = f"→ {self.outdir}" if self.outdir else "→ No output folder selected"
        extra = f" · {n - usable} unsupported" if n and usable != n else ""
        self.status.configure(text=f"{n} file{"s" if n != 1 else ""}{extra}   {where}" if n else "No files added")

    def _set(self, iid, text, tag):
        if self.tree.exists(iid):
            vals = list(self.tree.item(iid, "values"))
            vals[2] = text
            self.tree.item(iid, values=vals, tags=(tag,))

    # --------------------------------------------------------- conversion
    def start_convert(self):
        if self.busy or not self.jobs:
            return
        target = self._target_map.get(self.target.get())
        if not target:
            return
        if not self.outdir:
            self.pick_outdir()
            if not self.outdir:
                return

        todo = [(iid, j) for iid, j in self.jobs.items() if target in j.targets]
        if not todo:
            return
        for iid, job in self.jobs.items():
            if target not in job.targets:
                why = f"already {target.upper()}" if job.ext == target else f"cannot convert to {target.upper()}"
                self._set(iid, f"Skipped — {why}", "skip" if job.targets else "bad")

        self._lock(True)
        self.progress.configure(mode="determinate", value=0, maximum=len(todo))
        threading.Thread(target=self._worker, args=(todo, target, self.outdir), daemon=True).start()

    def _worker(self, todo, target, outdir):
        for i, (iid, job) in enumerate(todo, 1):
            self.events.put(("status", iid, f"Converting… ({i}/{len(todo)})", "ready"))
            try:
                made = E.convert(job.path, target, outdir)
                names = ", ".join(p.name for p in made)
                msg = names if len(names) < 55 else f"Created {len(made)} output files"
                self.events.put(("status", iid, f"✓ {msg}", "ok"))
            except E.ConversionError as exc:
                self.events.put(("status", iid, f"Error: {exc}", "bad"))
            except Exception as exc:
                self.events.put(("status", iid, f"Unexpected error: {exc}", "bad"))
            self.events.put(("progress", i))
        self.events.put(("finish", len(todo)))

    def merge(self):
        if self.busy:
            return
        if not self.outdir:
            self.pick_outdir()
            if not self.outdir:
                return
        imgs = [j.path for j in self.jobs.values() if j.ext in _image_exts()]
        pdfs = [j.path for j in self.jobs.values() if j.ext == "pdf"]
        try:
            out = E.merge_pdfs(pdfs, self.outdir) if len(pdfs) >= 2 \
                else E.images_to_single_pdf(imgs, self.outdir)
        except E.ConversionError as exc:
            messagebox.showerror("Could not merge files", str(exc))
            return
        messagebox.showinfo("Done", f"Created:\n{out}")

    def _lock(self, busy: bool):
        self.busy = busy
        for w in (self.convert_btn, self.merge_btn, self.outbtn, self.add_btn):
            w.configure(state="disabled" if busy else "normal")
        if not busy:
            self._refresh()

    def _poll(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "status":
                    self._set(ev[1], ev[2], ev[3])
                elif kind == "progress":
                    self.progress.configure(value=ev[1])
                elif kind == "finish":
                    self._lock(False)
                    self.progress.configure(value=0)
                    self.status.configure(text=f"Processed {ev[1]} file{"s" if ev[1] != 1 else ""}   → {self.outdir}")
                elif kind == "ready":
                    self._on_ready(ev[1], ev[2])
                elif kind == "ready_error":
                    self.progress.stop()
                    self.status.configure(text=f"Could not start conversion engine: {ev[1]}")
        except queue.Empty:
            pass
        self.root.after(80, self._poll)


_IMG_CACHE = None


def _image_exts() -> set:
    """Image extensions accepted by the PDF merge action."""
    global _IMG_CACHE
    if _IMG_CACHE is None:
        _IMG_CACHE = set()
        for b in E.backends():
            if isinstance(b, (E.ImageBackend, E.MagickBackend)):
                _IMG_CACHE |= b.reads()
    return _IMG_CACHE


def main():
    global HAS_DND
    log_startup("Creating GUI, drag and drop: " + str(HAS_DND))
    try:
        root = TkinterDnD.Tk() if HAS_DND else tk.Tk()
    except (RuntimeError, tk.TclError):
        if not HAS_DND:
            raise
        # Missing platform-specific TkDND binaries must not block the application.
        if tk._default_root is not None:
            tk._default_root.destroy()
        HAS_DND = False
        root = tk.Tk()
    log_startup("GUI root created")
    if len(sys.argv) == 3 and sys.argv[1] == "--smoke":
        root.withdraw()
        app = App(root)
        log_startup("GUI constructed; checking engine and subtitle conversion")
        try:
            with tempfile.TemporaryDirectory(prefix="hix-gui-smoke-") as tmp:
                folder = Path(tmp)
                src = folder / "sample.srt"
                src.write_text("1\n00:00:01,000 --> 00:00:02,250\nHello!\n\n", encoding="utf-8")
                deadline = time.monotonic() + 90
                while not app.ready and time.monotonic() < deadline:
                    root.update()
                    time.sleep(.02)
                assert app.ready, "engine not ready"
                app._add([str(src)])
                app.format_query.set("VTT")
                assert list(app._target_map.values()) == ["vtt"]
                app.start_convert()
                deadline = time.monotonic() + 30
                while app.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(.02)
                result = folder / "sample.vtt"
                assert result.is_file() and "Hello!" in result.read_text(encoding="utf-8")
                Path(sys.argv[2]).write_text("Hix Converter: GUI smoke passed; format filter and SRT-to-VTT conversion verified.\n", encoding="utf-8")
        finally:
            root.destroy()
        return
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
