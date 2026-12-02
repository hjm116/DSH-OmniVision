# -*- coding: utf-8 -*-
"""CompanionManager — 4-mode state machine (passive / watch / game_turn / game_action),
window whitelist lock, hourly token/frame budget breaker, Barge-in pause, and on-demand ocr_crop."""
from __future__ import annotations

import contextlib
import os
import threading
import time
from collections import deque
from typing import Any

from .audio import SystemAudioListener
from .capture import VisionSensor
from .driver import SafeGameDriver
from .gamepad import SafeGamepadDriver
from .ptt import PushToTalkEngine
from .reflex import FastReflexEngine
from .tts import TTSEngine, is_silent_text

VALID_MODES = ("passive", "watch", "game_turn", "game_action")

MODE_REASONING_EFFORT = {
    "passive": 10,
    "watch": 2,
    "game_turn": 20,
    "game_action": 8,
}


class CompanionManager:
    """Integrates VisionSensor, SystemAudioListener, SafeGameDriver, and FastReflexEngine."""

    def __init__(self, service: Any, dry_run: bool = False):
        self.service = service
        data_dir = getattr(service, "data_dir", None) or os.path.dirname(getattr(service, "frames_dir", ".")) or "."
        frames_dir = getattr(service, "frames_dir", os.path.join(data_dir, "frames"))
        here = os.path.dirname(os.path.abspath(__file__))
        cand_presets = [
            os.path.abspath(os.path.join(here, "..", "..", "..", "presets", "games")),
            os.path.join(data_dir, "presets", "games"),
        ]
        presets_dir = next((p for p in cand_presets if os.path.isdir(p)), cand_presets[0])

        cand_tts_presets = [
            os.path.abspath(os.path.join(here, "..", "..", "..", "presets", "tts")),
            os.path.join(data_dir, "presets", "tts"),
        ]
        tts_presets_dir = next((p for p in cand_tts_presets if os.path.isdir(p)), cand_tts_presets[0])

        self.sensor = VisionSensor(
            frames_dir=frames_dir,
            on_frame_saved=getattr(service, "maybe_prune_frames", None),
        )
        self.audio = SystemAudioListener(data_dir=data_dir)
        estop_state_file = os.path.join(data_dir, "emergency_stop.json") if data_dir else None
        self.driver = SafeGameDriver(
            dry_run=dry_run,
            on_emergency_stop=self._handle_emergency_stop,
            state_file=estop_state_file,
        )
        self.gamepad = SafeGamepadDriver(key_driver=self.driver, dry_run=dry_run)
        self.reflex = FastReflexEngine(driver=self.driver, presets_dir=presets_dir, gamepad=self.gamepad)
        self.tts = TTSEngine(data_dir=data_dir, presets_dir=tts_presets_dir, dry_run=dry_run)
        self.ptt = PushToTalkEngine(
            audio_listener=self.audio,
            on_press=self._on_ptt_press,
            on_transcript=self._on_ptt_transcript,
            dry_run=dry_run,
        )
        self._danmaku_seq = 0
        self._danmakus: deque[dict[str, Any]] = deque(maxlen=40)

        self._lock = threading.Lock()
        self.mode = "passive"
        self.window_match = ""
        self.locked_hwnd: int | None = None
        self.locked_title = ""
        self.barge_in_paused = False
        self.barge_in_until = 0.0

        self.sheet_interval_s = 14.0
        self.diff_threshold = 4.5
        self.max_frames_per_hour = 120
        self._sent_timestamps: deque[float] = deque()
        self.total_events_emitted = 0
        self.budget_skips = 0
        self._event_seq = 0
        self._last_polled_seq = 0
        self.coalesced_merges = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=64)
        self._last_transcript_ts = 0.0
        self._last_emit_at = 0.0
        self.last_grab_error = ""
        self.last_frame_path = ""

        self._stop_evt = threading.Event()
        self._worker: threading.Thread | None = None
        self._closing = False
        self._lifecycle_lock = threading.Lock()
        self._sensor_call_cond = threading.Condition()
        self._active_sensor_calls = 0

    @contextlib.contextmanager
    def _sensor_call_guard(self):
        with self._sensor_call_cond:
            if self._closing:
                yield False
                return
            self._active_sensor_calls += 1
        try:
            yield True
        finally:
            with self._sensor_call_cond:
                self._active_sensor_calls = max(0, self._active_sensor_calls - 1)
                if self._active_sensor_calls == 0:
                    self._sensor_call_cond.notify_all()

    def _start_reflex(self, preset_id: str, mode: str = "normal", dry_run: bool = True) -> dict[str, Any]:
        with self._lifecycle_lock:
            if self._closing:
                raise RuntimeError("COMPANION_CLOSING: sidecar 正在关闭")
            return self.reflex.start(
                preset_id,
                grab_fn=self._grab_current_image,
                mode=mode,
                dry_run=dry_run,
            )

    def close(self) -> None:
        # Phase 1 (<1ms): freeze input producers & sensor immediately and release all held
        # keys/mouse/gamepad BEFORE slow thread joins (e.g. audio up to 2s), well inside host 250ms kill window.
        with self._sensor_call_cond:
            self._closing = True
            self._sensor_call_cond.notify_all()
        try:
            self.sensor.mark_closing()
        except Exception:
            pass
        self._stop_evt.set()
        try:
            self.reflex._stop_evt.set()
        except Exception:
            pass
        try:
            self.driver.close()
        except Exception:
            pass
        try:
            self.gamepad.close()
        except Exception:
            pass
        # Phase 2: fence any concurrent start, stop all sensor producers (companion loop,
        # reflex thread, in-flight HTTP grabbers), and ONLY THEN release VisionSensor / DXcam.
        with self._lifecycle_lock:
            pass
        self._stop_loop()
        self.reflex.stop()
        with self._sensor_call_cond:
            deadline = time.perf_counter() + 2.0
            while self._active_sensor_calls > 0:
                rem = deadline - time.perf_counter()
                if rem <= 0:
                    break
                self._sensor_call_cond.wait(timeout=rem)
        try:
            self.sensor.close()
        except Exception:
            pass
        self.audio.stop()
        self.ptt.close()
        self.tts.close()

    def _handle_emergency_stop(self, reason: str = "EMERGENCY_STOP") -> None:
        """Called by SafeGameDriver (including global F12 hotkey thread):
        immediately halts companion loop, reflex, audio, TTS, clears window lock, and returns to passive."""
        self._stop_evt.set()
        try:
            self.reflex.stop()
        except Exception:
            pass
        try:
            self.audio.stop()
        except Exception:
            pass
        try:
            self.tts.interrupt(f"ESTOP:{reason}")
        except Exception:
            pass
        self.mode = "passive"
        self.window_match = ""
        self.locked_hwnd = None
        self.locked_title = ""
        try:
            self.gamepad.reset_neutral()
        except Exception:
            pass
        self.driver.lock_window(None, "")

    def _on_ptt_press(self) -> None:
        self.barge_in("pause", duration_s=25.0)
        self.tts.interrupt("PTT_BARGE_IN")

    def _on_ptt_transcript(self, text: str, duration_s: float) -> None:
        self._push_event({
            "kind": "ptt_voice",
            "mode": self.mode,
            "transcript": text,
            "durationS": duration_s,
            "window": self.locked_title or self.window_match or "foreground",
            "reasoningEffort": 5,
            "budgetUsed": self._prune_hour_window(time.time()),
            "budgetMax": self.max_frames_per_hour,
        })

    def _prune_hour_window(self, now: float) -> int:
        cutoff = now - 3600.0
        while self._sent_timestamps and self._sent_timestamps[0] < cutoff:
            self._sent_timestamps.popleft()
        return len(self._sent_timestamps)

    def can_emit_frame(self, now: float | None = None) -> tuple[bool, int]:
        t = time.time() if now is None else now
        used = self._prune_hour_window(t)
        return used < self.max_frames_per_hour, used

    def record_frame_emitted(self, now: float | None = None) -> int:
        t = time.time() if now is None else now
        self._sent_timestamps.append(t)
        self.total_events_emitted += 1
        return self._prune_hour_window(t)

    def _resolve_target_region(self) -> tuple[int, int, int, int] | None:
        if self.window_match:
            return self.service.resolve(f"window:{self.window_match}")
        return self.service.resolve("foreground")

    def _resolve_target_hwnd(self, window_match: str | None = None) -> tuple[int | None, str, bool]:
        wm = (self.window_match if window_match is None else str(window_match)).strip()
        if not wm:
            return None, "", False
        try:
            mod = __import__(self.service.__class__.__module__)
            list_fn = getattr(mod, "list_windows", None)
            if callable(list_fn):
                rows = list_fn()
                kw = wm.lower()
                for w in rows:
                    title = str(w.get("title") or "")
                    if kw in title.lower():
                        return int(w.get("hwnd") or 0) or None, title, True
                return None, "", True
        except Exception:
            pass
        return None, wm, False

    def set_mode(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        mode = str(b.get("mode") or "passive").strip().lower()
        if mode not in VALID_MODES:
            return {"ok": False, "error": f"mode must be one of {VALID_MODES}"}

        try:
            new_max_hr = self.max_frames_per_hour
            new_interval = self.sheet_interval_s
            new_diff = self.diff_threshold
            if b.get("maxFramesPerHour") is not None:
                new_max_hr = max(1, min(600, int(b["maxFramesPerHour"])))
            if b.get("sheetIntervalS") is not None:
                new_interval = max(4.0, min(120.0, float(b["sheetIntervalS"])))
            if b.get("diffThreshold") is not None:
                new_diff = max(0.5, min(50.0, float(b["diffThreshold"])))
        except (ValueError, TypeError) as e:
            return {"ok": False, "error": f"invalid numeric parameter: {e}"}

        if mode != "passive" and self._closing:
            return {"ok": False, "error": "COMPANION_CLOSING: sidecar 正在关闭"}

        if mode == "passive":
            self._stop_loop()
            self.reflex.stop()
            self.audio.stop()
            self.driver.release_all()
            self.gamepad.reset_neutral()
            self.mode = "passive"
            self.window_match = ""
            self.locked_hwnd = None
            self.locked_title = ""
            self.driver.lock_window(None, "")
            return {"ok": True, **self.status()}

        target_wm = str(b.get("windowMatch") or self.window_match or "").strip()
        hwnd, title, can_enumerate = self._resolve_target_hwnd(target_wm)
        if target_wm and can_enumerate and hwnd is None:
            return {
                "ok": False,
                "error": f"WINDOW_NOT_FOUND: 找不到标题包含「{target_wm}」的可见窗口（请确认目标窗口已打开且未最小化）",
            }

        self._stop_loop()

        self.max_frames_per_hour = new_max_hr
        self.sheet_interval_s = new_interval
        self.diff_threshold = new_diff
        self.window_match = target_wm
        self.locked_hwnd = hwnd
        self.locked_title = title or self.window_match
        self.driver.lock_window(self.locked_hwnd, self.locked_title)

        self.mode = mode
        audio_res = None
        if mode == "watch" and b.get("enableAudio") is not False:
            audio_res = self.audio.start()
        elif mode != "watch":
            self.audio.stop()

        reflex_err = ""
        if mode != "game_action":
            self.reflex.stop()
        elif b.get("reflexPreset"):
            try:
                self._start_reflex(
                    str(b["reflexPreset"]),
                    mode=str(b.get("reflexMode") or "normal"),
                    dry_run=bool(b.get("reflexDryRun", True)),
                )
            except Exception as e:
                reflex_err = str(e)

        if b.get("ttsPreset"):
            self.tts.configure({"preset": str(b["ttsPreset"])})
        if "enableTts" in b:
            self.tts.configure({"enabled": bool(b["enableTts"])})
        if b.get("enablePtt") is True:
            self.ptt.enable(str(b.get("pttHotkey") or self.ptt.hotkey or "ralt"))
        elif b.get("enablePtt") is False:
            self.ptt.disable()

        if b.get("startLoop", True):
            self._start_loop()

        out = {"ok": True, **self.status()}
        if audio_res is not None:
            out["audioStart"] = audio_res
        if reflex_err:
            out["reflexWarning"] = reflex_err
        return out

    def _grab_current_image(self, allow_fallback_on_none: bool = False):
        with self._sensor_call_guard() as allowed:
            if not allowed:
                return None
            region = self._resolve_target_region()
            mod = __import__(self.service.__class__.__module__)
            grab_fn = getattr(mod, "grab", None)
            return self.sensor.grab_region(
                region=region,
                fallback_grab=grab_fn,
                allow_fallback_on_none=allow_fallback_on_none,
            )

    def _start_loop(self) -> None:
        with self._lifecycle_lock:
            if self._closing:
                return
            self._stop_evt.clear()
            self._last_emit_at = 0.0
            self.sensor.clear_keyframes()
            self.sensor.reset_baseline()
            self._worker = threading.Thread(target=self._loop, name="omnivision-companion", daemon=True)
            self._worker.start()

    def _stop_loop(self) -> None:
        self._stop_evt.set()
        with self._lifecycle_lock:
            w = self._worker
            self._worker = None
        if w and w.is_alive():
            w.join(timeout=2.0)

    def try_emit_event(self, payload: dict[str, Any], now: float | None = None) -> dict[str, Any] | None:
        t = time.time() if now is None else now
        ok_budget, used = self.can_emit_frame(t)
        if not ok_budget:
            self.budget_skips += 1
            return None
        self.record_frame_emitted(t)
        return self._push_event({
            **payload,
            "budgetUsed": used + 1,
            "budgetMax": self.max_frames_per_hour,
        })

    def _loop(self) -> None:
        while not self._stop_evt.is_set() and self.mode != "passive":
            now = time.time()
            if self.barge_in_paused and (self.barge_in_until == 0.0 or now < self.barge_in_until):
                time.sleep(0.3)
                continue
            elif self.barge_in_paused and self.barge_in_until > 0.0 and now >= self.barge_in_until:
                self.barge_in_paused = False

            try:
                img = self._grab_current_image(allow_fallback_on_none=False)
                if img is not None:
                    self.last_grab_error = ""
                    changed, _ = self.sensor.is_scene_changed(img, threshold=self.diff_threshold)
                    if changed:
                        self.sensor.push_keyframe(img)

                interval = self.sheet_interval_s if self.mode == "watch" else max(2.0, min(self.sheet_interval_s, 4.0))
                if now - self._last_emit_at >= interval:
                    has_frames = self.sensor.keyframe_count() > 0
                    transcript = self.audio.format_recent(since_ts=self._last_transcript_ts, limit=12)
                    if has_frames or transcript:
                        ok_budget, _ = self.can_emit_frame(now)
                        if not ok_budget:
                            self.budget_skips += 1
                            self._last_emit_at = now
                        else:
                            # If audio transcript triggered while DXGI returned None (static frame),
                            # force a fallback grab so the event ALWAYS carries a real frame for attachImage!
                            if not has_frames:
                                try:
                                    fb_img = self._grab_current_image(allow_fallback_on_none=True)
                                    if fb_img is not None:
                                        self.sensor.push_keyframe(fb_img)
                                        has_frames = True
                                        self.last_grab_error = ""
                                except Exception as ge:
                                    self.last_grab_error = f"{type(ge).__name__}: {ge}"
                            sheet_path = ""
                            if has_frames:
                                if self.mode == "watch":
                                    snap = self.sensor.snapshot_keyframes()
                                    if snap:
                                        sheet_path = self.sensor.save_contact_sheet(frames=snap)
                                        self.sensor.clear_keyframes()
                                        self.last_frame_path = sheet_path
                                else:
                                    latest = self.sensor.latest_keyframe()
                                    if latest is not None:
                                        _, latest_img = latest
                                        sheet_path = self.service.save_frame(latest_img, "game")
                                        self.sensor.clear_keyframes()
                                        self.last_frame_path = sheet_path
                            self._last_emit_at = now
                            if transcript:
                                self._last_transcript_ts = now
                            self.try_emit_event({
                                "kind": "watch_frame" if self.mode == "watch" else "game_frame",
                                "mode": self.mode,
                                "frame": sheet_path,
                                "isContactSheet": self.mode == "watch",
                                "transcript": transcript,
                                "window": self.locked_title or self.window_match or "foreground",
                                "reasoningEffort": MODE_REASONING_EFFORT.get(self.mode, 10),
                            }, now=now)
            except Exception as e:
                self.last_grab_error = f"{type(e).__name__}: {e}"
            time.sleep(1.0 if self.mode == "watch" else 0.5)

    def _push_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind") or "")
        with self._lock:
            # Coalesce backlog: if an unpolled watch_frame / game_frame is already waiting,
            # merge into it (keep latest sharp frame + concatenate transcript) so queue never clogs!
            if kind in ("watch_frame", "game_frame") and self._events:
                for idx in range(len(self._events) - 1, -1, -1):
                    prev = self._events[idx]
                    if prev.get("kind") == kind and prev.get("seq", 0) > self._last_polled_seq:
                        old_tr = str(prev.get("transcript") or "").strip()
                        new_tr = str(payload.get("transcript") or "").strip()
                        merged_tr = "\n".join(x for x in (old_tr, new_tr) if x)
                        merged_frame = payload.get("frame") or prev.get("frame") or ""
                        prev_count = int(prev.get("coalescedCount") or 1)
                        self._event_seq += 1
                        merged = {
                            **prev,
                            **payload,
                            "seq": self._event_seq,
                            "ts": round(time.time(), 3),
                            "frame": merged_frame,
                            "transcript": merged_tr,
                            "coalescedCount": prev_count + 1,
                        }
                        self._events[idx] = merged
                        self.coalesced_merges += 1
                        return merged
            self._event_seq += 1
            ev = {"seq": self._event_seq, "ts": round(time.time(), 3), "coalescedCount": 1, **payload}
            self._events.append(ev)
        return ev

    def poll_events(self, after: int = 0, limit: int = 5) -> dict[str, Any]:
        after_i = int(after or 0)
        lim = max(1, min(20, int(limit or 5)))
        with self._lock:
            if after_i > self._last_polled_seq:
                self._last_polled_seq = after_i
            evs = [e for e in self._events if e["seq"] > after_i][:lim]
            if evs:
                self._last_polled_seq = max(self._last_polled_seq, evs[-1]["seq"])
            cur_seq = self._event_seq
        return {
            "ok": True,
            "seq": cur_seq,
            "mode": self.mode,
            "pttEnabled": self.ptt.enabled,
            "emergencyStopped": self.driver.emergency_stop_event.is_set(),
            "events": evs,
        }

    def capture_contact_sheet_now(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        with self._sensor_call_guard() as allowed:
            if not allowed:
                return {"ok": False, "error": "COMPANION_CLOSING: sidecar 正在关闭"}
            capture_err: Exception | None = None
            try:
                img = self._grab_current_image(allow_fallback_on_none=True)
                if img is not None:
                    self.sensor.push_keyframe(img)
            except Exception as e:
                capture_err = e
            snap = self.sensor.snapshot_keyframes()
            if not snap:
                if capture_err is not None:
                    return {"ok": False, "error": f"capture failed: {capture_err}"}
                return {"ok": False, "error": "No frame captured yet"}
            path = self.sensor.save_contact_sheet(frames=snap)
            frames_packed = len(snap)
        since_ts = float(b.get("sinceTs") or 0.0)
        transcript = self.audio.format_recent(since_ts=since_ts, limit=int(b.get("limit") or 12))
        return {
            "ok": True,
            "mode": self.mode,
            "frame": path,
            "framesPacked": frames_packed,
            "transcript": transcript,
            "window": self.locked_title or self.window_match or "foreground",
            "reasoningEffort": MODE_REASONING_EFFORT.get(self.mode, 2),
        }

    def barge_in(self, action: str = "pause", duration_s: float = 20.0) -> dict[str, Any]:
        op = str(action or "pause").lower()
        if op == "pause":
            self.barge_in_paused = True
            dur = float(duration_s) if duration_s is not None else 0.0
            self.barge_in_until = (time.time() + dur) if dur > 0 else 0.0
            self.tts.interrupt("BARGE_IN_PAUSE")
        else:
            self.barge_in_paused = False
            self.barge_in_until = 0.0
        return {
            "ok": True,
            "paused": self.barge_in_paused,
            "indefinite": self.barge_in_paused and self.barge_in_until == 0.0,
            "until": self.barge_in_until,
        }

    def game_act(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        op = str(b.get("action") or "").strip().lower()
        dry_override = b.get("dryRun")
        if dry_override is not None:
            dry_override = bool(dry_override)
        try:
            if op == "emergency_stop":
                self.reflex.stop()
                return self.driver.trigger_emergency_stop(str(b.get("reason") or "API"))
            if op == "reset_stop":
                if b.get("userInitiated") is not True:
                    return {
                        "ok": False,
                        "error": "RESET_STOP_USER_ONLY: 解除急停只能由用户通过 /omnivision reset 执行，模型工具无权解除",
                    }
                res = self.driver.reset_stop()
                return {**res, "pttEnabled": self.ptt.enabled, "eventSeq": self._event_seq}
            if op == "release_all":
                return {"ok": True, "released": self.driver.release_all()}
            if op == "tap":
                if "key" not in b or not str(b.get("key") or "").strip():
                    return {"ok": False, "error": "action=tap requires 'key'"}
                return self.driver.tap_key(b["key"], int(b.get("durationMs") or 60), dry_run_override=dry_override)
            if op == "hold":
                if "key" not in b or not str(b.get("key") or "").strip():
                    return {"ok": False, "error": "action=hold requires 'key'"}
                return self.driver.hold_key(b["key"], int(b.get("durationMs") or 250), dry_run_override=dry_override)
            if op == "mouse_rel":
                return self.driver.move_mouse_rel(
                    int(b.get("dx") or 0),
                    int(b.get("dy") or 0),
                    int(b.get("steps") or 5),
                    dry_run_override=dry_override,
                )
            if op == "mouse_click":
                return self.driver.mouse_click(
                    str(b.get("button") or "left"), int(b.get("holdMs") or 50), dry_run_override=dry_override
                )
            if op == "sequence":
                return self.driver.run_sequence(b.get("steps") or [], dry_run_override=dry_override)
            return {"ok": False, "error": f"Unknown game_act action: {op!r}"}
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as e:
            return {"ok": False, "error": str(e)}

    def gamepad_act(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        op = str(b.get("action") or "").strip().lower()
        dry_ov = None if "dryRun" not in b else bool(b["dryRun"])
        try:
            if op in ("reset_stop", "unlock"):
                return {
                    "ok": False,
                    "error": "RESET_STOP_USER_ONLY: 解除急停只能由用户通过 /omnivision reset 执行，模型工具无权解除",
                }
            if op in ("reset", "neutral", "release_all"):
                return self.gamepad.reset_neutral()
            if op == "emergency_stop":
                self.reflex.stop()
                self.gamepad.reset_neutral()
                return self.driver.trigger_emergency_stop(str(b.get("reason") or "GAMEPAD_ESTOP"))
            if op in ("button", "tap", "press"):
                if not b.get("button"):
                    return {"ok": False, "error": "action=button requires 'button'"}
                return self.gamepad.press_button(
                    str(b["button"]), int(b.get("durationMs") or 80), dry_run_override=dry_ov
                )
            if op == "stick":
                return self.gamepad.move_stick(
                    str(b.get("stick") or "left"),
                    float(b.get("x") or 0.0),
                    float(b.get("y") or 0.0),
                    int(b.get("durationMs") or 250),
                    dry_run_override=dry_ov,
                )
            if op == "trigger":
                return self.gamepad.pull_trigger(
                    str(b.get("trigger") or "rt"),
                    float(b.get("value") if b.get("value") is not None else 1.0),
                    int(b.get("durationMs") or 120),
                    dry_run_override=dry_ov,
                )
            if op == "sequence":
                return self.gamepad.run_sequence(b.get("steps") or [], dry_run_override=dry_ov)
            if op == "status":
                return {"ok": True, **self.gamepad.status()}
            return {"ok": False, "error": f"Unknown gamepad action: {op!r}"}
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as e:
            reset_info = getattr(e, "reset_info", None)
            if not isinstance(reset_info, dict):
                reset_info = self.gamepad.reset_neutral()
            return {
                "ok": False,
                "error": str(e),
                "internal_reset": bool(reset_info.get("internal_reset", True)),
                "device_reset": bool(reset_info.get("device_reset", True)),
                "reset_error": reset_info.get("reset_error"),
            }

    def reflex_command(self, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        action = str(op or "status").strip().lower()
        try:
            if action == "list":
                return {"ok": True, "presets": self.reflex.list_presets()}
            if action == "start":
                preset_id = str(b.get("preset") or b.get("id") or "").strip()
                if not preset_id:
                    return {"ok": False, "error": "preset id is required"}
                dry_val = b.get("dryRun", True)
                return self._start_reflex(
                    preset_id,
                    mode=str(b.get("mode") or "normal"),
                    dry_run=bool(dry_val),
                )
            if action == "stop":
                return self.reflex.stop()
            if action == "set_mode":
                dry_opt = None if "dryRun" not in b else bool(b["dryRun"])
                return self.reflex.set_mode(str(b.get("mode") or "normal"), dry_run=dry_opt)
            if action == "status":
                return {"ok": True, **self.reflex.status()}
            return {"ok": False, "error": f"Unknown reflex command: {action!r}"}
        except (FileNotFoundError, ValueError, TypeError, RuntimeError) as e:
            return {"ok": False, "error": str(e)}

    def ocr_crop(self, body: dict[str, Any]) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        rect = b.get("rect")
        if not (isinstance(rect, list) and len(rect) == 4):
            return {"ok": False, "error": "rect [x, y, w, h] is required"}
        try:
            x, y, w, h = [int(float(v)) for v in rect]
            scale = max(1.0, min(3.0, float(b.get("scale") or 2.0)))
            min_score = float(b.get("minScore") or 0.45)
        except (ValueError, TypeError) as e:
            return {"ok": False, "error": f"invalid rect/scale/minScore: {e}"}
        if w <= 2 or h <= 2:
            return {"ok": False, "error": "rect width and height must be > 2"}
        with self._sensor_call_guard() as allowed:
            if not allowed:
                return {"ok": False, "error": "COMPANION_CLOSING: sidecar 正在关闭"}
            try:
                mod = __import__(self.service.__class__.__module__)
                grab_fn = getattr(mod, "grab", None)
                img = self.sensor.grab_region(
                    region=(x, y, w, h),
                    fallback_grab=grab_fn,
                    allow_fallback_on_none=True,
                )
            except Exception as e:
                return {"ok": False, "error": f"failed to capture crop region: {e}"}
        if img is None:
            return {"ok": False, "error": "failed to capture crop region"}
        if scale > 1.0:
            img = img.resize((int(img.width * scale), int(img.height * scale)), resample=3)
        crop_path = self.service.save_frame(img, "ocr_crop")
        if self.service.ocr is None:
            return {"ok": True, "frame": crop_path, "text": "", "elements": [], "note": "OCR engine disabled"}
        try:
            res = self.service.ocr.run(img)
            if isinstance(res, tuple) and len(res) == 2:
                raw_els, ocr_meta = res
            else:
                raw_els, ocr_meta = res, {}
            filtered = [
                e for e in (raw_els or [])
                if isinstance(e, dict) and float(e.get("score") if e.get("score") is not None else 1.0) >= min_score
            ]
        except Exception as e:
            return {"ok": False, "error": f"OCR failed: {e}", "frame": crop_path}
        texts = [str(e.get("text") or e.get("label") or "") for e in filtered if e.get("text") or e.get("label")]
        return {
            "ok": True,
            "rect": [x, y, w, h],
            "scale": scale,
            "frame": crop_path,
            "text": " ".join(texts),
            "elements": filtered,
            "ocrMeta": ocr_meta,
        }

    def push_danmaku(self, text: str, source: str = "assistant", color: str = "") -> dict[str, Any]:
        if is_silent_text(text):
            return {"ok": True, "skipped": True, "reason": "SILENT"}
        clean = str(text or "").strip()[:140]
        with self._lock:
            self._danmaku_seq += 1
            item = {
                "seq": self._danmaku_seq,
                "ts": round(time.time(), 3),
                "text": clean,
                "source": str(source or "assistant"),
                "color": str(color or ""),
            }
            self._danmakus.append(item)
        return {"ok": True, "item": item}

    def poll_danmaku(self, after: int = 0, limit: int = 10) -> dict[str, Any]:
        after_i = int(after or 0)
        lim = max(1, min(30, int(limit or 10)))
        with self._lock:
            items = [d for d in self._danmakus if d["seq"] > after_i][:lim]
            cur = self._danmaku_seq
        return {"ok": True, "seq": cur, "items": items}

    def tts_command(self, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        action = str(op or "status").strip().lower()
        if action in ("list", "presets"):
            return {"ok": True, "presets": self.tts.list_presets(), "current": self.tts.preset_id}
        if action == "config":
            return self.tts.configure(b)
        if action == "interrupt" or action == "stop":
            return self.tts.interrupt(str(b.get("reason") or "API"))
        if action == "speak":
            text = str(b.get("text") or "")
            dry_ov = None if "dryRun" not in b else bool(b["dryRun"])
            dm_res = None
            if b.get("danmaku", True):
                dm_res = self.push_danmaku(text, source=str(b.get("source") or "assistant"))
            res = self.tts.speak(
                text,
                interrupt_prev=bool(b.get("interrupt", False)),
                force=bool(b.get("force", False)),
                auto_enable=bool(b.get("autoEnable", True)),
                dry_run_override=dry_ov,
            )
            if dm_res is not None:
                res["danmaku"] = dm_res
            return res
        if action == "status":
            return {"ok": True, **self.tts.status()}
        return {"ok": False, "error": f"Unknown tts command: {action!r}"}

    def ptt_command(self, op: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        b = body if isinstance(body, dict) else {}
        action = str(op or "status").strip().lower()
        if action == "enable":
            return self.ptt.enable(str(b.get("hotkey") or "ralt"))
        if action == "disable":
            return self.ptt.disable()
        if action == "press":
            return self.ptt.press()
        if action == "release":
            return self.ptt.release()
        if action == "simulate":
            return self.ptt.simulate_utterance(
                str(b.get("text") or ""),
                duration_s=float(b.get("durationS") or 1.5),
            )
        if action == "status":
            return {"ok": True, **self.ptt.status()}
        return {"ok": False, "error": f"Unknown ptt command: {action!r}"}

    def status(self) -> dict[str, Any]:
        used = self._prune_hour_window(time.time())
        est_tokens_hr = used * 1224
        return {
            "mode": self.mode,
            "recommendedReasoningEffort": MODE_REASONING_EFFORT.get(self.mode, 10),
            "windowMatch": self.window_match,
            "lockedHwnd": self.locked_hwnd,
            "lockedTitle": self.locked_title,
            "bargeInPaused": self.barge_in_paused,
            "bargeInIndefinite": self.barge_in_paused and self.barge_in_until == 0.0,
            "coalescedMerges": self.coalesced_merges,
            "sheetIntervalS": self.sheet_interval_s,
            "diffThreshold": self.diff_threshold,
            "budget": {
                "usedThisHour": used,
                "maxPerHour": self.max_frames_per_hour,
                "budgetSkips": self.budget_skips,
                "totalEmitted": self.total_events_emitted,
                "estTokensThisHour": est_tokens_hr,
            },
            "sensor": self.sensor.status(),
            "audio": self.audio.status(),
            "driver": self.driver.status(),
            "gamepad": self.gamepad.status(),
            "reflex": self.reflex.status(),
            "tts": self.tts.status(),
            "ptt": self.ptt.status(),
            "lastFramePath": self.last_frame_path,
            "lastGrabError": self.last_grab_error,
            "danmakuSeq": self._danmaku_seq,
            "eventSeq": self._event_seq,
        }
