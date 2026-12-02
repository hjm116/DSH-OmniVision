# -*- coding: utf-8 -*-
"""SafeGamepadDriver v0.17.10 — Optional virtual Xbox 360 controller driver (via vgamepad / ViGEmBus)
with strict safety parity alongside SafeGameDriver:
  1) Foreground HWND focus lock & window-lock enforcement (refuses un-locked or unfocused real input)
  2) Hard duration & sequence bounds (hold <= 5000ms, sequence <= 20 steps / 30000ms)
  3) Shared emergency_stop_event with SafeGameDriver (F12/e-stop zeroes sticks/triggers & releases all buttons)
  4) Freeze-then-release teardown on close() & atexit (sets _closing under mutex before releasing, forbids pad rebuild)
  5) No silent fallback to dryRun when vgamepad is missing (returns VGAMEPAD_UNAVAILABLE unless dryRun=True / global dry_run=True)
  6) Dual reset reporting on init/send failures: internal_reset, device_reset, reset_error; preserves original error and discards broken pad."""
from __future__ import annotations

import atexit
import os
import threading
import time
import weakref
from typing import Any

try:
    import vgamepad as vg  # type: ignore
except Exception:
    vg = None

MAX_HOLD_MS = 5000
MAX_SEQUENCE_MS = 30000
MAX_SEQUENCE_STEPS = 20

GAMEPAD_BUTTON_NAMES = {
    "a", "b", "x", "y",
    "lb", "rb", "ls", "rs",
    "start", "back", "guide",
    "up", "down", "left", "right",
}


class GamepadActionError(RuntimeError):
    """Preserves original gamepad init/send error alongside structured dual-reset status."""

    def __init__(self, message: str, reset_info: dict[str, Any] | None = None):
        super().__init__(message)
        self.reset_info = reset_info or {
            "internal_reset": True,
            "device_reset": True,
            "reset_error": None,
        }


def _resolve_vg_button(name: str) -> Any:
    if vg is None:
        return name
    btn = vg.XUSB_BUTTON
    mapping = {
        "a": btn.XUSB_GAMEPAD_A,
        "b": btn.XUSB_GAMEPAD_B,
        "x": btn.XUSB_GAMEPAD_X,
        "y": btn.XUSB_GAMEPAD_Y,
        "lb": btn.XUSB_GAMEPAD_LEFT_SHOULDER,
        "rb": btn.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "ls": btn.XUSB_GAMEPAD_LEFT_THUMB,
        "rs": btn.XUSB_GAMEPAD_RIGHT_THUMB,
        "start": btn.XUSB_GAMEPAD_START,
        "back": btn.XUSB_GAMEPAD_BACK,
        "guide": btn.XUSB_GAMEPAD_GUIDE,
        "up": btn.XUSB_GAMEPAD_DPAD_UP,
        "down": btn.XUSB_GAMEPAD_DPAD_DOWN,
        "left": btn.XUSB_GAMEPAD_DPAD_LEFT,
        "right": btn.XUSB_GAMEPAD_DPAD_RIGHT,
    }
    return mapping[name]


def _atexit_close_ref(ref: weakref.ReferenceType) -> None:
    obj = ref()
    if obj is not None:
        try:
            obj.close()
        except Exception:
            pass


class SafeGamepadDriver:
    """Thread-safe virtual Xbox 360 controller with full safety parity to SafeGameDriver."""

    def __init__(self, key_driver: Any | None = None, dry_run: bool = False):
        self.key_driver = key_driver
        # ONLY globally dry-run when explicitly configured (e.g. dry_run=True / OMNIVISION_DRY_RUN=1).
        # NEVER silently fold vg is None or non-Windows into dry_run=True!
        self.dry_run = bool(dry_run)
        self._closing: bool = False
        self._lock = threading.Lock()
        self._pad = None
        self.held_buttons: set[str] = set()
        self.left_stick = (0.0, 0.0)
        self.right_stick = (0.0, 0.0)
        self.lt = 0.0
        self.rt = 0.0
        self.action_log: list[dict[str, Any]] = []
        self.last_error = ""
        atexit.register(_atexit_close_ref, weakref.ref(self))

    def _effective_dry(self, override: bool | None) -> bool:
        """Resolve whether this call runs in dry-run mode without silently masking missing drivers."""
        if override is None:
            return self.dry_run
        return bool(override)

    def _ensure_pad(self, eff_dry: bool) -> Any:
        if eff_dry:
            return None
        if self._closing:
            raise RuntimeError("GAMEPAD_CLOSING: sidecar 正在关闭，禁止新建或操作虚拟手柄")
        if self._pad is not None:
            return self._pad
        if vg is None:
            self.last_error = (
                "VGAMEPAD_UNAVAILABLE: 未安装 vgamepad/ViGEmBus，无法执行真实手柄输入"
                "（请显式传 dryRun: true 干跑，或在 Windows 上按需安装 vgamepad 与 ViGEmBus）"
            )
            raise RuntimeError(self.last_error)
        try:
            self._pad = vg.VX360Gamepad()
        except Exception as e:
            self._pad = None
            self.last_error = f"vgamepad/ViGEmBus init failed: {type(e).__name__}: {e}"
            raise RuntimeError(self.last_error) from e
        return self._pad

    def _emit_button(self, btn: str, down: bool, dry_run: bool = False) -> None:
        if dry_run:
            self.action_log.append({"op": "btn_down" if down else "btn_up", "button": btn, "ts": round(time.time(), 4)})
            return
        pad = self._ensure_pad(False)
        if down:
            pad.press_button(_resolve_vg_button(btn))
        else:
            pad.release_button(_resolve_vg_button(btn))
        pad.update()

    def _emit_stick(self, stick: str, x: float, y: float, dry_run: bool = False) -> None:
        if dry_run:
            self.action_log.append({"op": "stick" if (x != 0.0 or y != 0.0) else "stick_center", "stick": stick, "x": x, "y": y, "ts": round(time.time(), 4)})
            return
        pad = self._ensure_pad(False)
        if stick == "left":
            pad.left_joystick_float(x_value_float=x, y_value_float=y)
        else:
            pad.right_joystick_float(x_value_float=x, y_value_float=y)
        pad.update()

    def _emit_trigger(self, trigger: str, value: float, dry_run: bool = False) -> None:
        if dry_run:
            self.action_log.append({"op": "trigger" if value > 0.0 else "trigger_release", "trigger": trigger, "value": value, "ts": round(time.time(), 4)})
            return
        pad = self._ensure_pad(False)
        if trigger == "lt":
            pad.left_trigger_float(value_float=value)
        else:
            pad.right_trigger_float(value_float=value)
        pad.update()

    def _assert_safe(self, check_focus: bool = True, eff_dry: bool | None = None) -> None:
        if self._closing:
            raise RuntimeError("GAMEPAD_CLOSING: sidecar 正在关闭，拒绝新输入")
        is_dry = self.dry_run if eff_dry is None else bool(eff_dry)
        if self.key_driver is not None:
            try:
                self.key_driver._assert_safe(check_focus=check_focus, eff_dry=is_dry)
            except RuntimeError as e:
                reset_info = self.reset_neutral()
                raise GamepadActionError(str(e), reset_info=reset_info) from e
        elif check_focus and not is_dry:
            reset_info = self.reset_neutral()
            raise GamepadActionError(
                "WINDOW_NOT_LOCKED: real gamepad input refused because no window driver is attached",
                reset_info=reset_info,
            )

    def _reset_neutral_locked(self) -> dict[str, Any]:
        """Must be called with self._lock held. Always clears internal state; reports device_reset accurately
        and discards self._pad immediately if device reset fails."""
        released = sorted(self.held_buttons)
        prev_sticks = (self.left_stick, self.right_stick)
        prev_triggers = (self.lt, self.rt)
        self.held_buttons.clear()
        self.left_stick = (0.0, 0.0)
        self.right_stick = (0.0, 0.0)
        self.lt = 0.0
        self.rt = 0.0
        internal_reset = True

        device_reset = True
        reset_error: str | None = None
        if self._pad is not None:
            try:
                self._pad.left_joystick_float(x_value_float=0.0, y_value_float=0.0)
                self._pad.right_joystick_float(x_value_float=0.0, y_value_float=0.0)
                self._pad.left_trigger_float(value_float=0.0)
                self._pad.right_trigger_float(value_float=0.0)
                self._pad.reset()
                self._pad.update()
            except Exception as re_err:
                device_reset = False
                reset_error = f"{type(re_err).__name__}: {re_err}"
                self.last_error = f"device reset failed: {reset_error}"
                # Discard broken handle immediately so subsequent calls never reuse it
                self._pad = None

        self.action_log.append({
            "op": "reset_neutral",
            "released": released,
            "hadStick": prev_sticks != ((0.0, 0.0), (0.0, 0.0)),
            "hadTrigger": prev_triggers != (0.0, 0.0),
            "internal_reset": internal_reset,
            "device_reset": device_reset,
            "reset_error": reset_error,
            "ts": round(time.time(), 4),
        })
        return {
            "ok": bool(internal_reset and device_reset),
            "released": released,
            "neutral": bool(internal_reset and device_reset),
            "internal_reset": internal_reset,
            "device_reset": device_reset,
            "reset_error": reset_error,
            "leftStick": [0.0, 0.0],
            "rightStick": [0.0, 0.0],
            "lt": 0.0,
            "rt": 0.0,
        }

    def close(self) -> dict[str, Any]:
        """Freeze any future gamepad inputs under mutex, neutralize immediately, and unplug virtual pad."""
        with self._lock:
            self._closing = True
            res = self._reset_neutral_locked()
            pad = self._pad
            self._pad = None
        if pad is not None:
            try:
                del pad
            except Exception:
                pass
        return res

    def reset_neutral(self) -> dict[str, Any]:
        """Release all buttons and zero both sticks & triggers immediately. Always available even without vgamepad."""
        with self._lock:
            return self._reset_neutral_locked()

    @staticmethod
    def _clamp_unit(v: float) -> float:
        return max(-1.0, min(1.0, float(v)))

    @staticmethod
    def _clamp_trigger(v: float) -> float:
        return max(0.0, min(1.0, float(v)))

    def _fail_with_dual_reset(self, orig_err: Exception) -> GamepadActionError:
        """Preserve original error message verbatim while performing dual reset and attaching status."""
        if isinstance(orig_err, GamepadActionError):
            return orig_err
        reset_info = self.reset_neutral()
        return GamepadActionError(str(orig_err), reset_info=reset_info)

    def press_button(self, button: str, duration_ms: int = 80, dry_run_override: bool | None = None) -> dict[str, Any]:
        eff_dry = self._effective_dry(dry_run_override)
        self._assert_safe(eff_dry=eff_dry)
        btn = str(button or "").strip().lower()
        if btn not in GAMEPAD_BUTTON_NAMES:
            raise ValueError(f"Unknown gamepad button: {button!r}. Allowed: {sorted(GAMEPAD_BUTTON_NAMES)}")
        raw_ms = int(duration_ms)
        clamped_ms = max(20, min(raw_ms, MAX_HOLD_MS))

        failed = False
        try:
            with self._lock:
                if self._closing:
                    raise RuntimeError("GAMEPAD_CLOSING: sidecar 正在关闭，拒绝新输入")
                if self.key_driver is not None and self.key_driver.emergency_stop_event.is_set():
                    raise RuntimeError("EMERGENCY_STOPPED: 已急停锁定，请用户执行 /omnivision reset 解除")
                if not eff_dry:
                    self.held_buttons.add(btn)
                self._emit_button(btn, down=True, dry_run=eff_dry)

            sleep_s = 0.005 if eff_dry else clamped_ms / 1000.0
            end_t = time.perf_counter() + sleep_s
            while time.perf_counter() < end_t:
                self._assert_safe(eff_dry=eff_dry)
                time.sleep(min(0.02, max(0.001, end_t - time.perf_counter())))
        except Exception as orig_err:
            failed = True
            raise self._fail_with_dual_reset(orig_err) from orig_err
        finally:
            if not failed:
                release_err: Exception | None = None
                with self._lock:
                    should_release = eff_dry or (btn in self.held_buttons)
                    self.held_buttons.discard(btn)
                    if should_release:
                        try:
                            self._emit_button(btn, down=False, dry_run=eff_dry)
                        except Exception as re_err:
                            release_err = re_err
                if release_err is not None:
                    raise self._fail_with_dual_reset(release_err) from release_err

        return {
            "ok": True,
            "action": "button",
            "button": btn,
            "durationMs": clamped_ms,
            "clamped": clamped_ms != raw_ms,
            "dryRun": eff_dry,
        }

    def move_stick(
        self,
        stick: str = "left",
        x: float = 0.0,
        y: float = 0.0,
        duration_ms: int = 250,
        dry_run_override: bool | None = None,
    ) -> dict[str, Any]:
        eff_dry = self._effective_dry(dry_run_override)
        self._assert_safe(eff_dry=eff_dry)
        st = str(stick or "left").strip().lower()
        if st not in ("left", "right"):
            raise ValueError("stick must be 'left' or 'right'")
        cx, cy = self._clamp_unit(x), self._clamp_unit(y)
        raw_ms = int(duration_ms)
        clamped_ms = max(20, min(raw_ms, MAX_HOLD_MS))

        failed = False
        try:
            with self._lock:
                if self._closing:
                    raise RuntimeError("GAMEPAD_CLOSING: sidecar 正在关闭，拒绝新输入")
                if self.key_driver is not None and self.key_driver.emergency_stop_event.is_set():
                    raise RuntimeError("EMERGENCY_STOPPED: 已急停锁定，请用户执行 /omnivision reset 解除")
                if st == "left":
                    self.left_stick = (cx, cy)
                else:
                    self.right_stick = (cx, cy)
                self._emit_stick(st, cx, cy, dry_run=eff_dry)

            sleep_s = 0.005 if eff_dry else clamped_ms / 1000.0
            end_t = time.perf_counter() + sleep_s
            while time.perf_counter() < end_t:
                self._assert_safe(eff_dry=eff_dry)
                time.sleep(min(0.02, max(0.001, end_t - time.perf_counter())))
        except Exception as orig_err:
            failed = True
            raise self._fail_with_dual_reset(orig_err) from orig_err
        finally:
            if not failed:
                release_err: Exception | None = None
                with self._lock:
                    cur_val = self.left_stick if st == "left" else self.right_stick
                    should_center = eff_dry or (cur_val != (0.0, 0.0))
                    if st == "left":
                        self.left_stick = (0.0, 0.0)
                    else:
                        self.right_stick = (0.0, 0.0)
                    if should_center:
                        try:
                            self._emit_stick(st, 0.0, 0.0, dry_run=eff_dry)
                        except Exception as re_err:
                            release_err = re_err
                if release_err is not None:
                    raise self._fail_with_dual_reset(release_err) from release_err

        return {
            "ok": True,
            "action": "stick",
            "stick": st,
            "x": cx,
            "y": cy,
            "durationMs": clamped_ms,
            "clamped": clamped_ms != raw_ms,
            "dryRun": eff_dry,
        }

    def pull_trigger(
        self,
        trigger: str = "rt",
        value: float = 1.0,
        duration_ms: int = 120,
        dry_run_override: bool | None = None,
    ) -> dict[str, Any]:
        eff_dry = self._effective_dry(dry_run_override)
        self._assert_safe(eff_dry=eff_dry)
        tr = str(trigger or "rt").strip().lower()
        if tr not in ("lt", "rt"):
            raise ValueError("trigger must be 'lt' or 'rt'")
        val = self._clamp_trigger(value)
        raw_ms = int(duration_ms)
        clamped_ms = max(20, min(raw_ms, MAX_HOLD_MS))

        failed = False
        try:
            with self._lock:
                if self._closing:
                    raise RuntimeError("GAMEPAD_CLOSING: sidecar 正在关闭，拒绝新输入")
                if self.key_driver is not None and self.key_driver.emergency_stop_event.is_set():
                    raise RuntimeError("EMERGENCY_STOPPED: 已急停锁定，请用户执行 /omnivision reset 解除")
                if tr == "lt":
                    self.lt = val
                else:
                    self.rt = val
                self._emit_trigger(tr, val, dry_run=eff_dry)

            sleep_s = 0.005 if eff_dry else clamped_ms / 1000.0
            end_t = time.perf_counter() + sleep_s
            while time.perf_counter() < end_t:
                self._assert_safe(eff_dry=eff_dry)
                time.sleep(min(0.02, max(0.001, end_t - time.perf_counter())))
        except Exception as orig_err:
            failed = True
            raise self._fail_with_dual_reset(orig_err) from orig_err
        finally:
            if not failed:
                release_err: Exception | None = None
                with self._lock:
                    cur_val = self.lt if tr == "lt" else self.rt
                    should_release = eff_dry or (cur_val != 0.0)
                    if tr == "lt":
                        self.lt = 0.0
                    else:
                        self.rt = 0.0
                    if should_release:
                        try:
                            self._emit_trigger(tr, 0.0, dry_run=eff_dry)
                        except Exception as re_err:
                            release_err = re_err
                if release_err is not None:
                    raise self._fail_with_dual_reset(release_err) from release_err

        return {
            "ok": True,
            "action": "trigger",
            "trigger": tr,
            "value": val,
            "durationMs": clamped_ms,
            "clamped": clamped_ms != raw_ms,
            "dryRun": eff_dry,
        }

    def run_sequence(self, steps: list[dict[str, Any]], dry_run_override: bool | None = None) -> dict[str, Any]:
        eff_dry = self._effective_dry(dry_run_override)
        self._assert_safe(eff_dry=eff_dry)
        if not isinstance(steps, list) or not steps:
            return {"ok": False, "error": "gamepad sequence steps must be a non-empty list"}
        if len(steps) > MAX_SEQUENCE_STEPS:
            return {"ok": False, "error": f"gamepad sequence exceeds max {MAX_SEQUENCE_STEPS} steps"}
        t0 = time.perf_counter()
        results: list[dict[str, Any]] = []
        try:
            for idx, st in enumerate(steps):
                self._assert_safe(eff_dry=eff_dry)
                if not isinstance(st, dict):
                    return {"ok": False, "error": f"step {idx} must be an object", "completed": results}
                if not eff_dry and (time.perf_counter() - t0) * 1000.0 >= MAX_SEQUENCE_MS:
                    reset_info = self.reset_neutral()
                    return {
                        "ok": False,
                        "error": f"SEQUENCE_TIMEOUT at step {idx}",
                        "completed": results,
                        "internal_reset": reset_info["internal_reset"],
                        "device_reset": reset_info["device_reset"],
                        "reset_error": reset_info["reset_error"],
                    }
                op = str(st.get("action") or st.get("op") or "").lower()
                if op in ("button", "tap", "press"):
                    if not st.get("button"):
                        return {"ok": False, "error": f"step {idx} missing 'button'", "completed": results}
                    results.append(self.press_button(st["button"], int(st.get("durationMs") or 80), dry_run_override=dry_run_override))
                elif op == "stick":
                    results.append(
                        self.move_stick(
                            str(st.get("stick") or "left"),
                            float(st.get("x") or 0.0),
                            float(st.get("y") or 0.0),
                            int(st.get("durationMs") or 250),
                            dry_run_override=dry_run_override,
                        )
                    )
                elif op == "trigger":
                    results.append(
                        self.pull_trigger(
                            str(st.get("trigger") or "rt"),
                            float(st.get("value") if st.get("value") is not None else 1.0),
                            int(st.get("durationMs") or 120),
                            dry_run_override=dry_run_override,
                        )
                    )
                elif op == "wait":
                    ms = max(10, min(int(st.get("ms") or st.get("durationMs") or 100), 5000))
                    time.sleep(0.005 if eff_dry else ms / 1000.0)
                    results.append({"ok": True, "action": "wait", "ms": ms})
                else:
                    return {"ok": False, "error": f"Unsupported gamepad op at step {idx}: {op!r}", "completed": results}
        except Exception as orig_err:
            raise self._fail_with_dual_reset(orig_err) from orig_err
        return {
            "ok": True,
            "action": "sequence",
            "steps": len(results),
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 1),
            "results": results,
            "dryRun": eff_dry,
        }

    def status(self) -> dict[str, Any]:
        return {
            "vgamepadAvailable": vg is not None,
            "connected": self._pad is not None,
            "dryRun": self.dry_run,
            "closing": self._closing,
            "heldButtons": sorted(self.held_buttons),
            "leftStick": list(self.left_stick),
            "rightStick": list(self.right_stick),
            "lt": self.lt,
            "rt": self.rt,
            "lastError": self.last_error,
        }
