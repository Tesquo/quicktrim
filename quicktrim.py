#!/usr/bin/env python3
"""QuickTrim - a tiny, VirtualDub-style video trimmer built on ffmpeg.

Open a video, scrub to a frame, mark in/out, and save. Two modes:
  * Re-encode  : frame-accurate cuts, smaller files (H.264/AAC)
  * Fast copy  : instant and lossless, but cuts snap to keyframes

Run with no arguments for the GUI:
    python quicktrim.py

CLI:
    python quicktrim.py input.mp4 -s 00:00:10 -e 00:00:25 -o out.mp4 --copy
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "QuickTrim"
APP_VERSION = "1.0.0"
IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0

ENCODE_PRESETS = [
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
]

WIDTH_CHOICES = [
    ("Keep original", 0),
    ("1920 (1080p)", 1920),
    ("1280 (720p)", 1280),
    ("854 (480p)", 854),
    ("640 (360p)", 640),
]

AUDIO_CHOICES = ["96k", "128k", "160k", "192k", "256k"]

PRESET_FACTOR = {
    "ultrafast": 1.35,
    "superfast": 1.25,
    "veryfast": 1.15,
    "faster": 1.08,
    "fast": 1.04,
    "medium": 1.00,
    "slow": 0.95,
    "slower": 0.90,
}

KNOWN_VIDEO_SUFFIXES = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".ts"}


@dataclass(frozen=True)
class OutputFormat:
    key: str
    label: str
    extension: str
    vcodec: str
    audio_codec: str
    base_crf: int
    base_bpp: float          # typical bits per pixel/frame at base_crf
    video_tag: str = ""


OUTPUT_FORMATS = [
    OutputFormat(
        "mp4-h264", "MP4  |  H.264 + AAC  (most compatible)",
        ".mp4", "libx264", "aac", 23, 0.090,
    ),
    OutputFormat(
        "mp4-h265", "MP4  |  H.265 + AAC  (smaller)",
        ".mp4", "libx265", "aac", 28, 0.052, "hvc1",
    ),
    OutputFormat(
        "mkv-h264", "MKV  |  H.264 + AAC",
        ".mkv", "libx264", "aac", 23, 0.090,
    ),
    OutputFormat(
        "mkv-h265", "MKV  |  H.265 + AAC  (smaller)",
        ".mkv", "libx265", "aac", 28, 0.052,
    ),
]

QUALITY_CHOICES = ["High", "Balanced", "Small", "Custom"]


def output_format(key: str) -> OutputFormat:
    for fmt in OUTPUT_FORMATS:
        if fmt.key == key:
            return fmt
    return OUTPUT_FORMATS[0]


def quality_crf(fmt: OutputFormat, quality: str) -> int | None:
    offsets = {"High": -3, "Balanced": 0, "Small": 5}
    if quality not in offsets:
        return None
    return fmt.base_crf + offsets[quality]


def add_venv_site_packages() -> None:
    """Let a system Python see the project's tkinterdnd2 install."""
    here = Path(__file__).resolve().parent
    for libdir in ("Lib", "lib"):
        site = here / ".venv" / libdir / "site-packages"
        if site.is_dir() and str(site) not in sys.path:
            sys.path.append(str(site))


_ffmpeg_cache: str | None = None

SETTINGS_DIR = Path(os.environ.get("APPDATA") or Path.home()) / APP_NAME
SETTINGS_FILE = SETTINGS_DIR / "settings.json"


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(settings: dict) -> None:
    try:
        SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except Exception:
        pass


def remember_ffmpeg(path: str) -> None:
    settings = load_settings()
    settings["ffmpeg_path"] = str(path)
    save_settings(settings)


def validate_ffmpeg(path: str) -> bool:
    try:
        proc = subprocess.run(
            [path, "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode == 0 and "ffmpeg version" in (proc.stdout or "").lower()
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# ffmpeg discovery / process helpers
# --------------------------------------------------------------------------- #

def find_ffmpeg() -> str | None:
    """Locate ffmpeg: FFMPEG env var, saved path, local copy, PATH, imageio."""
    global _ffmpeg_cache
    if _ffmpeg_cache and Path(_ffmpeg_cache).is_file():
        return _ffmpeg_cache

    candidates = []
    if os.environ.get("FFMPEG"):
        candidates.append(Path(os.environ["FFMPEG"]))
    saved = load_settings().get("ffmpeg_path")
    if isinstance(saved, str) and saved:
        candidates.append(Path(saved))
    here = Path(__file__).resolve().parent
    candidates += [
        here / "ffmpeg.exe",
        here / "ffmpeg",
        here / "bin" / "ffmpeg.exe",
        here / "bin" / "ffmpeg",
        here / ".venv" / "Scripts" / "ffmpeg.exe",
        here / ".venv" / "bin" / "ffmpeg",
    ]
    path_hit = shutil.which("ffmpeg")
    if path_hit:
        candidates.append(Path(path_hit))
    # Optional convenience fallback if imageio-ffmpeg happens to be installed.
    for libdir in ("Lib", "lib"):
        binaries = here / ".venv" / libdir / "site-packages" / "imageio_ffmpeg" / "binaries"
        candidates += sorted(binaries.glob("ffmpeg*.exe"))
    try:
        import imageio_ffmpeg

        candidates.append(Path(imageio_ffmpeg.get_ffmpeg_exe()))
    except Exception:
        pass

    for cand in candidates:
        if cand.is_file():
            _ffmpeg_cache = str(cand)
            return _ffmpeg_cache
    return None


def ffmpeg_path() -> str:
    exe = find_ffmpeg()
    if not exe:
        raise RuntimeError(
            "ffmpeg was not found. Install it and add it to PATH, put "
            "ffmpeg.exe next to quicktrim.py, set the FFMPEG environment "
            "variable, or use File > Locate ffmpeg inside QuickTrim."
        )
    return exe


def run_ffmpeg(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    cmd = [ffmpeg_path(), "-hide_banner", "-nostdin", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


# --------------------------------------------------------------------------- #
# Media probing
# --------------------------------------------------------------------------- #

@dataclass
class MediaInfo:
    path: str
    duration: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    vcodec: str = ""
    acodec: str = ""
    channels: int = 0
    size: int = 0

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}" if self.width and self.height else "?"

    @property
    def size_text(self) -> str:
        return human_size(self.size)


def probe(path: str) -> MediaInfo:
    info = MediaInfo(path=path)
    try:
        info.size = os.path.getsize(path)
    except OSError:
        pass

    proc = run_ffmpeg(["-i", path], timeout=30)
    text = (proc.stderr or "") + (proc.stdout or "")

    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        info.duration = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))

    for line in text.splitlines():
        s = line.strip()
        if ": Video:" in s:
            vm = re.search(r": Video:\s*([^\s,]+)", s)
            if vm and not info.vcodec:
                info.vcodec = vm.group(1)
            rm = re.search(r"(\d{2,5})x(\d{2,5})", s)
            if rm and not info.width:
                info.width, info.height = int(rm.group(1)), int(rm.group(2))
            fm = re.search(r"([\d.]+)\s+fps", s)
            if fm and not info.fps:
                info.fps = float(fm.group(1))
        elif ": Audio:" in s:
            am = re.search(r": Audio:\s*([^\s,]+)", s)
            if am and not info.acodec:
                info.acodec = am.group(1)
            cm = re.search(r"(\d+)\s+channels", s)
            if cm and not info.channels:
                info.channels = int(cm.group(1))
    return info


# --------------------------------------------------------------------------- #
# Time / formatting helpers
# --------------------------------------------------------------------------- #

def parse_time(value: str) -> float | None:
    """Accept '12.5', '01:23', or '00:01:23.456'. Returns seconds."""
    if value is None:
        return None
    text = str(value).strip().replace(",", ".")
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 1:
            return max(0.0, float(parts[0]))
        if len(parts) == 2:
            return max(0.0, int(parts[0]) * 60 + float(parts[1]))
        if len(parts) == 3:
            return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
    except ValueError:
        return None
    return None


def fmt_time(seconds: float, millis: bool = True) -> str:
    seconds = max(0.0, float(seconds))
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    if millis:
        return f"{hours:02d}:{minutes:02d}:{secs:06.3f}"
    return f"{hours:02d}:{minutes:02d}:{int(secs):02d}"


def human_size(num: int) -> str:
    size = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{num} B"


def default_output(input_path: str) -> str:
    p = Path(input_path)
    return str(p.with_name(f"{p.stem}_trimmed{p.suffix}"))


# --------------------------------------------------------------------------- #
# Trim command
# --------------------------------------------------------------------------- #

@dataclass
class TrimOptions:
    input: str
    output: str
    start: float
    end: float
    mode: str = "encode"          # "encode" | "copy"
    crf: int = 23
    preset: str = "medium"
    max_width: int = 0
    audio_bitrate: str = "128k"
    vcodec: str = "libx264"
    audio_codec: str = "aac"
    video_tag: str = ""

    @property
    def duration(self) -> float:
        return max(0.001, self.end - self.start)


def build_command(opt: TrimOptions) -> list[str]:
    args = [
        "-ss", f"{opt.start:.3f}",
        "-i", opt.input,
        "-t", f"{opt.duration:.3f}",
        "-map", "0:v:0",
        "-map", "0:a?",
        "-map_metadata", "0",
    ]

    out_lower = opt.output.lower()
    is_mp4_family = out_lower.endswith((".mp4", ".m4v", ".mov"))

    if opt.mode == "copy":
        args += ["-c", "copy"]
        if is_mp4_family:
            args += ["-movflags", "+faststart"]
    else:
        vf = ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]
        if opt.max_width:
            vf.append(f"scale='min(iw,{opt.max_width})':-2")
        args += [
            "-vf", ",".join(vf),
            "-c:v", opt.vcodec,
            "-preset", opt.preset,
            "-crf", str(opt.crf),
            "-pix_fmt", "yuv420p",
        ]
        if opt.vcodec == "libx265":
            args += ["-x265-params", "log-level=error"]
        args += ["-c:a", opt.audio_codec, "-b:a", opt.audio_bitrate]
        if is_mp4_family:
            args += ["-movflags", "+faststart"]
            if opt.video_tag:
                args += ["-tag:v", opt.video_tag]

    args += ["-progress", "pipe:1", "-nostats", "-y", opt.output]
    return args


def estimate_output(opt: TrimOptions, info: MediaInfo) -> tuple[int, int]:
    """Rough size estimate in bytes: (total, video bitrate).

    Based on resolution, fps, CRF, preset and typical encoder efficiency.
    It is deliberately approximate; actual CRF output depends on content.
    """
    if opt.mode == "copy":
        if info.duration <= 0:
            return 0, 0
        size = info.size * (opt.duration / info.duration)
        return max(0, int(size)), 0

    if info.width <= 0 or info.height <= 0:
        return 0, 0

    width, height = info.width, info.height
    if opt.max_width and width > opt.max_width:
        height = max(2, int(round(height * opt.max_width / width / 2.0)) * 2)
        width = opt.max_width

    fps = info.fps if info.fps > 0 else 30.0
    base_crf, base_bpp = 23, 0.090
    for fmt in OUTPUT_FORMATS:
        if fmt.vcodec == opt.vcodec:
            base_crf, base_bpp = fmt.base_crf, fmt.base_bpp
            break

    bpp = (
        base_bpp
        * (2.0 ** ((base_crf - opt.crf) / 6.0))
        * PRESET_FACTOR.get(opt.preset, 1.0)
    )
    video_bps = width * height * fps * bpp
    audio_bps = 0
    if info.acodec:
        try:
            audio_bps = int(str(opt.audio_bitrate).lower().rstrip("k")) * 1000
        except ValueError:
            audio_bps = 128_000
    total = (video_bps + audio_bps) * opt.duration / 8.0 * 1.02
    return max(0, int(total)), max(0, int(video_bps))


def run_trim(
    opt: TrimOptions,
    on_progress=None,
    cancel_event: threading.Event | None = None,
    on_log=None,
) -> tuple[bool, str]:
    """Run ffmpeg, streaming progress. Returns (success, message)."""
    args = build_command(opt)
    if on_log:
        on_log("$ " + shlex.join([ffmpeg_path(), *args]))

    proc = subprocess.Popen(
        [ffmpeg_path(), "-hide_banner", "-nostdin", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=CREATE_NO_WINDOW,
    )

    duration = opt.duration
    tail: list[str] = []
    canceled = False

    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if cancel_event is not None and cancel_event.is_set():
                canceled = True
                proc.terminate()
                break
            if "=" in line:
                key, _, value = line.partition("=")
                if key in ("out_time_us", "out_time_ms"):
                    try:
                        seconds = int(value) / 1_000_000
                        if on_progress:
                            on_progress(min(seconds, duration), duration)
                    except ValueError:
                        pass
                elif key == "out_time":
                    seconds = parse_time(value)
                    if seconds is not None and on_progress:
                        on_progress(min(seconds, duration), duration)
            elif line:
                tail.append(line)
                if len(tail) > 120:
                    tail.pop(0)
        code = proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()

    if canceled:
        return False, "Canceled."
    if code != 0:
        return False, "\n".join(tail[-15:]) or f"ffmpeg exited with code {code}."

    if not os.path.isfile(opt.output) or os.path.getsize(opt.output) == 0:
        return False, "ffmpeg reported success but no output file was written."
    return True, human_size(os.path.getsize(opt.output))


# --------------------------------------------------------------------------- #
# PyAV preview decoder
# --------------------------------------------------------------------------- #

class PreviewDecoder:
    """Persistent in-process decoder for fast preview frames.

    Decoding runs on a worker thread. Sequential requests decode forward
    without seeking, and a small cache makes short backward steps cheap.
    """

    def __init__(self, width: int, height: int, on_frame, on_error=None,
                 cache_size: int = 60):
        import av  # noqa: F401 - fail early if the wheel is unavailable

        self._av = av
        self._max_width = width
        self._max_height = height
        self.on_frame = on_frame
        self.on_error = on_error or (lambda _message: None)
        self._cache_size = cache_size

        self._requests: deque = deque()
        self._cond = threading.Condition()
        self._stop = False
        self._thread = threading.Thread(
            target=self._run, name="QuickTrimPreview", daemon=True
        )

        self._container = None
        self._stream = None
        self._gen = None
        self._last_time: float | None = None
        self._start_time = 0.0
        self._fps = 30.0
        self._cache: list[tuple[float, object]] = []

        self._thread.start()

    # ---- UI thread API -----------------------------------------------------

    def load(self, path: str):
        with self._cond:
            self._requests.clear()
            self._requests.append(("load", path))
            self._cond.notify()

    def request(self, position: float, request_id: int):
        with self._cond:
            self._requests.append(("frame", float(position), int(request_id)))
            self._cond.notify()

    def close(self):
        with self._cond:
            self._stop = True
            self._requests.clear()
            self._requests.append(("stop",))
            self._cond.notify()
        self._thread.join(timeout=2.0)
        if not self._thread.is_alive():
            self._close_container()

    # ---- worker thread -----------------------------------------------------

    def _run(self):
        while True:
            with self._cond:
                while not self._stop and not self._requests:
                    self._cond.wait(0.2)
                if self._stop:
                    break
                item = self._requests.popleft()
                if item[0] == "frame":
                    # Latest request wins while the user is scrubbing.
                    while self._requests and self._requests[0][0] == "frame":
                        item = self._requests.popleft()

            if item[0] == "stop":
                break
            if item[0] == "load":
                self._open(item[1])
            elif item[0] == "frame":
                self._decode_to(item[1], item[2])

        self._close_container()

    def _open(self, path: str):
        self._close_container()
        self._cache.clear()
        try:
            container = self._av.open(path)
            stream = container.streams.video[0]
            stream.thread_type = "AUTO"
            self._container = container
            self._stream = stream
            rate = stream.average_rate or stream.guessed_rate
            self._fps = float(rate) if rate else 30.0
            start = stream.start_time
            self._start_time = (
                float(start * stream.time_base) if start is not None else 0.0
            )
        except Exception as exc:  # noqa: BLE001
            self._close_container()
            self.on_error(
                f"Preview decoder could not open {Path(path).name}: {exc}"
            )

    def _close_container(self):
        container, self._container = self._container, None
        self._stream = None
        self._gen = None
        self._last_time = None
        if container is not None:
            try:
                container.close()
            except Exception:
                pass

    def _decode_to(self, target: float, request_id: int):
        cached = self._from_cache(target)
        if cached is not None:
            self.on_frame(cached, request_id)
            return
        if self._container is None or self._stream is None:
            return

        tolerance = 0.5 / max(self._fps, 1.0)
        try:
            if (
                self._gen is not None
                and self._last_time is not None
                and target >= self._last_time - tolerance
                and target - self._last_time <= 2.0
            ):
                frame, timestamp = self._decode_forward(target)
            else:
                frame, timestamp = self._seek_decode(target)
            if frame is None or timestamp is None:
                return

            image = self._to_image(frame)
            if image is None:
                return

            self._cache.append((timestamp, image))
            if len(self._cache) > self._cache_size:
                del self._cache[: len(self._cache) - self._cache_size]
            self.on_frame(image, request_id)
        except Exception as exc:  # noqa: BLE001
            self._gen = None
            self._last_time = None
            self.on_error(f"Preview decode failed: {exc}")

    def _from_cache(self, target: float):
        tolerance = 0.5 / max(self._fps, 1.0)
        for timestamp, image in reversed(self._cache):
            if abs(timestamp - target) <= tolerance:
                return image
        return None

    def _frame_time(self, frame) -> float | None:
        if frame.pts is None or self._stream is None:
            return None
        try:
            return float(frame.pts * self._stream.time_base) - self._start_time
        except Exception:
            return None

    def _decode_forward(self, target: float):
        assert self._gen is not None
        tolerance = 0.5 / max(self._fps, 1.0)
        for frame in self._gen:
            timestamp = self._frame_time(frame)
            if timestamp is None:
                continue
            self._last_time = timestamp
            if timestamp >= target - tolerance:
                return frame, timestamp
        self._gen = None
        return self._seek_decode(target)

    def _seek_decode(self, target: float):
        if self._container is None or self._stream is None:
            return None, None
        time_base = float(self._stream.time_base)
        if time_base <= 0:
            return None, None
        offset = max(0.0, target)
        self._container.seek(
            int(offset / time_base), stream=self._stream, backward=True
        )
        self._gen = self._container.decode(self._stream)
        self._last_time = None
        tolerance = 0.5 / max(self._fps, 1.0)
        for frame in self._gen:
            timestamp = self._frame_time(frame)
            if timestamp is None:
                continue
            self._last_time = timestamp
            if timestamp >= target - tolerance:
                return frame, timestamp
        return None, None

    def _to_image(self, frame):
        rotation = int(getattr(frame, "rotation", 0) or 0) % 360
        width, height = frame.width, frame.height
        if not width or not height:
            return None

        if rotation in (90, 270):
            display_width, display_height = height, width
        else:
            display_width, display_height = width, height

        scale = min(
            self._max_width / display_width,
            self._max_height / display_height,
        )
        out_width = min(self._max_width, max(2, int(round(display_width * scale))))
        out_height = min(self._max_height, max(2, int(round(display_height * scale))))

        if rotation in (90, 270):
            frame = frame.reformat(
                width=out_height, height=out_width, format="rgb24"
            )
        else:
            frame = frame.reformat(
                width=out_width, height=out_height, format="rgb24"
            )

        image = frame.to_image()
        if rotation:
            image = image.rotate(-rotation, expand=True)
        return image


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #

class QuickTrimApp:
    PREVIEW_W = 480
    PREVIEW_H = 270

    def __init__(self, root, dnd: bool = False):
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox

        self.root = root
        self.dnd_enabled = bool(dnd)
        self.info: MediaInfo | None = None
        self.trim_proc: subprocess.Popen | None = None
        self.cancel_event: threading.Event | None = None
        self.preview_token = 0
        self.preview_after = None
        self.preview_img = None
        self.output_path = ""
        self._syncing = False
        self._ui_queue: queue.Queue = queue.Queue()
        self.preview_decoder = None
        self._last_preview_time = 0.0
        self._pending_preview_pos = 0.0

        self.path_var = tk.StringVar()
        self.pos_var = tk.DoubleVar(value=0.0)
        self.in_var = tk.StringVar(value="00:00:00.000")
        self.out_var = tk.StringVar(value="00:00:00.000")
        self.out_path_var = tk.StringVar()
        self.mode_var = tk.StringVar(value="encode")
        self.format_var = tk.StringVar(value=OUTPUT_FORMATS[0].label)
        self.quality_var = tk.StringVar(value="Balanced")
        self.crf_var = tk.IntVar(value=OUTPUT_FORMATS[0].base_crf)
        self.preset_var = tk.StringVar(value="medium")
        self.width_var = tk.StringVar(value=WIDTH_CHOICES[0][0])
        self.audio_var = tk.StringVar(value="128k")
        self.status_var = tk.StringVar(value="Open a video to begin.")
        self.info_var = tk.StringVar(value="No file loaded.")
        self.duration_var = tk.StringVar(value="Duration: -")
        self.position_var = tk.StringVar(value="00:00:00.000")
        self.estimate_var = tk.StringVar(value="Estimate: -")

        root.title(APP_NAME)
        root.geometry("960x980")
        root.minsize(900, 900)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._build_ui()
        self._build_menu()
        self._bind_keys()
        self._init_preview_decoder()
        self.root.after(15, self._poll_ui_queue)
        if self.dnd_enabled:
            self._setup_dnd()

        if not find_ffmpeg():
            self.status_var.set("ffmpeg not found - use File > Locate ffmpeg")
        self.root.after(400, self._prompt_for_ffmpeg)

    def _build_menu(self):
        menubar = self.tk.Menu(self.root)
        file_menu = self.tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Open video...", command=self.browse_input)
        file_menu.add_command(label="Locate ffmpeg...", command=self.locate_ffmpeg)
        file_menu.add_command(
            label="Use ffmpeg from PATH", command=self.use_path_ffmpeg
        )
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        help_menu = self.tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="About QuickTrim", command=self.show_about)
        menubar.add_cascade(label="Help", menu=help_menu)
        self.root.config(menu=menubar)

    def _prompt_for_ffmpeg(self):
        if find_ffmpeg():
            return
        self.status_var.set("ffmpeg not found - use File > Locate ffmpeg")
        if self.messagebox.askyesno(
            f"{APP_NAME} - ffmpeg not found",
            "QuickTrim needs ffmpeg to read video details and to encode.\n\n"
            "Install ffmpeg and add it to PATH, or locate ffmpeg.exe now.\n\n"
            "Preview still works without it; opening and encoding do not.",
        ):
            self.locate_ffmpeg()

    def locate_ffmpeg(self):
        current = find_ffmpeg()
        start_dir = str(Path(current).parent) if current else ""
        path = self.filedialog.askopenfilename(
            title="Locate ffmpeg executable",
            initialdir=start_dir or None,
            filetypes=[
                ("ffmpeg", "ffmpeg*"),
                ("Executables", "*.exe"),
                ("All files", "*.*"),
            ],
        )
        if not path:
            return
        if not validate_ffmpeg(path):
            self.messagebox.showerror(
                APP_NAME,
                "That file does not appear to be ffmpeg.\n\n"
                "Try running it with -version to check.",
            )
            return
        global _ffmpeg_cache
        _ffmpeg_cache = path
        remember_ffmpeg(path)
        self.status_var.set(f"ffmpeg set: {path}")
        self._log(f"Using ffmpeg: {path}")

    def use_path_ffmpeg(self):
        global _ffmpeg_cache
        settings = load_settings()
        settings.pop("ffmpeg_path", None)
        save_settings(settings)
        _ffmpeg_cache = None
        path_hit = shutil.which("ffmpeg")
        if path_hit:
            _ffmpeg_cache = path_hit
            self.status_var.set(f"Using ffmpeg from PATH: {path_hit}")
            self._log(f"Using ffmpeg from PATH: {path_hit}")
        else:
            self.status_var.set("ffmpeg not found on PATH.")
            self.messagebox.showinfo(
                APP_NAME,
                "ffmpeg was not found on PATH.\n\n"
                "Use File > Locate ffmpeg to pick ffmpeg.exe.",
            )

    def show_about(self):
        exe = find_ffmpeg() or "not found"
        try:
            import av

            av_version = av.__version__
        except Exception:
            av_version = "not installed"
        self.messagebox.showinfo(
            f"About {APP_NAME}",
            f"{APP_NAME} {APP_VERSION}\n\n"
            "A small VirtualDub-style video trimmer built on FFmpeg and PyAV.\n\n"
            f"ffmpeg: {exe}\n"
            f"PyAV: {av_version}\n"
            f"Settings: {SETTINGS_FILE}",
        )

    def _bind_keys(self):
        root = self.root
        root.bind("<Control-o>", lambda _e: self.browse_input())
        root.bind("<Control-O>", lambda _e: self.browse_input())
        root.bind("<Control-Return>", lambda _e: self.start_trim())
        root.bind("<Left>", lambda e: self._key_seek(e, -1))
        root.bind("<Right>", lambda e: self._key_seek(e, 1))
        root.bind("<Home>", lambda e: self._key_seek(e, -1, absolute="start"))
        root.bind("<End>", lambda e: self._key_seek(e, 1, absolute="end"))
        for key in ("i", "I"):
            root.bind(f"<KeyPress-{key}>", lambda _e: self._key_mark("in"))
        for key in ("o", "O"):
            root.bind(f"<KeyPress-{key}>", lambda _e: self._key_mark("out"))

    # ------------------------------------------------------------------ UI --

    def _build_ui(self):
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)

        title = ttk.Label(outer, text=APP_NAME, font=("Segoe UI", 17, "bold"))
        title.grid(row=0, column=0, sticky="w")
        ttk.Label(
            outer,
            text="Trim a video without the VirtualDub MP4 headache.",
            foreground="#666666",
        ).grid(row=1, column=0, sticky="w", pady=(0, 10))

        # --- source -------------------------------------------------------
        src = ttk.LabelFrame(outer, text="Source", padding=10)
        src.grid(row=2, column=0, sticky="ew")
        src.columnconfigure(1, weight=1)

        ttk.Label(src, text="File").grid(row=0, column=0, sticky="w", padx=(0, 8))
        path_entry = ttk.Entry(src, textvariable=self.path_var)
        path_entry.grid(row=0, column=1, sticky="ew")
        path_entry.bind("<Return>", lambda _e: self.load_from_entry())
        ttk.Button(src, text="Browse...", command=self.browse_input).grid(
            row=0, column=2, padx=(8, 0)
        )
        ttk.Label(src, textvariable=self.info_var, foreground="#555555").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(6, 0)
        )
        drop_hint = (
            "Tip: drag a video file anywhere onto this window."
            if self.dnd_enabled
            else "Tip: use Browse (drag & drop needs the venv launcher)."
        )
        ttk.Label(src, text=drop_hint, foreground="#8a8a8a").grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(2, 0)
        )

        # --- preview + trim controls --------------------------------------
        mid = ttk.Frame(outer)
        mid.grid(row=3, column=0, sticky="nsew", pady=(10, 0))
        mid.columnconfigure(0, weight=1)
        outer.rowconfigure(3, weight=1)

        preview_frame = ttk.LabelFrame(mid, text="Preview", padding=8)
        preview_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        preview_frame.columnconfigure(0, weight=1)

        self.preview_canvas = tk.Canvas(
            preview_frame,
            width=self.PREVIEW_W,
            height=self.PREVIEW_H,
            bg="#101010",
            highlightthickness=2,
            highlightbackground="#c8c8c8",
        )
        self.preview_canvas.grid(row=0, column=0, sticky="nsew")
        self.preview_canvas.bind("<Configure>", self._draw_placeholder)

        controls = ttk.LabelFrame(mid, text="Trim range", padding=10)
        controls.grid(row=0, column=1, sticky="nsew")
        controls.columnconfigure(1, weight=1)

        ttk.Label(
            controls,
            textvariable=self.position_var,
            font=("Consolas", 13, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 2))
        ttk.Label(controls, textvariable=self.duration_var, foreground="#666666").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )

        ttk.Button(controls, text="Set In  (I)", command=self.set_in).grid(
            row=2, column=0, sticky="ew", pady=2
        )
        ttk.Button(controls, text="Set Out  (O)", command=self.set_out).grid(
            row=2, column=1, sticky="ew", padx=(6, 0), pady=2
        )

        ttk.Label(controls, text="In").grid(row=3, column=0, sticky="w", pady=(10, 0))
        self.in_entry = ttk.Entry(controls, textvariable=self.in_var, width=14)
        self.in_entry.grid(row=4, column=0, sticky="ew")
        ttk.Label(controls, text="Out").grid(row=3, column=1, sticky="w", pady=(10, 0))
        self.out_entry = ttk.Entry(controls, textvariable=self.out_var, width=14)
        self.out_entry.grid(row=4, column=1, sticky="ew", padx=(6, 0))

        for entry in (self.in_entry, self.out_entry):
            entry.bind("<Return>", lambda _e: self._commit_entries())
            entry.bind("<FocusOut>", lambda _e: self._commit_entries())

        self.range_canvas = tk.Canvas(
            controls, height=16, bg="#f0f0f0", highlightthickness=0, cursor="hand2"
        )
        self.range_canvas.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(10, 2))
        self.range_canvas.bind("<Configure>", lambda _e: self._draw_range())
        self.range_canvas.bind("<Button-1>", self._seek_from_range_click)

        transport = ttk.Frame(controls)
        transport.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        for col in range(4):
            transport.columnconfigure(col, weight=1)
        ttk.Button(
            transport, text="|<", width=4, command=lambda: self._seek_to(0.0)
        ).grid(row=0, column=0, sticky="ew", padx=(0, 2))
        ttk.Button(
            transport, text="< 1 frame", width=9,
            command=lambda: self.step_frames(-1),
        ).grid(row=0, column=1, sticky="ew", padx=2)
        ttk.Button(
            transport, text="1 frame >", width=9,
            command=lambda: self.step_frames(1),
        ).grid(row=0, column=2, sticky="ew", padx=2)
        ttk.Button(
            transport, text=">|", width=4,
            command=lambda: self._seek_to(self.info.duration if self.info else 0.0),
        ).grid(row=0, column=3, sticky="ew", padx=(2, 0))

        self.slider = tk.Scale(
            controls,
            from_=0.0,
            to=1.0,
            resolution=0.01,
            orient="horizontal",
            showvalue=False,
            variable=self.pos_var,
            command=self._on_scrub,
            highlightthickness=0,
            bd=0,
        )
        self.slider.grid(row=7, column=0, columnspan=2, sticky="ew")

        hint = ttk.Label(
            controls,
            text=(
                "Re-encode: accurate cuts, smaller file.  Copy: instant, "
                "keyframe-aligned cuts.\n"
                "Keys: left/right = 1 frame, shift+left/right = 1 s, "
                "I/O = mark in/out."
            ),
            foreground="#666666",
            justify="left",
            wraplength=340,
        )
        hint.grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # --- output options ----------------------------------------------
        opts = ttk.LabelFrame(outer, text="Output", padding=10)
        opts.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        opts.columnconfigure(1, weight=1)

        mode_row = ttk.Frame(opts)
        mode_row.grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Radiobutton(
            mode_row,
            text="Re-encode (accurate, smaller)",
            variable=self.mode_var,
            value="encode",
            command=self._update_mode,
        ).pack(side="left", padx=(0, 14))
        ttk.Radiobutton(
            mode_row,
            text="Fast copy (lossless, keyframes only)",
            variable=self.mode_var,
            value="copy",
            command=self._update_mode,
        ).pack(side="left")

        codec_box = ttk.Frame(opts)
        codec_box.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        codec_box.columnconfigure(1, weight=1)
        codec_box.columnconfigure(4, weight=1)

        ttk.Label(codec_box, text="Format").grid(row=0, column=0, sticky="w")
        self.format_combo = ttk.Combobox(
            codec_box,
            textvariable=self.format_var,
            values=[fmt.label for fmt in OUTPUT_FORMATS],
            width=36,
            state="readonly",
        )
        self.format_combo.grid(row=0, column=1, sticky="w", padx=(6, 14))

        ttk.Label(codec_box, text="Quality").grid(row=0, column=2, sticky="w")
        self.quality_combo = ttk.Combobox(
            codec_box,
            textvariable=self.quality_var,
            values=QUALITY_CHOICES,
            width=10,
            state="readonly",
        )
        self.quality_combo.grid(row=0, column=3, sticky="w", padx=(6, 14))

        ttk.Label(
            codec_box, textvariable=self.estimate_var, foreground="#555555"
        ).grid(row=0, column=4, sticky="e")

        self.encode_box = ttk.Frame(opts)
        self.encode_box.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        for col in range(6):
            self.encode_box.columnconfigure(col, weight=1 if col in (1, 3, 5) else 0)

        self.crf_title = ttk.Label(self.encode_box, text="Quality (CRF 23)")
        self.crf_title.grid(row=0, column=0, sticky="w")
        self.crf_scale = ttk.Scale(
            self.encode_box,
            from_=16,
            to=36,
            variable=self.crf_var,
            command=self._on_crf_scale,
        )
        self.crf_scale.grid(row=0, column=1, sticky="ew", padx=(6, 14))

        ttk.Label(self.encode_box, text="Preset").grid(row=0, column=2, sticky="w")
        self.preset_combo = ttk.Combobox(
            self.encode_box,
            textvariable=self.preset_var,
            values=ENCODE_PRESETS,
            width=10,
            state="readonly",
        )
        self.preset_combo.grid(row=0, column=3, sticky="ew", padx=(6, 14))

        ttk.Label(self.encode_box, text="Max width").grid(row=0, column=4, sticky="w")
        self.width_combo = ttk.Combobox(
            self.encode_box,
            textvariable=self.width_var,
            values=[label for label, _ in WIDTH_CHOICES],
            width=14,
            state="readonly",
        )
        self.width_combo.grid(row=0, column=5, sticky="ew", padx=(6, 0))

        ttk.Label(self.encode_box, text="Audio bitrate").grid(
            row=2, column=0, sticky="w", pady=(8, 0)
        )
        self.audio_combo = ttk.Combobox(
            self.encode_box,
            textvariable=self.audio_var,
            values=AUDIO_CHOICES,
            width=8,
            state="readonly",
        )
        self.audio_combo.grid(row=2, column=1, sticky="w", padx=(6, 0), pady=(8, 0))

        ttk.Label(opts, text="Save as").grid(
            row=3, column=0, sticky="w", pady=(10, 0)
        )
        self.out_entry = ttk.Entry(opts, textvariable=self.out_path_var)
        self.out_entry.grid(row=3, column=1, sticky="ew", padx=(8, 0), pady=(10, 0))
        ttk.Button(opts, text="Browse...", command=self.browse_output).grid(
            row=3, column=2, padx=(8, 0), pady=(10, 0)
        )

        # --- action -------------------------------------------------------
        action = ttk.Frame(outer)
        action.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        action.columnconfigure(1, weight=1)

        self.trim_btn = ttk.Button(action, text="Trim", command=self.start_trim)
        self.trim_btn.grid(row=0, column=0, sticky="w")
        self.cancel_btn = ttk.Button(
            action, text="Cancel", command=self.cancel_trim, state="disabled"
        )
        self.cancel_btn.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.open_btn = ttk.Button(
            action, text="Open output folder", command=self.open_output_folder,
            state="disabled",
        )
        self.open_btn.grid(row=0, column=2, sticky="e")

        self.progress = ttk.Progressbar(action, mode="determinate", maximum=100)
        self.progress.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Label(action, textvariable=self.status_var).grid(
            row=2, column=0, columnspan=3, sticky="w", pady=(4, 0)
        )

        # --- log ----------------------------------------------------------
        log_frame = ttk.LabelFrame(outer, text="Log", padding=6)
        log_frame.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        log_frame.columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_frame, height=5, wrap="none", font=("Consolas", 8),
            bg="#fafafa", fg="#333333", bd=0,
        )
        self.log_text.grid(row=0, column=0, sticky="ew")
        self.log_text.configure(state="disabled")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

        self._update_mode()
        self._draw_placeholder()

        for var in (
            self.preset_var,
            self.width_var,
            self.audio_var,
            self.in_var,
            self.out_var,
        ):
            var.trace_add("write", lambda *_: self._update_estimate())
        self.format_var.trace_add("write", self._on_format_changed)
        self.quality_var.trace_add("write", self._on_quality_changed)
        self.crf_var.trace_add("write", self._on_crf_changed)
        self.mode_var.trace_add(
            "write", lambda *_: (self._update_mode(), self._update_estimate())
        )
        self._update_crf_label()
        self._update_estimate()

    # ------------------------------------------------------------- helpers --

    def _log(self, message: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _thread_log(self, message: str):
        self._post(lambda: self._log(message))

    def _post(self, callback):
        """Run a callback on the Tk main thread (safe from worker threads)."""
        self._ui_queue.put(callback)

    def _poll_ui_queue(self):
        try:
            while True:
                callback = self._ui_queue.get_nowait()
                try:
                    callback()
                except Exception as exc:  # noqa: BLE001
                    try:
                        self._log(f"UI error: {exc}")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self.root.after(15, self._poll_ui_queue)
        except Exception:
            pass

    def _init_preview_decoder(self):
        try:
            self.preview_decoder = PreviewDecoder(
                self.PREVIEW_W,
                self.PREVIEW_H,
                self._preview_frame_ready,
                self._preview_error,
            )
        except Exception as exc:  # noqa: BLE001
            self.preview_decoder = None
            self._log(f"PyAV preview unavailable; using ffmpeg fallback: {exc}")

    def _preview_frame_ready(self, image, request_id: int):
        self._post(lambda: self._show_preview(image, request_id))

    def _preview_error(self, message: str):
        self._post(lambda: self._log(message))

    def _get_in(self) -> float:
        value = parse_time(self.in_var.get())
        return 0.0 if value is None else value

    def _get_out(self) -> float:
        if self.info:
            value = parse_time(self.out_var.get())
            return self.info.duration if value is None else value
        value = parse_time(self.out_var.get())
        return 0.0 if value is None else value

    def _commit_entries(self):
        if not self.info:
            return
        dur = self.info.duration
        start = parse_time(self.in_var.get())
        end = parse_time(self.out_var.get())
        if start is None:
            start = self._get_in()
        if end is None:
            end = self._get_out()
        start = max(0.0, min(start, dur))
        end = max(0.0, min(end, dur))
        self.in_var.set(fmt_time(start))
        self.out_var.set(fmt_time(end))
        self._draw_range()

    # --------------------------------------------------- output/estimation --

    def _selected_format(self) -> OutputFormat:
        label = self.format_var.get()
        for fmt in OUTPUT_FORMATS:
            if fmt.label == label:
                return fmt
        return OUTPUT_FORMATS[0]

    def _selected_width(self) -> int:
        label = self.width_var.get()
        for name, value in WIDTH_CHOICES:
            if name == label:
                return value
        return 0

    def _on_format_changed(self, *_):
        if self._syncing:
            return
        fmt = self._selected_format()
        self._update_output_extension(fmt)
        if self.quality_var.get() != "Custom":
            self._apply_quality_preset()
        else:
            self._update_estimate()

    def _on_quality_changed(self, *_):
        if self._syncing:
            return
        if self.quality_var.get() != "Custom":
            self._apply_quality_preset()
        else:
            self._update_estimate()

    def _apply_quality_preset(self):
        crf = quality_crf(self._selected_format(), self.quality_var.get())
        if crf is None:
            self._update_estimate()
            return
        self._syncing = True
        self.crf_var.set(crf)
        self._syncing = False
        self._update_crf_label()
        self._update_estimate()

    def _on_crf_changed(self, *_):
        if self._syncing:
            return
        self._syncing = True
        self.quality_var.set("Custom")
        self._syncing = False
        self._update_crf_label()
        self._update_estimate()

    def _on_crf_scale(self, _value=None):
        if not self._syncing and self.quality_var.get() != "Custom":
            self._syncing = True
            self.quality_var.set("Custom")
            self._syncing = False
        self._update_crf_label()
        self._update_estimate()

    def _update_output_extension(self, fmt: OutputFormat):
        path = self.out_path_var.get().strip().strip('"')
        if not path:
            return
        p = Path(path)
        if p.suffix.lower() in KNOWN_VIDEO_SUFFIXES and p.suffix.lower() != fmt.extension:
            self.out_path_var.set(str(p.with_suffix(fmt.extension)))

    def _update_estimate(self):
        if not self.info or self.info.duration <= 0:
            self.estimate_var.set("Estimate: -")
            return
        start, end = self._get_in(), self._get_out()
        if end - start < 0.05:
            self.estimate_var.set("Estimate: -")
            return
        fmt = self._selected_format()
        opt = TrimOptions(
            input=self.info.path,
            output="estimate" + fmt.extension,
            start=start,
            end=min(end, self.info.duration),
            mode=self.mode_var.get(),
            crf=int(round(self.crf_var.get())),
            preset=self.preset_var.get(),
            max_width=self._selected_width(),
            audio_bitrate=self.audio_var.get(),
            vcodec=fmt.vcodec,
            audio_codec=fmt.audio_codec,
            video_tag=fmt.video_tag,
        )
        size, video_bps = estimate_output(opt, self.info)
        if size <= 0:
            self.estimate_var.set("Estimate: -")
        elif opt.mode == "copy":
            self.estimate_var.set(f"~{human_size(size)}  ·  stream copy")
        else:
            self.estimate_var.set(
                f"~{human_size(size)}  ·  {video_bps / 1_000_000:.1f} Mbps video"
            )

    # ------------------------------------------------------ frame stepping --

    @property
    def _fps(self) -> float:
        if self.info and self.info.fps > 0:
            return self.info.fps
        return 25.0

    def _frame_count(self) -> int:
        if not self.info:
            return 0
        return max(0, int(round(self.info.duration * self._fps)))

    def _seek_to(self, seconds: float):
        if not self.info:
            return
        seconds = max(0.0, min(float(seconds), self.info.duration))
        self.pos_var.set(seconds)
        self._on_scrub(seconds, immediate=True)

    def step_frames(self, delta: int):
        if not self.info:
            return
        frame = int(round(float(self.pos_var.get()) * self._fps)) + delta
        frame = max(0, min(frame, self._frame_count()))
        self._seek_to(frame / self._fps)

    def step_seconds(self, delta: float):
        if not self.info:
            return
        self._seek_to(float(self.pos_var.get()) + delta)

    def _text_focused(self) -> bool:
        try:
            focus = self.root.focus_get()
        except Exception:
            return False
        return isinstance(focus, (self.tk.Entry, self.ttk.Entry, self.ttk.Combobox))

    def _key_seek(self, event, direction: int, absolute=None):
        if self._text_focused():
            return None
        if absolute == "start":
            self._seek_to(0.0)
        elif absolute == "end":
            self._seek_to(self.info.duration if self.info else 0.0)
        elif event.state & 0x0001:
            self.step_seconds(direction)
        else:
            self.step_frames(direction)
        return "break"

    def _key_mark(self, which: str):
        if self._text_focused():
            return None
        if which == "in":
            self.set_in()
        else:
            self.set_out()
        return "break"

    # ------------------------------------------------------ drag and drop ---

    def _setup_dnd(self):
        try:
            self.root.drop_target_register("DND_Files")
            self.root.dnd_bind("<<Drop>>", self._on_drop)
            self.root.dnd_bind("<<DropEnter>>", self._on_drop_enter)
            self.root.dnd_bind("<<DropLeave>>", self._on_drop_leave)
            self.dnd_enabled = True
        except Exception as exc:  # noqa: BLE001
            self.dnd_enabled = False
            self._log(f"Drag & drop unavailable: {exc}")

    def _on_drop_enter(self, _event=None):
        try:
            self.preview_canvas.configure(highlightbackground="#3b82f6")
        except Exception:
            pass
        self.status_var.set("Drop to open video")

    def _on_drop_leave(self, _event=None):
        try:
            self.preview_canvas.configure(highlightbackground="#c8c8c8")
        except Exception:
            pass
        if self.info:
            self.status_var.set("Ready. Set in/out and press Trim.")

    def _on_drop(self, event):
        self._on_drop_leave()
        try:
            paths = self.root.tk.splitlist(event.data)
        except Exception:
            paths = [event.data]
        for raw in paths:
            path = str(raw).strip().strip("{}").strip('"')
            if os.path.isfile(path):
                self.path_var.set(path)
                self.load_file(path)
                self._log(f"Drop: {path}")
                return
        self.status_var.set("Dropped item is not a file.")

    def _draw_placeholder(self, _event=None):
        if self.preview_img is not None:
            return
        c = self.preview_canvas
        c.delete("all")
        c.create_text(
            max(c.winfo_width() // 2, 100),
            max(c.winfo_height() // 2, 80),
            text="No preview",
            fill="#777777",
            font=("Segoe UI", 10),
        )

    def _draw_range(self):
        c = self.range_canvas
        c.delete("all")
        width = c.winfo_width()
        height = c.winfo_height()
        if width <= 1:
            return
        c.create_rectangle(0, 4, width, height - 4, fill="#dcdcdc", outline="")
        duration = self.info.duration if self.info else 0.0
        if duration <= 0:
            return
        x1 = width * max(0.0, min(1.0, self._get_in() / duration))
        x2 = width * max(0.0, min(1.0, self._get_out() / duration))
        if x2 > x1:
            c.create_rectangle(x1, 2, x2, height - 2, fill="#3b82f6", outline="")
        c.create_line(x1, 0, x1, height, fill="#1d4ed8", width=2)
        c.create_line(x2, 0, x2, height, fill="#1d4ed8", width=2)

    def _seek_from_range_click(self, event):
        if not self.info:
            return
        width = max(1, self.range_canvas.winfo_width())
        self.pos_var.set(self.info.duration * min(1.0, max(0.0, event.x / width)))
        self._on_scrub(self.pos_var.get(), immediate=True)

    def _update_crf_label(self, _value=None):
        self.crf_title.configure(text=f"Quality (CRF {int(round(self.crf_var.get()))})")

    def _update_mode(self):
        encode = self.mode_var.get() == "encode"
        widgets = [
            self.format_combo,
            self.quality_combo,
            self.crf_scale,
            self.preset_combo,
            self.width_combo,
            self.audio_combo,
        ]
        for widget in widgets:
            if isinstance(widget, self.ttk.Combobox):
                widget.configure(state="readonly" if encode else "disabled")
            else:
                widget.configure(state="normal" if encode else "disabled")

    # ------------------------------------------------------------- loading --

    def browse_input(self):
        path = self.filedialog.askopenfilename(
            title="Open video",
            filetypes=[
                ("Video files", "*.mp4 *.m4v *.mov *.mkv *.avi *.webm *.wmv *.flv *.ts *.mts"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.path_var.set(path)
            self.load_file(path)

    def load_from_entry(self):
        path = self.path_var.get().strip().strip('"')
        if path:
            self.load_file(path)

    def load_file(self, path: str):
        if not os.path.isfile(path):
            self.messagebox.showerror(APP_NAME, f"File not found:\n{path}")
            return

        # Invalidate any in-flight preview and point the decoder at the new file.
        self.preview_token += 1
        self.preview_img = None
        self.preview_canvas.delete("all")
        self._draw_placeholder()
        if self.preview_after is not None:
            try:
                self.root.after_cancel(self.preview_after)
            except Exception:
                pass
            self.preview_after = None
        if self.preview_decoder is not None:
            self.preview_decoder.load(path)

        self.status_var.set("Reading media info...")
        self.root.config(cursor="watch")
        self.root.update_idletasks()

        def work():
            try:
                info = probe(path)
            except Exception as exc:  # noqa: BLE001
                self._post(lambda e=exc: self._load_failed(str(e)))
                return
            self._post(lambda: self._load_done(info))

        threading.Thread(target=work, daemon=True).start()

    def _load_failed(self, message: str):
        self.root.config(cursor="")
        self.status_var.set("Could not read the file.")
        self._log("ERROR: " + message)
        self.messagebox.showerror(APP_NAME, message)

    def _load_done(self, info: MediaInfo):
        self.root.config(cursor="")
        if info.duration <= 0:
            self._load_failed("ffmpeg could not determine the duration of this file.")
            return

        self.info = info
        self.path_var.set(info.path)
        self.out_path_var.set(default_output(info.path))
        self._update_output_extension(self._selected_format())
        self.info_var.set(
            f"{info.resolution} @ {info.fps:.2f} fps  |  "
            f"{info.vcodec or '?'} / {info.acodec or 'no audio'}  |  {info.size_text}"
        )
        self.duration_var.set(f"Duration: {fmt_time(info.duration)}")
        self.in_var.set(fmt_time(0.0))
        self.out_var.set(fmt_time(info.duration))
        self.pos_var.set(min(1.0, info.duration))
        self.slider.configure(to=max(0.01, info.duration))
        if info.width and info.height:
            self.preview_canvas.configure(width=self.PREVIEW_W, height=self.PREVIEW_H)
        self._draw_range()
        self._update_mode()
        self._update_estimate()
        self.status_var.set("Ready. Set in/out and press Trim.")
        self.trim_btn.configure(state="normal")
        self.open_btn.configure(state="normal")
        self._log(
            f"Loaded {Path(info.path).name}: {info.resolution}, "
            f"{fmt_time(info.duration)}, {info.size_text}"
        )
        self._on_scrub(0.0, immediate=True)

    # ------------------------------------------------------------- preview --

    def _on_scrub(self, _value=None, immediate: bool = False):
        if not self.info:
            return
        position = max(0.0, min(float(self.pos_var.get()), self.info.duration))
        frame = int(round(position * self._fps))
        self.position_var.set(
            f"{fmt_time(position)}   frame {frame}/{self._frame_count()}"
        )
        self._pending_preview_pos = position

        if immediate:
            if self.preview_after is not None:
                try:
                    self.root.after_cancel(self.preview_after)
                except Exception:
                    pass
                self.preview_after = None
            self._last_preview_time = time.monotonic()
            self._request_preview(position)
        elif self.preview_after is None:
            # Throttle slider drags to ~25 fps instead of debouncing forever.
            delay = max(0.0, 0.04 - (time.monotonic() - self._last_preview_time))
            self.preview_after = self.root.after(
                max(0, int(delay * 1000)), self._fire_pending_preview
            )

    def _fire_pending_preview(self):
        self.preview_after = None
        if not self.info:
            return
        self._last_preview_time = time.monotonic()
        self._request_preview(self._pending_preview_pos)

    def _request_preview(self, position: float):
        self.preview_after = None
        if not self.info:
            return
        position = max(0.0, min(position, max(0.0, self.info.duration - 0.05)))
        self.preview_token += 1
        token = self.preview_token

        if self.preview_decoder is not None:
            self.preview_decoder.request(position, token)
            return

        path = self.info.path
        width, height = self.PREVIEW_W, self.PREVIEW_H

        def work():
            cmd = [
                ffmpeg_path(), "-v", "error", "-nostdin",
                "-ss", f"{position:.3f}", "-i", path,
                "-frames:v", "1",
                "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease",
                "-f", "image2pipe", "-vcodec", "png", "-",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=20,
                    creationflags=CREATE_NO_WINDOW,
                )
                data = proc.stdout
            except Exception:  # noqa: BLE001
                data = b""
            if token == self.preview_token:
                self._post(lambda: self._show_frame(data, token))

        threading.Thread(target=work, daemon=True).start()

    def _show_preview(self, image, request_id: int):
        if request_id != self.preview_token:
            return
        try:
            from PIL import ImageTk

            photo = ImageTk.PhotoImage(image, master=self.root)
        except Exception as exc:  # noqa: BLE001
            self._log(f"Preview display failed: {exc}")
            return
        self.preview_img = photo
        canvas = self.preview_canvas
        canvas.delete("all")
        canvas.create_image(
            max(canvas.winfo_width() // 2, self.PREVIEW_W // 2),
            max(canvas.winfo_height() // 2, self.PREVIEW_H // 2),
            image=photo,
            anchor="center",
        )

    def _show_frame(self, data: bytes, request_id: int | None = None):
        if request_id is not None and request_id != self.preview_token:
            return
        if not data:
            return
        try:
            encoded = base64.b64encode(data).decode("ascii")
            image = self.tk.PhotoImage(data=encoded, format="png")
        except Exception as exc:  # noqa: BLE001
            self._log(f"Preview failed: {exc}")
            return
        self.preview_img = image
        canvas = self.preview_canvas
        canvas.delete("all")
        canvas.create_image(
            max(canvas.winfo_width() // 2, self.PREVIEW_W // 2),
            max(canvas.winfo_height() // 2, self.PREVIEW_H // 2),
            image=image,
            anchor="center",
        )

    # --------------------------------------------------------------- trim ----

    def set_in(self):
        if not self.info:
            return
        self._commit_entries()
        value = max(0.0, min(float(self.pos_var.get()), self.info.duration))
        self.in_var.set(fmt_time(value))
        self._draw_range()

    def set_out(self):
        if not self.info:
            return
        value = max(0.0, min(float(self.pos_var.get()), self.info.duration))
        self.out_var.set(fmt_time(value))
        self._draw_range()

    def browse_output(self):
        fmt = self._selected_format()
        initial = self.out_path_var.get() or (self.path_var.get() and default_output(self.path_var.get()))
        initial_dir = str(Path(initial).parent) if initial else ""
        initial_name = Path(initial).name if initial else "output" + fmt.extension
        path = self.filedialog.asksaveasfilename(
            title="Save trimmed video as",
            initialdir=initial_dir or None,
            initialfile=initial_name,
            defaultextension=fmt.extension,
            filetypes=[
                ("MP4 video", "*.mp4"),
                ("Matroska video", "*.mkv"),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.out_path_var.set(path)

    def start_trim(self):
        if not self.info:
            self.messagebox.showinfo(APP_NAME, "Open a video first.")
            return
        if self.cancel_event is not None:
            return

        self._commit_entries()
        start = self._get_in()
        end = self._get_out()
        output = self.out_path_var.get().strip().strip('"')

        if not output:
            self.messagebox.showerror(APP_NAME, "Choose an output file.")
            return
        if os.path.abspath(output) == os.path.abspath(self.info.path):
            self.messagebox.showerror(APP_NAME, "Output cannot overwrite the input file.")
            return
        if end - start < 0.05:
            self.messagebox.showerror(APP_NAME, "Out point must be after the in point.")
            return
        end = min(end, self.info.duration)
        if start >= end:
            self.messagebox.showerror(APP_NAME, "In point must be before the out point.")
            return

        output_dir = Path(output).parent
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.messagebox.showerror(APP_NAME, f"Cannot create output folder:\n{exc}")
            return
        if os.path.exists(output):
            if not self.messagebox.askyesno(
                APP_NAME, f"File already exists. Overwrite?\n\n{output}"
            ):
                return

        width = self._selected_width()
        fmt = self._selected_format()

        options = TrimOptions(
            input=self.info.path,
            output=output,
            start=start,
            end=end,
            mode=self.mode_var.get(),
            crf=int(round(self.crf_var.get())),
            preset=self.preset_var.get(),
            max_width=width,
            audio_bitrate=self.audio_var.get(),
            vcodec=fmt.vcodec,
            audio_codec=fmt.audio_codec,
            video_tag=fmt.video_tag,
        )

        self.output_path = output
        self.cancel_event = threading.Event()
        self.trim_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self.open_btn.configure(state="disabled")
        self.progress.configure(value=0)
        self.status_var.set("Trimming...")
        self._log(
            f"Trim {fmt_time(start)} -> {fmt_time(end)} "
            f"({fmt_time(options.duration)}) mode={options.mode}"
        )

        def progress(seconds: float, total: float):
            pct = max(0.0, min(100.0, seconds / total * 100.0)) if total else 0.0
            self._post(lambda: self._set_progress(pct))

        def work():
            ok, message = run_trim(
                options,
                on_progress=progress,
                cancel_event=self.cancel_event,
                on_log=self._thread_log,
            )
            self._post(lambda: self._trim_done(ok, message, options))

        threading.Thread(target=work, daemon=True).start()

    def _set_progress(self, pct: float):
        self.progress.configure(value=pct)

    def _trim_done(self, ok: bool, message: str, options: TrimOptions):
        self.cancel_event = None
        self.trim_btn.configure(state="normal")
        self.cancel_btn.configure(state="disabled")
        self.open_btn.configure(state="normal")

        if ok:
            self.progress.configure(value=100)
            self.status_var.set(f"Done: {options.output}  ({message})")
            self._log(f"Done: {message} -> {options.output}")
            self.messagebox.showinfo(
                APP_NAME, f"Trim complete.\n\n{options.output}\nSize: {message}"
            )
        elif message == "Canceled.":
            self.progress.configure(value=0)
            self.status_var.set("Canceled.")
            self._log("Canceled.")
        else:
            self.progress.configure(value=0)
            self.status_var.set("Trim failed. See the log for details.")
            self._log("ERROR:\n" + message)
            self.messagebox.showerror(APP_NAME, "Trim failed:\n\n" + message)

    def cancel_trim(self):
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.status_var.set("Canceling...")

    def open_output_folder(self):
        target = self.output_path
        if not target:
            return
        folder = str(Path(target).parent)
        try:
            if IS_WINDOWS:
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as exc:  # noqa: BLE001
            self.messagebox.showerror(APP_NAME, f"Could not open folder:\n{exc}")

    def _on_close(self):
        if self.cancel_event is not None:
            if not self.messagebox.askyesno(
                APP_NAME, "A trim is still running. Cancel it and quit?"
            ):
                return
            self.cancel_event.set()
        if self.preview_after is not None:
            try:
                self.root.after_cancel(self.preview_after)
            except Exception:
                pass
            self.preview_after = None
        if self.preview_decoder is not None:
            try:
                self.preview_decoder.close()
            except Exception:
                pass
            self.preview_decoder = None
        self.root.destroy()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="quicktrim",
        description="Trim a video with ffmpeg. Run with no arguments for the GUI.",
    )
    parser.add_argument("input", help="input video")
    parser.add_argument("-o", "--output", help="output file (default: *_trimmed)")
    parser.add_argument("-s", "--start", default="0", help="in point (seconds or HH:MM:SS)")
    parser.add_argument("-e", "--end", help="out point (default: end of file)")
    parser.add_argument("--copy", action="store_true", help="stream copy (keyframe-accurate)")
    parser.add_argument(
        "--format", default="mp4-h264", choices=[f.key for f in OUTPUT_FORMATS],
        help="output format (default mp4-h264)",
    )
    parser.add_argument(
        "--crf", type=int, default=None,
        help="quality CRF (default depends on format; lower = better/bigger)",
    )
    parser.add_argument("--preset", default="medium", choices=ENCODE_PRESETS)
    parser.add_argument("--max-width", type=int, default=0, help="downscale to this width")
    parser.add_argument("--audio-bitrate", default="128k", choices=AUDIO_CHOICES)
    args = parser.parse_args(argv)

    if not find_ffmpeg():
        print(
            "error: ffmpeg was not found.\n"
            "Install it and add it to PATH, set FFMPEG to its full path, or "
            "run the GUI and use File > Locate ffmpeg.",
            file=sys.stderr,
        )
        return 2

    input_path = os.path.abspath(args.input)
    if not os.path.isfile(input_path):
        print(f"error: file not found: {input_path}", file=sys.stderr)
        return 2

    fmt = output_format(args.format)
    crf = args.crf if args.crf is not None else fmt.base_crf
    info = probe(input_path)
    start = parse_time(args.start)
    end = parse_time(args.end) if args.end else info.duration
    if start is None or end is None:
        print("error: could not parse start/end time", file=sys.stderr)
        return 2
    if end <= start:
        print("error: end must be after start", file=sys.stderr)
        return 2

    if args.output:
        output = os.path.abspath(args.output)
    else:
        output = str(Path(default_output(input_path)).with_suffix(fmt.extension))

    options = TrimOptions(
        input=input_path,
        output=output,
        start=start,
        end=end,
        mode="copy" if args.copy else "encode",
        crf=crf,
        preset=args.preset,
        max_width=args.max_width,
        audio_bitrate=args.audio_bitrate,
        vcodec=fmt.vcodec,
        audio_codec=fmt.audio_codec,
        video_tag=fmt.video_tag,
    )

    estimate, _ = estimate_output(options, info)
    if estimate:
        print(f"target ~{human_size(estimate)}  ({fmt.key}, CRF {crf})")

    def progress(seconds: float, total: float):
        pct = min(100.0, seconds / total * 100.0) if total else 0.0
        line = f"\r{pct:5.1f}%  {fmt_time(seconds)} / {fmt_time(total)}"
        sys.stdout.write(line)
        sys.stdout.flush()

    ok, message = run_trim(options, on_progress=progress, on_log=lambda s: None)
    print()
    if ok:
        print(f"saved {output} ({message})")
        return 0
    print(f"error: {message}", file=sys.stderr)
    return 1


def main() -> int:
    argv = sys.argv[1:]
    if argv:
        return cli(argv)

    import tkinter as tk

    add_venv_site_packages()
    dnd = False
    try:
        from tkinterdnd2 import TkinterDnD

        root = TkinterDnD.Tk()
        dnd = True
    except Exception:
        root = tk.Tk()

    try:
        style = __import__("tkinter.ttk", fromlist=["Style"]).Style()
        style.theme_use("vista")
    except Exception:
        pass
    QuickTrimApp(root, dnd=dnd)
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        # pythonw.exe has no console, so leave a breadcrumb and show a dialog.
        import traceback

        details = traceback.format_exc()
        try:
            Path(__file__).with_name("quicktrim-error.log").write_text(
                details, encoding="utf-8"
            )
        except Exception:
            pass
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                APP_NAME,
                "QuickTrim failed to start.\n\n"
                + details.strip().splitlines()[-1]
                + "\n\nDetails: quicktrim-error.log",
            )
            root.destroy()
        except Exception:
            pass
        raise
