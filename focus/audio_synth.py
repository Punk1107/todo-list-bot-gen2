"""
focus/audio_synth.py — Pure Python In-Memory Harmonic Chime & Ambient Soundscape DSP Synthesizer.

100% Pure Python stdlib (math, struct, array, random, collections, threading, wave)
with ZERO external dependencies, ZERO MP3/WAV files, and ZERO FFmpeg processes:
  - Synthesizes gentle harmonic bell chimes in memory (ChimeAudioSource)
  - Feature 23: Streams continuous 48kHz 16-bit Stereo PCM via a Ring-Buffer
    (AmbientSoundscapeSource) across 5 mathematical soundscape modes:
      * brown          — Stereo Brownian (Red) Noise (leaky random-walk integrator)
      * pink           — Stereo Pink Noise (16-octave Voss–McCartney algorithm)
      * binaural_gamma — 40Hz Gamma Focus Binaural Beats (L=200Hz, R=240Hz + pink floor)
      * binaural_alpha — 10Hz Alpha Relax Binaural Beats (L=200Hz, R=210Hz + brown floor)
      * rain           — Stochastic Raindrops (1-pole LP noise + Poisson damped sine droplets)
"""
from __future__ import annotations

import asyncio
from array import array
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
import io
import math
import random
import struct
import sys
import threading
from typing import Sequence
import wave

import discord

SAMPLE_RATE = 48000     # Discord native audio sample rate
CHANNELS = 2            # Stereo (left, right)
SAMPLE_WIDTH = 2        # 16-bit signed integer (2 bytes per sample)
FRAME_DURATION_MS = 20  # Discord standard frame duration
SAMPLES_PER_FRAME = int(SAMPLE_RATE * (FRAME_DURATION_MS / 1000.0))  # 960 samples
FRAME_SIZE = SAMPLES_PER_FRAME * CHANNELS * SAMPLE_WIDTH             # 3840 bytes per 20ms frame

# Harmonic triad frequencies for meditation/focus bells
WORK_START_FREQS = (523.25, 659.25, 783.99)   # C5, E5, G5 (Ascending C-Major Triad — Focus Start)
BREAK_START_FREQS = (783.99, 659.25, 523.25)  # G5, E5, C5 (Descending Relaxing Triad — Break Start)

AMBIENT_MODES: dict[str, dict[str, str]] = {
    "brown": {
        "emoji": "🌊",
        "label": "Brownian Noise",
        "desc": "Deep warm low-frequency masking noise",
    },
    "pink": {
        "emoji": "🌸",
        "label": "Pink Noise (Voss-McCartney)",
        "desc": "Balanced 1/f noise spectrum for speech masking",
    },
    "binaural_gamma": {
        "emoji": "🧠",
        "label": "40Hz Gamma Focus",
        "desc": "Binaural 200Hz L / 240Hz R for peak focus",
    },
    "binaural_alpha": {
        "emoji": "😌",
        "label": "10Hz Alpha Relax",
        "desc": "Binaural 200Hz L / 210Hz R for calm flow",
    },
    "rain": {
        "emoji": "🌧️",
        "label": "Stochastic Raindrops",
        "desc": "Filtered rainfall bed with randomized droplets",
    },
}

VALID_AMBIENT_MODES = frozenset(AMBIENT_MODES.keys())


# ── Harmonic Bell Chimes (Gen 5.0 preserved 100%) ─────────────────────────────

@lru_cache(maxsize=8)
def _synthesize_chime_pcm_cached(
    duration: float,
    sample_rate: int,
    freqs_tuple: tuple[float, ...],
    volume: float,
    decay_rate: float,
) -> bytes:
    num_samples = int(duration * sample_rate)
    frames = bytearray()
    max_amp = 32767.0 * max(0.0, min(1.0, volume))
    freq_count = max(1, len(freqs_tuple))

    for i in range(num_samples):
        t = float(i) / sample_rate
        envelope = math.exp(-decay_rate * t)
        val = sum(math.sin(2.0 * math.pi * f * t) for f in freqs_tuple) / freq_count
        sample_val = int(max(-32768, min(32767, int(val * envelope * max_amp))))
        frames.extend(struct.pack("<hh", sample_val, sample_val))

    return bytes(frames)


def synthesize_chime_pcm(
    duration: float = 1.6,
    sample_rate: int = SAMPLE_RATE,
    freqs: Sequence[float] = WORK_START_FREQS,
    volume: float = 0.7,
    decay_rate: float = 2.8,
) -> bytes:
    """
    Synthesize gentle harmonic bell chime into raw 16-bit signed stereo PCM bytes.
    Cached via LRU so static work/break chimes are computed once per process.
    """
    return _synthesize_chime_pcm_cached(
        float(duration),
        int(sample_rate),
        tuple(float(f) for f in freqs),
        float(volume),
        float(decay_rate),
    )


def synthesize_chime_wav(
    duration: float = 1.6,
    sample_rate: int = SAMPLE_RATE,
    freqs: Sequence[float] = WORK_START_FREQS,
    volume: float = 0.7,
    decay_rate: float = 2.8,
) -> io.BytesIO:
    """Synthesize chime into a complete, valid WAV audio buffer in memory."""
    pcm_data = synthesize_chime_pcm(duration, sample_rate, freqs, volume, decay_rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(CHANNELS)
        wav_file.setsampwidth(SAMPLE_WIDTH)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_data)
    buf.seek(0)
    return buf


class ChimeAudioSource(discord.AudioSource):
    """
    Pure Python Discord AudioSource that streams in-memory 16-bit 48kHz stereo PCM
    directly to Discord VoiceClient in 20ms (3840 byte) frames.
    Requires ZERO external processes (no FFmpeg needed).
    """

    def __init__(self, pcm_bytes: bytes) -> None:
        super().__init__()
        self.stream = io.BytesIO(pcm_bytes)

    def read(self) -> bytes:
        """Return exactly 20ms of audio (3840 bytes), or empty bytes when finished."""
        data = self.stream.read(FRAME_SIZE)
        if len(data) < FRAME_SIZE:
            if len(data) > 0:
                data += b"\x00" * (FRAME_SIZE - len(data))
                return data
            return b""
        return data

    def is_opus(self) -> bool:
        return False


# ── Feature 23: Pure-Math Continuous Ambient Soundscape DSP Engine ────────────

@dataclass
class _Raindrop:
    phase: float
    omega: float
    amp: float
    decay: float
    pan_l: float
    pan_r: float


class _SoundscapeDSP:
    """
    Stateful real-time 48kHz Stereo DSP frame generator (960 stereo frames = 3840 bytes).
    Uses Python array('h') + little-endian byte output for fast, allocation-light synthesis.
    """

    def __init__(self, *, seed: int | None = None) -> None:
        self._rng = random.Random(seed)
        # Brownian leaky integrators (L/R)
        self._brown_l = 0.0
        self._brown_r = 0.0
        # Voss-McCartney 16-octave pink noise state (L/R)
        self._pink_octaves = 16
        self._pink_rows_l = [0.0] * self._pink_octaves
        self._pink_rows_r = [0.0] * self._pink_octaves
        self._pink_sum_l = 0.0
        self._pink_sum_r = 0.0
        self._pink_counter = 0
        # Binaural continuous phase accumulators (radians)
        self._phase_l = 0.0
        self._phase_r = 0.0
        # Rain low-pass noise filter state + active Poisson sine bursts
        self._rain_lp_l = 0.0
        self._rain_lp_r = 0.0
        self._droplets: list[_Raindrop] = []

    def _next_brown_pair(self) -> tuple[float, float]:
        u = self._rng.uniform
        bl = self._brown_l * 0.992 + u(-0.075, 0.075)
        br = self._brown_r * 0.992 + u(-0.075, 0.075)
        if bl > 1.0:
            bl = 1.0
        elif bl < -1.0:
            bl = -1.0
        if br > 1.0:
            br = 1.0
        elif br < -1.0:
            br = -1.0
        self._brown_l = bl
        self._brown_r = br
        return bl, br

    def _next_pink_pair(self) -> tuple[float, float]:
        """Voss-McCartney 16-octave running-sum 1/f pink noise step."""
        self._pink_counter = (self._pink_counter + 1) & 0xFFFF
        c = self._pink_counter
        u = self._rng.uniform
        if c != 0:
            # Index of least-significant set bit (trailing zeros)
            idx = (c & -c).bit_length() - 1
            if idx < self._pink_octaves:
                new_l = u(-1.0, 1.0)
                new_r = u(-1.0, 1.0)
                self._pink_sum_l += new_l - self._pink_rows_l[idx]
                self._pink_sum_r += new_r - self._pink_rows_r[idx]
                self._pink_rows_l[idx] = new_l
                self._pink_rows_r[idx] = new_r
        # Add white noise octave & normalize (~1/5 scale keeps RMS comfortable without clipping)
        vl = (self._pink_sum_l + u(-1.0, 1.0)) * 0.14
        vr = (self._pink_sum_r + u(-1.0, 1.0)) * 0.14
        return vl, vr

    def render_frame(self, mode: str, volume: float) -> bytes:
        """Synthesize exactly one 20ms 48kHz 16-bit signed stereo PCM frame (3840 bytes)."""
        vol = max(0.0, min(0.95, float(volume)))
        scale = 32767.0 * vol
        buf = array("h", [0] * (SAMPLES_PER_FRAME * CHANNELS))

        if mode == "brown":
            bl = self._brown_l
            br = self._brown_r
            u = self._rng.uniform
            for i in range(SAMPLES_PER_FRAME):
                bl = bl * 0.992 + u(-0.075, 0.075)
                br = br * 0.992 + u(-0.075, 0.075)
                if bl > 1.0:
                    bl = 1.0
                elif bl < -1.0:
                    bl = -1.0
                if br > 1.0:
                    br = 1.0
                elif br < -1.0:
                    br = -1.0
                sl = int(bl * scale)
                sr = int(br * scale)
                buf[2 * i] = 32767 if sl > 32767 else (-32768 if sl < -32768 else sl)
                buf[2 * i + 1] = 32767 if sr > 32767 else (-32768 if sr < -32768 else sr)
            self._brown_l = bl
            self._brown_r = br

        elif mode == "pink":
            for i in range(SAMPLES_PER_FRAME):
                vl, vr = self._next_pink_pair()
                sl = int(vl * scale)
                sr = int(vr * scale)
                buf[2 * i] = 32767 if sl > 32767 else (-32768 if sl < -32768 else sl)
                buf[2 * i + 1] = 32767 if sr > 32767 else (-32768 if sr < -32768 else sr)

        elif mode in ("binaural_gamma", "binaural_alpha"):
            freq_l = 200.0
            freq_r = 240.0 if mode == "binaural_gamma" else 210.0
            inc_l = 2.0 * math.pi * freq_l / SAMPLE_RATE
            inc_r = 2.0 * math.pi * freq_r / SAMPLE_RATE
            two_pi = 2.0 * math.pi
            pl = self._phase_l
            pr = self._phase_r
            sin = math.sin
            for i in range(SAMPLES_PER_FRAME):
                nl, nr = self._next_pink_pair() if mode == "binaural_gamma" else self._next_brown_pair()
                vl = 0.58 * sin(pl) + 0.22 * nl
                vr = 0.58 * sin(pr) + 0.22 * nr
                pl += inc_l
                pr += inc_r
                if pl >= two_pi:
                    pl -= two_pi
                if pr >= two_pi:
                    pr -= two_pi
                sl = int(vl * scale)
                sr = int(vr * scale)
                buf[2 * i] = 32767 if sl > 32767 else (-32768 if sl < -32768 else sl)
                buf[2 * i + 1] = 32767 if sr > 32767 else (-32768 if sr < -32768 else sr)
            self._phase_l = pl
            self._phase_r = pr

        else:
            # Stochastic Raindrops: 1-pole LP rain noise bed + Poisson damped sine bursts
            lp_l = self._rain_lp_l
            lp_r = self._rain_lp_r
            u = self._rng.uniform
            rnd = self._rng.random
            sin = math.sin
            # Spawn 0..2 stochastic droplets per 20ms frame (~35 drops/sec average)
            if len(self._droplets) < 8 and rnd() < 0.55:
                freq = u(750.0, 2300.0)
                pan = u(0.15, 0.85)
                self._droplets.append(
                    _Raindrop(
                        phase=0.0,
                        omega=2.0 * math.pi * freq / SAMPLE_RATE,
                        amp=u(0.18, 0.42),
                        decay=u(0.9965, 0.9988),
                        pan_l=math.sqrt(1.0 - pan),
                        pan_r=math.sqrt(pan),
                    )
                )

            drops = self._droplets
            for i in range(SAMPLES_PER_FRAME):
                # 1-pole low-pass filtered rainfall bed (cutoff ~1.4kHz)
                lp_l = 0.84 * lp_l + 0.16 * u(-0.65, 0.65)
                lp_r = 0.84 * lp_r + 0.16 * u(-0.65, 0.65)
                vl = lp_l
                vr = lp_r
                for d in drops:
                    s = sin(d.phase) * d.amp
                    vl += s * d.pan_l
                    vr += s * d.pan_r
                    d.phase += d.omega
                    d.amp *= d.decay
                sl = int(vl * scale)
                sr = int(vr * scale)
                buf[2 * i] = 32767 if sl > 32767 else (-32768 if sl < -32768 else sl)
                buf[2 * i + 1] = 32767 if sr > 32767 else (-32768 if sr < -32768 else sr)

            self._rain_lp_l = lp_l
            self._rain_lp_r = lp_r
            self._droplets = [d for d in drops if d.amp > 0.004]

        if sys.byteorder != "little":
            buf.byteswap()
        return buf.tobytes()


class AmbientSoundscapeSource(discord.AudioSource):
    """
    Continuous Ring-Buffer 48kHz Stereo PCM AudioSource for Discord Voice.

    - Pre-buffers frames in a bounded deque ring-buffer using a lightweight daemon thread
      so Discord's 20ms read() callback never blocks on synthesis jitter.
    - Supports seamless live mode switching (set_mode) and volume changes (set_volume)
      without disconnecting the VoiceClient.
    - Zero audio files, zero FFmpeg.
    """

    def __init__(
        self,
        mode: str = "brown",
        volume: float = 0.35,
        *,
        ring_capacity: int = 25,
        seed: int | None = None,
    ) -> None:
        super().__init__()
        if mode not in VALID_AMBIENT_MODES:
            raise ValueError(f"Unsupported ambient mode: {mode!r}")
        self._mode = mode
        self._volume = max(0.05, min(0.85, float(volume)))
        self._lock = threading.Lock()
        self._dsp_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ring_capacity = max(4, int(ring_capacity))
        self._ring: deque[bytes] = deque(maxlen=self._ring_capacity)
        self._dsp = _SoundscapeDSP(seed=seed)

        # Pre-seed a few frames synchronously so the very first read() is immediate
        with self._dsp_lock:
            for _ in range(min(4, self._ring_capacity)):
                self._ring.append(self._dsp.render_frame(self._mode, self._volume))

        self._producer = threading.Thread(
            target=self._produce_loop,
            name="ambient-pcm-ring",
            daemon=True,
        )
        self._producer.start()

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def volume(self) -> float:
        with self._lock:
            return self._volume

    def set_mode(self, mode: str) -> None:
        if mode not in VALID_AMBIENT_MODES:
            raise ValueError(f"Unsupported ambient mode: {mode!r}")
        with self._lock:
            self._mode = mode
            # Flush buffered frames from previous mode so switch feels instantaneous (< 40ms)
            self._ring.clear()

    def set_volume(self, volume: float) -> float:
        clamped = round(max(0.05, min(0.85, float(volume))), 2)
        with self._lock:
            self._volume = clamped
            self._ring.clear()
        return clamped

    def _produce_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                need = len(self._ring) < self._ring_capacity
                cur_mode = self._mode
                cur_vol = self._volume
            if need:
                with self._dsp_lock:
                    frame = self._dsp.render_frame(cur_mode, cur_vol)
                with self._lock:
                    if not self._stop_event.is_set():
                        self._ring.append(frame)
            else:
                self._stop_event.wait(0.008)

    def read(self) -> bytes:
        """Return exactly 20ms (3840 bytes) of 48kHz Stereo PCM, or b'' once stopped."""
        if self._stop_event.is_set():
            return b""
        with self._lock:
            if self._ring:
                return self._ring.popleft()
            cur_mode = self._mode
            cur_vol = self._volume
        # Direct synthesis fallback if consumer outruns producer momentarily
        with self._dsp_lock:
            return self._dsp.render_frame(cur_mode, cur_vol)

    def is_opus(self) -> bool:
        return False

    def stop(self) -> None:
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        lock = getattr(self, "_lock", None)
        ring = getattr(self, "_ring", None)
        if lock is not None and ring is not None:
            with lock:
                ring.clear()
        elif ring is not None:
            ring.clear()

    def cleanup(self) -> None:
        # Signal the daemon producer thread to exit and clear ring buffer.
        # Avoid blocking the asyncio event loop with producer.join(); only join
        # synchronously when invoked outside a running event loop.
        self.stop()
        producer = getattr(self, "_producer", None)
        if producer is not None and producer.is_alive() and threading.current_thread() is not producer:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                producer.join(timeout=0.5)
