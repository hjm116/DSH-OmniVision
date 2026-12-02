# -*- coding: utf-8 -*-
"""TTSEngine — Sentence-level streaming voice synthesis & playback for OmniVision Companion.
Supports:
  - edge-tts (free neural voices via edge_tts Python package)
  - http-tts (GPT-SoVITS / Fish-Speech / CosyVoice / OpenAI-compatible TTS via POST)
  - windows-sapi (zero-dependency Windows PowerShell SpeechSynthesizer fallback)
  - dry_run=True for deterministic automated testing on any OS.
Automatically filters [SILENT] tokens, strips markdown noise, and supports instant Barge-in interrupt."""
from __future__ import annotations

import copy
import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any

try:
    import winsound  # type: ignore
except Exception:
    winsound = None

SILENT_RE = re.compile(r"^\s*\[\s*SILENT\s*\]\s*$", re.IGNORECASE)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def is_silent_text(text: str) -> bool:
    s = str(text or "").strip()
    return (not s) or bool(SILENT_RE.match(s))


def clean_for_speech(text: str) -> str:
    s = str(text or "").strip()
    if is_silent_text(s):
        return ""
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"https?://\S+", " ", s)
    s = re.sub(r"[*_~#>]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def split_sentences(text: str, max_chunk: int = 80) -> list[str]:
    clean = clean_for_speech(text)
    if not clean:
        return []
    raw_parts = [p.strip() for p in SENTENCE_SPLIT_RE.split(clean) if p and p.strip()]
    out: list[str] = []
    for part in raw_parts:
        while len(part) > max_chunk:
            out.append(part[:max_chunk].strip())
            part = part[max_chunk:].strip()
        if part:
            out.append(part)
    return out


def _render_template(obj: Any, text: str) -> Any:
    if isinstance(obj, str):
        return obj.replace("{{text}}", text)
    if isinstance(obj, list):
        return [_render_template(x, text) for x in obj]
    if isinstance(obj, dict):
        return {k: _render_template(v, text) for k, v in obj.items()}
    return obj


class TTSEngine:
    """Thread-safe queued TTS player with instant Barge-in interruption."""

    def __init__(self, data_dir: str, presets_dir: str, dry_run: bool = False):
        self.data_dir = data_dir
        self.presets_dir = presets_dir
        self.dry_run = bool(dry_run or os.name != "nt")
        self.enabled = False
        self.preset_id = "edge_tts"
        self.preset: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[int, str, bool]] = queue.Queue()
        self._gen = 0
        self._stop_evt = threading.Event()
        self._active_proc: subprocess.Popen | None = None
        self.speaking = False
        self.spoken_count = 0
        self.skipped_silent = 0
        self.interrupt_count = 0
        self.last_spoken = ""
        self.last_error = ""
        self.spoken_log: list[dict[str, Any]] = []

        self._load_default_preset()
        self._worker = threading.Thread(target=self._loop, name="omnivision-tts", daemon=True)
        self._worker.start()

    def _load_default_preset(self) -> None:
        try:
            self.load_preset("edge_tts")
        except Exception:
            self.preset_id = "windows_sapi"
            self.preset = {"name": "Windows SAPI", "provider": "windows-sapi", "skipSilentToken": "[SILENT]"}

    def close(self) -> None:
        self._stop_evt.set()
        self.interrupt("CLOSE")
        try:
            self._queue.put_nowait((-1, "", True))
        except Exception:
            pass

    def list_presets(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if os.path.isdir(self.presets_dir):
            for fn in sorted(os.listdir(self.presets_dir)):
                if not fn.endswith(".json"):
                    continue
                path = os.path.join(self.presets_dir, fn)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        d = json.load(f)
                    out.append({
                        "id": os.path.splitext(fn)[0],
                        "name": d.get("name") or fn,
                        "provider": d.get("provider") or "http-tts",
                        "voice": d.get("voice") or d.get("endpoint") or "",
                    })
                except Exception:
                    pass
        out.append({"id": "windows_sapi", "name": "Windows 内置 SAPI 离线语音", "provider": "windows-sapi", "voice": "default"})
        return out

    def load_preset(self, preset_id: str) -> dict[str, Any]:
        pid = os.path.basename(str(preset_id or "").strip())
        if pid.endswith(".json"):
            pid = pid[:-5]
        if pid == "windows_sapi":
            self.preset_id = "windows_sapi"
            self.preset = {"name": "Windows SAPI", "provider": "windows-sapi", "skipSilentToken": "[SILENT]"}
            return self.preset
        path = os.path.join(self.presets_dir, f"{pid}.json")
        if not os.path.isfile(path):
            raise FileNotFoundError(f"TTS preset not found: {path}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.preset_id = pid
        self.preset = data
        return data

    def configure(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        try:
            if b.get("preset"):
                self.load_preset(str(b["preset"]))
            if "enabled" in b:
                self.enabled = bool(b["enabled"])
                if not self.enabled:
                    self.interrupt("DISABLED")
            if "dryRun" in b:
                self.dry_run = bool(b["dryRun"]) or (os.name != "nt")
            if isinstance(b.get("overrides"), dict):
                self.preset = {**self.preset, **b["overrides"]}
            return {"ok": True, **self.status()}
        except (FileNotFoundError, ValueError, TypeError) as e:
            return {"ok": False, "error": str(e)}

    def interrupt(self, reason: str = "BARGE_IN") -> dict[str, Any]:
        with self._lock:
            self._gen += 1
            self.interrupt_count += 1
            proc = self._active_proc
            self._active_proc = None
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if winsound is not None and os.name == "nt":
            try:
                winsound.PlaySound(None, winsound.SND_PURGE)
            except Exception:
                pass
        self.speaking = False
        return {"ok": True, "interrupted": True, "reason": reason, "generation": self._gen}

    def speak(
        self,
        text: str,
        interrupt_prev: bool = False,
        force: bool = False,
        auto_enable: bool = False,
        dry_run_override: bool | None = None,
    ) -> dict[str, Any]:
        if is_silent_text(text):
            self.skipped_silent += 1
            return {"ok": True, "skipped": True, "reason": "SILENT"}
        auto_enabled = False
        if not self.enabled:
            if auto_enable:
                self.enabled = True
                auto_enabled = True
            elif not force:
                return {"ok": True, "skipped": True, "reason": "TTS_DISABLED", "enabled": False}
        chunks = split_sentences(text)
        if not chunks:
            self.skipped_silent += 1
            return {"ok": True, "skipped": True, "reason": "EMPTY_AFTER_CLEAN"}
        if interrupt_prev:
            self.interrupt("NEW_UTTERANCE")
        eff_dry = self.dry_run if dry_run_override is None else (bool(dry_run_override) or os.name != "nt")
        with self._lock:
            gen = self._gen
        for ch in chunks:
            self._queue.put((gen, ch, eff_dry))
        return {
            "ok": True,
            "queued": len(chunks),
            "preset": self.preset_id,
            "enabled": self.enabled,
            "autoEnabled": auto_enabled,
            "dryRun": eff_dry,
            "generation": gen,
        }

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                gen, chunk, eff_dry = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if gen < 0 or self._stop_evt.is_set():
                break
            with self._lock:
                if gen != self._gen:
                    continue
            self.speaking = True
            try:
                self._synthesize_and_play(chunk, gen, eff_dry)
                self.spoken_count += 1
                self.last_spoken = chunk
                self.last_error = ""
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
            finally:
                self.speaking = False

    def _synthesize_and_play(self, text: str, gen: int, eff_dry: bool) -> None:
        provider = str(self.preset.get("provider") or "edge-tts").lower()
        if eff_dry:
            self.spoken_log.append({
                "text": text,
                "preset": self.preset_id,
                "provider": provider,
                "gen": gen,
                "ts": round(time.time(), 3),
            })
            return

        if provider == "edge-tts":
            self._play_edge_tts(text, gen)
        elif provider == "http-tts":
            self._play_http_tts(text, gen)
        else:
            self._play_windows_sapi(text, gen)

    def _play_edge_tts(self, text: str, gen: int) -> None:
        voice = str(self.preset.get("voice") or "zh-CN-XiaoxiaoNeural")
        rate = str(self.preset.get("rate") or "+5%")
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tmp_mp3 = tf.name
        try:
            import asyncio
            import edge_tts  # type: ignore

            async def _gen_audio() -> None:
                comm = edge_tts.Communicate(text, voice=voice, rate=rate)
                await comm.save(tmp_mp3)

            asyncio.run(_gen_audio())
            with self._lock:
                if gen != self._gen:
                    return
            self._play_audio_file(tmp_mp3, gen)
        except ImportError:
            self._play_windows_sapi(text, gen)
        finally:
            try:
                if os.path.exists(tmp_mp3):
                    os.remove(tmp_mp3)
            except Exception:
                pass

    def _play_http_tts(self, text: str, gen: int) -> None:
        endpoint = str(self.preset.get("endpoint") or "").strip()
        if not endpoint:
            raise ValueError("http-tts preset missing endpoint")
        template = copy.deepcopy(self.preset.get("payloadTemplate") or {"text": "{{text}}"})
        payload = _render_template(template, text)
        headers = {"Content-Type": "application/json", **(self.preset.get("headers") or {})}
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method=str(self.preset.get("method") or "POST").upper(),
        )
        timeout_s = float(self.preset.get("timeoutS") or 20.0)
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            audio_bytes = resp.read()
        with self._lock:
            if gen != self._gen:
                return
        ext = ".mp3" if "mpeg" in ctype or "mp3" in ctype else ".wav"
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tf:
            tf.write(audio_bytes)
            tmp_path = tf.name
        try:
            self._play_audio_file(tmp_path, gen)
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass

    def _play_audio_file(self, path: str, gen: int) -> None:
        if path.lower().endswith(".wav") and winsound is not None and os.name == "nt":
            winsound.PlaySound(path, winsound.SND_FILENAME)
            return
        if os.name == "nt":
            escaped = path.replace("'", "''")
            ps_script = (
                "Add-Type -AssemblyName presentationCore;"
                "$p = New-Object System.Windows.Media.MediaPlayer;"
                f"$p.Open([uri]'{escaped}');"
                "$p.Play();"
                "Start-Sleep -Milliseconds 250;"
                "while ($p.Position -lt $p.NaturalDuration.TimeSpan -and $p.NaturalDuration.HasTimeSpan) { Start-Sleep -Milliseconds 100 };"
                "$p.Close();"
            )
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with self._lock:
                if gen != self._gen:
                    proc.terminate()
                    return
                self._active_proc = proc
            proc.wait(timeout=45)
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def _play_windows_sapi(self, text: str, gen: int) -> None:
        if os.name != "nt":
            return
        escaped = text.replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Speech;"
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
            f"$s.Speak('{escaped}');"
        )
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            if gen != self._gen:
                proc.terminate()
                return
            self._active_proc = proc
        proc.wait(timeout=30)
        with self._lock:
            if self._active_proc is proc:
                self._active_proc = None

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "preset": self.preset_id,
            "provider": self.preset.get("provider") or "windows-sapi",
            "dryRun": self.dry_run,
            "speaking": self.speaking,
            "queued": self._queue.qsize(),
            "spokenCount": self.spoken_count,
            "skippedSilent": self.skipped_silent,
            "interruptCount": self.interrupt_count,
            "lastSpoken": self.last_spoken,
            "lastError": self.last_error,
        }
