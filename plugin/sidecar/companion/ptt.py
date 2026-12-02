# -*- coding: utf-8 -*-
"""PushToTalkEngine — Hold-to-speak microphone input that reuses SystemAudioListener's
already-loaded SenseVoiceSmall (or faster-whisper) ASR model (zero extra model RAM).
Pressing the hotkey immediately triggers Barge-in pause + TTS interrupt, records microphone audio,
transcribes locally on release, and emits a high-priority user voice event."""
from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any, Callable

import numpy as np

try:
    import pyaudiowpatch as pyaudio  # type: ignore
except Exception:
    try:
        import pyaudio  # type: ignore
    except Exception:
        pyaudio = None

PTT_VK_CODES: dict[str, int] = {
    "ralt": 0xA5,
    "rctrl": 0xA3,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "xbutton1": 0x05,
    "xbutton2": 0x06,
    "scroll": 0x91,
    "caps": 0x14,
}

if os.name == "nt":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
else:
    _user32 = None


class PushToTalkEngine:
    """Global-hotkey or API-triggered Push-to-Talk voice input reusing local ASR."""

    def __init__(
        self,
        audio_listener: Any,
        on_press: Callable[[], None] | None = None,
        on_transcript: Callable[[str, float], None] | None = None,
        dry_run: bool = False,
    ):
        self.audio_listener = audio_listener
        self.on_press = on_press
        self.on_transcript = on_transcript
        self.dry_run = bool(dry_run or os.name != "nt")
        self.enabled = False
        self.hotkey = "ralt"
        self.recording = False
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._hotkey_thread: threading.Thread | None = None
        self._rec_stop = threading.Event()
        self._rec_thread: threading.Thread | None = None
        self._chunks: list[np.ndarray] = []
        self._started_at = 0.0
        self.utterances = 0
        self.last_transcript = ""
        self.last_error = ""

    def close(self) -> None:
        self.disable()

    def enable(self, hotkey: str = "ralt") -> dict[str, Any]:
        hk = str(hotkey or "ralt").strip().lower()
        if hk not in PTT_VK_CODES:
            return {"ok": False, "error": f"Unsupported PTT hotkey: {hk!r}. Allowed: {sorted(PTT_VK_CODES)}"}
        self.hotkey = hk
        self.enabled = True
        self.last_error = ""
        if os.name == "nt" and not self.dry_run:
            self._start_hotkey_monitor()
        return {"ok": True, **self.status()}

    def disable(self) -> dict[str, Any]:
        self.enabled = False
        self._stop_evt.set()
        if self.recording:
            self._rec_stop.set()
            if self._rec_thread and self._rec_thread.is_alive():
                self._rec_thread.join(timeout=2.0)
            self.recording = False
        if self._hotkey_thread and self._hotkey_thread.is_alive():
            self._hotkey_thread.join(timeout=1.0)
        self._hotkey_thread = None
        return {"ok": True, **self.status()}

    def _start_hotkey_monitor(self) -> None:
        if self._hotkey_thread and self._hotkey_thread.is_alive():
            return
        self._stop_evt.clear()

        def _watch() -> None:
            was_down = False
            while not self._stop_evt.is_set() and self.enabled:
                vk = PTT_VK_CODES.get(self.hotkey, 0xA5)
                is_down = False
                try:
                    if _user32 is not None:
                        is_down = bool(_user32.GetAsyncKeyState(vk) & 0x8000)
                except Exception:
                    is_down = False
                if is_down and not was_down:
                    self.press()
                elif (not is_down) and was_down:
                    self.release()
                was_down = is_down
                time.sleep(0.04)

        self._hotkey_thread = threading.Thread(target=_watch, name="omnivision-ptt-hk", daemon=True)
        self._hotkey_thread.start()

    def press(self) -> dict[str, Any]:
        with self._lock:
            if self.recording:
                return {"ok": True, "alreadyRecording": True, **self.status()}
            self.recording = True
            self._chunks = []
            self._started_at = time.time()
            self._rec_stop.clear()
        if callable(self.on_press):
            try:
                self.on_press()
            except Exception:
                pass
        if not self.dry_run:
            if pyaudio is None:
                self.last_error = "Microphone capture requires pyaudiowpatch or pyaudio"
                self.recording = False
                return {"ok": False, "error": self.last_error, **self.status()}
            self._rec_thread = threading.Thread(target=self._record_loop, name="omnivision-ptt-rec", daemon=True)
            self._rec_thread.start()
        return {"ok": True, "recording": True, **self.status()}

    def _record_loop(self) -> None:
        pa = None
        stream = None
        try:
            pa = pyaudio.PyAudio()
            rate = 16000
            chunk = 1600
            stream = pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=rate,
                input=True,
                frames_per_buffer=chunk,
            )
            while not self._rec_stop.is_set():
                data = stream.read(chunk, exception_on_overflow=False)
                pcm = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                self._chunks.append(pcm)
                if len(self._chunks) >= 300:  # hard cap 30s single utterance
                    break
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if pa is not None:
                    pa.terminate()
            except Exception:
                pass

    def release(self) -> dict[str, Any]:
        with self._lock:
            if not self.recording:
                return {"ok": False, "error": "PTT is not currently recording"}
            self._rec_stop.set()
            rec_t = self._rec_thread
            self._rec_thread = None
            duration_s = round(max(0.0, time.time() - self._started_at), 2)
        if rec_t and rec_t.is_alive():
            rec_t.join(timeout=2.0)
        with self._lock:
            self.recording = False
            chunks = list(self._chunks)
            self._chunks = []

        if self.dry_run:
            return {"ok": True, "dryRun": True, "durationS": duration_s, "text": ""}

        if not chunks:
            return {"ok": True, "durationS": duration_s, "text": "", "note": "empty audio"}

        pcm = np.concatenate(chunks)
        text = self.audio_listener.transcribe_external_16k(pcm)
        if text:
            self.utterances += 1
            self.last_transcript = text
            if callable(self.on_transcript):
                self.on_transcript(text, duration_s)
        return {"ok": True, "durationS": duration_s, "text": text, "asrEngine": self.audio_listener.asr_engine}

    def simulate_utterance(self, text: str, duration_s: float = 1.5) -> dict[str, Any]:
        """Simulate a complete PTT press -> barge-in -> transcript emission (great for UI & tests)."""
        clean = str(text or "").strip()
        if not clean:
            return {"ok": False, "error": "text must not be empty"}
        if callable(self.on_press):
            try:
                self.on_press()
            except Exception:
                pass
        self.utterances += 1
        self.last_transcript = clean
        if callable(self.on_transcript):
            self.on_transcript(clean, float(duration_s))
        return {"ok": True, "simulated": True, "text": clean, "durationS": float(duration_s)}

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "hotkey": self.hotkey,
            "recording": self.recording,
            "dryRun": self.dry_run,
            "micAvailable": pyaudio is not None,
            "hotkeyMonitorActive": bool(self._hotkey_thread and self._hotkey_thread.is_alive()),
            "utterances": self.utterances,
            "lastTranscript": self.last_transcript,
            "lastError": self.last_error,
        }
