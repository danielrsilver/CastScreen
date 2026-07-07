#!/usr/bin/env python3
"""CastScreen — cast a window or your entire desktop to a Chromecast (Windows).

Setup (one time)
----------------
1. Python 3.9+        https://python.org  (tick "Add python.exe to PATH")
2. FFmpeg             winget install Gyan.FFmpeg     (reopen terminal after)
3. pychromecast       pip install pychromecast
4. Optional, for system audio: install "screen-capture-recorder"
   (github.com/rdp/screen-capture-recorder-to-video-windows-free), which
   adds the "virtual-audio-capturer" device, then tick "Cast system audio".

Run
---
    python cast_screen.py

On first start Windows Firewall will ask to allow Python — allow it on
PRIVATE networks, or the Chromecast can't pull the stream from this PC.

How it works
------------
FFmpeg grabs the desktop or a window (gdigrab), encodes H.264 into a
fragmented MP4 stream, a tiny local HTTP server exposes it, and the
Chromecast's Default Media Receiver plays that URL.

Expect a few seconds of delay (the Chromecast buffers) — great for slides,
documents and video, not for gaming. Notes on window capture: minimized
windows can't be grabbed, the title must stay the same while casting, and
some GPU-accelerated apps (games, some browsers) may show black frames —
cast the entire desktop in that case.

Not a Chromecast? Many smart TVs (LG, Samsung, Roku, Sony) don't do Google
Cast but do support Miracast. This app can't drive those — but Windows can
natively: press Win+K, put the TV in screen-mirroring mode, and pick it.
No Chromecast, and no need for this app.

Standalone .exe (optional)
--------------------------
    pip install pyinstaller
    pyinstaller --onefile --noconsole cast_screen.py
"""

import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tkinter import messagebox, ttk

try:
    import pychromecast
except ImportError:  # pragma: no cover
    sys.exit("Missing dependency. Run:  pip install pychromecast")

APP_TITLE = "CastScreen"
STREAM_PATH = "/stream.mp4"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def resolve_ffmpeg():
    """Locate ffmpeg so the app is portable.

    Order: (1) embedded inside a PyInstaller onefile build, (2) an
    ffmpeg.exe sitting next to this app / script, (3) ffmpeg on PATH.
    This lets you ship CastScreen.exe + ffmpeg.exe in one folder with
    nothing installed on the target machine.
    """
    names = ("ffmpeg.exe", "ffmpeg")
    roots = []
    if hasattr(sys, "_MEIPASS"):                 # embedded via --add-binary
        roots.append(sys._MEIPASS)
    if getattr(sys, "frozen", False):            # running as the built .exe
        roots.append(os.path.dirname(sys.executable))
    else:                                        # running as a .py script
        roots.append(os.path.dirname(os.path.abspath(__file__)))
    for root in roots:
        for name in names:
            path = os.path.join(root, name)
            if os.path.isfile(path):
                return path
    return shutil.which("ffmpeg") or "ffmpeg"    # fall back to PATH


FFMPEG = resolve_ffmpeg()

RESOLUTIONS = {"1080p": 1080, "720p": 720, "480p": 480, "Native": None}
FPS_CHOICES = ["15", "24", "30", "60"]


# --------------------------------------------------------------------------
# Windows / network helpers
# --------------------------------------------------------------------------

def list_window_titles():
    """Titles of visible top-level windows (Windows only)."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    titles = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def enum_proc(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                t = buf.value.strip()
                if t and t not in ("Program Manager", "Windows Input Experience"):
                    titles.append(t)
        return True

    user32.EnumWindows(enum_proc, 0)
    seen, out = set(), []
    for t in titles:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def local_ip_towards(target_ip):
    """The local IP address this machine uses to reach the Chromecast."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 8009))
        return s.getsockname()[0]
    finally:
        s.close()


def ffmpeg_available():
    try:
        subprocess.run([FFMPEG, "-version"], capture_output=True,
                       creationflags=NO_WINDOW)
        return True
    except OSError:
        return False


def cast_name(c):
    try:
        return c.name or c.cast_info.friendly_name
    except Exception:
        return "Unknown device"


def build_ffmpeg_cmd(cfg):
    """FFmpeg command: gdigrab capture -> H.264 fragmented MP4 on stdout."""
    fps = cfg["fps"]
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error",
           "-f", "gdigrab", "-framerate", str(fps),
           "-thread_queue_size", "1024"]
    if cfg["mode"] == "desktop":
        cmd += ["-i", "desktop"]
    else:
        cmd += ["-i", "title=" + cfg["title"]]
    if cfg["audio"]:
        cmd += ["-f", "dshow", "-thread_queue_size", "1024",
                "-i", "audio=virtual-audio-capturer"]
    h = cfg["height"]
    if h:
        # Cap height at h, never upscale, keep width/height even for yuv420p.
        vf = f"scale=-2:trunc(min({h}\\,ih)/2)*2"
    else:
        vf = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    cmd += ["-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-profile:v", "high",
            "-g", str(fps),
            "-b:v", f"{cfg['bitrate']}M",
            "-maxrate", f"{cfg['bitrate']}M",
            "-bufsize", f"{cfg['bitrate'] * 2}M"]
    if cfg["audio"]:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += ["-f", "mp4",
            "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "pipe:1"]
    return cmd


# --------------------------------------------------------------------------
# HTTP stream server — spawns a fresh FFmpeg capture per client connection
# --------------------------------------------------------------------------

class StreamServer:
    def __init__(self, cmd_factory, log):
        self.cmd_factory = cmd_factory
        self.log = log
        self.stopping = threading.Event()
        self.procs = set()
        self._lock = threading.Lock()
        self.httpd = None
        self.port = None

    def start(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            # HTTP/1.0: the stream simply ends when the connection closes,
            # so no chunked encoding is needed.
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def _headers(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-cache, no-store")
                self.end_headers()

            def do_HEAD(self):
                if self.path.split("?", 1)[0] == STREAM_PATH:
                    self._headers()
                else:
                    self.send_error(404)

            def do_GET(self):
                if self.path.split("?", 1)[0] != STREAM_PATH:
                    self.send_error(404)
                    return
                try:
                    proc = subprocess.Popen(outer.cmd_factory(),
                                            stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE,
                                            creationflags=NO_WINDOW)
                except OSError as e:
                    outer.log(f"Could not start FFmpeg: {e}")
                    self.send_error(500)
                    return
                with outer._lock:
                    outer.procs.add(proc)
                outer.log("Chromecast connected — capture started.")
                try:
                    self._headers()
                    while not outer.stopping.is_set():
                        chunk = proc.stdout.read(64 * 1024)
                        if not chunk:
                            err = proc.stderr.read().decode("utf-8", "replace")
                            tail = err.strip().splitlines()
                            outer.log("FFmpeg stopped: "
                                      + (tail[-1] if tail else "no error output"))
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError,
                        ConnectionAbortedError, OSError):
                    outer.log("Chromecast disconnected.")
                finally:
                    proc.kill()
                    with outer._lock:
                        outer.procs.discard(proc)

        self.httpd = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.stopping.set()
        with self._lock:
            for p in list(self.procs):
                try:
                    p.kill()
                except Exception:
                    pass
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class App:
    def __init__(self, root):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("660x540")
        root.minsize(580, 470)

        self.casts = []
        self.active_cast = None
        self.server = None
        self._scanning = False
        self.ui_queue = queue.Queue()

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="both", expand=True)

        # -- 1. Device ------------------------------------------------------
        dev = ttk.LabelFrame(frm, text="1. Chromecast", padding=8)
        dev.pack(fill="x", pady=(0, 8))
        self.device_box = ttk.Combobox(dev, state="readonly")
        self.device_box.pack(side="left", fill="x", expand=True)
        self.scan_btn = ttk.Button(dev, text="Scan", command=self.discover)
        self.scan_btn.pack(side="left", padx=(8, 0))

        # Persistent hint + one-click launcher for non-Chromecast (Miracast) TVs.
        miracast = ttk.Frame(frm)
        miracast.pack(fill="x", pady=(2, 8))
        ttk.Label(
            miracast,
            text="Don't see your TV? If it supports Miracast (many LG, Samsung, "
                 "Roku, Sony sets) rather than Chromecast, use Windows' built-in "
                 "mirroring instead — put the TV in screen-mirror mode, then:",
            foreground="#666666", wraplength=620, justify="left"
        ).pack(fill="x")
        self.wincast_btn = ttk.Button(
            miracast, text="Open Windows Cast  (Win + K)",
            command=self.open_windows_cast)
        self.wincast_btn.pack(anchor="w", pady=(6, 0))

        # -- 2. Source ------------------------------------------------------
        src = ttk.LabelFrame(frm, text="2. Source", padding=8)
        src.pack(fill="x", pady=(0, 8))
        self.source_var = tk.StringVar(value="desktop")
        ttk.Radiobutton(src, text="Entire desktop (all monitors)",
                        variable=self.source_var, value="desktop",
                        command=self._source_changed
                        ).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(src, text="Window:",
                        variable=self.source_var, value="window",
                        command=self._source_changed
                        ).grid(row=1, column=0, sticky="w")
        self.window_box = ttk.Combobox(src, state="disabled")
        self.window_box.grid(row=1, column=1, sticky="ew", padx=6)
        self.window_refresh_btn = ttk.Button(src, text="Refresh",
                                             command=self.refresh_windows,
                                             state="disabled")
        self.window_refresh_btn.grid(row=1, column=2)
        src.columnconfigure(1, weight=1)

        # -- 3. Quality -----------------------------------------------------
        q = ttk.LabelFrame(frm, text="3. Quality", padding=8)
        q.pack(fill="x", pady=(0, 8))
        ttk.Label(q, text="Resolution").grid(row=0, column=0, sticky="w")
        self.res_box = ttk.Combobox(q, state="readonly",
                                    values=list(RESOLUTIONS), width=8)
        self.res_box.set("1080p")
        self.res_box.grid(row=0, column=1, padx=(4, 16))
        ttk.Label(q, text="FPS").grid(row=0, column=2)
        self.fps_box = ttk.Combobox(q, state="readonly",
                                    values=FPS_CHOICES, width=5)
        self.fps_box.set("30")
        self.fps_box.grid(row=0, column=3, padx=(4, 16))
        ttk.Label(q, text="Bitrate (Mbps)").grid(row=0, column=4)
        self.bitrate = ttk.Spinbox(q, from_=1, to=20, width=5)
        self.bitrate.set(6)
        self.bitrate.grid(row=0, column=5, padx=(4, 0))
        self.audio_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(q, text="Cast system audio (needs virtual-audio-capturer)",
                        variable=self.audio_var
                        ).grid(row=1, column=0, columnspan=6,
                               sticky="w", pady=(6, 0))

        # -- Buttons ----------------------------------------------------
        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(0, 8))
        self.start_btn = ttk.Button(btns, text="▶  Start casting",
                                    command=self.start_cast)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(btns, text="■  Stop casting",
                                   command=self.stop_cast, state="disabled")
        self.stop_btn.pack(side="left", padx=8)

        # -- Log --------------------------------------------------------
        logf = ttk.LabelFrame(frm, text="Status", padding=4)
        logf.pack(fill="both", expand=True)
        self.log_text = tk.Text(logf, height=9, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._drain_ui_queue)

        if sys.platform != "win32":
            self.log("Warning: this app targets Windows (gdigrab capture).")
        if not ffmpeg_available():
            self.log("FFmpeg not found on PATH. Install it: "
                     "winget install Gyan.FFmpeg — then restart this app.")
        self.log("Scanning the network for Chromecasts…")
        self.discover()

    # -- thread-safe UI plumbing -----------------------------------------

    def ui(self, fn):
        self.ui_queue.put(fn)

    def _drain_ui_queue(self):
        try:
            while True:
                self.ui_queue.get_nowait()()
        except queue.Empty:
            pass
        self.root.after(100, self._drain_ui_queue)

    def log(self, msg):
        def apply():
            self.log_text.configure(state="normal")
            self.log_text.insert("end", msg + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        if threading.current_thread() is threading.main_thread():
            apply()
        else:
            self.ui(apply)

    # -- device discovery ---------------------------------------------------

    def discover(self):
        if self._scanning:
            return
        self._scanning = True
        self.scan_btn.configure(state="disabled")

        def work():
            try:
                casts, browser = pychromecast.get_chromecasts(timeout=6)
                browser.stop_discovery()
            except Exception as e:
                self.log(f"Discovery failed: {e}")
                casts = []
            casts.sort(key=cast_name)
            self.casts = casts
            names = [cast_name(c) for c in casts]

            def apply():
                self._scanning = False
                self.scan_btn.configure(state="normal")
                self.device_box.configure(values=names)
                if names:
                    self.device_box.current(0)
                    self.log(f"Found {len(names)} device(s): " + ", ".join(names))
                else:
                    self.log("No Chromecasts found. Check that this PC and the "
                             "Chromecast are on the same Wi-Fi, then Scan again. "
                             "If your TV isn't a Chromecast but supports Miracast "
                             "(e.g. LG, Samsung, Roku), skip this app and press "
                             "Win+K in Windows to mirror to it natively.")
            self.ui(apply)

        threading.Thread(target=work, daemon=True).start()

    # -- source handling --------------------------------------------------

    def _source_changed(self):
        window_mode = self.source_var.get() == "window"
        state = "readonly" if window_mode else "disabled"
        self.window_box.configure(state=state)
        self.window_refresh_btn.configure(
            state="normal" if window_mode else "disabled")
        if window_mode and not self.window_box["values"]:
            self.refresh_windows()

    def refresh_windows(self):
        try:
            titles = list_window_titles()
        except Exception as e:
            self.log(f"Could not list windows: {e}")
            return
        self.window_box.configure(values=titles)
        if titles and not self.window_box.get():
            self.window_box.current(0)
        self.log(f"{len(titles)} window(s) found.")

    def open_windows_cast(self):
        """Open Windows' native Cast flyout (the Win+K panel) for Miracast TVs.

        Synthesizes the Win+K system shortcut, which the shell always maps to
        the wireless-display / Cast pane regardless of Windows version.
        """
        if sys.platform != "win32":
            self.log("Windows Cast (Win+K) is only available on Windows.")
            return
        try:
            import ctypes
            KEYEVENTF_KEYUP = 0x0002
            VK_LWIN, VK_K = 0x5B, 0x4B
            kbd = ctypes.windll.user32.keybd_event
            kbd(VK_LWIN, 0, 0, 0)                    # Win  down
            kbd(VK_K, 0, 0, 0)                       # K    down
            kbd(VK_K, 0, KEYEVENTF_KEYUP, 0)         # K    up
            kbd(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)      # Win  up
            self.log("Opened Windows Cast. Choose your TV from the panel on the "
                     "right; make sure it's in screen-mirroring mode first.")
        except Exception as e:
            self.log(f"Couldn't open the Cast panel automatically ({e}). "
                     "Press Win+K on your keyboard instead.")

    # -- casting ----------------------------------------------------------

    def start_cast(self):
        idx = self.device_box.current()
        if idx < 0 or idx >= len(self.casts):
            messagebox.showwarning(APP_TITLE, "Scan and pick a Chromecast first.")
            return
        mode = self.source_var.get()
        title = self.window_box.get().strip()
        if mode == "window" and not title:
            messagebox.showwarning(APP_TITLE, "Pick a window to cast.")
            return
        if not ffmpeg_available():
            messagebox.showerror(APP_TITLE,
                                 "FFmpeg not found on PATH.\n"
                                 "Install it:  winget install Gyan.FFmpeg")
            return
        try:
            bitrate = max(1, min(20, int(float(self.bitrate.get()))))
        except (ValueError, tk.TclError):
            bitrate = 6
        cfg = {
            "mode": mode,
            "title": title,
            "fps": int(self.fps_box.get()),
            "height": RESOLUTIONS[self.res_box.get()],
            "bitrate": bitrate,
            "audio": self.audio_var.get(),
        }
        cast = self.casts[idx]
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        threading.Thread(target=self._start_worker,
                         args=(cast, cfg), daemon=True).start()

    def _start_worker(self, cast, cfg):
        try:
            self.log(f"Connecting to {cast_name(cast)}…")
            cast.wait(timeout=10)
            host = getattr(getattr(cast, "cast_info", None), "host", None)
            if not host:
                host = cast.uri.split(":")[0]
            my_ip = local_ip_towards(host)

            self.server = StreamServer(lambda: build_ffmpeg_cmd(cfg), self.log)
            self.server.start()
            url = f"http://{my_ip}:{self.server.port}{STREAM_PATH}"
            self.log(f"Stream URL: {url}")

            source_label = ("Desktop" if cfg["mode"] == "desktop"
                            else cfg["title"][:40])
            mc = cast.media_controller
            mc.play_media(url, "video/mp4", stream_type="LIVE",
                          title=f"{socket.gethostname()} — {source_label}")
            mc.block_until_active(timeout=10)
            self.active_cast = cast
            self.log("Casting. If the TV stays black for 10+ seconds, allow "
                     "Python through Windows Firewall (Private network) and retry.")
        except Exception as e:
            self.log(f"Failed to start casting: {e}")
            self._reset_after_stop()

    def stop_cast(self):
        self.stop_btn.configure(state="disabled")
        threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self):
        cast, self.active_cast = self.active_cast, None
        try:
            if cast:
                cast.media_controller.stop()
                cast.quit_app()
        except Exception:
            pass
        self._reset_after_stop()
        self.log("Stopped.")

    def _reset_after_stop(self):
        if self.server:
            self.server.stop()
            self.server = None
        self.ui(lambda: (self.start_btn.configure(state="normal"),
                         self.stop_btn.configure(state="disabled")))

    def on_close(self):
        try:
            if self.active_cast:
                try:
                    self.active_cast.media_controller.stop()
                    self.active_cast.quit_app()
                except Exception:
                    pass
            if self.server:
                self.server.stop()
        finally:
            self.root.destroy()


def main():
    if sys.platform == "win32":
        try:  # crisp text on high-DPI displays
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
