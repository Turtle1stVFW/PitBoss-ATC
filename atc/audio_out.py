"""
Local sound playback through the winmm waveOut API.

The crew chief talks on the jet's intercom, so his voice must come out of the
pilot's own headset and never reach SRS. This module plays clips on a Windows
output device the pilot picks, the same way mic_capture.py records: straight
through winmm with ctypes, no PortAudio and no extra package.

Clips are decoded once to 44.1 kHz mono 16-bit PCM and cached. WAV goes through
the standard library; OGG and MP3 go through PyAV, which already ships with
faster-whisper.

A single worker thread owns the device. `play()` queues clips and pauses in
order, `stop()` cuts the current clip and drops the rest, and the device is
closed again after a short idle so an unplugged headset does not leave a stale
handle behind.
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time
import wave
import winreg
from ctypes import wintypes
from pathlib import Path
from typing import Callable

try:
    import numpy as np
except ImportError:  # sound is optional — the rest of the app still runs
    np = None

SAMPLE_RATE = 44100
CHANNELS = 1
BITS_PER_SAMPLE = 16

# Some USB and Bluetooth headsets swallow the first few milliseconds after the
# device opens; a little silence up front keeps the first word whole.
LEAD_IN_S = 0.08
# Close the device when nothing has played for this long.
IDLE_CLOSE_S = 20.0
POLL_S = 0.01
MAX_GAIN = 2.0

WAVE_MAPPER = 0xFFFFFFFF
WAVE_FORMAT_PCM = 1
CALLBACK_NULL = 0x00000000
WHDR_DONE = 0x00000001
MMSYSERR_NOERROR = 0

DEFAULT_DEVICE_NAME = "(Windows default)"

_MMDEVICE_RENDER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
_PROP_DEVICE_DESC = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_PROP_FRIENDLY_NAME = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
_DEVICE_STATE_ACTIVE = 1

# waveOut truncates product names to 31 characters plus a terminator.
_WAVEOUT_NAME_LIMIT = 31


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class WAVEOUTCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", wintypes.WORD),
        ("wPid", wintypes.WORD),
        ("vDriverVersion", wintypes.UINT),
        ("szPname", wintypes.WCHAR * 32),
        ("dwFormats", wintypes.DWORD),
        ("wChannels", wintypes.WORD),
        ("wReserved1", wintypes.WORD),
        ("dwSupport", wintypes.DWORD),
    ]


def _load_winmm():
    try:
        lib = ctypes.WinDLL("winmm")
    except (AttributeError, OSError):
        return None
    uint = wintypes.UINT
    handle = wintypes.HANDLE
    lib.waveOutGetNumDevs.argtypes = []
    lib.waveOutGetNumDevs.restype = uint
    lib.waveOutGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(WAVEOUTCAPSW), uint]
    lib.waveOutGetDevCapsW.restype = uint
    lib.waveOutOpen.argtypes = [
        ctypes.POINTER(handle),
        uint,
        ctypes.POINTER(WAVEFORMATEX),
        ctypes.c_size_t,
        ctypes.c_size_t,
        wintypes.DWORD,
    ]
    lib.waveOutOpen.restype = uint
    for name in ("waveOutPrepareHeader", "waveOutUnprepareHeader", "waveOutWrite"):
        fn = getattr(lib, name)
        fn.argtypes = [handle, ctypes.POINTER(WAVEHDR), uint]
        fn.restype = uint
    for name in ("waveOutReset", "waveOutClose"):
        fn = getattr(lib, name)
        fn.argtypes = [handle]
        fn.restype = uint
    lib.waveOutGetErrorTextW.argtypes = [uint, wintypes.LPWSTR, uint]
    lib.waveOutGetErrorTextW.restype = uint
    return lib


_winmm = _load_winmm()


def supported() -> bool:
    return _winmm is not None and np is not None


def _error_text(code: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    try:
        if _winmm.waveOutGetErrorTextW(code, buf, len(buf)) == MMSYSERR_NOERROR:
            return buf.value
    except Exception:  # noqa: BLE001
        pass
    return f"waveOut error {code}"


# ---------------------------------------------------------------------------
# Devices
# ---------------------------------------------------------------------------


def _render_endpoint_names() -> list[str]:
    """Full names of the active playback endpoints, e.g. 'Speakers (Realtek Audio)'."""
    names: list[str] = []
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _MMDEVICE_RENDER)
    except OSError:
        return names
    with root:
        index = 0
        while True:
            try:
                guid = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, guid) as endpoint:
                    state = int(winreg.QueryValueEx(endpoint, "DeviceState")[0])
                if state != _DEVICE_STATE_ACTIVE:
                    continue
                with winreg.OpenKey(root, guid + r"\Properties") as props:

                    def read(name: str) -> str:
                        try:
                            return str(winreg.QueryValueEx(props, name)[0]).strip()
                        except OSError:
                            return ""

                    pin = read(_PROP_DEVICE_DESC)
                    device = read(_PROP_FRIENDLY_NAME)
            except (OSError, ValueError):
                continue
            if pin and device and pin != device:
                names.append(f"{pin} ({device})")
            elif pin or device:
                names.append(pin or device)
    return names


def _full_name(short: str, endpoints: list[str]) -> str:
    """Undo waveOut's 31-character truncation when exactly one endpoint fits."""
    if len(short) < _WAVEOUT_NAME_LIMIT:
        return short
    hits = [n for n in endpoints if n.casefold().startswith(short.casefold())]
    return hits[0] if len(hits) == 1 else short


def list_output_devices() -> list[dict[str, object]]:
    """Playback devices as {index, name}. Index -1 is the Windows default."""
    if _winmm is None:
        return []
    devices: list[dict[str, object]] = [{"index": -1, "name": DEFAULT_DEVICE_NAME}]
    endpoints = _render_endpoint_names()
    for i in range(int(_winmm.waveOutGetNumDevs())):
        caps = WAVEOUTCAPSW()
        if _winmm.waveOutGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) != MMSYSERR_NOERROR:
            continue
        short = caps.szPname.strip()
        devices.append({"index": i, "name": _full_name(short, endpoints), "short": short})
    return devices


def resolve_device(name: str = "", index: int = -1) -> tuple[int, str, bool]:
    """
    Find the saved output device.

    Windows renumbers waveOut devices whenever one is plugged in or removed, so
    the saved name is trusted over the saved index. Returns
    (index, name, found); when the saved device is gone the Windows default is
    returned with found False so the caller can say so.
    """
    wanted = str(name or "").strip()
    try:
        idx = int(index)
    except (TypeError, ValueError):
        idx = -1
    if (not wanted or wanted == DEFAULT_DEVICE_NAME) and idx < 0:
        return -1, DEFAULT_DEVICE_NAME, True
    devices = [d for d in list_output_devices() if int(d["index"]) >= 0]  # type: ignore[arg-type]
    if wanted and wanted != DEFAULT_DEVICE_NAME:
        key = wanted.casefold()
        for device in devices:
            full = str(device["name"]).casefold()
            short = str(device.get("short") or "").casefold()
            if key == full or key == short or (short and key.startswith(short)):
                return int(device["index"]), str(device["name"]), True  # type: ignore[arg-type]
        return -1, DEFAULT_DEVICE_NAME, False
    for device in devices:
        if int(device["index"]) == idx:  # type: ignore[arg-type]
            return idx, str(device["name"]), True
    return -1, DEFAULT_DEVICE_NAME, False


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------

_cache: dict[str, "np.ndarray"] = {}
_cache_lock = threading.Lock()


def _resample(samples: "np.ndarray", rate: int) -> "np.ndarray":
    if rate == SAMPLE_RATE or samples.size == 0:
        return samples
    count = max(1, int(round(samples.size * SAMPLE_RATE / float(rate))))
    x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=count, endpoint=False)
    return np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.float32)


def _decode_wav(path: Path) -> "np.ndarray":
    with wave.open(str(path), "rb") as reader:
        channels = reader.getnchannels()
        width = reader.getsampwidth()
        rate = reader.getframerate()
        raw = reader.readframes(reader.getnframes())
    if width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    elif width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    elif width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 65536.0
    else:
        raise ValueError(f"unsupported WAV sample width {width}")
    if channels > 1:
        data = data[: data.size - data.size % channels].reshape(-1, channels).mean(axis=1)
    data = _resample(data, rate)
    return np.clip(data, -32768, 32767).astype(np.int16)


def _decode_av(path: Path) -> "np.ndarray":
    try:
        import av  # ships with faster-whisper
    except ImportError as exc:
        raise RuntimeError(
            "Playing .ogg and .mp3 needs the voice control packages (run Setup-Pilot)."
        ) from exc
    chunks: list["np.ndarray"] = []
    with av.open(str(path)) as container:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.int16)
    return np.concatenate(chunks).astype(np.int16)


def decode(path: str | Path) -> "np.ndarray":
    """Clip as 44.1 kHz mono int16. Decoded once, then served from memory."""
    if np is None:
        raise RuntimeError("numpy is not installed")
    target = Path(path)
    key = str(target.resolve()).casefold()
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit
    if target.suffix.lower() == ".wav":
        pcm = _decode_wav(target)
    else:
        pcm = _decode_av(target)
    pcm.setflags(write=False)
    with _cache_lock:
        _cache[key] = pcm
    return pcm


def duration(path: str | Path) -> float:
    """Clip length in seconds (0.0 when it cannot be decoded)."""
    try:
        return decode(path).size / float(SAMPLE_RATE)
    except Exception:  # noqa: BLE001
        return 0.0


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def tone(seconds: float = 0.25, hz: float = 880.0, level: float = 0.25) -> "np.ndarray":
    """Short beep as PCM, for a device test when no clip is available."""
    count = int(SAMPLE_RATE * max(0.02, seconds))
    t = np.arange(count, dtype=np.float32) / SAMPLE_RATE
    wave_ = np.sin(2.0 * np.pi * hz * t)
    fade = min(count // 2, int(SAMPLE_RATE * 0.01))
    if fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        wave_[:fade] *= ramp
        wave_[-fade:] *= ramp[::-1]
    return (wave_ * level * 32767.0).astype(np.int16)


# A voice heard from outside the jet, through the helmet, rather than in the
# headset: the highs are gone, it is quieter, and it slaps back off the ramp.
OUTSIDE_CUTOFF_HZ = 1400.0
OUTSIDE_RUMBLE_HZ = 180.0
OUTSIDE_LEVEL = 0.5
OUTSIDE_ECHOES = ((0.055, 0.28), (0.12, 0.14))  # (seconds later, how loud)


def outside_voice(pcm: "np.ndarray") -> "np.ndarray":
    """PCM reshaped to sound like someone shouting up at the cockpit from the ramp."""
    if pcm.size == 0:
        return pcm
    samples = pcm.astype(np.float32)
    size = 1 << (int(samples.size) - 1).bit_length()
    spectrum = np.fft.rfft(samples, size)
    freqs = np.fft.rfftfreq(size, 1.0 / SAMPLE_RATE)
    muffle = 1.0 / np.sqrt(1.0 + (freqs / OUTSIDE_CUTOFF_HZ) ** 4)
    thin = freqs / np.sqrt(freqs**2 + OUTSIDE_RUMBLE_HZ**2)
    dry = np.fft.irfft(spectrum * muffle * thin, size)[: samples.size]
    tail = int(SAMPLE_RATE * max(delay for delay, _ in OUTSIDE_ECHOES))
    out = np.zeros(samples.size + tail, dtype=np.float32)
    out[: samples.size] = dry
    for delay, amount in OUTSIDE_ECHOES:
        offset = int(SAMPLE_RATE * delay)
        out[offset : offset + samples.size] += dry * amount
    return np.clip(out * OUTSIDE_LEVEL, -32768, 32767).astype(np.int16)


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------


class AudioPlayer:
    """
    Queue of clips played one after another on one output device.

    `volume` is the pilot's setting (0.0–1.0, up to MAX_GAIN as a boost) and
    `gain` is a live multiplier the caller may change at any time — the crew
    chief ties it to the jet's INTERCOM knob. Both are applied when a clip
    starts.
    """

    def __init__(self, device_index: int = -1, volume: float = 1.0) -> None:
        self.device_index = int(device_index)
        self.volume = float(volume)
        self.gain = 1.0
        self.last_error = ""
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._closing = threading.Event()
        self._flush = threading.Event()
        self._reopen = threading.Event()
        self._lock = threading.Lock()
        self._active = 0  # queued + playing items
        self._handle = wintypes.HANDLE()
        self._opened_device: int | None = None
        self._fresh = False  # device just opened: next clip gets a lead-in

    # -- public API ---------------------------------------------------------

    @property
    def busy(self) -> bool:
        """True while something is playing or waiting to play."""
        with self._lock:
            return self._active > 0

    def set_device(self, device_index: int) -> None:
        index = int(device_index)
        if index != self.device_index:
            self.device_index = index
            self._reopen.set()

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(MAX_GAIN, float(volume)))

    def play(
        self,
        clip: "str | Path | np.ndarray",
        *,
        on_start: Callable[[], None] | None = None,
        on_done: Callable[[], None] | None = None,
        outside: bool = False,
    ) -> bool:
        """
        Queue a clip (a sound file or ready PCM). False if it cannot play.

        `outside` plays it as a voice from outside the jet instead of in the
        headset: muffled and distant (outside_voice), and not touched by
        `gain`, since the INTERCOM knob has nothing to do with it.
        """
        if not supported():
            self.last_error = "Sound output is not available on this PC."
            return False
        try:
            pcm = clip if isinstance(clip, np.ndarray) else decode(clip)
            if outside:
                pcm = outside_voice(pcm)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"Cannot read {Path(str(clip)).name}: {exc}"
            return False
        self._put(("clip", pcm, on_start, on_done, not outside))
        return True

    def pause(self, seconds: float) -> None:
        """Queue a gap between clips."""
        if seconds > 0:
            self._put(("pause", float(seconds), None, None, True))

    def stop(self) -> None:
        """Cut the current clip and drop everything queued."""
        self._drain()
        self._flush.set()

    def close(self) -> None:
        """Stop, release the device and end the worker thread."""
        self._drain()
        self._closing.set()
        self._flush.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None

    # -- queue --------------------------------------------------------------

    def _put(self, item: tuple) -> None:
        with self._lock:
            self._active += 1
        self._queue.put(item)
        self._ensure_thread()

    def _drain(self) -> None:
        dropped = 0
        while True:
            try:
                self._queue.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        if dropped:
            with self._lock:
                self._active = max(0, self._active - dropped)

    def _ensure_thread(self) -> None:
        thread = self._thread
        if thread and thread.is_alive():
            return
        self._closing.clear()
        self._thread = threading.Thread(target=self._run, name="atc-audio-out", daemon=True)
        self._thread.start()

    # -- worker -------------------------------------------------------------

    def _run(self) -> None:
        idle_since = time.monotonic()
        try:
            while not self._closing.is_set():
                try:
                    kind, payload, on_start, on_done, use_gain = self._queue.get(timeout=0.25)
                except queue.Empty:
                    self._flush.clear()
                    if self._handle and time.monotonic() - idle_since > IDLE_CLOSE_S:
                        self._close_device()
                    continue
                # A stop() that arrived while idle must not swallow this item.
                self._flush.clear()
                try:
                    if kind == "pause":
                        self._wait(float(payload))
                    else:
                        self._play_pcm(payload, on_start, use_gain=use_gain)
                        if on_done and not self._flush.is_set():
                            self._safe(on_done)
                finally:
                    with self._lock:
                        self._active = max(0, self._active - 1)
                    idle_since = time.monotonic()
        finally:
            self._close_device()

    @staticmethod
    def _safe(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:  # noqa: BLE001
            pass

    def _wait(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._flush.is_set() or self._closing.is_set():
                return
            time.sleep(POLL_S)

    def _open_device(self) -> bool:
        if self._reopen.is_set() or (
            self._handle and self._opened_device != self.device_index
        ):
            self._reopen.clear()
            self._close_device()
        if self._handle:
            return True
        fmt = WAVEFORMATEX(
            wFormatTag=WAVE_FORMAT_PCM,
            nChannels=CHANNELS,
            nSamplesPerSec=SAMPLE_RATE,
            nAvgBytesPerSec=SAMPLE_RATE * CHANNELS * BITS_PER_SAMPLE // 8,
            nBlockAlign=CHANNELS * BITS_PER_SAMPLE // 8,
            wBitsPerSample=BITS_PER_SAMPLE,
            cbSize=0,
        )
        wanted = self.device_index
        device = WAVE_MAPPER if wanted < 0 else wanted
        handle = wintypes.HANDLE()
        rc = _winmm.waveOutOpen(ctypes.byref(handle), device, ctypes.byref(fmt), 0, 0, CALLBACK_NULL)
        if rc != MMSYSERR_NOERROR and wanted >= 0:
            # The chosen device went away (headset unplugged). Say so, and fall
            # back to the Windows default rather than going silent.
            self.last_error = f"{_error_text(rc)} — using the Windows default device."
            handle = wintypes.HANDLE()
            rc = _winmm.waveOutOpen(
                ctypes.byref(handle), WAVE_MAPPER, ctypes.byref(fmt), 0, 0, CALLBACK_NULL
            )
        elif rc == MMSYSERR_NOERROR:
            self.last_error = ""
        if rc != MMSYSERR_NOERROR:
            self.last_error = _error_text(rc)
            return False
        self._handle = handle
        self._opened_device = wanted
        self._fresh = True
        return True

    def _close_device(self) -> None:
        if not self._handle:
            return
        try:
            _winmm.waveOutReset(self._handle)
            _winmm.waveOutClose(self._handle)
        except Exception:  # noqa: BLE001
            pass
        self._handle = wintypes.HANDLE()
        self._opened_device = None

    def _play_pcm(
        self,
        pcm: "np.ndarray",
        on_start: Callable[[], None] | None,
        *,
        use_gain: bool = True,
    ) -> None:
        if pcm.size == 0 or not self._open_device():
            return
        level = max(0.0, min(MAX_GAIN, self.volume))
        if use_gain:
            level *= max(0.0, min(1.0, self.gain))
        if level <= 0.0:
            # Intercom turned all the way down: keep the timing, make no sound.
            if on_start:
                self._safe(on_start)
            self._wait(pcm.size / float(SAMPLE_RATE))
            return
        if abs(level - 1.0) < 1e-3:
            scaled = pcm
        else:
            scaled = np.clip(pcm.astype(np.float32) * level, -32768, 32767).astype(np.int16)
        if self._fresh:
            self._fresh = False
            lead = np.zeros(int(SAMPLE_RATE * LEAD_IN_S), dtype=np.int16)
            scaled = np.concatenate([lead, scaled])
        raw = scaled.tobytes()
        buf = ctypes.create_string_buffer(raw, len(raw))
        hdr = WAVEHDR()
        hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
        hdr.dwBufferLength = len(raw)
        size = ctypes.sizeof(hdr)
        rc = _winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr), size)
        if rc != MMSYSERR_NOERROR:
            self.last_error = _error_text(rc)
            self._close_device()
            return
        rc = _winmm.waveOutWrite(self._handle, ctypes.byref(hdr), size)
        if rc != MMSYSERR_NOERROR:
            self.last_error = _error_text(rc)
            _winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), size)
            self._close_device()
            return
        if on_start:
            self._safe(on_start)
        # Poll the done flag rather than taking a driver-thread callback. The
        # deadline covers a device that vanishes mid-clip and never reports.
        deadline = time.monotonic() + len(raw) / (SAMPLE_RATE * 2.0) + 3.0
        while not (hdr.dwFlags & WHDR_DONE):
            if self._flush.is_set() or self._closing.is_set() or self._reopen.is_set():
                _winmm.waveOutReset(self._handle)
                break
            if time.monotonic() > deadline:
                self.last_error = "The sound device stopped responding."
                _winmm.waveOutReset(self._handle)
                break
            time.sleep(POLL_S)
        _winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), size)
