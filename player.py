#!/usr/bin/env python3
"""VGM TUI Player — Textual frontend for vgm2wav2

Usage:
    python player.py [--bin PATH] <file.vgm|file.m3u> [file2 ...]

Dependencies:
    pip install textual sounddevice numpy
"""

import ctypes
import gzip
import os
import queue as _queue
import random
import re
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

IS_WINDOWS = sys.platform == "win32"


def _suspend_process(pid: int):
    if IS_WINDOWS:
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)
        if handle:
            ctypes.windll.ntdll.NtSuspendProcess(handle)
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGSTOP)


def _resume_process(pid: int):
    if IS_WINDOWS:
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)
        if handle:
            ctypes.windll.ntdll.NtResumeProcess(handle)
            ctypes.windll.kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGCONT)


import numpy as np
import sounddevice as sd
from rich.cells import cell_len
from rich.text import Text as RichText
from textual.app import App, ComposeResult
from textual.message import Message
from textual.screen import ModalScreen
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Checkbox, DirectoryTree, Footer, Header, Input, Label, ListItem, ListView,
    Select, Static, TabbedContent, TabPane,
)

# ── Constants ─────────────────────────────────────────────────────────────

AUDIO_EXTS = {
    '.vgm', '.vgz', '.s98', '.dro', '.gym',
    '.nsf', '.nsfe', '.spc', '.gbs', '.ay', '.hes', '.kss', '.sap',
}
STD_AUDIO_EXTS = {'.wav', '.mp3', '.flac', '.aac', '.ogg', '.opus', '.m4a'}
PLAYLIST_EXTS = {'.m3u'}

SAMPLE_RATE  = 44100
CHANNELS     = 2
CHUNK_FRAMES = 4096         # was 2048 — larger block = fewer callbacks, less underrun risk
_QUEUE_MAX   = 80           # ~80 * 4096/44100 ≈ 7.4 s of buffer headroom
RING_FRAMES  = 16384        # recent output kept for the visualizer (~0.37 s)
FFT_SIZE     = 4096

# ── Metadata parsing ──────────────────────────────────────────────────────

def _read_bytes(path: str) -> bytes:
    p = Path(path)
    if p.suffix.lower() == ".vgz":
        with gzip.open(path, "rb") as f:
            return f.read()
    with open(path, "rb") as f:
        return f.read()


def _parse_vgm(path: str) -> dict:
    meta = {"title": "", "game": "", "system": "", "author": "", "date": ""}
    try:
        data = _read_bytes(path)
        if data[:4] != b"Vgm ":
            return meta
        gd3_rel = struct.unpack_from("<I", data, 0x14)[0]
        if gd3_rel == 0:
            return meta
        pos = 0x14 + gd3_rel
        if pos + 12 > len(data) or data[pos:pos+4] != b"Gd3 ":
            return meta
        pos += 12  # skip tag + version + length

        def next_str() -> str:
            nonlocal pos
            end = pos
            while end + 1 < len(data) and (data[end] or data[end + 1]):
                end += 2
            s = data[pos:end].decode("utf-16-le", errors="replace")
            pos = end + 2
            return s

        meta["title"]  = next_str(); next_str()   # EN, JP
        meta["game"]   = next_str(); next_str()
        meta["system"] = next_str(); next_str()
        meta["author"] = next_str(); next_str()
        meta["date"]   = next_str()
    except Exception:
        pass
    return meta


def _parse_spc(path: str) -> dict:
    meta = {"title": "", "game": "", "system": "SPC700 (SNES)", "author": "", "date": ""}
    try:
        with open(path, "rb") as f:
            h = f.read(256)
        if not h[:27].startswith(b"SNES-SPC700 Sound File Data"):
            return meta
        if h[0x23] == 0x1a:
            def s(a, b): return h[a:b].rstrip(b"\x00").decode("ascii", errors="replace")
            meta["title"]  = s(0x2e, 0x4e)
            meta["game"]   = s(0x4e, 0x5e)
            meta["author"] = s(0xb1, 0xc1)
    except Exception:
        pass
    return meta


def _parse_nsf(path: str) -> dict:
    meta = {"title": "", "game": "", "system": "NES", "author": "", "date": ""}
    try:
        with open(path, "rb") as f:
            h = f.read(128)
        if h[:5] != b"NESM\x1a":
            return meta
        def s(a, b): return h[a:b].rstrip(b"\x00").decode("ascii", errors="replace")
        meta["title"]  = s(0x0e, 0x2e)
        meta["author"] = s(0x2e, 0x4e)
    except Exception:
        pass
    return meta


def get_metadata(path: str) -> dict:
    ext = Path(path).suffix.lower()
    if ext in (".vgm", ".vgz"):
        m = _parse_vgm(path)
    elif ext == ".spc":
        m = _parse_spc(path)
    elif ext in (".nsf", ".nsfe"):
        m = _parse_nsf(path)
    else:
        m = {"title": "", "game": "", "system": "", "author": "", "date": ""}
    if not m.get("title"):
        m["title"] = Path(path).stem
    return m


# ── M3U parsing ───────────────────────────────────────────────────────────

def parse_m3u(path: str) -> list[tuple[str, Optional[str]]]:
    """Returns list of (filepath, extinf_title|None)."""
    entries: list[tuple[str, Optional[str]]] = []
    base = Path(path).parent
    extinf_title: Optional[str] = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if line.startswith("#EXTINF:"):
                    parts = line[8:].split(",", 1)
                    extinf_title = parts[1].strip() if len(parts) > 1 else None
                elif not line.startswith("#"):
                    fp = Path(line)
                    if not fp.is_absolute():
                        fp = base / fp
                    entries.append((str(fp), extinf_title))
                    extinf_title = None
    except Exception:
        pass
    return entries


def write_m3u(path: str, playlist: list[tuple[str, Optional[str]]]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for fp, title in playlist:
            display = title or Path(fp).stem
            f.write(f"#EXTINF:-1,{display}\n")
            f.write(f"{fp}\n")


# ── Audio Engine ──────────────────────────────────────────────────────────

class AudioEngine:
    def __init__(self, binary: str):
        self._bin = binary
        self._proc: Optional[subprocess.Popen] = None
        self._stream: Optional[sd.OutputStream] = None
        # Queue of int16 numpy chunks — avoids large array concat under a lock.
        # queue.Queue operations are O(1) pointer ops, minimising GIL hold time
        # in the audio callback and reader thread.
        self._chunk_q: _queue.Queue = _queue.Queue(maxsize=_QUEUE_MAX)
        self._leftover = np.zeros(0, dtype=np.int16)
        self._running = False
        self._paused = False
        self._elapsed = 0.0
        self._duration = 0.0
        self._on_finish: Optional[callable] = None
        # Set by the reader at decoder EOF; the audio callback then sets
        # _drained once every queued sample has been handed to the device.
        self._eof = False
        self._drained = threading.Event()
        self._gen = 0               # bumped per play() so stale readers bail out
        self._file: Optional[str] = None
        self._loops = 2
        self._fade = 8.0
        # Ring buffer of recently output samples. The audio callback only
        # copies into it; all analysis happens on the UI thread.
        self._ring = np.zeros((RING_FRAMES, CHANNELS), dtype=np.float32)
        self._ring_pos = 0          # total frames ever written
        self._ring_time = 0.0       # monotonic time of the last write
        self._ring_block = CHUNK_FRAMES
        self._vis_lock = threading.Lock()

    def play(self, filepath: str, loops: int = 2, fade: float = 8.0,
             on_finish=None, start: float = 0.0):
        self.stop()
        self._file, self._loops, self._fade = filepath, loops, fade
        self._gen += 1
        self._eof = False
        self._drained.clear()
        self._running = True
        self._paused = False
        self._elapsed = start
        self._duration = 0.0
        self._on_finish = on_finish
        self._leftover = np.zeros(0, dtype=np.int16)
        # drain any leftover chunks from a previous play
        while not self._chunk_q.empty():
            try:
                self._chunk_q.get_nowait()
            except _queue.Empty:
                break

        ext = Path(filepath).suffix.lower()
        if ext in STD_AUDIO_EXTS:
            cmd = ['ffmpeg', '-hide_banner']
            if start > 0:
                cmd += ['-ss', f"{start:.3f}"]   # input seek: fast
            cmd += ['-i', filepath,
                    '-f', 's16le', '-ac', '2', '-ar', str(SAMPLE_RATE), '-']
        else:
            cmd = [self._bin, "--stdout", "--bps", "16",
                   f"--loops={loops}", f"--fade={fade}"]
            if start > 0:
                cmd.append(f"--start={start:.3f}")
            cmd.append(filepath)
        self._proc = proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

        # Parse duration from stderr:
        #   vgm2wav2 → "filename  [12.3s]"
        #   ffmpeg   → "  Duration: 00:03:45.23, ..."
        # Both report the full length even when started at an offset.
        def _stderr_reader():
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace")
                m = re.search(r'\[(\d+\.?\d*)s\]', line)
                if m:
                    self._duration = float(m.group(1))
                    break
                m = re.search(r'Duration:\s*(\d+):(\d+):(\d+\.?\d*)', line)
                if m:
                    h, mn, sc = int(m.group(1)), int(m.group(2)), float(m.group(3))
                    self._duration = h * 3600 + mn * 60 + sc
                    break
            proc.stderr.read()  # drain rest

        threading.Thread(target=_stderr_reader, daemon=True).start()

        self._stream = sd.OutputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            blocksize=CHUNK_FRAMES,
            callback=self._audio_cb,
        )
        self._stream.start()
        threading.Thread(target=self._reader,
                         args=(self._gen, self._proc), daemon=True).start()

    def _reader(self, gen: int, proc: subprocess.Popen):
        live = lambda: self._running and self._gen == gen
        chunk_bytes = CHUNK_FRAMES * CHANNELS * 2
        while live():
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            # .copy() so the bytes object can be freed and we own the buffer
            samples = np.frombuffer(data, dtype=np.int16).copy()
            # queue.put blocks when full, giving natural backpressure
            # without any numpy allocation under a lock
            while live():
                try:
                    self._chunk_q.put(samples, timeout=0.05)
                    break
                except _queue.Full:
                    continue
        if not live():
            return  # stopped or replaced by another track
        # Decoder is done, but up to _QUEUE_MAX chunks (~7 s) may still be
        # waiting to be played. Finish only after the callback drains them.
        self._eof = True
        while live() and not self._drained.wait(0.05):
            pass
        if not live():
            return
        time.sleep(CHUNK_FRAMES / SAMPLE_RATE)  # let the last block sound
        if not live():
            return
        self._running = False
        if self._on_finish:
            self._on_finish()

    def _audio_cb(self, outdata, frames, time_info, status):
        # While paused, emit silence and leave the queue untouched. Pausing only
        # the producer is not enough: fast decoders (ffmpeg for mp3 etc.) fill
        # the whole queue ahead of time, so playback would continue for
        # several seconds from the buffered chunks.
        if self._paused:
            outdata.fill(0)
            return

        need = frames * CHANNELS

        # Fill from leftover + queue chunks.
        # queue.get_nowait() is a fast O(1) deque pop — no large array allocation
        # under a shared lock, so the GIL is held only briefly.
        buf = self._leftover
        while len(buf) < need:
            try:
                chunk = self._chunk_q.get_nowait()
                buf = np.concatenate([buf, chunk]) if len(buf) else chunk
            except _queue.Empty:
                break

        if len(buf) >= need:
            outdata[:] = buf[:need].reshape(frames, CHANNELS)
            self._leftover = buf[need:]
        else:
            # underrun — output silence for missing samples
            flat = np.zeros(need, dtype=np.int16)
            flat[:len(buf)] = buf
            outdata[:] = flat.reshape(frames, CHANNELS)
            self._leftover = np.zeros(0, dtype=np.int16)

        if self._eof and not len(self._leftover) and self._chunk_q.empty():
            self._drained.set()

        self._elapsed += frames / SAMPLE_RATE
        self._ring_write(outdata)

    def _ring_write(self, block: np.ndarray):
        n = min(len(block), RING_FRAMES)
        data = block[-n:].astype(np.float32) * (1.0 / 32768.0)
        with self._vis_lock:
            start = self._ring_pos % RING_FRAMES
            first = min(n, RING_FRAMES - start)
            self._ring[start:start + first] = data[:first]
            if first < n:
                self._ring[:n - first] = data[first:]
            self._ring_pos += n
            self._ring_time = time.monotonic()
            self._ring_block = n

    def pause(self):
        if self._proc and not self._paused:
            self._paused = True
            _suspend_process(self._proc.pid)

    def resume(self):
        if self._proc and self._paused:
            self._paused = False
            _resume_process(self._proc.pid)

    def seek(self, pos: float):
        """Restart the current track at ``pos`` seconds, keeping pause state."""
        if not self._proc or not self._file:
            return
        duration = self._duration
        if duration > 0:
            pos = min(pos, max(duration - 1.0, 0.0))
        pos = max(pos, 0.0)
        was_paused, on_finish = self._paused, self._on_finish
        self.play(self._file, self._loops, self._fade, on_finish, start=pos)
        if not self._duration:
            self._duration = duration
        if was_paused:
            self.pause()

    def seek_relative(self, delta: float):
        self.seek(self._elapsed + delta)

    def toggle_pause(self):
        if self._paused:
            self.resume()
        else:
            self.pause()

    def stop(self):
        self._running = False
        self._paused = False
        self._on_finish = None  # clear before killing to prevent spurious callback
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        if self._proc:
            try:
                _resume_process(self._proc.pid)  # unfreeze if paused
            except Exception:
                pass
            self._proc.kill()
            self._proc.wait()
            self._proc = None
        while not self._chunk_q.empty():
            try:
                self._chunk_q.get_nowait()
            except _queue.Empty:
                break
        self._leftover = np.zeros(0, dtype=np.int16)
        with self._vis_lock:
            self._ring[:] = 0.0
        self._elapsed = 0.0

    @property
    def elapsed(self) -> float:
        return self._elapsed

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def is_playing(self) -> bool:
        return self._running

    @property
    def is_paused(self) -> bool:
        return self._paused

    def get_window(self, n: int) -> np.ndarray:
        """Return the last ``n`` frames (n, CHANNELS) near what is audible now.

        A callback block starts sounding roughly when the next callback fires,
        so the play head is estimated by interpolating inside the newest block.
        This lets the UI animate at a higher rate than the callback rate.
        """
        n = min(n, RING_FRAMES - CHUNK_FRAMES)
        with self._vis_lock:
            since = time.monotonic() - self._ring_time
            ahead = int(min(max(since, 0.0) * SAMPLE_RATE, self._ring_block))
            end = self._ring_pos - self._ring_block + ahead
            idx = (np.arange(end - n, end) % RING_FRAMES)
            return self._ring[idx]


# ── Textual widgets ───────────────────────────────────────────────────────

class MetadataPanel(Static):
    DEFAULT_CSS = """
    MetadataPanel {
        height: 6;
        border: solid $primary;
        padding: 0 1;
    }
    """

    def update_meta(self, meta: dict):
        parts = [f"[bold white]{meta['title']}[/bold white]"]
        row2 = []
        if meta.get("game"):
            row2.append(f"[cyan]Game:[/cyan] {meta['game']}")
        if meta.get("system"):
            row2.append(f"[cyan]System:[/cyan] {meta['system']}")
        if row2:
            parts.append("  ".join(row2))
        if meta.get("author"):
            parts.append(f"[cyan]Author:[/cyan] {meta['author']}")
        if meta.get("date"):
            parts.append(f"[cyan]Date:[/cyan] {meta['date']}")
        self.update("\n".join(parts))


# ── Visualizer ────────────────────────────────────────────────────────────

def _gradient(stops: list, n: int) -> list[str]:
    """n hex colors interpolated across [(pos 0..1, (r, g, b)), ...]."""
    pos = np.array([p for p, _ in stops], dtype=float)
    rgb = np.array([c for _, c in stops], dtype=float)
    out = []
    for x in np.linspace(0.0, 1.0, n):
        r, g, b = (int(np.interp(x, pos, rgb[:, k])) for k in range(3))
        out.append(f"#{r:02x}{g:02x}{b:02x}")
    return out


_BLOCK      = " ▁▂▃▄▅▆▇█"
_BAR_GRAD   = _gradient([(0.0, (0, 190, 255)), (0.45, (70, 255, 140)),
                         (0.75, (255, 215, 0)), (1.0, (255, 50, 80))], 64)
_HEAT       = _gradient([(0.0, (6, 6, 18)), (0.22, (40, 12, 110)),
                         (0.48, (170, 25, 125)), (0.74, (255, 115, 25)),
                         (1.0, (255, 250, 190))], 48)
_SCOPE_GRAD = _gradient([(0.0, (90, 255, 230)), (0.5, (90, 160, 255)),
                         (1.0, (220, 90, 255))], 32)
_PEAK_STYLE = "bold #f0f0ff"
# Braille dot bits for a 4 (rows) x 2 (cols) cell
_BRAILLE_W = np.array([[0x01, 0x08], [0x02, 0x10], [0x04, 0x20], [0x40, 0x80]])

VIS_MODES = [("spectrum", "Spectrum"), ("scope", "Oscilloscope"),
             ("spectrogram", "Spectrogram")]


class _Analyzer:
    """Log-frequency band analyzer with a fixed dB range."""
    F_LO, F_HI = 40.0, 16000.0
    TILT_DB_PER_OCT = 1.5    # lift highs so harmonics are visible next to bass

    def __init__(self):
        self._win = np.hanning(FFT_SIZE).astype(np.float32)
        self._norm = 2.0 / self._win.sum()            # full-scale sine → 1.0
        self._freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / SAMPLE_RATE)
        self._bands: dict[int, tuple] = {}

    def _layout(self, n: int):
        if n not in self._bands:
            df = SAMPLE_RATE / FFT_SIZE
            edges = np.geomspace(self.F_LO, self.F_HI, n + 1)
            lo = np.ceil(edges[:-1] / df).astype(int)
            hi = np.ceil(edges[1:] / df).astype(int)
            centers = np.sqrt(edges[:-1] * edges[1:])
            tilt = self.TILT_DB_PER_OCT * np.log2(centers / 1000.0)
            self._bands[n] = (lo, hi, hi > lo, centers, tilt)
        return self._bands[n]

    def bands_db(self, mono: np.ndarray, n: int) -> np.ndarray:
        mag = np.abs(np.fft.rfft(mono[-FFT_SIZE:] * self._win)) * self._norm
        lo, hi, wide, centers, tilt = self._layout(n)
        # Wide bands take the max bin; bands narrower than one bin interpolate
        peak = np.maximum.reduceat(mag[:hi[-1]], lo)
        interp = np.interp(centers, self._freqs, mag)
        vals = np.where(wide, peak, interp)
        return 20.0 * np.log10(vals + 1e-9) + tilt


class VisualizerPanel(Static):
    """Spectrum bars / braille oscilloscope / spectrogram waterfall."""

    class SeekRequested(Message):
        """The progress bar was clicked at ``fraction`` (0..1) of the track."""
        def __init__(self, fraction: float) -> None:
            self.fraction = fraction
            super().__init__()
    DEFAULT_CSS = """
    VisualizerPanel {
        height: 12;
        border: solid $accent;
        border-title-color: $text-accent;
        padding: 0 1;
    }
    """

    SPEC_DB = (-58.0, -24.0)      # dB range mapped to the bar height
    HEAT_DB = (-64.0, -26.0)      # dB range mapped to the heat colormap
    FALL_PER_SEC = 1.6            # bar fall speed (full height / s)
    PEAK_HOLD = 0.45              # seconds peak caps stay before falling
    PEAK_FALL_PER_SEC = 0.55
    SCOPE_SPAN = 1024             # samples shown across the scope

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mode = 0
        self._an = _Analyzer()
        self._last_t = time.monotonic()
        self._levels = np.zeros(0)
        self._peaks = np.zeros(0)
        self._hold = np.zeros(0)
        self._gain = 1.0
        self._heat = np.zeros((0, 0))
        self._frame: Optional[RichText] = None
        self._bar: Optional[tuple[int, int]] = None   # (start x, width) in content
        self._update_title()

    def cycle_mode(self):
        self.mode = (self.mode + 1) % len(VIS_MODES)
        self._update_title()

    def _update_title(self):
        self.border_title = f"{VIS_MODES[self.mode][1]}"
        self.border_subtitle = "v: 모드 전환"

    # ── frame ────────────────────────────────────────────────────────────

    def render_frame(self, engine: "AudioEngine"):
        now = time.monotonic()
        dt = min(now - self._last_t, 0.2)
        self._last_t = now

        w = self.content_size.width
        rows = self.content_size.height - 1           # last line = progress
        if w < 8 or rows < 2:
            return

        # Freeze the picture while paused instead of decaying it
        if not engine.is_paused or self._frame is None:
            stereo = engine.get_window(FFT_SIZE)
            mono = stereo.mean(axis=1)
            kind = VIS_MODES[self.mode][0]
            if kind == "spectrum":
                self._frame = self._spectrum(mono, w, rows, dt)
            elif kind == "scope":
                self._frame = self._scope(mono, w, rows)
            else:
                self._frame = self._spectrogram(mono, w, rows)

        out = self._frame.copy()
        out.append("\n")
        line, self._bar = self._progress(engine, w)
        out.append_text(line)
        self.update(out)

    def on_click(self, event) -> None:
        off = event.get_content_offset(self)
        if off is None or self._bar is None:
            return
        if off.y != self.content_size.height - 1:      # progress line only
            return
        x0, bar_w = self._bar
        if x0 - 1 <= off.x <= x0 + bar_w:              # allow the edge cells
            frac = min(max((off.x - x0) / max(bar_w - 1, 1), 0.0), 1.0)
            self.post_message(self.SeekRequested(frac))

    # ── spectrum bars ────────────────────────────────────────────────────

    def _spectrum(self, mono, w, rows, dt) -> RichText:
        nb = (w + 1) // 2                             # 1-cell bar + 1-cell gap
        if len(self._levels) != nb:
            self._levels = np.zeros(nb)
            self._peaks = np.zeros(nb)
            self._hold = np.zeros(nb)

        lo, hi = self.SPEC_DB
        target = np.clip((self._an.bands_db(mono, nb) - lo) / (hi - lo), 0, 1)

        # Fast attack, constant-speed fall
        lv = self._levels
        rising = target > lv
        lv[rising] += (target[rising] - lv[rising]) * 0.7
        lv[~rising] = np.maximum(target[~rising], lv[~rising] - self.FALL_PER_SEC * dt)

        # Peak caps: hold, then fall
        pk, hold = self._peaks, self._hold
        bump = lv >= pk
        pk[bump] = lv[bump]
        hold[bump] = self.PEAK_HOLD
        hold[~bump] -= dt
        falling = ~bump & (hold <= 0)
        pk[falling] = np.maximum(lv[falling], pk[falling] - self.PEAK_FALL_PER_SEC * dt)

        margin = (w - (nb * 2 - 1)) // 2
        sub = lv * rows * 8
        peak_row = np.minimum((pk * rows).astype(int), rows - 1)
        lines = []
        for r in range(rows - 1, -1, -1):             # top → bottom
            cell = np.clip(sub - r * 8, 0, 8).astype(int)
            chars = [" "] * margin
            caps = []
            for i, c in enumerate(cell):
                if c == 0 and peak_row[i] == r and pk[i] > 0.03:
                    caps.append(margin + i * 2)
                    chars.append("▔")
                else:
                    chars.append(_BLOCK[c])
                chars.append(" ")
            color = _BAR_GRAD[int(r / max(rows - 1, 1) * (len(_BAR_GRAD) - 1))]
            line = RichText("".join(chars[:w]), style=color)
            for x in caps:
                line.stylize(_PEAK_STYLE, x, x + 1)
            lines.append(line)
        return RichText("\n").join(lines)

    # ── braille oscilloscope ─────────────────────────────────────────────

    def _scope(self, mono, w, rows) -> RichText:
        xs, ys = w * 2, rows * 4
        span = self.SCOPE_SPAN
        mono = mono - mono.mean()                     # chips often carry DC offset
        n = len(mono)

        # Rising zero-crossing trigger for a stable waveform
        start = n - span - 1
        lo_s = max(1, n - span * 2)
        seg = mono[lo_s:start + 1]
        cross = np.nonzero((seg[:-1] < 0) & (seg[1:] >= 0))[0]
        if len(cross):
            start = lo_s + cross[-1] + 1
        win = mono[start:start + span + 1]

        # Smoothed auto-gain: drop instantly, rise slowly
        target = min(0.9 / max(np.abs(win).max(), 0.02), 8.0)
        self._gain = target if target < self._gain else self._gain + (target - self._gain) * 0.05

        edges = np.linspace(0, span, xs + 1).astype(int)
        mn = np.minimum.reduceat(win[:span], edges[:-1])
        mx = np.maximum.reduceat(win[:span], edges[:-1])
        nxt = win[edges[1:]]                           # connect to next column
        mn, mx = np.minimum(mn, nxt), np.maximum(mx, nxt)

        def to_y(v):
            return np.clip(((1.0 - v * self._gain) * 0.5 * (ys - 1)).round(), 0, ys - 1)

        top, bot = to_y(mx), to_y(mn)
        yy = np.arange(ys)[:, None]
        grid = (yy >= top[None, :]) & (yy <= bot[None, :])
        codes = (grid.reshape(rows, 4, w, 2) * _BRAILLE_W[None, :, None, :]).sum(axis=(1, 3))

        lines = []
        for r in range(rows):
            text = "".join(chr(0x2800 + c) if c else " " for c in codes[r])
            dist = abs(r - (rows - 1) / 2) / max((rows - 1) / 2, 1)
            lines.append(RichText(text, style=_SCOPE_GRAD[int(dist * (len(_SCOPE_GRAD) - 1))]))
        return RichText("\n").join(lines)

    # ── spectrogram waterfall ────────────────────────────────────────────

    def _spectrogram(self, mono, w, rows) -> RichText:
        px = rows * 2                                  # ▀ = 2 pixels per cell
        if self._heat.shape != (px, w):
            self._heat = np.zeros((px, w))
        lo, hi = self.HEAT_DB
        col = np.clip((self._an.bands_db(mono, px) - lo) / (hi - lo), 0, 1)
        self._heat = np.roll(self._heat, -1, axis=1)
        self._heat[:, -1] = col ** 1.3

        q = (self._heat * (len(_HEAT) - 1)).astype(int)
        lines = []
        for r in range(rows):
            upper, lower = q[px - 1 - 2 * r], q[px - 2 - 2 * r]
            line = RichText("▀" * w)
            x = 0
            while x < w:                               # merge equal-color runs
                u, d = upper[x], lower[x]
                e = x + 1
                while e < w and upper[e] == u and lower[e] == d:
                    e += 1
                line.stylize(f"{_HEAT[u]} on {_HEAT[d]}", x, e)
                x = e
            lines.append(line)
        return RichText("\n").join(lines)

    # ── progress line ────────────────────────────────────────────────────

    @staticmethod
    def _progress(engine: "AudioEngine", w: int):
        """Return the progress line and the bar's (start x, width), if drawn."""
        elapsed, duration = engine.elapsed, engine.duration
        status = "⏸ " if engine.is_paused else "▶ "
        e_str = f"{int(elapsed // 60)}:{int(elapsed % 60):02d}"
        out = RichText(status, style="bold")
        out.append(e_str, style="cyan")
        if duration <= 0:
            return out, None
        d_str = f"{int(duration // 60)}:{int(duration % 60):02d}"
        head = cell_len(status) + len(e_str) + 1
        bar_w = w - head - len(d_str) - 1
        bar = None
        if bar_w > 0:
            bar = (head, bar_w)
            filled = int(min(elapsed / duration, 1.0) * bar_w)
            out.append(" ")
            for i in range(filled):
                out.append("━", style=_BAR_GRAD[int(i / max(bar_w - 1, 1) * 40)])
            if filled < bar_w:
                out.append("╸" if filled else "─", style="#ffffff" if filled else "grey35")
                out.append("─" * (bar_w - filled - 1), style="grey35")
            out.append(" ")
        else:
            out.append(" / ")
        out.append(d_str, style="cyan")
        return out, bar


# ── File browser ──────────────────────────────────────────────────────────

class AudioFileTree(DirectoryTree):
    """DirectoryTree that shows only directories and supported audio files."""

    class SelectionChanged(Message):
        def __init__(self, tree: "AudioFileTree", count: int) -> None:
            self.tree = tree
            self.count = count
            super().__init__()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.selected_paths: set[Path] = set()
        self.show_vgm:   bool = True
        self.show_audio: bool = True
        self.show_m3u:   bool = True

    def filter_paths(self, paths):
        allowed: set[str] = set()
        if self.show_vgm:
            allowed |= AUDIO_EXTS
        if self.show_audio:
            allowed |= STD_AUDIO_EXTS
        if self.show_m3u:
            allowed |= PLAYLIST_EXTS
        return [p for p in paths if p.is_dir() or p.suffix.lower() in allowed]

    # File-type colours shown in the browser
    _EXT_COLOR = {
        **{ext: "bright_cyan"   for ext in AUDIO_EXTS},      # game music
        **{ext: "bright_yellow" for ext in STD_AUDIO_EXTS},  # standard audio
        **{ext: "bright_magenta" for ext in PLAYLIST_EXTS},  # playlists
    }

    def render_label(self, node, base_style, style):
        label = super().render_label(node, base_style, style)
        if node.data and hasattr(node.data, "path"):
            path = node.data.path
            color = self._EXT_COLOR.get(path.suffix.lower())
            if color:
                label.stylize(color)
            if path in self.selected_paths:
                prefix = RichText("✓ ", style="bold green")
                prefix.append_text(label)
                return prefix
        return label

    def on_key(self, event) -> None:
        if event.key == "backspace":
            parent = self.path.parent
            if parent != self.path:   # stop at filesystem root
                self.path = parent
            event.stop()             # don't collapse node
        elif event.key == "space":
            node = self.cursor_node
            if node and node.data and hasattr(node.data, "path"):
                path = node.data.path
                if path.is_file() and path.suffix.lower() in AUDIO_EXTS | STD_AUDIO_EXTS:
                    if path in self.selected_paths:
                        self.selected_paths.discard(path)
                    else:
                        self.selected_paths.add(path)
                    # Immediately repaint just this node, then the whole widget
                    node.refresh()
                    self.refresh()
                    self.post_message(self.SelectionChanged(self, len(self.selected_paths)))
                    self.action_cursor_down()
            event.stop()
        elif event.key == "escape":
            if self.selected_paths:
                self.selected_paths.clear()
                self.refresh()
                self.post_message(self.SelectionChanged(self, 0))
                event.stop()


# ── Goto directory modal ──────────────────────────────────────────────────

class GotoDirectoryScreen(ModalScreen):
    DEFAULT_CSS = """
    GotoDirectoryScreen { align: center middle; }
    GotoDirectoryScreen > Vertical {
        width: 70;
        height: auto;
        padding: 2 3;
        border: double $accent;
        background: $surface;
    }
    GotoDirectoryScreen Label { margin-bottom: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss", show=False)]

    def __init__(self, current_path: str):
        super().__init__()
        self._current_path = current_path

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("디렉토리 이동 — 경로 입력 후 Enter, 취소는 Esc")
            yield Input(value=self._current_path, id="dirpath")

    def on_mount(self):
        inp = self.query_one("#dirpath", Input)
        inp.focus()
        inp.action_end()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


# ── Save playlist modal ───────────────────────────────────────────────────

class SavePlaylistScreen(ModalScreen):
    DEFAULT_CSS = """
    SavePlaylistScreen { align: center middle; }
    SavePlaylistScreen > Vertical {
        width: 60;
        height: auto;
        padding: 2 3;
        border: double $accent;
        background: $surface;
    }
    SavePlaylistScreen Label { margin-bottom: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss", show=False)]

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("재생목록을 M3U 파일로 저장\n파일명 입력 후 Enter, 취소는 Esc")
            yield Input(value="playlist.m3u", id="filename")

    def on_mount(self):
        self.query_one("#filename", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


# ── Convert modal ─────────────────────────────────────────────────────────

CONVERT_FORMATS = ["mp3", "wav", "aac", "flac", "ogg", "opus"]


class ConvertScreen(ModalScreen):
    DEFAULT_CSS = """
    ConvertScreen { align: center middle; }
    ConvertScreen > Vertical {
        width: 70;
        height: auto;
        padding: 2 3;
        border: double $accent;
        background: $surface;
    }
    ConvertScreen Label { margin-bottom: 1; margin-top: 1; }
    ConvertScreen Select { margin-bottom: 1; }
    ConvertScreen Checkbox { margin-top: 1; }
    """

    BINDINGS = [Binding("escape", "dismiss", show=False)]

    def __init__(self, count: int, default_dir: str):
        super().__init__()
        self._count = count
        self._default = default_dir

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(f"{self._count}개 파일 변환  —  Enter로 확인, Esc 취소")
            yield Label("출력 형식:")
            yield Select(
                options=[(f.upper(), f) for f in CONVERT_FORMATS],
                value="mp3",
                id="fmt",
            )
            yield Label("출력 디렉토리:")
            yield Input(value=self._default, id="outdir")
            yield Checkbox("변환 후 재생목록에 추가", value=True, id="add-playlist")

    def on_mount(self):
        inp = self.query_one("#outdir", Input)
        inp.focus()
        inp.action_end()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        fmt_widget = self.query_one("#fmt", Select)
        fmt = fmt_widget.value if fmt_widget.value != Select.BLANK else "mp3"
        add = self.query_one("#add-playlist", Checkbox).value
        self.dismiss((event.value.strip(), fmt, add))


# ── Help modal ────────────────────────────────────────────────────────────

HELP_TEXT = """\
[bold cyan]VGM TUI Player — 키보드 단축키[/bold cyan]

[bold]재생 제어[/bold]
  [yellow]Space[/yellow]      재생 / 일시정지  (탐색기에서는 파일 선택/해제)
  [yellow]N[/yellow]          다음 곡
  [yellow]P[/yellow]          이전 곡 (3초 이내: 현재 곡 처음부터)
  [yellow]R[/yellow]          반복 모드 전환 (끄기 → 전체 → 한 곡)
  [yellow]Z[/yellow]          셔플 켜기 / 끄기
  [yellow]← / →[/yellow]      5초 뒤로 / 앞으로
  [yellow][ / ][/yellow]      30초 뒤로 / 앞으로
  [yellow]마우스 클릭[/yellow] 진행 막대 클릭 지점으로 이동

[bold]재생목록[/bold]
  [yellow]↑ / ↓[/yellow]     재생목록 이동
  [yellow]Enter[/yellow]      선택한 곡 재생
  [yellow]Delete[/yellow]     선택한 곡 삭제

[bold]파일 탐색기[/bold]
  [yellow]Space[/yellow]      파일 다중 선택 / 해제  (✓ 표시)
  [yellow]Esc[/yellow]        선택 전체 해제
  [yellow]A[/yellow]          선택된 파일을 재생목록에 추가
  [yellow]C[/yellow]          선택된 파일 일괄 변환 (WAV)
  [yellow]Backspace[/yellow]  상위 폴더로 이동
  [yellow]G[/yellow]          경로 직접 입력으로 이동

[bold]기타[/bold]
  [yellow]V[/yellow]          시각화 모드 전환
  [yellow]L / F[/yellow]      재생목록 ↔ 파일 탐색기 토글
  [yellow]S[/yellow]          재생목록을 M3U 파일로 저장
  [yellow]H[/yellow]          이 도움말 표시 / 닫기
  [yellow]Q[/yellow]          종료

[dim]아무 키나 누르면 닫힙니다[/dim]
"""


class HelpScreen(ModalScreen):
    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
    }
    HelpScreen > Static {
        width: 52;
        padding: 2 3;
        border: double $accent;
        background: $surface;
    }
    """

    BINDINGS = [Binding("escape,h,q,space,enter", "dismiss", show=False)]

    def compose(self) -> ComposeResult:
        yield Static(HELP_TEXT)


_track_seq = 0  # monotonically increasing; never reuse IDs across clear/rebuild


def _new_track_id() -> str:
    global _track_seq
    _track_seq += 1
    return f"t{_track_seq}"


# ── Main app ──────────────────────────────────────────────────────────────

class PlayerApp(App):
    CSS = """
    Screen { layout: vertical; }
    TabbedContent { height: 1fr; }
    TabPane { height: 1fr; padding: 0; }
    #playlist { border: solid $primary; height: 1fr; }
    #filetree { border: solid $primary; height: 1fr; }
    #filter-bar { height: 3; padding: 0 1; background: $surface; }
    #filter-bar Checkbox { margin-right: 2; }
    #selection-status { height: 1; padding: 0 1; background: $surface; }
    ListView > ListItem.--highlight { background: $accent 30%; }
    """

    BINDINGS = [
        Binding("space",     "toggle_pause",   "Play/Pause"),
        Binding("n",         "next_track",     "Next"),
        Binding("p",         "prev_track",     "Prev"),
        Binding("r",         "cycle_repeat",   "반복"),
        Binding("z",         "toggle_shuffle", "셔플"),
        # priority: the tab bar would otherwise eat ←/→ when it has focus.
        # check_action() lets the keys through to inputs and dialogs.
        Binding("left",      "seek(-5)",       "-5초", show=False, priority=True),
        Binding("right",     "seek(5)",        "+5초", show=False, priority=True),
        Binding("left_square_bracket",  "seek(-30)", "-30초", show=False),
        Binding("right_square_bracket", "seek(30)",  "+30초", show=False),
        Binding("l",         "toggle_tab",     "목록/탐색기"),
        Binding("f",         "toggle_tab",     "목록/탐색기", show=False),
        Binding("g",         "goto_dir",       "경로이동"),
        Binding("s",         "save_playlist",  "저장"),
        Binding("a",         "add_selected",   "선택추가"),
        Binding("c",         "convert_selected", "변환"),
        Binding("delete",    "delete_track",   "삭제"),
        Binding("v",         "cycle_vis",      "시각화"),
        Binding("h",         "help",           "Help"),
        Binding("q",         "quit",           "Quit"),
    ]

    def __init__(self, playlist: list[tuple[str, Optional[str]]], binary: str,
                 loops: int = 2, fade: float = 8.0):
        super().__init__()
        self.playlist = playlist
        self.binary   = binary
        self.loops    = loops
        self.fade     = fade
        self.current  = 0
        self.engine   = AudioEngine(binary)
        self.repeat   = "off"           # "off" | "all" | "one"
        self.shuffle  = False
        # Shuffle state: indices already played in this round, and the
        # order we moved through them so "previous" can walk back.
        self._played: set[int] = set()
        self._history: list[int] = []

    # ── Layout ────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield MetadataPanel(id="meta")
        yield VisualizerPanel(id="spectrum")
        with TabbedContent(id="tabs"):
            with TabPane("재생목록", id="tab-playlist"):
                yield ListView(
                    *[ListItem(Label(title or Path(fp).name), id=_new_track_id())
                      for (fp, title) in self.playlist],
                    id="playlist",
                )
            with TabPane("파일", id="tab-files"):
                with Horizontal(id="filter-bar"):
                    yield Checkbox(RichText("VGM",   style="bright_cyan"),    value=True, id="filter-vgm")
                    yield Checkbox(RichText("Audio", style="bright_yellow"),  value=True, id="filter-audio")
                    yield Checkbox(RichText("M3U",   style="bright_magenta"), value=True, id="filter-m3u")
                yield AudioFileTree(str(Path.cwd()), id="filetree")
                yield Label("", id="selection-status")
        yield Footer()

    def on_mount(self):
        self.set_interval(1 / 30, self._tick)
        self._update_mode_label()
        if self.playlist:
            self._play_current()
        else:
            self.call_after_refresh(self.action_show_files)

    # ── UI update loop ────────────────────────────────────────────────────

    def _tick(self):
        # The timer can fire once more while the app is tearing down.
        try:
            vis = self.query_one("#spectrum", VisualizerPanel)
        except NoMatches:
            return
        vis.render_frame(self.engine)

    # ── Playback ──────────────────────────────────────────────────────────

    def _play_current(self):
        if not self.playlist:
            return
        fp, extinf_title = self.playlist[self.current]
        meta = get_metadata(fp)
        if extinf_title:
            meta["title"] = extinf_title
        self.query_one("#meta", MetadataPanel).update_meta(meta)
        self.title = meta["title"]

        lv = self.query_one("#playlist", ListView)
        lv.index = self.current

        self.engine.play(
            fp,
            loops=self.loops,
            fade=self.fade,
            on_finish=lambda: self.call_from_thread(self._on_track_finished),
        )

    def _on_track_finished(self):
        if self.repeat == "one":
            self._play_current()
        else:
            self.action_next_track()

    # ── Repeat / shuffle ──────────────────────────────────────────────────

    _REPEAT_LABELS = {"off": "반복 끔", "all": "🔁 전체 반복", "one": "🔂 한 곡 반복"}

    def _update_mode_label(self):
        parts = []
        if self.repeat != "off":
            parts.append(self._REPEAT_LABELS[self.repeat])
        if self.shuffle:
            parts.append("🔀 셔플")
        self.sub_title = " · ".join(parts)

    def _reset_shuffle(self):
        self._played = {self.current} if self.playlist else set()
        self._history = []

    def action_cycle_repeat(self):
        self.repeat = {"off": "all", "all": "one", "one": "off"}[self.repeat]
        self._update_mode_label()
        self.notify(self._REPEAT_LABELS[self.repeat])

    def action_toggle_shuffle(self):
        self.shuffle = not self.shuffle
        self._reset_shuffle()
        self._update_mode_label()
        self.notify("🔀 셔플 켬" if self.shuffle else "셔플 끔")

    def _next_index(self) -> Optional[int]:
        n = len(self.playlist)
        if n == 0:
            return None
        if self.shuffle:
            self._played.add(self.current)
            remaining = [i for i in range(n) if i not in self._played]
            if not remaining:
                if self.repeat == "off":
                    return None
                # start a new round; avoid repeating the track just played
                self._played = {self.current}
                remaining = [i for i in range(n) if i != self.current] or [self.current]
            return random.choice(remaining)
        if self.current < n - 1:
            return self.current + 1
        return 0 if self.repeat != "off" else None

    def _track_removed(self, idx: int):
        """Shift shuffle bookkeeping after playlist[idx] was deleted."""
        shift = lambda i: i - 1 if i > idx else i
        self._played = {shift(i) for i in self._played if i != idx}
        self._history = [shift(i) for i in self._history if i != idx]

    # ── Actions ───────────────────────────────────────────────────────────

    def action_cycle_vis(self):
        self.query_one("#spectrum", VisualizerPanel).cycle_mode()

    def action_help(self):
        self.push_screen(HelpScreen())

    def action_goto_dir(self):
        tree = self.query_one("#filetree", AudioFileTree)
        current = str(tree.path)

        def _on_goto(path_str: str | None) -> None:
            if not path_str:
                return
            p = Path(path_str)
            if p.is_dir():
                tree.path = p
                self.action_show_files()
            else:
                self.notify(f"디렉토리를 찾을 수 없습니다: {path_str}", severity="error")

        self.push_screen(GotoDirectoryScreen(current), _on_goto)

    def action_save_playlist(self):
        if not self.playlist:
            self.notify("재생목록이 비어 있습니다", severity="warning")
            return

        def _on_save(filename: str | None) -> None:
            if not filename:
                return
            path = Path(filename)
            if not path.suffix:
                path = path.with_suffix(".m3u")
            try:
                write_m3u(str(path), self.playlist)
                self.notify(f"저장됨: {path}")
            except Exception as e:
                self.notify(f"저장 실패: {e}", severity="error")

        self.push_screen(SavePlaylistScreen(), _on_save)

    def action_toggle_tab(self):
        tabs = self.query_one("#tabs", TabbedContent)
        if tabs.active == "tab-playlist":
            tabs.active = "tab-files"
            self.call_after_refresh(lambda: self.query_one("#filetree", AudioFileTree).focus())
        else:
            tabs.active = "tab-playlist"
            self.call_after_refresh(lambda: self.query_one("#playlist", ListView).focus())

    def action_show_files(self):
        tabs = self.query_one("#tabs", TabbedContent)
        tabs.active = "tab-files"
        self.call_after_refresh(lambda: self.query_one("#filetree", AudioFileTree).focus())

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        path = event.path
        ext = path.suffix.lower()
        lv = self.query_one("#playlist", ListView)

        if ext in PLAYLIST_EXTS:
            # Replace playlist with tracks from the M3U
            tracks = parse_m3u(str(path))
            if not tracks:
                self.notify("재생목록이 비어 있거나 읽을 수 없습니다", severity="warning")
                return
            self.engine.stop()
            self.playlist = list(tracks)
            self.current = 0
            self._reset_shuffle()
            self._rebuild_list(lv)
        elif ext in AUDIO_EXTS | STD_AUDIO_EXTS:
            self.current = len(self.playlist)
            self.playlist.append((str(path), None))
            lv.append(ListItem(Label(path.stem), id=_new_track_id()))
        else:
            return

        self._play_current()
        tabs = self.query_one("#tabs", TabbedContent)
        tabs.active = "tab-playlist"
        self.call_after_refresh(lambda: self.query_one("#playlist", ListView).focus())

    def action_toggle_pause(self):
        self.engine.toggle_pause()

    def check_action(self, action: str, parameters) -> bool | None:
        if action == "seek" and (len(self.screen_stack) > 1
                                 or isinstance(self.focused, Input)):
            return False
        return True

    def action_seek(self, delta: float):
        self.engine.seek_relative(delta)

    def on_visualizer_panel_seek_requested(self, event: "VisualizerPanel.SeekRequested"):
        if self.engine.duration > 0:
            self.engine.seek(event.fraction * self.engine.duration)

    def action_next_track(self):
        nxt = self._next_index()
        if nxt is None:
            self.engine.stop()
            return
        if self.shuffle:
            self._history.append(self.current)
        self.current = nxt
        self._play_current()

    def action_prev_track(self):
        # restart current if played > 3s, else go back
        if self.engine.elapsed > 3.0:
            self._play_current()
        elif self.shuffle:
            if self._history:
                self._played.discard(self.current)
                self.current = self._history.pop()
                self._play_current()
            else:
                self._play_current()
        elif self.current > 0:
            self.current -= 1
            self._play_current()
        elif self.repeat != "off" and self.playlist:
            self.current = len(self.playlist) - 1
            self._play_current()

    def _rebuild_list(self, lv: "ListView") -> None:
        """Clear and repopulate ListView using fresh unique IDs."""
        lv.clear()
        for fp, title in self.playlist:
            lv.append(ListItem(Label(title or Path(fp).stem), id=_new_track_id()))

    def action_delete_track(self):
        if not self.playlist:
            return
        lv = self.query_one("#playlist", ListView)
        del_idx = lv.index if lv.index is not None else self.current

        was_playing_deleted = (del_idx == self.current and self.engine.is_playing)
        self.playlist.pop(del_idx)
        self._track_removed(del_idx)

        self._rebuild_list(lv)

        if not self.playlist:
            self.engine.stop()
            self.current = 0
            return

        if del_idx < self.current:
            self.current -= 1
        elif del_idx == self.current:
            self.current = min(self.current, len(self.playlist) - 1)

        lv.index = self.current

        if was_playing_deleted:
            self._play_current()

    def on_audio_file_tree_selection_changed(self, event: AudioFileTree.SelectionChanged):
        label = self.query_one("#selection-status", Label)
        count = event.count
        if count > 0:
            label.update(
                f"[bold green]{count}개 선택됨[/bold green]"
                "  —  [yellow]A[/yellow]: 재생목록 추가  [yellow]C[/yellow]: WAV 변환"
                "  [yellow]Esc[/yellow]: 선택 해제"
            )
        else:
            label.update("")

    def _add_files_to_playlist(self, paths: list[Path]) -> None:
        lv = self.query_one("#playlist", ListView)
        for path in paths:
            self.playlist.append((str(path), None))
            lv.append(ListItem(Label(path.stem), id=_new_track_id()))
        tabs = self.query_one("#tabs", TabbedContent)
        tabs.active = "tab-playlist"
        self.call_after_refresh(lambda: self.query_one("#playlist", ListView).focus())

    def action_add_selected(self):
        tree = self.query_one("#filetree", AudioFileTree)
        selected = sorted(tree.selected_paths)
        if not selected:
            self.notify("선택된 파일이 없습니다", severity="warning")
            return
        count = len(selected)
        tree.selected_paths.clear()
        tree.refresh()
        self.query_one("#selection-status", Label).update("")
        self._add_files_to_playlist(selected)
        self.notify(f"{count}개 파일을 재생목록에 추가했습니다")

    def action_convert_selected(self):
        tree = self.query_one("#filetree", AudioFileTree)
        selected = sorted(tree.selected_paths)
        if not selected:
            self.notify("선택된 파일이 없습니다", severity="warning")
            return
        default_out = str(Path.cwd() / "output")

        def _on_convert(result: tuple[str, str, bool] | None) -> None:
            if not result:
                return
            out_dir, fmt, add_to_playlist = result
            if not out_dir:
                return
            out_path = Path(out_dir)
            try:
                out_path.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                self.notify(f"출력 디렉토리 생성 실패: {e}", severity="error")
                return

            binary = self.binary
            loops = self.loops
            fade = self.fade
            convertible = [fp for fp in selected if fp.suffix.lower() in AUDIO_EXTS]
            skipped = len(selected) - len(convertible)
            if skipped:
                self.notify(
                    f"{skipped}개 파일은 지원하지 않는 형식으로 건너뜁니다",
                    severity="warning",
                )
            if not convertible:
                return
            total = len(convertible)

            def _run():
                failed = 0
                converted: list[Path] = []
                for i, fp in enumerate(convertible, 1):
                    dest = out_path / (fp.stem + f".{fmt}")
                    self.call_from_thread(
                        self.notify, f"변환 중 ({i}/{total}): {fp.name}"
                    )
                    cmd = [binary, f"--loops={loops}", f"--fade={fade}",
                           "--format", fmt, str(fp), str(dest)]
                    proc = subprocess.run(cmd, capture_output=True)
                    if proc.returncode != 0:
                        failed += 1
                        self.call_from_thread(
                            self.notify, f"변환 실패: {fp.name}", severity="error"
                        )
                    else:
                        converted.append(dest)
                msg = f"변환 완료 ({fmt.upper()}): {total - failed}/{total}개 → {out_path}"
                self.call_from_thread(self.notify, msg)
                tree.selected_paths.clear()
                self.call_from_thread(tree.refresh)
                self.call_from_thread(
                    lambda: self.query_one("#selection-status", Label).update("")
                )
                if add_to_playlist and converted:
                    self.call_from_thread(self._add_files_to_playlist, converted)

            threading.Thread(target=_run, daemon=True).start()

        self.push_screen(ConvertScreen(len(selected), default_out), _on_convert)

    async def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        id_map = {
            "filter-vgm":   "show_vgm",
            "filter-audio": "show_audio",
            "filter-m3u":   "show_m3u",
        }
        attr = id_map.get(event.checkbox.id)
        if attr is None:
            return
        tree = self.query_one("#filetree", AudioFileTree)
        setattr(tree, attr, event.value)
        await tree.reload()

    def on_list_view_selected(self, event: ListView.Selected):
        if event.list_view.index is not None:
            if self.shuffle and event.list_view.index != self.current:
                self._history.append(self.current)
                self._played.add(self.current)
            self.current = event.list_view.index
            self._play_current()

    def on_unmount(self):
        self.engine.stop()


# ── Entry point ───────────────────────────────────────────────────────────

def main():
    import argparse

    parser = argparse.ArgumentParser(description="VGM TUI Player")
    parser.add_argument("input", nargs="*",
                        help="VGM/SPC/NSF files or .m3u playlist (optional; omit to open file browser)")
    parser.add_argument("--bin", default="vgm2wav2",
                        help="path to vgm2wav2 binary (default: vgm2wav2)")
    parser.add_argument("--loops", type=int, default=2)
    parser.add_argument("--fade",  type=float, default=8.0)
    args = parser.parse_args()

    playlist: list[tuple[str, Optional[str]]] = []
    for inp in args.input:
        p = Path(inp)
        if p.suffix.lower() == ".m3u":
            playlist.extend(parse_m3u(str(p)))
        else:
            playlist.append((str(p), None))

    # resolve binary path
    binary = args.bin
    if binary == "vgm2wav2":
        exe = "vgm2wav2.exe" if IS_WINDOWS else "vgm2wav2"
        if getattr(sys, "frozen", False):
            # PyInstaller bundle: binaries are in sys._MEIPASS (_internal/)
            local = Path(sys._MEIPASS) / exe
        else:
            local = Path(__file__).parent / "build" / exe
        if local.exists():
            binary = str(local)

    PlayerApp(playlist, binary, loops=args.loops, fade=args.fade).run()


if __name__ == "__main__":
    main()
