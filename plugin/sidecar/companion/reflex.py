# -*- coding: utf-8 -*-
"""FastReflexEngine v0.17.0 — Local 20-60 FPS fast-system reflex loop for action games.
Supports:
  - `color_ratio` conditions (ROI RGB fraction)
  - `template_match` conditions (OpenCV TM_CCOEFF_NORMED with pure-NumPy NCC fallback)
  - Compound boolean logic (`all` / `any` / `not`) to eliminate false triggers
  - Dual actuators: SafeGameDriver (keyboard/mouse) AND SafeGamepadDriver (virtual Xbox 360)
Defaults to dry_run=True (log & record only, no real input) unless explicitly enabled live."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable

import numpy as np
from PIL import Image

from .driver import SafeGameDriver

try:
    import cv2
except Exception:
    cv2 = None


def _crop_roi(img: Image.Image, roi: list[float] | None) -> np.ndarray:
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    h, w, _ = arr.shape
    rx, ry, rw, rh = roi if (isinstance(roi, list) and len(roi) == 4) else [0.0, 0.0, 1.0, 1.0]
    x0 = max(0, min(w - 1, int(rx * w)))
    y0 = max(0, min(h - 1, int(ry * h)))
    x1 = max(x0 + 1, min(w, int((rx + rw) * w)))
    y1 = max(y0 + 1, min(h, int((ry + rh) * h)))
    return arr[y0:y1, x0:x1, :]


def eval_color_ratio_rule(img: Image.Image, rule: dict[str, Any]) -> tuple[bool, float]:
    patch = _crop_roi(img, rule.get("roi"))
    rmin, gmin, bmin = rule.get("rgbMin", [0, 0, 0])
    rmax, gmax, bmax = rule.get("rgbMax", [255, 255, 255])
    mask = (
        (patch[:, :, 0] >= rmin) & (patch[:, :, 0] <= rmax)
        & (patch[:, :, 1] >= gmin) & (patch[:, :, 1] <= gmax)
        & (patch[:, :, 2] >= bmin) & (patch[:, :, 2] <= bmax)
    )
    ratio = float(np.mean(mask))
    op = str(rule.get("operator", "lt")).lower()
    thr = float(rule.get("threshold", 0.3))
    matched = (
        (ratio < thr) if op == "lt"
        else (ratio <= thr) if op == "lte"
        else (ratio > thr) if op == "gt"
        else (ratio >= thr) if op == "gte"
        else False
    )
    return matched, round(ratio, 4)


def _match_template_score(patch_rgb: np.ndarray, tpl_rgb: np.ndarray) -> float:
    ph, pw = patch_rgb.shape[:2]
    th, tw = tpl_rgb.shape[:2]
    if th > ph or tw > pw or th < 2 or tw < 2:
        return 0.0
    if cv2 is not None:
        p_gray = cv2.cvtColor(patch_rgb, cv2.COLOR_RGB2GRAY)
        t_gray = cv2.cvtColor(tpl_rgb, cv2.COLOR_RGB2GRAY)
        res = cv2.matchTemplate(p_gray, t_gray, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, _ = cv2.minMaxLoc(res)
        return float(max_val)
    # Pure-NumPy normalized cross-correlation fallback (exact when patch==template or sliding)
    p_gray = patch_rgb.mean(axis=2).astype(np.float32)
    t_gray = tpl_rgb.mean(axis=2).astype(np.float32)
    t_zero = t_gray - float(np.mean(t_gray))
    t_norm = float(np.linalg.norm(t_zero))
    if t_norm < 1e-6:
        # Constant template -> compare mean absolute difference
        mad = float(np.mean(np.abs(p_gray[:th, :tw] - t_gray))) / 255.0
        return max(0.0, 1.0 - mad)
    best = -1.0
    step_y = max(1, (ph - th) // 16)
    step_x = max(1, (pw - tw) // 16)
    for y in range(0, ph - th + 1, step_y):
        for x in range(0, pw - tw + 1, step_x):
            sub = p_gray[y : y + th, x : x + tw]
            s_zero = sub - float(np.mean(sub))
            s_norm = float(np.linalg.norm(s_zero))
            if s_norm < 1e-6:
                continue
            score = float(np.sum(s_zero * t_zero)) / (s_norm * t_norm)
            if score > best:
                best = score
    return max(0.0, best)


def eval_template_match_rule(
    img: Image.Image,
    rule: dict[str, Any],
    presets_dir: str,
    tpl_cache: dict[str, np.ndarray],
) -> tuple[bool, float]:
    tpl_rel = str(rule.get("template") or "").strip()
    if not tpl_rel:
        return False, 0.0
    tpl_path = tpl_rel if os.path.isabs(tpl_rel) else os.path.abspath(os.path.join(presets_dir, tpl_rel))
    if tpl_path not in tpl_cache:
        if not os.path.isfile(tpl_path):
            return False, 0.0
        with Image.open(tpl_path) as ti:
            tpl_cache[tpl_path] = np.asarray(ti.convert("RGB"), dtype=np.uint8)
    patch = _crop_roi(img, rule.get("roi"))
    score = _match_template_score(patch, tpl_cache[tpl_path])
    thr = float(rule.get("threshold", 0.8))
    return score >= thr, round(score, 4)


def eval_condition(
    img: Image.Image,
    cond: dict[str, Any],
    presets_dir: str,
    tpl_cache: dict[str, np.ndarray],
) -> tuple[bool, Any]:
    """Recursively evaluate simple or compound (`all` / `any` / `not`) reflex conditions."""
    if "all" in cond and isinstance(cond["all"], list):
        scores = []
        for sub in cond["all"]:
            ok, sc = eval_condition(img, sub, presets_dir, tpl_cache)
            scores.append(sc)
            if not ok:
                return False, scores
        return True, scores
    if "any" in cond and isinstance(cond["any"], list):
        scores = []
        for sub in cond["any"]:
            ok, sc = eval_condition(img, sub, presets_dir, tpl_cache)
            scores.append(sc)
            if ok:
                return True, scores
        return False, scores
    if "not" in cond and isinstance(cond["not"], dict):
        ok, sc = eval_condition(img, cond["not"], presets_dir, tpl_cache)
        return (not ok), sc

    ctype = str(cond.get("type") or ("template_match" if cond.get("template") else "color_ratio")).lower()
    if ctype == "template_match":
        return eval_template_match_rule(img, cond, presets_dir, tpl_cache)
    return eval_color_ratio_rule(img, cond)


class FastReflexEngine:
    """Runs local high-frequency ROI/template/compound reflex rules while LLM handles macro strategy."""

    def __init__(self, driver: SafeGameDriver, presets_dir: str, gamepad: Any | None = None):
        self.driver = driver
        self.gamepad = gamepad
        self.presets_dir = presets_dir
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._tpl_cache: dict[str, np.ndarray] = {}
        self.running = False
        self.preset_name = ""
        self.preset: dict[str, Any] = {}
        self.reflex_mode = "normal"
        self.dry_run = True  # Safe default: observe & record without sending real input
        self.fps = 20
        self._cooldowns: dict[str, float] = {}
        self.triggers = 0
        self.last_trigger: dict[str, Any] | None = None
        self.last_error = ""

    def list_presets(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not os.path.isdir(self.presets_dir):
            return out
        for fn in sorted(os.listdir(self.presets_dir)):
            if not fn.endswith(".json"):
                continue
            path = os.path.join(self.presets_dir, fn)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                out.append({
                    "id": os.path.splitext(fn)[0],
                    "name": data.get("name") or fn,
                    "genre": data.get("genre") or "custom",
                    "description": data.get("description") or "",
                    "rules": len(data.get("rules") or []),
                })
            except Exception:
                pass
        return out

    def load_preset(self, preset_id: str) -> dict[str, Any]:
        clean = os.path.basename(str(preset_id or "").strip())
        if not clean.endswith(".json"):
            clean += ".json"
        path = os.path.join(self.presets_dir, clean)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Game preset not found: {path}")
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.preset = data
        self.preset_name = os.path.splitext(clean)[0]
        self.fps = max(5, min(60, int(data.get("fps") or 20)))
        self._cooldowns.clear()
        self._tpl_cache.clear()
        return data

    def _dispatch_action(self, act: dict[str, Any], eff_dry: bool) -> Any:
        atype = str(act.get("type") or "").lower()
        if atype == "tap" and act.get("key"):
            return self.driver.tap_key(act["key"], int(act.get("durationMs") or 60), dry_run_override=eff_dry)
        if atype == "hold" and act.get("key"):
            return self.driver.hold_key(act["key"], int(act.get("durationMs") or 200), dry_run_override=eff_dry)
        if atype == "sequence" and act.get("steps"):
            return self.driver.run_sequence(act["steps"], dry_run_override=eff_dry)
        if self.gamepad is not None:
            if atype == "gamepad_button" and act.get("button"):
                return self.gamepad.press_button(act["button"], int(act.get("durationMs") or 80), dry_run_override=eff_dry)
            if atype == "gamepad_stick":
                return self.gamepad.move_stick(
                    str(act.get("stick") or "left"),
                    float(act.get("x") or 0.0),
                    float(act.get("y") or 0.0),
                    int(act.get("durationMs") or 250),
                    dry_run_override=eff_dry,
                )
            if atype == "gamepad_trigger":
                return self.gamepad.pull_trigger(
                    str(act.get("trigger") or "rt"),
                    float(act.get("value") if act.get("value") is not None else 1.0),
                    int(act.get("durationMs") or 120),
                    dry_run_override=eff_dry,
                )
            if atype == "gamepad_sequence" and act.get("steps"):
                return self.gamepad.run_sequence(act["steps"], dry_run_override=eff_dry)
        return None

    def evaluate_once(self, img: Image.Image, dry_run: bool | None = None) -> list[dict[str, Any]]:
        if (
            self.reflex_mode == "paused"
            or self.driver.emergency_stop_event.is_set()
            or getattr(self.driver, "_closing", False)
            or (self.gamepad is not None and getattr(self.gamepad, "_closing", False))
        ):
            return []
        eff_dry = self.dry_run if dry_run is None else bool(dry_run)
        fired: list[dict[str, Any]] = []
        now = time.time()
        for rule in self.preset.get("rules") or []:
            modes = rule.get("modes")
            if modes and self.reflex_mode not in modes:
                continue
            rid = str(rule.get("id") or rule.get("name") or "rule")
            cd_s = float(rule.get("cooldownMs") or 1000) / 1000.0
            if now - self._cooldowns.get(rid, 0.0) < cd_s:
                continue
            cond_node = rule.get("condition") if isinstance(rule.get("condition"), dict) else rule
            matched, metric = eval_condition(img, cond_node, self.presets_dir, self._tpl_cache)
            if not matched:
                continue
            self._cooldowns[rid] = now
            act = rule.get("action") or {}
            try:
                res = self._dispatch_action(act, eff_dry)
            except Exception as e:
                self.last_error = f"{rid}: {type(e).__name__}: {e}"
                continue
            # Only record as executed when the actuator actually succeeded (ok is True).
            # Missing driver (VGAMEPAD_UNAVAILABLE), focus loss, closing, or dispatch failure MUST NOT count as executed!
            if not isinstance(res, dict) or res.get("ok") is not True:
                err_txt = res.get("error") if isinstance(res, dict) else "action returned None/unsupported"
                self.last_error = f"{rid}: {err_txt}"
                continue
            rec = {
                "ruleId": rid,
                "metric": metric,
                "ratio": metric if isinstance(metric, (int, float)) else None,
                "dryRun": bool(res.get("dryRun", eff_dry)),
                "action": act,
                "result": res,
                "ts": round(now, 3),
            }
            self.triggers += 1
            self.last_trigger = rec
            fired.append(rec)
        return fired

    def start(
        self,
        preset_id: str,
        grab_fn: Callable[[], Image.Image | None],
        mode: str = "normal",
        dry_run: bool = True,
    ) -> dict[str, Any]:
        self.stop()
        self.load_preset(preset_id)
        self.reflex_mode = mode or "normal"
        self.dry_run = bool(dry_run)
        self.last_error = ""
        self._stop_evt.clear()
        self.running = True

        def _loop() -> None:
            interval = 1.0 / float(self.fps)
            while not self._stop_evt.is_set():
                t0 = time.perf_counter()
                try:
                    if not self.driver.emergency_stop_event.is_set():
                        img = grab_fn()
                        if img is not None:
                            self.evaluate_once(img)
                except RuntimeError as e:
                    self.last_error = str(e)
                    time.sleep(0.25)
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {e}"
                    time.sleep(0.25)
                dt = time.perf_counter() - t0
                if dt < interval:
                    time.sleep(interval - dt)
            self.running = False

        self._thread = threading.Thread(target=_loop, name="omnivision-reflex", daemon=True)
        self._thread.start()
        return {"ok": True, **self.status()}

    def stop(self) -> dict[str, Any]:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self.running = False
        return {"ok": True, **self.status()}

    def set_mode(self, mode: str, dry_run: bool | None = None) -> dict[str, Any]:
        self.reflex_mode = str(mode or "normal").strip()
        if dry_run is not None:
            self.dry_run = bool(dry_run)
        return {"ok": True, "reflexMode": self.reflex_mode, "dryRun": self.dry_run}

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "preset": self.preset_name,
            "reflexMode": self.reflex_mode,
            "dryRun": self.dry_run,
            "fps": self.fps,
            "cv2TemplateAvailable": cv2 is not None,
            "triggers": self.triggers,
            "lastTrigger": self.last_trigger,
            "lastError": self.last_error,
        }
